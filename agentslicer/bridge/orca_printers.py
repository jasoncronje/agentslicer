"""The LAN printers the user has connected in OrcaSlicer, read from Orca's own config.

AgentSlicer has no printer setup of its own: connect the printer in Orca (Device
tab, LAN mode) and it is available here. Ported from OrcaSlicer v2.5.3:
- data dir (libslic3r/utils.cpp default_data_dir, GUI_App::init_app_config):
  a portable "data_dir" folder next to the Orca executable (next to the .app on
  macOS) wins; else macOS ~/Library/Application Support/OrcaSlicer, Windows
  %APPDATA%\\OrcaSlicer, Linux $XDG_CONFIG_HOME/OrcaSlicer (default ~/.config), and
  the Flatpak's ~/.var/app/<id>/config/OrcaSlicer.
- OrcaSlicer.conf "local_machines" (AppConfig::load): keyed by dev_id (the serial
  for Bambu printers) with dev_name, dev_ip, printer_type, printer_agent_id,
  access_code; entries without an agent id are Bambu when keyed by a serial.
- access code fallback (DevManager.cpp get_access_code_with_legacy_fallback): the
  flat "access_code" / "user_access_code" sections of older configs.
- default printer: "last_selected_machine" -> "bbl", the one selected in Orca.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

BBL_AGENT = "bbl"
FLATPAK_IDS = ("com.orcaslicer.OrcaSlicer", "io.github.softfever.OrcaSlicer")


class PrinterNotFound(RuntimeError):
    pass


def data_dirs() -> list[Path]:
    out = []
    try:
        from agentslicer.slicer import sync
        exe = sync.orca_binary()
        app = exe.parents[3] if exe.parent.name == "MacOS" else exe.parent
        out.append(app / "data_dir")  # portable install
    except Exception:
        pass
    home = Path.home()
    if sys.platform == "darwin":
        out.append(home / "Library" / "Application Support" / "OrcaSlicer")
    elif os.name == "nt":
        out.append(Path(os.environ.get("APPDATA", home / "AppData" / "Roaming")) / "OrcaSlicer")
    else:
        out.append(Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "OrcaSlicer")
        out += [home / ".var" / "app" / i / "config" / "OrcaSlicer" for i in FLATPAK_IDS]
    return out


def config_path() -> Path:
    for d in data_dirs():
        if (d / "OrcaSlicer.conf").is_file():
            return d / "OrcaSlicer.conf"
    raise PrinterNotFound(
        "OrcaSlicer's config not found (looked in: " + ", ".join(str(d) for d in data_dirs()) +
        "). Open OrcaSlicer and connect the printer in the Device tab first.")


def _json_text(text: str) -> str:
    """The config's JSON without Orca's trailing "# MD5 checksum <hex>" line, which the
    Windows build appends after the JSON (AppConfig.cpp appconfig_md5_hash_line)."""
    cut = text.rstrip().rfind("\n# MD5 checksum ")
    return text[:cut] if cut >= 0 else text


def _load() -> dict:
    return json.loads(_json_text(config_path().read_text(encoding="utf-8")))


def printers() -> list[dict]:
    """Bambu LAN printers connected in Orca (no access codes in the result)."""
    cfg = _load()
    default = (cfg.get("last_selected_machine") or {}).get(BBL_AGENT)
    out = []
    for dev_id, m in (cfg.get("local_machines") or {}).items():
        agent = m.get("printer_agent_id") or (
            BBL_AGENT if dev_id != m.get("dev_ip") and not set(".:") & set(dev_id) else "")
        if agent != BBL_AGENT:
            continue
        out.append({"name": m.get("dev_name") or dev_id, "serial": dev_id, "ip": m.get("dev_ip", ""),
                    "model": m.get("printer_type", ""), "selected_in_orca": dev_id == default,
                    "has_access_code": bool(_access_code(cfg, dev_id, m))})
    return out


def _access_code(cfg: dict, dev_id: str, m: dict) -> str:
    return (m.get("access_code") or (cfg.get("access_code") or {}).get(dev_id)
            or (cfg.get("user_access_code") or {}).get(dev_id) or "")


def connection(printer: str | None = None) -> tuple[str, str, str]:
    """(ip, serial, access_code) for a printer by name or serial; default: the one
    selected in Orca, or the only one."""
    cfg = _load()
    found = printers()
    if not found:
        raise PrinterNotFound("no LAN printers in OrcaSlicer: connect one in Orca's Device tab "
                              "(LAN mode) first")
    if printer:
        match = [p for p in found if printer.lower() in (p["name"].lower(), p["serial"].lower())]
    else:
        match = [p for p in found if p["selected_in_orca"]] or (found if len(found) == 1 else [])
    if len(match) != 1:
        names = ", ".join(p["name"] for p in found)
        raise PrinterNotFound(f"pick a printer by name: {names}" if not printer
                              else f"no printer {printer!r} in OrcaSlicer; have: {names}")
    p = match[0]
    m = cfg["local_machines"][p["serial"]]
    code = _access_code(cfg, p["serial"], m)
    if not (p["ip"] and code):
        raise PrinterNotFound(f"{p['name']} has no IP or access code saved in OrcaSlicer: "
                              "reconnect it in Orca's Device tab")
    return p["ip"], p["serial"], code
