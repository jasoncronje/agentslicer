"""Parse Orca/Bambu G-code into toolpath segments.

Uses the slicer's own annotations: `; CHANGE_LAYER` + `; Z_HEIGHT:` for layers
and `; FEATURE:` for what each move is (Outer wall, Bridge, Support, ...).
The filament of a move is the last `T<n>` tool change before it.
"""

from __future__ import annotations

import math
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

_WORD = re.compile(r"([XYZEFIJR])(-?\d*\.?\d+)")
# Bambu firmware also uses T for other things: T255 / T65535 unload, T1000 and up
# pick a virtual tool. Only numbers below this are filament slots.
MAX_FILAMENTS = 255


@dataclass
class Toolpath:
    seg: np.ndarray            # (n, 6) x0 y0 z0 x1 y1 z1
    feature: np.ndarray        # (n,) index into features
    layer: np.ndarray          # (n,) layer index (0-based)
    extrude: np.ndarray        # (n,) bool, True = extruding move
    e: np.ndarray              # (n,) filament length extruded (mm)
    filament: np.ndarray       # (n,) filament slot (0-based: T0 = 0)
    features: list[str]
    layer_z: list[float]
    seams: list[tuple[int, float, float, float]] = field(default_factory=list)  # layer, x, y, z


def read_gcode(path: Path, plate: int = 1) -> str:
    path = Path(path)
    if path.suffix == ".gcode":
        return path.read_text(encoding="utf-8", errors="replace")
    with zipfile.ZipFile(path) as z:
        return z.read(f"Metadata/plate_{plate}.gcode").decode(errors="replace")


def _arc(x0, y0, x1, y1, i, j, cw, max_seg=1.0):
    """Points along a G2/G3 arc (excluding start)."""
    cx, cy = x0 + i, y0 + j
    r = math.hypot(i, j)
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    sweep = a1 - a0
    if cw and sweep >= 0:
        sweep -= 2 * math.pi
    elif not cw and sweep <= 0:
        sweep += 2 * math.pi
    n = max(2, int(abs(sweep) * r / max_seg))
    return [(cx + r * math.cos(a0 + sweep * k / n), cy + r * math.sin(a0 + sweep * k / n))
            for k in range(1, n + 1)]


def parse(text: str) -> Toolpath:
    features: list[str] = []
    fidx: dict[str, int] = {}
    layer_z: list[float] = []
    segs, feats, layers, extr, elen, fils = [], [], [], [], [], []
    filament = 0  # until the start G-code's first T<n>
    seams = []
    x = y = z = 0.0
    absolute, rel_e = True, True
    last_e = 0.0
    layer = -1
    feature = "Start"
    seam_pending = False
    prev_ext = False  # was the previous move an extrusion?

    def fid(name):
        if name not in fidx:
            fidx[name] = len(features)
            features.append(name)
        return fidx[name]

    cur = fid(feature)
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line[0] == ";":
            if line.startswith("; CHANGE_LAYER"):
                layer += 1
                layer_z.append(z)
            elif line.startswith("; Z_HEIGHT:") and layer >= 0:
                layer_z[layer] = float(line.split(":", 1)[1])
            elif line.startswith("; FEATURE:"):
                feature = line.split(":", 1)[1].strip()
                cur = fid(feature)
                seam_pending = feature == "Outer wall"
            continue
        code = line.split(";", 1)[0].split()
        if not code:
            continue
        cmd = code[0]
        if cmd == "G90":
            absolute = True
        elif cmd == "G91":
            absolute = False
        elif cmd == "M83":
            rel_e = True
        elif cmd == "M82":
            rel_e = False
        elif cmd == "G92":
            w = dict(_WORD.findall(line.split(";", 1)[0]))
            if "E" in w:
                last_e = float(w["E"])
        elif cmd in ("G0", "G1", "G2", "G3"):
            w = {k: float(v) for k, v in _WORD.findall(line.split(";", 1)[0])}
            nx = (w["X"] if absolute else x + w["X"]) if "X" in w else x
            ny = (w["Y"] if absolute else y + w["Y"]) if "Y" in w else y
            nz = (w["Z"] if absolute else z + w["Z"]) if "Z" in w else z
            de = 0.0
            if "E" in w:
                de = w["E"] if rel_e else w["E"] - last_e
                last_e = w["E"] if not rel_e else last_e
            moving = (nx, ny, nz) != (x, y, z)
            if moving and layer >= 0:
                if cmd in ("G2", "G3") and ("I" in w or "J" in w):
                    pts = _arc(x, y, nx, ny, w.get("I", 0.0), w.get("J", 0.0), cmd == "G2")
                else:
                    pts = [(nx, ny)]
                is_ext = de > 0
                if is_ext and seam_pending:
                    # A seam is where an outer wall loop starts after a travel, not
                    # where an overhang wall hands back to the outer wall mid-loop.
                    if not prev_ext:
                        seams.append((layer, x, y, z))
                    seam_pending = False
                prev_ext = is_ext
                px, py, pz = x, y, z
                n = len(pts)
                for k, (qx, qy) in enumerate(pts):
                    qz = z + (nz - z) * (k + 1) / n
                    segs.append((px, py, pz, qx, qy, qz))
                    feats.append(cur)
                    layers.append(layer)
                    extr.append(is_ext)
                    elen.append(de / n if is_ext else 0.0)
                    fils.append(filament)
                    px, py, pz = qx, qy, qz
            x, y, z = nx, ny, nz
        elif cmd[0] == "T" and cmd[1:].isdigit() and int(cmd[1:]) < MAX_FILAMENTS:
            filament = int(cmd[1:])
    return Toolpath(np.array(segs, dtype=np.float32).reshape(-1, 6),
                    np.array(feats, dtype=np.int16), np.array(layers, dtype=np.int32),
                    np.array(extr, dtype=bool), np.array(elen, dtype=np.float32),
                    np.array(fils, dtype=np.int16), features, layer_z, seams)


def load(path: Path, plate: int = 1) -> Toolpath:
    return parse(read_gcode(path, plate))
