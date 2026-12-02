"""check_model's mesh lint and analyze_print's solid-infill check: no printer, no Orca.

Run: uv run --with pytest pytest tests/test_meshcheck.py
"""

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentslicer.render import gcode as rgcode  # noqa: E402
from agentslicer.render import preview as rpreview  # noqa: E402
from agentslicer.slicer import layout, meshcheck  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BED = {"size": [256.0, 256.0]}


def box(lo=(0, 0, 0), hi=(10, 10, 10)) -> np.ndarray:
    """Closed box, faces wound outward."""
    (x0, y0, z0), (x1, y1, z1) = lo, hi
    v = np.array([[x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
                  [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1]], float)
    f = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
         (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    return v[np.array(f)]


def checks(r):
    return {i["check"]: i for i in r["issues"]}


def test_clean_box():
    r = meshcheck.check(box(), BED, 250)
    assert r["ok"] and r["watertight"] and r["issues"] == []
    assert r["volume_cm3"] == 1.0 and r["shells"] == 1


def test_real_stl_is_clean():
    part = layout.read_parts([ROOT / "test" / "cube20.stl"])[0]
    r = meshcheck.check(part.tris, BED, 250)
    assert r["ok"] and r["watertight"], r["issues"]


def test_hole():
    r = meshcheck.check(box()[:-1], BED)
    assert not r["ok"] and "open_edges" in checks(r) and r["volume_cm3"] is None


def test_inside_out_and_flipped():
    r = meshcheck.check(box()[:, ::-1], BED)
    assert "inside_out" in checks(r) and not r["ok"]
    t = box().copy()
    t[0] = t[0][::-1]
    assert "flipped_faces" in checks(meshcheck.check(t, BED))


def test_nested_outward_shell_flags_solid_risk():
    t = np.concatenate([box((0, 0, 0), (20, 20, 20)), box((5, 5, 5), (15, 15, 15))])
    c = checks(meshcheck.check(t, BED))
    assert c["nested_shells"]["severity"] == "warning" and c["nested_shells"]["outward"] == 1


def test_nested_inward_shell_is_a_void():
    t = np.concatenate([box((0, 0, 0), (20, 20, 20)), box((5, 5, 5), (15, 15, 15))[:, ::-1]])
    c = checks(meshcheck.check(t, BED))
    assert c["nested_shells"]["severity"] == "info"


def test_floating_and_stacked():
    t = np.concatenate([box(), box((30, 0, 5), (40, 10, 15))])
    assert "floating_shells" in checks(meshcheck.check(t, BED))
    t = np.concatenate([box(), box((0, 0, 10), (10, 10, 20))])  # resting on the first
    c = checks(meshcheck.check(t, BED))
    assert "floating_shells" not in c


def test_size_checks():
    assert "tiny" in checks(meshcheck.check(box(hi=(1, 1, 1)), BED))
    assert "thin" in checks(meshcheck.check(box(hi=(20, 20, 0.5)), BED))
    c = checks(meshcheck.check(box(hi=(300, 10, 300)), BED, 250))
    assert "too_big" in c and "too_tall" in c
    assert "too_big" not in checks(meshcheck.check(box(hi=(250, 10, 10)), BED))


def test_solid_check():
    s = {"sparse_infill_density": "15%", "minimum_sparse_infill_area": "15",
         "top_shell_layers": "5", "bottom_shell_layers": "3", "wall_loops": "2"}
    normal = {"Outer wall": {"filament_mm": 100}, "Sparse infill": {"filament_mm": 80},
              "Internal solid infill": {"filament_mm": 20}}
    assert meshcheck.solid_check(normal, s) is None
    solid = {"Outer wall": {"filament_mm": 100}, "Internal solid infill": {"filament_mm": 300}}
    w = meshcheck.solid_check(solid, s)
    assert w["solid_share_of_infill"] == 1.0 and "minimum_sparse_infill_area" in w["text"]
    w = meshcheck.solid_check(normal, {**s, "sparse_infill_density": "100%"})
    assert "100%" in w["text"]


def test_solid_check_on_real_gcode():
    import re
    text = (ROOT / "test" / "plate_1.gcode").read_text(errors="replace")
    a = rpreview.analyze(rgcode.parse(text))
    settings = dict(re.findall(r"^; (\w+) = (.*)$", text, re.M))
    assert settings["sparse_infill_density"] == "15%"
    meshcheck.solid_check(a["features"], settings)  # runs on real data


def test_thin_wall_and_clean_cube_has_none():
    assert "thin_walls" not in checks(meshcheck.check(box(hi=(20, 20, 20)), BED))
    c = checks(meshcheck.check(box(hi=(20, 20, 0.3)), BED))
    assert c["thin_walls"]["thinnest_mm"] < 0.4


def test_narrow_gap_between_stacked_parts():
    t = np.concatenate([box(hi=(10, 10, 10)), box((0, 0, 10.1), (10, 10, 20))])
    c = checks(meshcheck.check(t, BED))
    assert c["narrow_gaps"]["thinnest_mm"] <= 0.11 and "floating_shells" not in c


def test_overlapping_shells_are_not_thin_or_gaps():
    t = np.concatenate([box(hi=(20, 20, 20)), box((5, 5, 5), (30, 15, 15))])
    c = checks(meshcheck.check(t, BED))
    assert "overlapping_shells" in c
    assert "thin_walls" not in c and "narrow_gaps" not in c


def test_self_intersection_in_one_shell():
    t = box(hi=(10, 10, 10)).copy()
    corner = np.all(np.isclose(t, [10, 10, 10]), axis=2)
    t[corner] = [-5, -5, 4]  # drag a corner through the opposite faces
    assert "self_intersecting" in checks(meshcheck.check(t, BED))


def test_point_contact_tipping_and_warping():
    v = np.array([[0, 0, 0], [-5, -5, 10], [5, -5, 10], [5, 5, 10], [-5, 5, 10]], float)
    pyramid = v[np.array([(0, 2, 1), (0, 3, 2), (0, 4, 3), (0, 1, 4), (1, 2, 3), (1, 3, 4)])]
    r = meshcheck.check(pyramid, BED)
    assert r["watertight"] and "bed_contact" in checks(r)
    assert "tipping" in checks(meshcheck.check(box(hi=(5, 5, 50)), BED))
    assert "tipping" not in checks(meshcheck.check(box(hi=(20, 20, 50)), BED))
    long = box(hi=(150, 20, 5))
    assert "warping" in checks(meshcheck.check(long, BED, material="ABS"))
    assert "warping" not in checks(meshcheck.check(long, BED, material="PLA"))
    assert "warping" not in checks(meshcheck.check(long, BED))
