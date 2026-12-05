"""
Frame clock for the PMU: frames are scheduled and TIME-STAMPED on the ideal UTC grid.

A real PMU stamps each report at an exact multiple of the frame period (for 120 frames/s: every
8.333... ms, aligned to the top of the second), no matter when the packet actually leaves the device.
Here, frame number n (counted from the Unix epoch) has timestamp n / rate. The PMU sends it as soon as
possible after that instant, and records how late it was ("lateness"). Consequences:

  - PMU timestamps are exactly evenly spaced, so loss counting and event timing are not blurred by
    scheduler jitter.
  - Measured one-way latency (PDC receive time minus PMU timestamp) includes the PMU's own send
    lateness, as it would for a real device. The PMU prints that lateness at exit (TIMING line) so it
    can be separated from network delay.

All six reporting rates of the microPMU divide one second exactly, so n / rate lands on whole
microsecond fractions only approximately (rate 12: 83333.33 us); the rounding error is below 1 us.
"""
import math
import os
import time

# Optional busy-wait over the last SPIN_MS before each frame (burns CPU, improves punctuality).
SPIN_S = float(os.environ.get("PMU_SPIN_MS", "0")) / 1000.0
RESYNC_AFTER_PERIODS = 5      # if the PMU falls this far behind, skip frames instead of bursting


class FrameClock:
    def __init__(self, rate, now=None):
        self.rate = rate
        now = time.time() if now is None else now
        self.n = math.ceil(now * rate)        # first grid instant at or after "now"
        self.sent = 0
        self.skipped = 0
        self.lateness = []                    # seconds, one entry per frame sent

    def scheduled(self):
        return self.n / self.rate

    def wait(self, now=None):
        """Seconds until the next frame is due (negative if overdue)."""
        return self.scheduled() - (time.time() if now is None else now)

    def select_timeout(self, max_wait=0.01):
        """Timeout to hand to select(): sleep until SPIN_S before the deadline, never longer than max_wait."""
        return max(0.0, min(self.wait() - SPIN_S, max_wait))

    def spin(self):
        """Busy-wait through the last SPIN_S, if enabled."""
        if SPIN_S > 0 and 0 < self.wait() <= SPIN_S:
            while self.wait() > 0:
                pass

    def due(self):
        return self.wait() <= 0

    def stamp(self):
        """(SOC, fraction of second in microseconds) of the frame about to be sent."""
        soc = self.n // self.rate
        frac = round((self.n % self.rate) * 1_000_000 / self.rate)
        if frac == 1_000_000:                 # cannot happen for valid rates, kept as a guard
            soc, frac = soc + 1, 0
        return soc, frac

    def sent_now(self, t_send):
        """Record that the current frame left at t_send, then move to the next grid instant."""
        self.lateness.append(t_send - self.scheduled())
        self.sent += 1
        self.n += 1
        behind = time.time() * self.rate - self.n          # periods overdue
        if behind > RESYNC_AFTER_PERIODS:
            jump = int(behind) + 1
            self.n += jump
            self.skipped += jump

    def summary(self):
        if not self.lateness:
            return "TIMING no frames sent"
        s = sorted(self.lateness)

        def pct(p):
            return s[min(len(s) - 1, int(p / 100.0 * len(s)))] * 1000.0

        return ("TIMING rate=%d frames=%d skipped=%d lateness_ms mean=%.3f p50=%.3f p95=%.3f p99=%.3f max=%.3f"
                % (self.rate, self.sent, self.skipped, sum(s) / len(s) * 1000.0, pct(50), pct(95), pct(99), s[-1] * 1000.0))
