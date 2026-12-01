"""Live print monitor: one persistent MQTT connection, an event log and camera frames.

The printer pushes partial status updates; they are merged into one state dict.
Events are appended to <dir>/events.jsonl and kept in memory with a sequence
number so an agent can poll "what happened since seq N".
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from .bambu import STAGES, Printer, summarize


def _merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


class Monitor:
    PAUSE_STEPS = {k for k, v in STAGES.items() if v.lower().startswith("pause")}

    def __init__(self, printer: Printer, out_dir: Path, frame_every_layers: int = 10,
                 frame_every_s: int = 300):
        self.pr = printer
        self.dir = out_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.frame_every_layers = frame_every_layers
        self.frame_every_s = frame_every_s
        self.state: dict = {}
        self.events: list[dict] = []
        self.seq = 0
        self.lock = threading.Lock()
        self.client = None
        self.started = time.time()
        self.last_frame_t = 0.0
        self.last_frame_layer = -1
        self._frame_busy = threading.Lock()
        self._prev: dict = {}
        self.connected = False

    # ---- lifecycle ----
    def start(self) -> None:
        c = self.pr._client()
        c.on_connect = self._on_connect
        c.on_message = self._on_message
        c.on_disconnect = self._on_disconnect
        c.reconnect_delay_set(2, 30)
        c.connect_async(self.pr.ip, 8883, keepalive=30)
        c.loop_start()
        self.client = c
        self._event("monitor_started", {})

    def stop(self) -> None:
        if self.client:
            self.client.loop_stop()
            self.client.disconnect()
            self.client = None
        self._event("monitor_stopped", {})

    def _on_connect(self, c, _u, _f, rc, _p=None):
        if rc != 0:
            self._event("connect_failed", {"rc": str(rc)})
            return
        self.connected = True
        c.subscribe(f"device/{self.pr.serial}/report")
        c.publish(f"device/{self.pr.serial}/request",
                  json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}))

    def _on_disconnect(self, *_a):
        self.connected = False
        self._event("disconnected", {})

    def _on_message(self, _c, _u, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        p = data.get("print")
        if not isinstance(p, dict) or p.get("command") not in (None, "push_status"):
            return
        with self.lock:
            _merge(self.state, {"print": p})
            snap = summarize(self.state)
        self._detect(snap)

    # ---- events ----
    def _event(self, kind: str, data: dict) -> None:
        with self.lock:
            self.seq += 1
            ev = {"seq": self.seq, "t": time.strftime("%H:%M:%S"), "event": kind, **data}
            self.events.append(ev)
            self.events = self.events[-500:]
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(ev) + "\n")

    def _detect(self, s: dict) -> None:
        prev, self._prev = self._prev, s
        layer = (s.get("layer") or [None, None])[0]
        if s.get("state") != prev.get("state"):
            self._event("state", {"from": prev.get("state"), "to": s.get("state"),
                                  "file": s.get("file")})
            if s.get("state") in ("FINISH", "FAILED") and prev.get("state"):
                self._grab(layer, reason=s["state"].lower())
        if s.get("step") != prev.get("step") and s.get("step"):
            self._event("step", {"step": s["step"]})
        if s.get("print_error") != prev.get("print_error") and s.get("print_error"):
            self._event("error", {"code": s["print_error"]})
        if s.get("errors") != prev.get("errors") and s.get("errors"):
            self._event("hms", {"hms": s["errors"]})
        if layer is not None and layer != (prev.get("layer") or [None])[0]:
            if layer >= 1 and (layer == 1 or layer % 10 == 0):
                self._event("layer", {"layer": layer, "of": s["layer"][1],
                                      "progress_pct": s.get("progress_pct"),
                                      "remaining_min": s.get("remaining_min")})
            if s.get("state") == "RUNNING" and layer >= 1 and (
                    self.last_frame_layer < 0 or layer - self.last_frame_layer >= self.frame_every_layers):
                self._grab(layer, reason="layer")
        if s.get("state") == "RUNNING" and time.time() - self.last_frame_t > self.frame_every_s:
            self._grab(layer, reason="interval")
        if s.get("state") == "PAUSE" and prev.get("state") != "PAUSE":
            self._grab(layer, reason="paused")

    def _grab(self, layer, reason: str) -> None:
        """Save a camera frame in the background (ffmpeg takes a few seconds). A layer
        or interval frame is skipped while another is being captured; the frame of a
        finish, fail or pause is the one that matters, so it waits its turn instead."""
        wait = reason not in ("layer", "interval")
        if not wait and not self._frame_busy.acquire(blocking=False):
            return
        self.last_frame_t = time.time()
        if layer is not None:
            self.last_frame_layer = layer

        def run():
            if wait:
                self._frame_busy.acquire()
            try:
                path = self.dir / f"frame-{time.strftime('%H%M%S')}-L{layer if layer is not None else 'x'}.jpg"
                self.pr.frame(path, width=1280)
                self._event("frame", {"path": str(path), "layer": layer, "reason": reason})
            except Exception as e:  # camera hiccups must not kill the monitor
                self._event("frame_failed", {"error": str(e)[:200]})
            finally:
                self._frame_busy.release()

        threading.Thread(target=run, daemon=True).start()

    # ---- queries ----
    def snapshot(self) -> dict:
        with self.lock:
            return summarize(self.state) if self.state else {}

    def since(self, seq: int) -> list[dict]:
        with self.lock:
            return [e for e in self.events if e["seq"] > seq]

    def latest_frame(self) -> str | None:
        with self.lock:
            for e in reversed(self.events):
                if e["event"] == "frame":
                    return e["path"]
        return None
