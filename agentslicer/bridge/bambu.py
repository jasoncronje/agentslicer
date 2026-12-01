# /// script
# requires-python = ">=3.11"
# dependencies = ["paho-mqtt>=2.1"]
# ///
"""Bambu LAN bridge for agents (Developer Mode, MQTT + FTPS + RTSPS).

Commands:
  status                 full status summary as JSON
  frame OUT.jpg          grab one camera frame
  light on|off           chamber light
  upload FILE.3mf        upload a sliced 3MF to the printer's storage
  print FILE.3mf --yes   upload a sliced 3MF and start it (needs --yes). Refuses a file
                         sliced for another printer model or nozzle, and an automatic
                         AMS plan with warnings (--ams-mapping, --no-ams or
                         --accept-ams-warnings to go ahead)
  pause                  pause the running print (resume continues it)
  resume --yes           continue a paused print (needs --yes: it heats and moves)
  stop                   stop the current print; it cannot be resumed
  clear-error            dismiss the printer's current print error
  load SLOT --yes        feed AMS tray SLOT (AMS 1 slot 1 = 0) to the nozzle, or
  load --external --yes  the external spool (needs --yes: it heats and moves filament)
  unload --yes           pull back the loaded filament (needs --yes, as load)
  ams-settings           show the AMS settings; change with --read-on-insert on|off,
                         --read-on-power-up, --remaining-estimate, --auto-refill,
                         --air-print-detect

Printer: any printer connected in OrcaSlicer (--printer NAME, default: the one
selected in Orca). Output is JSON on stdout.
"""

import argparse
import ftplib
import hashlib
import json
import ssl
import sys
import threading
import time
from pathlib import Path

import paho.mqtt.client as mqtt


class Printer:
    def __init__(self, ip: str, serial: str, code: str):
        self.ip, self.serial, self.code = ip, serial, code

    # ---- MQTT ----
    def _client(self) -> mqtt.Client:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        c.username_pw_set("bblp", self.code)
        c.tls_set(cert_reqs=ssl.CERT_NONE)  # self-signed cert; LAN only
        c.tls_insecure_set(True)
        return c

    def request(self, payload: dict, wait_for=None, timeout=15) -> dict | None:
        """Publish payload; optionally wait for a report matching wait_for(data)."""
        got, result = threading.Event(), {}
        c = self._client()

        def on_connect(cl, _u, _f, rc, _p=None):
            if rc != 0:
                result["error"] = f"mqtt connect failed: {rc}"
                got.set()
                return
            cl.subscribe(f"device/{self.serial}/report")
            cl.publish(f"device/{self.serial}/request", json.dumps(payload))
            if wait_for is None:
                got.set()

        def on_message(_cl, _u, msg):
            data = json.loads(msg.payload)
            if wait_for and wait_for(data):
                result.update(data)
                got.set()

        c.on_connect, c.on_message = on_connect, on_message
        c.connect(self.ip, 8883, keepalive=30)
        c.loop_start()
        ok = got.wait(timeout)
        c.loop_stop()
        c.disconnect()
        if "error" in result:
            raise RuntimeError(result["error"])
        if wait_for and not ok:
            raise TimeoutError(f"no matching report in {timeout}s")
        return result or None

    def report(self, timeout: float = 15) -> dict:
        return self.request(
            {"pushing": {"sequence_id": "0", "command": "pushall"}},
            wait_for=lambda d: len(d.get("print", {})) > 20, timeout=timeout,
        )

    def light(self, on: bool) -> dict:
        mode = "on" if on else "off"
        self.request({"system": {
            "sequence_id": "0", "command": "ledctrl", "led_node": "chamber_light",
            "led_mode": mode, "led_on_time": 500, "led_off_time": 500,
            "loop_times": 0, "interval_time": 0}})
        lights = self.report()["print"].get("lights_report", [])
        return {"chamber_light": next((l["mode"] for l in lights if l.get("node") == "chamber_light"), "unknown")}

    def start_print(self, name: str, plate: int = 1, use_ams: bool = True,
                    ams_mapping: list[int] | None = None, md5: str = "",
                    leveling: str = "auto", flow: str = "auto",
                    nozzle_offset: str = "auto", layer_inspect: bool = True,
                    timelapse: bool = False, bed_type: str = "auto",
                    ams_mapping2: list[dict] | None = None) -> dict:
        # Wire format captured from Orca -> P2S (fixtures/orca-project_file-p2s.json);
        # Orca hands these to Bambu's closed network plugin, which builds the JSON.
        # Values from Orca source: PrintOption::getValueInt (off=0, on=1, auto=2)
        # and bed_type_to_gcode_string (plate type names, see BED_TYPES).
        from agentslicer.bridge.ams import tray_address
        mode = {"off": 0, "on": 1, "auto": 2}
        mapping = ams_mapping or []
        ack = self.request({"print": {
            "sequence_id": "0", "command": "project_file",
            "param": f"Metadata/plate_{plate}.gcode",
            # As Orca sends it. The printer moves the file to /cache after a
            # print, so it must be re-uploaded for every job (see print_file).
            "file": name, "url": f"ftp://{name}",
            "subtask_name": job_name(name),
            "project_id": "0", "profile_id": "0", "task_id": "0", "subtask_id": "0",
            "md5": md5, "cfg": "0", "timelapse": timelapse,
            "bed_type": bed_type, "bed_leveling": False,
            "auto_bed_leveling": mode[leveling],
            "extrude_cali_flag": mode[flow], "flow_cali": False,
            "nozzle_offset_cali": mode[nozzle_offset],
            "vibration_cali": False, "layer_inspect": layer_inspect,
            "use_ams": use_ams, "ams_mapping": mapping,
            "ams_mapping2": ams_mapping2 if ams_mapping2 is not None else
                [tray_address(s) for s in mapping],
        }}, wait_for=lambda d: d.get("print", {}).get("command") == "project_file"
              and "result" in d["print"])
        echo = (ack or {}).get("print", {})
        if echo.get("result") != "SUCCESS":
            raise RuntimeError(f"printer refused start: {echo.get('result')} {echo.get('reason')}")
        return summarize(self.report())

    def print_file(self, local: Path, **opts) -> dict:
        """Upload a sliced 3MF as NAME.gcode.3mf (Orca's naming) and start it."""
        name = f"{job_name(local)}.gcode.3mf"
        self.upload(local, remote_name=name)
        md5 = hashlib.md5(local.read_bytes()).hexdigest().upper()
        return self.start_print(name, md5=md5, bed_type=bed_type_of(local), **opts)

    def clear_error(self) -> dict:
        # Orca DeviceErrorDialog DBL_CHECK_OK: command_clean_print_error + _uiop
        p = self.report()["print"]
        err = int(p.get("print_error") or 0)
        self.request({"print": {"sequence_id": "0", "command": "clean_print_error",
                                "subtask_id": str(p.get("subtask_id", "0")), "print_error": err}})
        self.request({"system": {"sequence_id": "0", "command": "uiop", "name": "print_error",
                                 "action": "close", "source": 1, "type": "dialog",
                                 "err": f"{err:08X}"}})
        return {"cleared": f"{err:08X}", **summarize(self.report())}

    def set_tray(self, payload: dict) -> dict:
        """Send an ams_filament_setting (see ams.filament_setting) and wait for the echo."""
        try:
            ack = self.request(payload, timeout=10, wait_for=lambda d:
                               d.get("print", {}).get("command") == "ams_filament_setting")
        except TimeoutError:
            ack = None  # some firmware doesn't echo; the caller checks the next report
        echo = (ack or {}).get("print", {})
        if echo.get("result") not in (None, "success", "SUCCESS"):
            raise RuntimeError(f"printer refused: {echo.get('result')} {echo.get('reason', '')}".strip())
        return echo

    def _command(self, payload: dict, timeout: float = 10) -> dict:
        """Send a print command and return the printer's echo of it ({} when it sends
        none in time); a refused command raises."""
        name = payload["print"]["command"]
        try:
            ack = self.request(payload, timeout=timeout, wait_for=lambda d:
                               d.get("print", {}).get("command") == name)
        except TimeoutError:
            ack = None  # some firmware doesn't echo; the caller checks the next report
        echo = (ack or {}).get("print", {})
        if str(echo.get("result", "success")).lower() != "success":
            raise RuntimeError(f"printer refused {name}: {echo.get('result')} "
                               f"{echo.get('reason', '')}".strip())
        return echo

    def load_filament(self, slot: int | None = None, external: bool = False) -> dict:
        """Feed an AMS tray (index, AMS 1 slot 1 = 0) or the external spool to the nozzle
        (Orca StatusPanel::on_ams_load_curr -> MachineObject::command_ams_change_filament).
        Heats the nozzle and moves filament."""
        from agentslicer.bridge import ams
        tray, payload = ams.load_request(self.report(), slot, external)
        self._command(payload)
        return {"loading": tray, **summarize(self.report())}

    def unload_filament(self) -> dict:
        """Pull back the filament that feeds the nozzle (Orca StatusPanel::on_ams_unload).
        Heats the nozzle and moves filament."""
        from agentslicer.bridge import ams
        tray, payload = ams.unload_request(self.report())
        self._command(payload)
        return {"unloading": tray, **summarize(self.report())}

    def ams_settings(self, **want) -> dict:
        """The AMS settings (see ams.settings); the given ones are changed first, as
        Orca's AMS settings dialog does (ams.settings_requests)."""
        from agentslicer.bridge import ams
        now = ams.settings(self.report())
        requests = ams.settings_requests(now, **want)
        if not requests:
            return now
        for payload in requests:
            self.request(payload)
        asked = {k: v for k, v in want.items() if v is not None}
        for _ in range(4):  # the report follows the command by a few seconds
            time.sleep(1.5)
            now = ams.settings(self.report())
            if all(now.get(k) == v for k, v in asked.items()):
                break
        return now

    def k_profiles(self, nozzle) -> list[dict]:
        """The printer's saved pressure-advance (K) profiles for a nozzle size (Orca
        MachineObject::command_get_pa_calibration_tab and its extrusion_cali_get reply)."""
        from agentslicer.bridge import ams
        reply = self.request(ams.k_profiles_request(nozzle), timeout=10, wait_for=lambda d:
                             d.get("print", {}).get("command") == "extrusion_cali_get"
                             and "filaments" in d["print"])
        return [{"cali_idx": f.get("cali_idx"), "name": f.get("name"),
                 "filament_id": f.get("filament_id"), "k": float(f.get("k_value") or 0)}
                for f in (reply or {}).get("print", {}).get("filaments") or []]

    def gcode(self, lines: str) -> None:
        """Send raw G-code (Orca MachineObject::publish_gcode). Moves the printer."""
        if not lines.endswith("\n"):
            lines += "\n"
        self.request({"print": {"sequence_id": "0", "command": "gcode_line", "param": lines}})

    def stop(self) -> dict:
        # Same as Orca's MachineObject::command_task_abort
        self.request({"print": {"sequence_id": "0", "command": "stop", "param": ""}})
        return summarize(self.report())

    def pause(self) -> dict:
        # Same as Orca's MachineObject::command_task_pause
        self.request({"print": {"sequence_id": "0", "command": "pause", "param": ""}})
        return summarize(self.report())

    def resume(self) -> dict:
        # Same as Orca's MachineObject::command_task_resume. Heats and moves the printer.
        self.request({"print": {"sequence_id": "0", "command": "resume", "param": ""}})
        return summarize(self.report())

    # ---- Camera ----
    def frame(self, out: Path, width: int | None = None) -> dict:
        """One chamber camera frame over RTSPS (port 322), decoded with PyAV's bundled
        FFmpeg. The printer's certificate is self-signed, hence tls_verify 0."""
        import av
        url = f"rtsps://bblp:{self.code}@{self.ip}:322/streaming/live/1"
        try:
            with av.open(url, options={"rtsp_transport": "tcp", "tls_verify": "0"},
                         timeout=(10, 10)) as c:
                img = next(c.decode(video=0)).to_image()
        except (av.FFmpegError, StopIteration, OSError) as e:
            raise RuntimeError(f"camera: {str(e).replace(self.code, '***')}") from None
        if width and width < img.width:
            img = img.resize((width, round(img.height * width / img.width)))
        img.save(out, quality=90)
        return {"frame": str(out)}

    # ---- FTPS (implicit TLS, port 990) ----
    def upload(self, path: Path, remote_name: str | None = None) -> dict:
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        ftp = _ImplicitFTPS(context=ctx)
        ftp.connect(self.ip, 990, timeout=30)
        ftp.login("bblp", self.code)
        ftp.prot_p()
        remote = remote_name or path.name
        with path.open("rb") as f:
            ftp.storbinary(f"STOR {remote}", f)
        size = ftp.size(remote)
        ftp.quit()
        if size != path.stat().st_size:
            raise RuntimeError(f"upload size mismatch: {size} != {path.stat().st_size}")
        return {"uploaded": remote, "bytes": size}


class _ImplicitFTPS(ftplib.FTP_TLS):
    """ftplib only does explicit TLS; Bambu printers use implicit TLS."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        # Reuse the control session for data TLS (printer requires it).
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        conn = self.context.wrap_socket(conn, session=self.sock.session)
        return conn, size


# Print step names, from Orca DeviceManager.cpp get_stage_string (stg_cur)
STAGES = {
    0: 'Printing',
    1: 'Auto bed leveling',
    2: 'Heatbed preheating',
    3: 'Vibration compensation',
    4: 'Changing filament',
    5: 'M400 pause',
    6: 'Paused (filament ran out)',
    7: 'Heating nozzle',
    8: 'Calibrating dynamic flow',
    9: 'Scanning bed surface',
    10: 'Inspecting first layer',
    11: 'Identifying build plate type',
    12: 'Calibrating Micro Lidar',
    13: 'Homing toolhead',
    14: 'Cleaning nozzle tip',
    15: 'Checking extruder temperature',
    16: 'Paused by the user',
    17: 'Pause (front cover fall off)',
    18: 'Calibrating the micro lidar',
    19: 'Calibrating flow ratio',
    20: 'Pause (nozzle temperature malfunction)',
    21: 'Pause (heatbed temperature malfunction)',
    22: 'Filament unloading',
    23: 'Pause (step loss)',
    24: 'Filament loading',
    25: 'Motor noise cancellation',
    26: 'Pause (AMS offline)',
    27: 'Pause (low speed of the heatbreak fan)',
    28: 'Pause (chamber temperature control problem)',
    29: 'Cooling chamber',
    30: 'Pause (G-code inserted by user)',
    31: 'Motor noise showoff',
    32: 'Pause (nozzle clumping)',
    33: 'Pause (cutter error)',
    34: 'Pause (first layer error)',
    35: 'Pause (nozzle clog)',
    36: 'Measuring motion precision',
    37: 'Enhancing motion precision',
    38: 'Measure motion accuracy',
    39: 'Nozzle offset calibration',
    40: 'High temperature auto bed leveling',
    41: 'Auto Check: Quick Release Lever',
    42: 'Auto Check: Door and Upper Cover',
    43: 'Laser Calibration',
    44: 'Auto Check: Platform',
    45: 'Confirming BirdsEye Camera location',
    46: 'Calibrating BirdsEye Camera',
    47: 'Auto bed leveling -phase 1',
    48: 'Auto bed leveling -phase 2',
    49: 'Heating chamber',
    50: 'Cooling heatbed',
    51: 'Printing calibration lines',
    52: 'Auto Check: Material',
    53: 'Live View Camera Calibration',
    54: 'Waiting for heatbed to reach target temperature',
    55: 'Auto Check: Material Position',
    56: 'Cutting Module Offset Calibration',
    57: 'Measuring Surface',
    58: 'Thermal Preconditioning for first layer optimization',
    65: 'Calibrating the detection position of nozzle clumping',
}
IDLE_STAGE = 255  # reported with no step running; Orca shows nothing for it


def stage_name(stg_cur) -> str | None:
    """The step's name, None when there is none. Orca's get_stage_string returns an
    empty string for any value it doesn't know; here an unknown step keeps its number."""
    if stg_cur is None or stg_cur < 0 or stg_cur == IDLE_STAGE:
        return None
    return STAGES.get(stg_cur, f"unknown ({stg_cur})")


# Slicer curr_bed_type -> wire bed_type (Orca PrintConfig.hpp bed_type_to_gcode_string)
BED_TYPES = {
    "Supertack Plate": "supertack_plate", "Cool Plate": "cool_plate",
    "Textured Cool Plate": "textured_cool_plate", "Engineering Plate": "eng_plate",
    "High Temp Plate": "hot_plate", "Textured PEI Plate": "textured_plate",
}


def bed_type_of(path: Path) -> str:
    """Read the plate type a 3MF was sliced for."""
    import re
    import zipfile
    with zipfile.ZipFile(path) as z:
        cfg = z.read("Metadata/project_settings.config").decode()
    m = re.search(r'"curr_bed_type":\s*"([^"]*)"', cfg)
    return BED_TYPES.get(m.group(1), "auto") if m else "auto"


def job_name(file: Path | str) -> str:
    """The job name a file gets when printed (subtask_name: the printer's screen and
    its status report show it): the file name without .gcode.3mf."""
    return Path(file).name.removesuffix(".3mf").removesuffix(".gcode")


def same_job(file: Path | str, printer_job: str | None) -> bool | None:
    """Whether the printer's reported job (subtask_name) is this file; None when the
    printer reports no job name, so it can't be told. Whether printers shorten long
    names is not verified, hence the prefix rule."""
    if not (printer_job or "").strip():
        return None
    have, want = job_name(printer_job.strip()), job_name(file)
    # a printer may cut a long name short; a 16+ character prefix still identifies it
    return have == want or (len(have) >= 16 and want.startswith(have))


def pause_refusal(report: dict) -> str | None:
    """Why pausing makes no sense now, or None (Orca MachineObject::can_pause)."""
    state = report.get("print", {}).get("gcode_state")
    if state != "RUNNING":
        return (f"not paused: the printer is {state or 'in an unknown state'}; "
                "only a RUNNING print can be paused")
    return None


def resume_refusal(report: dict) -> str | None:
    """Why resuming makes no sense now, or None (Orca MachineObject::can_resume and
    check_resume_condition)."""
    p = report.get("print", {})
    state = p.get("gcode_state")
    if state != "PAUSE":
        return (f"not resumed: the printer is {state or 'in an unknown state'}; "
                "only a paused print (PAUSE) can be resumed")
    # Orca's jobState_ = bits 4-7 of job_attr; above 1 is a laser or cutting job
    if (int(p.get("job_attr") or 0) >> 4) & 0xF > 1:
        return "not resumed: this kind of job (such as laser) can only be resumed on the printer"
    return None


# Orca DevHMS.h HMSMessageLevel; anything else is HMS_UNKNOWN (0)
HMS_LEVELS = {1: "fatal", 2: "serious", 3: "common", 4: "info"}


def hms_item(entry: dict) -> dict:
    """One entry of the report's `hms` list, as Orca reads it (DevHMSItem::parse_hms_info).
    `code` is the 16-digit key of Bambu's device_hms table, built as in
    DevHMSItem::get_long_error_code: "%02X%02X%02X00000%1X%04X" of module id, module
    number, part id (attr's top three bytes; its low byte is left out), level, message."""
    attr, code = int(entry["attr"]), int(entry["code"])
    level = code >> 16 if code >> 16 in HMS_LEVELS else 0
    return {"code": f"{(attr >> 8) & 0xFFFFFF:06X}00000{level:1X}{code & 0xFFFF:04X}",
            "level": HMS_LEVELS.get(level, "unknown")}


def hms_items(hms) -> list[dict]:
    return [hms_item(e) for e in hms or [] if isinstance(e, dict) and "attr" in e and "code" in e]


def summarize(report: dict) -> dict:
    p = report.get("print", {})
    dev = p.get("device") or {}
    trays = []
    for unit in (p.get("ams") or {}).get("ams", []) or []:
        for t in unit.get("tray", []) or []:
            if t.get("tray_type"):
                trays.append({
                    "ams": unit.get("id"), "slot": t.get("id"),
                    "type": t.get("tray_type"), "color": t.get("tray_color"),
                    "remain_pct": None if t.get("remain", -1) < 0 else t.get("remain"),
                })
    from agentslicer.bridge.ams import external_tray
    ext = external_tray(p)
    if ext.get("tray_type"):
        trays.append({"ams": "external", "slot": None, "type": ext.get("tray_type"),
                      "color": ext.get("tray_color"), "remain_pct": None})
    lights = p.get("lights_report", [])
    return {
        "state": p.get("gcode_state"),
        "step": stage_name(p.get("stg_cur")),
        "progress_pct": p.get("mc_percent"),
        "remaining_min": p.get("mc_remaining_time"),
        "layer": [p.get("layer_num"), p.get("total_layer_num")],
        "file": p.get("subtask_name") or p.get("gcode_file"),
        "nozzle": {"diameter": p.get("nozzle_diameter"), "type": p.get("nozzle_type"),
                   "temp": p.get("nozzle_temper"), "target": p.get("nozzle_target_temper")},
        "bed": {"temp": p.get("bed_temper"), "target": p.get("bed_target_temper")},
        # P2S reports chamber temp under device.ctc
        "chamber_temp": p.get("chamber_temper") or (dev.get("ctc") or {}).get("info", {}).get("temp"),
        "chamber_light": next((l["mode"] for l in lights if l.get("node") == "chamber_light"), None),
        "ams_trays": trays,
        "errors": hms_items(p.get("hms")),
        "print_error": f"{p['print_error']:08X}" if p.get("print_error") else None,
    }


def _print(pr: Printer, a) -> dict:
    """The CLI's print: the same checks as the MCP start_print tool (bridge/guards.py)."""
    if not a.yes:
        return {"error": "refusing to start without --yes (confirm the bed is clear)"}
    from agentslicer.bridge import guards
    pre = guards.preflight(a.file, pr.report(), guards.printer_model(pr.serial), plate=a.plate,
                           ams_slots=a.ams_mapping, external_spool=a.no_ams,
                           accept_ams_warnings=a.accept_ams_warnings)
    if "error" in pre:
        return pre
    out = pr.print_file(a.file, plate=a.plate, use_ams=pre["use_ams"],
                        ams_mapping=pre["ams_mapping"], ams_mapping2=pre["ams_mapping2"],
                        leveling=a.leveling, flow=a.flow, nozzle_offset=a.nozzle_offset,
                        layer_inspect=not a.no_layer_inspect)
    if pre["plan"]:
        out["ams_plan"] = pre["plan"]
    if pre["warnings"]:
        out["warnings"] = pre["warnings"]
    return out


def _pause(pr: Printer) -> dict:
    refusal = pause_refusal(pr.report())
    return {"error": refusal} if refusal else pr.pause()


def _resume(pr: Printer, yes: bool) -> dict:
    if not yes:
        return {"error": "refusing to resume without --yes (the printer heats and moves)"}
    refusal = resume_refusal(pr.report())
    return {"error": refusal} if refusal else pr.resume()


def _change(pr: Printer, a) -> dict:
    if not a.yes:
        return {"error": f"refusing to {a.cmd} filament without --yes (the nozzle heats "
                         "and filament moves)"}
    if a.cmd == "unload":
        return pr.unload_filament()
    return pr.load_filament(a.slot, a.external)


AMS_SETTING_FLAGS = ("read-on-insert", "read-on-power-up", "remaining-estimate", "auto-refill",
                     "air-print-detect")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--printer", help="name or serial of a printer connected in OrcaSlicer "
                                      "(default: the one selected in Orca)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    s = sub.add_parser("frame"); s.add_argument("out", type=Path)
    s = sub.add_parser("light"); s.add_argument("mode", choices=["on", "off"])
    s = sub.add_parser("upload"); s.add_argument("file", type=Path)
    sub.add_parser("pause")
    s = sub.add_parser("resume", help="continue a paused print")
    s.add_argument("--yes", action="store_true", help="required: the printer heats and moves")
    sub.add_parser("stop")
    sub.add_parser("clear-error")
    s = sub.add_parser("load", help="feed a tray or the external spool to the nozzle")
    s.add_argument("slot", type=int, nargs="?", help="tray index, AMS 1 slot 1 = 0")
    s.add_argument("--external", action="store_true", help="the external spool")
    s.add_argument("--yes", action="store_true", help="required: heats and moves filament")
    s = sub.add_parser("unload", help="pull back the loaded filament")
    s.add_argument("--yes", action="store_true", help="required: heats and moves filament")
    s = sub.add_parser("ams-settings", help="show or change the AMS settings")
    for opt in AMS_SETTING_FLAGS:
        s.add_argument(f"--{opt}", choices=["on", "off"])
    s = sub.add_parser("print", help="upload a local sliced 3MF and start it")
    s.add_argument("file", type=Path)
    s.add_argument("--plate", type=int, default=1)
    s.add_argument("--ams-mapping", type=lambda v: [int(x) for x in v.split(",")],
                   help="tray index per filament preset, e.g. 0,1 (default: planned as Orca does)")
    s.add_argument("--no-ams", action="store_true", help="print from the external spool")
    s.add_argument("--accept-ams-warnings", action="store_true",
                   help="start although the automatic AMS plan has warnings")
    for opt in ("leveling", "flow", "nozzle-offset"):
        s.add_argument(f"--{opt}", choices=["off", "on", "auto"], default="auto")
    s.add_argument("--no-layer-inspect", action="store_true")
    s.add_argument("--yes", action="store_true", help="required: confirms bed is clear")
    a = ap.parse_args()
    from agentslicer.bridge import orca_printers
    pr = Printer(*orca_printers.connection(a.printer))

    try:
        if a.cmd == "status":
            out = summarize(pr.report())
        elif a.cmd == "frame":
            out = pr.frame(a.out)
        elif a.cmd == "light":
            out = pr.light(a.mode == "on")
        elif a.cmd == "clear-error":
            out = pr.clear_error()
        elif a.cmd == "pause":
            out = _pause(pr)
        elif a.cmd == "resume":
            out = _resume(pr, a.yes)
        elif a.cmd == "stop":
            out = pr.stop()
        elif a.cmd == "upload":
            out = pr.upload(a.file)
        elif a.cmd in ("load", "unload"):
            out = _change(pr, a)
        elif a.cmd == "ams-settings":
            out = pr.ams_settings(**{k: v and v == "on" for k, v in (
                (o.replace("-", "_"), getattr(a, o.replace("-", "_"))) for o in AMS_SETTING_FLAGS)})
        elif a.cmd == "print":
            out = _print(pr, a)
    except Exception as e:  # report every failure as JSON for agents
        out = {"error": f"{type(e).__name__}: {e}"}
    print(json.dumps(out, indent=2))
    return 1 if "error" in out else 0


if __name__ == "__main__":
    sys.exit(main())
