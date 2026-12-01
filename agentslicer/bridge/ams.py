"""Map a sliced file's filaments to the printer's AMS slots, the way Orca does.

Ported from OrcaSlicer v2.5.3:
- DevMappingUtil::ams_filament_mapping (src/slic3r/GUI/DeviceCore/DevMapping.cpp):
  type must match (and colour alpha), then a greedy global minimum colour distance,
  ties going to the tray with the same filament id; a tray may be reused when no
  unused tray fits; with no AMS at all, the external spool is used.
- calc_color_distance (GuiColor.cpp) = DeltaE76 over Orca's RGB2Lab
  (Utils/ColorSpaceConvert.cpp). Orca feeds 0-255 channel values into a pivot meant
  for 0-1, so its distances are not standard Delta E; this port keeps that so the
  agent picks the same slots as Orca's Print dialog.
- Mapping arrays as SelectMachineDialog builds them (SelectMachine.cpp): one entry per
  filament preset in the file; ams_mapping = tray index or -1 (external spool or
  unused); ams_mapping2 = {ams_id, slot_id}, 255/255 when unused.
- Bambu <-> Orca filament ids from Orca's resources/printers/bambu_filament_ids.json
  (read from the installed Orca).
"""

from __future__ import annotations

import json
import math
import re
import zipfile
from pathlib import Path

VIRTUAL_MAIN = 255
UNSET = 0xFF
NO_MATCH = 999999.0
AMS_HT_FIRST_ID = 128  # AMS HT units report ids from 128 and index as ams_id + slot


def tray_index(ams_id: int, slot: int) -> int:
    """The tray index ams_mapping uses (Orca DevMapping.cpp _parse_tray_info)."""
    return ams_id + slot if ams_id >= AMS_HT_FIRST_ID else ams_id * 4 + slot


def tray_address(index: int) -> dict:
    """tray_index backwards, as an ams_mapping2 entry. An AMS HT holds one spool, so
    its index is its ams_id; a negative index is an unused filament."""
    if index < 0:
        return {"ams_id": UNSET, "slot_id": UNSET}
    if index >= AMS_HT_FIRST_ID:
        return {"ams_id": index, "slot_id": 0}
    return {"ams_id": index // 4, "slot_id": index % 4}


def _bambu_to_orca() -> dict[str, str]:
    try:
        from agentslicer.slicer import sync
        rows = json.loads(sync.filament_ids_file().read_text(encoding="utf-8"))["filaments"]
    except Exception:  # no Orca / offline: match on type and colour only
        return {}
    return {row["bambu_id"]: orca_id for orca_id, row in rows.items()}


# ---- Orca's colour distance, verbatim maths ----

def _pivot_rgb(n: float) -> float:
    return ((n + 0.055) / 1.055) ** 2.4 * 100.0 if n > 0.04045 else n / 12.92 * 100.0


def _pivot_xyz(n: float) -> float:
    return n ** (1 / 3) if n > 0.008856 else 7.787 * n + 16.0 / 116.0


def _lab(r: int, g: int, b: int) -> tuple[float, float, float]:
    r, g, b = _pivot_rgb(r), _pivot_rgb(g), _pivot_rgb(b)  # 0-255 in, as Orca does
    x = 0.412453 * r + 0.357580 * g + 0.180423 * b
    y = 0.212671 * r + 0.715160 * g + 0.072169 * b
    z = 0.019334 * r + 0.119193 * g + 0.950227 * b
    fx, fy, fz = _pivot_xyz(x / 95.047), _pivot_xyz(y / 100.0), _pivot_xyz(z / 108.883)
    return 116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)


def color_distance(c1: tuple, c2: tuple) -> float:
    return math.dist(_lab(*c1[:3]), _lab(*c2[:3]))


def parse_color(s: str) -> tuple[int, int, int, int]:
    """'#RRGGBB', '#RRGGBBAA' or tray 'RRGGBBAA' -> RGBA (white if unparseable,
    as DevAmsTray::decode_color)."""
    h = (s or "").lstrip("#")
    if len(h) == 6:
        h += "FF"
    if len(h) != 8 or not re.fullmatch(r"[0-9A-Fa-f]{8}", h):
        return (255, 255, 255, 255)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4, 6))


# ---- inputs ----

def file_filaments(path: Path, plate: int = 1) -> tuple[list[dict], int]:
    """Filaments the plate uses, and the total number of filament presets in the file."""
    with zipfile.ZipFile(path) as z:
        info = z.read("Metadata/slice_info.config").decode()
        cfg = json.loads(z.read("Metadata/project_settings.config"))
    m = re.search(rf'<plate>\s*<metadata key="index" value="{plate}"/>(.*?)</plate>', info, re.S)
    block = m.group(1) if m else info
    ids = cfg.get("filament_ids") or []
    names = cfg.get("filament_settings_id") or []
    out = []
    for attrs in re.findall(r"<filament ([^>]*)/>", block):
        a = dict(re.findall(r'(\w+)="([^"]*)"', attrs))
        idx = int(a["id"]) - 1
        profile = names[idx] if idx < len(names) else ""
        fid = ids[idx] if idx < len(ids) else ""
        if profile:
            # The id Orca gives the preset (a custom preset takes its parent's), which is
            # what a slot set from Orca holds; the CLI writes blank or the file's own id.
            try:
                from agentslicer.slicer.orca import filament_id
                fid = filament_id(profile) or fid
            except Exception:
                pass
        out.append({"index": idx, "type": a.get("type", ""), "color": a.get("color", ""),
                    "used_g": float(a.get("used_g", 0) or 0), "filament_id": fid,
                    "profile": profile})
    return out, max(len(names), max((f["index"] for f in out), default=-1) + 1)


def printer_trays(report: dict) -> list[dict]:
    """Loaded AMS trays and the external spool from a full status report."""
    p = report.get("print", report)
    to_orca = _bambu_to_orca()
    trays = []
    for unit in (p.get("ams") or {}).get("ams", []) or []:
        ams_id = int(unit.get("id", 0))
        for t in unit.get("tray", []) or []:
            if not t.get("tray_type"):
                continue  # empty slot
            slot = int(t.get("id", 0))
            trays.append(_tray(t, tray_index(ams_id, slot), ams_id, slot, to_orca))
    ext = external_tray(p)
    if ext.get("tray_type"):
        trays.append(_tray(ext, int(ext.get("id", VIRTUAL_MAIN)), VIRTUAL_MAIN, 0, to_orca, external=True))
    return trays


def external_tray(p: dict) -> dict:
    """The external spool: older firmware reports it as vt_tray, the P2S and newer as
    vir_slot (Orca DevFilaSystemParser reads both); 255 is the main extruder's."""
    if p.get("vt_tray"):
        return p["vt_tray"]
    return next((t for t in p.get("vir_slot") or [] if str(t.get("id")) == str(VIRTUAL_MAIN)), {})


def _tray(t, index, ams_id, slot, to_orca, external=False) -> dict:
    remain = t.get("remain", -1)
    return {"index": index, "ams_id": ams_id, "slot_id": slot, "external": external,
            "type": _fila_type(t.get("tray_type", ""), t.get("tray_info_idx", "")),
            "color": t.get("tray_color", ""),
            "filament_id": to_orca.get(t.get("tray_info_idx", ""), t.get("tray_info_idx", "")),
            "bambu_id": t.get("tray_info_idx", ""), "name": t.get("tray_sub_brands", ""),
            "remain_pct": remain if isinstance(remain, int) and remain >= 0 else None}


def _fila_type(tray_type: str, bambu_id: str) -> str:
    """DevAmsTray::get_filament_type."""
    alias = {"Sup.PLA": "PLA-S", "Sup.PA": "PA-S", "Sup.ABS": "ABS-S", "Support W": "PLA-S",
             "Support G": "PA-S"}
    if tray_type in alias:
        return alias[tray_type]
    if tray_type == "Support":
        return "PA-S" if bambu_id == "GFS01" else "PLA-S"
    return tray_type


# ---- Orca's mapping algorithm ----

def map_filaments(filaments: list[dict], trays: list[dict]) -> list[dict | None]:
    """Returns, per filament (same order), the chosen tray or None."""
    ams = [t for t in trays if not t["external"]]
    pool = ams if ams else [t for t in trays if t["external"]]
    dist = []
    for f in filaments:
        fc = parse_color(f["color"])
        row = []
        for t in pool:
            tc = parse_color(t["color"])
            d = color_distance(fc, tc)
            match = f["type"] == t["type"]
            if not match or fc[3] != tc[3]:
                d = NO_MATCH
            row.append((d, match))
        dist.append(row)

    result: list[dict | None] = [None] * len(filaments)
    picked_src, picked_tar = set(), set()
    for _ in range(len(filaments)):
        best = None  # (distance, src, tar)

        def consider(i, j):
            nonlocal best
            d, ok = dist[i][j]
            if not ok:
                return
            if best is None or d < best[0]:
                best = (d, i, j)
            elif d == best[0] and (filaments[best[1]]["filament_id"] != pool[best[2]]["filament_id"]
                                   and filaments[i]["filament_id"] == pool[j]["filament_id"]):
                best = (d, i, j)

        for i in range(len(filaments)):
            if i in picked_src:
                continue
            for j in range(len(pool)):
                if j in picked_tar:
                    d, ok = dist[i][j]
                    if ok and d < 0.0001:  # identical colour may share a tray
                        best = (d, i, j)
                    continue
                consider(i, j)
            if best is None:  # Orca: retry allowing used trays only while nothing is picked
                for j in range(len(pool)):
                    consider(i, j)
        if best is None:
            break
        _, i, j = best
        result[i] = dict(pool[j], distance=round(best[0], 1))
        picked_src.add(i)
        picked_tar.add(j)
    if len(pool) == 1 and pool[0]["external"]:
        result = [r if r is not None else dict(pool[0], distance=None) for r in result]
    return result


def plan(path: Path, report: dict, plate: int = 1) -> dict:
    """Mapping arrays for project_file plus a readable explanation and warnings."""
    filaments, n_presets = file_filaments(path, plate)
    trays = printer_trays(report)
    picks = map_filaments(filaments, trays)
    v0 = [-1] * n_presets
    v1 = [{"ams_id": UNSET, "slot_id": UNSET} for _ in range(n_presets)]
    rows, warnings = [], []
    for f, t in zip(filaments, picks):
        row = {"filament": f["index"] + 1, "wants": f"{f['type']} {f['color']}",
               "profile": f["profile"], "grams": f["used_g"]}
        if t is None:
            row["tray"] = None
            warnings.append(f"filament {f['index'] + 1} ({f['type']}) has no loaded {f['type']} "
                            "spool to map to")
        else:
            v0[f["index"]] = -1 if t["external"] else t["index"]
            v1[f["index"]] = {"ams_id": t["ams_id"], "slot_id": t["slot_id"]}
            where = "external spool" if t["external"] else f"AMS {t['ams_id'] + 1} slot {t['slot_id'] + 1}"
            row.update(tray=where, tray_index=t["index"], loaded=f"{t['type']} #{t['color'][:6]}",
                       color_distance=t["distance"],
                       same_filament=bool(f["filament_id"]) and f["filament_id"] == t["filament_id"])
            if t["distance"] and t["distance"] > 2000:
                warnings.append(f"filament {f['index'] + 1}: closest loaded colour is #{t['color'][:6]}, "
                                f"file wants {f['color']}")
            if t["remain_pct"] is not None and t["remain_pct"] < 10:
                warnings.append(f"{where} is at {t['remain_pct']}%")
        rows.append(row)
    shared: dict[int, list[int]] = {}
    for f, t in zip(filaments, picks):
        if t is not None:
            shared.setdefault(t["index"], []).append(f["index"] + 1)
    for index, wants in shared.items():
        if len(wants) > 1:  # map_filaments reuses a tray when no unused one fits
            t = next(t for t in picks if t is not None and t["index"] == index)
            where = "the external spool" if t["external"] else f"AMS {t['ams_id'] + 1} slot {t['slot_id'] + 1}"
            warnings.append(f"filaments {' and '.join(map(str, wants))} would all print from "
                            f"{where} ({t['type']} #{t['color'][:6]})")
    used = [t for t in picks if t is not None]
    return {"ok": all(t is not None for t in picks), "mapping": rows, "warnings": warnings,
            "ams_mapping": v0, "ams_mapping2": v1,
            "use_ams": any(not t["external"] for t in used),
            "loaded": [{"tray": "external" if t["external"] else f"AMS {t['ams_id'] + 1} slot {t['slot_id'] + 1}",
                        "type": t["type"], "color": t["color"][:6], "name": t["name"],
                        "remain_pct": t["remain_pct"]} for t in trays]}


def external_mapping(path: Path, plate: int = 1) -> tuple[list[int], list[dict]]:
    """(ams_mapping, ams_mapping2) for printing every filament from the external spool,
    as Orca builds them (SelectMachine.cpp get_ams_mapping_result): one entry per
    filament preset in the file; a virtual tray goes out as -1 in ams_mapping, and as
    ams_id 255 slot 0 in ams_mapping2 (DevMapping.cpp _parse_tray_info), 255/255 for a
    filament the plate doesn't use."""
    filaments, n_presets = file_filaments(path, plate)
    v1 = [{"ams_id": UNSET, "slot_id": UNSET} for _ in range(n_presets)]
    for f in filaments:
        v1[f["index"]] = {"ams_id": VIRTUAL_MAIN, "slot_id": 0}
    return [-1] * n_presets, v1


# ---- Setting what a slot holds (Orca AMSMaterialsSetting::on_select_ok) ----

VIRTUAL_DEPUTY = 254


def find_tray(report: dict, slot: int | None, external: bool) -> tuple[int, int, dict]:
    """(ams_id, slot_id, tray report) for a tray index (AMS 1 slot 1 = 0) or the external spool."""
    p = report.get("print", report)
    if external:
        return VIRTUAL_MAIN, 0, external_tray(p)
    if slot is None:
        raise ValueError("give slot (AMS 1 slot 1 = 0) or external_spool=true")
    for unit in (p.get("ams") or {}).get("ams", []) or []:
        ams_id = int(unit.get("id", 0))
        for t in unit.get("tray", []) or []:
            s = int(t.get("id", 0))
            if tray_index(ams_id, s) == slot:
                return ams_id, s, t
    raise ValueError(f"no AMS slot {slot} on this printer")


def is_rfid(tray: dict) -> bool:
    """DevFilaSystem::IsBBL_Filament: a Bambu spool read by RFID (Orca won't edit it)."""
    return any(c != "0" for c in tray.get("tag_uid") or "")


def tray_color(color: str) -> str:
    """'#RRGGBB' / 'RRGGBB' / 'RRGGBBAA' -> 'RRGGBBAA' as the printer stores it."""
    h = (color or "").strip().lstrip("#").upper()
    if len(h) == 6:
        h += "FF"
    if not re.fullmatch(r"[0-9A-F]{8}", h):
        raise ValueError(f"colour {color!r}: use hex like #1A1A1A")
    return h


def filament_setting(ams_id: int, slot_id: int, preset: dict | None, color: str) -> dict:
    """MachineObject::command_ams_filament_settings. preset None clears the slot, as
    Orca's Reset button does. preset: bambu_id, setting_id, type, temp_min, temp_max."""
    tray_id = VIRTUAL_DEPUTY if ams_id in (VIRTUAL_MAIN, VIRTUAL_DEPUTY) else slot_id
    if preset is None:
        preset = {"bambu_id": "", "setting_id": "", "type": "", "temp_min": 0, "temp_max": 0}
        color = color or "FFFFFF00"
    return {"print": {
        "command": "ams_filament_setting", "sequence_id": "0",
        "ams_id": ams_id, "slot_id": slot_id, "tray_id": tray_id,
        # Orca sends its own id; its BBL agent rewrites tray_info_idx to Bambu's id.
        "tray_info_idx": preset["bambu_id"], "setting_id": preset["setting_id"],
        "tray_color": color, "nozzle_temp_min": int(preset["temp_min"]),
        "nozzle_temp_max": int(preset["temp_max"]), "tray_type": preset["type"]}}
