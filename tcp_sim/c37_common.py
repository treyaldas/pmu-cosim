"""
Definitions shared by pmu.py and pdc.py, so both transports use exactly the same configuration.

Device modelled: Powerside microPMU, LOW LATENCY mode (datasheet TDS 880-000129 v5, 02/2026):
  streams 4 voltage phasors, 4 current phasors, frequency, 4 analog channels, IEEE C37.118.2-2011.

STATUS OF EACH SETTING
  CONFIRMED (datasheet / standard)
    - 8 phasors + frequency + 4 analog channels, no digital words
    - reporting rates 10, 12, 15, 20, 30, 60, 120 frames/s
    - default ports 4712 (TCP) and 4713 (UDP): IEEE C37.118.2-2011 Annex E.2
  ASSUMED
    - data format: 32-bit float, polar
    - phasor channel meaning: voltages L1, L2, L3, N and currents L1, L2, L3, N
    - analog channel content: WATTS, VARS, VA, PF (the datasheet's measured-parameter list)
    - station name, ID code, time base, nominal frequency
"""
import os
from synchrophasor.frame import ConfigFrame2

VALID_RATES = (10, 12, 15, 20, 30, 60, 120)

PMU_ID = 7734
PORTS = {"tcp": 4712, "udp": 4713}          # C37.118.2-2011 Annex E.2 defaults
FRAME_RATE = int(os.environ.get("PMU_FRAME_RATE", "120"))
if FRAME_RATE not in VALID_RATES:
    raise SystemExit("PMU_FRAME_RATE must be one of %s" % (VALID_RATES,))

# Fault timing and scenarios are in scenario.py (random, multi-event, seeded).

STAT = ("ok", True, "timestamp", False, False, False, 0, False, 0)

PHASOR_NAMES = ["V_L1", "V_L2", "V_L3", "V_N", "I_L1", "I_L2", "I_L3", "I_N"]   # <= 16 chars each
ANALOG_NAMES = ["WATTS", "VARS", "VA", "PF"]


def build_config():
    return ConfigFrame2(
        pmu_id_code=PMU_ID,
        time_base=1000000,
        num_pmu=1,
        station_name="BUS_1_PMU",
        id_code=PMU_ID,
        data_format=(True, True, True, True),                  # polar, 32-bit float (assumed)
        phasor_num=len(PHASOR_NAMES),
        analog_num=len(ANALOG_NAMES),
        digital_num=0,
        channel_names=PHASOR_NAMES + ANALOG_NAMES,
        ph_units=[(1, "v")] * 4 + [(1, "i")] * 4,              # (scale, type); scale unused for float
        an_units=[(1, "pow"), (1, "pow"), (1, "pow"), (1, "pow")],
        dig_units=[],
        f_nom=60,
        cfg_count=1,
        data_rate=FRAME_RATE
    )
