"""Mesh lint: geometry problems that make a slice fail or print wrong, found before slicing.

Works on the triangles layout.read_parts gives (file coordinates, mm). No mesh library:
vertices are welded on a fine grid and the edges counted.
"""

from __future__ import annotations

import numpy as np

WELD = 1e-4          # mm: vertices closer than this are the same vertex
MAX_SHELLS = 200     # shells compared pairwise for nesting / floating
THIN_MM = 0.8        # thinner than two 0.4 mm lines in a direction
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


def check(tris: np.ndarray, bed: dict | None = None, height: float | None = None) -> dict:
    """Lint one part. bed: layout.bed(...) of the machine; height: its printable height."""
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
    thin = [ax for ax, s in zip("xyz", size) if s < THIN_MM]
    if thin and float(size.max()) >= TINY_MM:
        issues.append(_issue("warning", "thin",
                             f"Only {min(size):.2f} mm thick along {', '.join(thin)}: thinner "
                             f"than two 0.4 mm lines, it may print partly or not at all."))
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
        "ok": not any(i["severity"] == "error" for i in issues),
        "issues": issues,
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
