"""
Unified IEEE C37.118.2 PMU (microPMU Low Latency mode).   usage: python3 pmu.py <tcp|udp> <bind_ip>

TCP and UDP run the exact same code path: same configuration frame, same data-frame
construction, same grid-aligned timestamps and frame schedule, same fault timing, and the
same standard C37.118.2 binary command frames (CFG-2 / START / STOP) from the PDC.
Only the socket layer (TcpServer vs UdpServer below) differs.

Faults: a random multi-event schedule (scenario.py) drawn from PMU_SEED over PMU_RUN_S seconds. At START the
PMU writes events.csv and events_meta.json (ground truth: onset, clearing, type, location, resistance) to
the working directory. Same seed = same schedule, for both transports.

    PMU_SEED=1 PMU_RUN_S=75 python3 pmu.py tcp 10.0.0.1
"""
import opendssdirect as dss
from synchrophasor.frame import DataFrame, CommandFrame
import os
import socket
import select
import math
import time
import signal
import sys

from c37_common import PMU_ID, PORTS, FRAME_RATE, STAT, build_config
from feeder import Feeder
from scheduler import FrameClock
import scenario

if len(sys.argv) < 2 or sys.argv[1].lower() not in ("tcp", "udp"):
    sys.exit("usage: python3 pmu.py <tcp|udp> [bind_ip]")
TRANSPORT = sys.argv[1].lower()
bind_ip = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
PORT = PORTS[TRANSPORT]


def _term(signum, frame):
    raise KeyboardInterrupt()


signal.signal(signal.SIGTERM, _term)
CMD_NAMES = {1: "stop", 2: "start", 3: "header", 4: "cfg1", 5: "cfg2", 6: "cfg3"}

SEED = int(os.environ.get("PMU_SEED", "1"))
RUN_S = float(os.environ.get("PMU_RUN_S", "75"))

dss.Text.Command("Redirect ieee13.dss")
cfg = build_config()
schedule = scenario.make_schedule(SEED, RUN_S)
feeder = Feeder()
feeder.precompute(scenario.unique_scenarios(schedule))   # all OpenDSS work happens here, before any frame is sent
fault_ms = [v for k, v in feeder.solve_ms.items() if k.startswith("fault:")]
print("OpenDSS solved: normal %.1f ms, %d fault states (mean %.1f ms), post-clear spread %.1e"
      % (feeder.solve_ms["normal"], len(fault_ms), (sum(fault_ms) / len(fault_ms)) if fault_ms else 0.0,
         feeder.cleared_dev), flush=True)
print("Schedule: seed %d, %.0f s, %d fault events" % (SEED, RUN_S, len(schedule)), flush=True)
for e in schedule:
    print("  event %d: %s  %.3f-%.3f s (%s, %.0f ms)" % (e["id"], e["scenario"]["id"], e["t_on_s"], e["t_off_s"],
                                                      e["class"], e["duration_s"] * 1000), flush=True)
print(f"Low Latency microPMU: {FRAME_RATE} frames/s, 8 phasors + freq + 4 analog, {TRANSPORT.upper()} port {PORTS[TRANSPORT]}", flush=True)



def split_frames(buf):
    """Cut complete C37.118 frames (SYNC + FRAMESIZE header) out of a TCP byte buffer."""
    frames = []
    while len(buf) >= 4:
        size = int.from_bytes(buf[2:4], "big")
        if size < 4:                     # corrupt header: drop what we have
            buf.clear()
            break
        if len(buf) < size:
            break
        frames.append(bytes(buf[:size]))
        del buf[:size]
    return frames


# ------------------------------ transports ------------------------------
class TcpServer:
    def __init__(self, ip, port):
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind((ip, port))
        self.srv.listen(1)
        self.cli = None
        self.buf = bytearray()
        print(f"TCP PMU waiting for connection on {ip}:{port}", flush=True)

    @property
    def has_peer(self):
        return self.cli is not None

    def poll(self, timeout):
        """Return (list of raw command frames, peer_dropped)."""
        socks = [self.srv] + ([self.cli] if self.cli else [])
        readable, _, _ = select.select(socks, [], [], timeout)
        frames, dropped = [], False
        for s in readable:
            if s is self.srv:
                conn, addr = self.srv.accept()
                if self.cli:
                    self.cli.close()
                    dropped = True
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # no Nagle batching of 30 fps frames
                self.cli, self.buf = conn, bytearray()
                print(f"Connection from {addr}", flush=True)
            elif s is self.cli:
                try:
                    data = s.recv(4096)
                except OSError:
                    data = b""
                if not data:
                    s.close()
                    self.cli = None
                    dropped = True
                    print("TCP client disconnected", flush=True)
                else:
                    self.buf += data
                    frames += split_frames(self.buf)
        return frames, dropped

    def send(self, data):
        try:
            self.cli.sendall(data)
        except OSError:
            self.cli.close()
            self.cli = None


class UdpServer:
    def __init__(self, ip, port):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((ip, port))
        self.peer = None
        print(f"UDP PMU listening on {ip}:{port}", flush=True)

    @property
    def has_peer(self):
        return self.peer is not None

    def poll(self, timeout):
        readable, _, _ = select.select([self.sock], [], [], timeout)
        if not readable:
            return [], False
        try:
            data, addr = self.sock.recvfrom(2048)
        except (ConnectionRefusedError, ConnectionResetError):   # ICMP port-unreachable after PDC exit
            return [], False
        self.peer = addr
        return [data], False

    def send(self, data):
        try:
            self.sock.sendto(data, self.peer)
        except (ConnectionRefusedError, ConnectionResetError, OSError):
            pass


link = TcpServer(bind_ip, PORT) if TRANSPORT == "tcp" else UdpServer(bind_ip, PORT)
print("READY", flush=True)

# ------------------------------ main loop ------------------------------
streaming = False
timeline = None
current_event = None        # event id whose fault is currently being reported
clock = None
n0 = 0                      # grid number of frame 0


def handle_command(raw):
    global streaming, timeline, current_event, clock, n0
    try:
        cmd = CommandFrame.convert2frame(raw).get_command()
    except Exception as e:
        print(f"Ignoring undecodable command frame: {e}", flush=True)
        return
    cmd = CMD_NAMES.get(cmd, cmd) if isinstance(cmd, int) else str(cmd).lower()
    print(f"Received command: [{cmd}]", flush=True)
    if cmd == "cfg2":
        link.send(cfg.convert2bytes())
    elif cmd == "start":
        if not streaming:                       # a retransmitted START must not restart the stream
            streaming = True
            clock = FrameClock(FRAME_RATE)
            n0 = clock.n
            timeline = scenario.Timeline(schedule, FRAME_RATE)
            current_event = None
            scenario.write_event_files(timeline, SEED, RUN_S, n0 / FRAME_RATE, feeder.metrics)
            print("Start sending (frame 0 stamped %.6f)" % (n0 / FRAME_RATE), flush=True)
    elif cmd == "stop":
        streaming = False


try:
    while True:
        timeout = clock.select_timeout() if (streaming and clock is not None) else 0.01
        frames, dropped = link.poll(timeout)
        if dropped:
            streaming = False
        for raw in frames:
            handle_command(raw)

        if streaming and link.has_peer:
            clock.spin()
            if not clock.due():
                continue

            k = clock.n - n0                         # frame number on the grid (skipped frames still count)
            stage, ev = timeline.state_at(k)
            if ev is not None and ev["id"] != current_event:
                current_event = ev["id"]
                print("EVENT %d ON  frame %d  %s" % (ev["id"], k, ev["scenario"]["id"]), flush=True)
            elif ev is None and current_event is not None:
                print("EVENT %d OFF frame %d" % (current_event, k), flush=True)
                current_event = None

            phasors, analog = feeder.get(stage, ev["scenario"]["id"] if ev else None)
            soc, frac = clock.stamp()
            df = DataFrame(
                pmu_id_code=PMU_ID,
                stat=STAT,
                phasors=phasors,
                freq=scenario.FAULT_FREQ_DEV_HZ if stage == "fault" else 0.0,
                dfreq=0.0,
                analog=analog,
                digital=[],
                cfg=cfg,
                soc=soc,
                # (frac,) not frac: synchrophasor's set_time() tests `if frasec:`, so a bare 0 (the first frame of every
                # second) is treated as 'not given' and replaced by the wall-clock fraction. A 1-tuple is always truthy.
                frasec=(frac,)
            )
            payload = df.convert2bytes()
            clock.sent_now(time.time())
            link.send(payload)
except KeyboardInterrupt:
    pass
finally:
    if clock is not None:
        print(clock.summary(), flush=True)
