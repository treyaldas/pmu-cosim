"""
IEEE C37.118.2 PDC.   usage: python3 pdc.py <tcp|udp> <pmu_ip>

Identical logic for both transports: standard binary command frames (CFG-2, START, STOP),
the same data-frame validation, and the same CSV logging (recv_time taken as soon as a
complete frame / datagram is available). Only the socket layer differs.

The only protocol-dependent behaviour is application-level retransmission of CFG-2/START,
which UDP needs (a lost datagram is gone) and TCP does not (the stack retransmits).
"""
from synchrophasor.frame import CommandFrame, ConfigFrame2, DataFrame
import socket
import csv
import math
import time
import sys
import signal

from c37_common import PMU_ID, PORTS, build_config

if len(sys.argv) < 3 or sys.argv[1].lower() not in ("tcp", "udp"):
    sys.exit("usage: python3 pdc.py <tcp|udp> <pmu_ip>")
TRANSPORT = sys.argv[1].lower()
target_ip = sys.argv[2]
PORT = PORTS[TRANSPORT]


def handle_sigterm(signum, frame):
    raise KeyboardInterrupt()


signal.signal(signal.SIGTERM, handle_sigterm)


def ftype(raw):
    return (raw[1] >> 4) & 0x07        # 0 data, 1 header, 2 cfg1, 3 cfg2, 4 command, 5 cfg3


def cmd_bytes(name):
    return CommandFrame(pmu_id_code=PMU_ID, command=name).convert2bytes()


# ------------------------------ transports ------------------------------
class TcpLink:
    reliable = True

    def __init__(self, ip, port):
        self.sock = None
        for _ in range(20):                      # PMU may still be loading ieee13.dss
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.connect((ip, port))
                self.sock = s
                break
            except ConnectionRefusedError:
                s.close()
                time.sleep(0.5)
        if self.sock is None:
            sys.exit(f"Could not connect to PMU at {ip}:{port}")
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def send(self, data):
        self.sock.sendall(data)

    def _read(self, n):
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                return None
            out += chunk
        return out

    def recv(self):
        """One complete C37.118 frame, or None if the PMU closed the connection."""
        hdr = self._read(4)
        if hdr is None:
            return None
        body = self._read(int.from_bytes(hdr[2:4], "big") - 4)
        return None if body is None else hdr + body

    def close(self):
        self.sock.close()


class UdpLink:
    reliable = False

    def __init__(self, ip, port):
        self.addr = (ip, port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(1.0)

    def send(self, data):
        self.sock.sendto(data, self.addr)

    def recv(self):
        """One datagram; raises socket.timeout if nothing arrives within 1 s."""
        return self.sock.recvfrom(2048)[0]

    def close(self):
        self.sock.close()


link = TcpLink(target_ip, PORT) if TRANSPORT == "tcp" else UdpLink(target_ip, PORT)

# ------------------------------ configuration ------------------------------
cfg = None
CFG_ATTEMPTS = 1 if link.reliable else 15      # UDP: keep asking, a loss burst can swallow several requests in a row
for attempt in range(CFG_ATTEMPTS):
    link.send(cmd_bytes("cfg2"))
    while True:
        try:
            raw = link.recv()
        except socket.timeout:
            print(f"CFG-2 request {attempt + 1}/{CFG_ATTEMPTS} timed out", flush=True)
            break
        except ConnectionRefusedError:
            time.sleep(0.2)
            break
        if raw is None:
            sys.exit("PMU closed the connection before sending CFG-2")
        if ftype(raw) == 3:
            cfg = ConfigFrame2.convert2frame(raw)
            print(f"Received IEEE C37.118.2 CFG-2 frame over {TRANSPORT.upper()}", flush=True)
            break
    if cfg is not None:
        break
if cfg is None:
    print("Warning: no CFG-2 received, using built-in configuration.", flush=True)
    cfg = build_config()

link.send(cmd_bytes("start"))

csv_file = open("cosim_results.csv", "w", newline="")
writer = csv.writer(csv_file)
writer.writerow(["frame", "pmu_soc", "pmu_fracsec", "pdc_recv_time", "va_mag_V",
                 "va_ang_deg", "ia_mag_A", "freq_dev_Hz",
                 "frame_bytes", "vb_mag_V", "vc_mag_V", "vn_mag_V", "ib_mag_A", "ic_mag_A", "in_mag_A",
                 "watts", "vars", "va_apparent", "pf"])

# ------------------------------ data loop ------------------------------
try:
    count = 0
    start_retries = 0
    while True:
        try:
            raw = link.recv()
        except socket.timeout:
            if count == 0 and start_retries < 30:     # UDP only: START datagram may have been lost
                start_retries += 1
                link.send(cmd_bytes("start"))
            continue
        except ConnectionRefusedError:
            time.sleep(0.05)
            continue

        recv_time = time.time()
        if raw is None:
            break
        if len(raw) < 16 or raw[0] != 0xAA or ftype(raw) != 0:
            continue

        try:
            data = DataFrame.convert2frame(raw, cfg)
        except Exception as e:
            print(f"Dropping undecodable frame: {e}", flush=True)
            continue

        count += 1

        def flat(x):                      # num_pmu == 1: some versions nest the list once
            return x[0] if x and isinstance(x[0], list) else x

        phasors = flat(data.get_phasors())
        analog = flat(data.get_analog())
        va_mag, va_rad = phasors[0]
        ia_mag = phasors[4][0]

        freq = data.get_freq()
        freq_dev = freq[0] if isinstance(freq, list) else freq

        soc = data.get_soc()
        frasec = data.get_frasec()
        if isinstance(frasec, (tuple, list)):
            frasec = frasec[0]

        writer.writerow([count, soc, frasec, f"{recv_time:.6f}", f"{va_mag:.2f}",
                         f"{math.degrees(va_rad):.2f}", f"{ia_mag:.2f}", f"{freq_dev:.4f}",
                         len(raw), f"{phasors[1][0]:.2f}", f"{phasors[2][0]:.2f}", f"{phasors[3][0]:.2f}",
                         f"{phasors[5][0]:.2f}", f"{phasors[6][0]:.2f}", f"{phasors[7][0]:.2f}",
                         f"{analog[0]:.1f}", f"{analog[1]:.1f}", f"{analog[2]:.1f}", f"{analog[3]:.4f}"])
        csv_file.flush()

        if count % 15 == 0:
            print(f"[Frame {count:03d}] VA = {va_mag:7.1f} V | IA = {ia_mag:6.1f} A | dF = {freq_dev:+.3f} Hz",
                  flush=True)
except KeyboardInterrupt:
    pass
finally:
    try:
        link.send(cmd_bytes("stop"))
    except Exception:
        pass
    csv_file.close()
    link.close()
