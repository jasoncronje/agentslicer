"""The roadmap's Tier 5 small fixes: no printer, no Orca slice.

Run: uv run --with pytest pytest tests/test_small_fixes.py
"""

import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from agentslicer import server  # noqa: E402
from agentslicer.bridge import ams, bambu, guards  # noqa: E402
from agentslicer.bridge.monitor import Monitor  # noqa: E402
from agentslicer.slicer import orca  # noqa: E402
from tests.test_start_print_guards import BLUE, RED, report, sliced  # noqa: E402


class FakePrinter(bambu.Printer):
    """Answers a pushall with an idle report and project_file with SUCCESS."""

    def __init__(self):
        super().__init__("0.0.0.0", "22E0000000000", "code")
        self.sent = []

    def request(self, payload, wait_for=None, timeout=15):
        if "pushing" in payload:
            return {"print": {"gcode_state": "IDLE"}}
        self.sent.append(payload)
        return {"print": {"command": "project_file", "result": "SUCCESS"}}


# ---- 1. the idle step ----

def test_idle_stage_255_is_no_step():
    assert bambu.summarize({"print": {"gcode_state": "IDLE", "stg_cur": 255}})["step"] is None


def test_other_stages_keep_their_names():
    step = lambda v: bambu.summarize({"print": {"stg_cur": v}})["step"]
    assert step(-1) is None and bambu.summarize({"print": {}})["step"] is None
    assert step(0) == "Printing" and step(14) == "Cleaning nozzle tip"
    assert step(200) == "unknown (200)"


# ---- 2. manual ams_slots on an AMS HT ----

def test_tray_address_reverses_tray_index():
    for ams_id, slot in [(0, 0), (0, 3), (1, 2), (3, 3), (128, 0), (129, 0)]:
        assert ams.tray_address(ams.tray_index(ams_id, slot)) == {"ams_id": ams_id, "slot_id": slot}
    assert ams.tray_address(-1) == {"ams_id": 255, "slot_id": 255}


def test_start_print_maps_an_ams_ht_slot():
    pr = FakePrinter()
    pr.start_print("part.gcode.3mf", ams_mapping=[5, 128, -1])
    sent = pr.sent[0]["print"]
    assert sent["ams_mapping"] == [5, 128, -1]
    assert sent["ams_mapping2"] == [{"ams_id": 1, "slot_id": 1}, {"ams_id": 128, "slot_id": 0},
                                    {"ams_id": 255, "slot_id": 255}]


def test_start_print_keeps_a_given_mapping2():
    pr = FakePrinter()
    given = [{"ams_id": 255, "slot_id": 0}]
    pr.start_print("part.gcode.3mf", use_ams=False, ams_mapping=[-1], ams_mapping2=given)
    assert pr.sent[0]["print"]["ams_mapping2"] == given


def test_printer_trays_index_an_ams_ht():
    rep = {"print": {"ams": {"ams": [
        {"id": "1", "tray": [{"id": "2", "tray_type": "PLA", "tray_color": "FF0000FF"}]},
        {"id": "128", "tray": [{"id": "0", "tray_type": "PA", "tray_color": "000000FF"}]}]}}}
    assert [t["index"] for t in ams.printer_trays(rep)] == [6, 128]
    assert ams.find_tray(rep, 128, False)[:2] == (128, 0)


# ---- 3. external_spool sends what the planned path sends ----

def test_external_spool_flag_sends_one_entry_per_preset():
    r = guards.choose_ams(sliced([(RED, "PLA"), (BLUE, "PLA")]), report(), external_spool=True)
    assert r["use_ams"] is False and r["plan"] is None
    assert r["ams_mapping"] == [-1, -1]
    assert r["ams_mapping2"] == [{"ams_id": 255, "slot_id": 0}] * 2


def test_external_spool_flag_matches_the_planned_path():
    file = sliced([(RED, "PLA")])
    only_external = {"print": {"vt_tray": {"id": "255", "tray_type": "PLA", "tray_color": "FF0000FF"}}}
    planned = ams.plan(file, only_external)
    flag = guards.choose_ams(file, only_external, external_spool=True)
    assert planned["use_ams"] is False
    assert (flag["ams_mapping"], flag["ams_mapping2"]) == (planned["ams_mapping"], planned["ams_mapping2"])


def test_external_spool_marks_unused_presets():
    made = sliced([(RED, "PLA")])
    file = made.with_name("two-presets.gcode.3mf")
    with zipfile.ZipFile(made) as src, zipfile.ZipFile(file, "w") as z:
        z.writestr("Metadata/slice_info.config", src.read("Metadata/slice_info.config"))
        # a second preset the plate doesn't print with
        z.writestr("Metadata/project_settings.config", json.dumps(
            {"printer_model": "Bambu Lab P2S", "filament_settings_id": ["", ""]}))
    v0, v1 = ams.external_mapping(file)
    assert v0 == [-1, -1]
    assert v1 == [{"ams_id": 255, "slot_id": 0}, {"ams_id": 255, "slot_id": 255}]


# ---- 4. readable errors for a slice timeout and a bad zip ----

def test_slice_timeout_is_a_tool_error_with_advice():
    @server._readable
    def slow():
        raise subprocess.TimeoutExpired(["/Applications/OrcaSlicer", "--slice", "0"], 600)

    with pytest.raises(ToolError) as e:
        slow()
    assert "longer than 600 seconds" in str(e.value) and "Try" in str(e.value)


def test_another_timeout_names_its_command():
    @server._readable
    def slow():
        raise subprocess.TimeoutExpired(["/usr/bin/ffmpeg", "-i", "x"], 10)

    with pytest.raises(ToolError) as e:
        slow()
    assert "ffmpeg ran longer than 10 seconds" in str(e.value) and "slice" not in str(e.value)


def test_not_a_3mf_is_a_tool_error(tmp_path):
    stl = tmp_path / "part.stl"
    stl.write_bytes(b"solid part\nendsolid part\n")

    @server._readable
    def read():
        return ams.file_filaments(stl)

    with pytest.raises(ToolError) as e:
        read()
    assert "BadZipFile" in str(e.value) and "slice" in str(e.value)


# ---- 5. the frame of a finish, fail or pause is not dropped ----

class SlowCamera:
    """A camera whose first frame hangs until released."""

    serial = "22E0000000000"

    def __init__(self):
        self.release = threading.Event()
        self.started = threading.Event()
        self.calls = 0

    def frame(self, out, width=None):
        self.calls += 1
        if self.calls == 1:
            self.started.set()
            assert self.release.wait(5)
        Path(out).write_bytes(b"jpg")
        return {"path": str(out)}


def _frames(mon: Monitor, n: int) -> list[dict]:
    end = time.time() + 5
    while time.time() < end:
        got = [e for e in mon.since(0) if e["event"] == "frame"]
        if len(got) >= n:
            return got
        time.sleep(0.01)
    raise AssertionError(f"wanted {n} frames, got {mon.since(0)}")


def test_final_frame_waits_for_the_capture_in_progress(tmp_path):
    cam = SlowCamera()
    mon = Monitor(cam, tmp_path)
    mon._grab(10, "layer")
    assert cam.started.wait(5)
    mon._grab(11, "layer")     # skipped: one is being captured
    mon._grab(11, "interval")  # skipped too
    mon._grab(12, "finish")    # must not be lost
    time.sleep(0.05)
    assert cam.calls == 1
    cam.release.set()
    assert [(f["layer"], f["reason"]) for f in _frames(mon, 2)] == [(10, "layer"), (12, "finish")]
    assert cam.calls == 2


def test_fail_and_pause_frames_wait_too(tmp_path):
    cam = SlowCamera()
    mon = Monitor(cam, tmp_path)
    mon._grab(3, "layer")
    assert cam.started.wait(5)
    mon._grab(4, "paused")
    mon._grab(5, "failed")
    cam.release.set()
    assert sorted(f["reason"] for f in _frames(mon, 3)) == ["failed", "layer", "paused"]


def test_detect_grabs_a_frame_on_finish_while_busy(tmp_path):
    cam = SlowCamera()
    mon = Monitor(cam, tmp_path)
    mon._detect({"state": "RUNNING", "layer": [1, 50]})  # the first layer's frame hangs
    assert cam.started.wait(5)
    mon._detect({"state": "FINISH", "layer": [50, 50]})
    cam.release.set()
    assert [f["reason"] for f in _frames(mon, 2)] == ["layer", "finish"]


# ---- 6. Orca's filament library ----

def _profile_tree(root: Path) -> Path:
    """A two-vendor profile tree in the layout slicer.sync unpacks."""
    def put(vendor, sub_path, **data):
        f = root / vendor / sub_path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(data), encoding="utf-8")
        return {"name": data["name"], "sub_path": sub_path}

    bbl = [put("BBL", "filament/fdm_filament_pla.json", name="fdm_filament_pla",
               instantiation="false", filament_type=["PLA"]),
           put("BBL", "filament/Bambu PLA Basic @BBL P2S.json", name="Bambu PLA Basic @BBL P2S",
               inherits="fdm_filament_pla", instantiation="true", filament_id="GFA00",
               compatible_printers=["Bambu Lab P2S 0.4 nozzle"])]
    lib = [put("OrcaFilamentLibrary", "filament/base/fdm_filament_pla.json", name="fdm_filament_pla",
               instantiation="false", filament_type=["PLA"], nozzle_temperature=["210"]),
           put("OrcaFilamentLibrary", "filament/Overture/Overture PLA @base.json",
               name="Overture PLA @base", inherits="fdm_filament_pla", instantiation="false",
               filament_id="OFc3xdm9", nozzle_temperature=["220"]),
           put("OrcaFilamentLibrary", "filament/Overture/Overture PLA @System.json",
               name="Overture PLA @System", inherits="Overture PLA @base", instantiation="true",
               compatible_printers=[]),
           put("OrcaFilamentLibrary", "filament/addnorth/addnorth PETG Base.json",
               name="addnorth PETG Base", instantiation="true", filament_type=["PETG"],
               compatible_printers=["Bambu Lab P2S 0.4 nozzle", "Bambu Lab X1 Carbon 0.4 nozzle"]),
           put("OrcaFilamentLibrary", "filament/Overture/Overture PLA @BBL X1C.json",
               name="Overture PLA @BBL X1C", inherits="Overture PLA @base", instantiation="true",
               compatible_printers=["Bambu Lab X1 Carbon 0.4 nozzle"])]
    (root / "BBL.json").write_text(json.dumps(
        {"machine_list": [], "process_list": [], "filament_list": bbl}), encoding="utf-8")
    (root / "OrcaFilamentLibrary.json").write_text(json.dumps(
        {"machine_list": [], "process_list": [], "filament_list": lib}), encoding="utf-8")
    return root


@pytest.fixture
def profiles(tmp_path, monkeypatch):
    root = _profile_tree(tmp_path / "profiles")
    monkeypatch.setattr(orca, "_profiles", lambda: root)
    monkeypatch.setattr(orca, "user_dir", lambda: None)
    orca._library.cache_clear()
    yield root
    orca._library.cache_clear()


def test_library_filaments_are_listed_apart_from_the_vendors(profiles):
    assert orca.list_profiles("filament") == ["Bambu PLA Basic @BBL P2S"]
    assert orca.library_filaments() == ["Overture PLA @System", "addnorth PETG Base",
                                        "Overture PLA @BBL X1C"]
    listed = server.list_profiles("filament", "overture")
    assert listed["system"] == [] and listed["library"] == ["Overture PLA @System",
                                                            "Overture PLA @BBL X1C"]
    assert "library" not in server.list_profiles("process", "")


def test_library_filaments_match_the_printer_they_are_made_for(profiles):
    assert orca.library_filaments("P2S") == ["addnorth PETG Base"]
    assert orca.library_filaments("X1 Carbon") == ["addnorth PETG Base", "Overture PLA @BBL X1C"]


def test_library_filament_resolves_through_its_parents(profiles):
    name = "Overture PLA @System"
    assert orca._profile_path("filament", name) == (
        profiles / "OrcaFilamentLibrary" / "filament" / "Overture" / f"{name}.json")
    assert orca.profile_value("filament", name, "nozzle_temperature") == ["220"]
    assert orca.profile_value("filament", name, "filament_type") == ["PLA"]
    assert orca.filament_id(name) == "OFc3xdm9"
    assert not orca.is_user_preset("filament", name)


def test_library_filament_compatibility(profiles):
    p2s = "Bambu Lab P2S 0.4 nozzle"
    assert orca.compatible("filament", "Overture PLA @System", p2s)  # fits every printer
    assert orca.compatible("filament", "addnorth PETG Base", p2s)
    assert not orca.compatible("filament", "Overture PLA @BBL X1C", p2s)


def test_vendor_profile_wins_a_shared_name(profiles):
    assert orca._profile_path("filament", "fdm_filament_pla").parts[-3] == "BBL"
    assert orca.profile_value("filament", "Bambu PLA Basic @BBL P2S", "nozzle_temperature") is None


def test_unknown_filament_is_still_refused(profiles):
    with pytest.raises(orca.SliceError):
        orca._profile_path("filament", "Nobody PLA @System")
    with pytest.raises(orca.SliceError):
        orca._profile_path("process", "Overture PLA @System")


# ---- 7. the old placed folder ----

def test_tidy_removes_the_old_placed_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "WORK", tmp_path)
    placed = tmp_path / "placed"
    placed.mkdir()
    old = placed / "part-0.stl"
    old.write_bytes(b"x")
    stamp = time.time() - 3 * 86400
    os.utime(old, (stamp, stamp))
    server._tidy_work()
    assert not placed.exists()


def test_tidy_keeps_a_placed_file_from_the_last_day(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "WORK", tmp_path)
    placed = tmp_path / "placed"
    placed.mkdir()
    (placed / "part-0.stl").write_bytes(b"x")
    server._tidy_work()
    assert (placed / "part-0.stl").exists()
    (tmp_path / "placed" / "part-0.stl").unlink()
    server._tidy_work()  # an empty leftover goes
    assert not placed.exists()
