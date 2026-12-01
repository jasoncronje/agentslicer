"""Roadmap 25: previews and analysis by filament. No printer, no Orca slice.

The G-code below is hand-written in the forms a real P2S file from OrcaSlicer uses:
`M620 S<n>A` / `T<n>` / `M621 S<n>A` around a filament change, `T65535` to unload at
the end, and the `; CHANGE_LAYER`, `; Z_HEIGHT:` and `; FEATURE:` comments.

Run: uv run --with pytest pytest tests/test_filament_preview.py
"""

import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentslicer.render import filaments, gcode, preview  # noqa: E402

START = """\
; HEADER_BLOCK_START
; filament_density: 1.24,1.24
; filament_diameter: 1.75,1.75
; HEADER_BLOCK_END
  M620 S{first}A   ; switch material if AMS exist
  T{first}
  M621 S{first}A
M620.10 A0 F498.898 H0.4 T245 P225 S1
G90
M83 ; use relative distances for extrusion
"""
END = """\
; pull back filament to AMS
M620 S65535
T65535
M621 S65535
"""


def square(x: float, e: float = 1.0) -> str:
    """A 10 mm square at x, 4 extruding moves of e mm of filament each."""
    return (f"G1 X{x} Y0 F18000\n"
            f"G1 X{x + 10} Y0 E{e}\nG1 X{x + 10} Y10 E{e}\nG1 X{x} Y10 E{e}\nG1 X{x} Y0 E{e}\n")


def change(to: int) -> str:
    return f"M620 S{to}A\nM400\nT{to}\nM621 S{to}A\n"


def layer(z: float, body: str) -> str:
    return f"; CHANGE_LAYER\n; Z_HEIGHT: {z}\n; LAYER_HEIGHT: 0.2\nG1 Z{z} F1200\n{body}"


def two_colour() -> str:
    """Three layers: slot 1 prints a square, then slot 2 prints one next to it. Layer 2
    stays on slot 2 first, so the print changes filament in layers 1, 2 and 3."""
    one = "; FEATURE: Outer wall\n" + square(0)
    two = "; FEATURE: Prime tower\n" + square(30, e=2.0)
    return (START.format(first=0)
            + layer(0.2, one + change(1) + two)
            + layer(0.4, two + "T1000\n" + change(0) + one)   # T1000 is not a filament
            + layer(0.6, "T255\n" + one + change(1) + two)    # nor is T255
            + END)


def one_colour(first: int = 0) -> str:
    return START.format(first=first) + layer(0.2, "; FEATURE: Outer wall\n" + square(0)) + END


FILAMENTS = [
    {"slot": 1, "type": "PLA", "color": "#F2754E", "name": None, "density": 1.24, "diameter": 1.75},
    {"slot": 2, "type": "PETG", "color": "#000000", "name": None, "density": 1.24, "diameter": 1.75},
]


def sliced(path: Path, colours, types, rows="") -> Path:
    """A sliced 3MF with only the files filaments.read looks at."""
    cfg = {"filament_colour": colours, "filament_type": types,
           "filament_density": ["1.24"] * len(colours), "filament_diameter": ["1.75"] * len(colours)}
    info = f'<config><plate><metadata key="index" value="1"/>{rows}</plate></config>'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
        z.writestr("Metadata/slice_info.config", info)
        z.writestr("Metadata/plate_1.gcode", two_colour())
    return path


# --- tool-change parsing ---------------------------------------------------------

def test_each_segment_knows_its_filament():
    tp = gcode.parse(two_colour())
    assert len(tp.filament) == len(tp.seg)
    ext = tp.extrude
    assert tp.filament[ext].tolist() == [0] * 4 + [1] * 4 + [1] * 4 + [0] * 4 + [0] * 4 + [1] * 4


def test_high_t_numbers_are_not_filaments():
    tp = gcode.parse(two_colour())
    assert set(tp.filament.tolist()) == {0, 1}   # T1000, T255, T65535 and M620.10's T245


def test_first_filament_comes_from_the_start_gcode():
    assert set(gcode.parse(one_colour(first=1)).filament.tolist()) == {1}
    assert set(gcode.parse(one_colour(first=0)).filament.tolist()) == {0}


def test_no_tool_command_means_the_first_filament():
    text = layer(0.2, "M83\n; FEATURE: Outer wall\n" + square(0))
    assert set(gcode.parse(text).filament.tolist()) == {0}


# --- analyze ---------------------------------------------------------------------

def test_per_filament_totals():
    a = preview.analyze(gcode.parse(two_colour()), FILAMENTS)
    one, two = a["filaments"]
    assert (one["slot"], one["type"], one["color"]) == (1, "PLA", "#F2754E")
    assert (two["slot"], two["type"], two["color"]) == (2, "PETG", "#000000")
    assert one["filament_mm"] == 12.0 and two["filament_mm"] == 24.0   # 3 squares each
    assert one["path_m"] == two["path_m"] == 0.12
    # 12 mm of 1.75 mm filament at 1.24 g/cm3
    assert one["filament_g"] == pytest.approx(12 * 3.14159 * 0.875 ** 2 / 1000 * 1.24, abs=0.005)
    assert sum(f["filament_mm"] for f in a["filaments"]) == pytest.approx(
        sum(f["filament_mm"] for f in a["features"].values()))


def test_change_count_and_layers():
    a = preview.analyze(gcode.parse(two_colour()), FILAMENTS)
    assert a["filament_changes"] == 3
    assert a["filament_change_layers"] == ["1-3"]


def test_change_layers_are_ranges():
    one = "; FEATURE: Outer wall\n" + square(0)
    body = [one + change(1) + one, one, one + change(0) + one, one, one + change(1) + one]
    text = START.format(first=0) + "".join(layer(0.2 * (i + 1), b) for i, b in enumerate(body))
    a = preview.analyze(gcode.parse(text))
    assert a["filament_changes"] == 3
    assert a["filament_change_layers"] == ["1", "3", "5"]


def test_single_filament_file_is_trivially_right():
    a = preview.analyze(gcode.parse(one_colour(first=1)), FILAMENTS)
    assert [f["slot"] for f in a["filaments"]] == [2]
    assert a["filaments"][0]["filament_mm"] == 4.0
    assert a["filament_changes"] == 0 and a["filament_change_layers"] == []


def test_grams_are_none_without_density():
    a = preview.analyze(gcode.parse(one_colour()))
    assert a["filaments"] == [{"slot": 1, "type": None, "color": None, "path_m": 0.04,
                               "filament_mm": 4.0, "filament_g": None}]


# --- colour lookup ---------------------------------------------------------------

def test_colours_come_from_project_settings(tmp_path):
    f = sliced(tmp_path / "a.gcode.3mf", ["#F2754E", "#0a0b0cFF"], ["PLA", "PETG"])
    got = filaments.read(f)
    assert [(x["slot"], x["type"], x["color"]) for x in got] == [
        (1, "PLA", "#F2754E"), (2, "PETG", "#0A0B0C")]   # alpha dropped
    assert got[0]["density"] == 1.24 and got[0]["diameter"] == 1.75


def test_slice_info_fills_what_project_settings_lacks(tmp_path):
    rows = ('<filament id="1" type="PLA" color="#112233" used_m="1" used_g="3"/>'
            '<filament id="2" type="ABS" color="#445566FF" used_m="1" used_g="3"/>')
    f = sliced(tmp_path / "a.gcode.3mf", ["", ""], ["", ""], rows)
    assert [(x["type"], x["color"]) for x in filaments.read(f)] == [
        ("PLA", "#112233"), ("ABS", "#445566")]


def test_plain_gcode_reads_its_config_block(tmp_path):
    f = tmp_path / "plate_1.gcode"
    f.write_text("; filament_colour = #F2754E;#00FF00\n; filament_type = PLA;PETG\n"
                 "; filament_density = 1.24,1.27\n; filament_diameter = 1.75,1.75\n" + two_colour())
    got = filaments.read(f)
    assert [(x["type"], x["color"], x["density"]) for x in got] == [
        ("PLA", "#F2754E", 1.24), ("PETG", "#00FF00", 1.27)]


# --- display colours -------------------------------------------------------------

def test_dark_filament_is_lightened_and_says_so():
    shown = filaments.display(FILAMENTS, [0, 1])
    assert shown[0]["shown_as"] == "#F2754E" and shown[0]["note"] is None
    black = shown[1]
    assert black["color"] == "#000000" and black["shown_as"] != "#000000"
    assert filaments.contrast(black["shown_as"]) >= filaments.MIN_CONTRAST
    assert "lighter" in black["note"] and "lighter" in black["label"]
    assert black["label"].startswith("Slot 2 PETG #000000")


def test_same_colour_twice_is_told_apart():
    twins = [dict(FILAMENTS[0]), dict(FILAMENTS[0], slot=2), dict(FILAMENTS[0], slot=3)]
    shown = filaments.display(twins, [0, 1, 2])
    drawn = [d["shown_as"] for d in shown.values()]
    assert len(set(drawn)) == 3 and drawn[0] == "#F2754E"
    assert "differ from slot 1" in shown[1]["note"]
    assert all(filaments.contrast(c) >= filaments.MIN_CONTRAST for c in drawn)


def test_two_black_filaments_stay_visible_and_distinct():
    blacks = [dict(FILAMENTS[1], slot=1), dict(FILAMENTS[1], slot=2)]
    shown = filaments.display(blacks, [0, 1])
    a, b = shown[0]["shown_as"], shown[1]["shown_as"]
    assert a != b and min(filaments.contrast(a), filaments.contrast(b)) >= filaments.MIN_CONTRAST
    assert "lighter" in shown[1]["note"] and "slot 1" in shown[1]["note"]


def test_slot_without_metadata_gets_a_fallback_colour():
    shown = filaments.display([], [0, 3])
    assert shown[3]["label"].startswith("Slot 4") and "no colour in file" in shown[3]["note"]
    assert shown[0]["shown_as"] != shown[3]["shown_as"]


# --- rendering -------------------------------------------------------------------

@pytest.mark.parametrize("view", ["iso", "top", "front", "layer"])
def test_render_by_filament_writes_an_image(tmp_path, view):
    out = tmp_path / f"{view}.png"
    info = preview.render(gcode.parse(two_colour()), out, view=view, layer=0, size=400,
                          color_by="filament", filaments=FILAMENTS)
    assert out.stat().st_size > 2000
    assert info["color_by"] == "filament"
    assert [f["slot"] for f in info["filaments_shown"]] == [1, 2]
    assert info["filaments_shown"][1]["note"]   # the black one


def test_render_plate_by_filament_writes_an_image(tmp_path):
    out = tmp_path / "plate.png"
    info = preview.render_plate(gcode.parse(two_colour()), out, {"x": (0, 256), "y": (0, 256)},
                                size=400, color_by="filament", filaments=FILAMENTS)
    assert out.stat().st_size > 2000
    assert [f["slot"] for f in info["filaments_shown"]] == [1, 2]


def test_by_filament_draws_the_filament_colours(tmp_path):
    from matplotlib.image import imread
    out = tmp_path / "top.png"
    preview.render(gcode.parse(two_colour()), out, view="top", size=400, color_by="filament",
                   filaments=[FILAMENTS[0], dict(FILAMENTS[1], color="#00FF00")])
    px = (imread(out)[:, :, :3] * 255).round().astype(int).reshape(-1, 3)
    colours = {tuple(c) for c in px.tolist()}
    assert (0xF2, 0x75, 0x4E) in colours and (0, 255, 0) in colours


def test_highlight_works_with_filament_colours(tmp_path):
    out = tmp_path / "hl.png"
    info = preview.render(gcode.parse(two_colour()), out, view="top", size=400,
                          highlight=["Prime tower"], color_by="filament", filaments=FILAMENTS)
    assert out.stat().st_size > 2000
    assert [f["slot"] for f in info["filaments_shown"]] == [2]   # only slot 2 prints the tower


def test_default_is_still_by_feature(tmp_path):
    info = preview.render(gcode.parse(two_colour()), tmp_path / "f.png", view="top", size=400)
    assert info["color_by"] == "feature" and "filaments_shown" not in info


def test_unknown_color_by_is_refused(tmp_path):
    with pytest.raises(ValueError, match="color_by"):
        preview.render(gcode.parse(two_colour()), tmp_path / "x.png", color_by="tool")


# --- MCP tools -------------------------------------------------------------------

def test_tools_end_to_end(tmp_path, monkeypatch):
    from agentslicer import server
    monkeypatch.setattr(server, "WORK", tmp_path)
    f = sliced(tmp_path / "two.gcode.3mf", ["#F2754E", "#000000"], ["PLA", "PETG"])
    a = server.analyze_print(str(f))
    assert [(x["slot"], x["type"]) for x in a["filaments"]] == [(1, "PLA"), (2, "PETG")]
    assert a["filament_changes"] == 3
    image, text = server.preview(str(f), view="top", color_by="filament")
    info = json.loads(text)
    assert "-filament-" in Path(info["image"]).name and Path(info["image"]).stat().st_size > 2000
    assert info["filaments_shown"][1]["color"] == "#000000"


def test_slice_previews_add_a_filament_view_for_multi_colour(tmp_path, monkeypatch):
    from agentslicer import server
    monkeypatch.setattr(server, "WORK", tmp_path)
    monkeypatch.setattr(server, "_plate_meta", lambda file, plate: ({"x": (0, 256), "y": (0, 256)}, [], 1))
    f = sliced(tmp_path / "two.gcode.3mf", ["#F2754E", "#000000"], ["PLA", "PETG"])
    result = {"file": str(f), "plate": 1, "filaments": [{"slot": 1}, {"slot": 2}]}
    images = server._slice_previews(result)
    assert len(images) == 3 and Path(result["filament_preview_image"]).exists()
    assert "![by filament]" in result["show_user"] and "preview_error" not in result
    single = {"file": str(f), "plate": 1, "filaments": [{"slot": 1}]}
    assert len(server._slice_previews(single)) == 2 and "filament_preview_image" not in single
