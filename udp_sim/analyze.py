"""
Analyze one or more cosim_results.csv files.

    python3 analyze.py                                   # ./cosim_results.csv
    python3 analyze.py results/lte/loss1/trial*/cosim_results.csv

With several files, a mean +/- stdev summary across trials is printed at the end.

Fault windows are detected from the data itself (runs of rows where the PMU reports the
-0.8 Hz frequency deviation), so they do not depend on the receiver's frame counter,
which is wrong for UDP whenever frames are lost.
Rows are sorted by PMU timestamp first. Loss = frame-grid slots that never arrived; reordering is counted
separately; rows whose timestamp is off the grid (corrupt) are reported and left out.

If events.csv (the PMU's ground-truth event log) is next to the CSV, the report also lists, for every
event, how many of its frames reached the PDC.
"""
import csv
import os
import statistics
import sys

FAULT_FREQ_THRESHOLD = -0.4     # Hz; PMU sends -0.8 Hz while the fault is active
VALID_RATES = (10, 12, 15, 20, 30, 60, 120)   # microPMU reporting rates
GAP_THRESHOLD_MS = 100.0        # inter-arrival gap counted as a stall


def percentile(sorted_vals, p):
    if not sorted_vals:
        return float("nan")
    k = (len(sorted_vals) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def windows(flags):
    """Runs of consecutive True values: list of (first index, last index)."""
    out, start = [], None
    for i, f in enumerate(flags):
        if f and start is None:
            start = i
        elif not f and start is not None:
            out.append((start, i - 1))
            start = None
    if start is not None:
        out.append((start, len(flags) - 1))
    return out


def event_table(path, pmu_t):
    """Per-event frames expected vs received, from events.csv next to the results file (or None)."""
    ev_path = os.path.join(os.path.dirname(os.path.abspath(path)), "events.csv")
    if not os.path.exists(ev_path):
        return None
    with open(ev_path) as f:
        events = list(csv.DictReader(f))
    table = []
    for e in events:
        t_on, t_off = float(e["t_on_epoch"]), float(e["t_off_epoch"])
        got = sum(1 for t in pmu_t if t_on - 1e-6 <= t < t_off - 1e-6)
        table.append((e["event_id"], e["scenario_id"], e["duration_class"], int(e["frames_in_fault"]), got))
    return table


def analyze(path, verbose=True):
    with open(path) as f:
        rows = list(csv.DictReader(f))
    if len(rows) < 2:
        print(f"{path}: not enough rows ({len(rows)})")
        return None

    arrival = [(int(r["pmu_soc"]) + int(r["pmu_fracsec"]) / 1e6, float(r["pdc_recv_time"]), float(r["freq_dev_Hz"]))
               for r in rows]
    # The PMU stamps frames on an exact grid (scheduler.py). Estimate the rate, then drop any frame whose
    # timestamp is not on the grid (a corrupt timestamp) and say so, instead of letting it distort everything.
    sorted_t = sorted(a[0] for a in arrival)
    period = statistics.median([b - a for a, b in zip(sorted_t, sorted_t[1:]) if b > a])
    rate = round(1.0 / period)
    on_grid = [a for a in arrival if abs(a[0] * rate - round(a[0] * rate)) <= 0.05]
    off_grid = len(arrival) - len(on_grid)
    # Reordering: arrival order, on-grid rows only (a corrupt timestamp would otherwise count every later frame).
    reordered, high = 0, on_grid[0][0]
    for t, _, _ in on_grid[1:]:
        if t < high:
            reordered += 1
        else:
            high = t
    seen, dups, uniq = set(), 0, []
    for a in sorted(on_grid):                       # sorted by PMU timestamp
        g = round(a[0] * rate)
        if g in seen:
            dups += 1
            continue
        seen.add(g)
        uniq.append(a)
    rows_n = len(uniq)
    if rows_n < 2:
        print(f"{path}: not enough on-grid rows")
        return None
    pmu_t = [a[0] for a in uniq]
    recv_t = [a[1] for a in uniq]
    in_fault = [a[2] <= FAULT_FREQ_THRESHOLD for a in uniq]
    lat_ms = [(rt - pt) * 1000.0 for rt, pt in zip(recv_t, pmu_t)]
    # Inter-arrival gaps: arrival order, as the PDC saw them.
    arr_recv = [a[1] for a in arrival]
    gap_ms = [(arr_recv[i] - arr_recv[i - 1]) * 1000.0 for i in range(1, len(arrival))]

    # Loss = grid slots between the first and last frame that never arrived.
    g_first, g_last = round(pmu_t[0] * rate), round(pmu_t[-1] * rate)
    sent_est = g_last - g_first + 1
    lost = sent_est - rows_n
    out_of_order = reordered
    loss_pct = 100.0 * lost / sent_est
    eff_fps = float(rate)

    sorted_lat = sorted(lat_ms)
    fault_lats = [l for l, f in zip(lat_ms, in_fault) if f]
    fault_idx = [i for i, f in enumerate(in_fault) if f]
    fault_windows = windows(in_fault)
    ev_table = event_table(path, pmu_t)

    s = {
        "frames": rows_n,
        "off_grid": off_grid,
        "dups": dups,
        "lost": lost,
        "loss_pct": loss_pct,
        "eff_fps": eff_fps,
        "nominal_fps": min(VALID_RATES, key=lambda r: abs(r - eff_fps)),
        "lat_min": sorted_lat[0],
        "lat_mean": sum(lat_ms) / len(lat_ms),
        "lat_p95": percentile(sorted_lat, 95),
        "lat_p99": percentile(sorted_lat, 99),
        "lat_max": sorted_lat[-1],
        "fault_lat_mean": (sum(fault_lats) / len(fault_lats)) if fault_lats else float("nan"),
        "stalls": sum(1 for g in gap_ms if g > GAP_THRESHOLD_MS),
        "max_gap": max(gap_ms),
        "fault_windows": len(fault_windows),
    }
    if ev_table:
        exp = sum(r[3] for r in ev_table)
        s["event_frames_expected"] = exp
        s["event_frames_received_pct"] = 100.0 * sum(r[4] for r in ev_table) / exp if exp else float("nan")

    if verbose:
        print(f"\n=== {path} ===")
        print(f"Frames received         : {len(rows)} rows ({s['frames']} used)")
        if off_grid or dups:
            print(f"WARNING                 : {off_grid} rows with a PMU timestamp off the frame grid and {dups} duplicates were left out")
        print(f"Frames lost (grid slots): {s['lost']} of {sent_est} ({s['loss_pct']:.2f}%)")
        print(f"Reordered on arrival    : {out_of_order} (a frame arriving after a later one)")
        print(f"PMU rate (from grid)    : {s['eff_fps']:.0f} fps")
        if fault_windows:
            print(f"Fault windows (detected): {len(fault_windows)}, {len(fault_idx)} fault frames received")
            for n, (i0, i1) in enumerate(fault_windows, 1):
                print(f"  window {n}: frames {i0 + 1}-{i1 + 1} in PMU-time order ({i1 - i0 + 1} frames)")
        else:
            print("Fault windows (detected): none found (no frames with freq_dev <= "
                  f"{FAULT_FREQ_THRESHOLD} Hz)")
        if ev_table:
            print(f"Events in events.csv    : {len(ev_table)}  (windows seen {len(fault_windows)}; a window is "
                  "missing only if every one of that event's frames was lost)")
            print("  event  scenario                 class    frames expected / received")
            for eid, sid, cls, exp_n, got_n in ev_table:
                print(f"  {eid:>5}  {sid:<24} {cls:<8} {exp_n:>6} / {got_n}")
        print(f"Baseline link latency   : {s['lat_min']:.2f} ms (min)")
        print(f"Mean E2E latency        : {s['lat_mean']:.2f} ms")
        print(f"P95 / P99 latency       : {s['lat_p95']:.2f} / {s['lat_p99']:.2f} ms")
        print(f"Max latency spike       : {s['lat_max']:.2f} ms")
        print(f"Mean fault-window lat   : {s['fault_lat_mean']:.2f} ms")
        print(f"Arrival gaps > {GAP_THRESHOLD_MS:.0f} ms    : {s['stalls']}")
        print("\nTop 5 inter-arrival gaps:")
        top = sorted(range(len(gap_ms)), key=lambda i: gap_ms[i], reverse=True)[:5]
        for i in top:
            state = "FAULT" if in_fault[i + 1] else "NORMAL"
            print(f"  Received row {i + 2:03d} [{state:6s}]: {gap_ms[i]:7.2f} ms gap")
    return s


def main():
    paths = sys.argv[1:] or ["cosim_results.csv"]
    results = [r for r in (analyze(p) for p in paths) if r]

    if len(results) > 1:
        print(f"\n=== Summary over {len(results)} runs (mean +/- stdev) ===")
        labels = [("lost", "Frames lost"), ("loss_pct", "Loss %"), ("lat_mean", "Mean latency ms"),
                  ("lat_p99", "P99 latency ms"), ("lat_max", "Max latency ms"),
                  ("fault_lat_mean", "Fault-window latency ms"), ("stalls", f"Gaps > {GAP_THRESHOLD_MS:.0f} ms"),
                  ("max_gap", "Max gap ms"), ("event_frames_received_pct", "Event frames received %")]
        for key, label in labels:
            vals = [r[key] for r in results if r[key] == r[key]]   # drop NaN
            if vals:
                sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
                print(f"{label:26s}: {statistics.mean(vals):9.2f} +/- {sd:.2f}")


if __name__ == "__main__":
    main()
