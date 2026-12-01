"""The user's saved Orca choices (slicer/orca_choices.py) and how tools pick between
the caller, Orca and the defaults.

Run: uv run --with pytest pytest tests/test_orca_choices.py
The readers need nothing installed; the resolution tests read Orca's profiles (no
slicing) and skip without OrcaSlicer.
"""

import json

import pytest

from agentslicer.bridge import orca_printers
from agentslicer.slicer import orca
from agentslicer.slicer import orca_choices as choices

P2S = "Bambu Lab P2S 0.4 nozzle"
P2S_06 = "Bambu Lab P2S 0.6 nozzle"
PROCESS = "0.20mm Standard @BBL P2S"
FINE = "0.16mm Standard @BBL P2S"
PROCESS_06 = "0.30mm Standard @BBL P2S 0.6 nozzle"
PLA = "Bambu PLA Basic @BBL P2S"
PETG = "Bambu PETG HF @BBL P2S 0.4 nozzle"


def _cfg(**over) -> dict:
    cfg = {
        "app": {"curr_bed_type": "4"},
        "presets": {"filaments": None, "machine": P2S},
        "orca_presets": [
            {"machine": P2S, "process": FINE, "filament": PETG, "filament_01": PLA,
             "curr_bed_type": "6"},
            {"machine": P2S_06, "process": PROCESS_06, "filament": PLA, "curr_bed_type": "3"},
        ],
        "N7": {"timelapse": "on", "bed_leveling": "off", "flow_cali": "on",
               "nozzle_offset_cali": "auto"},
        "print": {"timelapse": "1", "bed_leveling": "1", "flow_cali": "1"},
    }
    cfg.update(over)
    return cfg


def _needs_orca():
    try:
        for kind, name in (("machine", P2S), ("machine", P2S_06), ("process", FINE),
                           ("process", PROCESS_06), ("filament", PETG)):
            orca._profile_path(kind, name)
    except Exception as e:  # no OrcaSlicer, so no profile tree
        pytest.skip(f"OrcaSlicer profiles not available: {e}")


# ---- readers: present, absent, malformed ----

def test_machine():
    assert choices.machine(_cfg()) == P2S
    for cfg in ({}, None, {"presets": None}, {"presets": []}, {"presets": {"machine": ""}},
                {"presets": {"machine": 7}}):
        assert choices.machine(cfg) is None


def test_process_is_the_one_saved_for_that_printer():
    assert choices.process(_cfg(), P2S) == FINE
    assert choices.process(_cfg(), P2S_06) == PROCESS_06
    assert choices.process(_cfg(), "Bambu Lab A1 0.4 nozzle") is None
    assert choices.process(_cfg(), None) is None
    for bad in (None, {}, "x", [None, 3, {"process": FINE}], [{"machine": P2S, "process": 3}]):
        assert choices.process(_cfg(orca_presets=bad), P2S) is None


def test_filaments_follow_the_numbered_slots():
    assert choices.filaments(_cfg(), P2S) == [PETG, PLA]
    assert choices.filaments(_cfg(), P2S_06) == [PLA]
    assert choices.filaments({}, P2S) is None
    # without slot 1 there is no list, whatever the later slots hold
    assert choices.filaments(_cfg(orca_presets=[{"machine": P2S, "filament_01": PLA}]), P2S) is None
    gap = [{"machine": P2S, "filament": PLA, "filament_02": PETG}]
    assert choices.filaments(_cfg(orca_presets=gap), P2S) == [PLA]


def test_bed_type_numbers_follow_orcas_enum():
    # PrintConfig.hpp BedType: btPC 1, btEP 2, btPEI 3, btPTE 4, btPCT 5, btSuperTack 6
    assert choices.BED_TYPE_NUMBERS == {1: "cool", 2: "engineering", 3: "smooth_pei",
                                        4: "textured_pei", 5: "textured_cool", 6: "supertack"}
    assert set(choices.BED_TYPE_NUMBERS.values()) == set(orca.BED_TYPES)
    for number, alias in choices.BED_TYPE_NUMBERS.items():
        assert choices.bed_type({"app": {"curr_bed_type": str(number)}}) == alias


def test_bed_type_per_printer_then_app_wide():
    assert choices.bed_type(_cfg(), P2S) == "supertack"
    assert choices.bed_type(_cfg(), P2S_06) == "smooth_pei"
    # the app-wide value is the selected printer's
    no_entry = _cfg(orca_presets=[])
    assert choices.bed_type(no_entry, P2S) == "textured_pei"
    assert choices.bed_type(no_entry, P2S_06) is None
    assert choices.bed_type(no_entry) == "textured_pei"


def test_bed_type_absent_or_malformed():
    assert choices.bed_type({}) is None and choices.bed_type(None) is None
    for bad in ("", "0", "7", "-1", "Supertack Plate", "6.5", None, [], {}):
        assert choices.bed_type({"app": {"curr_bed_type": bad}}) is None


def test_print_options():
    assert choices.print_options(_cfg(), "N7") == {
        "timelapse": True, "bed_leveling": "off", "flow_calibration": "on",
        "nozzle_offset_calibration": "auto"}
    none = dict.fromkeys(choices.PRINT_OPTIONS)
    assert choices.print_options(_cfg(), "C12") == none  # another model: nothing saved
    assert choices.print_options(_cfg(), "") == none
    assert choices.print_options({}, "N7") == none and choices.print_options(None, None) == none
    assert choices.print_options({"N7": "on"}, "N7") == none
    bad = {"N7": {"timelapse": "1", "bed_leveling": "2", "flow_cali": True, "nozzle_offset_cali": None}}
    assert choices.print_options(bad, "N7") == none


def test_the_print_section_is_not_the_print_dialogs():
    # AppConfig::set_defaults writes "1" there for every user
    only_legacy = {"print": {"timelapse": "1", "bed_leveling": "1", "flow_cali": "1"}}
    assert choices.print_options(only_legacy, "N7") == dict.fromkeys(choices.PRINT_OPTIONS)
    assert choices.resolve_print("N7", only_legacy)["timelapse"] == {"value": False, "source": "default"}


def test_load_never_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(orca_printers, "data_dirs", lambda: [tmp_path])
    assert choices.load() == {}  # no config file
    conf = tmp_path / "OrcaSlicer.conf"
    conf.write_text("{ not json", encoding="utf-8")
    assert choices.load() == {}
    conf.write_text("[1, 2]", encoding="utf-8")
    assert choices.load() == {}
    conf.write_text(json.dumps(_cfg()) + "\n# MD5 checksum 0123456789ABCDEF\n", encoding="utf-8")
    assert choices.machine(choices.load()) == P2S


# ---- start_print options: caller, then Orca, then default ----

def test_print_caller_beats_orca_beats_default():
    used = choices.resolve_print("N7", _cfg(), timelapse=False, flow_calibration="auto")
    assert used == {
        "timelapse": {"value": False, "source": "caller"},
        "bed_leveling": {"value": "off", "source": "orca"},
        "flow_calibration": {"value": "auto", "source": "caller"},
        "nozzle_offset_calibration": {"value": "auto", "source": "orca"}}
    assert choices.values(used) == {"timelapse": False, "bed_leveling": "off",
                                    "flow_calibration": "auto",
                                    "nozzle_offset_calibration": "auto"}


def test_print_defaults_without_orca():
    used = choices.resolve_print("", {})
    assert choices.values(used) == {"timelapse": False, "bed_leveling": "auto",
                                    "flow_calibration": "auto",
                                    "nozzle_offset_calibration": "auto"}
    assert {v["source"] for v in used.values()} == {"default"}


def test_print_rejects_an_unknown_mode():
    with pytest.raises(ValueError, match="bed_leveling"):
        choices.resolve_print("N7", {}, bed_leveling="yes")


# ---- slice: caller, then Orca when valid, then default ----

def test_slice_follows_orca():
    _needs_orca()
    assert choices.resolve_slice(cfg=_cfg()) == {
        "machine": {"value": P2S, "source": "orca"},
        "nozzle": {"value": "0.4", "source": "orca"},
        "process": {"value": FINE, "source": "orca"},
        "filaments": {"value": [PETG], "source": "orca"},  # slot 1 only
        "bed_type": {"value": "supertack", "source": "orca"}}


def test_slice_caller_wins():
    _needs_orca()
    used = choices.resolve_slice(P2S, PROCESS, [PLA, PLA], "cool", cfg=_cfg())
    assert choices.values(used) == {"machine": P2S, "nozzle": "0.4", "process": PROCESS,
                                    "filaments": [PLA, PLA], "bed_type": "cool"}
    assert {v["source"] for v in used.values()} == {"caller"}


def test_slice_mixes_sources_per_value():
    _needs_orca()
    used = choices.resolve_slice(process_name=PROCESS, cfg=_cfg())
    assert used["process"] == {"value": PROCESS, "source": "caller"}
    assert used["machine"]["source"] == used["filaments"]["source"] == "orca"


def test_slice_defaults_without_orca():
    _needs_orca()
    used = choices.resolve_slice(cfg={})
    assert choices.values(used) == {"machine": P2S, "nozzle": "0.4", "process": PROCESS,
                                    "filaments": [PLA], "bed_type": "supertack"}
    assert {v["source"] for v in used.values()} == {"default"}
    assert not any("orca_skipped" in v for v in used.values())


def test_callers_machine_uses_that_printers_saved_choices():
    _needs_orca()
    used = choices.resolve_slice(P2S_06, cfg=_cfg())
    assert used["machine"] == {"value": P2S_06, "source": "caller"}
    assert used["nozzle"] == {"value": "0.6", "source": "caller"}
    assert used["process"] == {"value": PROCESS_06, "source": "orca"}
    assert used["bed_type"] == {"value": "smooth_pei", "source": "orca"}


def test_orca_choice_that_does_not_exist_is_skipped():
    _needs_orca()
    cfg = _cfg(presets={"machine": "Voron 2.4 350 0.4 nozzle"},
               orca_presets=[{"machine": P2S, "process": "0.20mm Mine @Gone",
                              "filament": "No Such PLA", "curr_bed_type": "9"}])
    used = choices.resolve_slice(cfg=cfg)
    assert choices.values(used) == {"machine": P2S, "nozzle": "0.4", "process": PROCESS,
                                    "filaments": [PLA], "bed_type": "supertack"}
    assert {v["source"] for v in used.values()} == {"default"}
    assert "Voron" in used["machine"]["orca_skipped"]
    assert "Mine @Gone" in used["process"]["orca_skipped"]
    assert "No Such PLA" in used["filaments"]["orca_skipped"]
    assert "orca_skipped" not in used["bed_type"]


def test_orca_choice_for_another_printer_is_skipped():
    _needs_orca()
    cfg = _cfg(orca_presets=[{"machine": P2S, "process": PROCESS_06,
                              "filament": "Bambu PLA Basic @BBL P2S 0.6 nozzle"}])
    used = choices.resolve_slice(cfg=cfg)
    assert used["process"]["value"] == PROCESS and used["process"]["source"] == "default"
    assert "not compatible" in used["process"]["orca_skipped"]
    assert used["filaments"]["value"] == [PLA] and used["filaments"]["source"] == "default"
    assert "not compatible" in used["filaments"]["orca_skipped"]


def test_default_is_the_machines_own_profile():
    _needs_orca()
    used = choices.resolve_slice(P2S_06, cfg={})
    assert used["process"] == {"value": PROCESS_06, "source": "default"}
    assert used["filaments"]["value"] == ["Bambu PLA Basic @BBL P2S 0.6 nozzle"]


def test_compatible():
    _needs_orca()
    assert orca.compatible("process", PROCESS, P2S)
    assert not orca.compatible("process", PROCESS, P2S_06)
    assert orca.compatible("filament", PLA, P2S) and not orca.compatible("filament", PLA, P2S_06)


def test_resolve_machine():
    _needs_orca()
    assert choices.resolve_machine(cfg=_cfg()) == {"value": P2S, "source": "orca"}
    assert choices.resolve_machine(P2S_06, _cfg()) == {"value": P2S_06, "source": "caller"}
    assert choices.resolve_machine(cfg={}) == {"value": P2S, "source": "default"}
