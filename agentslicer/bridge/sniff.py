"""Log MQTT traffic on a Bambu printer to learn what a slicer sends.

Subscribes to the request and report topics and writes every message that
is not a routine status push to a JSONL file. Read-only: publishes nothing.

Usage: uv run python -m agentslicer.bridge.sniff --out log.jsonl [--printer NAME] [--minutes 15]
"""

import argparse
import json
import ssl
import time
from pathlib import Path

import paho.mqtt.client as mqtt

ap = argparse.ArgumentParser()
ap.add_argument("--printer", help="name or serial in OrcaSlicer (default: Orca's selected one)")
ap.add_argument("--out", required=True, type=Path)
ap.add_argument("--minutes", type=float, default=15)
a = ap.parse_args()
from agentslicer.bridge import orca_printers  # noqa: E402

ip, serial, code = orca_printers.connection(a.printer)
log = a.out.open("a", encoding="utf-8")


def on_connect(c, _u, _f, rc, _p=None):
    print("connected", rc, flush=True)
    for t in (f"device/{serial}/request", f"device/{serial}/report"):
        r = c.subscribe(t)
        print("subscribe", t, r, flush=True)


def on_message(_c, _u, msg):
    try:
        data = json.loads(msg.payload)
    except ValueError:
        data = {"raw": msg.payload.decode(errors="replace")}
    p = data.get("print", {})
    # Skip routine status pushes; keep requests and command echoes.
    if msg.topic.endswith("/report") and p.get("command") == "push_status":
        return
    rec = {"t": time.strftime("%H:%M:%S"), "topic": msg.topic.rsplit("/", 1)[-1], "data": data}
    log.write(json.dumps(rec) + "\n")
    log.flush()
    cmd = next((v.get("command") for v in data.values() if isinstance(v, dict)), None)
    print(rec["t"], rec["topic"], cmd, flush=True)


c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
c.username_pw_set("bblp", code)
c.tls_set(cert_reqs=ssl.CERT_NONE)
c.tls_insecure_set(True)
c.on_connect, c.on_message = on_connect, on_message
c.connect(ip, 8883, keepalive=30)
c.loop_start()
time.sleep(a.minutes * 60)
c.loop_stop()
c.disconnect()
print("done", flush=True)
