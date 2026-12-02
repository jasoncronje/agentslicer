"""Mesh lint: geometry problems that make a slice fail or print wrong, found before slicing.

Works on the triangles layout.read_parts gives (file coordinates, mm). No mesh library:
vertices are welded on a fine grid and the edges counted.
"""

from __future__ import annotations

import numpy as np

WELD = 1e-4          # mm: vertices closer than this are the same vertex
MAX_SHELLS = 200     # shells compared pairwise for nesting / floating
TINY_MM = 3.0        # largest side under this: likely the wrong unit
FLOAT_GAP = 0.2      # mm above the part's lowest point counts as off the bed


def _issue(severity: str, check: str, text: str, **extra) -> dict:
    return {"severity": severity, "check": check, "text": text, **extra}


def _weld(tris: np.ndarray) -> np.ndarray:
    """(n, 3) vertex indices for (n, 3, 3) triangles."""
    q = np.round(tris.reshape(-1, 3) / WELD).astype(np.int64)
    _, idx = np.unique(q, axis=0, return_inverse=True)
    return idx.reshape(-1, 3)


def _components(faces: np.ndarray, nverts: int) -> np.ndarray:
    """Shell label per face: faces sharing a vertex are one shell (vectorised union-find)."""
    lab = np.arange(nverts)
    a = np.concatenate([faces[:, 0], faces[:, 1]])
    b = np.concatenate([faces[:, 1], faces[:, 2]])
    while True:
        la, lb = lab[a], lab[b]
        m = np.minimum(la, lb)
        new = lab.copy()
        np.minimum.at(new, la, m)
        np.minimum.at(new, lb, m)
        new = new[new]
        while not np.array_equal(new, new[new]):
            new = new[new]
        if np.array_equal(new, lab):
            break
        lab = new
    _, shell = np.unique(lab[faces[:, 0]], return_inverse=True)
    return shell


def _volume(tris: np.ndarray) -> float:
    return float(np.einsum("ij,ij->i", tris[:, 0], np.cross(tris[:, 1], tris[:, 2])).sum() / 6)


def _inside(point: np.ndarray, tris: np.ndarray) -> bool:
    """Ray cast along +X (slightly skewed to dodge edges): odd crossings = inside."""
    d = np.array([1.0, 1.3e-3, 2.7e-3])
    v0, e1, e2 = tris[:, 0], tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]
    p = np.cross(d, e2)
    det = np.einsum("ij,ij->i", e1, p)
    ok = np.abs(det) > 1e-12
    inv = np.where(ok, 1.0 / np.where(ok, det, 1), 0)
    t = point - v0
    u = np.einsum("ij,ij->i", t, p) * inv
    q = np.cross(t, e1)
    v = (q @ d) * inv
    s = np.einsum("ij,ij->i", e2, q) * inv
    hit = ok & (u >= 0) & (v >= 0) & (u + v <= 1) & (s > 1e-9)
    return bool(hit.sum() % 2)


# ---------------------------------------------------------------- spatial grid + rays

SAMPLES = 3000         # surface points probed for wall thickness and gaps
MAX_PAIRS = 20_000_000  # candidate (point|triangle, triangle) pairs before giving up
BIG_CELLS = 512        # a triangle spanning more cells is tested against everything
WARPY = {"ABS", "ASA", "PA", "PA6", "PA12", "PAHT", "PC", "PP", "PPS", "NYLON", "HIPS", "PET"}


class _Grid:
    """Triangles bucketed by the cells their bounding boxes cover."""

    def __init__(self, tris: np.ndarray, h: float):
        self.h = h
        lo = np.floor(tris.min(1) / h).astype(np.int64)
        hi = np.floor(tris.max(1) / h).astype(np.int64)
        span = hi - lo + 1
        cnt = span.prod(1)
        big = cnt > BIG_CELLS
        self.big = np.flatnonzero(big)
        ids = np.flatnonzero(~big)
        c, s, l = cnt[ids], span[ids], lo[ids]
        tid = np.repeat(ids, c)
        local = np.arange(int(c.sum())) - np.repeat(np.cumsum(c) - c, c)
        sx, sy = np.repeat(s[:, 0], c), np.repeat(s[:, 1], c)
        cell = np.repeat(l, c, axis=0) + np.stack(
            [local % sx, (local // sx) % sy, local // (sx * sy)], 1)
        key = self.key(cell)
        order = np.argsort(key, kind="stable")
        self.keys, self.tid = key[order], tid[order]

    @staticmethod
    def key(cell: np.ndarray) -> np.ndarray:
        c = cell + (1 << 20)
        return (c[:, 0] << 42) | (c[:, 1] << 21) | c[:, 2]

    def near(self, pts: np.ndarray, r: float) -> tuple[np.ndarray, np.ndarray]:
        """(point index, triangle index) pairs: triangles whose cells touch each point's
        box of half-size r (r <= h / 2). Big triangles pair with every point."""
        base = np.floor(pts / self.h).astype(np.int64)
        frac = pts / self.h - base
        step = np.where(frac < 0.5, -1, 1) * ((frac < r / self.h) | (frac > 1 - r / self.h))
        pi, ti = [], []
        for corner in range(8):
            off = np.array([(corner >> k) & 1 for k in range(3)])
            if corner and not (step[:, off.astype(bool)] != 0).all(1).any():
                continue
            use = (step[:, off.astype(bool)] != 0).all(1) if corner else np.ones(len(pts), bool)
            cell = base[use] + step[use] * off
            k = self.key(cell)
            a, b = np.searchsorted(self.keys, k, "left"), np.searchsorted(self.keys, k, "right")
            n = b - a
            pid = np.repeat(np.flatnonzero(use), n)
            local = np.arange(int(n.sum())) - np.repeat(np.cumsum(n) - n, n)
            pi.append(pid)
            ti.append(self.tid[np.repeat(a, n) + local])
        if len(self.big):
            pi.append(np.repeat(np.arange(len(pts)), len(self.big)))
            ti.append(np.tile(self.big, len(pts)))
        return np.concatenate(pi), np.concatenate(ti)

    def pairs(self) -> tuple[np.ndarray, np.ndarray]:
        """Unique (i < j) triangle pairs sharing a cell, plus every big triangle with all."""
        starts = np.flatnonzero(np.r_[True, self.keys[1:] != self.keys[:-1]])
        size = np.diff(np.r_[starts, len(self.keys)])
        rank = np.arange(len(self.keys)) - np.repeat(starts, size)
        after = np.repeat(size, size) - rank - 1
        if int(after.sum()) > MAX_PAIRS:
            raise OverflowError
        first = np.repeat(np.arange(len(self.keys)), after)
        local = np.arange(int(after.sum())) - np.repeat(np.cumsum(after) - after, after)
        i, j = self.tid[first], self.tid[first + 1 + local]
        n = int(max(self.tid.max(initial=0), self.big.max(initial=0))) + 1
        if len(self.big):
            i = np.r_[i, np.repeat(self.big, n)]
            j = np.r_[j, np.tile(np.arange(n), len(self.big))]
        lo, hi = np.minimum(i, j), np.maximum(i, j)
        k = np.unique(lo[lo != hi] * n + hi[lo != hi])
        return k // n, k % n


def _ray_t(o: np.ndarray, d: np.ndarray, tri: np.ndarray) -> np.ndarray:
    """Möller-Trumbore, vectorised: distance along d to each triangle, inf on a miss."""
    v0, e1, e2 = tri[:, 0], tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]
    p = np.cross(d, e2)
    det = np.einsum("ij,ij->i", e1, p)
    ok = np.abs(det) > 1e-14
    inv = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0.0)
    t = o - v0
    u = np.einsum("ij,ij->i", t, p) * inv
    q = np.cross(t, e1)
    v = np.einsum("ij,ij->i", d, q) * inv
    s = np.einsum("ij,ij->i", e2, q) * inv
    hit = ok & (u >= 0) & (v >= 0) & (u + v <= 1)
    return np.where(hit, s, np.inf)


def _thickness(tris: np.ndarray, shell: np.ndarray, sign: float, reach: float,
               gap_reach: float, rng: np.random.Generator) -> dict | None:
    """Probe the surface: ray inward (wall thickness) and outward (gap to the mesh).
    A wall is the back of the same shell; a gap ends on the front of any surface, so
    overlapping shells don't read as thin walls or gaps."""
    n = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]) * sign
    area = np.linalg.norm(n, axis=1)
    if area.sum() <= 0:
        return None
    n = n / np.where(area > 0, area, 1)[:, None]
    face = rng.choice(len(tris), SAMPLES, p=area / area.sum())
    a, b = rng.random(SAMPLES), rng.random(SAMPLES)
    flip = a + b > 1
    a, b = np.where(flip, 1 - a, a), np.where(flip, 1 - b, b)
    t = tris[face]
    pts = t[:, 0] + a[:, None] * (t[:, 1] - t[:, 0]) + b[:, None] * (t[:, 2] - t[:, 0])
    r = max(reach, gap_reach)
    grid = _Grid(tris, max(2 * r, float(np.median(np.ptp(tris, axis=1).max(1))), 1.0))
    pi, ti = grid.near(pts, r)
    if len(pi) > MAX_PAIRS:
        return None
    keep = ti != face[pi]
    pi, ti = pi[keep], ti[keep]
    nrm = n[face[pi]]
    facing = np.einsum("ij,ij->i", nrm, n[ti])  # > 0: the hit face points the same way
    inward = np.where((shell[ti] == shell[face[pi]]) & (facing < 0),
                      _ray_t(pts[pi], -nrm, tris[ti]), np.inf)
    outward = np.where(facing < 0, _ray_t(pts[pi], nrm, tris[ti]), np.inf)
    wall = np.full(SAMPLES, np.inf)
    gap = np.full(SAMPLES, np.inf)
    np.minimum.at(wall, pi, np.where(inward > 1e-5, inward, np.inf))
    np.minimum.at(gap, pi, np.where(outward > 1e-5, outward, np.inf))
    return {"pts": pts, "wall": wall, "gap": gap, "total_area": float(area.sum() / 2)}


def _region(pts: np.ndarray, mask: np.ndarray, values: np.ndarray, total_area: float) -> dict:
    share = mask.mean()
    return {"thinnest_mm": round(float(values[mask].min()), 2),
            "area_mm2": round(float(share * total_area), 1),
            "around_mm": [round(float(c), 1) for c in pts[mask].mean(0)]}


def _seg_hits(a: np.ndarray, b: np.ndarray, tri: np.ndarray) -> np.ndarray:
    """Does segment a->b cross the triangle (strictly inside the segment)?"""
    d = b - a
    t = _ray_t(a, d, tri)
    return (t > 1e-7) & (t < 1 - 1e-7)


def _self_intersections(tris: np.ndarray, faces: np.ndarray, shell: np.ndarray) -> dict | None:
    """Triangle pairs that cut through each other (not neighbours), per same / other shell."""
    edge = float(np.median(np.ptp(tris, axis=1).max(1)))
    span = float(np.ptp(tris.reshape(-1, 3), axis=0).max())
    grid = _Grid(tris, max(edge, span / 256, 1e-3))
    try:
        i, j = grid.pairs()
    except OverflowError:
        return None
    share = (faces[i][:, :, None] == faces[j][:, None, :]).any((1, 2))
    i, j = i[~share], j[~share]
    if not len(i):
        return {"same": 0, "other": 0}
    bi, bj = tris[i], tris[j]
    lo_ok = np.all((bi.min(1) <= bj.max(1)) & (bj.min(1) <= bi.max(1)), axis=1)
    i, j, bi, bj = i[lo_ok], j[lo_ok], bi[lo_ok], bj[lo_ok]
    hit = np.zeros(len(i), bool)
    for k in range(3):
        hit |= _seg_hits(bi[:, k], bi[:, (k + 1) % 3], bj)
        hit |= _seg_hits(bj[:, k], bj[:, (k + 1) % 3], bi)
    same = shell[i[hit]] == shell[j[hit]]
    return {"same": int(same.sum()), "other": int((~same).sum()),
            "around_mm": [round(float(c), 1) for c in tris[i[hit]].reshape(-1, 3).mean(0)]
            if hit.any() else None}


def _bed_contact(tris: np.ndarray, zmin: float) -> tuple[float, np.ndarray]:
    """Area (mm²) and xy points of the faces lying flat on the bed."""
    n = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    area = np.linalg.norm(n, axis=1) / 2
    flat = (np.abs(n[:, 2]) >= 0.99 * 2 * np.where(area > 0, area, 1)) \
        & (tris[:, :, 2].max(1) <= zmin + 0.05)
    return float(area[flat].sum()), tris[flat][:, :, :2].reshape(-1, 2)


def _stability(tris: np.ndarray, lo: np.ndarray, size: np.ndarray, material: str | None,
               issues: list[dict]) -> dict:
    from agentslicer.slicer import layout  # local: layout imports nothing from here
    contact, pts = _bed_contact(tris, float(lo[2]))
    hull = layout._hull(tris[:, :, :2].reshape(-1, 2))
    foot = float(layout._area(hull)) if len(hull) >= 3 else 0.0
    if len(pts) >= 3:
        ch = layout._hull(pts)
        r = layout.tightest_rotation(ch)
        w, d, _ = layout.footprint(ch, r)
        base = min(w, d)
    else:
        base = 0.0
    h = float(size[2])
    if contact < 1.0:
        issues.append(_issue("warning", "bed_contact",
                             "Nothing lies flat on the bed: the part touches it at a point or "
                             "edge, so the first layer has almost nothing to grip. Lay it on a "
                             "flat face, cut a flat bottom, or print with support and a brim."))
    elif contact < 0.05 * foot and contact < 100:
        issues.append(_issue("warning", "bed_contact",
                             f"Only {contact:.0f} mm² touches the bed under a {foot:.0f} mm² "
                             "footprint: weak adhesion, it can pop off. Add a brim or lay it on "
                             "a larger face.", contact_mm2=round(contact, 1)))
    if contact >= 1.0 and base > 0 and h > 30 and h / base > 4:
        issues.append(_issue("warning", "tipping",
                             f"{h:.0f} mm tall on a base {base:.1f} mm wide (ratio "
                             f"{h / base:.0f}:1): the nozzle can knock it over late in the "
                             "print. Add a brim, lay it down, or slow the upper layers.",
                             ratio=round(h / base, 1)))
    if material:
        kind = material.upper().replace("+", "").split("-")[0].split()[0]
        long_side = float(max(size[0], size[1]))
        if kind in WARPY and (long_side > 100 or contact > 3000):
            issues.append(_issue("warning", "warping",
                                 f"{material} shrinks as it cools: a {long_side:.0f} mm long "
                                 f"base ({contact:.0f} mm² on the bed) is likely to lift at the "
                                 "corners. Use an enclosed, heated chamber, a brim, and a "
                                 "glue-coated textured plate; round sharp corners if you can.",
                                 material=material))
    return {"bed_contact_mm2": round(contact, 1), "footprint_mm2": round(foot, 1)}


def check(tris: np.ndarray, bed: dict | None = None, height: float | None = None,
          nozzle: float = 0.4, material: str | None = None) -> dict:
    """Lint one part. bed: layout.bed(...) of the machine; height: its printable height;
    nozzle: diameter (mm) for the thin-wall and gap limits; material: filament type
    (e.g. "ABS") for the warping check."""
    issues: list[dict] = []
    n = len(tris)
    if n == 0:
        return {"triangles": 0, "ok": False,
                "issues": [_issue("error", "empty", "The part has no triangles.")]}
    lo, hi = tris.reshape(-1, 3).min(0), tris.reshape(-1, 3).max(0)
    size = hi - lo
    faces = _weld(tris)

    degenerate = ((faces[:, 0] == faces[:, 1]) | (faces[:, 1] == faces[:, 2])
                  | (faces[:, 0] == faces[:, 2]))
    area2 = np.linalg.norm(np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]), axis=1)
    degenerate |= area2 < 1e-10
    if (k := int(degenerate.sum())):
        issues.append(_issue("info", "degenerate_faces",
                             f"{k} zero-area triangles (harmless; slicers drop them).", count=k))
    good = ~degenerate
    faces_g, tris_g = faces[good], tris[good]

    # Edges: an edge of a closed, consistently wound mesh is used twice, once each way.
    directed = np.concatenate([faces_g[:, [0, 1]], faces_g[:, [1, 2]], faces_g[:, [2, 0]]])
    und = np.sort(directed, axis=1)
    keys, inv, counts = np.unique(und, axis=0, return_inverse=True, return_counts=True)
    inv = inv.reshape(-1)
    open_edges = int((counts == 1).sum())
    nonmanifold = int((counts > 2).sum())
    forward = (directed[:, 0] < directed[:, 1]).astype(np.int64)
    fwd_per = np.bincount(inv, weights=forward, minlength=len(keys))
    flipped = int(((counts == 2) & (fwd_per != 1)).sum())
    watertight = open_edges == 0 and nonmanifold == 0
    if open_edges:
        issues.append(_issue("error", "open_edges",
                             f"Not watertight: {open_edges} edges border a hole. The slicer "
                             "guesses at the inside, which can drop walls or fill gaps wrongly; "
                             "repair the mesh (Orca: right-click > Fix model).", count=open_edges))
    if nonmanifold:
        issues.append(_issue("error", "non_manifold_edges",
                             f"{nonmanifold} edges are shared by more than two faces "
                             "(touching or overlapping shells). Slices there can come out "
                             "missing or doubled.", count=nonmanifold))
    if flipped:
        issues.append(_issue("warning", "flipped_faces",
                             f"{flipped} edges join faces wound opposite ways: some triangles "
                             "face inward. Slicers usually cope; repairing removes the risk.",
                             count=flipped))

    shell = _components(faces_g, int(faces.max()) + 1) if len(faces_g) else np.zeros(0, int)
    nshell = int(shell.max()) + 1 if len(shell) else 0
    vol = _volume(tris_g)
    if watertight and vol < 0:
        issues.append(_issue("error", "inside_out",
                             "The whole mesh is inside out (every face points inward). "
                             "Flip the normals before slicing."))

    if 1 < nshell <= MAX_SHELLS:
        boxes = []
        for s in range(nshell):
            t = tris_g[shell == s]
            boxes.append((t.reshape(-1, 3).min(0), t.reshape(-1, 3).max(0), t))
        nested, floating = [], []
        for i, (a_lo, a_hi, a_t) in enumerate(boxes):
            host = None
            for j, (b_lo, b_hi, b_t) in enumerate(boxes):
                if i != j and np.all(a_lo >= b_lo) and np.all(a_hi <= b_hi) \
                        and _inside(a_t[0].mean(0), b_t):
                    host = j
                    break
            if host is not None:
                nested.append((i, host, _volume(a_t)))
                continue
            if a_lo[2] > lo[2] + FLOAT_GAP:
                below = any(j != i and b_hi[2] >= a_lo[2] - FLOAT_GAP
                            and b_lo[2] < a_lo[2] - 1e-6
                            and np.all(b_lo[:2] <= a_hi[:2]) and np.all(b_hi[:2] >= a_lo[:2])
                            for j, (b_lo, b_hi, _) in enumerate(boxes))
                if not below:
                    floating.append((i, float(a_lo[2] - lo[2])))
        if nested:
            same = sum(1 for _, _, v in nested if v > 0)
            text = (f"{len(nested)} shell(s) sit inside another shell. ")
            if same:
                text += (f"{same} face outward like the outer one: slicers treat such an inner "
                         "surface as more outside wall, so it prints walls and solid skin "
                         "around it instead of infill, or fills it solid. Usually an export "
                         "mistake: delete the inner shell, or merge the shells.")
            else:
                text += ("They face inward, so they cut a hollow (a void) inside the part, "
                         "with walls around it. Fine if the hollow is meant.")
            issues.append(_issue("warning" if same else "info", "nested_shells", text,
                                 count=len(nested), outward=same))
        if floating:
            gaps = ", ".join(f"{g:.1f}" for _, g in floating[:5])
            issues.append(_issue("error", "floating_shells",
                                 f"{len(floating)} separate piece(s) start above the bed with "
                                 f"nothing under them (gap mm: {gaps}). They print in mid-air "
                                 "unless support reaches them.", count=len(floating)))
        if not nested and not floating:
            issues.append(_issue("info", "shells", f"{nshell} separate shells (shells that touch "
                                 "or overlap merge when sliced).", count=nshell))

    if float(size.max()) < TINY_MM:
        issues.append(_issue("warning", "tiny",
                             f"Largest side is {size.max():.2f} mm: the file may be in cm, "
                             "inches or metres. Scale it if that is wrong."))
    thin = [ax for ax, s in zip("xyz", size) if s < 2 * nozzle]
    if thin and float(size.max()) >= TINY_MM:
        issues.append(_issue("warning", "thin",
                             f"Only {min(size):.2f} mm thick along {', '.join(thin)}: thinner "
                             f"than two {nozzle} mm lines, it may print partly or not at all."))

    extra = {}
    skipped = []
    if len(tris_g):
        extra = _stability(tris_g, lo, size, material, issues)
    if watertight and not flipped and len(tris_g):
        probe = _thickness(tris_g, shell, -1.0 if vol < 0 else 1.0, 2 * nozzle, 0.3,
                           np.random.default_rng(0))
        if probe is None:
            skipped.append("thin_walls")
        else:
            floor = max(3, int(0.005 * SAMPLES))
            wall, gap, pts, area = probe["wall"], probe["gap"], probe["pts"], probe["total_area"]
            under = wall < nozzle
            weak = (wall >= nozzle) & (wall < 2 * nozzle)
            if under.sum() >= floor:
                issues.append(_issue("warning", "thin_walls",
                                     f"Walls or details thinner than the {nozzle} mm nozzle "
                                     "(fine pins, text, knife edges): they won't print or "
                                     "will come out partial. Thicken them, or try a smaller "
                                     "nozzle.", **_region(pts, under, wall, area)))
            if weak.sum() >= floor:
                issues.append(_issue("info", "thin_walls_single_line",
                                     f"Walls {nozzle}-{2 * nozzle:.1f} mm thick print as one "
                                     "or two lines: weak and easy to break.",
                                     **_region(pts, weak, wall, area)))
            tight = gap < 0.3
            if tight.sum() >= floor:
                issues.append(_issue("warning", "narrow_gaps",
                                     "Gaps under 0.3 mm between surfaces (print-in-place "
                                     "clearances, engraved text, slots): they will likely "
                                     "fuse shut. Widen them to 0.3-0.5 mm.",
                                     **_region(pts, tight, gap, area)))
    elif len(tris_g):
        skipped.append("thin_walls (needs a watertight mesh with consistent faces)")
    if len(tris_g):
        si = _self_intersections(tris_g, faces_g, shell)
        if si is None:
            skipped.append("self_intersection (mesh too dense)")
        elif si["same"]:
            issues.append(_issue("warning", "self_intersecting",
                                 f"{si['same']} triangle pairs cut through each other within "
                                 "one shell: the surface folds through itself, so the slicer "
                                 "can misjudge inside and outside there (missing walls, holes "
                                 "in layers). Repair the mesh.", count=si["same"],
                                 around_mm=si["around_mm"]))
        elif si["other"]:
            issues.append(_issue("info", "overlapping_shells",
                                 f"Separate shells overlap ({si['other']} crossing triangle "
                                 "pairs); the slicer merges them, which is usually fine.",
                                 count=si["other"]))
    if bed is not None:
        bw, bd = bed["size"]
        fits = (size[0] <= bw and size[1] <= bd) or (size[1] <= bw and size[0] <= bd)
        if not fits:
            issues.append(_issue("error", "too_big",
                                 f"{size[0]:.0f} x {size[1]:.0f} mm footprint does not fit "
                                 f"the {bw:.0f} x {bd:.0f} mm bed in any 90-degree turn "
                                 "(try another rotation or scale it down)."))
    if height is not None and size[2] > height:
        issues.append(_issue("error", "too_tall",
                             f"{size[2]:.1f} mm tall; the printer builds up to {height:.0f} mm."))

    return {
        "triangles": n,
        "size_mm": [round(float(s), 2) for s in size],
        "volume_cm3": round(abs(vol) / 1000, 3) if watertight else None,
        "shells": nshell,
        "watertight": watertight,
        **extra,
        "ok": not any(i["severity"] == "error" for i in issues),
        "issues": issues,
        **({"skipped": skipped} if skipped else {}),
    }


# ---------------------------------------------------------------- after slicing

def _num(v) -> float | None:
    try:
        return float(str(v).split(",")[0].strip().rstrip("%"))
    except (TypeError, ValueError):
        return None


def solid_check(features: dict, settings: dict) -> dict | None:
    """Is the inside printed solid where infill was expected? features: analyze()'s
    per-feature dict; settings: the slice's config ("; key = value" lines of the G-code).
    Returns None when the inside is mostly sparse infill (or there is no inside)."""
    sparse = features.get("Sparse infill", {}).get("filament_mm", 0.0)
    solid = features.get("Internal solid infill", {}).get("filament_mm", 0.0)
    total = sum(f.get("filament_mm", 0.0) for f in features.values()) or 1.0
    inside = sparse + solid
    if inside <= 0:
        return None
    density = _num(settings.get("sparse_infill_density"))
    share = solid / inside
    out = {"solid_share_of_infill": round(share, 2),
           "solid_share_of_print": round(solid / total, 2),
           "sparse_infill_density": settings.get("sparse_infill_density")}
    if density is not None and density >= 100:
        out["text"] = ("sparse_infill_density is 100%, so the whole inside prints solid. "
                       "Lower it (15-25% is normal) unless the part must be solid.")
        return out
    if share < 0.6 or solid / total < 0.15:
        return None
    causes = []
    if sparse == 0:
        causes.append("no sparse infill at all: every inside region is thinner than the walls "
                      "plus top and bottom shells, or smaller than minimum_sparse_infill_area "
                      f"({settings.get('minimum_sparse_infill_area', '?')} mm²), so Orca "
                      "fills it solid")
    else:
        causes.append("small inside regions under minimum_sparse_infill_area "
                      f"({settings.get('minimum_sparse_infill_area', '?')} mm²) are filled solid")
    tops, bots = _num(settings.get("top_shell_layers")), _num(settings.get("bottom_shell_layers"))
    if (tops or 0) + (bots or 0) > 10:
        causes.append(f"many solid shell layers (top {tops:.0f}, bottom {bots:.0f})")
    walls = _num(settings.get("wall_loops"))
    if walls and walls > 4:
        causes.append(f"{walls:.0f} wall loops")
    if settings.get("ensure_vertical_shell_thickness") in ("ensure_all", "1"):
        causes.append("ensure_vertical_shell_thickness adds solid fill under sloped surfaces")
    out["text"] = (f"The inside is {share:.0%} solid infill, not sparse infill: it uses more "
                   "filament and time than expected. Likely: " + "; ".join(causes) + ". If the "
                   "model has an inner shell, check_model reports it as nested_shells.")
    return out
