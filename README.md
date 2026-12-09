# PMU/PDC TCP vs UDP Co-Simulation (Mininet + OpenDSS, IEEE C37.118.2)

This repository is part of a Master's research project on the communication protocols used by phasor
measurement units (PMUs). A virtual PMU streams IEEE C37.118.2 synchrophasor frames to a phasor data
concentrator (PDC) across an emulated network in Mininet, once over TCP and once over UDP. The power
system side is the IEEE 13-bus distribution test feeder in OpenDSS. It supplies the voltage and current
phasors, including randomly scheduled faults, that the PMU reports.

The device modelled is a Powerside microPMU in Low Latency mode: 8 phasors, frequency, ROCOF and
4 analog channels, at 120 frames/s by default.

\---

## 1\. What you need

* **A Linux machine or VM with Mininet.** The simplest option is the official Mininet VM image
(Ubuntu 20.04) from https://mininet.org/download/, run in VirtualBox or VMware. This project was
developed and run there.
* **Python 3** (already on the Mininet VM).
* **Root access (sudo).** Mininet needs root to create virtual networks.
* **About 30 minutes** for the quick experiment, or about 4.5 hours for the full one.

> \*\*Check the VM clock first.\*\* If the VM was paused or restored from a snapshot, its clock may be
> days behind. Then `apt` fails with "Release file ... is not valid yet", and your results get wrong
> timestamps. Fix it with (use the current UTC time):
> ```bash
> sudo date -u -s "YYYY-MM-DD HH:MM:SS"
> ```

\---

## 2\. Download the code

```bash
git clone https://github.com/treyaldas/pmu-cosim.git
cd pmu-tcp-udp-cosim
```

If git isn't installed, run `sudo apt install git -y`. You can also click **Code -> Download ZIP**
on GitHub and unzip it in the VM.

\---

## 3\. Install the dependencies (one time)

From the top folder of the repository, run the setup script:

```bash
bash setup.sh
```

It installs everything the simulation needs: Mininet, OpenDSS (via Python), the `synchrophasor`
library for IEEE C37.118.2 frames, and the analysis packages. You only need to run it once per machine.
It may ask for your password.

When it finishes, check that the Python packages load as root, since the simulation runs with `sudo`:

```bash
sudo python3 -c "import opendssdirect, synchrophasor, numpy, matplotlib; print('OK')"
```

\---

## 4\. Repository layout

```
setup.sh              one-time install of all dependencies
tcp\_sim/              TCP version
  topo\_tcp.py         Mininet topology; starts the PMU and PDC and runs trials
  pmu.py              virtual PMU (sends C37.118.2 data frames)
  pdc.py              virtual PDC (receives frames, writes cosim\_results.csv)
  c37\_common.py       shared C37.118.2 configuration (channels, rate, ports)
  feeder.py           OpenDSS interface: normal and fault states of the feeder
  scenario.py         random, seeded fault schedule
  scheduler.py        frame timing (grid-aligned timestamps)
  netprofile.py       network profiles (ethernet, ethernet\_wan, lte, lte\_congested)
  outages.py          time-based link outages (packet loss model)
  analyze.py          per-trial analysis
  ieee13.dss          IEEE 13-bus feeder model
udp\_sim/              UDP version (same files; only topo\_udp.py differs from topo\_tcp.py)
run\_experiment.py     runs the whole experiment grid for both protocols
validate\_runs.py      checks every finished trial before analysis
step5\_analysis.py     TCP vs UDP analysis: tables and figures
```

Every file except the topology file is identical in `tcp\_sim/` and `udp\_sim/`. If you edit one,
copy it to the other folder so both protocols run the same code.

\---

## 5\. Run the simulation

Always run from the top folder of the repository (the one that holds `tcp\_sim/` and `udp\_sim/`).

**See what will run and how long it takes (nothing runs yet):**

```bash
sudo python3 run\_experiment.py --preset quick --dry-run
```

**Quick experiment** (LTE at 1% and 0.5% loss, plus congested LTE; 3 trials each, TCP and UDP;
about 30 minutes):

```bash
sudo python3 run\_experiment.py --preset quick
```

**Full experiment** (8 network conditions x 10 trials x 2 protocols = 160 runs, about 4.4 hours):

```bash
sudo python3 run\_experiment.py --preset main
```

Useful options: `--trials N`, `--duration SECONDS` (default 75), `--seed N` (default 1).
If a run is interrupted, run the same command again: finished trials are skipped.

**Run a single trial by hand** (from inside one protocol's folder):

```bash
cd tcp\_sim
sudo python3 topo\_tcp.py --profile lte --duration 75 --loss 1 --trials 1 --seed 1
```

\---

## 6\. Check the results, then analyze

```bash
python3 validate\_runs.py        # writes validation\_out/validation\_report.txt
python3 step5\_analysis.py       # writes step5\_out/ (tables and figures)
```

`validate\_runs.py` labels each trial FAIL, WARN or NOTE. Don't analyze trials marked FAIL; the
report prints the commands that set them aside so that `run\_experiment.py` can rerun them.

To analyze one network profile only: `python3 step5\_analysis.py --profile lte`

\---

## 7\. Where the output goes

|Location|Contents|
|-|-|
|`tcp\_sim/results/<profile>/loss<L>/trial<N>/` (and `udp\_sim/...`)|`cosim\_results.csv` (every received frame), `events.csv` (true fault times), `outages.csv`, `pmu.log`, `verification.txt`, `link\_stats.txt`, `network.json`, `run.log`|
|`experiment\_manifest.json`|settings, host details, code checksums and a record of every run|
|`validation\_out/`|validation report and per-trial checks|
|`step5\_out/`|`step5\_summary.txt`, `step5\_ontime.csv`, `step5\_event\_detect.csv`, `step5\_events.csv`, and figures `step5\_<profile>.png` / `step5\_<profile>\_wide.png`|

In each trial folder, `verification.txt` should show the network emulation active on both ends of the
link and no WARNING lines. If it has warnings, the network conditions were not applied.

\---

## 8\. Troubleshooting

|Problem|Fix|
|-|-|
|`Mininet needs root`|Run with `sudo`.|
|`ModuleNotFoundError`|Run `bash setup.sh` again (step 3) and check its output for errors.|
|`ieee13.dss missing in tcp\_sim/`|Put `ieee13.dss`, plus any files it redirects to, in both `tcp\_sim/` and `udp\_sim/`.|
|Mininet errors such as "File exists" or leftover interfaces after a crash|Run `sudo mn -c`, then try again.|
|`apt` says "Release file is not valid yet"|The VM clock is wrong; see the note in section 1.|
|A trial folder contains `TRIAL\_FAILED.txt`|Fewer than 10 frames arrived or no event list was written. Rerun `run\_experiment.py`; it repeats failed trials.|

\---

## 9\. Notes and limitations

* PMU and PDC run in the same VM and share one clock, so the measured latency doesn't depend on time
synchronization between machines.
* OpenDSS is quasi-static: faults appear as an instant step between frames, and the frequency
deviation during a fault is a fixed -0.8 Hz.
* Network profile values and their sources are documented in `netprofile.py`. Fault-scenario values are
documented in `scenario.py`.

