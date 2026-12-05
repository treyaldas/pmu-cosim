"""
validate_runs.py - check every trial against what the experiment was meant to be, before the results are used

    python3 validate_runs.py                    # all of tcp_sim/results and udp_sim/results
    python3 validate_runs.py --profile lte      # one profile
    python3 validate_runs.py --repeat A B       # compare two runs of the SAME condition and seed (repeatability check)

Reads  {tcp,udp}_sim/results/<profile>/loss<L>/trial<N>/{cosim_results.csv, events.csv, events_meta.json, pmu.log,
       network.json, link_stats.txt, verification.txt, outages.csv, TRIAL_FAILED.txt}   and   experiment_manifest*.json
Writes validation_out/validation_report.txt and validation_out/validation_trials.csv (one row per trial).
Exit status 1 when any trial FAILs, so the script can sit in front of step5_analysis.py.

What is checked, per trial (thresholds are general estimates):
  1 files        all result files exist, no TRIAL_FAILED.txt, at least one event in events.csv.
  2 sender       the TIMING line of pmu.log. A trial is a sender STALL (FAIL) when the PMU skipped more than STALL_SLOTS grid slots
                 or was late by more than STALL_MAX_MS: frames that were never sent count as lost for both protocols, so the trial
                 no longer measures the network. The rule uses the sender's own log, not the delivery results.
                 Smaller skips (the scheduler resynchronises after falling 5 frame periods = 42 ms behind) are NOTEs; they are
                 counted as lost frames by analyze.py and step5_analysis.py.
  3 setup        network.json matches the folder (profile, loss), the run length, the frame rate, and the seed = base seed + trial - 1.
                 verification.txt has no WARNING.
  4 outages      the scheduled outages (network.json) were all carried out (outages.csv), no tc command failed, the achieved
                 start times are close to the schedule. Scheduled down-time is the nominal loss; the logged window also contains
                 the time of the tc commands, so it is an upper bound.
  5 delay        5th-percentile one-way latency against the profile's (link delay + 2 x edge delay - 1.645 x jitter sd). The 5th
                 percentile is used because TCP retransmission delays the middle of the distribution at high loss, not its fast
                 end. Observed is expected plus the software delay of sender and receiver (about 1 to 3 ms in the full run).
  6 stream       the grid span of the received stream covers the run (no early stop).
Across trials:
  7 pairing      for every (profile, loss, trial) that exists for both protocols: same fault events and same outage schedule.
  8 conditions   trials per condition, mean scheduled down-time against the configured loss, TCP-versus-UDP median latency.
  9 skips        whether sender skips grow with the number of outages (rank correlation) - a check of my hypothesis that the tc
                 commands of the outage controller briefly slow the PMU process on a small VM. A hypothesis, not a finding.
 10 manifest     host, TCP settings, retries, and the SHA-256 of the code files now against those recorded when the run started.
"""
import argparse
import csv
import glob
import hashlib
import json
import math
import os
import re
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

STALL_SLOTS = 30            # more skipped grid slots than this = sender stall (0.25 s at 120 fps)
STALL_MAX_MS = 500.0        # PMU lateness above this
WARN_P99_MS = 5.0           # PMU scheduler p99 lateness: above this the sender timing is poor
DELAY_WARN = (-1.5, 4.0)    # allowed (observed 5th percentile latency - expected 5th percentile of the profile), ms; WARN outside
DELAY_FAIL = (-4.0, 8.0)    # FAIL outside: the profile's delay was evidently not in force (or the clocks are off)
SCHED_START_LATE_S = 0.15   # an outage that started later than this after its schedule is flagged
EXCESS_PER_OUTAGE_S = 0.06  # logged minus scheduled length per outage above this is flagged
MIN_SPAN = 0.90             # received stream must cover this fraction of duration x rate (grid span), else FAIL
CONDITION_REL_TOL, CONDITION_ABS_TOL = 0.30, 0.15   # mean scheduled down-time vs configured loss (relative, or percentage points)
PAIR_LATENCY_TOL_MS = 1.5
GRID_TOL = 0.05
DISCARD_S = 2.0
EVENT_KEYS = ["event_id", "scenario_id", "fault_type", "phases", "bus", "r_ohm", "duration_class", "t_on_s", "t_off_s"]
TIMING_RE = re.compile(r"TIMING rate=(\d+) frames=(\d+) skipped=(\d+) lateness_ms mean=([\d.]+) p50=([\d.]+) "
                       r"p95=([\d.]+) p99=([\d.]+) max=([\d.]+)")
LEVELS = {"NOTE": 0, "WARN": 1, "FAIL": 2}


# ------------------------------------------------------------------ small helpers
def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def read_text(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return None


def read_csv(path):
    try:
        with open(path, newline="") as f:
            return list(csv.DictReader(f))
    except OSError:
        return None


def pct(sorted_vals, p):
    if not sorted_vals:
        return float("nan")
    return sorted_vals[min(len(sorted_vals) - 1, int(p / 100.0 * len(sorted_vals)))]


def ranks(x):
    order = sorted(range(len(x)), key=lambda i: x[i])
    r = [0.0] * len(x)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and x[order[j + 1]] == x[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return r


def spearman(x, y):
    if len(x) < 4:
        return float("nan")
    rx, ry = ranks(x), ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx == 0 or syy == 0:
        return float("nan")
    return sum((a - mx) * (b - my) for a, b in zip(rx, ry)) / math.sqrt(sxx * syy)


def fmt(x, d=2):
    return "n/a" if x is None or (isinstance(x, float) and math.isnan(x)) else ("%.*f" % (d, x))


def sha256_16(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()[:16]


# ------------------------------------------------------------------ one trial
def load_stream(folder):
    """Frames on the grid, de-duplicated, as analyze.py does: returns dict(rate, span, nframes, lat_ms sorted) or None."""
    rows = read_csv(os.path.join(folder, "cosim_results.csv"))
    if not rows or len(rows) < 10:
        return None
    try:
        raw = [(int(r["pmu_soc"]) + int(r["pmu_fracsec"]) / 1e6, float(r["pdc_recv_time"])) for r in rows]
    except (KeyError, ValueError):
        return None
    st = sorted(a[0] for a in raw)
    diffs = [b - a for a, b in zip(st, st[1:]) if b > a]
    if not diffs:
        return None
    rate = round(1.0 / statistics.median(diffs))
    seen, frames = set(), []
    for a in sorted(x for x in raw if abs(x[0] * rate - round(x[0] * rate)) <= GRID_TOL):
        g = round(a[0] * rate)
        if g not in seen:
            seen.add(g)
            frames.append(a)
    if len(frames) < 10:
        return None
    span = round(frames[-1][0] * rate) - round(frames[0][0] * rate) + 1
    kept = [a for a in frames if a[0] >= frames[0][0] + DISCARD_S]
    lat = sorted((b - a) * 1000.0 for a, b in kept)
    g0, g1 = (round(kept[0][0] * rate), round(kept[-1][0] * rate)) if kept else (0, -1)
    slots = g1 - g0 + 1
    return {"rate": rate, "span": span, "n_rows": len(rows), "lat": lat,
            "delivered_pct": 100.0 * len(kept) / slots if slots > 0 else float("nan"),
            "p05": pct(lat, 5), "p50": pct(lat, 50), "p95": pct(lat, 95)}


def check_trial(rec, base_seed):
    """Fill rec['flags'] (level, text) and the metrics columns."""
    folder = rec["folder"]
    flags = rec["flags"] = []

    def add(level, text):
        flags.append((level, text))

    # 1 files
    for name in ("cosim_results.csv", "events.csv", "pmu.log", "network.json"):
        if not os.path.exists(os.path.join(folder, name)):
            add("FAIL", "%s missing" % name)
    if os.path.exists(os.path.join(folder, "TRIAL_FAILED.txt")):
        add("FAIL", "TRIAL_FAILED.txt present")
    events = read_csv(os.path.join(folder, "events.csv"))
    rec["n_events"] = len(events) if events is not None else 0
    if events is not None and not events:
        add("FAIL", "events.csv has no events")
    rec["events"] = events

    # 2 sender timing
    log = read_text(os.path.join(folder, "pmu.log"))
    m = TIMING_RE.search(log) if log else None
    if not m:
        if log is not None:
            add("FAIL", "no TIMING line in pmu.log (the PMU did not exit cleanly)")
        rec.update(skipped=None, max_late_ms=None, p99_late_ms=None)
    else:
        rate, sent, skipped, _, _, _, p99, mx = m.groups()
        rec.update(skipped=int(skipped), max_late_ms=float(mx), p99_late_ms=float(p99))
        if int(skipped) > STALL_SLOTS or float(mx) > STALL_MAX_MS:
            add("FAIL", "SENDER STALL: %s grid slots skipped, PMU lateness up to %.0f ms (rule: > %d slots or > %.0f ms)"
                % (skipped, float(mx), STALL_SLOTS, STALL_MAX_MS))
        elif int(skipped) > 0:
            add("NOTE", "%s grid slots skipped (max lateness %.0f ms); counted as lost frames" % (skipped, float(mx)))
        if float(p99) > WARN_P99_MS:
            add("WARN", "PMU scheduler p99 lateness %.1f ms (> %.1f)" % (float(p99), WARN_P99_MS))

    # 3 setup
    nj = read_json(os.path.join(folder, "network.json")) or {}
    rec["nj"] = nj
    if nj:
        if nj.get("profile") != rec["profile"]:
            add("FAIL", "network.json profile %r differs from the folder %r" % (nj.get("profile"), rec["profile"]))
        if "loss_pct" in nj and abs(float(nj["loss_pct"]) - rec["loss"]) > 1e-9:
            add("FAIL", "network.json loss %g%% differs from the folder loss%g" % (float(nj["loss_pct"]), rec["loss"]))
        if nj.get("protocol") and nj["protocol"].lower() != rec["proto"]:
            add("FAIL", "network.json protocol %r differs from the folder" % nj["protocol"])
        if "seed" in nj and base_seed is not None and int(nj["seed"]) != base_seed + rec["trial"] - 1:
            add("FAIL", "seed %s, expected %d (base seed %d + trial %d - 1)" % (nj["seed"], base_seed + rec["trial"] - 1, base_seed, rec["trial"]))
        rec["seed"] = nj.get("seed")
        meta = read_json(os.path.join(folder, "events_meta.json")) or {}
        if meta.get("seed") is not None and "seed" in nj and int(meta["seed"]) != int(nj["seed"]):
            add("FAIL", "events_meta.json seed %s differs from network.json seed %s" % (meta["seed"], nj["seed"]))
    ver = read_text(os.path.join(folder, "verification.txt"))
    if ver is None:
        add("NOTE", "no verification.txt (run with --no-verify?)")
    else:
        for line in ver.splitlines():
            if "WARNING" in line:
                add("WARN", "verification: " + line.strip())

    # 4 outages
    sched = nj.get("outage_schedule")
    rec.update(n_out=None, sched_pct=None, logged_pct=None, excess_ms=None)
    if sched is not None:
        dur = float(nj.get("duration_s", 75))
        rec["n_out"] = len(sched)
        rec["sched_pct"] = 100.0 * sum(d for _, d in sched) / dur
        orows = read_csv(os.path.join(folder, "outages.csv"))
        if orows is None:
            add("FAIL", "outages.csv missing although an outage schedule was set")
        else:
            if len(orows) != len(sched):
                add("FAIL", "%d outages carried out, %d scheduled" % (len(orows), len(sched)))
            try:
                late = [float(r["actual_start_s"]) - float(r["sched_start_s"]) for r in orows]
                logged = sum(float(r["actual_end_s"]) - float(r["actual_start_s"]) for r in orows)
                sl = sum(float(r["sched_len_s"]) for r in orows)
                rec["logged_pct"] = 100.0 * logged / dur
                rec["excess_ms"] = 1000.0 * (logged - sl) / len(orows) if orows else None
                if late and max(late) > SCHED_START_LATE_S:
                    add("WARN", "an outage started %.0f ms after its schedule" % (1000 * max(late)))
                if orows and (logged - sl) / len(orows) > EXCESS_PER_OUTAGE_S:
                    add("WARN", "logged outage window exceeds the scheduled length by %.0f ms per outage" % (1000 * (logged - sl) / len(orows)))
            except (KeyError, ValueError):
                add("WARN", "outages.csv could not be read")
        ls = read_text(os.path.join(folder, "link_stats.txt")) or ""
        if "tc commands failed" in ls:
            add("FAIL", "tc commands failed during the outages: " + [l for l in ls.splitlines() if "tc commands failed" in l][0].strip())
    elif rec["loss"] > 0 and nj.get("burst_ms", 0) > 0 and nj.get("loss_model") == "outage":
        add("FAIL", "loss model is 'outage' but network.json has no outage schedule")

    # 5 delay and 6 stream
    st = load_stream(folder)
    rec.update(p50=None, p95=None, expected=None, delivered_pct=None, p05_off=None)
    if st is None:
        add("FAIL", "cosim_results.csv unreadable or fewer than 10 frames")
    else:
        rec.update(p50=st["p50"], p95=st["p95"], delivered_pct=st["delivered_pct"])
        if "delay_ms" in nj and "edge_delay_ms" in nj:
            exp = float(nj["delay_ms"]) + 2 * float(nj["edge_delay_ms"])
            exp05 = exp - 1.645 * float(nj.get("jitter_ms", 0.0))
            rec["expected"] = exp
            off = st["p05"] - exp05
            rec["p05_off"] = off
            if not (DELAY_FAIL[0] <= off <= DELAY_FAIL[1]):
                add("FAIL", "5th-percentile latency %.1f ms is %+.1f ms from the profile's %.1f ms" % (st["p05"], off, exp05))
            elif not (DELAY_WARN[0] <= off <= DELAY_WARN[1]):
                add("WARN", "5th-percentile latency %.1f ms is %+.1f ms from the profile's %.1f ms" % (st["p05"], off, exp05))
        want = float(nj.get("duration_s", 75)) * float(nj.get("rate_fps", st["rate"]))
        if st["rate"] != int(nj.get("rate_fps", st["rate"])):
            add("FAIL", "stream rate %d fps differs from the configured %s" % (st["rate"], nj.get("rate_fps")))
        if st["span"] < MIN_SPAN * want:
            add("FAIL", "the received stream spans only %d of %d grid slots (run cut short?)" % (st["span"], want))
    rec["status"] = max((l for l, _ in flags), key=lambda l: LEVELS[l], default="OK")
    return rec


# ------------------------------------------------------------------ discovery
def find_trials(root, profile=None):
    recs = []
    for proto in ("tcp", "udp"):
        pat = os.path.join(root, "%s_sim" % proto, "results", profile or "*", "loss*", "trial*")
        for folder in sorted(glob.glob(pat)):
            if not os.path.isdir(folder):
                continue
            parts = folder.replace("\\", "/").split("/")
            try:
                loss = float(parts[-2][4:])
                trial = int(parts[-1][5:])
            except ValueError:
                continue
            recs.append({"proto": proto, "profile": parts[-3], "loss": loss, "trial": trial, "folder": folder})
    return recs


def event_signature(events):
    return [tuple(e.get(k, "") for k in EVENT_KEYS) for e in (events or [])]


# ------------------------------------------------------------------ manifest
def check_manifests(root, lines, n_folders):
    paths = sorted(glob.glob(os.path.join(root, "experiment_manifest*.json")))
    lines.append("\n== 10 Manifest ==")
    if not paths:
        lines.append("  WARN  no experiment_manifest*.json found: host, TCP settings and code hashes are not on record")
        return 1
    warns = 0
    total_runs = 0
    for p in paths:
        m = read_json(p) or {}
        runs = m.get("runs", [])
        total_runs += len(runs)
        host = m.get("host", {})
        lines.append("  %s: preset %s, started %s, finished %s; %d runs listed, %s ok, %s not ok"
                     % (os.path.basename(p), m.get("preset"), m.get("started"), m.get("finished", "(not finished)"),
                        len(runs), m.get("n_ok"), m.get("n_not_ok")))
        lines.append("      host: %s | python %s | %s | %s | cpus %s" % (host.get("platform"), host.get("python"), host.get("tc"),
                                                                       host.get("mininet"), host.get("cpus")))
        lines.append("      TCP settings: " + "; ".join("%s=%s" % (k.replace("net.ipv4.", ""), v) for k, v in host.get("tcp_sysctl", {}).items()))
        bad = [r for r in runs if r.get("status") != "ok"]
        retried = [r for r in runs if r.get("attempts", 1) > 1]
        for r in bad:
            lines.append("      WARN  not ok: %s %s loss %s trial %s (%s)" % (r["protocol"], r["profile"], r["loss_pct"], r["trial"], r["status"]))
            warns += 1
        if retried:
            lines.append("      NOTE  repeated after a failed attempt: " + ", ".join(
                "%s %s loss %s trial %s (%d attempts)" % (r["protocol"], r["profile"], r["loss_pct"], r["trial"], r["attempts"]) for r in retried))
        changed = []
        for rel, h in m.get("code_sha256_16", {}).items():
            fp = os.path.join(root, rel)
            if not os.path.exists(fp):
                changed.append(rel + " (missing)")
            elif sha256_16(fp) != h:
                changed.append(rel)
        if changed:
            lines.append("      WARN  code differs from what this manifest recorded: " + ", ".join(changed))
            warns += 1
        else:
            lines.append("      code files match the recorded SHA-256 (%d files)" % len(m.get("code_sha256_16", {})))
    if total_runs < n_folders:
        lines.append("  NOTE  the manifests list %d runs but the results hold %d trial folders: an earlier manifest was probably overwritten by a"
                     " rerun (run_experiment.py now keeps a dated copy). The trials without a manifest record are judged by their files alone."
                     % (total_runs, n_folders))
    # tcp_sim and udp_sim must hold the same code apart from the topology file
    diffs = []
    for fn in sorted(os.listdir(os.path.join(root, "tcp_sim"))) if os.path.isdir(os.path.join(root, "tcp_sim")) else []:
        if fn.endswith(".py") and not fn.startswith("topo_"):
            a, b = os.path.join(root, "tcp_sim", fn), os.path.join(root, "udp_sim", fn)
            if not os.path.exists(b) or sha256_16(a) != sha256_16(b):
                diffs.append(fn)
    if diffs:
        lines.append("  WARN  tcp_sim and udp_sim differ in: " + ", ".join(diffs))
        warns += 1
    else:
        lines.append("  tcp_sim and udp_sim hold identical code apart from the topology file")
    return warns


# ------------------------------------------------------------------ repeat mode
def repeat_mode(a, b):
    na, nb = read_json(os.path.join(a, "network.json")) or {}, read_json(os.path.join(b, "network.json")) or {}
    sa, sb = load_stream(a), load_stream(b)
    ok = True
    print("Repeat check: %s  vs  %s" % (a, b))
    for key in ("protocol", "profile", "loss_pct", "burst_ms", "seed", "duration_s", "rate_fps", "loss_model"):
        same = na.get(key) == nb.get(key)
        ok &= same
        print("  %-12s %-10s %-10s %s" % (key, na.get(key), nb.get(key), "same" if same else "DIFFERENT (not a repeat of the same condition)"))
    ea, eb = event_signature(read_csv(os.path.join(a, "events.csv"))), event_signature(read_csv(os.path.join(b, "events.csv")))
    same = ea == eb and bool(ea)
    ok &= same
    print("  fault events: %d and %d, %s" % (len(ea), len(eb), "identical" if same else "DIFFERENT"))
    same = na.get("outage_schedule") == nb.get("outage_schedule")
    ok &= same
    print("  outage schedule: %s" % ("identical (%d outages)" % len(na.get("outage_schedule") or []) if same else "DIFFERENT"))
    if sa and sb:
        d_del = abs(sa["delivered_pct"] - sb["delivered_pct"])
        d_p50 = abs(sa["p50"] - sb["p50"])
        d_p95 = abs(sa["p95"] - sb["p95"])
        tol_del = 0.5 if str(na.get("protocol", "")).lower() == "udp" else 1.0
        print("  delivered      %.2f%% and %.2f%% (difference %.2f; tolerance %.1f)" % (sa["delivered_pct"], sb["delivered_pct"], d_del, tol_del))
        print("  median latency %.2f and %.2f ms (difference %.2f; tolerance 1.0)" % (sa["p50"], sb["p50"], d_p50))
        print("  P95 latency    %.2f and %.2f ms (difference %.2f; netem jitter is unseeded; for information)" % (sa["p95"], sb["p95"], d_p95))
        ok &= d_del <= tol_del and d_p50 <= 1.0
    else:
        ok = False
        print("  one of the runs has no usable cosim_results.csv")
    for f in (a, b):
        log = read_text(os.path.join(f, "pmu.log")) or ""
        m = TIMING_RE.search(log)
        if m and (int(m.group(3)) > STALL_SLOTS or float(m.group(8)) > STALL_MAX_MS):
            ok = False
            print("  %s is a sender stall (skipped %s, max lateness %s ms): repeat it" % (f, m.group(3), m.group(8)))
    print("RESULT: %s" % ("repeatable: same schedule, same fault events, delivery and latency within tolerance" if ok else "NOT repeatable within tolerance (see above)"))
    return 0 if ok else 1


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description="Validate PMU/PDC trials before analysis (step 7)")
    ap.add_argument("--root", default=HERE, help="folder holding tcp_sim, udp_sim and the manifests (default: this script's folder)")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--repeat", nargs=2, metavar=("RUN_A", "RUN_B"), help="compare two trial folders of the same condition and seed")
    args = ap.parse_args()
    if args.repeat:
        sys.exit(repeat_mode(*args.repeat))

    outdir = args.outdir or os.path.join(args.root, "validation_out")
    os.makedirs(outdir, exist_ok=True)
    recs = find_trials(args.root, args.profile)
    if not recs:
        sys.exit("No trial folders found under %s/{tcp,udp}_sim/results/" % args.root)

    # base seed: the value most trials agree on (seed - trial + 1)
    bases = []
    for r in recs:
        nj = read_json(os.path.join(r["folder"], "network.json")) or {}
        if "seed" in nj:
            bases.append(int(nj["seed"]) - r["trial"] + 1)
    base_seed = statistics.mode(bases) if bases else None
    for r in recs:
        check_trial(r, base_seed)

    lines = []
    n = len(recs)
    counts = {s: sum(1 for r in recs if r["status"] == s) for s in ("OK", "NOTE", "WARN", "FAIL")}
    lines.append("VALIDATION REPORT   %d trial folders (%d TCP, %d UDP); base seed %s"
                 % (n, sum(r["proto"] == "tcp" for r in recs), sum(r["proto"] == "udp" for r in recs), base_seed))
    lines.append("  status: %d OK, %d NOTE only, %d WARN, %d FAIL" % (counts["OK"], counts["NOTE"], counts["WARN"], counts["FAIL"]))
    lines.append("  thresholds: stall = more than %d skipped slots or lateness above %.0f ms; 5th-percentile latency within %+.1f to %+.1f ms of the profile (WARN), %+.1f to %+.1f (FAIL)"
                 % (STALL_SLOTS, STALL_MAX_MS, DELAY_WARN[0], DELAY_WARN[1], DELAY_FAIL[0], DELAY_FAIL[1]))

    fails = [r for r in recs if r["status"] == "FAIL"]
    lines.append("\n== Trials that FAIL (do not use) ==")
    if not fails:
        lines.append("  none")
    for r in fails:
        lines.append("  %s %s loss%g trial%d   %s" % (r["proto"].upper(), r["profile"], r["loss"], r["trial"], r["folder"]))
        for lvl, t in r["flags"]:
            if lvl == "FAIL":
                lines.append("      FAIL  " + t)
    if fails:
        lines.append("\n  To set them aside and rerun them (resume skips every finished trial), then run the same command as before:")
        lines.append("    mkdir -p stalled_trials")
        for r in fails:
            rel = os.path.relpath(r["folder"], args.root)
            dest = os.path.join("stalled_trials", rel.replace(os.sep, "_"))
            lines.append("    mv %s %s" % (rel, dest))

    lines.append("\n== Trials with WARN ==")
    warned = [r for r in recs if r["status"] == "WARN"]
    if not warned:
        lines.append("  none")
    for r in warned:
        for lvl, t in r["flags"]:
            if lvl == "WARN":
                lines.append("  %s %s loss%g trial%d   %s" % (r["proto"].upper(), r["profile"], r["loss"], r["trial"], t))

    # 7 pairing
    lines.append("\n== 7 Pairing: TCP and UDP trials of one condition and trial number share events and outages ==")
    by_key = {}
    for r in recs:
        by_key.setdefault((r["profile"], r["loss"], r["trial"]), {})[r["proto"]] = r
    pairs = bad_pairs = unpaired = 0
    for key, d in sorted(by_key.items()):
        if len(d) < 2:
            unpaired += 1
            lines.append("  NOTE  %s loss%g trial%d exists only for %s" % (key[0], key[1], key[2], next(iter(d)).upper()))
            continue
        pairs += 1
        t, u = d["tcp"], d["udp"]
        problems = []
        if event_signature(t["events"]) != event_signature(u["events"]):
            problems.append("fault events differ")
        if t["nj"].get("outage_schedule") != u["nj"].get("outage_schedule"):
            problems.append("outage schedules differ")
        if t["nj"].get("seed") != u["nj"].get("seed"):
            problems.append("seeds differ")
        if problems:
            bad_pairs += 1
            lines.append("  FAIL  %s loss%g trial%d: %s" % (key[0], key[1], key[2], ", ".join(problems)))
    lines.append("  %d pairs checked, %d with a difference, %d trials without a partner" % (pairs, bad_pairs, unpaired))

    # 8 conditions
    lines.append("\n== 8 Conditions (valid = not FAIL; means over trials) ==")
    lines.append("  %-14s %-6s %-4s %3s %9s %9s %9s %8s %8s %9s" %
                 ("profile", "loss%", "prot", "n", "sched %", "logged %", "n_outage", "skipped", "P50 ms", "expected"))
    conds = {}
    for r in recs:
        conds.setdefault((r["profile"], r["loss"], r["proto"]), []).append(r)

    def mean(vals):
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else float("nan")

    cond_flags = []
    for (prof, loss, proto), rs in sorted(conds.items()):
        ok = [r for r in rs if r["status"] != "FAIL"]
        lines.append("  %-14s %-6g %-4s %3d %9s %9s %9s %8s %8s %9s" % (
            prof, loss, proto.upper(), len(ok), fmt(mean([r["sched_pct"] for r in ok])), fmt(mean([r["logged_pct"] for r in ok])),
            fmt(mean([r["n_out"] for r in ok]), 1), fmt(mean([r["skipped"] for r in ok]), 1), fmt(mean([r["p50"] for r in ok]), 1),
            fmt(mean([r["expected"] for r in ok]), 1)))
        if proto == "tcp" and mean([r["sched_pct"] for r in ok]) == mean([r["sched_pct"] for r in ok]) and loss > 0:
            m_s = mean([r["sched_pct"] for r in ok])
            if m_s == m_s and abs(m_s - loss) > max(CONDITION_REL_TOL * loss, CONDITION_ABS_TOL):
                cond_flags.append("  WARN  %s: mean scheduled down-time %.2f%% against the configured %g%%" % (prof, m_s, loss))
    ns = {}
    for (prof, loss, proto), rs in conds.items():
        ns.setdefault((prof, loss), {})[proto] = len([r for r in rs if r["status"] != "FAIL"])
    for (prof, loss), d in sorted(ns.items()):
        if d.get("tcp") != d.get("udp"):
            cond_flags.append("  WARN  %s loss%g: %s valid TCP trials against %s UDP" % (prof, loss, d.get("tcp", 0), d.get("udp", 0)))
        p50 = {pr: mean([r["p50"] for r in conds.get((prof, loss, pr), []) if r["status"] != "FAIL"]) for pr in ("tcp", "udp")}
        if loss == 0 and p50["tcp"] == p50["tcp"] and p50["udp"] == p50["udp"] and abs(p50["tcp"] - p50["udp"]) > PAIR_LATENCY_TOL_MS:
            cond_flags.append("  WARN  %s loss%g: median latency differs by %.1f ms between TCP and UDP" % (prof, loss, abs(p50["tcp"] - p50["udp"])))
    lines.extend(cond_flags or ["  condition-level checks: all within the tolerances (%.0f%% or %.2f points for the outage time; %.1f ms TCP-UDP latency)"
                                % (100 * CONDITION_REL_TOL, CONDITION_ABS_TOL, PAIR_LATENCY_TOL_MS)])
    off = [r["p05_off"] for r in recs if r["status"] != "FAIL" and r["p05_off"] is not None]
    if off:
        lines.append("  5th-percentile latency minus the profile's, all valid trials: mean %+.2f ms (min %+.2f, max %+.2f) = software delay of the simulation"
                     % (sum(off) / len(off), min(off), max(off)))
    lines.append("  The TCP-versus-UDP median-latency comparison is made on loss-free conditions only; with loss, TCP's median rises by design (retransmission).")

    # 9 skips against outages
    lines.append("\n== 9 Sender skips against number of outages (rank correlation over valid trials with outages) ==")
    for proto in ("tcp", "udp"):
        xs = [(r["n_out"], r["skipped"]) for r in recs if r["proto"] == proto and r["status"] != "FAIL" and r["n_out"] is not None and r["skipped"] is not None]
        rho = spearman([a for a, _ in xs], [b for _, b in xs])
        lines.append("  %s: %d trials, Spearman rho = %s; trials with any skip: %d" % (proto.upper(), len(xs), fmt(rho), sum(1 for _, b in xs if b > 0)))
    zero = [r["skipped"] for r in recs if r["status"] != "FAIL" and r["skipped"] is not None and not r["n_out"]]
    if zero:
        lines.append("  trials without outages: %d, of which %d had skips (mean %.1f slots)" % (len(zero), sum(1 for z in zero if z > 0), sum(zero) / len(zero)))
    lines.append("  A clearly positive rho would fit the hypothesis that the outage controller's tc commands slow the PMU process; "
                 "skips without outages show the VM has its own scheduling noise. Either way the skipped slots count as lost frames for both protocols.")

    warns = check_manifests(args.root, lines, n)

    # CSV
    csv_path = os.path.join(outdir, "validation_trials.csv")
    with open(csv_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["protocol", "profile", "loss_pct", "trial", "status", "skipped_slots", "max_lateness_ms", "p99_lateness_ms",
                    "n_outages", "sched_downtime_pct", "logged_downtime_pct", "excess_ms_per_outage", "median_latency_ms",
                    "expected_delay_ms", "delivered_pct", "flags"])
        for r in recs:
            w.writerow([r["proto"], r["profile"], r["loss"], r["trial"], r["status"], r["skipped"], r["max_late_ms"], r["p99_late_ms"],
                        r["n_out"], fmt(r["sched_pct"], 3), fmt(r["logged_pct"], 3), fmt(r["excess_ms"], 1), fmt(r["p50"], 2),
                        fmt(r["expected"], 2), fmt(r["delivered_pct"], 3), " | ".join("%s: %s" % f for f in r["flags"])])
    lines.append("\nPer-trial table: %s" % csv_path)
    text = "\n".join(lines)
    with open(os.path.join(outdir, "validation_report.txt"), "w") as f:
        f.write(text + "\n")
    print(text)
    sys.exit(1 if fails or bad_pairs else 0)


if __name__ == "__main__":
    main()
