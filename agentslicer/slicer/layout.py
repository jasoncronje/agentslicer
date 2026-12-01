"""Plate layout: read parts, pack them onto the bed, and place them where asked.

Orca's CLI arrange is good but, on a crowded plate, it moves what doesn't fit onto
another plate. Here parts can instead be packed tightly onto one plate (by their
rotated bounding boxes) or put exactly where the caller says, and Orca slices the
result with its arrange off. The placed plate is written one of three ways:
plain STLs (write_placed), a 3MF with one object per part when a part names its
filament (write_placed_3mf), or the project 3MF itself with only its build items
moved, so its modifiers, per-object settings and paint survive (place_in_project).

Coordinates are Orca's bed coordinates in mm (P2S: 0..256 on X and Y, origin front
left). A part is shaped in this order, each step about the file's origin and axes:
scale, mirror, rotate_x, rotate_y, then `rotation` about Z. Angles are degrees,
counterclockwise seen from the positive end of the axis. The part is then moved so
it rests on z = 0 with the centre of its footprint (bounding box) at x, y.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
import struct
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

MESH_SUFFIXES = (".stl", ".obj", ".3mf")


class LayoutError(Exception):
    pass


@dataclass
class Part:
    model: str           # file it came from
    name: str            # file stem, or the object's name in a 3MF
    tris: np.ndarray     # (n, 3, 3) triangles in file coordinates (mm)
    dropped: list[str] = field(default_factory=list)  # 3MF volumes left out: "modifier 'x'"

    def xy(self) -> np.ndarray:
        return self.tris[:, :, :2].reshape(-1, 2)


# ---------------------------------------------------------------- reading meshes

def _read_stl(path: Path) -> np.ndarray:
    data = path.read_bytes()
    if len(data) >= 84:
        n = struct.unpack_from("<I", data, 80)[0]
        if 84 + 50 * n == len(data):
            rec = np.frombuffer(data, dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)),
                                                      ("a", "<u2")]), count=n, offset=84)
            return rec["v"].astype(np.float64)
    text = data.decode("utf-8", errors="replace")
    v = np.array(re.findall(r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", text), dtype=np.float64)
    if not len(v) or len(v) % 3:
        raise LayoutError(f"{path.name}: not a readable STL")
    return v.reshape(-1, 3, 3)


def _read_obj(path: Path) -> np.ndarray:
    verts, faces = [], []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        p = line.split()
        if not p:
            continue
        if p[0] == "v":
            verts.append([float(c) for c in p[1:4]])
        elif p[0] == "f":
            idx = [int(c.split("/")[0]) for c in p[1:]]
            idx = [i - 1 if i > 0 else len(verts) + i for i in idx]
            faces += [(idx[0], idx[k], idx[k + 1]) for k in range(1, len(idx) - 1)]
    if not faces:
        raise LayoutError(f"{path.name}: no faces in OBJ")
    return np.asarray(verts)[np.asarray(faces)]


_NS = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
_PATH = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}path"


def _matrix(s: str | None) -> np.ndarray:
    """3MF transform "m00 m01 m02 m10 ... m32" (row vectors) -> 4x4 for column vectors."""
    m = np.eye(4)
    if s:
        v = [float(x) for x in s.split()]
        m[:3, :3] = np.array(v[:9]).reshape(3, 3).T
        m[:3, 3] = v[9:12]
    return m


# 3MF `unit` attribute -> mm (3MF core spec; millimeter when absent or unknown).
_UNITS = {"micron": 0.001, "millimeter": 1.0, "centimeter": 10.0, "inch": 25.4,
          "foot": 304.8, "meter": 1000.0}
# Volume kinds that change how Orca slices an object but are not printed themselves.
_NOT_PRINTED = {"modifier_part": "modifier", "support_blocker": "support blocker",
                "support_enforcer": "support enforcer"}


def _model_settings(cfg: ET.Element) -> tuple[dict[str, str], dict[str, dict[str, tuple]]]:
    """Orca/Bambu Metadata/model_settings.config -> object names and each object's volumes.

    <object id> is the build item's objectid; <part id> is the id of the mesh object that
    volume's component points at. Volumes: {object id: {part id: (subtype, name)}}."""
    names, volumes = {}, {}
    for o in cfg.iter("object"):
        n = o.find("metadata[@key='name']")
        if n is not None:
            names[o.get("id")] = n.get("value")
        for part in o.iterfind("part"):
            kind = part.get("subtype") or ""
            for key in ("volume_type", "part_type"):  # older files keep the kind here
                old = part.find(f"metadata[@key='{key}']")
                if old is not None:
                    kind = old.get("value") or kind
            pn = part.find("metadata[@key='name']")
            volumes.setdefault(o.get("id"), {})[part.get("id")] = (
                kind, pn.get("value") if pn is not None else None)
    return names, volumes


def _read_3mf(path: Path, whole: bool = False) -> list[tuple[str, np.ndarray, list[str]]]:
    """One (name, triangles, dropped) per printable build item, in mm, with component and
    item transforms applied. Only normal parts are in the triangles: modifiers and support
    blockers/enforcers are named in `dropped`, and a negative part raises.
    whole: the file itself will be sliced (place_in_project), so nothing is dropped or
    refused; the triangles are still the normal parts only, for the footprint."""
    with zipfile.ZipFile(path) as z:
        files = {"/" + n.lstrip("/"): n for n in z.namelist()}
        trees: dict[str, ET.Element] = {}

        def tree(p: str) -> ET.Element:
            if p not in trees:
                if p not in files:
                    raise LayoutError(f"{path.name}: {p} missing in 3MF")
                trees[p] = ET.fromstring(z.read(files[p]))
            return trees[p]

        def unit(p: str) -> float:
            return _UNITS.get(tree(p).get("unit"), 1.0)

        def matrix(p: str, s: str | None) -> np.ndarray:
            m = _matrix(s)
            m[:3, 3] *= unit(p)
            return m

        names, volumes = {}, {}
        if "/Metadata/model_settings.config" in files:
            names, volumes = _model_settings(
                ET.fromstring(z.read(files["/Metadata/model_settings.config"])))

        def obj(p: str, oid: str, name: str, kinds: dict, dropped: list[str]) -> np.ndarray:
            el = tree(p).find(f".//m:resources/m:object[@id='{oid}']", _NS)
            if el is None:
                raise LayoutError(f"{path.name}: object {oid} missing in {p}")
            mesh = el.find("m:mesh", _NS)
            if mesh is not None:
                kind, vol = kinds.get(oid, ("", None))
                vol = f"'{vol}'" if vol else f"part {oid}"
                if whole and (kind in _NOT_PRINTED or kind == "negative_part"
                              or kind.startswith("precise_seam")):
                    return np.zeros((0, 3, 3))
                if kind == "negative_part":
                    raise LayoutError(
                        f"{path.name}: object '{name}' has a negative part ({vol}). It is "
                        f"only kept when this file is the one model, parts are only moved "
                        f"and turned about Z (x, y, rotation), and the file was saved for "
                        f"this printer's bed and has one plate; otherwise the parts are "
                        f"re-written and the cut-out would print solid. Slice this file "
                        f"that way, or with arrange=\"orca\" or arrange=\"off\".")
                if kind in _NOT_PRINTED or kind.startswith("precise_seam"):
                    dropped.append(f"{_NOT_PRINTED.get(kind, 'seam modifier')} {vol}")
                    return np.zeros((0, 3, 3))
                v = np.array([[float(x.get(k)) for k in "xyz"]
                              for x in mesh.iterfind("m:vertices/m:vertex", _NS)])
                t = np.array([[int(x.get(k)) for k in ("v1", "v2", "v3")]
                              for x in mesh.iterfind("m:triangles/m:triangle", _NS)])
                return v[t] * unit(p) if len(t) else np.zeros((0, 3, 3))
            out = []
            for c in el.iterfind("m:components/m:component", _NS):
                sub = obj(c.get(_PATH) or p, c.get("objectid"), name, kinds, dropped)
                out.append(_apply(sub, matrix(p, c.get("transform"))))
            return np.concatenate(out) if out else np.zeros((0, 3, 3))

        root = "/3D/3dmodel.model"
        parts = []
        for item in tree(root).iterfind("m:build/m:item", _NS):
            if item.get("printable", "1").strip().lower() in ("0", "false"):
                continue
            oid = item.get("objectid")
            el = tree(root).find(f".//m:resources/m:object[@id='{oid}']", _NS)
            name = names.get(oid) or (el.get("name") if el is not None else None) or f"object {oid}"
            name = re.sub(r"(?i)\.(stl|obj|step|stp|3mf)$", "", name)
            dropped: list[str] = []
            tris = obj(item.get(_PATH) or root, oid, name, volumes.get(oid, {}), dropped)
            if not len(tris):
                raise LayoutError(f"{path.name}: object '{name}' has no printable part")
            parts.append((name, _apply(tris, matrix(root, item.get("transform"))), dropped))
    if not parts:
        raise LayoutError(f"{path.name}: no printable objects in 3MF")
    return parts


def _apply(tris: np.ndarray, m: np.ndarray) -> np.ndarray:
    return tris @ m[:3, :3].T + m[:3, 3]


def read_parts(models: list[Path], whole: bool = False) -> list[Part]:
    """whole: see _read_3mf (a project 3MF that keeps its modifiers and negative parts)."""
    parts = []
    for m in models:
        m = Path(m)
        s = m.suffix.lower()
        if s == ".stl":
            parts.append(Part(str(m), m.stem, _read_stl(m)))
        elif s == ".obj":
            parts.append(Part(str(m), m.stem, _read_obj(m)))
        elif s == ".3mf":
            parts += [Part(str(m), n, t, d) for n, t, d in _read_3mf(m, whole)]
        else:
            raise LayoutError(f"{m.name}: plate layout reads STL, OBJ and 3MF (convert "
                              f"{s or 'this file'} to STL first)")
    return parts


def dropped_warnings(parts: list[Part]) -> list[str]:
    """One warning per 3MF volume left out of a part (a file listed twice warns once)."""
    return list(dict.fromkeys(
        f"{Path(p.model).name}: {d} on object '{p.name}' was not kept (the part was "
        f"re-written as a plain mesh); it is kept when the 3MF is the only model, saved "
        f"for this bed with one plate, and its parts are only moved and turned about Z, "
        f"or with arrange=\"orca\" or \"off\""
        for p in parts for d in p.dropped))


# ---------------------------------------------------------------- per-part transforms

_SHAPE_KEYS = ("scale", "mirror", "rotate_x", "rotate_y")
_SPEC_KEYS = _SHAPE_KEYS + ("filament",)
_PLACE_KEYS = ("x", "y", "rotation")
_PACK_KEYS = ("index", "name")  # what pack adds, so its result can be passed back


def _number(v, what: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise LayoutError(f"{what} must be a number, not {v!r}")
    return float(v)


def _scale(v, who: str = "scale") -> np.ndarray:
    """One factor for all axes, or [x, y, z]; 1 = the size in the file."""
    s = v if isinstance(v, (list, tuple)) else [v] * 3
    if len(s) != 3:
        raise LayoutError(f"{who} must be one number or [x, y, z], not {v!r}")
    s = np.array([_number(c, who) for c in s])
    if (s <= 0).any():
        raise LayoutError(f"{who} must be above 0, not {v!r} (to flip a part use mirror)")
    return s


def _mirror(v, who: str = "mirror") -> np.ndarray:
    """"x", "xy", or ["x", "z"] -> -1 for each mirrored axis, 1 for the rest."""
    axes = "".join(v) if isinstance(v, (list, tuple)) and all(isinstance(a, str) for a in v) else v
    if axes is None:
        axes = ""
    if not isinstance(axes, str) or set(axes.lower()) - set("xyz"):
        raise LayoutError(f'{who} must name axes out of "x", "y", "z", not {v!r}')
    return np.array([-1.0 if a in axes.lower() else 1.0 for a in "xyz"])


def _axis_rot(axis: int, deg: float) -> np.ndarray:
    """Rotation about X (0), Y (1) or Z (2), counterclockwise seen from the axis' positive end."""
    i, j = ((1, 2), (2, 0), (0, 1))[axis]
    a = math.radians(deg)
    m = np.eye(3)
    m[i, i] = m[j, j] = math.cos(a)
    m[i, j], m[j, i] = -math.sin(a), math.sin(a)
    return m


def shape_matrix(spec: dict) -> np.ndarray:
    """3x3 for a part's scale, mirror, rotate_x and rotate_y, applied in that order.
    The Z rotation (`rotation`) comes after these, in the placing step."""
    m = np.diag(_scale(spec.get("scale", 1)) * _mirror(spec.get("mirror")))
    return (_axis_rot(1, _number(spec.get("rotate_y", 0), "rotate_y"))
            @ _axis_rot(0, _number(spec.get("rotate_x", 0), "rotate_x")) @ m)


def shaped(parts: list[Part], specs: list[dict]) -> list[Part]:
    """The parts with each spec's scale, mirror, rotate_x and rotate_y applied, so
    describe, pack, check and the writers see the sizes that will be printed."""
    out = []
    for p, spec in zip(parts, specs):
        m = shape_matrix(spec)
        if np.allclose(m, np.eye(3)):
            out.append(p)
            continue
        t = p.tris @ m.T
        if np.linalg.det(m) < 0:  # a mirror turns every triangle inside out: restore the winding
            t = t[:, ::-1]
        out.append(replace(p, tris=t))
    return out


def _entries(given, count: int, what: str, allowed: tuple, who: list[str]) -> list[dict]:
    if given is None:
        return [{} for _ in range(count)]
    if len(given) != count:
        raise LayoutError(f"{len(given)} {what} for {count} parts (3MF files count one "
                          f"part per object; see plate_layout)")
    for e, w in zip(given, who):
        if not isinstance(e, dict):
            raise LayoutError(f"{what}: the entry for {w} must be an object, not {e!r}")
        if unknown := sorted(set(e) - set(allowed) - set(_PACK_KEYS)):
            raise LayoutError(f"{what}: unknown key {', '.join(unknown)} for {w}; "
                              f"allowed: {', '.join(allowed)}")
    return [dict(e) for e in given]


def specs(parts: list[Part], placements: list[dict] | None = None,
          per_part: list[dict] | None = None, filaments: int | None = None) -> list[dict]:
    """One checked spec per part: the `parts` entry (scale, mirror, rotate_x, rotate_y,
    filament) overlaid by its placement (those keys plus x, y, rotation).
    filaments: how many filament profiles the slice has; None skips that check."""
    who = [f"part {i} ({p.name})" for i, p in enumerate(parts)]
    base = _entries(per_part, len(parts), "parts", _SPEC_KEYS, who)
    placed = _entries(placements, len(parts), "placements", _PLACE_KEYS + _SPEC_KEYS, who)
    out = []
    for b, pl, w in zip(base, placed, who):
        s = {**b, **pl}
        if placements is not None:
            for k in ("x", "y"):
                if k not in s:
                    raise LayoutError(f"placements: {w} has no {k}")
        for k in ("x", "y", "rotation", "rotate_x", "rotate_y"):
            if k in s:
                _number(s[k], f"{k} of {w}")
        _scale(s.get("scale", 1), f"scale of {w}")
        _mirror(s.get("mirror"), f"mirror of {w}")
        if "filament" in s:
            f = s["filament"]
            if isinstance(f, bool) or not isinstance(f, int) or f < 1:
                raise LayoutError(f"filament of {w} must be a slot number from 1, not {f!r}")
            if filaments is not None and f > filaments:
                raise LayoutError(
                    f"{w} asks for filament {f}, but only {filaments} filament "
                    f"profile{'s were' if filaments != 1 else ' was'} given. Pass {f} "
                    f"profiles in `filaments` (one per slot), or a lower filament.")
        out.append(s)
    return out


def carried(packed: list[dict], specs: list[dict]) -> list[dict]:
    """pack's result with each part's own spec added, so it can be passed as placements."""
    return [{**pl, **{k: s[k] for k in _SPEC_KEYS if k in s}} for pl, s in zip(packed, specs)]


# ---------------------------------------------------------------- geometry

def counted(names: list[str]) -> str:
    """"3 x hook_20mm, cube20" style summary."""
    return ", ".join(f"{n} x {k}" if n > 1 else k for k, n in Counter(names).items())


def _cross(a, b) -> float:
    return float(a[0] * b[1] - a[1] * b[0])


def _hull(pts: np.ndarray) -> np.ndarray:
    """Convex hull (monotone chain), counterclockwise."""
    pts = np.unique(np.round(pts, 3), axis=0)
    if len(pts) < 3:
        return pts
    pts = pts[np.lexsort((pts[:, 1], pts[:, 0]))]

    def half(p):
        h = []
        for q in p:
            while len(h) >= 2 and _cross(h[-1] - h[-2], q - h[-2]) <= 0:
                h.pop()
            h.append(q)
        return h[:-1]
    return np.array(half(pts) + half(pts[::-1]))


def _rot(deg: float) -> np.ndarray:
    a = math.radians(deg)
    return np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])


def footprint(hull: np.ndarray, rotation: float) -> tuple[float, float, np.ndarray]:
    """Width, depth and centre of the hull's bounding box after rotating it."""
    p = hull @ _rot(rotation).T
    lo, hi = p.min(0), p.max(0)
    return float(hi[0] - lo[0]), float(hi[1] - lo[1]), (lo + hi) / 2


def tightest_rotation(hull: np.ndarray) -> float:
    """Rotation (deg) giving the smallest bounding box, long side along X."""
    best, best_area = 0.0, math.inf
    for i in range(len(hull)):
        e = hull[(i + 1) % len(hull)] - hull[i]
        if not e.any():
            continue
        r = -math.degrees(math.atan2(e[1], e[0]))
        w, d, _ = footprint(hull, r)
        if w < d:
            r += 90
            w, d = d, w
        if w * d < best_area - 1e-6:
            best, best_area = r, w * d
    return round(best % 360, 2)


# ---------------------------------------------------------------- bed

def _pts(v) -> np.ndarray:
    if isinstance(v, str):
        v = v.split(",")
    return np.array([[float(c) for c in s.split("x")] for s in v or []]).reshape(-1, 2)


def bed(printable_area, exclude_area=None) -> dict:
    a = _pts(printable_area)
    ex = _pts(exclude_area)
    out = {"x": [float(a[:, 0].min()), float(a[:, 0].max())],
           "y": [float(a[:, 1].min()), float(a[:, 1].max())]}
    out["size"] = [out["x"][1] - out["x"][0], out["y"][1] - out["y"][0]]
    out["exclude"] = ([[float(ex[:, 0].min()), float(ex[:, 1].min()),
                        float(ex[:, 0].max()), float(ex[:, 1].max())]] if len(ex) >= 3 else [])
    return out


# ---------------------------------------------------------------- layout

def describe(parts: list[Part]) -> list[dict]:
    out = []
    for i, p in enumerate(parts):
        hull = _hull(p.xy())
        w, d, _ = footprint(hull, 0)
        r = tightest_rotation(hull)
        tw, td, _ = footprint(hull, r)
        z = p.tris[:, :, 2]
        out.append({"index": i, "model": p.model, "name": p.name,
                    "size_mm": [round(w, 2), round(d, 2), round(float(z.max() - z.min()), 2)],
                    "tightest_rotation": r, "tightest_size_mm": [round(tw, 2), round(td, 2)],
                    "footprint_area_mm2": round(float(_area(hull)), 1)})
    return out


def _area(h: np.ndarray) -> float:
    if len(h) < 3:
        return 0.0
    x, y = h[:, 0], h[:, 1]
    return abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))) / 2


def pack(parts: list[Part], bed_info: dict, spacing: float = 3.0,
         rotate: bool = True) -> list[dict]:
    """Bottom-left packing of the parts' bounding boxes onto one plate, biggest first,
    then the group is centred on the bed.
    rotate: try each part at its tightest rotation and turned 90 degrees.
    Raises LayoutError naming the parts that don't fit."""
    (x0, x1), (y0, y1) = bed_info["x"], bed_info["y"]
    edge = 2.0  # keep clear of the bed edge (the P2S draws its load line at Y=-0.2)
    blocked = [tuple(b) for b in bed_info["exclude"]]
    hulls = [_hull(p.xy()) for p in parts]
    opts = []
    for h in hulls:
        base = tightest_rotation(h) if rotate else 0.0
        rots = [base, (base + 90) % 360] if rotate else [0.0]
        opts.append([(r, *footprint(h, r)[:2]) for r in rots])
    order = sorted(range(len(parts)), key=lambda i: -opts[i][0][1] * opts[i][0][2])
    placed: list[tuple[float, float, float, float]] = []  # x0 y0 x1 y1 of each placed part
    result: dict[int, dict] = {}
    missing = []
    s = spacing
    for i in order:
        obstacles = np.array(placed + blocked, dtype=float).reshape(-1, 4)
        xs = np.concatenate([[x0 + edge], obstacles[:, 2] + s])
        ys = np.concatenate([[y0 + edge], obstacles[:, 3] + s])
        cx, cy = (a.ravel() for a in np.meshgrid(xs, ys))
        best = None
        for r, w, d in opts[i]:
            ok = (cx + w <= x1 - edge) & (cy + d <= y1 - edge)
            if len(obstacles):
                hit = ((cx[:, None] < obstacles[:, 2] + s) & (cx[:, None] + w + s > obstacles[:, 0]) &
                       (cy[:, None] < obstacles[:, 3] + s) & (cy[:, None] + d + s > obstacles[:, 1]))
                ok &= ~hit.any(1)
            if ok.any():
                k = np.flatnonzero(ok)
                k = k[np.lexsort((cx[k], cy[k]))][0]  # lowest Y, then lowest X
                if best is None or (cy[k], cx[k]) < (best[1], best[0]):
                    best = (cx[k], cy[k], r, w, d)
        if best is None:
            missing.append(parts[i].name)
            continue
        bx, by, r, w, d = best
        placed.append((bx, by, bx + w, by + d))
        result[i] = {"index": i, "name": parts[i].name, "x": round(float(bx + w / 2), 2),
                     "y": round(float(by + d / 2), 2), "rotation": r}
    if missing:
        raise LayoutError(f"{len(missing)} of {len(parts)} parts don't fit on one plate at "
                          f"{spacing} mm spacing: {counted(missing)}. Use a smaller spacing, "
                          f"fewer parts, or slice the rest as a second batch.")
    if not blocked and placed:  # centre the group on the bed, as Orca does
        b = np.array(placed)
        dx = (x0 + x1) / 2 - (b[:, 0].min() + b[:, 2].max()) / 2
        dy = (y0 + y1) / 2 - (b[:, 1].min() + b[:, 3].max()) / 2
        for r in result.values():
            r["x"], r["y"] = round(r["x"] + dx, 2), round(r["y"] + dy, 2)
    return [result[i] for i in range(len(parts))]


def check(parts: list[Part], placements: list[dict], bed_info: dict) -> list[str]:
    """Warnings for placements off the bed, on excluded areas or overlapping."""
    warn, boxes = [], []
    (x0, x1), (y0, y1) = bed_info["x"], bed_info["y"]
    for p, pl in zip(parts, placements):
        w, d, _ = footprint(_hull(p.xy()), float(pl.get("rotation", 0)))
        b = (pl["x"] - w / 2, pl["y"] - d / 2, pl["x"] + w / 2, pl["y"] + d / 2)
        if b[0] < x0 or b[1] < y0 or b[2] > x1 or b[3] > y1:
            warn.append(f"{p.name} sticks out of the bed ({b[0]:.1f},{b[1]:.1f})-"
                        f"({b[2]:.1f},{b[3]:.1f}); bed is {x0:g}-{x1:g} x {y0:g}-{y1:g}")
        for e in bed_info["exclude"]:
            if b[0] < e[2] and b[2] > e[0] and b[1] < e[3] and b[3] > e[1]:
                warn.append(f"{p.name} overlaps an excluded bed area {e}")
        for q, qb in boxes:
            if b[0] < qb[2] and b[2] > qb[0] and b[1] < qb[3] and b[3] > qb[1]:
                warn.append(f"bounding boxes of {p.name} and {q} overlap (fine only if the "
                            f"shapes interlock)")
        boxes.append((p.name, b))
    return warn


def _same_count(parts: list[Part], placements: list[dict]) -> None:
    if len(placements) != len(parts):
        raise LayoutError(f"{len(placements)} placements for {len(parts)} parts (3MF files "
                          f"count one part per object; see plate_layout)")


def _turned(p: Part, pl: dict) -> tuple[np.ndarray, np.ndarray]:
    """The part rotated about Z, resting on z=0 with its footprint centred on the origin,
    and the [x, y] it goes to."""
    r = float(pl.get("rotation", 0))
    t = p.tris @ _axis_rot(2, r).T
    _, _, c = footprint(_hull(p.xy()), r)
    t[:, :, :2] -= c
    t[:, :, 2] -= t[:, :, 2].min()
    return t, np.array([float(pl["x"]), float(pl["y"])])


def _stems(parts: list[Part]) -> list[str]:
    """A file-safe, unique name per part."""
    out, used = [], {}
    for p in parts:
        stem = re.sub(r"[^\w.-]+", "_", p.name).strip("_") or "part"
        used[stem] = used.get(stem, 0) + 1
        out.append(stem if used[stem] == 1 else f"{stem}_{used[stem]}")
    return out


def write_placed(parts: list[Part], placements: list[dict], out_dir: Path) -> list[Path]:
    """Rotate and move each part to its placement (resting on z=0); write binary STLs.
    Give each call its own out_dir: same-named parts overwrite, nothing else is touched."""
    _same_count(parts, placements)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for p, pl, name in zip(parts, placements, _stems(parts)):
        t, at = _turned(p, pl)
        t[:, :, :2] += at
        paths.append(_write_stl(out_dir / f"{name}.stl", t))
    return paths


def _write_stl(path: Path, tris: np.ndarray) -> Path:
    t = tris.astype(np.float32)
    n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-12)
    rec = np.zeros(len(t), dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]))
    rec["n"], rec["v"] = n, t
    with open(path, "wb") as f:
        f.write(b"agentslicer placed part".ljust(80, b" "))
        f.write(struct.pack("<I", len(t)))
        f.write(rec.tobytes())
    return path


# ---------------------------------------------------------------- placed plate as 3MF

_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
_CONTENT_TYPES = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                  '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                  '<Default Extension="rels" ContentType="application/vnd.openxmlformats-'
                  'package.relationships+xml"/><Default Extension="model" ContentType='
                  '"application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>')
_RELS = ('<?xml version="1.0" encoding="UTF-8"?>\n'
         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
         '<Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft'
         '.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')


def _attr(v: str) -> str:
    return (v.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def _g(v: float) -> str:
    return f"{v:.9g}"


def _mesh_xml(oid: int, name: str, tris: np.ndarray) -> str:
    verts, idx = np.unique(tris.reshape(-1, 3).round(6), axis=0, return_inverse=True)
    v = "".join(f'<vertex x="{_g(x)}" y="{_g(y)}" z="{_g(z)}"/>' for x, y, z in verts)
    t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>'
                for a, b, c in np.asarray(idx).reshape(-1, 3) if len({a, b, c}) == 3)
    return (f'<object id="{oid}" name="{_attr(name)}" type="model"><mesh><vertices>{v}'
            f'</vertices><triangles>{t}</triangles></mesh></object>')


def write_placed_3mf(parts: list[Part], placements: list[dict], path: Path) -> Path:
    """The placed plate as one 3MF: an object per part, each with its filament.

    The least Orca's reader needs (OrcaSlicer v2.5.3 src/libslic3r/Format/bbs_3mf.cpp):
    3D/3dmodel.model holds one mesh object and one build item per part, and
    Metadata/model_settings.config gives each <object id> its `extruder` (the 1-based
    filament slot) and one <part> whose id is the mesh object's own id, which is how
    _generate_volumes_new matches a volume to its mesh when the build item points at a
    mesh directly. The file names no application, so Orca reads it as another vendor's
    3MF and takes no plates or settings from it; model_settings.config is read anyway.
    Each mesh is centred on its footprint and rests on z=0; the item transform moves it."""
    _same_count(parts, placements)
    objects, items, settings = [], [], []
    for oid, (p, pl, name) in enumerate(zip(parts, placements, _stems(parts)), 1):
        t, at = _turned(p, pl)
        objects.append(_mesh_xml(oid, name, t))
        items.append(f'<item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 {_g(at[0])} '
                     f'{_g(at[1])} 0" printable="1"/>')
        settings.append(
            f'<object id="{oid}"><metadata key="name" value="{_attr(name)}"/>'
            f'<metadata key="extruder" value="{int(pl.get("filament", 1))}"/>'
            f'<part id="{oid}" subtype="normal_part"><metadata key="name" value="{_attr(name)}"/>'
            f'<metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/></part></object>')
    model = (f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" '
             f'xmlns="{_CORE}"><resources>{"".join(objects)}</resources>'
             f'<build>{"".join(items)}</build></model>')
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("3D/3dmodel.model", model)
        z.writestr("Metadata/model_settings.config",
                   f'<?xml version="1.0" encoding="UTF-8"?>\n<config>{"".join(settings)}</config>')
    return path


# ---------------------------------------------------------------- moving a project's objects

def _same_bed(cfg: dict, machine: dict) -> bool:
    """Whether the bed a project was saved for is the bed being sliced for. When it isn't,
    Orca's CLI moves every object to suit the new bed (OrcaSlicer.cpp shrink_to_new_bed),
    so placements written into the file would not be where they end up."""
    for key in ("printable_area", "bed_exclude_area"):
        a, b = _pts(cfg.get(key)), _pts(machine.get(key))
        if a.shape != b.shape or not np.allclose(a, b):
            return False
    try:
        return math.isclose(float(cfg.get("printable_height") or 0),
                            float(machine.get("printable_height") or 0))
    except (TypeError, ValueError):
        return False


def keeps_project(models: list[Path], entries: list, machine: dict) -> bool:
    """Whether pack / placements can slice the project 3MF itself with only its objects
    moved (place_in_project), which keeps its modifiers, negative parts, per-object
    settings and paint. That needs: one model, an Orca or Bambu project (it has a
    model_settings.config), nothing but x, y and rotation asked of any part, at most
    one plate (Orca takes each object's plate from the file, PartPlateList::
    load_from_3mf_structure, so objects moved off plate 2 would still count as on it),
    and the bed the file was saved for (_same_bed).
    entries: every placement and `parts` entry given. machine: the machine profile's
    printable_area, bed_exclude_area and printable_height."""
    if len(models) != 1 or Path(models[0]).suffix.lower() != ".3mf":
        return False
    if any(k in e for e in entries if isinstance(e, dict) for k in _SPEC_KEYS):
        return False
    try:
        with zipfile.ZipFile(models[0]) as z:
            names = {n.lstrip("/") for n in z.namelist()}
            if "Metadata/model_settings.config" not in names or "3D/3dmodel.model" not in names:
                return False
            cfg = ET.fromstring(z.read("Metadata/model_settings.config"))
            if len(cfg.findall("plate")) > 1:
                return False
            if "Metadata/project_settings.config" not in names:
                return True
            return _same_bed(json.loads(z.read("Metadata/project_settings.config")), machine)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile, ET.ParseError):
        return False  # read_parts reports what is wrong with the file


def _transform_text(m: np.ndarray, unit: float) -> str:
    """4x4 for column vectors (mm) -> 3MF transform text, the inverse of _matrix."""
    return " ".join(_g(v) for v in [*m[:3, :3].T.ravel(), *(m[:3, 3] / unit)])


_ITEM = re.compile(r"<item\b[^>]*>")
_TRANSFORM = re.compile(r"""\btransform\s*=\s*("[^"]*"|'[^']*')""")


def _moved_items(text: str, parts: list[Part], placements: list[dict], name: str) -> str:
    """3D/3dmodel.model with each printable build item turned about Z and moved to its
    placement. Edited as text: re-serialising would rename the namespace prefixes
    (p:path, p:UUID) that Orca's reader looks up literally."""
    build = re.search(r"<build\b.*?</build>", text, re.S)
    root = ET.fromstring(text)
    unit = _UNITS.get(root.get("unit"), 1.0)
    todo = list(zip(parts, placements))
    if build is None:
        raise LayoutError(f"{name}: no build section in 3D/3dmodel.model")

    def move(match: re.Match) -> str:
        tag = match.group(0)
        attrs = dict(re.findall(r"""([\w:]+)\s*=\s*["']([^"']*)["']""", tag))
        if attrs.get("printable", "1").strip().lower() in ("0", "false"):
            return tag
        if not todo:
            raise LayoutError(f"{name}: more printable build items than parts read")
        p, pl = todo.pop(0)
        r = float(pl.get("rotation", 0))
        m = _matrix(attrs.get("transform"))
        m[:3, 3] *= unit
        turn = np.eye(4)
        turn[:3, :3] = _axis_rot(2, r)
        m = turn @ m
        _, _, c = footprint(_hull(p.xy()), r)  # p.tris already carry the item's old transform
        m[0, 3] += float(pl["x"]) - c[0]
        m[1, 3] += float(pl["y"]) - c[1]
        new = f'transform="{_transform_text(m, unit)}"'
        if _TRANSFORM.search(tag):
            return _TRANSFORM.sub(lambda _: new, tag, count=1)
        return tag[:5] + " " + new + tag[5:]

    moved = _ITEM.sub(move, build.group(0))
    if todo:
        raise LayoutError(f"{name}: {len(todo)} more parts read than printable build items")
    return text[:build.start()] + moved + text[build.end():]


def place_in_project(src: Path, parts: list[Part], placements: list[dict],
                     out_dir: Path) -> Path:
    """A copy of a project 3MF (see keeps_project) with only its build items' transforms
    changed: each object is turned about Z and moved so the centre of its printable
    footprint is at x, y. Its height above the bed stays as saved. Everything else in
    the file is copied as it is, so Orca slices the same modifiers, negative parts,
    per-object settings and paint. parts: read_parts([src], whole=True)."""
    _same_count(parts, placements)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / Path(src).name
    with zipfile.ZipFile(src) as z, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as w:
        for info in z.infolist():
            data = z.read(info.filename)
            if info.filename.lstrip("/") == "3D/3dmodel.model":
                data = _moved_items(data.decode("utf-8"), parts, placements,
                                    Path(src).name).encode("utf-8")
            w.writestr(info.filename, data)
    return out
