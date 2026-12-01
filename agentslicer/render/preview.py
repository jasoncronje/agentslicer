"""Render sliced toolpaths to PNG so an agent can look at a print before it runs.

Views:
  iso    3D overview from the front-left, coloured by feature
  top    looking down
  front  looking from the front (-Y)
  layer  one layer, top-down, with seams marked
  plate  the whole bed from above, with every part labelled where it sits

color_by="filament" draws each move in its filament's colour instead of its feature's.
"""

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.collections import LineCollection  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402

from . import filaments as fmod  # noqa: E402
from .gcode import Toolpath, load  # noqa: E402

# Feature colours (chosen for contrast; risky features are warm and bright).
COLORS = {
    "Outer wall": "#e8833a",
    "Inner wall": "#f2c46d",
    "Overhang wall": "#d62728",
    "Sparse infill": "#9b5fc0",
    "Internal solid infill": "#c0458a",
    "Solid infill": "#c0458a",
    "Top surface": "#e0525f",
    "Bottom surface": "#7a9a3a",
    "Bridge": "#1f77ff",
    "Internal Bridge": "#5aa0ff",
    "Gap infill": "#ffffff",
    "Support": "#2ca02c",
    "Support interface": "#17becf",
    "Support transition": "#98df8a",
    "Skirt": "#8c8c8c",
    "Brim": "#8c8c8c",
    "Prime tower": "#7f7f7f",
    "Ironing": "#bcbd22",
}
DEFAULT = "#b0b0b0"
HIDDEN = {"Start", "Custom"}  # purge line, start/end G-code
# Inside the part; hidden in 3D views unless internal=True so the shape reads clearly.
INTERNAL = {"Inner wall", "Sparse infill", "Internal solid infill", "Internal Bridge", "Gap infill"}
BG = fmod.BG
GREY = "#55575c"  # everything that is not highlighted


def _color(name: str) -> str:
    return COLORS.get(name, DEFAULT)


def _by_filament(color_by: str) -> bool:
    if color_by not in ("feature", "filament"):
        raise ValueError(f"color_by must be 'feature' or 'filament', not {color_by!r}")
    return color_by == "filament"


def _filament_colors(tp: Toolpath, idx: np.ndarray, lit: np.ndarray, filaments: list[dict] | None):
    """Per-segment colours by filament for the segments idx, and how each filament that
    has a lit segment is shown (filaments.display)."""
    fil = tp.filament[idx]
    shown = fmod.display(filaments or [], np.unique(fil[lit]).tolist())
    lut = np.full(int(fil.max()) + 1, GREY, dtype=object)
    for i, d in shown.items():
        lut[i] = d["shown_as"]
    return lut[fil], shown


def _filament_handles(shown: dict[int, dict]) -> list:
    return [Line2D([], [], color=d["shown_as"], lw=4, label=d["label"]) for d in shown.values()]


def _shown_info(shown: dict[int, dict]) -> list[dict]:
    return [{k: d[k] for k in ("slot", "type", "color", "shown_as", "note")}
            for d in shown.values()]


def _select(tp: Toolpath, layers: tuple[int, int] | None, internal: bool = True):
    keep = tp.extrude.copy()
    hidden = [i for i, f in enumerate(tp.features) if f in HIDDEN or (not internal and f in INTERNAL)]
    if hidden:
        keep &= ~np.isin(tp.feature, hidden)
    if layers is not None:
        keep &= (tp.layer >= layers[0]) & (tp.layer <= layers[1])
    return keep


def _project(seg: np.ndarray, view: str):
    """Orthographic projection -> (2D segments, depth). Larger depth = nearer."""
    p0, p1 = seg[:, 0:3], seg[:, 3:6]
    if view == "top":
        m = np.array([[1, 0], [0, 1], [0, 0]], dtype=np.float32)
        depth = (p0[:, 2] + p1[:, 2]) / 2
    elif view == "front":
        m = np.array([[1, 0], [0, 0], [0, 1]], dtype=np.float32)
        depth = -(p0[:, 1] + p1[:, 1]) / 2
    else:  # iso: rotate -45 deg about Z, tilt 35 deg
        az, el = np.radians(-45), np.radians(35)
        rz = np.array([[np.cos(az), -np.sin(az), 0], [np.sin(az), np.cos(az), 0], [0, 0, 1]])
        rx = np.array([[1, 0, 0], [0, np.cos(el), -np.sin(el)], [0, np.sin(el), np.cos(el)]])
        r = (rx @ rz).astype(np.float32)
        q0, q1 = p0 @ r.T, p1 @ r.T
        lines = np.stack([np.stack([q0[:, 0], q0[:, 2]], 1), np.stack([q1[:, 0], q1[:, 2]], 1)], 1)
        return lines, -(q0[:, 1] + q1[:, 1]) / 2
    a, b = p0 @ m, p1 @ m
    return np.stack([a, b], 1), depth


def render_camera(tp: Toolpath, out: Path, upto_layer: int | None = None,
                  bed: tuple[float, float] = (256, 256), camera_name: str = "p2s",
                  width: int = 1280) -> dict:
    """What the chamber camera should see once `upto_layer` (0-based) is printed:
    exterior toolpaths over the bed, projected through the calibrated fisheye
    camera model (render/cameras/<camera_name>.json), same framing as camera_frame."""
    from . import camera as cammod

    cam = dict(cammod.load(camera_name))
    k = width / cam["w"]
    cam.update(f=cam["f"] * k, cx=cam["cx"] * k, cy=cam["cy"] * k)
    w, h = width, int(round(cam["h"] * k))
    n = len(tp.layer_z)
    upto = n - 1 if upto_layer is None else max(0, min(upto_layer, n - 1))
    nozzle_z = tp.layer_z[upto] if n else 0.0

    def proj(pts):
        uv, dist = cammod.project(pts, cam, nozzle_z)
        uv[:, 1] = -uv[:, 1]  # image rows grow downwards; matplotlib y grows up
        return uv, dist

    fig = plt.figure(figsize=(w / 100, h / 100), dpi=100, facecolor=BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_facecolor(BG)
    # bed: filled outline + 32 mm grid, subdivided so fisheye curves come out right
    edge = np.concatenate([np.linspace(a, b, 60) for a, b in
                           (((0, 0, 0), (bed[0], 0, 0)), ((bed[0], 0, 0), (bed[0], bed[1], 0)),
                            ((bed[0], bed[1], 0), (0, bed[1], 0)), ((0, bed[1], 0), (0, 0, 0)))])
    uv, _ = proj(edge)
    ok = ~np.isnan(uv).any(1)
    ax.fill(uv[ok, 0], uv[ok, 1], color="#2f6f73", zorder=0)
    for g in np.arange(0, max(bed) + 1, 32):
        for a, b in (((g, 0, 0), (g, bed[1], 0)), ((0, g, 0), (bed[0], g, 0))):
            if g > bed[0] and a[0] == g or g > bed[1] and a[1] == g:
                continue
            uv, _ = proj(np.linspace(a, b, 40))
            ax.plot(uv[:, 0], uv[:, 1], color="#4a9a9f", lw=0.6, zorder=1)
    keep = _select(tp, (0, upto), internal=False)
    idx = np.nonzero(keep)[0]
    if idx.size:
        seg = tp.seg[idx]
        # split long moves so straight toolpaths bend with the lens
        length = np.linalg.norm(seg[:, 3:6] - seg[:, 0:3], axis=1)
        parts = np.clip(np.ceil(length / 8.0), 1, 30).astype(int)
        rep = np.repeat(np.arange(len(seg)), parts)
        t0 = np.concatenate([np.arange(p) / p for p in parts])
        t1 = np.concatenate([(np.arange(p) + 1) / p for p in parts])
        a3 = seg[rep, 0:3] + (seg[rep, 3:6] - seg[rep, 0:3]) * t0[:, None]
        b3 = seg[rep, 0:3] + (seg[rep, 3:6] - seg[rep, 0:3]) * t1[:, None]
        a, da = proj(a3)
        b, db = proj(b3)
        good = ~(np.isnan(a).any(1) | np.isnan(b).any(1))
        order = np.argsort(-(da + db)[good])  # far first
        lines = np.stack([a[good], b[good]], 1)[order]
        feats = tp.feature[idx][rep][good][order]
        cols = [_color(tp.features[f]) for f in feats]
        ax.add_collection(LineCollection(lines, colors=cols, linewidths=1.4, zorder=2))
    ax.set_xlim(0, w)
    ax.set_ylim(-h, 0)
    ax.axis("off")
    fig.text(0.01, 0.985, f"Expected after layer {upto + 1} of {n}  (z={nozzle_z:.2f} mm)",
             color="#ffffff", fontsize=12, va="top")
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, facecolor=BG)
    plt.close(fig)
    return {"image": str(out), "view": "camera", "upto_layer": upto, "nozzle_z": nozzle_z}


def render(tp: Toolpath, out: Path, view: str = "iso", layer: int | None = None,
           highlight: list[str] | None = None, internal: bool = False, size: int = 1100,
           upto_layer: int | None = None, color_by: str = "feature",
           filaments: list[dict] | None = None) -> dict:
    """Draw toolpaths to `out` (PNG). layer is 0-based. highlight: features drawn in
    colour on top, rest grey. internal: also draw infill/inner walls in 3D views.
    upto_layer (0-based): 3D views show only layers up to this one, i.e. what should
    be on the bed at that point of the print. color_by="filament": colour each move by
    its filament, with the colours in filaments (filaments.read) and a slot legend."""
    by_filament = _by_filament(color_by)
    if view == "layer":
        if layer is None:
            raise ValueError("view=layer needs a layer number")
        layer = max(0, min(layer, len(tp.layer_z) - 1))
        keep = _select(tp, (layer, layer))
        proj_view = "top"
    else:
        rng = (0, upto_layer) if upto_layer is not None else None
        keep = _select(tp, rng, internal=internal or bool(highlight))
        proj_view = view
    idx = np.nonzero(keep)[0]
    if idx.size == 0:
        raise ValueError("nothing to draw (no extrusion in selection)")
    lines, depth = _project(tp.seg[idx], proj_view)
    order = np.argsort(depth)  # far first, near last (painter's algorithm)
    if highlight:  # highlighted features always on top
        hl_ids = [i for i, f in enumerate(tp.features) if f in highlight]
        is_hl = np.isin(tp.feature[idx[order]], hl_ids)
        order = np.concatenate([order[~is_hl], order[is_hl]])
    lines, idx = lines[order], idx[order]

    feats = tp.feature[idx]
    lit = np.isin(feats, hl_ids) if highlight else np.ones(len(idx), dtype=bool)
    shown_filaments = {}
    if by_filament:
        colors, shown_filaments = _filament_colors(tp, idx, lit, filaments)
    else:
        cols = np.array([_color(tp.features[f]) for f in range(len(tp.features))], dtype=object)
        colors = cols[feats]
    colors = list(np.where(lit, colors, GREY))
    if view == "iso":  # light shading by height so layers read as a solid
        z = tp.seg[idx, 2]
        low = 0.7 if by_filament else 0.55  # keep a filament's colour recognisable
        shade = low + (1 - low) * (z - z.min()) / max(1e-6, float(np.ptp(z)))
        colors = [_shade(c, s) for c, s in zip(colors, shade)]

    fig = plt.figure(figsize=(size / 100, size / 100), dpi=100, facecolor=BG)
    ax = fig.add_axes([0.02, 0.08, 0.96, 0.86])
    ax.set_facecolor(BG)
    width = 1.6 if view == "layer" else 0.9
    ax.add_collection(LineCollection(lines, colors=colors, linewidths=width, capstyle="round"))

    seams = []
    if view == "layer":
        seams = [(sx, sy) for l, sx, sy, _ in tp.seams if l == layer]
        if seams:
            s = np.array(seams)
            ax.scatter(s[:, 0], s[:, 1], s=40, c="#ffffff", edgecolors="#000000", zorder=5,
                       label="seam")
    ax.autoscale()
    ax.set_aspect("equal")
    ax.axis("off")

    shown = sorted({tp.features[f] for f in set(feats.tolist())})
    if highlight:
        shown = [f for f in shown if f in highlight]
    handles = (_filament_handles(shown_filaments) if by_filament
               else [Line2D([], [], color=_color(f), lw=4, label=f) for f in shown])
    if seams:
        handles.append(Line2D([], [], marker="o", ls="", markerfacecolor="#ffffff",
                              markeredgecolor="#000000", label="seam"))
    fig.legend(handles=handles, loc="lower center", frameon=False, labelcolor="#e6e6e6",
               ncol=min(2 if by_filament else 5, len(handles)), fontsize=10)
    title_extra = " by filament" if by_filament else ""
    if by_filament and highlight:
        title_extra += f", only {', '.join(shown)}"
    if upto_layer is not None and view != "layer":
        title_extra += f" up to layer {upto_layer + 1} of {len(tp.layer_z)}"
    title = {"iso": "Toolpaths (iso)", "top": "Toolpaths (top)", "front": "Toolpaths (front)",
             "layer": f"Layer {layer + 1 if layer is not None else ''} of {len(tp.layer_z)}"
                      + (f"  z={tp.layer_z[layer]:.2f} mm" if layer is not None else "")}[view]
    fig.text(0.02, 0.965, title + title_extra, color="#e6e6e6", fontsize=13, va="top")
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, facecolor=BG)
    plt.close(fig)
    info = {"image": str(out), "view": view, "layer": layer, "features_shown": shown,
            "seams_on_layer": len(seams) if view == "layer" else None, "color_by": color_by}
    if by_filament:
        info["filaments_shown"] = _shown_info(shown_filaments)
    return info


def render_plate(tp: Toolpath, out: Path, bed: dict, objects: list[dict] | None = None,
                 plate: int = 1, plates: int = 1, size: int = 1100,
                 color_by: str = "feature", filaments: list[dict] | None = None) -> dict:
    """Top-down view of the whole bed: outline, 32 mm grid, excluded areas, the parts'
    toolpaths, and each object's name at its position (objects: Orca's plate_N.json
    bbox_objects). bed: slicer.layout.bed(). color_by="filament" as in render."""
    from matplotlib.patches import Rectangle

    by_filament = _by_filament(color_by)
    keep = _select(tp, None, internal=False)
    idx = np.nonzero(keep)[0]
    lines, depth = _project(tp.seg[idx], "top")
    order = np.argsort(depth)
    lines, idx = lines[order], idx[order]
    shown_filaments = {}
    if by_filament and idx.size:
        colors, shown_filaments = _filament_colors(tp, idx, np.ones(len(idx), dtype=bool), filaments)
    else:
        cols = np.array([_color(tp.features[f]) for f in range(len(tp.features))], dtype=object)
        colors = cols[tp.feature[idx]]

    (x0, x1), (y0, y1) = bed["x"], bed["y"]
    fig = plt.figure(figsize=(size / 100, size / 100), dpi=100, facecolor=BG)
    ax = fig.add_axes([0.04, 0.08, 0.92, 0.86])
    ax.set_facecolor(BG)
    ax.add_patch(Rectangle((x0, y0), x1 - x0, y1 - y0, facecolor="#2b2d31",
                           edgecolor="#9a9ca3", lw=1.5, zorder=0))
    for g in np.arange(x0 + 32, x1, 32):
        ax.plot([g, g], [y0, y1], color="#3a3c42", lw=0.8, zorder=0.5)
    for g in np.arange(y0 + 32, y1, 32):
        ax.plot([x0, x1], [g, g], color="#3a3c42", lw=0.8, zorder=0.5)
    for a, b, c, d in bed.get("exclude", []):
        ax.add_patch(Rectangle((a, b), c - a, d - b, facecolor="none", edgecolor="#d62728",
                               hatch="//", lw=1, zorder=0.6))
    ax.add_collection(LineCollection(lines, colors=list(colors), linewidths=0.9,
                                     capstyle="round", zorder=1))
    for o in objects or []:
        bx0, by0, bx1, by1 = o["bbox"]
        ax.text((bx0 + bx1) / 2, (by0 + by1) / 2, o["name"].removesuffix(".stl"),
                color="#ffffff", fontsize=8, ha="center", va="center", zorder=3,
                bbox=dict(facecolor="#000000", alpha=0.55, edgecolor="none", pad=1.5))
    ax.set_xlim(x0 - 4, x1 + 4)
    ax.set_ylim(y0 - 4, y1 + 4)
    ax.set_aspect("equal")
    ax.axis("off")
    title = f"Plate {plate}" + (f" of {plates}" if plates > 1 else "")
    title += f"  ·  {len(objects or [])} objects  ·  bed {x1 - x0:g} x {y1 - y0:g} mm"
    fig.text(0.02, 0.965, title, color="#e6e6e6", fontsize=13, va="top")
    if plates > 1:
        fig.text(0.98, 0.965, f"{plates - 1} more plate(s) in this file", color="#ff6b6b",
                 fontsize=12, va="top", ha="right")
    fig.text(0.02, 0.03, "front of the printer", color="#9a9ca3", fontsize=10)
    if shown_filaments:
        fig.legend(handles=_filament_handles(shown_filaments), loc="lower right", frameon=False,
                   labelcolor="#e6e6e6", ncol=min(2, len(shown_filaments)), fontsize=10)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, facecolor=BG)
    plt.close(fig)
    info = {"image": str(out), "view": "plate", "plate": plate, "plates": plates,
            "objects": [o["name"] for o in objects or []], "color_by": color_by}
    if by_filament:
        info["filaments_shown"] = _shown_info(shown_filaments)
    return info


def _shade(hex_color: str, s: float) -> tuple[float, float, float]:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return (min(1, r * s), min(1, g * s), min(1, b * s))


def _per_filament(tp: Toolpath, keep: np.ndarray, length: np.ndarray,
                  filaments: list[dict] | None) -> list[dict]:
    """Path length and extruded filament of every filament that prints something."""
    by_slot = {f["slot"]: f for f in filaments or []}
    fil, e = tp.filament[keep], tp.e[keep]
    out = []
    for i in np.unique(fil).tolist() or [0]:
        m = fil == i
        f = by_slot.get(i + 1)
        mm = float(e[m].sum())
        g = fmod.grams(mm, f)
        out.append({"slot": i + 1, "type": f and f["type"], "color": f and f["color"],
                    "path_m": round(float(length[m].sum()) / 1000, 2),
                    "filament_mm": round(mm, 1),
                    "filament_g": None if g is None else round(g, 2)})
    return out


def _filament_changes(tp: Toolpath) -> list[int]:
    """The layer (0-based) of every switch to another filament between printed moves."""
    fil, layer = tp.filament[tp.extrude], tp.layer[tp.extrude]
    return layer[1:][fil[1:] != fil[:-1]].tolist()


def analyze(tp: Toolpath, filaments: list[dict] | None = None) -> dict:
    """Numbers an agent can reason about: what is printed where, and risky layers.
    filaments (filaments.read) names each slot's type and colour and gives grams."""
    keep = _select(tp, None)
    seg = tp.seg[keep]
    length = np.hypot(seg[:, 3] - seg[:, 0], seg[:, 4] - seg[:, 1])
    feats = tp.feature[keep]
    per = {}
    for i, name in enumerate(tp.features):
        m = feats == i
        if m.any():
            per[name] = {"path_m": round(float(length[m].sum()) / 1000, 2),
                         "filament_mm": round(float(tp.e[keep][m].sum()), 1)}

    def layers_with(names):
        ids = [i for i, f in enumerate(tp.features) if f in names]
        ls = sorted(set(tp.layer[keep][np.isin(feats, ids)].tolist()))
        return _ranges(ls)

    first = tp.layer[keep] == 0
    fseg = seg[first]
    bbox = None
    if fseg.size:
        xs = np.concatenate([fseg[:, 0], fseg[:, 3]])
        ys = np.concatenate([fseg[:, 1], fseg[:, 4]])
        bbox = [round(float(xs.min()), 1), round(float(ys.min()), 1),
                round(float(xs.max()), 1), round(float(ys.max()), 1)]
    changes = _filament_changes(tp)
    return {
        "layers": len(tp.layer_z),
        "height_mm": round(max(tp.layer_z) if tp.layer_z else 0.0, 2),
        "features": per,
        "filaments": _per_filament(tp, keep, length, filaments),
        "filament_changes": len(changes),
        "filament_change_layers": _ranges(sorted(set(changes))),
        "bridge_layers": layers_with({"Bridge"}),
        "overhang_wall_layers": layers_with({"Overhang wall"}),
        "support_layers": layers_with({"Support", "Support interface", "Support transition"}),
        "first_layer_bbox_mm": bbox,
        "seams": len(tp.seams),
        "note": "Layers are 1-based ranges. Bridges and overhang walls print in mid-air; "
                "check them with view=layer. These counts come from the toolpaths and cannot "
                "show that support is unnecessary: floating islands and steep overhangs need "
                "no 'Overhang wall' feature to fail. Orca's own check is slice's "
                "needs_support / orca_warnings. filaments counts printed moves only: the "
                "filament purged at each change is extra (sliced_info has the totals).",
    }


def _ranges(nums: list[int]) -> list[str]:
    out, start, prev = [], None, None
    for n in nums:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start + 1}" if start == prev else f"{start + 1}-{prev + 1}")
            start = prev = n
    if start is not None:
        out.append(f"{start + 1}" if start == prev else f"{start + 1}-{prev + 1}")
    return out


def preview(path: Path, out: Path, **kw) -> dict:
    return render(load(path), out, **kw)
