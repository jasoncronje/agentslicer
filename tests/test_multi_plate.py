"""Per-plate results of a sliced file (slicer/plates.py, orca.slice_info, the slice
tool's plate warning and previews): no printer, no OrcaSlicer.

Run: uv run --with pytest pytest tests/test_multi_plate.py
"""

import json
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentslicer import server  # noqa: E402
from agentslicer.bridge import ams, guards  # noqa: E402
from agentslicer.slicer import orca, plates  # noqa: E402

RED, BLUE = "#FF0000", "#0000FF"


def plate(index, secs=0, weight=0.0, filaments=(), objects=(), model_id="N7") -> str:
    """One <plate> block as Orca writes it; filaments = (slot, type, colour, m, g)."""
    rows = "".join(f'    <object identify_id="{i}" name="{name}" skipped="false" />\n'
                   for i, name in enumerate(objects))
    rows += "".join(
        f'    <filament id="{slot}" tray_info_idx="GFA00" type="{kind}" color="{color}" '
        f'used_m="{m}" used_g="{g}" used_for_object="true"/>\n'
        for slot, kind, color, m, g in filaments)
    return ('  <plate>\n'
            f'    <metadata key="index" value="{index}"/>\n'
            f'    <metadata key="printer_model_id" value="{model_id}"/>\n'
            f'    <metadata key="prediction" value="{secs}"/>\n'
            f'    <metadata key="weight" value="{weight}"/>\n'
            f'{rows}  </plate>\n')


def sliced(blocks, gcode=(1,), boxes=None) -> Path:
    """A minimal .gcode.3mf. gcode: plates with a plate_N.gcode entry. boxes: object
    names per plate for plate_N.json (default: none written)."""
    info = ('<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <header>\n'
            '    <header_item key="X-BBL-Client-Type" value="slicer"/>\n  </header>\n'
            + "".join(blocks) + "</config>\n")
    cfg = {"printer_model": "Bambu Lab P2S", "printer_settings_id": "P2S 0.4",
           "print_settings_id": "0.20mm Standard", "curr_bed_type": "Supertack Plate",
           "layer_height": "0.2", "sparse_infill_density": "15%", "enable_support": "0",
           "nozzle_diameter": ["0.4"], "filament_settings_id": ["", ""]}
    path = Path(tempfile.mkdtemp()) / "part.gcode.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/slice_info.config", info)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        for n in gcode:
            z.writestr(f"Metadata/plate_{n}.gcode", "; empty\n")
        for n, names in (boxes or {}).items():
            z.writestr(f"Metadata/plate_{n}.json",
                       json.dumps({"bbox_objects": [{"name": name} for name in names]}))
    return path


def two_plates(**kw) -> Path:
    return sliced([plate(1, 3720, 10.5, [(1, "PLA", RED, 3.5, 10.5)], ["a.stl", "a.stl"]),
                   plate(2, 600, 4.25, [(1, "PLA", RED, 0.5, 1.25), (2, "PETG", BLUE, 1.0, 3.0)],
                         ["b.stl"])],
                  gcode=(1, 2), **kw)


def test_one_plate_keeps_the_top_level_keys():
    path = sliced([plate(1, 995, 2.86, [(1, "PLA", RED, 0.98, 2.86)], ["cube20.stl"])],
                  boxes={1: ["cube20.stl"]})
    info = orca.slice_info(path)
    assert info["print_time_s"] == 995 and info["print_time"] == "0h 16m"
    assert info["weight_g"] == 2.86
    assert info["plates"] == 1 and info["plate"] == 1
    assert info["plate_objects"] == {1: ["cube20.stl"]}
    assert info["filaments"] == [
        {"slot": 1, "type": "PLA", "color": RED, "used_g": 2.86, "used_m": 0.98}]
    assert info["printer"] == "P2S 0.4" and info["process"] == "0.20mm Standard"
    assert info["bed_type"] == "Supertack Plate" and info["infill"] == "15%"
    assert len(info["plates_detail"]) == 1
    assert info["total"]["print_time_s"] == 995 and info["total"]["weight_g"] == 2.86
    assert "plate_note" not in info and "empty_plates" not in info
    assert server._plate_warning(info) is None


def test_two_plates_are_reported_separately():
    info = orca.slice_info(two_plates(boxes={1: ["a.stl", "a.stl"], 2: ["b.stl"]}))
    one, two = info["plates_detail"]
    assert (one["plate"], one["print_time_s"], one["print_time"], one["weight_g"]) == (
        1, 3720, "1h 2m", 10.5)
    assert (two["plate"], two["print_time_s"], two["print_time"], two["weight_g"]) == (
        2, 600, "0h 10m", 4.25)
    assert one["objects"] == ["a.stl", "a.stl"] and two["objects"] == ["b.stl"]
    assert [f["slot"] for f in one["filaments"]] == [1]
    assert [(f["slot"], f["type"], f["used_g"]) for f in two["filaments"]] == [
        (1, "PLA", 1.25), (2, "PETG", 3.0)]
    assert info["plates"] == 2


def test_top_level_is_plate_one_only():
    info = orca.slice_info(two_plates())
    assert info["plate"] == 1
    assert (info["print_time_s"], info["weight_g"]) == (3720, 10.5)
    assert info["filaments"] == info["plates_detail"][0]["filaments"]
    assert "plate 1 only" in info["plate_note"]


def test_totals_sum_the_plates_per_slot():
    total = orca.slice_info(two_plates())["total"]
    assert (total["print_time_s"], total["print_time"], total["weight_g"]) == (
        4320, "1h 12m", 14.75)
    assert [(f["slot"], f["type"], f["used_g"], f["used_m"]) for f in total["filaments"]] == [
        (1, "PLA", 11.75, 4.0), (2, "PETG", 3.0, 1.0)]


def test_asking_for_one_plate():
    path = two_plates()
    info = orca.slice_info(path, plate=2)
    assert info["plate"] == 2
    assert (info["print_time_s"], info["weight_g"]) == (600, 4.25)
    assert [f["slot"] for f in info["filaments"]] == [1, 2]
    assert len(info["plates_detail"]) == 2 and info["total"]["weight_g"] == 14.75
    assert server.sliced_info(str(path), plate=2)["print_time"] == "0h 10m"
    try:
        orca.slice_info(path, plate=3)
    except ValueError as e:
        assert "plates with G-code: 1, 2" in str(e)
    else:
        raise AssertionError("plate 3 doesn't exist")


def test_plate_without_filaments():
    info = orca.slice_info(sliced([plate(1, 120, 0.0, [], ["tiny.stl"])]))
    assert info["filaments"] == [] and info["total"]["filaments"] == []
    assert info["plates_detail"][0]["objects"] == ["tiny.stl"]
    assert info["weight_g"] == 0.0 and info["print_time_s"] == 120


def test_missing_plate_json_falls_back_to_the_block():
    info = orca.slice_info(two_plates(boxes={1: ["a.stl", "a.stl"]}))
    assert info["plate_objects"] == {1: ["a.stl", "a.stl"]}
    assert [p["objects"] for p in info["plates_detail"]] == [["a.stl", "a.stl"], ["b.stl"]]


def test_plate_without_gcode_is_left_out_and_named():
    path = sliced([plate(1, 0, 0.0), plate(2, 600, 4.25, [(2, "PETG", BLUE, 1.0, 3.0)],
                                           ["b.stl"]), plate(3)],
                  gcode=(2,), boxes={1: [], 2: ["b.stl"]})
    info = orca.slice_info(path)
    assert [p["plate"] for p in info["plates_detail"]] == [2]
    assert info["empty_plates"] == [1, 3]
    assert info["plate"] == 2 and info["print_time_s"] == 600
    assert info["plates"] == 1 and "plate_note" not in info


def test_sliced_plate_without_a_block_is_zero():
    info = orca.slice_info(sliced([plate(1, 60, 1.0, [(1, "PLA", RED, 0.3, 1.0)])],
                                  gcode=(1, 2)))
    assert info["plates_detail"][1] == {"plate": 2, "print_time_s": 0, "print_time": "0h 0m",
                                        "weight_g": 0.0, "filaments": [], "objects": []}


def test_plate_warning_names_every_plate_and_how_to_start_it():
    info = orca.slice_info(two_plates())
    text = server._plate_warning(info)
    assert "2 plates" in text and "start_print(plate=N)" in text
    assert "plate 1: 1h 2m, 10.5 g, 2 x a.stl" in text
    assert "plate 2: 0h 10m, 4.25 g, b.stl" in text
    assert "1h 12m, 14.75 g" in text


def fake_renders(monkeypatch, fail=()):
    calls = []

    def render(file, view, layer=None, plate=1, highlight=None, internal=False):
        calls.append((view, plate))
        if (view, plate) in fail:
            raise RuntimeError("no G-code")
        return Path(f"/tmp/{view}-{plate}.png"), {}

    monkeypatch.setattr(server, "_render_preview", render)
    monkeypatch.setattr(server, "Image", lambda path: path)
    return calls


def test_previews_for_one_plate_are_unchanged(monkeypatch):
    calls = fake_renders(monkeypatch)
    result = {"file": "/x/part.gcode.3mf", **orca.slice_info(
        sliced([plate(1, 995, 2.86, [(1, "PLA", RED, 0.98, 2.86)])]))}
    images = server._slice_previews(result)
    assert calls == [("iso", 1), ("plate", 1)] and len(images) == 2
    assert result["preview_image"] == "/tmp/iso-1.png"
    assert result["plate_image"] == "/tmp/plate-1.png"
    assert result["show_user"] == ("Show both previews to the user: "
                                   "![preview](/tmp/iso-1.png) ![plate](/tmp/plate-1.png)")
    assert "plate_images" not in result and "preview_error" not in result


def test_a_plate_view_for_every_plate(monkeypatch):
    calls = fake_renders(monkeypatch)
    result = {"file": "/x/part.gcode.3mf", **orca.slice_info(two_plates())}
    images = server._slice_previews(result)
    assert calls == [("iso", 1), ("plate", 1), ("plate", 2)] and len(images) == 3
    assert result["plate_images"] == {1: "/tmp/plate-1.png", 2: "/tmp/plate-2.png"}
    assert result["plate_image"] == "/tmp/plate-1.png"
    assert "![plate 2](/tmp/plate-2.png)" in result["show_user"]
    assert "plate_images_note" not in result


def test_plate_views_are_capped(monkeypatch):
    calls = fake_renders(monkeypatch)
    count = server.MAX_PLATE_IMAGES + 2
    path = sliced([plate(n, 60, 1.0) for n in range(1, count + 1)],
                  gcode=range(1, count + 1))
    result = {"file": str(path), **orca.slice_info(path)}
    images = server._slice_previews(result)
    assert len(images) == 1 + server.MAX_PLATE_IMAGES
    assert [p for v, p in calls if v == "plate"] == list(range(1, server.MAX_PLATE_IMAGES + 1))
    assert f"first 6 of {count} plates" in result["plate_images_note"]
    assert "plates 7, 8" in result["plate_images_note"]


def test_one_failed_render_keeps_the_others(monkeypatch):
    fake_renders(monkeypatch, fail={("plate", 2)})
    result = {"file": "/x/part.gcode.3mf", **orca.slice_info(two_plates())}
    images = server._slice_previews(result)
    assert len(images) == 2 and result["plate_images"] == {1: "/tmp/plate-1.png"}
    assert result["preview_error"] == "plate 2: no G-code"


def test_shared_parser_reads_one_plate_only():
    path = two_plates()
    info = zipfile.ZipFile(path).read("Metadata/slice_info.config").decode()
    assert list(plates.blocks(info)) == [1, 2]
    assert plates.block(info, 3) is None
    assert plates.meta(plates.block(info, 2), "prediction") == "600"
    assert [f["index"] for f in ams.file_filaments(path, plate=1)[0]] == [0]
    assert [(f["index"], f["type"]) for f in ams.file_filaments(path, plate=2)[0]] == [
        (0, "PLA"), (1, "PETG")]
    assert guards.file_target(path, plate=2)["model_id"] == "N7"


def test_names_are_unescaped_and_order_does_not_matter():
    info = ('<config><plate><metadata key="prediction" value="5"/>'
            '<object identify_id="1" name="nut &amp; bolt" skipped="false" />'
            '<metadata key="index" value="4"/></plate></config>')
    assert list(plates.blocks(info)) == [4]
    assert plates.object_names(plates.block(info, 4)) == ["nut & bolt"]
