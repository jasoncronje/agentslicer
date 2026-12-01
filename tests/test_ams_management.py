"""AMS filament management: slicing with what is loaded, remaining filament, load and
unload, AMS settings and K profiles. No printer and no network: reports are made up
and Printer.request records what would be published.

Run: uv run --with pytest pytest tests/test_ams_management.py
The payloads are checked against OrcaSlicer v2.5.3 (src/slic3r/GUI), quoted in the
comments. Tests that read Orca's profiles skip when OrcaSlicer isn't installed.
"""

import json
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from agentslicer import server  # noqa: E402
from agentslicer.bridge import ams, bambu  # noqa: E402
from agentslicer.slicer import orca  # noqa: E402
from agentslicer.slicer import orca_choices as choices  # noqa: E402

P2S = "Bambu Lab P2S 0.4 nozzle"
A1_MINI = "Bambu Lab A1 mini 0.4 nozzle"
PLA_BASIC = "GFA00"  # Bambu's id for Bambu PLA Basic (resources/printers/bambu_filament_ids.json)


def tray(slot, kind="PLA", color="FF0000FF", idx=PLA_BASIC, lo="190", hi="230", **more):
    return {"id": str(slot), "tray_type": kind, "tray_color": color, "tray_info_idx": idx,
            "nozzle_temp_min": lo, "nozzle_temp_max": hi, **more}


def report(trays=None, state="IDLE", units=None, **print_fields) -> dict:
    """An older-firmware report: one AMS (id 0) unless `units` gives several."""
    units = units or [{"id": "0", "tray": trays if trays is not None else [tray(0), tray(1)]}]
    extra_ams = print_fields.pop("ams_extra", {})
    return {"print": {"gcode_state": state, "nozzle_diameter": "0.4",
                      "ams": {"ams": units, **extra_ams}, **print_fields}}


def new_report(snow=0xFFFF, state_bits=0x1, **kw) -> dict:
    """A newer-firmware report (cfg, fun, aux and stat present, as the P2S sends):
    the loaded tray is device.extruder.info[].snow = ams_id << 8 | slot_id."""
    kw.setdefault("cfg", "0")
    return report(fun="0", aux="0", stat="0", device={"extruder": {
        "state": state_bits, "info": [{"id": 0, "snow": snow, "info": 0}]}}, **kw)


class FakePrinter(bambu.Printer):
    """Records what would be published; a pushall is answered with the canned report."""

    def __init__(self, rep, echo=None):
        super().__init__("0.0.0.0", "22E0000000000", "code")
        self.rep, self.echo, self.sent = rep, echo, []

    def request(self, payload, wait_for=None, timeout=15):
        if "pushing" in payload:
            return self.rep
        self.sent.append(payload)
        return self.echo(payload) if self.echo else None


def use(monkeypatch, printer):
    monkeypatch.setattr(server, "_printer", lambda name=None: printer)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    return printer


def needs_orca():
    try:
        orca._profile_path("machine", P2S)
        assert ams._bambu_to_orca()
    except Exception as e:
        pytest.skip(f"OrcaSlicer profiles not available: {e}")


# ---- 3. load and unload: MachineObject::command_ams_change_filament ----
#
#   auto tray_id = 0;
#   if (atoi(ams_id.c_str()) < 16) { tray_id = atoi(ams_id.c_str()) * 4 + atoi(slot_id.c_str()); }
#   if (ams_id == "254") ams_id = "255";            // TODO: Orca hack
#   j["print"]["command"]   = "ams_change_filament";
#   j["print"]["curr_temp"] = old_temp;
#   j["print"]["tar_temp"]  = new_temp;
#   j["print"]["ams_id"]    = atoi(ams_id.c_str());
#   if (!load) { j["print"]["target"] = 255; j["print"]["slot_id"] = 255; }
#   else { if (tray_id == 0) j["print"]["target"] = atoi(ams_id.c_str());
#          else              j["print"]["target"] = tray_id;
#          j["print"]["slot_id"] = atoi(slot_id.c_str()); }

def cmd(payload):
    return {k: v for k, v in payload["print"].items() if k != "sequence_id"}


def test_load_payload_for_an_ams_tray():
    assert cmd(ams.change_filament(True, 0, 1, 215, 220)) == {
        "command": "ams_change_filament", "curr_temp": 215, "tar_temp": 220,
        "ams_id": 0, "target": 1, "slot_id": 1}
    assert cmd(ams.change_filament(True, 1, 2, -1, -1)) == {
        "command": "ams_change_filament", "curr_temp": -1, "tar_temp": -1,
        "ams_id": 1, "target": 6, "slot_id": 2}


def test_load_target_is_the_ams_id_when_the_tray_id_is_zero():
    assert cmd(ams.change_filament(True, 0, 0))["target"] == 0  # AMS 1 slot 1
    ht = cmd(ams.change_filament(True, 128, 0))  # an AMS HT: ams_id >= 16, so tray_id 0
    assert (ht["ams_id"], ht["target"], ht["slot_id"]) == (128, 128, 0)


def test_load_payload_for_the_external_spool():
    # StatusPanel::on_ams_load_curr: command_ams_change_filament(true, curr_ams_id, "0", ...)
    # on newer firmware, (true, "254", "0", ...) on older; both come out the same.
    want = {"command": "ams_change_filament", "curr_temp": 210, "tar_temp": 210,
            "ams_id": 255, "target": 255, "slot_id": 0}
    assert cmd(ams.change_filament(True, 255, 0)) == want
    assert cmd(ams.change_filament(True, 254, 0)) == want


def test_unload_payload():
    # StatusPanel::on_ams_unload: obj->command_ams_change_filament(false, curr_ams_id, "255");
    # (old_temp = 210, new_temp = 210 are the declaration's defaults)
    assert cmd(ams.change_filament(False, 0)) == {
        "command": "ams_change_filament", "curr_temp": 210, "tar_temp": 210,
        "ams_id": 0, "target": 255, "slot_id": 255}
    assert cmd(ams.change_filament(False, 254))["ams_id"] == 255


def test_load_temperatures_are_the_middle_of_each_trays_range():
    # on_ams_load_curr: if (curr_tray && targ_tray) {
    #   old_temp = (atoi(curr_tray->nozzle_temp_min) + atoi(curr_tray->nozzle_temp_max)) / 2;
    #   new_temp = (atoi(targ_tray->nozzle_temp_min) + atoi(targ_tray->nozzle_temp_max)) / 2; }
    rep = report([tray(0, lo="190", hi="230"), tray(1, "PETG", lo="230", hi="271")],
                 ams_extra={"tray_now": "0"})
    name, payload = ams.load_request(rep, 1, False)
    assert name == "AMS 1 slot 2"
    assert (payload["print"]["curr_temp"], payload["print"]["tar_temp"]) == (210, 250)


def test_load_with_nothing_loaded_sends_minus_one_as_orca_does():
    # int old_temp = -1; int new_temp = -1;  ...and get_curr_tray() is null
    rep = report(ams_extra={"tray_now": "255"})
    _, payload = ams.load_request(rep, 0, False)
    assert (payload["print"]["curr_temp"], payload["print"]["tar_temp"]) == (-1, -1)


def test_load_the_external_spool_uses_its_own_temperatures_for_both():
    rep = report(vt_tray={"id": "254", "tray_type": "PETG", "nozzle_temp_min": "220",
                          "nozzle_temp_max": "260"}, ams_extra={"tray_now": "255"})
    name, payload = ams.load_request(rep, None, True)
    assert name == "external spool"
    assert cmd(payload) == {"command": "ams_change_filament", "curr_temp": 240, "tar_temp": 240,
                            "ams_id": 255, "target": 255, "slot_id": 0}


def test_current_tray_from_older_and_newer_reports():
    # ExtderSystemParser::ParseV1_0: tray_now 255 = nothing, 254 = external spool,
    # 0x80..0x87 = that AMS HT, else ams_id = tray_now >> 2, slot_id = tray_now & 0x3
    two = [{"id": "0", "tray": [tray(0)]}, {"id": "1", "tray": [tray(0), tray(1), tray(2)]},
           {"id": "128", "tray": [tray(0)]}]
    now = lambda v: ams.current_tray(report(units=two, ams_extra={"tray_now": v}))
    assert now("255") is None and now("") is None
    assert now("254") == {"ams_id": 255, "slot_id": 0, "external": True}
    assert now("6") == {"ams_id": 1, "slot_id": 2, "external": False}
    assert now("128") == {"ams_id": 128, "slot_id": 0, "external": False}
    assert now("3") is None  # no such tray in the report
    # ParseV2_0: m_snow.slot_id = get_flag_bits(snow, 0, 8); m_snow.ams_id = get_flag_bits(snow, 8, 8)
    assert ams.current_tray(new_report(snow=0x0001)) == {"ams_id": 0, "slot_id": 1, "external": False}
    assert ams.current_tray(new_report(snow=0xFF00)) == {"ams_id": 255, "slot_id": 0, "external": True}
    assert ams.current_tray(new_report(snow=0xFFFF)) is None


def test_unload_takes_the_tray_that_feeds_the_nozzle():
    name, payload = ams.unload_request(new_report(snow=0x0001))
    assert name == "AMS 1 slot 2" and cmd(payload)["ams_id"] == 0
    name, payload = ams.unload_request(report(ams_extra={"tray_now": "254"}))
    assert name == "external spool" and cmd(payload)["ams_id"] == 255
    with pytest.raises(RuntimeError, match="no filament loaded"):
        ams.unload_request(new_report(snow=0xFFFF))


@pytest.mark.parametrize("state", ["RUNNING", "PAUSE", "PREPARE", "SLICING"])
def test_load_and_unload_refuse_during_a_print(state):
    # update_ams_control_state: if (obj->is_in_printing() && !obj->can_resume())
    #   "The printer is busy with another print job."  (PAUSE refuses here too)
    rep = new_report(snow=0x0001, state=state)
    with pytest.raises(RuntimeError, match="busy with a print job"):
        ams.load_request(rep, 0, False)
    with pytest.raises(RuntimeError, match="busy with a print job"):
        ams.unload_request(rep)


def test_refused_while_the_extruder_is_changing_filament():
    # newer: m_current_busy_for_loading = get_flag_bits(state, 19)
    with pytest.raises(RuntimeError, match="changing filament"):
        ams.load_request(new_report(state_bits=0x1 | 1 << 19), 0, False)
    # older: ams_status_main == AMS_STATUS_MAIN_FILAMENT_CHANGE (0x01), main = (status & 0xFF00) >> 8
    with pytest.raises(RuntimeError, match="changing filament"):
        ams.unload_request(report(ams_status=0x0103, ams_extra={"tray_now": "0"}))
    assert ams.change_refusal(report(ams_status=0x0003)) is None


def test_load_refuses_a_loaded_or_empty_tray_and_several_extruders():
    # "Current slot has already been loaded." / "The selected slot is empty."
    with pytest.raises(RuntimeError, match="already loaded"):
        ams.load_request(new_report(snow=0x0001), 1, False)
    with pytest.raises(RuntimeError, match="already loaded"):
        ams.load_request(new_report(snow=0xFF00, vt_tray={"id": "254"}), None, True)
    # is_exists = tray_exist_bits & (1 << (ams_id * 4 + tray_id)); "1" = only slot 1 holds a spool
    with pytest.raises(RuntimeError, match="is empty"):
        ams.load_request(new_report(ams_extra={"tray_exist_bits": "1"}), 1, False)
    assert ams.load_request(new_report(ams_extra={"tray_exist_bits": "3"}), 1, False)
    with pytest.raises(ValueError, match="no AMS slot 9"):
        ams.load_request(new_report(), 9, False)
    # m_total_extder_count = get_flag_bits(state, 0, 4)
    with pytest.raises(RuntimeError, match="more than one extruder"):
        ams.load_request(new_report(state_bits=0x2), 0, False)


def test_load_filament_tool_needs_confirmation_and_sends_the_payload(monkeypatch):
    pr = use(monkeypatch, FakePrinter(new_report()))
    with pytest.raises(ToolError, match="user_confirmed"):
        server.load_filament(slot=1)
    assert pr.sent == []
    out = server.load_filament(slot=1, user_confirmed=True)
    assert out["loading"] == "AMS 1 slot 2" and out["state"] == "IDLE"
    assert [cmd(p) for p in pr.sent] == [{
        "command": "ams_change_filament", "curr_temp": -1, "tar_temp": -1,
        "ams_id": 0, "target": 1, "slot_id": 1}]


def test_unload_filament_tool_needs_confirmation_and_sends_the_payload(monkeypatch):
    pr = use(monkeypatch, FakePrinter(new_report(snow=0x0000)))
    with pytest.raises(ToolError, match="user_confirmed"):
        server.unload_filament()
    assert pr.sent == []
    assert server.unload_filament(user_confirmed=True)["unloading"] == "AMS 1 slot 1"
    assert cmd(pr.sent[0]) == {"command": "ams_change_filament", "curr_temp": 210,
                               "tar_temp": 210, "ams_id": 0, "target": 255, "slot_id": 255}


def test_tools_send_nothing_to_a_busy_printer(monkeypatch):
    pr = use(monkeypatch, FakePrinter(new_report(snow=0x0000, state="RUNNING")))
    for call in (lambda: server.load_filament(slot=1, user_confirmed=True),
                 lambda: server.unload_filament(user_confirmed=True)):
        with pytest.raises(ToolError, match="busy"):
            call()
    assert pr.sent == []


def test_a_refusal_echoed_by_the_printer_is_raised():
    fail = lambda p: {"print": {"command": "ams_change_filament", "result": "fail", "reason": "nope"}}
    with pytest.raises(RuntimeError, match="refused ams_change_filament: fail nope"):
        FakePrinter(new_report(), echo=fail).load_filament(0)


def test_load_and_unload_are_marked_destructive_like_start_print():
    tools = {t.name: t for t in server.mcp._tool_manager.list_tools()}
    for name in ("load_filament", "unload_filament"):
        assert tools[name].annotations == tools["start_print"].annotations == server.DANGER


def test_cli_load_and_unload_need_yes():
    class Args:
        cmd, slot, external, yes = "load", 1, False, False
    pr = FakePrinter(new_report(snow=0x0000))
    assert "--yes" in bambu._change(pr, Args)["error"] and pr.sent == []
    Args.yes = True
    assert bambu._change(pr, Args)["loading"] == "AMS 1 slot 2"
    Args.cmd = "unload"
    assert bambu._change(pr, Args)["unloading"] == "AMS 1 slot 1"
    assert [p["print"]["slot_id"] for p in pr.sent] == [1, 255]


# ---- 4. AMS settings ----

def test_settings_from_a_newer_report():
    # MachineObject::parse_new_info:
    #   SetDetectOnInsertEnabled(get_flag_bits(cfg, 0)); SetDetectOnPowerupEnabled(get_flag_bits(cfg, 1));
    #   SetDetectRemainEnabled(get_flag_bits(cfg, 17));  SetAutoRefillEnabled(get_flag_bits(cfg, 18));
    # get_flag_bits(std::string, ...) reads the string as hex.
    cfg = f"{1 << 0 | 1 << 17:X}"
    assert ams.settings(new_report(cfg=cfg)) == {
        "read_on_insert": True, "read_on_power_up": False, "remaining_estimate": True,
        "auto_refill": False, "air_print_detect": None}
    # parse_home_flag: ams_air_print_status = ((flag >> 28) & 0x1) != 0;
    assert ams.settings(new_report(cfg=cfg, home_flag=1 << 28))["air_print_detect"] is True


def test_settings_from_an_older_report():
    # DevFilaSystemParser: ams.insert_flag, ams.power_on_flag, ams.calibrate_remain_flag;
    # parse_home_flag: SetDetectRemainEnabled((flag >> 7) & 1); SetAutoRefillEnabled((flag >> 10) & 1)
    rep = report(home_flag=1 << 10 | 1 << 7,
                 ams_extra={"insert_flag": True, "power_on_flag": False})
    assert ams.settings(rep) == {"read_on_insert": True, "read_on_power_up": False,
                                 "remaining_estimate": True, "auto_refill": True,
                                 "air_print_detect": False}
    rep["print"]["ams"]["calibrate_remain_flag"] = False  # parsed after home_flag, so it wins
    assert ams.settings(rep)["remaining_estimate"] is False


def test_settings_the_report_does_not_show_are_none():
    assert ams.settings(report()) == dict.fromkeys(ams.SETTINGS)
    assert ams.settings(new_report(cfg=""))["read_on_insert"] is None


def test_user_setting_payload_always_carries_all_three():
    # MachineObject::command_ams_user_settings(bool start_read_opt, bool tray_read_opt, bool remain_flag):
    #   j["print"]["command"] = "ams_user_setting";  j["print"]["ams_id"] = -1; // all ams
    #   j["print"]["startup_read_option"]   = start_read_opt;
    #   j["print"]["tray_read_option"]      = tray_read_opt;
    #   j["print"]["calibrate_remain_flag"] = remain_flag;
    now = {"read_on_insert": True, "read_on_power_up": False, "remaining_estimate": True,
           "auto_refill": False, "air_print_detect": None}
    assert [cmd(p) for p in ams.settings_requests(now, read_on_power_up=True)] == [{
        "command": "ams_user_setting", "ams_id": -1, "startup_read_option": True,
        "tray_read_option": True, "calibrate_remain_flag": True}]
    assert ams.settings_requests(now) == []


def test_auto_refill_and_air_print_are_print_options():
    # command_ams_switch_filament:  j["print"]["command"] = "print_option";
    #                               j["print"]["auto_switch_filament"] = switch_filament;
    # command_ams_air_print_detect: j["print"]["air_print_detect"] = air_print_detect;
    now = dict.fromkeys(ams.SETTINGS, False)
    assert [cmd(p) for p in ams.settings_requests(now, auto_refill=True, air_print_detect=True)] == [
        {"command": "print_option", "auto_switch_filament": True},
        {"command": "print_option", "air_print_detect": True}]


def test_an_unreported_setting_is_not_changed():
    now = {"read_on_insert": True, "read_on_power_up": None, "remaining_estimate": True,
           "auto_refill": None, "air_print_detect": None}
    with pytest.raises(RuntimeError, match="auto_refill"):
        ams.settings_requests(now, auto_refill=True)
    with pytest.raises(RuntimeError, match="read_on_power_up"):  # the command needs all three
        ams.settings_requests(now, read_on_insert=False)
    with pytest.raises(ValueError, match="unknown AMS setting"):
        ams.settings_requests(now, humidity=True)


def test_ams_settings_tool_reads_and_changes(monkeypatch):
    monkeypatch.setattr(bambu.time, "sleep", lambda s: None)
    pr = use(monkeypatch, FakePrinter(new_report(cfg="1")))
    assert server.ams_settings()["settings"]["read_on_insert"] is True and pr.sent == []

    def sent(payload, wait_for=None, timeout=15):  # the printer takes the change
        if "pushing" in payload:
            return pr.rep
        pr.sent.append(payload)
        pr.rep = new_report(cfg="0")
    pr.request = sent
    out = server.ams_settings(read_on_insert=False)
    assert out["changed"] == {"read_on_insert": False} and "not_applied" not in out
    assert cmd(pr.sent[0]) == {"command": "ams_user_setting", "ams_id": -1,
                               "startup_read_option": False, "tray_read_option": False,
                               "calibrate_remain_flag": False}
    assert server.ams_settings(auto_refill=True)["not_applied"] == ["auto_refill"]


# ---- 5. pressure-advance (K) profiles ----

def test_k_profile_list_request():
    # command_get_pa_calibration_tab, called from StatusPanel::update_ams with
    # use_extruder_id = false, use_nozzle_volume_type = false and the default filament_id "":
    #   j["print"]["command"] = "extrusion_cali_get";  j["print"]["filament_id"] = calib_info.filament_id;
    #   j["print"]["nozzle_diameter"] = to_string_nozzle_diameter(calib_info.nozzle_diameter);
    assert cmd(ams.k_profiles_request("0.4")) == {
        "command": "extrusion_cali_get", "filament_id": "", "nozzle_diameter": "0.4"}
    assert ams.nozzle_text(0.6) == "0.6" and ams.nozzle_text(0.5) == "0" and ams.nozzle_text(None) == "0"


def test_k_profile_select_payload():
    # commnad_select_pa_calibration: tray_id, ams_id, slot_id, cali_idx, filament_id, nozzle_diameter
    # AMSMaterialsSetting::on_select_ok: int cali_tray_id = ams_id * 4 + slot_id;
    assert cmd(ams.k_select(new_report(), 1, 2, 3, "GFA00", "0.4")) == {
        "command": "extrusion_cali_sel", "tray_id": 6, "ams_id": 1, "slot_id": 2, "cali_idx": 3,
        "filament_id": "GFA00", "nozzle_diameter": "0.4"}
    # external spool: auto vt_tray = ams_id; if (!obj->is_enable_np) vt_tray = VIRTUAL_TRAY_DEPUTY_ID;
    #                 select_index_info.slot_id = 0;
    assert cmd(ams.k_select(new_report(), 255, 0, -1, "GFL99", 0.4))["tray_id"] == 255
    assert cmd(ams.k_select(report(), 255, 0, -1, "GFL99", 0.4))["tray_id"] == 254


def test_k_profile_tool_lists_then_selects(monkeypatch):
    listed = lambda p: {"print": {"command": "extrusion_cali_get", "filaments": [
        {"filament_id": PLA_BASIC, "name": "PLA tuned", "cali_idx": 4, "k_value": "0.021", "n_coef": "1.4"},
        {"filament_id": "GFG02", "name": "PETG", "cali_idx": 5, "k_value": 0.04, "n_coef": 1.4}]}}
    rep = new_report(cali_version=1)
    rep["print"]["ams"]["ams"][0]["tray"][1].update(cali_idx=-1, k=0.02)
    pr = use(monkeypatch, FakePrinter(rep, echo=listed))
    out = server.ams_k_profile(slot=1)
    assert out["current"] == {"cali_idx": -1, "k": 0.02}
    assert out["profiles"] == [{"cali_idx": 4, "name": "PLA tuned", "filament_id": PLA_BASIC, "k": 0.021}]
    with pytest.raises(ToolError, match="no K profile 5"):
        server.ams_k_profile(slot=1, cali_idx=5)
    server.ams_k_profile(slot=1, cali_idx=4)
    assert cmd(pr.sent[-1]) == {"command": "extrusion_cali_sel", "tray_id": 1, "ams_id": 0,
                                "slot_id": 1, "cali_idx": 4, "filament_id": PLA_BASIC,
                                "nozzle_diameter": "0.4"}


def test_k_profile_tool_refuses_old_firmware_and_a_busy_printer(monkeypatch):
    use(monkeypatch, FakePrinter(new_report()))  # no cali_version: Orca reads that as -1
    with pytest.raises(ToolError, match="no pressure-advance profile list"):
        server.ams_k_profile(slot=0)
    pr = use(monkeypatch, FakePrinter(new_report(cali_version=1, state="RUNNING"),
                                      echo=lambda p: {"print": {"command": "extrusion_cali_get", "filaments": []}}))
    with pytest.raises(ToolError, match="busy"):
        server.ams_k_profile(slot=0, cali_idx=-1)
    assert all(p["print"]["command"] != "extrusion_cali_sel" for p in pr.sent)


# ---- 2. remaining filament against the job ----

def sliced(grams=(30.0,), kinds=None) -> Path:
    kinds = kinds or ["PLA"] * len(grams)
    rows = "".join(f'<filament id="{i}" type="{k}" color="#FF0000" used_m="1" used_g="{g}"/>'
                   for i, (g, k) in enumerate(zip(grams, kinds), 1))
    info = ('<?xml version="1.0" encoding="UTF-8"?><config><plate>\n'
            f'<metadata key="index" value="1"/>{rows}</plate></config>')
    path = Path(tempfile.mkdtemp()) / "part.gcode.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/slice_info.config", info)
        z.writestr("Metadata/project_settings.config",
                   json.dumps({"filament_settings_id": [""] * len(grams)}))
    return path


def short(plan):
    return [w for w in plan["warnings"] if "won't finish" in w]


def test_warns_when_the_spool_holds_less_than_the_plate_needs():
    # DevFilaSystemParser: curr_tray->remain = tray["remain"] (percent, -1 unknown);
    #                      curr_tray->weight = tray["tray_weight"] (grams, a string)
    rep = report([tray(0, remain=20, tray_weight="1000")])
    assert short(ams.plan(sliced((150.0,)), rep)) == []  # 200 g left
    warn = short(ams.plan(sliced((250.0,)), rep))
    assert len(warn) == 1
    assert "AMS 1 slot 1 has about 200 g left (20% of a 1000 g spool)" in warn[0]
    assert "needs 250 g" in warn[0]


def test_two_filaments_on_one_spool_are_added_up():
    rep = report([tray(0, remain=50, tray_weight="1000")])
    plan = ams.plan(sliced((300.0, 300.0)), rep)
    assert len(short(plan)) == 1 and "needs 600 g" in short(plan)[0]


def test_says_nothing_without_the_data():
    for t in (tray(0), tray(0, remain=20), tray(0, remain=-1, tray_weight="1000"),
              tray(0, remain=20, tray_weight="0"), tray(0, remain=20, tray_weight="")):
        assert short(ams.plan(sliced((900.0,)), report([t]))) == [], t


def test_the_under_ten_percent_warning_stays():
    plan = ams.plan(sliced((1.0,)), report([tray(0, remain=5, tray_weight="1000")]))
    assert plan["warnings"] == ["AMS 1 slot 1 is at 5%"]


# ---- 1. slice with what is loaded ----

def loaded(rep):
    return server._loaded(rep)


def test_loaded_trays_are_named_and_the_current_one_found():
    out = loaded(new_report(snow=0x0001))
    assert [t["tray"] for t in out["trays"]] == ["AMS 1 slot 1", "AMS 1 slot 2"]
    assert out["current"] == 1
    ext = loaded(new_report(snow=0xFF00, vt_tray={"id": "254", "tray_type": "PLA"}))
    assert ext["trays"][-1]["tray"] == "external spool" and ext["current"] == 254
    assert loaded(new_report())["current"] is None


def test_tray_maps_to_the_profile_for_this_machine():
    needs_orca()
    t = loaded(report([tray(0)]))["trays"][0]
    profile, why, others = choices.tray_filament(t, P2S)
    assert (profile, why) == ("Bambu PLA Basic @BBL P2S", None)
    assert orca.filament_id(profile) == t["filament_id"]
    assert all(orca.compatible("filament", n, P2S) for n in others)
    assert choices.tray_filament(t, A1_MINI)[0] == "Bambu PLA Basic @BBL A1M"


def test_unknown_unset_and_incompatible_filaments_are_skipped_with_the_reason(monkeypatch):
    needs_orca()
    t = lambda **kw: loaded(report([tray(0, **kw)]))["trays"][0]
    assert choices.tray_filament(t(idx="ZZZ99"), P2S) == (
        None, "no filament profile here for AMS 1 slot 1's PLA (ZZZ99)", [])
    profile, why, _ = choices.tray_filament(t(idx=""), P2S)
    assert profile is None and "no filament set" in why
    monkeypatch.setattr(orca, "compatible", lambda kind, name, machine: False)
    profile, why, _ = choices.tray_filament(t(), P2S)
    assert profile is None and f"no profile compatible with {P2S!r}" in why


def printer(rep, machine=P2S):
    return {"name": "Left P2S", "machine": machine, "skipped": None, **loaded(rep)}


def test_slice_uses_the_tray_that_feeds_the_nozzle():
    needs_orca()
    rep = new_report(snow=0x0001, trays=[tray(0, "PETG", "00FF00FF", "GFG02"), tray(1)])
    used = choices.resolve_slice(cfg={}, printer=printer(rep))
    f = used["filaments"]
    assert (f["value"], f["source"], f["printer"]) == (["Bambu PLA Basic @BBL P2S"], "printer", "Left P2S")
    assert (f["tray"], f["tray_index"]) == ("AMS 1 slot 2", 1)
    assert f["picked_because"] == "it feeds the nozzle now"
    assert f["other_trays"] == ["AMS 1 slot 1: PETG #00FF00"]
    assert used["filament_colors"] == {"value": ["#FF0000"], "source": "printer"}


def test_slice_uses_the_first_loaded_tray_when_none_is_in_use():
    needs_orca()
    used = choices.resolve_slice(cfg={}, printer=printer(new_report()))
    f = used["filaments"]
    assert (f["tray"], f["source"]) == ("AMS 1 slot 1", "printer")
    assert "first loaded tray" in f["picked_because"]


def test_a_tray_without_a_profile_falls_through_with_the_reason():
    needs_orca()
    rep = new_report(trays=[tray(0, idx="ZZZ99")])
    f = choices.resolve_slice(cfg={}, printer=printer(rep))["filaments"]
    assert f["source"] == "default" and f["value"] == ["Bambu PLA Basic @BBL P2S"]
    assert f["printer_skipped"] == "Left P2S: no filament profile here for AMS 1 slot 1's PLA (ZZZ99)"
    empty = choices.resolve_slice(cfg={}, printer=printer(new_report(trays=[])))
    assert empty["filaments"]["printer_skipped"] == "Left P2S: no filament is loaded"
    assert "filament_colors" not in empty


def test_the_callers_filaments_win_and_nothing_changes_without_a_printer():
    needs_orca()
    rep = new_report(snow=0x0001)
    given = choices.resolve_slice(filament_names=["Bambu PETG HF @BBL P2S 0.4 nozzle"], cfg={},
                                  printer=printer(rep))
    assert given["filaments"] == {"value": ["Bambu PETG HF @BBL P2S 0.4 nozzle"], "source": "caller"}
    assert "filament_colors" not in given
    plain = choices.resolve_slice(cfg={})
    assert plain["filaments"] == {"value": ["Bambu PLA Basic @BBL P2S"], "source": "default"}
    assert set(plain) == {"machine", "nozzle", "process", "filaments", "bed_type"}
    # a printer read for its machine only (no trays) keeps the old behaviour too
    only_machine = {"name": "Left P2S", "machine": P2S, "skipped": None}
    assert choices.resolve_slice(cfg={}, printer=only_machine)["filaments"] == plain["filaments"]


def test_the_server_reads_the_trays_only_when_filaments_are_left_out(monkeypatch):
    needs_orca()
    pr = use(monkeypatch, FakePrinter(new_report(snow=0x0001)))
    monkeypatch.setattr(server, "_printer_name", lambda serial: "Left P2S")
    monkeypatch.setattr(server, "_machine_model", lambda serial: "Bambu Lab P2S")
    assert set(server._printer_machine("Left P2S")) == {"name", "machine", "skipped"}
    with_trays = server._printer_machine("Left P2S", trays=True)
    assert with_trays["machine"] == P2S and with_trays["current"] == 1
    assert len(with_trays["trays"]) == 2 and pr.sent == []


def test_an_unreachable_printer_still_slices(monkeypatch):
    needs_orca()

    class Offline(FakePrinter):
        def request(self, payload, wait_for=None, timeout=15):
            raise TimeoutError("no matching report in 15s")
    use(monkeypatch, Offline({}))
    monkeypatch.setattr(server, "_printer_name", lambda serial: "Left P2S")
    found = server._printer_machine("Left P2S", trays=True)
    f = choices.resolve_slice(cfg={}, printer=found)["filaments"]
    assert f["source"] == "default" and "could not read the printer" in f["printer_skipped"]


# ---- set_ams_filament takes Orca's filament library ----

def test_set_ams_filament_resolves_a_library_profile():
    needs_orca()
    names = orca.library_filaments("Overture")
    if not names:
        pytest.skip("this OrcaSlicer has no filament library")
    system = next((n for n in names if n.endswith("@System")), names[0])
    preset = server._filament_preset(system, "Bambu Lab P2S", 0.4)
    assert preset["profile"] == system and preset["custom"] is False
    assert preset["type"] and preset["temp_max"] > preset["temp_min"] > 0
    stem = system.removesuffix(" @System")
    assert server._filament_preset(stem, "Bambu Lab P2S", 0.4)["profile"].startswith(stem)
