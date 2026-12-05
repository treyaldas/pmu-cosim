"""
OpenDSS feeder -> the 12 values a Low Latency microPMU reports.

  8 phasors : V_L1 V_L2 V_L3 V_N  I_L1 I_L2 I_L3 I_N      (magnitude, radians)
  4 analogs : WATTS VARS VA PF

Mapping used (all ASSUMED, see c37_common.py):
  - L1/L2/L3 voltages : bus 671, nodes 1/2/3, line-to-ground, primary volts (rms)
  - L1/L2/L3 currents : line 632-671, terminal at 632, primary amps (rms)   [as in the original setup]
  - V_N and I_N       : residual = phasor sum of the three phase quantities (the model has no
                        neutral conductor, so there is no true neutral-to-earth voltage)
  - WATTS, VARS, VA   : per-phase sums using the datasheet definitions
                        (P = sum |V||I|cos(dTheta), Q = sum |V||I|sin(dTheta), S = sum |V||I|), PF = P/S

REAL-TIME SAFETY: OpenDSS is never called while frames are being sent. precompute() solves, once at
start-up, the normal state and one fault state for every distinct scenario in the run's schedule (see
scenario.py), and the PMU then just switches between the stored results. This is equivalent to solving
per frame for a quasi-static model, but removes millisecond-scale solver time from the 8.3 ms frame period.
The "cleared" state differs slightly from "normal" (regulator taps move during the fault), so it is stored
separately; it is taken after the first scenario, and every later scenario must return to it (the largest
deviation is kept in cleared_dev and checked by check_timing.py).

Fault models (OpenDSS Fault objects; r is the resistance named in scenario.py):
  SLG  Bus1=<bus>.<node> phases=1                 one phase to ground
  LL   Bus1=<bus>.<n1> Bus2=<bus>.<n2> phases=1   between two phases
  DLG  Bus1=<bus>.<n1>.<n2> phases=2              two phases, each to ground
  3PH  Bus1=<bus> phases=3                        three phases, each to ground (the original model)
These commands follow the OpenDSS Fault documentation but have only been run against a stand-in here:
check_timing.py runs every scenario in your OpenDSS and reports any that fail or show no change.
"""
import cmath
import math
import time
import opendssdirect as dss

LINE = "Line.632671"
BUS = "671"
NODE = {"A": 1, "B": 2, "C": 3}


def fault_command(name, sc):
    """OpenDSS command that creates (and enables) fault object `name` for scenario `sc`."""
    bus, r, t = sc["bus"], sc["r"], sc["type"]
    n = [NODE[c] for c in sc["phases"]]
    if t == "SLG":
        return "New Fault.%s Bus1=%s.%d phases=1 r=%g" % (name, bus, n[0], r)
    if t == "LL":
        return "New Fault.%s Bus1=%s.%d Bus2=%s.%d phases=1 r=%g" % (name, bus, n[0], bus, n[1], r)
    if t == "DLG":
        return "New Fault.%s Bus1=%s.%d.%d phases=2 r=%g" % (name, bus, n[0], n[1], r)
    if t == "3PH":
        return "New Fault.%s Bus1=%s phases=3 r=%g" % (name, bus, r)
    raise ValueError("unknown fault type %r" % t)


def _read_once():
    dss.Solution.Solve()
    dss.Circuit.SetActiveBus(BUS)
    vma = dss.Bus.VMagAngle()
    nodes = list(dss.Bus.Nodes())
    v = {}
    for k, n in enumerate(nodes):
        if n in (1, 2, 3):
            v[n] = cmath.rect(vma[2 * k], math.radians(vma[2 * k + 1]))
    if sorted(v) != [1, 2, 3]:
        raise RuntimeError("bus %s does not expose nodes 1,2,3 (found %s)" % (BUS, nodes))

    dss.Circuit.SetActiveElement(LINE)
    cma = dss.CktElement.CurrentsMagAng()
    if len(cma) < 6:
        raise RuntimeError("%s returned fewer than 3 phase currents" % LINE)
    i = [cmath.rect(cma[2 * k], math.radians(cma[2 * k + 1])) for k in range(3)]   # terminal 1, phases A,B,C
    return [v[1], v[2], v[3]], i


def _settle(max_iter=10, tol=1e-3):
    """Solve repeatedly until values stop changing (regulator taps need a few iterations)."""
    prev = None
    for _ in range(max_iter):
        v, i = _read_once()
        cur = [abs(x) for x in v + i]
        if prev is not None and max(abs(a - b) for a, b in zip(cur, prev)) < tol:
            break
        prev = cur
    return v, i


def _build(v, i):
    vn = sum(v)
    inn = sum(i)
    allp = v + [vn] + i + [inn]
    phasors = [(abs(z), cmath.phase(z)) for z in allp]

    p = q = s = 0.0
    for vz, iz in zip(v, i):
        mag = abs(vz) * abs(iz)
        d = cmath.phase(vz) - cmath.phase(iz)
        p += mag * math.cos(d)
        q += mag * math.sin(d)
        s += mag
    pf = p / s if s > 0 else 0.0
    return phasors, [p, q, s, pf]


def flatten(state):
    """12 numbers in channel order, for comparisons."""
    phasors, analog = state
    return [m for m, _ in phasors] + [a for _, a in phasors] + list(analog)


def _rel_change_pct(a, b):
    return abs(a - b) / max(abs(b), 1e-9) * 100.0


def step_metrics(normal, fault):
    """Largest relative change in voltage magnitude and in current magnitude, fault vs normal, in percent
    (phases A, B, C only). Ground truth for how visible an event is; step 5 decides what counts as detected."""
    pn, pf = normal[0], fault[0]
    dv = max(_rel_change_pct(pf[k][0], pn[k][0]) for k in (0, 1, 2))
    di = max(_rel_change_pct(pf[k][0], pn[k][0]) for k in (4, 5, 6))
    return {"dV_max_pct": dv, "dI_max_pct": di}


class Feeder:
    def __init__(self):
        self.states = {}
        self.solve_ms = {}            # state name -> milliseconds spent solving it
        self.metrics = {}             # scenario id -> {"dV_max_pct", "dI_max_pct"}
        self.cleared_dev = 0.0        # largest relative deviation of a post-clear state from the reference
        self._fault_name = {}         # scenario id -> OpenDSS fault object name
        self.failed = {}              # scenario id -> error text (only filled when precompute(strict=False))

    def _state(self, name):
        t0 = time.perf_counter()
        v, i = _settle()
        st = _build(v, i)
        self.solve_ms[name] = (time.perf_counter() - t0) * 1000.0
        return st

    def precompute(self, scenarios, strict=True):
        """Solve normal, then each scenario's fault state and its post-clear state. Call before streaming
        starts. `scenarios` is a list of dicts from scenario.py (distinct ids). With strict=False a scenario
        that raises is recorded in self.failed and skipped (check_timing.py uses this to test all of them)."""
        dss.Circuit.SetActiveBus(BUS)
        normal = self._state("normal")
        self.states = {"normal": normal, "cleared": normal}
        reference = None
        for k, sc in enumerate(scenarios):
            name = "F%d" % (k + 1)
            try:
                if dss.Circuit.SetActiveBus(sc["bus"]) < 0:
                    raise RuntimeError("bus %s (scenario %s) does not exist in the circuit" % (sc["bus"], sc["id"]))
                self._fault_name[sc["id"]] = name
                dss.Text.Command(fault_command(name, sc))
                fault = self._state("fault:" + sc["id"])
                dss.Text.Command("Fault.%s.enabled=no" % name)
                cleared = self._state("cleared:" + sc["id"])
            except Exception as e:                      # noqa: BLE001 (any OpenDSS error)
                if strict:
                    raise
                self.failed[sc["id"]] = str(e)
                continue
            self.states["fault:" + sc["id"]] = fault
            self.metrics[sc["id"]] = step_metrics(normal, fault)
            if reference is None:
                reference = cleared
                self.states["cleared"] = cleared
            else:
                a, b = flatten(reference), flatten(cleared)
                dev = max(abs(x - y) / max(abs(x), 1e-9) for x, y in zip(a, b))
                self.cleared_dev = max(self.cleared_dev, dev)

    def repeat_cycle(self, sid):
        """Re-run one scenario's fault and clear in OpenDSS (validation only) and return the states."""
        name = self._fault_name[sid]
        dss.Text.Command("Fault.%s.enabled=yes" % name)
        fault = self._state("fault2")
        dss.Text.Command("Fault.%s.enabled=no" % name)
        cleared = self._state("cleared2")
        return {"fault": fault, "cleared": cleared}

    def get(self, stage, sid=None):
        """stage "normal" | "cleared" | "fault" (then sid names the scenario)."""
        return self.states["fault:" + sid] if stage == "fault" else self.states[stage]
