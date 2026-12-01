"""What a project .3mf was made for (project.model_wants) and how a slice is checked
against it (project.check).

Run: uv run --with pytest pytest tests/test_model_wants.py
Reads zips only; the two tests that read Orca's installed profiles skip without it.
"""

import json
import zipfile
from pathlib import Path

import pytest

from agentslicer.slicer import orca, project

CUBE = Path(__file__).parent.parent / "test" / "cube20-p2s.3mf"
P2S = "Bambu Lab P2S 0.4 nozzle"
PLA, PETG = "Bambu PLA Basic @BBL P2S", "Bambu PETG HF @BBL P2S"
FOUR = {"filament_settings_id": [PLA, PLA, PETG, PLA],
        "filament_type": ["PLA", "PLA", "PETG", "PLA"],
        "filament_colour": ["#FFFFFF", "#000000", "#FF0000", "#00AE42"]}


def _object(oid, extruder=None, parts=()):
    """parts: (extruder or None, subtype) per part."""
    meta = f'<metadata key="extruder" value="{extruder}"/>' if extruder is not None else ""
    body = "".join(
        f'<part id="{i}" subtype="{kind}">'
        + (f'<metadata key="extruder" value="{e}"/>' if e is not None else "") + "</part>"
        for i, (e, kind) in enumerate(parts, 1))
    return f'<object id="{oid}">{meta}{body}</object>'


def _project(tmp_path, objects=(), paint=(), **cfg):
    """A project 3MF holding only what model_wants reads."""
    path = tmp_path / "model.3mf"
    base = {"filament_settings_id": [PLA], "filament_type": ["PLA"],
            "filament_colour": ["#00AE42"], "printer_settings_id": P2S,
            "printer_model": "Bambu Lab P2S", "nozzle_diameter": ["0.4"],
            "curr_bed_type": "Textured PEI Plate"}
    tris = "".join(f'<triangle v1="0" v2="1" v3="2" paint_color="{p}"/>' for p in paint)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/project_settings.config", json.dumps({**base, **cfg}))
        z.writestr("Metadata/model_settings.config",
                   f"<config>{''.join(objects) or _object(1, 1)}</config>")
        z.writestr("3D/Objects/object_1.model",
                   f'<model><triangles><triangle v1="0" v2="1" v3="2"/>{tris}</triangles></model>')
    return path


def _used(wants):
    return [f["slot"] for f in wants["filaments"] if f["used"]]


def _fake_value(kind, name, key):
    """profile_value without Orca: the type is in the profile's name."""
    if key == "filament_type":
        return ["PETG" if "PETG" in name else "PLA"]
    return ["0.6"] if "0.6" in name else ["0.4"]


# ---- reading

def test_single_filament(tmp_path):
    assert project.model_wants(_project(tmp_path)) == {
        "file": "model.3mf",
        "filaments": [{"slot": 1, "type": "PLA", "colour": "#00AE42", "profile": PLA, "used": True}],
        "printer": P2S, "printer_model": "Bambu Lab P2S", "nozzle": 0.4,
        "bed_type": "Textured PEI Plate"}


def test_four_declared_three_used_by_objects_and_parts(tmp_path):
    objects = [_object(1, 1), _object(2, 2, [(None, "normal_part"), (3, "normal_part")])]
    wants = project.model_wants(_project(tmp_path, objects, **FOUR))
    assert len(wants["filaments"]) == 4 and _used(wants) == [1, 2, 3]
    assert wants["filaments"][2] == {"slot": 3, "type": "PETG", "colour": "#FF0000",
                                     "profile": PETG, "used": True}
    assert wants["filaments"][3]["used"] is False


def test_extruder_read_as_orca_does(tmp_path):
    objects = [_object(1),                                   # none: filament 1
               _object(2, 9),                                # above the count: filament 1
               _object(3, 2, [(4, "normal_part")]),          # an only part follows its object
               _object(4, 2, [(0, "normal_part"), (3, "negative_part"), (2, "normal_part")])]
    assert _used(project.model_wants(_project(tmp_path, objects, **FOUR))) == [1, 2]


def test_modifier_with_its_own_filament_counts(tmp_path):
    objects = [_object(1, 1, [(None, "normal_part"), (4, "modifier_part")])]
    assert _used(project.model_wants(_project(tmp_path, objects, **FOUR))) == [1, 4]


def test_filament_used_only_through_paint(tmp_path):
    wants = project.model_wants(_project(tmp_path, paint=["8", "0C"], **FOUR))
    assert _used(wants) == [1, 2, 3]


def test_paint_color_decoding():
    assert project.paint_filaments("4") == {1}
    assert project.paint_filaments("8") == {2}
    assert project.paint_filaments("0C") == {3}
    assert project.paint_filaments("1C") == {4}
    assert project.paint_filaments("EC") == {17}
    assert project.paint_filaments("0FC") == {18}
    # split on 3 sides (nibble 3), then four leaves: filament 2, unpainted, 5, 1
    assert project.paint_filaments("42C083") == {1, 2, 5}


def test_plain_3mf_has_no_wants(tmp_path):
    path = tmp_path / "plain.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", "<model/>")
    assert project.model_wants(path) is None
    assert project.check([path, tmp_path / "cube.stl"], P2S, [PLA], value=_fake_value) == (None, [])


def test_cube_is_one_pla_for_a_p2s_04():
    wants = project.model_wants(CUBE)
    assert wants["filaments"] == [{"slot": 1, "type": "PLA", "colour": "#00AE42",
                                   "profile": PLA, "used": True}]
    assert (wants["printer"], wants["printer_model"]) == (P2S, "Bambu Lab P2S")
    assert wants["nozzle"] == 0.4 and wants["bed_type"] == "Supertack Plate"


# ---- checking a slice

def _multi(tmp_path):
    return _project(tmp_path, [_object(1, 1), _object(2, 3)], **FOUR)


def test_matching_slice_has_no_warnings(tmp_path):
    wants, warnings = project.check([_multi(tmp_path)], P2S, [PLA, PLA, PETG],
                                    colours=["#FFFFFF", "#000000", "#FF0000"], value=_fake_value)
    assert _used(wants) == [1, 3] and warnings == []


def test_fewer_filaments_than_used_is_refused(tmp_path):
    with pytest.raises(orca.SliceError) as e:
        project.check([_multi(tmp_path)], P2S, [PLA], value=_fake_value)
    msg = str(e.value)
    assert "prints in 2 filaments" in msg and "slot 3 PETG #FF0000" in msg
    assert "up to slot 3" in msg and "keep_model_filaments=true" in msg


def test_unused_slots_need_no_filament(tmp_path):
    path = _project(tmp_path, [_object(1, 1)], **FOUR)
    assert project.check([path], P2S, [PLA], value=_fake_value)[1] == []


def test_keep_model_filaments_slices_and_warns(tmp_path):
    _, warnings = project.check([_multi(tmp_path)], P2S, [PLA], keep_model_filaments=True,
                                value=_fake_value)
    assert any("slot 3 PETG" in w and "saved in the file" in w for w in warnings)
    assert any("prime tower" in w for w in warnings)


def test_same_preset_without_colours_warns_about_the_prime_tower(tmp_path):
    path = _project(tmp_path, [_object(1, 1), _object(2, 2)], **FOUR)
    assert any("prime tower" in w
               for w in project.check([path], P2S, [PLA, PLA], value=_fake_value)[1])
    assert project.check([path], P2S, [PLA, PLA], colours=["#FFFFFF", "#000000"],
                         value=_fake_value)[1] == []


def test_type_mismatch_warns(tmp_path):
    path = _project(tmp_path, filament_settings_id=[PETG], filament_type=["PETG"])
    (warning,) = project.check([path], P2S, [PLA], value=_fake_value)[1]
    assert "made for PETG in filament slot 1" in warning and f"{PLA}, which is PLA" in warning


def test_nozzle_mismatch_warns(tmp_path):
    path = _project(tmp_path, nozzle_diameter=["0.4"])
    (warning,) = project.check([path], "Bambu Lab P2S 0.6 nozzle", [PLA], value=_fake_value)[1]
    assert "0.4 mm nozzle" in warning and "0.6 mm" in warning


def test_pack_warns_that_colours_are_lost_instead_of_refusing(tmp_path):
    _, warnings = project.check([_multi(tmp_path)], P2S, [PLA], flattened=True, value=_fake_value)
    assert "every part prints in filament 1" in warnings[0]
    # the PETG part now prints in the first filament given
    assert any("made for PETG in filament slot 3" in w for w in warnings[1:])


def test_unknown_profile_is_left_to_the_slice(tmp_path):
    def value(kind, name, key):
        raise orca.SliceError("unknown profile")
    assert project.check([_project(tmp_path)], P2S, ["nope"], value=value)[1] == []


# ---- against Orca's installed profiles

@pytest.fixture
def needs_orca():
    try:
        orca._profile_path("filament", PLA)
    except Exception as e:
        pytest.skip(f"OrcaSlicer profiles not available: {e}")


def test_real_profiles_match_the_cube(needs_orca):
    assert project.check([CUBE], P2S, [PLA])[1] == []


def test_real_profiles_type_and_nozzle_mismatch(needs_orca):
    petg = next(n for n in orca.list_profiles("filament", "PETG", user=False) if "P2S" in n)
    warnings = project.check([CUBE], "Bambu Lab P2S 0.6 nozzle", [petg])[1]
    assert any("made for PLA" in w and "PETG" in w for w in warnings)
    assert any("0.4 mm nozzle" in w and "0.6 mm" in w for w in warnings)
