"""
Experiment runner. Runs the whole condition grid for TCP and UDP, one trial at a time, and keeps a recprd in results folder

    sudo python3 run_experiment.py --preset quick --dry-run     # list what would run and how long it takes
    sudo python3 run_experiment.py --preset quick               # 3 trials of 3 conditions
    sudo python3 run_experiment.py --preset main --trials 10    # the full grid
    sudo python3 run_experiment.py --preset main --resume       # (default) skip trials that already finished

Run it from this folder (the one that holds tcp_sim/ and udp_sim/, each with ieee13.dss copied)
"""
import argparse
import hashlib
import json
import os
import platform
import random
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "tcp_sim"))
import netprofile

# (profile, loss % or None for the profile's own value)
PRESETS = {
    "quick": [("lte", 1.0), ("lte", 5.0), ("lte_congested", None)],
    "main": [("lte", 0.5), ("lte", 1.0), ("lte", 2.0), ("lte", 5.0), ("lte", 10.0),
             ("lte_congested", None), ("ethernet_wan", None), ("ethernet", None)],
}
OVERHEAD_S = 25          # Mininet start/stop, PMU start-up, verification pings (about 20-30 s)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()[:16]


def run_cmd(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip().splitlines()[0]
    except Exception:
        return "unavailable"


def tcp_settings():
    keys = ["net.ipv4.tcp_congestion_control", "net.ipv4.tcp_retries2", "net.ipv4.tcp_slow_start_after_idle",
            "net.ipv4.tcp_sack", "net.ipv4.tcp_rmem", "net.ipv4.tcp_wmem"]
    return {k: run_cmd(["sysctl", "-n", k]) for k in keys}


def result_dir(proto, profile, loss, trial):
    p = netprofile.PROFILES[profile]
    L = p.loss_pct if loss is None else loss
    return os.path.join(HERE, "%s_sim" % proto, "results", profile, "loss%g" % L, "trial%d" % trial)


def finished(folder):
    return (os.path.exists(os.path.join(folder, "cosim_results.csv")) and os.path.exists(os.path.join(folder, "events.csv"))
            and not os.path.exists(os.path.join(folder, "TRIAL_FAILED.txt")))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--preset", choices=sorted(PRESETS), default="quick")
    ap.add_argument("--trials", type=int, default=None, help="trials per condition and protocol (quick: 3, main: 10)")
    ap.add_argument("--duration", type=int, default=75, help="seconds of stream per trial (default 75)")
    ap.add_argument("--seed", type=int, default=1, help="seed of trial 1; trial k uses seed + k - 1")
    ap.add_argument("--order-seed", type=int, default=1)
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--rate", type=int, default=120)
    ap.add_argument("--no-resume", action="store_true", help="rerun trials even if they already finished")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--manifest", default="experiment_manifest.json")
    args = ap.parse_args()
    trials = args.trials or (3 if args.preset == "quick" else 10)
    grid = list(PRESETS[args.preset])
    random.Random(args.order_seed).shuffle(grid)

    plan = []
    for profile, loss in grid:
        for k in range(1, trials + 1):
            for proto in ("tcp", "udp"):
                plan.append((proto, profile, loss, k))
    todo = [p for p in plan if args.no_resume or not finished(result_dir(*[p[0], p[1], p[2], p[3]]))]
    per = args.duration + OVERHEAD_S
    print("preset %s: %d conditions x %d trials x 2 protocols = %d runs; %d still to do; about %.1f h (%d s each, estimate)"
          % (args.preset, len(grid), trials, len(plan), len(todo), len(todo) * per / 3600.0, per))
    for profile, loss in grid:
        p = netprofile.PROFILES[profile]
        print("   %-13s loss %-6g %% (%s)" % (profile, p.loss_pct if loss is None else loss, "profile's own" if loss is None else "override"))
    if args.dry_run:
        return
    if os.geteuid() != 0:
        sys.exit("Mininet needs root: run with sudo.")
    for proto in ("tcp", "udp"):
        if not os.path.exists(os.path.join(HERE, "%s_sim" % proto, "ieee13.dss")):
            sys.exit("ieee13.dss missing in %s_sim/" % proto)

    code_files = {}
    for proto in ("tcp", "udp"):
        d = os.path.join(HERE, "%s_sim" % proto)
        for fn in sorted(os.listdir(d)):
            if fn.endswith((".py", ".dss")):
                code_files["%s_sim/%s" % (proto, fn)] = sha256(os.path.join(d, fn))
    manifest = {
        "preset": args.preset, "trials": trials, "duration_s": args.duration, "seed": args.seed, "order_seed": args.order_seed,
        "rate_fps": args.rate, "retries": args.retries, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
        "host": {"platform": platform.platform(), "python": platform.python_version(), "tc": run_cmd(["tc", "-V"]),
                 "mininet": run_cmd(["mn", "--version"]), "cpus": os.cpu_count(), "tcp_sysctl": tcp_settings()},
        "code_sha256_16": code_files,
        "profiles": {n: vars(netprofile.PROFILES[n]) for n in sorted({g[0] for g in grid})},
        "grid": [{"profile": a, "loss_pct": b} for a, b in grid], "runs": [],
    }

    mpath = os.path.join(HERE, args.manifest)
    if os.path.exists(mpath):                       # a rerun (resume) must not erase the record of the earlier invocation
        base, ext = os.path.splitext(mpath)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(os.path.getmtime(mpath)))
        shutil.copy2(mpath, "%s.%s%s" % (base, stamp, ext))

    def save():
        with open(os.path.join(HERE, args.manifest), "w") as f:
            json.dump(manifest, f, indent=2, default=str)

    t_start = time.time()
    for i, (proto, profile, loss, k) in enumerate(todo, 1):
        folder = result_dir(proto, profile, loss, k)
        os.makedirs(folder, exist_ok=True)
        cmd = ["python3", "topo_%s.py" % proto, "--profile", profile, "--duration", str(args.duration), "--rate", str(args.rate),
               "--seed", str(args.seed), "--first-trial", str(k), "--trials", "1"]
        if loss is not None:
            cmd += ["--loss", "%g" % loss]
        rec = {"protocol": proto, "profile": profile, "loss_pct": loss, "trial": k, "seed": args.seed + k - 1,
               "command": " ".join(cmd), "attempts": 0, "status": "pending", "folder": os.path.relpath(folder, HERE)}
        manifest["runs"].append(rec)
        for attempt in range(1, args.retries + 2):
            rec["attempts"] = attempt
            t0 = time.time()
            print("[%d/%d] %s %s loss=%s trial %d (attempt %d) ..." % (i, len(todo), proto.upper(), profile, "own" if loss is None else loss, k, attempt),
                  flush=True)
            marker = os.path.join(folder, "TRIAL_FAILED.txt")
            if os.path.exists(marker):
                os.remove(marker)                # from an earlier attempt; the new attempt decides again
            with open(os.path.join(folder, "run.log"), "w") as log:
                r = subprocess.run(cmd, cwd=os.path.join(HERE, "%s_sim" % proto), stdout=log, stderr=subprocess.STDOUT)
            rec["seconds"] = round(time.time() - t0, 1)
            rec["returncode"] = r.returncode
            if r.returncode == 0 and finished(folder):
                rec["status"] = "ok"
                break
            rec["status"] = "failed" if r.returncode != 0 else "trial_failed"
            print("    -> %s (see %s)" % (rec["status"], os.path.join(rec["folder"], "run.log")), flush=True)
            try:
                subprocess.run(["mn", "-c"], capture_output=True)   # clean up a half-started network before retrying
            except OSError:
                pass
        save()
        done = i
        eta = (time.time() - t_start) / done * (len(todo) - done) / 3600.0
        print("    -> %s in %.0f s; about %.1f h left" % (rec["status"], rec.get("seconds", 0), eta), flush=True)
    manifest["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    manifest["n_ok"] = sum(1 for r in manifest["runs"] if r["status"] == "ok")
    manifest["n_not_ok"] = len(manifest["runs"]) - manifest["n_ok"]
    save()
    print("\nDone: %d ok, %d not ok. Manifest: %s. Next: python3 step5_analysis.py" % (manifest["n_ok"], manifest["n_not_ok"], args.manifest))


if __name__ == "__main__":
    main()
