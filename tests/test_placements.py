"""Per-part transforms, filaments and the placed-plate writers. No Orca needed.

Run: uv run --with pytest pytest tests/test_placements.py
"""

import json
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import numpy as np
import pytest

from agentslicer.slicer import layout, project

REPO = Path(__file__).resolve().parent.parent
CORE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
P2S_BED = {"printable_area": ["0x0", "256x0", "256x256", "0x256"], "bed_exclude_area": [],
           "printable_height": "256"}
_FACES = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
          (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]


def box(w: float = 10, d: float = 20, h: float = 30, name: str = "box") -> layout.Part:
    """A box from the origin to (w, d, h), wound so its normals point outwards."""
    v = np.array([(x, y, z) for x in (0, w) for y in (0, d) for z in (0, h)], dtype=float)
    return layout.Part("box.stl", name, v[np.array(_FACES)])


def one(spec: dict, part: layout.Part | None = None) -> layout.Part:
    part = part or box()
    return layout.shaped([part], layout.specs([part], None, [spec]))[0]


def size(tris: np.ndarray) -> list[float]:
    v = tris.reshape(-1, 3)
    return [round(float(c), 4) for c in v.max(0) - v.min(0)]


def volume(tris: np.ndarray) -> float:
    """Signed volume: positive when every normal points outwards."""
    return float(np.einsum("ij,ij->i", tris[:, 0], np.cross(tris[:, 1], tris[:, 2])).sum() / 6)


def placed(part: layout.Part, pl: dict, tmp_path: Path) -> np.ndarray:
    """What write_placed puts on the plate for one part."""
    spec = layout.specs([part], [pl])
    (stl,) = layout.write_placed(layout.shaped([part], spec), spec, tmp_path / "placed")
    return layout._read_stl(stl)


# ---- shaping

def test_the_test_box_points_outwards():
    assert volume(box().tris) == pytest.approx(6000)


def test_scale_one_number_scales_every_axis():
    p = one({"scale": 2})
    assert size(p.tris) == [20, 40, 60] and volume(p.tris) == pytest.approx(48000)


def test_scale_per_axis():
    assert size(one({"scale": [1, 2, 0.5]}).tris) == [10, 40, 15]


def test_no_transform_returns_the_part_itself():
    part = box()
    assert layout.shaped([part], [{"scale": 1, "rotate_x": 0}])[0] is part


@pytest.mark.parametrize("axes, flipped", [("x", 0), ("y", 1), ("z", 2)])
def test_mirror_flips_one_axis_and_keeps_normals_outwards(axes, flipped):
    p = one({"mirror": axes})
    v = p.tris.reshape(-1, 3)
    assert v[:, flipped].max() == pytest.approx(0) and v[:, flipped].min() < 0
    assert volume(p.tris) == pytest.approx(6000)  # a mirror alone would give -6000


def test_mirror_two_axes_is_a_rotation_and_keeps_the_winding():
    part = box()
    p = one({"mirror": ["x", "y"]}, part)
    assert volume(p.tris) == pytest.approx(6000)
    assert np.allclose(p.tris, part.tris * [-1, -1, 1])  # same vertex order


def test_mirror_is_not_a_rotation():
    """An L-shaped footprint mirrored in X can't be turned back about Z."""
    part = box()
    part.tris = np.concatenate([part.tris, box(30, 5, 30).tris])
    mirrored = one({"mirror": "x"}, part).tris.reshape(-1, 3)
    assert mirrored[:, 0].min() == pytest.approx(-30) and mirrored[:, 1].max() == pytest.approx(20)
    assert mirrored[mirrored[:, 1] > 5][:, 0].min() == pytest.approx(-10)


def test_rotate_x_90_lays_the_part_on_its_front_face():
    p = one({"rotate_x": 90})
    assert size(p.tris) == [10, 30, 20]
    # the face that was at y = 0 (front) is now the lowest
    assert np.allclose(p.tris @ [0, 0, 1], box().tris @ [0, 1, 0])


def test_rotate_x_minus_90_lays_it_on_its_back():
    assert np.allclose(one({"rotate_x": -90}).tris @ [0, 0, 1], -(box().tris @ [0, 1, 0]))


def test_rotate_y_90_lays_the_part_on_its_right_face():
    p = one({"rotate_y": 90})
    assert size(p.tris) == [30, 20, 10]
    assert np.allclose(p.tris @ [0, 0, 1], -(box().tris @ [1, 0, 0]))  # +X face lowest


def test_rotations_keep_normals_outwards():
    assert volume(one({"rotate_x": 37, "rotate_y": -112}).tris) == pytest.approx(6000)


def test_order_is_scale_mirror_rotate_x_rotate_y():
    spec = {"scale": [1, 1, 2], "mirror": "z", "rotate_x": 90, "rotate_y": 90}
    # (0, 0, 30) -> scale (0, 0, 60) -> mirror (0, 0, -60) -> about X (0, 60, 0) -> about Y same
    # (10, 0, 0) -> ... -> about X (10, 0, 0) -> about Y (0, 0, -10)
    m = layout.shape_matrix(spec)
    assert np.allclose(m @ [0, 0, 30], [0, 60, 0]) and np.allclose(m @ [10, 0, 0], [0, 0, -10])
    assert size(one(spec).tris) == [20, 60, 10]


def test_rotate_x_before_rotate_y_is_not_the_other_order():
    m = layout.shape_matrix({"rotate_x": 90, "rotate_y": 90})
    assert np.allclose(m, layout._axis_rot(1, 90) @ layout._axis_rot(0, 90))
    assert not np.allclose(m, layout._axis_rot(0, 90) @ layout._axis_rot(1, 90))


# ---- placing

def test_z_rotation_comes_last_and_the_part_rests_on_the_bed(tmp_path):
    t = placed(box(), {"x": 100, "y": 50, "rotation": 90, "rotate_x": 90, "scale": 2}, tmp_path)
    v = t.reshape(-1, 3)
    # scaled 20 x 40 x 60, on its front 20 x 60 x 40, then turned about Z: 60 x 20 x 40
    assert size(t) == [60, 20, 40]
    assert v[:, 2].min() == pytest.approx(0)
    assert (v.min(0)[:2] + v.max(0)[:2]) / 2 == pytest.approx([100, 50])
    assert volume(t - [100, 50, 0]) == pytest.approx(48000, rel=1e-5)


def test_footprint_centre_is_xy_for_an_off_centre_mirrored_part(tmp_path):
    part = box()
    part.tris = part.tris + [70, -40, 12]
    v = placed(part, {"x": 30, "y": 200, "rotation": 33, "mirror": "y"}, tmp_path).reshape(-1, 3)
    assert (v.min(0)[:2] + v.max(0)[:2]) / 2 == pytest.approx([30, 200], abs=1e-3)
    assert v[:, 2].min() == pytest.approx(0, abs=1e-5)


def test_pack_and_check_use_the_shaped_sizes():
    bed = layout.bed(P2S_BED["printable_area"])
    parts = [box(100, 100, 10, "a"), box(100, 100, 10, "b")]
    specs = layout.specs(parts, None, [{"scale": 2}, {"scale": 2, "filament": 2}], 2)
    with pytest.raises(layout.LayoutError, match="don't fit"):
        layout.pack(layout.shaped(parts, specs), bed)
    specs = layout.specs(parts, None, [{"scale": 1.2}, {"scale": [1, 1, 3], "filament": 2}], 2)
    packed = layout.carried(layout.pack(layout.shaped(parts, specs), bed), specs)
    assert packed[0]["scale"] == 1.2 and packed[1]["filament"] == 2 and "filament" not in packed[0]
    # pack's own result goes straight back in as placements
    again = layout.specs(parts, packed, None, 2)
    assert layout.check(layout.shaped(parts, again), again, bed) == []
    big = layout.specs(parts[:1], [{"x": 128, "y": 128, "scale": 3}])
    assert "sticks out of the bed" in layout.check(layout.shaped(parts[:1], big), big, bed)[0]


def test_describe_reports_the_shaped_size():
    (d,) = layout.describe([one({"scale": [2, 1, 1], "rotate_y": 90})])
    assert d["size_mm"] == [30.0, 20.0, 20.0]


# ---- validation

def test_a_parts_entry_overlaid_by_its_placement():
    (s,) = layout.specs([box()], [{"x": 1, "y": 2, "scale": 3}], [{"scale": 2, "mirror": "x"}])
    assert s == {"x": 1, "y": 2, "scale": 3, "mirror": "x"}


@pytest.mark.parametrize("spec, message", [
    ({"scale": 0}, "above 0"),
    ({"scale": -1}, "use mirror"),
    ({"scale": [1, 2]}, r"one number or \[x, y, z\]"),
    ({"scale": "big"}, "must be a number"),
    ({"mirror": "w"}, 'out of "x", "y", "z"'),
    ({"mirror": 1}, 'out of "x", "y", "z"'),
    ({"rotate_x": "90"}, "rotate_x of part 0 .box. must be a number"),
    ({"filament": 0}, "slot number from 1"),
    ({"filament": 1.5}, "slot number from 1"),
    ({"colour": "red"}, "unknown key colour for part 0 .box."),
    ({"rotation": 90}, "unknown key rotation"),  # x, y, rotation belong to placements
])
def test_bad_parts_entries_are_refused(spec, message):
    with pytest.raises(layout.LayoutError, match=message):
        layout.specs([box()], None, [spec])


def test_filament_beyond_the_filaments_given_names_both():
    with pytest.raises(layout.LayoutError) as e:
        layout.specs([box(), box(name="lid")], [{"x": 0, "y": 0}, {"x": 0, "y": 0, "filament": 3}],
                     None, filaments=2)
    assert "part 1 (lid) asks for filament 3, but only 2 filament profiles were given" in str(e.value)
    assert layout.specs([box()], None, [{"filament": 3}])[0]["filament"] == 3  # count unknown


def test_placements_need_x_and_y_and_one_entry_per_part():
    with pytest.raises(layout.LayoutError, match="has no y"):
        layout.specs([box()], [{"x": 1}])
    with pytest.raises(layout.LayoutError, match="2 placements for 1 parts"):
        layout.specs([box()], [{"x": 1, "y": 1}] * 2)
    with pytest.raises(layout.LayoutError, match="2 parts for 1 parts"):
        layout.specs([box()], None, [{}, {}])
    with pytest.raises(layout.LayoutError, match="must be an object"):
        layout.specs([box()], ["x=1"])


# ---- the placed plate as a 3MF

def written(tmp_path: Path, parts, placements) -> tuple[ET.Element, ET.Element, Path]:
    specs = layout.specs(parts, placements, None, 4)
    path = layout.write_placed_3mf(layout.shaped(parts, specs), specs, tmp_path / "plate.3mf")
    with zipfile.ZipFile(path) as z:
        assert {"[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model",
                "Metadata/model_settings.config"} <= set(z.namelist())
        return (ET.fromstring(z.read("3D/3dmodel.model")),
                ET.fromstring(z.read("Metadata/model_settings.config")), path)


def test_3mf_has_one_object_and_build_item_per_part(tmp_path):
    parts = [box(name="base"), box(name="lid"), box(name="lid")]
    model, cfg, _ = written(tmp_path, parts, [
        {"x": 40, "y": 50}, {"x": 120, "y": 60, "filament": 2},
        {"x": 200, "y": 70, "rotation": 90, "filament": 3}])
    assert model.get("unit") == "millimeter"
    objects = model.findall(f"{CORE}resources/{CORE}object")
    items = model.findall(f"{CORE}build/{CORE}item")
    assert [o.get("id") for o in objects] == ["1", "2", "3"]
    assert [i.get("objectid") for i in items] == ["1", "2", "3"]
    assert [i.get("transform") for i in items] == [
        "1 0 0 0 1 0 0 0 1 40 50 0", "1 0 0 0 1 0 0 0 1 120 60 0", "1 0 0 0 1 0 0 0 1 200 70 0"]
    assert all(len(o.findall(f"{CORE}mesh/{CORE}vertices/{CORE}vertex")) == 8 and
               len(o.findall(f"{CORE}mesh/{CORE}triangles/{CORE}triangle")) == 12 for o in objects)


def test_3mf_sets_each_objects_extruder_the_way_orca_reads_it(tmp_path):
    _, cfg, _ = written(tmp_path, [box(name="base"), box(name="lid")],
                        [{"x": 40, "y": 50}, {"x": 120, "y": 60, "filament": 2}])
    objects = cfg.findall("object")
    assert [o.get("id") for o in objects] == ["1", "2"]
    assert [o.find("metadata[@key='extruder']").get("value") for o in objects] == ["1", "2"]
    assert [o.find("metadata[@key='name']").get("value") for o in objects] == ["base", "lid"]
    for o in objects:  # the part id is the mesh object's own id (bbs_3mf.cpp _generate_volumes_new)
        (part,) = o.findall("part")
        assert part.get("id") == o.get("id") and part.get("subtype") == "normal_part"


def test_3mf_reads_back_where_it_was_placed(tmp_path):
    part = box()
    _, _, path = written(tmp_path, [part, part], [
        {"x": 60, "y": 80, "rotation": 90, "scale": 2, "mirror": "x"},
        {"x": 150, "y": 150, "rotate_y": 90, "filament": 2}])
    a, b = layout.read_parts([path])
    va, vb = a.tris.reshape(-1, 3), b.tris.reshape(-1, 3)
    assert size(a.tris) == [40, 20, 60] and size(b.tris) == [30, 20, 10]
    assert (va.min(0) + va.max(0))[:2] / 2 == pytest.approx([60, 80])
    assert (vb.min(0) + vb.max(0))[:2] / 2 == pytest.approx([150, 150])
    assert va[:, 2].min() == pytest.approx(0) and vb[:, 2].min() == pytest.approx(0)
    assert volume(a.tris - [60, 80, 0]) == pytest.approx(48000)  # mirrored, still outwards
    assert [a.name, b.name] == ["box", "box_2"]


def test_names_are_escaped(tmp_path):
    _, cfg, _ = written(tmp_path, [box(name='a "b" <c> & d')], [{"x": 1, "y": 2, "filament": 1}])
    assert cfg.find("object/metadata[@key='name']").get("value") == "a_b_c_d"


# ---- a project 3MF with only its objects moved

def cut_cube(tmp_path: Path, plates: int = 1, area: list[str] | None = None) -> Path:
    """test/cube20-p2s.3mf with a negative part added: a 30 x 30 x 10 box over the cube's
    top half (and, when asked, more plates or another bed)."""
    v = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>'
                for x in (-15, 15) for y in (-15, 15) for z in (-5, 5))
    t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in _FACES)
    mesh = (f'<object id="3" type="model"><mesh><vertices>{v}</vertices><triangles>{t}'
            f'</triangles></mesh></object>')
    edits = {
        "3D/Objects/object_1.model": [("</resources>", mesh + "</resources>")],
        "3D/3dmodel.model": [("</components>", '<component p:path="/3D/Objects/object_1.model" '
                              'objectid="3" transform="1 0 0 0 1 0 0 0 1 10 10 15"/></components>')],
        "Metadata/model_settings.config": [
            ("</part>", '</part><part id="3" subtype="negative_part"><metadata key="name" '
             'value="cut"/><metadata key="matrix" value="1 0 0 10 0 1 0 10 0 0 1 15 0 0 0 1"/>'
             '</part>'),
            ("</config>", "<plate/>" * (plates - 1) + "</config>")],
    }
    out = tmp_path / "cut.3mf"
    with zipfile.ZipFile(REPO / "test/cube20-p2s.3mf") as z, zipfile.ZipFile(out, "w") as w:
        for info in z.infolist():
            data = z.read(info.filename)
            for old, new in edits.get(info.filename, []):
                assert old.encode() in data, (info.filename, old)
                data = data.replace(old.encode(), new.encode(), 1)
            if info.filename == "Metadata/project_settings.config" and area:
                data = json.dumps(dict(json.loads(data), printable_area=area)).encode()
            w.writestr(info.filename, data)
    return out


def test_keeps_project_needs_one_plain_project_on_the_same_bed(tmp_path):
    src, move = cut_cube(tmp_path), [{"x": 60, "y": 200, "rotation": 45}]
    assert layout.keeps_project([src], move, P2S_BED)
    assert layout.keeps_project([src], [], P2S_BED)  # arrange="pack"
    assert not layout.keeps_project([src, src], move, P2S_BED)
    assert not layout.keeps_project([REPO / "test/cube20.stl"], move, P2S_BED)
    for extra in ({"scale": 2}, {"mirror": "x"}, {"rotate_x": 90}, {"rotate_y": 1}, {"filament": 1}):
        assert not layout.keeps_project([src], [dict(move[0], **extra)], P2S_BED), extra
    assert not layout.keeps_project([src], move, dict(P2S_BED, printable_height="250"))
    assert not layout.keeps_project(
        [src], move, dict(P2S_BED, printable_area=["0x0", "180x0", "180x180", "0x180"]))
    assert not layout.keeps_project([src], move, dict(P2S_BED, bed_exclude_area=["0x0", "18x0", "18x28", "0x28"]))


def test_keeps_project_refuses_more_plates_and_another_bed(tmp_path):
    move = [{"x": 60, "y": 200}]
    assert not layout.keeps_project([cut_cube(tmp_path, plates=2)], move, P2S_BED)
    a1 = cut_cube(tmp_path, area=["0x0", "180x0", "180x180", "0x180"])
    assert not layout.keeps_project([a1], move, P2S_BED)


def test_negative_part_is_only_read_when_the_project_is_kept(tmp_path):
    src = cut_cube(tmp_path)
    with pytest.raises(layout.LayoutError, match="negative part"):
        layout.read_parts([src])
    (part,) = layout.read_parts([src], whole=True)
    assert size(part.tris) == [20, 20, 20] and part.dropped == []


def test_place_in_project_changes_only_the_item_transform(tmp_path):
    src = cut_cube(tmp_path)
    parts = layout.read_parts([src], whole=True)
    out = layout.place_in_project(src, parts, [{"x": 60, "y": 200, "rotation": 45}],
                                  tmp_path / "placed")
    assert out.name == src.name and out != src
    with zipfile.ZipFile(src) as a, zipfile.ZipFile(out) as b:
        assert a.namelist() == b.namelist()
        for name in a.namelist():
            if name != "3D/3dmodel.model":
                assert a.read(name) == b.read(name), name
        before, after = a.read("3D/3dmodel.model").decode(), b.read("3D/3dmodel.model").decode()
    strip = lambda t: re.sub(r'(<item\b[^>]*?)transform="[^"]*"', r"\1", t)  # noqa: E731
    assert strip(before) == strip(after) and before != after
    assert 'p:UUID="00000002-b1ec-4553-aec9-835e5b724bb4"' in after  # prefixes left alone
    (moved,) = layout.read_parts([out], whole=True)
    v = moved.tris.reshape(-1, 3)
    assert size(moved.tris) == [round(20 * 2 ** 0.5, 4)] * 2 + [20]
    assert (v.min(0) + v.max(0))[:2] / 2 == pytest.approx([60, 200], abs=1e-4)
    assert v[:, 2].min() == pytest.approx(0)  # height above the bed as saved


def test_place_in_project_skips_items_that_are_not_printed(tmp_path):
    text = ('<model unit="inch" xmlns="x"><build><item objectid="1" printable="0" '
            'transform="1 0 0 0 1 0 0 0 1 9 9 9"/><item objectid="2"/></build></model>')
    part = box()
    out = layout._moved_items(text, [part], [{"x": 25.4, "y": 50.8}], "a.3mf")
    assert 'printable="0" transform="1 0 0 0 1 0 0 0 1 9 9 9"' in out
    # the box's footprint centre (5, 10) mm goes to (25.4, 50.8) mm; the file is in inches
    moved = re.search(r'<item transform="([^"]*)" objectid="2"/>', out).group(1).split()
    assert [float(c) for c in moved[9:]] == pytest.approx([20.4 / 25.4, 40.8 / 25.4, 0])
    with pytest.raises(layout.LayoutError, match="more parts read"):
        layout._moved_items(text, [part, part], [{"x": 1, "y": 1}] * 2, "a.3mf")


# ---- model warnings for re-written parts

def _wants(*types: str) -> dict:
    return {"file": "toy.3mf", "printer": "Bambu Lab A1", "nozzle": None, "bed_type": None,
            "filaments": [{"slot": i, "type": t, "colour": "#FFFFFF", "profile": f"{t} profile",
                           "used": True} for i, t in enumerate(types, 1)]}


def _value(kind, name, key):
    return {"filament_type": [name.split()[0]], "nozzle_diameter": ["0.4"]}[key]


def test_rewritten_parts_in_filament_1_lose_the_colours():
    (lost, petg) = project.model_warnings(_wants("PLA", "PETG"), "m", ["PLA a"], flattened=True,
                                          value=_value)
    assert "every part prints in filament 1 (PLA a)" in lost and "colours" in lost
    assert "made for PETG in filament slot 2" in petg and "filament 1 (PLA a, PLA)" in petg


def test_rewritten_parts_with_their_own_filaments():
    warnings = project.model_warnings(_wants("PLA", "PETG"), "m", ["PLA a", "PETG b"],
                                      flattened=True, part_filaments=[2, 1], value=_value)
    (lost,) = warnings  # both materials are among the parts' filaments
    assert "each part prints in the filament its placement names (filament 1, 2" in lost
    assert "every part prints in filament 1" not in lost


def test_one_colour_model_rewritten_in_another_material():
    (w,) = project.model_warnings(_wants("PLA"), "m", ["PLA a", "PETG b"], flattened=True,
                                  part_filaments=[2], value=_value)
    assert "made for PLA in filament slot 1" in w and "filament 2 (PETG b, PETG)" in w
