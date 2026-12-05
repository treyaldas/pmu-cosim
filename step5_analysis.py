#!/usr/bin/env python3
"""
Analysis of PMU -> PDC delivery, TCP versus UDP.

    python3 step5_analysis.py                    # all of tcp_sim/results and udp_sim/results
    python3 step5_analysis.py --profile lte      # one profile
    python3 step5_analysis.py --min-di 50        # dI threshold (percent) for "detectable" events

Reads  {tcp,udp}_sim/results/<profile>/loss<L>/trial<N>/{cosim_results.csv, events.csv}
Writes step5_out/
    step5_ontime.csv          on-time fraction of frames versus deadline D (all D, with 95% CI)
    step5_event_detect.csv    fraction of events whose onset / clearing reached the PDC within D (with 95% CI)
    step5_events.csv          one row per event and protocol: true timing, dV, dI, onset and clearing latency
    step5_summary.txt         the same in readable form, at a few D values
    step5_<profile>.png       curves, one row per loss level

What is measured (no deadline is assumed; D is the x axis):
  * The first --discard-s seconds (default 2) of every stream are not analysed; events starting in them are not analysed either
    (events.csv has none before ~3 s by design).
  * Frame latency  = PDC receive time - PMU timestamp (one VM clock). Frames that never arrive count as late for every D.
  * On-time(D)     = frames with latency <= D / frames the PMU sent (grid slots between first and last received frame).
  * Onset latency  = first arrival of any fault frame of the event - true fault onset (events.csv t_on_epoch).
                     Includes up to one frame period of sampling delay. No fault frame arrived -> missed (counts as late for every D).
  * Clearing latency = first arrival of a normal frame stamped at or after t_off, before the next event starts - t_off.
                     None arrived -> missed.
  * Detectable     = dI_max_pct >= --min-di (default 50, my pick). Events below it are listed but also analysed separately,
                     because a detector would not see them whatever the transport does.
Confidence intervals: 95% percentile bootstrap, 2000 resamples. 
"""
import argparse
import csv
import glob
import os
import re
import statistics
import sys

import numpy as np

FAULT_FREQ_THRESHOLD = -0.4
GRID_TOL = 0.05                       # a frame is "on grid" if its timestamp is within 5% of a period from a grid instant
D_CURVE = list(range(0, 301, 5)) + [350, 400, 500, 600, 750, 1000, 1500, 2000, 3000]
D_TABLE = [50, 100, 200, 300, 500, 1000]
N_BOOT = 2000
RNG = np.random.default_rng(12345)


# ------------------------------------------------------------------ loading
def load_trial(folder, discard_s=2.0):
    """Frames sorted by PMU timestamp, on grid, de-duplicated (same rules as analyze.py), plus the event list."""
    with open(os.path.join(folder, "cosim_results.csv")) as f:
        rows = list(csv.DictReader(f))
    if len(rows) < 10:
        return None
    raw = [(int(r["pmu_soc"]) + int(r["pmu_fracsec"]) / 1e6, float(r["pdc_recv_time"]), float(r["freq_dev_Hz"])) for r in rows]
    st = sorted(a[0] for a in raw)
    period = statistics.median([b - a for a, b in zip(st, st[1:]) if b > a])
    rate = round(1.0 / period)
    on_grid = [a for a in raw if abs(a[0] * rate - round(a[0] * rate)) <= GRID_TOL]
    seen, frames = set(), []
    for a in sorted(on_grid):
        g = round(a[0] * rate)
        if g not in seen:
            seen.add(g)
            frames.append(a)
    # Drop the first seconds of the stream (connection set-up, TCP slow start): they are not the measured condition.
    t_first = frames[0][0]
    frames = [a for a in frames if a[0] >= t_first + discard_s]
    if len(frames) < 10:
        return None
    g0, g1 = round(frames[0][0] * rate), round(frames[-1][0] * rate)
    events = []
    ev_path = os.path.join(folder, "events.csv")
    if os.path.exists(ev_path):
        with open(ev_path) as f:
            events = list(csv.DictReader(f))
    return {
        "rate": rate,
        "t": np.array([a[0] for a in frames]),
        "recv": np.array([a[1] for a in frames]),
        "fault": np.array([a[2] <= FAULT_FREQ_THRESHOLD for a in frames]),
        "sent": g1 - g0 + 1,
        "delivered": len(frames),
        "off_grid": len(raw) - len(on_grid),
        "events": events,
    }


def find_trials(proto, profile):
    out = {}
    pat = os.path.join("%s_sim" % proto, "results", profile or "*", "loss*", "trial*", "cosim_results.csv")
    for p in sorted(glob.glob(pat)):
        folder = os.path.dirname(p)
        m = re.search(r"results/([^/]+)/loss([\d.]+)/trial(\d+)", folder.replace(os.sep, "/"))
        if not m:
            continue
        if os.path.exists(os.path.join(folder, "TRIAL_FAILED.txt")):
            print("skipping failed trial: %s" % folder)
            continue
        out.setdefault((m.group(1), float(m.group(2))), []).append((int(m.group(3)), folder))
    return out


# ------------------------------------------------------------------ event metrics
def event_rows(tr, proto, profile, loss, trial):
    rows = []
    ev = tr["events"]
    t_end = tr["t"][-1] if len(tr["t"]) else 0.0
    for k, e in enumerate(ev):
        t_on, t_off = float(e["t_on_epoch"]), float(e["t_off_epoch"])
        next_on = float(ev[k + 1]["t_on_epoch"]) if k + 1 < len(ev) else t_end + 1.0 / tr["rate"]
        eps = 1e-6
        m_on = (tr["t"] >= t_on - eps) & (tr["t"] < t_off - eps) & tr["fault"]
        m_off = (tr["t"] >= t_off - eps) & (tr["t"] < next_on - eps) & ~tr["fault"]
        onset = (tr["recv"][m_on].min() - t_on) * 1000.0 if m_on.any() else float("inf")
        clear = (tr["recv"][m_off].min() - t_off) * 1000.0 if m_off.any() else float("inf")
        rows.append({
            "protocol": proto, "profile": profile, "loss_pct": loss, "trial": trial, "event_id": e["event_id"],
            "scenario_id": e["scenario_id"], "duration_class": e["duration_class"], "duration_s": e["duration_s"],
            "dV_max_pct": float(e["dV_max_pct"]), "dI_max_pct": float(e["dI_max_pct"]),
            "frames_expected": int(e["frames_in_fault"]), "frames_received": int(((tr["t"] >= t_on - eps) & (tr["t"] < t_off - eps)).sum()),
            "onset_latency_ms": onset, "clearing_latency_ms": clear,
        })
    return rows


# ------------------------------------------------------------------ bootstrap
def boot_ratio(num, den, n_units=None):
    """num, den: arrays (units x D). Returns point estimate and 95% CI of sum(num)/sum(den) per column."""
    num, den = np.asarray(num, float), np.asarray(den, float)
    point = num.sum(0) / np.maximum(den.sum(0), 1e-12)
    n = num.shape[0]
    idx = RNG.integers(0, n, size=(N_BOOT, n))
    bn, bd = num[idx].sum(1), den[idx].sum(1)
    est = bn / np.maximum(bd, 1e-12)
    return point, np.percentile(est, 2.5, axis=0), np.percentile(est, 97.5, axis=0)


def frame_units(trials_data, d_grid):
    """Bootstrap units for the on-time curves: whole trials if >= 3, else 1-second blocks of the run."""
    d = np.asarray(d_grid, float)
    if len(trials_data) >= 3:
        unit_kind = "trial"
        num, den = [], []
        for tr in trials_data:
            lat = (tr["recv"] - tr["t"]) * 1000.0
            num.append([(lat <= x).sum() for x in d])
            den.append([tr["sent"]] * len(d))
    else:
        unit_kind = "1 s block"
        num, den = [], []
        for tr in trials_data:
            lat = (tr["recv"] - tr["t"]) * 1000.0
            sec = np.floor(tr["t"]).astype(np.int64)
            g = np.rint(tr["t"] * tr["rate"]).astype(np.int64)
            g0, g1, rate = int(g[0]), int(g[-1]), tr["rate"]
            for s in range(int(sec.min()), int(sec.max()) + 1):
                slots = min(g1, (s + 1) * rate - 1) - max(g0, s * rate) + 1      # grid slots of this second inside the run
                if slots <= 0:
                    continue
                msk = sec == s
                num.append([((lat[msk]) <= x).sum() for x in d])
                den.append([slots] * len(d))
    return np.array(num), np.array(den), unit_kind


def event_curve(vals, d_grid):
    """Fraction of events with latency <= D, with a bootstrap over events."""
    v = np.asarray(vals, float)
    if len(v) == 0:
        n = len(d_grid)
        return np.full(n, np.nan), np.full(n, np.nan), np.full(n, np.nan)
    num = np.array([[x <= D for D in d_grid] for x in v], float)
    den = np.ones_like(num)
    return boot_ratio(num, den)


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default=None, help="only this profile (default: all found)")
    ap.add_argument("--min-di", type=float, default=50.0, help="dI_max_pct threshold for a detectable event (default 50, pick)")
    ap.add_argument("--discard-s", type=float, default=2.0, help="seconds dropped from the start of every stream (default 2)")
    ap.add_argument("--out", default="step5_out")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    found = {p: find_trials(p, args.profile) for p in ("tcp", "udp")}
    conds = sorted(set(found["tcp"]) | set(found["udp"]))
    if not conds:
        sys.exit("No results found. Run from the folder that holds tcp_sim/ and udp_sim/.")

    ontime_rows, detect_rows, event_all, summary = [], [], [], []
    curves = {}
    for (profile, loss) in conds:
        for proto in ("tcp", "udp"):
            trials = found[proto].get((profile, loss), [])
            data = []
            for n, folder in trials:
                tr = load_trial(folder, args.discard_s)
                if tr is None:
                    print("skipping %s: fewer than 10 rows" % folder)
                    continue
                data.append(tr)
                event_all.extend(event_rows(tr, proto, profile, loss, n))
            if not data:
                continue
            num, den, unit = frame_units(data, D_CURVE)
            p, lo, hi = boot_ratio(num, den)
            curves[(profile, loss, proto, "frames")] = (p, lo, hi)
            for D, a, b, c in zip(D_CURVE, p, lo, hi):
                ontime_rows.append([proto, profile, loss, D, "%.5f" % a, "%.5f" % b, "%.5f" % c, len(data), unit])
            sent = sum(t["sent"] for t in data)
            deliv = sum(t["delivered"] for t in data)
            lat_all = np.concatenate([(t["recv"] - t["t"]) * 1000.0 for t in data])
            s = {"proto": proto, "profile": profile, "loss": loss, "trials": len(data), "unit": unit, "sent": sent,
                 "delivery": deliv / sent, "p50": np.percentile(lat_all, 50), "p95": np.percentile(lat_all, 95),
                 "p99": np.percentile(lat_all, 99), "max": lat_all.max(),
                 "off_grid": sum(t["off_grid"] for t in data), "curve": dict(zip(D_CURVE, zip(p, lo, hi)))}
            ev = [r for r in event_all if r["protocol"] == proto and r["profile"] == profile and r["loss_pct"] == loss]
            s["events"] = len(ev)
            for metric, key in (("onset", "onset_latency_ms"), ("clearing", "clearing_latency_ms")):
                for subset, flt in (("all", lambda r: True), ("detectable", lambda r: r["dI_max_pct"] >= args.min_di)):
                    vals = [r[key] for r in ev if flt(r)]
                    pp, ll, hh = event_curve(vals, D_CURVE)
                    curves[(profile, loss, proto, metric, subset)] = (pp, ll, hh)
                    for D, a, b, c in zip(D_CURVE, pp, ll, hh):
                        detect_rows.append([proto, profile, loss, metric, subset, D, "%.5f" % a, "%.5f" % b, "%.5f" % c, len(vals)])
                    fin = [v for v in vals if np.isfinite(v)]
                    s["%s_%s" % (metric, subset)] = (len(vals), len(vals) - len(fin),
                                                      np.median(fin) if fin else float("nan"),
                                                      np.percentile(fin, 95) if fin else float("nan"),
                                                      dict(zip(D_CURVE, zip(pp, ll, hh))))
            summary.append(s)

    # ---- tables
    with open(os.path.join(args.out, "step5_ontime.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["protocol", "profile", "loss_pct", "D_ms", "ontime_frac", "ci_lo", "ci_hi", "n_trials", "bootstrap_unit"])
        w.writerows(ontime_rows)
    with open(os.path.join(args.out, "step5_event_detect.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["protocol", "profile", "loss_pct", "metric", "subset", "D_ms", "detected_frac", "ci_lo", "ci_hi", "n_events"])
        w.writerows(detect_rows)
    if event_all:
        with open(os.path.join(args.out, "step5_events.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(event_all[0].keys()))
            w.writeheader()
            w.writerows(event_all)

    # ---- readable summary
    lines = []
    for s in summary:
        lines.append("== %s | %s | loss %g%% | %d trial(s), bootstrap unit: %s%s" % (
            s["proto"].upper(), s["profile"], s["loss"], s["trials"], s["unit"],
            " (CI reflects within-run variation only)" if s["unit"] != "trial" else ""))
        lines.append("   frames sent %d, delivered %.2f%%; latency of delivered frames: P50 %.1f, P95 %.1f, P99 %.1f, max %.1f ms%s"
                     % (s["sent"], 100 * s["delivery"], s["p50"], s["p95"], s["p99"], s["max"],
                        ("; %d off-grid rows dropped" % s["off_grid"]) if s["off_grid"] else ""))
        cells = ["D=%d: %.1f%% [%.1f, %.1f]" % (D, 100 * s["curve"][D][0], 100 * s["curve"][D][1], 100 * s["curve"][D][2]) for D in D_TABLE]
        lines.append("   frames on time  " + " | ".join(cells))
        for metric in ("onset", "clearing"):
            for subset in ("all", "detectable"):
                n, missed, med, p95, cur = s["%s_%s" % (metric, subset)]
                if n == 0:
                    continue
                cells = ["D=%d: %.0f%% [%.0f, %.0f]" % (D, 100 * cur[D][0], 100 * cur[D][1], 100 * cur[D][2]) for D in D_TABLE]
                lines.append("   %-8s %-10s %d events, %d missed, median %.1f ms, P95 %.1f ms | %s"
                             % (metric, subset, n, missed, med, p95, " | ".join(cells)))
        lines.append("")
    text = "\n".join(lines)
    with open(os.path.join(args.out, "step5_summary.txt"), "w") as f:
        f.write(text + "\n")
    print(text)

    # ---- figure
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    colors = {"tcp": "#1f77b4", "udp": "#d62728"}
    for (suffix, xlim, xlog), profile in [(v, p) for v in (("", (0, 300), False), ("_wide", (30, 3000), True)) for p in sorted({c[0] for c in conds})]:
        losses = sorted({c[1] for c in conds if c[0] == profile})
        fig, axs = plt.subplots(len(losses), 3, figsize=(13, 3.2 * len(losses)), squeeze=False, sharex=True)
        for r, loss in enumerate(losses):
            for col, (key, title) in enumerate([("frames", "Frames on time"), ("onset", "Fault onset detected"),
                                                 ("clearing", "Fault clearing detected")]):
                ax = axs[r][col]
                for proto in ("tcp", "udp"):
                    k = (profile, loss, proto, "frames") if key == "frames" else (profile, loss, proto, key, "all")
                    if k not in curves:
                        continue
                    p, lo, hi = curves[k]
                    if key == "frames":      # tails matter here: plot the share NOT on time (late or lost) on a log axis
                        floor = 1e-3
                        ax.step(D_CURVE, np.maximum(100 * (1 - p), floor), where="post", color=colors[proto], label=proto.upper())
                        ax.fill_between(D_CURVE, np.maximum(100 * (1 - hi), floor), np.maximum(100 * (1 - lo), floor),
                                        step="post", color=colors[proto], alpha=0.2, linewidth=0)
                    else:
                        ax.step(D_CURVE, 100 * p, where="post", color=colors[proto], label=proto.upper())
                        ax.fill_between(D_CURVE, 100 * lo, 100 * hi, step="post", color=colors[proto], alpha=0.2, linewidth=0)
                ax.set_xlim(*xlim)
                if xlog:
                    ax.set_xscale("log")
                if key == "frames":
                    ax.set_yscale("log")
                    ax.set_ylim(1e-3, 120)
                else:
                    ax.set_ylim(0, 102)
                ax.set_title(("Frames late or lost" if key == "frames" else title) + ", loss %g%%" % loss, fontsize=10)
                if r == len(losses) - 1:
                    ax.set_xlabel("deadline D (ms)")
                if col == 0:
                    ax.set_ylabel("% of frames (log)" if False else "% (frames: late or lost, log)")
                ax.grid(alpha=0.3)
                if r == 0 and col == 0:
                    ax.legend(frameon=False)
        fig.suptitle("profile: %s (bands: 95%% bootstrap CI)" % profile)
        fig.tight_layout()
        fig.savefig(os.path.join(args.out, "step5_%s%s.png" % (profile, suffix)), dpi=150)
        plt.close(fig)
    print("\nwritten to %s/" % args.out)


if __name__ == "__main__":
    main()
