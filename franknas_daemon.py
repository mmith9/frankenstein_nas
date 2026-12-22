#!/usr/bin/env python3
import ast
import json
import os
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import serial
from prometheus_client import Gauge, start_http_server
import shutil

# --- CONFIGURATION ---
TIMEOUT = 60
SERIAL_PORT = '/dev/ttyUSB0'
BAUDRATE = 115200
METRICS_PORT = 9800
CONTROL_PORT = 9801
POLL_INTERVAL = 10.0

PROM_DATA_DIR = '/var/lib/prometheus/metrics2'
PROM_USER = 'prometheus'

# --- PROMETHEUS METRICS ---
SUBSYSTEM_STATE = Gauge(
    'franken_subsystem_state',
    'Current power/bind state of NAS subsystems (1=ON, 0=OFF)',
    ['subsystem']
)
RAIL_VOLTAGE = Gauge(
    'franken_rail_voltage_volts',
    'Bus voltage measured by INA3221',
    ['rail']
)
RAIL_CURRENT = Gauge(
    'franken_rail_current_amps',
    'Shunt current measured by INA3221',
    ['rail']
)
RAIL_POWER = Gauge(
    'franken_rail_power_watts',
    'Calculated power draw per rail',
    ['rail']
)
TOTAL_ARRAY_POWER = Gauge(
    'franken_total_estimated_watts',
    'Total estimated storage subsystem power draw in Watts'
)
SPINUP_PEAK_AMPS = Gauge(
    'franken_spinup_peak_amps',
    'Most recent spin-up peak inrush current in Amps',
    ['target', 'rail']
)


class ESP32Bridge:
    def __init__(self, port=SERIAL_PORT, baud=BAUDRATE):
        self.lock = threading.Lock()
        self.ser = serial.Serial(port, baud, timeout=TIMEOUT)
        time.sleep(1.5)  # Initial boot settle only ONCE at daemon startup
        self.ser.reset_input_buffer()

    def send(self, cmd_str: str):
        with self.lock:
            self.ser.reset_input_buffer()
            self.ser.write(f"{cmd_str}\n".encode('utf-8'))
            while True:
                raw = self.ser.readline()
                if not raw:
                    raise TimeoutError(f"Timeout waiting for ESP32 response to {cmd_str}")
                line = raw.decode('utf-8', errors='replace').strip()
                if line.startswith("__RESP__:"):
                    _, status, data_str = line.split(":", 2)
                    return status, ast.literal_eval(data_str)


def backfill_spinup_to_prometheus(target: str, start_epoch_sec: float, samples: list):
    """Writes OpenMetrics samples with millisecond timestamps and imports a TSDB block."""
    if not samples:
        return

    lines = [
        "# HELP franken_spinup_waveform_amps High-resolution inrush current curve during power-on",
        "# TYPE franken_spinup_waveform_amps gauge",
    ]

#    print(samples)
    for row in samples:
        offset_ms = row[0]
        ts_sec = start_epoch_sec + (offset_ms / 1000.0)
        if target == "hba" and len(row) >= 3:
            lines.append(f'franken_spinup_waveform_amps{{target="hba",rail="19_5v_brick"}} {row[1]} {ts_sec:.3f}')
            lines.append(f'franken_spinup_waveform_amps{{target="hba",rail="hba_3_3v"}} {row[2]} {ts_sec:.3f}')
        elif target == "hdd1" and len(row) >= 3:
            lines.append(f'franken_spinup_waveform_amps{{target="hdd1",rail="12v"}} {row[1]} {ts_sec:.3f}')
            lines.append(f'franken_spinup_waveform_amps{{target="hdd1",rail="5v"}} {row[2]} {ts_sec:.3f}')
        elif len(row) >= 2:
            lines.append(f'franken_spinup_waveform_amps{{target="{target}",rail="12v"}} {row[1]} {ts_sec:.3f}')

    lines.append("# EOF\n")
    om_payload = "\n".join(lines)

#    print(om_payload)

    with tempfile.TemporaryDirectory() as tmpdir:
        om_path = os.path.join(tmpdir, "spinup.om")
        with open(om_path, "w", encoding="utf-8") as f:
            f.write(om_payload)

        # Create TSDB block in tmpdir, chown to prometheus, and move into Prometheus data dir
        subprocess.run(
            ["promtool", "tsdb", "create-blocks-from", "openmetrics", om_path, tmpdir],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        for entry in os.listdir(tmpdir):
            src = os.path.join(tmpdir, entry)
            if os.path.isdir(src):
                subprocess.run(["chown", "-R", f"{PROM_USER}:{PROM_USER}", src], check=True)
                tgt = os.path.join(PROM_DATA_DIR, entry)
#                print("Moving spinup data")
#                print(src)
#                print(tgt)
                shutil.move(src, tgt)
                subprocess.run(["chown", "-R", f"{PROM_USER}:{PROM_USER}", tgt], check=True)


def update_telemetry(bridge: ESP32Bridge):
    st_pins, pins = bridge.send("POLL_STATES")
    if st_pins == "OK":
        for k, v in pins.items():
            SUBSYSTEM_STATE.labels(subsystem=k).set(float(v))

    st_va, data = bridge.send("POLL_VA")
    if st_va != "OK" or st_pins != "OK":
        return

    rails = [
        ("19_5v_brick", data["v_19_5v_brick"], data["c_19_5v_brick"]),
        ("hba_3_3v",    data["v_hba_3_3v"],    data["c_hba_3_3v"]),
        ("hdd_b1_12v",  data["v_hdd_b1_12v"],  data["c_hdd_b1_12v"]),
        ("hdd_b1_5v",   data["v_hdd_b1_5v"],   data["c_hdd_b1_5v"]),
        ("hdd_b2_12v",  data["v_hdd_b2_12v"],  data["c_hdd_b2_12v"]),
        ("hdd_b3_12v",  data["v_hdd_b3_12v"],  data["c_hdd_b3_12v"]),
        ("hdd_b4_12v",  data["v_hdd_b4_12v"],  data["c_hdd_b4_12v"]),
    ]

    for name, v, c in rails:
        RAIL_VOLTAGE.labels(rail=name).set(v)
        RAIL_CURRENT.labels(rail=name).set(c)
        RAIL_POWER.labels(rail=name).set(round(v * c, 3))

    # Match nas.py total wattage estimation
    p_psu = 5.0 if pins.get("atx_psu") == 1 else 0.0
    p_19 = data["v_19_5v_brick"] * data["c_19_5v_brick"]
    p_33 = data["v_hba_3_3v"] * data["c_hba_3_3v"]
    p_b1 = (data["v_hdd_b1_12v"] * data["c_hdd_b1_12v"]) + (data["v_hdd_b1_5v"] * data["c_hdd_b1_5v"])
    p_b2 = data["v_hdd_b2_12v"] * data["c_hdd_b2_12v"]
    if p_b2 > 1.0:
        p_b2 *= 1.4
    p_b3 = data["v_hdd_b3_12v"] * data["c_hdd_b3_12v"]
    if p_b3 > 1.0:
        p_b3 *= 1.4
    p_b4 = 18.0 if pins.get("hdd_4") == 1 else 0.0

    TOTAL_ARRAY_POWER.set(round(p_19 + p_33 + p_b1 + p_b2 + p_b3 + p_b4 + p_psu, 2))


def poll_loop(bridge: ESP32Bridge):
    while True:
        try:
            update_telemetry(bridge)
        except Exception as e:
            print(f"[poll_loop] error: {e}", flush=True)
        time.sleep(POLL_INTERVAL)


def make_control_handler(bridge: ESP32Bridge):
    class ControlHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return  # Keep journald clean

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            cmd = body.get("cmd", "")

            try:
                t_start = time.time()
                status, data = bridge.send(cmd)

                # Record spin-up peaks & backfill high-res waveform if present
                if cmd.startswith("SWITCH:") and cmd.endswith(":1") and isinstance(data, dict):
                    target = cmd.split(":")[1]
                    if "peak_current_12" in data:
                        SPINUP_PEAK_AMPS.labels(target=target, rail="12v").set(data["peak_current_12"])
                    if "peak_current_5" in data:
                        SPINUP_PEAK_AMPS.labels(target=target, rail="5v").set(data["peak_current_5"])
                    if "peak_current_195" in data:
                        SPINUP_PEAK_AMPS.labels(target=target, rail="19_5v_brick").set(data["peak_current_195"])
                    if "peak_current_33" in data:
                        SPINUP_PEAK_AMPS.labels(target=target, rail="hba_3_3v").set(data["peak_current_33"])

                    samples = data.pop("samples", None)
#                    print(f"{samples=}")
                    if samples:
                        threading.Thread(
                            target=backfill_spinup_to_prometheus,
                            args=(target, t_start, samples),
                            daemon=True
                        ).start()

                resp = json.dumps({"status": status, "data": data}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp)
            except Exception as e:
                err = json.dumps({"status": "ERROR", "data": {"msg": str(e)}}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(err)

    return ControlHandler


if __name__ == "__main__":
    bridge = ESP32Bridge()
    start_http_server(METRICS_PORT)
    threading.Thread(target=poll_loop, args=(bridge,), daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", CONTROL_PORT), make_control_handler(bridge))
    print(f"franken_daemon active: metrics=:{METRICS_PORT}, control=127.0.0.1:{CONTROL_PORT}", flush=True)
    server.serve_forever()
