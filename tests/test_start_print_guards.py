"""start_print's guards (bridge/guards.py): no printer, no OrcaSlicer.

Run: uv run --with pytest pytest tests/test_start_print_guards.py
"""

import json
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentslicer.bridge import ams, guards  # noqa: E402

RED, BLUE = "#FF0000", "#0000FF"


def sliced(filaments=((RED, "PLA"),), model_id="N7", nozzle="0.4") -> Path:
    """A minimal .gcode.3mf: only the two config files the guards read, in the format
    Orca writes (see test/cube20-p2s.3mf). Blank preset names keep Orca's profiles out."""
    rows = "".join(f'<filament id="{i}" type="{kind}" color="{color}" used_m="1" used_g="3"/>'
                   for i, (color, kind) in enumerate(filaments, 1))
    info = ('<?xml version="1.0" encoding="UTF-8"?><config><plate>\n'
            '<metadata key="index" value="1"/>'
            f'<metadata key="printer_model_id" value="{model_id}"/>{rows}</plate></config>')
    cfg = {"printer_model": "Bambu Lab P2S", "filament_settings_id": [""] * len(filaments)}
    if nozzle is not None:
        cfg["nozzle_diameter"] = [nozzle]
    path = Path(tempfile.mkdtemp()) / "part.gcode.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/slice_info.config", info)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))
    return path


def report(trays=((RED, "PLA", 80),), nozzle="0.4") -> dict:
    """A status report with one AMS; trays = (colour, type, remaining %) per slot."""
    p = {"ams": {"ams": [{"id": "0", "tray": [
        {"id": str(i), "tray_type": kind, "tray_color": color.lstrip("#") + "FF", "remain": remain}
        for i, (color, kind, remain) in enumerate(trays)]}]}}
    if nozzle is not None:
        p["nozzle_diameter"] = nozzle
    return {"print": p}


def started(result: dict) -> bool:
    return "error" not in result


def test_matching_file_starts_with_the_planned_mapping():
    r = guards.preflight(sliced(), report(), "N7")
    assert started(r), r
    assert r["use_ams"] and r["ams_mapping"] == [0]
    assert r["ams_mapping2"] == [{"ams_id": 0, "slot_id": 0}]
    assert r["warnings"] == [] and r["plan"]["warnings"] == []


def test_model_mismatch_refused():
    r = guards.preflight(sliced(model_id="N7"), report(), "C12")
    assert not started(r)
    assert "N7" in r["error"] and "C12" in r["error"] and "Bambu Lab P2S" in r["error"]


def test_model_mismatch_refused_even_with_explicit_slots():
    r = guards.preflight(sliced(model_id="N7"), report(), "C12", ams_slots=[0],
                         accept_ams_warnings=True)
    assert not started(r), r


def test_nozzle_mismatch_refused():
    r = guards.preflight(sliced(nozzle="0.4"), report(nozzle="0.6"), "N7")
    assert not started(r)
    assert "0.4 mm" in r["error"] and "0.6 mm" in r["error"]


def test_nozzle_reported_as_a_number_matches():
    assert started(guards.preflight(sliced(nozzle="0.4"), report(nozzle=0.4), "N7"))


def test_blank_model_id_in_file_warns_but_starts():
    r = guards.preflight(sliced(model_id=""), report(), "N7")
    assert started(r), r
    assert len(r["warnings"]) == 1 and "printer model not checked" in r["warnings"][0]


def test_unknown_printer_model_warns_but_starts():
    r = guards.preflight(sliced(), report(), "")
    assert started(r), r
    assert any("printer model not checked" in w for w in r["warnings"])


def test_report_without_nozzle_warns_but_starts():
    r = guards.preflight(sliced(), report(nozzle=None), "N7")
    assert started(r), r
    assert len(r["warnings"]) == 1 and "nozzle size not checked" in r["warnings"][0]


def test_file_without_nozzle_warns_but_starts():
    r = guards.preflight(sliced(nozzle=None), report(), "N7")
    assert started(r), r
    assert any("nozzle size not checked" in w for w in r["warnings"])


def test_colour_far_off_refused_with_the_plan():
    r = guards.preflight(sliced([(RED, "PLA")]), report([(BLUE, "PLA", 80)]), "N7")
    assert not started(r)
    assert "closest loaded colour" in r["error"]
    assert r["ams_slots"] == [0] and r["ams_plan"]["mapping"][0]["tray"] == "AMS 1 slot 1"
    assert "ams_slots" in r["how_to_proceed"] and "accept_ams_warnings" in r["how_to_proceed"]


def test_low_spool_refused():
    r = guards.preflight(sliced(), report([(RED, "PLA", 5)]), "N7")
    assert not started(r)
    assert "5%" in r["error"]


def test_shared_tray_warned_by_plan_and_refused():
    file = sliced([(RED, "PLA"), (BLUE, "PLA")])
    plan = ams.plan(file, report([(RED, "PLA", 80)]))
    assert plan["ok"] and plan["ams_mapping"] == [0, 0]
    assert any("filaments 1 and 2 would all print from AMS 1 slot 1" in w for w in plan["warnings"])
    r = guards.preflight(file, report([(RED, "PLA", 80)]), "N7")
    assert not started(r)
    assert "would all print from" in r["error"]


def test_separate_trays_give_no_shared_warning():
    plan = ams.plan(sliced([(RED, "PLA"), (BLUE, "PLA")]),
                    report([(RED, "PLA", 80), (BLUE, "PLA", 80)]))
    assert plan["ams_mapping"] == [0, 1] and plan["warnings"] == []


def test_no_matching_material_refused_even_when_warnings_accepted():
    r = guards.preflight(sliced([(RED, "PETG")]), report([(RED, "PLA", 80)]), "N7",
                         accept_ams_warnings=True)
    assert not started(r)
    assert "no AMS match" in r["error"] and "ams_slots" not in r


def test_accept_ams_warnings_starts():
    r = guards.preflight(sliced([(RED, "PLA")]), report([(BLUE, "PLA", 80)]), "N7",
                         accept_ams_warnings=True)
    assert started(r), r
    assert r["ams_mapping"] == [0] and r["plan"]["warnings"]


def test_explicit_ams_slots_start_without_planning():
    r = guards.preflight(sliced([(RED, "PLA")]), report([(BLUE, "PLA", 5)]), "N7", ams_slots=[0])
    assert started(r), r
    assert r["use_ams"] and r["ams_mapping"] == [0] and r["plan"] is None


def test_refused_plan_passed_back_as_ams_slots_starts():
    file, rep = sliced([(RED, "PLA")]), report([(BLUE, "PLA", 80)])
    refused = guards.preflight(file, rep, "N7")
    r = guards.preflight(file, rep, "N7", ams_slots=refused["ams_slots"])
    assert started(r) and r["ams_mapping"] == refused["ams_slots"]


def test_external_spool_starts_without_planning():
    r = guards.preflight(sliced([(RED, "PETG")]), report([(BLUE, "PLA", 5)]), "N7",
                         external_spool=True)
    assert started(r), r
    assert r["use_ams"] is False and r["ams_mapping"] == [-1] and r["plan"] is None


def test_real_project_file_is_read():
    cube = Path(__file__).resolve().parents[1] / "test" / "cube20-p2s.3mf"
    assert guards.file_target(cube) == {"model_id": "N7", "model": "Bambu Lab P2S", "nozzle": 0.4}
