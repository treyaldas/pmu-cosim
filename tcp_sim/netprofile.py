#!/usr/bin/env python3
"""
Network profiles for the s1-s2 ("WAN") link of the PMU -> PDC topology (step 4).

No Mininet or socket code here, so everything can be checked without root:

    python3 netprofile.py                       # table of every profile at 120 fps, 75 s runs
    python3 netprofile.py --rate 60 --duration 120

Each profile fixes five numbers for the s1-s2 link (the h1-s1 and s2-h2 links are the same in every profile):
  delay_ms    mean one-way delay added by the link
  jitter_ms   standard deviation of the per-packet delay (netem "distribution normal")
  loss_pct    long-run loss probability, per direction
  burst_ms    mean duration of a loss burst; 0 = independent (Bernoulli) loss
  bw_mbps     link rate

Where each value comes from is in README.md ("Network profiles (step 4)") and in
claude/network_profile_parameters.md in the Project. Short version:
  ethernet        utility fibre / switched Ethernet or MPLS inside one utility network
  ethernet_wan    routed utility WAN, delay model of Blair et al. 2019
  lte             public 4G LTE, normal day (Derviskadic et al. 2018 field trial)
  lte_congested   the same LTE network on its two worst days (Nov 14-15, 2016)
"""
import argparse
import math
from dataclasses import dataclass

EDGE_DELAY_MS = 1.0     # h1-s1 and s2-h2, same in every profile (substation / control-room LAN hop)
EDGE_BW_MBPS = 100      # microPMU Ethernet port is 10/100 (datasheet)
FRAME_BYTES = 106       # C37.118.2 Low Latency data frame (c37_common.py)


@dataclass(frozen=True)
class Profile:
    name: str
    label: str
    bw_mbps: float
    delay_ms: float
    jitter_ms: float
    loss_pct: float
    burst_ms: float


PROFILES = {
    p.name: p for p in (
        Profile("ethernet",      "utility Ethernet / MPLS fibre", 100.0,  1.0, 0.0, 0.0,    0.0),
        Profile("ethernet_wan",  "routed utility WAN",            100.0, 11.0, 2.0, 0.0,    0.0),
        Profile("lte",           "public 4G LTE, normal",           6.0, 33.0, 3.0, 0.0035, 100.0),
        Profile("lte_congested", "public 4G LTE, congested",        6.0, 83.0, 3.0, 0.67,   100.0),
    )
}


def _num(x, digits=10):
    """Fixed-point text with no exponent (tc parses plain decimals), trailing zeros removed."""
    s = ("%." + str(digits) + "f") % x
    return s.rstrip("0").rstrip(".") if "." in s else s


def mean_burst_frames(burst_ms, rate):
    return burst_ms / 1000.0 * rate


def gilbert_params(loss_pct, burst_ms, rate):
    """
    Simple Gilbert model (netem "loss gemodel p r": loss probability 100% in the bad state, 0% in the good one).
      r = P(bad -> good) = 1 / (mean burst length in frames)
      p = P(good -> bad), chosen so the long-run loss is loss_pct:  loss = p / (p + r)
    Returns (p, r) as fractions, or None when the mean burst is about one frame (then loss is independent).
    """
    n = mean_burst_frames(burst_ms, rate)
    if loss_pct <= 0 or n <= 1.05:
        return None
    L = loss_pct / 100.0
    r = 1.0 / n
    p = L * r / (1.0 - L)
    return p, r


def netem_args(profile, rate, loss_pct=None, burst_ms=None, seed=None):
    """The arguments that follow 'tc qdisc ... netem' for this profile. loss_pct / burst_ms override the profile."""
    L = profile.loss_pct if loss_pct is None else loss_pct
    B = profile.burst_ms if burst_ms is None else burst_ms
    parts = []
    if profile.jitter_ms > 0:
        parts.append("delay %sms %sms distribution normal" % (_num(profile.delay_ms, 3), _num(profile.jitter_ms, 3)))
    else:
        parts.append("delay %sms" % _num(profile.delay_ms, 3))
    if L > 0:
        ge = gilbert_params(L, B, rate)
        if ge:
            parts.append("loss gemodel %s%% %s%%" % (_num(100 * ge[0]), _num(100 * ge[1])))
        else:
            parts.append("loss random %s%%" % _num(L))
    if seed is not None:
        parts.append("seed %d" % seed)       # netem's own random number generator (tc-netem(8)); makes drops repeatable
    return " ".join(parts)


def _tail(z):
    """P(Z > z) for a standard normal Z."""
    return 0.5 * math.erfc(z / math.sqrt(2.0))


def describe(profile, rate, duration, loss_pct=None, burst_ms=None):
    """Expected behaviour of a profile at a given reporting rate: what verification and analysis compare against."""
    L = profile.loss_pct if loss_pct is None else loss_pct
    B = profile.burst_ms if burst_ms is None else burst_ms
    spacing = 1000.0 / rate
    sd = profile.jitter_ms
    one_way = profile.delay_ms + 2 * EDGE_DELAY_MS
    d = {
        "one_way_mean_ms": one_way,
        "one_way_sd_ms": sd,
        "one_way_p05_ms": one_way - 1.645 * sd,
        "one_way_p95_ms": one_way + 1.645 * sd,
        "rtt_mean_ms": 2 * one_way,
        "rtt_sd_ms": sd * math.sqrt(2.0),
        "frame_spacing_ms": spacing,
    }
    # Packets i and i+k swap places when their delays differ by more than k frame spacings.
    # The difference of two independent delays has standard deviation sd * sqrt(2).
    if sd > 0:
        d["reorder_adjacent"] = _tail(spacing / (sd * math.sqrt(2.0)))
        d["reorder_depth3"] = _tail(3 * spacing / (sd * math.sqrt(2.0)))
    else:
        d["reorder_adjacent"] = d["reorder_depth3"] = 0.0
    frames = rate * duration
    n = mean_burst_frames(B, rate)
    d["loss_pct"] = L
    d["roundtrip_loss_pct"] = 100.0 * (1.0 - (1.0 - L / 100.0) ** 2)
    d["mean_burst_frames"] = n if (L > 0 and n > 1.05) else 1.0
    d["frames_lost_expected"] = frames * L / 100.0
    d["bursts_expected"] = d["frames_lost_expected"] / d["mean_burst_frames"]
    # offered load: frame + UDP/IP/Ethernet (28 + 14) or TCP/IP/Ethernet (40 + 14), ignoring TCP options and ACKs
    d["load_udp_kbps"] = (FRAME_BYTES + 42) * 8 * rate / 1000.0
    d["load_tcp_kbps"] = (FRAME_BYTES + 54) * 8 * rate / 1000.0
    d["load_pct_of_link"] = 100.0 * d["load_tcp_kbps"] / (profile.bw_mbps * 1000.0)
    return d


def main():
    ap = argparse.ArgumentParser(description="Print the netem settings and expected behaviour of every profile")
    ap.add_argument("--rate", type=int, default=120)
    ap.add_argument("--duration", type=int, default=75)
    a = ap.parse_args()
    for p in PROFILES.values():
        d = describe(p, a.rate, a.duration)
        print("=" * 78)
        print("%-14s %s" % (p.name, p.label))
        print("  s1-s2 link: %g Mbit/s, delay %g ms, jitter (sd) %g ms, loss %g%% per direction, mean burst %g ms"
              % (p.bw_mbps, p.delay_ms, p.jitter_ms, p.loss_pct, p.burst_ms))
        print("  netem:      %s" % netem_args(p, a.rate))
        print("  whole path: one-way mean %.1f ms (link + 2 x %g ms edge), 5th-95th pct %.1f-%.1f ms, RTT %.1f ms (sd %.2f ms)"
              % (d["one_way_mean_ms"], EDGE_DELAY_MS, d["one_way_p05_ms"], d["one_way_p95_ms"], d["rtt_mean_ms"], d["rtt_sd_ms"]))
        print("  reordering at %d fps (spacing %.2f ms): adjacent %.2f%%, 3 or more places %.1e"
              % (a.rate, d["frame_spacing_ms"], 100 * d["reorder_adjacent"], d["reorder_depth3"]))
        if p.loss_pct > 0:
            print("  loss: %.4g%% per direction (%.4g%% round trip); mean burst %.1f frames; in a %d s run: %.1f frames lost, %.2f bursts"
                  % (d["loss_pct"], d["roundtrip_loss_pct"], d["mean_burst_frames"], a.duration, d["frames_lost_expected"], d["bursts_expected"]))
        else:
            print("  loss: none (use --loss to sweep it)")
        print("  load: %.0f kbit/s UDP, %.0f kbit/s TCP = %.1f%% of the link" % (d["load_udp_kbps"], d["load_tcp_kbps"], d["load_pct_of_link"]))


if __name__ == "__main__":
    main()
