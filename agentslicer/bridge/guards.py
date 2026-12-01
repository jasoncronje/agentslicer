"""Checks that refuse a print which is likely wrong, shared by the MCP start_print tool
and the agentslicer-printer CLI.

Everything except printer_model takes a sliced file path and a status report dict, so
it runs without a printer. Orca's Print dialog (SelectMachine.cpp) blocks the same
cases: a file sliced for another printer model or nozzle size, and it shows the AMS
mapping before the user presses Send.
"""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

from agentslicer.bridge import ams


def printer_model(serial: str) -> str:
    """The model code Orca saved for a connected printer (P2S = N7): the same id a
    sliced file carries as printer_model_id. Blank when Orca has none."""
    from agentslicer.bridge import orca_printers
    return next((p["model"] for p in orca_printers.printers() if p["serial"] == serial), "")


def _one_diameter(values) -> float | None:
    """The single nozzle size in values; None when blank, unparseable or mixed."""
    if not isinstance(values, (list, tuple)):
        values = re.split(r"[,;]", str(values)) if values not in (None, "") else []
    try:
        sizes = {round(float(v), 3) for v in values if str(v).strip()}
    except (TypeError, ValueError):
        return None
    return sizes.pop() if len(sizes) == 1 else None


def file_target(path: Path, plate: int = 1) -> dict:
    """The printer a .gcode.3mf was sliced for: model_id ('' when blank, as Orca's CLI
    writes it), model name and nozzle diameter (None when not readable)."""
    info, cfg = "", {}
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if "Metadata/slice_info.config" in names:
            info = z.read("Metadata/slice_info.config").decode(errors="replace")
        if "Metadata/project_settings.config" in names:
            try:
                cfg = json.loads(z.read("Metadata/project_settings.config"))
            except ValueError:
                cfg = {}
    m = re.search(rf'<plate>\s*<metadata key="index" value="{plate}"/>(.*?)</plate>', info, re.S)

    def meta(key: str) -> str:
        for text in (m.group(1) if m else "", info):
            found = re.search(rf'key="{key}" value="([^"]*)"', text)
            if found and found.group(1).strip():
                return found.group(1).strip()
        return ""

    nozzle = _one_diameter(cfg.get("nozzle_diameter"))
    if nozzle is None:
        nozzle = _one_diameter(meta("nozzle_diameters"))
    return {"model_id": meta("printer_model_id"), "model": str(cfg.get("printer_model") or ""),
            "nozzle": nozzle}


def printer_nozzle(report: dict) -> float | None:
    """The nozzle diameter the printer reports (print.nozzle_diameter)."""
    return _one_diameter([report.get("print", report).get("nozzle_diameter")])


def check_printer(path: Path, report: dict, model: str, plate: int = 1) -> dict:
    """Compare the file's printer with the real one. errors: a known mismatch (don't
    start). warnings: a side that could not be read, so that check was skipped."""
    want = file_target(path, plate)
    errors, warnings = [], []
    model = (model or "").strip()
    if not want["model_id"]:
        warnings.append("printer model not checked: the file has no printer_model_id")
    elif not model:
        warnings.append("printer model not checked: OrcaSlicer has no model saved for this printer")
    elif want["model_id"].upper() != model.upper():
        name = f"{want['model']} ({want['model_id']})" if want["model"] else want["model_id"]
        errors.append(f"wrong printer: the file was sliced for {name}, this printer is model {model}")
    have = printer_nozzle(report)
    if want["nozzle"] is None:
        warnings.append("nozzle size not checked: the file has no single nozzle_diameter")
    elif have is None:
        warnings.append("nozzle size not checked: the printer's report has no nozzle_diameter")
    elif abs(want["nozzle"] - have) > 0.001:
        errors.append(f"wrong nozzle: the file was sliced for a {want['nozzle']:g} mm nozzle, "
                      f"the printer has a {have:g} mm nozzle")
    return {"errors": errors, "warnings": warnings}


def choose_ams(path: Path, report: dict, plate: int = 1, ams_slots: list[int] | None = None,
               external_spool: bool = False, accept_ams_warnings: bool = False) -> dict:
    """What to send as use_ams / ams_mapping / ams_mapping2, or {"error": ...} when the
    automatic plan must be seen first. An explicit ams_slots or external_spool is the
    caller's decision and is not planned or blocked."""
    if external_spool:
        v0, v1 = ams.external_mapping(path, plate)
        return {"use_ams": False, "ams_mapping": v0, "ams_mapping2": v1, "plan": None}
    if ams_slots is not None:
        return {"use_ams": True, "ams_mapping": list(ams_slots), "ams_mapping2": None, "plan": None}
    plan = ams.plan(path, report, plate)
    shown = {"mapping": plan["mapping"], "warnings": plan["warnings"]}
    if not plan["ok"]:
        return {"error": "not started, no AMS match: " + "; ".join(plan["warnings"]),
                "ams_plan": shown}
    if plan["warnings"] and not accept_ams_warnings:
        same = (f"pass it back as ams_slots={plan['ams_mapping']} (CLI: --ams-mapping "
                f"{','.join(map(str, plan['ams_mapping']))})" if plan["use_ams"]
                else "pass external_spool=true (CLI: --no-ams)")
        return {"error": "not started, the AMS plan has warnings: " + "; ".join(plan["warnings"]),
                "ams_plan": shown, "ams_slots": plan["ams_mapping"],
                "how_to_proceed": "Show the user this mapping. To print with it as it is, "
                                  f"{same} or accept_ams_warnings=true (CLI: "
                                  "--accept-ams-warnings). To change it, load or set the right "
                                  "spool and try again, or pass your own ams_slots."}
    return {"use_ams": plan["use_ams"], "ams_mapping": plan["ams_mapping"],
            "ams_mapping2": plan["ams_mapping2"], "plan": shown}


def preflight(path: Path, report: dict, model: str, plate: int = 1,
              ams_slots: list[int] | None = None, external_spool: bool = False,
              accept_ams_warnings: bool = False) -> dict:
    """Every check before upload. {"error": ...} means don't start; otherwise the AMS
    choice (see choose_ams) plus "warnings" for the checks that could not run."""
    match = check_printer(path, report, model, plate)
    if match["errors"]:
        return {"error": "not started, " + "; ".join(match["errors"])}
    choice = choose_ams(path, report, plate, ams_slots, external_spool, accept_ams_warnings)
    choice["warnings"] = match["warnings"]
    return choice
