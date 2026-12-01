"""What a project .3mf's maker changed, as project_kept_settings reads it.

Run: uv run --with pytest pytest tests/test_project_settings.py
Reads Orca's profiles and settings catalogue (no slicing); skips without OrcaSlicer.
"""

import json
import zipfile

import pytest

from agentslicer.slicer import orca

SYSTEM = "0.20mm Standard @BBL P2S"
UNKNOWN = "0.20mm Custom @Voron 2.4"


@pytest.fixture(scope="module", autouse=True)
def _needs_orca():
    try:
        from agentslicer.slicer.settings import _settings
        _settings()
        orca._profile_path("process", SYSTEM)
    except Exception as e:  # no OrcaSlicer, so no profile tree or catalogue
        pytest.skip(f"OrcaSlicer profiles not available: {e}")


def _project(tmp_path, **cfg):
    """A project 3MF holding only the part under test."""
    path = tmp_path / "model.3mf"
    base = {"print_settings_id": SYSTEM, "layer_height": "0.28", "enable_support": "1",
            "outer_wall_speed": ["77"], "sparse_infill_density": "15%"}
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/project_settings.config", json.dumps({**base, **cfg}))
    return path


def test_only_listed_keys_are_kept(tmp_path):
    path = _project(tmp_path, different_settings_to_system=["enable_support", "", ""])
    assert orca.project_kept_settings(path) == ({"enable_support": "1"}, "")


def test_listed_keys_are_kept_when_the_base_is_unknown(tmp_path):
    path = _project(tmp_path, print_settings_id=UNKNOWN,
                    different_settings_to_system=["enable_support;layer_height", "", ""])
    assert orca.project_kept_settings(path) == (
        {"enable_support": "1", "layer_height": "0.28"}, "")


def test_empty_list_keeps_nothing(tmp_path):
    path = _project(tmp_path, different_settings_to_system=["", "", ""])
    assert orca.project_kept_settings(path) == ({}, "")


def test_filament_and_printer_entries_are_not_the_process(tmp_path):
    path = _project(tmp_path, different_settings_to_system=["", "enable_support", "layer_height"])
    assert orca.project_kept_settings(path) == ({}, "")


def test_no_list_and_unknown_base_keeps_nothing_and_says_so(tmp_path):
    path = _project(tmp_path, print_settings_id=UNKNOWN)
    kept, note = orca.project_kept_settings(path)
    assert kept == {}
    assert UNKNOWN in note and "model.3mf" in note
    assert orca.project_process_settings(path) == {}


def test_empty_list_on_a_custom_root_preset_says_so(tmp_path):
    path = _project(tmp_path, print_settings_id=UNKNOWN, different_settings_to_system=["", "", ""])
    kept, note = orca.project_kept_settings(path)
    assert kept == {} and UNKNOWN in note


def test_empty_list_under_an_unknown_parent_is_unchanged(tmp_path):
    path = _project(tmp_path, print_settings_id=UNKNOWN, inherits_group=["0.20mm @Voron", "", ""],
                    different_settings_to_system=["", "", ""])
    assert orca.project_kept_settings(path) == ({}, "")


def test_speed_in_the_list_is_not_kept(tmp_path):
    path = _project(tmp_path, different_settings_to_system=["outer_wall_speed;enable_support", "", ""])
    assert orca.project_kept_settings(path) == ({"enable_support": "1"}, "")


def test_no_list_diffs_against_the_named_profile(tmp_path):
    kept, note = orca.project_kept_settings(_project(tmp_path))
    assert note == ""
    assert kept["layer_height"] == "0.28" and kept["enable_support"] == "1"
    assert "sparse_infill_density" not in kept and "outer_wall_speed" not in kept


def test_no_list_diffs_against_the_inherited_parent(tmp_path):
    path = _project(tmp_path, print_settings_id=UNKNOWN, inherits_group=[SYSTEM, "", ""])
    kept, note = orca.project_kept_settings(path)
    assert note == "" and kept["layer_height"] == "0.28"


def test_not_a_project_file(tmp_path):
    path = tmp_path / "plain.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", "<model/>")
    assert orca.project_kept_settings(path) == ({}, "")
