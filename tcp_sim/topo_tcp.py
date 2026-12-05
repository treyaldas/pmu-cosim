#!/usr/bin/env python3
"""
Mininet topology for the PMU -> PDC co-simulation (TCP version).

topo_tcp.py and topo_udp.py are identical except for the PROTO constant
marked "PROTOCOL-SPECIFIC" below. Keep it that way so the comparison is fair.

Usage (run as root from the protocol folder that contains ieee13.dss and the scripts):
    sudo python3 topo_tcp.py --profile lte                            # one 75 s run, 120 fps, the profile's own loss, seed 1
    sudo python3 topo_tcp.py --profile lte_congested --trials 5 --seed 1
    sudo python3 topo_tcp.py --profile lte --loss 0.1 0.5 1 2 --trials 5   # loss sweep on top of the LTE delay/jitter
    sudo python3 topo_tcp.py --profile lte --loss 1 --burst-ms 0           # same 1% loss, but independent instead of bursty

Network profiles (netprofile.py): ethernet, ethernet_wan, lte, lte_congested. Each sets delay, jitter, loss,
loss burst length and rate of the s1-s2 link. --loss and --burst-ms replace the profile's loss and burst length.

Fault schedule: trial N uses seed (--seed + N - 1) for every loss value and for both protocols, so the TCP
and UDP runs of a trial see exactly the same fault events.

Output (also leaves the latest run in ./cosim_results.csv and ./pmu.log):
    results/<profile>/loss<L>/trial<N>/cosim_results.csv   frames as received by the PDC
    results/<profile>/loss<L>/trial<N>/events.csv          ground truth: every fault event (onset, clearing, type, ...)
    results/<profile>/loss<L>/trial<N>/events_meta.json    seed, schedule parameters, time of frame 0
    results/<profile>/loss<L>/trial<N>/pmu.log
    results/<profile>/loss<L>/trial<N>/verification.txt    what tc applied and what ping measured, against the profile
    results/<profile>/loss<L>/trial<N>/link_stats.txt      packets and drops that netem counted during the stream
    results/<profile>/loss<L>/trial<N>/network.json        the profile, the netem line that was applied, rate, seed
"""
import argparse
import json
import os
import re
import shutil
import sys
import time

from mininet.net import Mininet
from mininet.node import OVSController
from mininet.link import TCLink
from mininet.log import setLogLevel

import netprofile
import outages

# ---- PROTOCOL-SPECIFIC ------------------------------------------------------
PROTO = "tcp"
PMU_SCRIPT = "pmu.py"       # unified PMU, transport chosen by PROTO
PDC_SCRIPT = "pdc.py"       # unified PDC, transport chosen by PROTO
# -----------------------------------------------------------------------------

PMU_IP = "10.0.0.1"
PDC_IP = "10.0.0.2"


def apply_netem(intf, args):
    """Replace (or add) the netem qdisc on one end of the s1-s2 link with `tc ... netem <args>`."""
    node = intf.node
    show = node.cmd('tc qdisc show dev %s' % intf.name)
    m = re.search(r'qdisc netem (\S+): parent (\S+)', show)
    if m:
        cmd = 'tc qdisc change dev %s parent %s handle %s: netem %s' % (intf.name, m.group(2), m.group(1), args)
    elif 'htb' in show:
        cmd = 'tc qdisc add dev %s parent 5:1 handle 10: netem %s' % (intf.name, args)
    else:
        cmd = 'tc qdisc add dev %s root handle 10: netem %s' % (intf.name, args)
    out = node.cmd(cmd).strip()
    if out:   # tc prints nothing on success
        raise RuntimeError('tc refused the netem settings on %s:\n  %s\n  %s' % (intf.name, cmd, out))
    return cmd


def tc_change_base(intf):
    """'tc qdisc change dev X parent P handle H: netem' for the netem qdisc now on this interface."""
    show = intf.node.cmd('tc qdisc show dev %s' % intf.name)
    m = re.search(r'qdisc netem (\S+): parent (\S+)', show)
    if not m:
        raise RuntimeError('no netem qdisc found on %s' % intf.name)
    return 'tc qdisc change dev %s parent %s handle %s: netem' % (intf.name, m.group(2), m.group(1))


def netem_counts(intf):
    """(packets sent, packets dropped) that the netem qdisc on this interface has counted so far."""
    out = intf.node.cmd('tc -s qdisc show dev %s' % intf.name)
    m = re.search(r'qdisc netem[^\n]*\n\s*Sent (\d+) bytes (\d+) pkt \(dropped (\d+)', out)
    return (int(m.group(2)), int(m.group(3))) if m else None


def verify_link(h1, h2, link, profile, rate, loss, burst_ms, duration, out_dir):
    """Check that the profile is really applied: tc settings on both ends, then 300 pings against the expected RTT."""
    exp = netprofile.describe(profile, rate, duration, loss_pct=loss, burst_ms=burst_ms)
    report = ['profile %s (%s): netem %s' % (profile.name, profile.label, netprofile.netem_args(profile, rate, loss, burst_ms))]
    ok = True

    for intf in (link.intf1, link.intf2):
        out = intf.node.cmd('tc qdisc show dev %s' % intf.name).strip()
        report.append('[tc %s] %s' % (intf.name, out))
        if 'netem' not in out:
            report.append('  WARNING: no netem qdisc on %s - impairments are NOT applied' % intf.name)
            ok = False
            continue
        if profile.jitter_ms > 0 and 'delay' not in out:
            report.append('  WARNING: no delay setting on %s' % intf.name)
            ok = False
        if loss > 0 and 'loss' not in out:
            report.append('  WARNING: netem present on %s but no loss setting' % intf.name)
            ok = False
        if loss > 0 and burst_ms > 0 and exp['mean_burst_frames'] > 1 and 'gemodel' not in out and 'gilb' not in out.lower():
            report.append('  WARNING: bursty loss requested but %s shows no Gilbert-Elliott model' % intf.name)
            ok = False

    # Warm-up: the first packet also pays for ARP and the switch's first-packet flow setup, each of which crosses the
    # delayed link (the first ping took about twice the profile's RTT), so it is not counted.
    h1.cmd('ping -c 5 -i 0.2 -q %s' % h2.IP())
    # 300 pings at 50/s (~6 s). Each ping crosses the link twice (request + reply), so loss and delay count twice.
    ping = h1.cmd('ping -c 300 -i 0.02 -q %s' % h2.IP())
    m_loss = re.search(r'([\d.]+)% packet loss', ping)
    m_rtt = re.search(r'= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms', ping)

    if m_rtt:
        rmin, ravg, rmax, rsd = (float(x) for x in m_rtt.groups())
        report.append('[ping] rtt min/avg/max/sd = %.2f/%.2f/%.2f/%.2f ms' % (rmin, ravg, rmax, rsd))
        report.append('[ping] expected: avg %.1f ms (2 x (link %.1f ms + 2 x %.1f ms edge)), sd %.2f ms'
                      % (exp['rtt_mean_ms'], profile.delay_ms, netprofile.EDGE_DELAY_MS, exp['rtt_sd_ms']))
        if abs(ravg - exp['rtt_mean_ms']) > max(0.15 * exp['rtt_mean_ms'], 1.5):
            report.append('  WARNING: average RTT is off by more than 15% (or 1.5 ms) from the profile')
            ok = False
        if profile.jitter_ms > 0 and not (0.6 * exp['rtt_sd_ms'] <= rsd <= 1.6 * exp['rtt_sd_ms']):
            report.append('  WARNING: RTT sd is outside 0.6-1.6 x the profile value; the jitter distribution may not be what was intended')
            ok = False
    else:
        report.append('[ping] could not parse ping output:\n' + ping)
        ok = False

    expected_pct = exp['roundtrip_loss_pct']
    if m_loss:
        measured = float(m_loss.group(1))
        report.append('[ping] loss = %.1f%% (expected ~%.3f%% round trip for %.4g%% per direction)' % (measured, expected_pct, loss))
        expected_lost = 300 * expected_pct / 100.0
        if expected_lost >= 10 and measured == 0.0:
            report.append('  WARNING: 0%% measured loss with about %.0f lost pings expected - netem loss does not look active' % expected_lost)
            ok = False
        elif expected_lost < 10 and loss > 0:
            report.append('  (only about %.1f lost pings expected, so 300 pings cannot confirm the loss rate; see link_stats.txt after the run)'
                          % expected_lost)
    else:
        report.append('[ping] could not parse ping output:\n' + ping)
        ok = False

    text = '\n'.join(report)
    print('\n***** Link verification *****\n' + text + '\n')
    with open(os.path.join(out_dir, 'verification.txt'), 'w') as f:
        f.write(text + '\n')
    return ok


RESULT_FILES = ('cosim_results.csv', 'pmu.log', 'events.csv', 'events_meta.json')


def run_trial(profile, loss, burst_ms, duration, out_dir, rate, seed, verify=True, loss_model='outage'):
    os.makedirs(out_dir, exist_ok=True)
    if os.path.exists(os.path.join(out_dir, 'TRIAL_FAILED.txt')):
        os.remove(os.path.join(out_dir, 'TRIAL_FAILED.txt'))      # a rerun of this trial decides again
    for stale in RESULT_FILES:
        if os.path.exists(stale):
            os.remove(stale)

    net = Mininet(controller=OVSController, link=TCLink)
    net.addController('c0')

    # h1 = PMU, h2 = PDC, s1/s2 = substation and control-center switches
    h1 = net.addHost('h1', ip=PMU_IP + '/24')
    h2 = net.addHost('h2', ip=PDC_IP + '/24')
    s1 = net.addSwitch('s1')
    s2 = net.addSwitch('s2')

    net.addLink(h1, s1, bw=netprofile.EDGE_BW_MBPS, delay='%gms' % netprofile.EDGE_DELAY_MS, loss=0)
    # The link gets the rate cap and a placeholder netem qdisc here; the profile's real netem line replaces it below.
    wan = net.addLink(s1, s2, bw=profile.bw_mbps, delay='1ms')
    net.addLink(s2, h2, bw=netprofile.EDGE_BW_MBPS, delay='%gms' % netprofile.EDGE_DELAY_MS, loss=0)

    net.start()
    counts_before = {}
    controller = None
    try:
        # 'outage' (default): netem carries delay and jitter only; bursty loss is made of time-based outages (outages.py).
        # 'gilbert': netem's per-packet Gilbert-Elliott model. Independent loss (burst 0) is always netem's own.
        outage_mode = loss_model == 'outage' and loss > 0 and burst_ms > 0
        netem_loss = 0.0 if outage_mode else loss
        netem = netprofile.netem_args(profile, rate, netem_loss, burst_ms)
        applied = [apply_netem(i, netem) for i in (wan.intf1, wan.intf2)]
        with open(os.path.join(out_dir, 'network.json'), 'w') as f:
            json.dump({'protocol': PROTO, 'profile': profile.name, 'label': profile.label,
                       'bw_mbps': profile.bw_mbps, 'delay_ms': profile.delay_ms, 'jitter_ms': profile.jitter_ms,
                       'loss_pct': loss, 'burst_ms': burst_ms, 'edge_delay_ms': netprofile.EDGE_DELAY_MS,
                       'rate_fps': rate, 'duration_s': duration, 'seed': seed, 'loss_model': loss_model if outage_mode or loss_model == 'gilbert' else 'random',
                       'netem_args': netem,
                       'tc_commands': applied}, f, indent=2)

        if verify:
            verify_link(h1, h2, wan, profile, rate, netem_loss, burst_ms, duration, out_dir)

        # Outage schedule (same seed -> same outages for TCP and UDP). The commands are built here, in the main thread,
        # because the controller thread must not touch Mininet's shell pipes.
        sched, controller = [], None
        if outage_mode:
            sched = outages.schedule(loss, burst_ms, duration, seed)
            bases = [tc_change_base(i) for i in (wan.intf1, wan.intf2)]
            up_cmds = ['%s %s' % (b0, netem) for b0 in bases]
            down_cmds = ['%s %s loss 100%%' % (b0, netem) for b0 in bases]
            with open(os.path.join(out_dir, 'network.json')) as f:
                nj = json.load(f)
            nj['outage_schedule'] = [[round(a, 4), round(d, 4)] for a, d in sched]
            nj['outage_warmup_s'] = outages.WARMUP_S
            with open(os.path.join(out_dir, 'network.json'), 'w') as f:
                json.dump(nj, f, indent=2)
            print('Outages scheduled: %d (%.2f s down of %d s; target %.4g%%)'
                  % (len(sched), sum(d for _, d in sched), duration, loss))
        counts_before = {i.name: netem_counts(i) for i in (wan.intf1, wan.intf2)}

        print('\n***** Starting PMU (%s) and PDC (%s) [%s, profile=%s, loss=%g%%, seed %d] *****'
              % (PMU_IP, PDC_IP, PROTO, profile.name, loss, seed))
        h1.cmd('PMU_FRAME_RATE=%d PMU_SEED=%d PMU_RUN_S=%d python3 -u %s %s %s > pmu.log 2>&1 &'
               % (rate, seed, duration, PMU_SCRIPT, PROTO, PMU_IP))
        # Wait until the PMU has solved the feeder and is listening (it prints READY), up to 60 s.
        for _ in range(120):
            if 'READY' in h1.cmd('cat pmu.log'):
                break
            time.sleep(0.5)
        else:
            print('WARNING: PMU did not report READY within 60 s - check pmu.log')

        print('Streaming IEEE C37.118.2 frames over %s for %d s...' % (PROTO.upper(), duration))
        # SIGINT (not SIGTERM) so the receiver's `finally` block runs and the CSV is flushed/closed.
        # -k 5: hard-kill if it has not exited 5 s after the signal.
        if outage_mode:
            controller = outages.OutageController(sched, up_cmds, down_cmds, time.time())
            controller.start()
        output = h2.cmd('PMU_FRAME_RATE=%d timeout -s INT -k 5 %ds python3 -u %s %s %s' % (rate, duration, PDC_SCRIPT, PROTO, PMU_IP))
        print(output)
        outage_line = ''
        if controller is not None:
            controller.finish()
            n_out, down_s, down_pct = controller.write(os.path.join(out_dir, 'outages.csv'), duration)
            outage_line = ('\nOutages: %d achieved (%d scheduled), %.2f s down = %.2f%% of %d s (configured %.4g%%); see outages.csv%s'
                           % (n_out, len(sched), down_s, down_pct, duration, loss,
                              '' if not controller.errors else '\nWARNING: %d tc commands failed - the outages did NOT all happen' % controller.errors))

        # What netem actually did during the stream: s1 egress is the PMU -> PDC direction, s2 egress the way back
        # (TCP ACKs; empty for UDP). Counted from the end of the ping test, so the pings are not included.
        lines = []
        for name, i in (('PMU -> PDC (s1 egress)', wan.intf1), ('PDC -> PMU (s2 egress)', wan.intf2)):
            after, before = netem_counts(i), counts_before.get(i.name)
            if after and before:
                sent, dropped = after[0] - before[0], after[1] - before[1]
                offered = sent + dropped
                lines.append('%-24s %s: %d packets offered, %d dropped (%.4f%%; configured %.4g%%)'
                             % (name, i.name, offered, dropped, 100.0 * dropped / offered if offered else 0.0, loss))
            else:
                lines.append('%-24s %s: could not read netem counters' % (name, i.name))
        text = '\n'.join(lines) + outage_line
        print('\n***** netem counters during the stream *****\n' + text + '\n')
        with open(os.path.join(out_dir, 'link_stats.txt'), 'w') as f:
            f.write(text + '\n')
    finally:
        if controller is not None:
            controller.finish()
        # SIGTERM first so the PMU writes its TIMING summary to pmu.log, then make sure it is gone.
        h1.cmd('pkill -TERM -f %s' % PMU_SCRIPT)
        time.sleep(1.0)
        print(h1.cmd('grep TIMING pmu.log'))
        h1.cmd('pkill -9 -f %s' % PMU_SCRIPT)
        net.stop()
        time.sleep(1.0)

    # Archive this trial; keep a copy of the latest in the working directory
    for name in RESULT_FILES:
        if os.path.exists(name):
            shutil.copy(name, os.path.join(out_dir, name))
        else:
            print('WARNING: %s was not produced in this trial' % name)

    # A trial with (almost) no data is a failed trial, not a result: say so, and keep the evidence.
    n_rows = 0
    if os.path.exists('cosim_results.csv'):
        with open('cosim_results.csv') as f:
            n_rows = max(0, sum(1 for _ in f) - 1)
    if n_rows < 10 or not os.path.exists('events.csv'):
        marker = os.path.join(out_dir, 'TRIAL_FAILED.txt')
        with open(marker, 'w') as f:
            f.write('%d data rows received; events.csv %s. The PDC never started the stream (setup packets lost?).\n'
                    'Do not use this trial. Rerun it.\n' % (n_rows, 'present' if os.path.exists('events.csv') else 'missing'))
        print('\n*****  TRIAL FAILED: only %d data rows reached the PDC (see %s). Rerun this trial.  *****\n' % (n_rows, marker))


def main():
    ap = argparse.ArgumentParser(description='PMU/PDC Mininet co-simulation (%s)' % PROTO.upper())
    ap.add_argument('--profile', required=True, choices=sorted(netprofile.PROFILES),
                    help='network condition of the s1-s2 link (see netprofile.py): ' +
                         ', '.join('%s = %s' % (p.name, p.label) for p in netprofile.PROFILES.values()))
    ap.add_argument('--duration', type=int, default=75,
                    help='seconds the PDC listens (default 75, about 8 fault events; the PMU draws its events to fit)')
    ap.add_argument('--loss', type=float, nargs='+', default=None,
                    help="long-run packet loss %% per direction on the s1-s2 link; several values = sweep "
                         "(default: the profile's own value)")
    ap.add_argument('--burst-ms', type=float, default=None,
                    help="mean loss-burst duration in ms; 0 = independent losses (default: the profile's own value)")
    ap.add_argument('--rate', type=int, default=120, choices=[10, 12, 15, 20, 30, 60, 120],
                    help='PMU reporting rate in frames/s (default 120)')
    ap.add_argument('--loss-model', choices=('outage', 'gilbert'), default='outage',
                    help="bursty loss as time-based outages (default) or netem's per-packet Gilbert-Elliott model")
    ap.add_argument('--trials', type=int, default=1, help='trials per loss value (default 1)')
    ap.add_argument('--first-trial', type=int, default=1,
                    help='number of the first trial (default 1); trial N uses seed --seed + N - 1 and folder trialN')
    ap.add_argument('--seed', type=int, default=1,
                    help='base seed of the fault schedule; trial N uses seed + N - 1 (default 1)')
    ap.add_argument('--outdir', default='results', help='output folder (default results)')
    ap.add_argument('--no-verify', action='store_true', help='skip the netem/ping link verification')
    args = ap.parse_args()

    if os.geteuid() != 0:
        sys.exit('Run as root (sudo) - Mininet requires it.')
    for needed in ('ieee13.dss', PMU_SCRIPT, PDC_SCRIPT, 'c37_common.py', 'feeder.py', 'scheduler.py', 'scenario.py',
                   'netprofile.py'):
        if not os.path.exists(needed):
            sys.exit('Missing %s in %s - run from the protocol folder.' % (needed, os.getcwd()))
    if args.duration < 30:
        print('WARNING: --duration %d s leaves room for at most a few fault events (about 8 per 75 s)' % args.duration)

    profile = netprofile.PROFILES[args.profile]
    losses = args.loss if args.loss is not None else [profile.loss_pct]
    burst_ms = profile.burst_ms if args.burst_ms is None else args.burst_ms

    setLogLevel('info')
    for loss in losses:
        for trial in range(args.first_trial, args.first_trial + args.trials):
            out_dir = os.path.join(args.outdir, profile.name, 'loss%g' % loss, 'trial%d' % trial)
            print('\n================ %s | %s | loss=%g%% | trial %d/%d ================'
                  % (PROTO.upper(), profile.name, loss, trial, args.first_trial + args.trials - 1))
            run_trial(profile, loss, burst_ms, args.duration, out_dir, args.rate, args.seed + trial - 1,
                      verify=not args.no_verify, loss_model=args.loss_model)


if __name__ == '__main__':
    main()
