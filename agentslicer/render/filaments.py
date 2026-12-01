"""The filaments of a sliced file (slot, material, colour) and the colours to draw them in.

Slots are 1-based as in Orca's UI; the G-code's T0 is slot 1.
"""

from __future__ import annotations

import json
import math
import re
import zipfile
from pathlib import Path

from ..slicer import plates

BG = "#1e1f22"
MIN_CONTRAST = 4.5   # against BG; the iso view also shades colours down to 70%
MIN_DISTANCE = 0.25  # RGB distance below which two filaments are hard to tell apart
# Used when the file names no colour for a slot.
FALLBACK = ["#4e9af2", "#f2754e", "#5fc06a", "#e0c341", "#b06fd6", "#4fc9c9", "#e86fa5", "#c9c9c9"]
_KEYS = ("filament_colour", "filament_type", "filament_settings_id", "filament_density",
         "filament_diameter")


def read(path: Path, plate: int = 1) -> list[dict]:
    """Every filament slot of a sliced file: slot, type, color (#RRGGBB), name, density
    (g/cm3) and diameter (mm); a value the file does not give is None."""
    path = Path(path)
    if path.suffix == ".gcode":
        return _slots(_gcode_config(path.read_text(encoding="utf-8", errors="replace")))
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        cfg = (json.loads(z.read("Metadata/project_settings.config"))
               if "Metadata/project_settings.config" in names else {})
        info = (z.read("Metadata/slice_info.config").decode(errors="replace")
                if "Metadata/slice_info.config" in names else "")
    return _fill(_slots(cfg), plates.filament_rows(plates.block(info, plate) or ""))


def _gcode_config(text: str) -> dict:
    """The filament rows of a plain .gcode file's `; key = value` config block."""
    out = {}
    for key, value in re.findall(rf"^; ({'|'.join(_KEYS)}) = (.*)$", text, re.M):
        out[key] = [v.strip().strip('"') for v in re.split(r"[;,]", value)]
    return out


def _slots(cfg: dict) -> list[dict]:
    cols = {k: v if isinstance(v, list) else [v] for k, v in cfg.items() if k in _KEYS}
    out = []
    for i in range(max((len(v) for v in cols.values()), default=0)):
        colour, kind, name, density, diameter = (
            cols[k][i] if i < len(cols.get(k, [])) else None for k in _KEYS)
        out.append({"slot": i + 1, "type": kind or None, "color": _hex(colour),
                    "name": name or None, "density": _num(density), "diameter": _num(diameter)})
    return out


def _fill(slots: list[dict], rows: list[dict]) -> list[dict]:
    """Add what slice_info's <filament/> rows know and project_settings left out."""
    by_slot = {f["slot"]: f for f in slots}
    for row in rows:
        if not row.get("id", "").isdigit():
            continue
        f = by_slot.setdefault(int(row["id"]), {"slot": int(row["id"]), "type": None,
                                                "color": None, "name": None, "density": None,
                                                "diameter": None})
        f["type"] = f["type"] or row.get("type") or None
        f["color"] = f["color"] or _hex(row.get("color"))
    return [by_slot[k] for k in sorted(by_slot)]


def _hex(value) -> str | None:
    """#RRGGBB from #RRGGBB or Bambu's #RRGGBBAA, else None."""
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})(?:[0-9a-fA-F]{2})?", str(value or "").strip())
    return f"#{m.group(1).upper()}" if m else None


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def grams(mm: float, filament: dict | None) -> float | None:
    """Weight of a length of filament, or None when the file gives no density or diameter."""
    if not filament or not filament.get("density") or not filament.get("diameter"):
        return None
    return mm * math.pi * (filament["diameter"] / 2) ** 2 / 1000 * filament["density"]


def _rgb(colour: str) -> tuple[float, float, float]:
    h = colour.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _mix(colour: str, other: str, t: float) -> str:
    a, b = _rgb(colour), _rgb(other)
    return "#" + "".join(f"{round((x + (y - x) * t) * 255):02X}" for x, y in zip(a, b))


def _luminance(colour: str) -> float:
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in _rgb(colour)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(colour: str, other: str = BG) -> float:
    """WCAG contrast ratio, 1 (same) to 21 (black on white)."""
    hi, lo = sorted((_luminance(colour), _luminance(other)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _lightened(colour: str) -> str:
    """The colour mixed with just enough white to stand out from the dark background."""
    for step in range(21):
        shown = _mix(colour, "#FFFFFF", step / 20)
        if contrast(shown) >= MIN_CONTRAST:
            return shown
    return "#FFFFFF"


def _same(a: str, b: str) -> bool:
    return math.dist(_rgb(a), _rgb(b)) < MIN_DISTANCE


def _distinct(colour: str, taken: list[str]) -> str:
    """The colour shifted (lighter if that works) until it differs from every colour in
    taken and stays visible."""
    for other, t in (("#FFFFFF", 0.4), ("#FFFFFF", 0.6), ("#FFFFFF", 0.8), ("#FFFFFF", 1.0),
                     ("#000000", 0.35), ("#000000", 0.6)):
        shown = _mix(colour, other, t)
        if contrast(shown) >= MIN_CONTRAST and not any(_same(shown, c) for c in taken):
            return shown
    return next((c for c in FALLBACK if not any(_same(c, x) for x in taken)), colour)


def display(filaments: list[dict], used: list[int]) -> dict[int, dict]:
    """How to draw each used filament (0-based index as in Toolpath.filament): its slot,
    type, real color, the colour it is shown in, a note when that differs, and a legend
    label. Dark colours are lightened to show on the dark background, and a filament
    that would look like another is shifted so the two can be told apart."""
    by_slot = {f["slot"]: f for f in filaments}

    def real(i):
        return by_slot.get(i + 1, {}).get("color")

    out, taken = {}, {}  # taken: shown colour -> slot
    # darkest first and shifts go lighter, so a darker filament is never drawn the lighter
    for i in sorted(used, key=lambda i: (_luminance(real(i)) if real(i) else 1.0, i)):
        f = by_slot.get(i + 1, {})
        shown, notes = real(i) or FALLBACK[i % len(FALLBACK)], []
        if not real(i):
            notes.append("no colour in file")
        elif contrast(shown) < MIN_CONTRAST:
            shown = _lightened(shown)
            notes.append("shown lighter")
        like = next((slot for c, slot in taken.items() if _same(shown, c)), None)
        if like:
            shown = _distinct(shown, list(taken))
            notes.append(f"shifted to differ from slot {like}")
        taken[shown] = i + 1
        note = ", ".join(notes) or None
        label = " ".join(x for x in (f"Slot {i + 1}", f.get("type"), real(i)) if x)
        out[i] = {"slot": i + 1, "type": f.get("type"), "color": real(i), "shown_as": shown,
                  "note": note, "label": label + (f" ({note})" if note else "")}
    return dict(sorted(out.items()))
