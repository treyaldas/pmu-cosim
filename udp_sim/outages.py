"""
Time-based loss bursts ("outages") for the s1-s2 link.

Why: netem's Gilbert-Elliott loss model advances its state PER PACKET, so "mean burst 100 ms" only means 100 ms while
~120 packets/s are flowing. When a TCP sender is stalled and retransmits once per (exponentially growing) timeout, a
12-packet burst can last minutes. A real radio outage lasts a length of TIME whatever is sent. So the link is switched
between its normal netem line and the same line with 100% loss, on a schedule drawn here.

  - Outage starts: Poisson process; durations: exponential with mean burst_ms. Long-run fraction of time down = loss_pct.
  - The schedule depends only on (loss, burst, duration, seed), so TCP and UDP trials with the same seed get the same outages
    (the equal playing field that netem's unseedable RNG could not give).
  - Both directions go down together (a radio outage cuts the link, not one direction).
  - Nothing happens in the first WARMUP_S seconds (connection and stream set-up).
Limits: switching uses `tc qdisc change` from a Python thread, so a start/end is accurate to a few ms; outages are recorded
(scheduled and achieved) in outages.csv. This is the model's own assumption (exponential durations, Poisson starts), not a
measured distribution.
"""
import csv
import random
import shlex
import subprocess
import threading
import time

WARMUP_S = 2.0


def schedule(loss_pct, burst_ms, duration_s, seed, warmup_s=WARMUP_S):
    """List of (start_s, length_s) relative to the start of the stream."""
    if loss_pct <= 0 or burst_ms <= 0:
        return []
    L, B = loss_pct / 100.0, burst_ms / 1000.0
    mean_up = B * (1.0 - L) / L
    rng = random.Random(seed * 7919 + 11)
    t, out = warmup_s, []
    while True:
        t += rng.expovariate(1.0 / mean_up)
        if t >= duration_s:
            break
        d = rng.expovariate(1.0 / B)
        out.append((t, d))
        t += d
    return out


class OutageController(threading.Thread):
    """Switch the link between `up_cmds` and `down_cmds` (one shell command per interface) on a schedule."""

    def __init__(self, sched, up_cmds, down_cmds, t0):
        super().__init__(daemon=True)
        self.sched, self.up, self.down, self.t0 = sched, up_cmds, down_cmds, t0
        self.stop_event = threading.Event()
        self.errors = 0
        self.log = []                      # (sched_start, sched_len, actual_start, actual_end), seconds from t0

    def _run(self, cmds):
        for c in cmds:
            try:
                r = subprocess.run(shlex.split(c), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if r.returncode != 0:
                    self.errors += 1
            except OSError:
                self.errors += 1

    def _sleep_until(self, t_rel):
        while not self.stop_event.is_set():
            left = self.t0 + t_rel - time.time()
            if left <= 0:
                return True
            time.sleep(min(left, 0.05))
        return False

    def run(self):
        for s, d in self.sched:
            if not self._sleep_until(s):
                break
            a0 = time.time() - self.t0
            self._run(self.down)
            self._sleep_until(s + d)
            self._run(self.up)
            self.log.append((s, d, a0, time.time() - self.t0))
        self._run(self.up)

    def finish(self):
        self.stop_event.set()
        self.join(timeout=5)
        self._run(self.up)                 # never leave the link down

    def write(self, path, duration_s):
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["sched_start_s", "sched_len_s", "actual_start_s", "actual_end_s"])
            for r in self.log:
                w.writerow(["%.4f" % x for x in r])
        down = sum(e - s for _, _, s, e in self.log)
        return len(self.log), down, 100.0 * down / duration_s if duration_s else 0.0


if __name__ == "__main__":
    for L in (0.0035, 0.67, 1.0, 2.0):
        tot = [sum(d for _, d in schedule(L, 100, 75, s)) for s in range(1, 401)]
        n = [len(schedule(L, 100, 75, s)) for s in range(1, 401)]
        print("loss %.4g%%: mean outages per 75 s run %.2f, mean down fraction %.3f%% (target %.4g%%)"
              % (L, sum(n) / 400, 100 * sum(tot) / 400 / 75, L))
