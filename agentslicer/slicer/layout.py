"""Plate layout: read parts, pack them onto the bed, and place them where asked.

Orca's CLI arrange is good but, on a crowded plate, it moves what doesn't fit onto
another plate. Here parts can instead be packed tightly onto one plate (by their
rotated bounding boxes) or put exactly where the caller says; the meshes are
transformed and written as STL, and Orca slices them with its arrange off.

Coordinates are Orca's bed coordinates in mm (P2S: 0..256 on X and Y, origin front
left). A placement's x, y is the centre of the part's footprint after rotating it
`rotation` degrees counterclockwise about Z from its orientation in the file.
"""

from __future__ import annotations

import math
import re
from collections import Counter
import struct
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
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


def _read_3mf(path: Path) -> list[tuple[str, np.ndarray, list[str]]]:
    """One (name, triangles, dropped) per printable build item, in mm, with component and
    item transforms applied. Only normal parts are in the triangles: modifiers and support
    blockers/enforcers are named in `dropped`, and a negative part raises."""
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
                if kind == "negative_part":
                    raise LayoutError(
                        f"{path.name}: object '{name}' has a negative part ({vol}). Packing "
                        f"or placing parts can't keep it, and without it the cut-out would "
                        f"print solid. Slice this file with arrange=\"orca\" or "
                        f"arrange=\"off\" and no placements.")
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


def read_parts(models: list[Path]) -> list[Part]:
    parts = []
    for m in models:
        m = Path(m)
        s = m.suffix.lower()
        if s == ".stl":
            parts.append(Part(str(m), m.stem, _read_stl(m)))
        elif s == ".obj":
            parts.append(Part(str(m), m.stem, _read_obj(m)))
        elif s == ".3mf":
            parts += [Part(str(m), n, t, d) for n, t, d in _read_3mf(m)]
        else:
            raise LayoutError(f"{m.name}: plate layout reads STL, OBJ and 3MF (convert "
                              f"{s or 'this file'} to STL first)")
    return parts


def dropped_warnings(parts: list[Part]) -> list[str]:
    """One warning per 3MF volume left out of a part (a file listed twice warns once)."""
    return list(dict.fromkeys(
        f"{Path(p.model).name}: {d} on object '{p.name}' was not kept (an STL can't carry "
        f"it); slice the 3MF itself with arrange=\"orca\" or \"off\" to keep it"
        for p in parts for d in p.dropped))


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


def write_placed(parts: list[Part], placements: list[dict], out_dir: Path) -> list[Path]:
    """Rotate and move each part to its placement (resting on z=0); write binary STLs.
    Give each call its own out_dir: same-named parts overwrite, nothing else is touched."""
    if len(placements) != len(parts):
        raise LayoutError(f"{len(placements)} placements for {len(parts)} parts (3MF files "
                          f"count one part per object; see plate_layout)")
    out_dir.mkdir(parents=True, exist_ok=True)
    paths, used = [], {}
    for p, pl in zip(parts, placements):
        r = float(pl.get("rotation", 0))
        rot = np.eye(3)
        rot[:2, :2] = _rot(r)
        t = p.tris @ rot.T
        _, _, c = footprint(_hull(p.xy()), r)
        t[:, :, 0] += float(pl["x"]) - c[0]
        t[:, :, 1] += float(pl["y"]) - c[1]
        t[:, :, 2] -= t[:, :, 2].min()
        stem = re.sub(r"[^\w.-]+", "_", p.name).strip("_") or "part"
        used[stem] = used.get(stem, 0) + 1
        name = stem if used[stem] == 1 else f"{stem}_{used[stem]}"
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
