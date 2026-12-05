"""
Fault scenario engine (step 3): a random, reproducible schedule of fault events, plus the ground-truth log.

This module has no OpenDSS or socket code, so it can be tested on its own. pmu.py uses it to decide, for
every frame, whether the feeder is in the normal, faulted or cleared state, and to write events.csv.

HOW AN EVENT IS DRAWN (all draws come from one random.Random(seed), using only .random(), so the same seed
gives the same schedule on any machine and Python version; TCP and UDP runs use the same seed, so both
transports see exactly the same faults):
    gap since the previous event ended (or since the warm-up) -> duration class -> duration
    -> fault type -> phases -> bus -> fault resistance
The first event starts WARMUP_S + one gap after streaming begins. The onset time is a continuous value,
not rounded to the frame grid, so the inception falls at a random point inside a frame period.
A frame stamped t shows the fault if t_on <= t < t_off.

TWO KINDS OF VALUE BELOW, kept apart on purpose:
  PREVALENCE  - how often something happens in the field. Only the fault-type mix uses this.
  SAMPLING    - chosen so every regime gets enough events. These are NOT claims about field frequency.
Anything marked [pick] is a design choice of mine with a stated reason; the sources are in the README.

SOURCES (full citations in README.md, section "Fault scenarios")
  [S1] Shahsavari et al., NAPS 2017, doi:10.1109/NAPS.2017.8107265   real uPMU fault, 12.47 kV feeder
  [S2] Atienza and Kelley (SEL), Doble 2020                           recloser clearing times and open intervals
  [S3] Hayes, Hou and Fischer (SEL), WPRC 2019                        ground faults > 80% of overhead distribution faults
  [S4] Hou (SEL), WPRC 2009                                           high-impedance fault resistance and current
  [S5] chapter "Analysis of Unbalanced Faults", doi:10.1201/b14796-10 fault-type mix 70/15/10/5 (textbook)
  [S6] Kersting 1991, doi:10.1109/59.119237                           IEEE 13-node feeder
  [S7] RFC 6298 (doi:10.17487/RFC6298)                                TCP retransmission timer and backoff
"""
import csv
import json
import math
import os
import random

SCHEDULE_VERSION = 1

# ----------------------------- timing of events (SAMPLING) -----------------------------
WARMUP_S = 3.0        # [pick] no event in the first 3 s, so connection set-up and TCP slow start are over
GAP_MIN_S = 5.0       # [pick] min time from one event's clearing to the next onset. Long enough that a TCP
GAP_MAX_S = 10.0      #        stall after one event (RFC 6298 [S7]: timers back off by doubling, 1 s minimum)
                      #        has ended before the next event begins. Real reclose open intervals of 1 s and
                      #        15 s [S2] show the same time scale. Real feeders see far fewer faults, so a run
                      #        is an accelerated test.
TAIL_S = 3.0          # [pick] the last event must clear at least 3 s before the run ends (time to detect clearing)

# Fault duration = time the fault current flows until protection clears it (SAMPLING, equal probability).
# Ranges come from [S2] (fast curve operating times 0.06-0.15 s, delay curve 0.1-0.8 s, 0.05 s clearing
# time in its example feeder) and [S1] (one real fault: about 40 ms to trip plus about 50 ms for the breaker to open).
DURATION_CLASSES = (
    # name,      min s, max s, probability
    ("fast",     0.05,  0.15,  0.5),    # fuse-saving / fast-curve trip: 6-18 frames at 120 frames/s
    ("delayed",  0.20,  0.80,  0.5),    # delayed curve or fuse melt: 24-96 frames
)

# Fault type (PREVALENCE) [S5]; [S3] says ground faults are over 80% on overhead distribution, which
# agrees with SLG + DLG = 80% here. The split of the rest is from the textbook source only.
FAULT_TYPES = (
    # type, probability, phase sets (A,B,C = L1,L2,L3 = OpenDSS nodes 1,2,3)
    ("SLG", 0.70, ("A", "B", "C")),           # one phase to ground through R
    ("LL",  0.15, ("AB", "BC", "CA")),        # between two phases through R
    ("DLG", 0.10, ("AB", "BC", "CA")),        # two phases, each to ground through R
    ("3PH", 0.05, ("ABC",)),                  # three phases, each to ground through R (as in the original model)
)

# Location (SAMPLING, uniform) [pick], on the IEEE 13-node feeder [S6]. All have three phases. The
# monitored point is bus 671 (voltages) and line 632-671 (currents):
#   671 = at the monitored bus,  675 and 680 = downstream of it,  633 = on a different branch
FAULT_BUSES = ("633", "671", "675", "680")

# Fault resistance in ohms (SAMPLING, uniform) [pick].
#   0.5 : near-bolted. Kept from the original model.
#   5   : moderate arc / contact resistance.
#   25  : [S3] says utilities size ground protection for end-of-line faults with 25-50 ohm added.
# Faults near 95 ohm and above draw under 100 A on a 12.5 kV feeder [S4], below overcurrent pickup, and are
# out of scope here. check_timing.py prints how large each scenario's voltage and current step is.
FAULT_R_OHM = (0.5, 5.0, 25.0)

FAULT_FREQ_DEV_HZ = -0.8   # [assumption, unchanged from step 1] frequency deviation reported during any fault;
                           # OpenDSS is quasi-static and cannot compute it.


def scenario_id(ftype, phases, bus, r):
    return "%s-%s-%s-R%g" % (ftype, phases, bus, r)


def make_scenario(ftype, phases, bus, r):
    return {"id": scenario_id(ftype, phases, bus, r), "type": ftype, "phases": phases, "bus": bus, "r": r}


def catalog():
    """Every scenario the generator can produce (used by check_timing.py to validate them all)."""
    return [make_scenario(t, ph, b, r)
            for t, _, phs in FAULT_TYPES for ph in phs for b in FAULT_BUSES for r in FAULT_R_OHM]


def _pick(u, items, weights=None):
    if weights is None:
        return items[min(int(u * len(items)), len(items) - 1)]
    acc = 0.0
    for item, w in zip(items, weights):
        acc += w
        if u < acc:
            return item
    return items[-1]


def make_schedule(seed, horizon_s):
    """Events for one run: a list of dicts with id, scenario, class, duration_s, t_on_s, t_off_s.
    Seconds are measured from the timestamp of frame 0. A longer horizon only adds events after the
    ones a shorter horizon gives (every event consumes the same seven random draws)."""
    rng = random.Random(seed)
    events = []
    cursor = WARMUP_S
    while True:
        gap = GAP_MIN_S + rng.random() * (GAP_MAX_S - GAP_MIN_S)
        cls = _pick(rng.random(), DURATION_CLASSES, [c[3] for c in DURATION_CLASSES])
        dur = cls[1] + rng.random() * (cls[2] - cls[1])
        ftype, _, phs = _pick(rng.random(), FAULT_TYPES, [t[1] for t in FAULT_TYPES])
        phases = _pick(rng.random(), phs)
        bus = _pick(rng.random(), FAULT_BUSES)
        r = _pick(rng.random(), FAULT_R_OHM)
        t_on = cursor + gap
        t_off = t_on + dur
        if t_off + TAIL_S > horizon_s:
            break
        events.append({"id": len(events) + 1, "scenario": make_scenario(ftype, phases, bus, r),
                       "class": cls[0], "duration_s": dur, "t_on_s": t_on, "t_off_s": t_off})
        cursor = t_off
    return events


def unique_scenarios(events):
    seen, out = set(), []
    for e in events:
        sc = e["scenario"]
        if sc["id"] not in seen:
            seen.add(sc["id"])
            out.append(sc)
    return out


class Timeline:
    """Maps a frame number k (0 = first frame, counted on the frame grid, so skipped frames still count)
    to the state to report. k must not decrease between calls."""

    def __init__(self, events, rate):
        self.rate = rate
        self.events = []
        for e in events:
            f_on = math.ceil(e["t_on_s"] * rate - 1e-9)       # first frame stamped at or after the onset
            f_off = math.ceil(e["t_off_s"] * rate - 1e-9)     # first frame stamped at or after the clearing
            ev = dict(e)
            ev.update(f_on=f_on, f_off=f_off, frames=f_off - f_on,
                      onset_to_first_frame_ms=(f_on / rate - e["t_on_s"]) * 1000.0)
            self.events.append(ev)
        self._i = 0

    def state_at(self, k):
        """("normal"|"cleared"|"fault", event or None). Baseline is "normal" until the first event has
        ended and "cleared" afterwards (the cleared state differs slightly: regulator taps moved)."""
        ev = self.events
        while self._i < len(ev) and k >= ev[self._i]["f_off"]:
            self._i += 1
        if self._i < len(ev) and ev[self._i]["f_on"] <= k:
            return "fault", ev[self._i]
        return ("normal" if self._i == 0 else "cleared"), None


def parameters():
    """The sampling design, for the run manifest."""
    return {
        "schedule_version": SCHEDULE_VERSION,
        "warmup_s": WARMUP_S, "gap_min_s": GAP_MIN_S, "gap_max_s": GAP_MAX_S, "tail_s": TAIL_S,
        "duration_classes": [list(c) for c in DURATION_CLASSES],
        "fault_types": [[t, p, list(ph)] for t, p, ph in FAULT_TYPES],
        "fault_buses": list(FAULT_BUSES), "fault_r_ohm": list(FAULT_R_OHM),
        "fault_freq_dev_hz": FAULT_FREQ_DEV_HZ,
    }


EVENT_COLUMNS = ["event_id", "scenario_id", "fault_type", "phases", "bus", "r_ohm", "duration_class",
                 "t_on_s", "t_off_s", "duration_s", "first_frame", "end_frame", "frames_in_fault",
                 "onset_to_first_frame_ms", "t_on_epoch", "t_off_epoch", "dV_max_pct", "dI_max_pct"]


def write_event_files(timeline, seed, run_s, t0_epoch, metrics, directory="."):
    """events.csv (one row per event) and events_meta.json. Times: *_s are seconds after frame 0;
    *_epoch are Unix time and match the PMU timestamps (pmu_soc + pmu_fracsec) in cosim_results.csv.
    first_frame is the first frame that shows the fault, end_frame the first that shows it cleared."""
    path = os.path.join(directory, "events.csv")
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(EVENT_COLUMNS)
        for e in timeline.events:
            sc = e["scenario"]
            m = metrics.get(sc["id"], {})
            w.writerow([e["id"], sc["id"], sc["type"], sc["phases"], sc["bus"], "%g" % sc["r"], e["class"],
                        "%.6f" % e["t_on_s"], "%.6f" % e["t_off_s"], "%.6f" % e["duration_s"],
                        e["f_on"], e["f_off"], e["frames"], "%.3f" % e["onset_to_first_frame_ms"],
                        "%.6f" % (t0_epoch + e["t_on_s"]), "%.6f" % (t0_epoch + e["t_off_s"]),
                        "%.2f" % m.get("dV_max_pct", float("nan")), "%.2f" % m.get("dI_max_pct", float("nan"))])
    meta = {"seed": seed, "frame_rate": timeline.rate, "run_s": run_s, "t0_epoch": t0_epoch,
            "events": len(timeline.events), "parameters": parameters()}
    with open(os.path.join(directory, "events_meta.json"), "w") as f:
        json.dump(meta, f, indent=2)
    return path
