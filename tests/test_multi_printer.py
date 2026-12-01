"""Several connected printers: one monitor per printer, slice(printer=...) picking the
machine profile, and list_printers(status=true).

Run: uv run --with pytest pytest tests/test_multi_printer.py
No printer and no network: Orca's printer list, Printer and Monitor are faked. The
tests that name machine profiles read Orca's profiles (no slicing) and skip without
OrcaSlicer.
"""

import pytest

from agentslicer import server
from agentslicer.bridge import orca_printers
from agentslicer.slicer import orca
from agentslicer.slicer import orca_choices as choices

A = {"name": "Left P2S", "serial": "01P00A000000001", "ip": "10.0.0.1", "model": "N7",
     "selected_in_orca": True, "has_access_code": True}
B = {"name": "Right P2S", "serial": "01P00A000000002", "ip": "10.0.0.2", "model": "N7",
     "selected_in_orca": False, "has_access_code": True}
P2S = "Bambu Lab P2S 0.4 nozzle"
P2S_06 = "Bambu Lab P2S 0.6 nozzle"
ORCA_CFG = {"presets": {"machine": P2S_06}}


def _report(nozzle="0.4", state="IDLE", job="", trays=(("PLA", "FF0000FF"),)) -> dict:
    return {"print": {"gcode_state": state, "subtask_name": job, "nozzle_diameter": nozzle,
                      "mc_percent": 40, "ams": {"ams": [{"id": "0", "tray": [
                          {"id": str(i), "tray_type": kind, "tray_color": color, "remain": 80}
                          for i, (kind, color) in enumerate(trays)]}]}}}


class FakePrinter:
    """Stands in for bridge.bambu.Printer; reports[serial] is a report or an exception."""
    reports: dict = {}
    asked: list = []

    def __init__(self, ip, serial, code):
        self.ip, self.serial, self.code = ip, serial, code

    def report(self, timeout=15):
        FakePrinter.asked.append((self.serial, timeout))
        r = FakePrinter.reports[self.serial]
        if isinstance(r, Exception):
            raise r
        return r

    def print_file(self, *a, **kw):
        pass


class FakeMonitor:
    def __init__(self, printer, out_dir, frame_every_layers=10, frame_every_s=300):
        self.pr, self.dir, self.client, self.seq = printer, out_dir, None, 0
        self.connected, self.events = True, []

    def start(self):
        self.client = object()
        self.events.append({"seq": 1, "t": "00:00:00", "event": "state", "to": self.pr.serial})
        self.seq = 1

    def stop(self):
        self.client = None

    def since(self, seq):
        return [e for e in self.events if e["seq"] > seq]

    def snapshot(self):
        return {}


@pytest.fixture(autouse=True)
def two_printers(monkeypatch, tmp_path):
    def connection(printer=None):
        found = [p for p in (A, B) if printer is None and p["selected_in_orca"]
                 or printer and printer.lower() in (p["name"].lower(), p["serial"].lower())]
        if not found:
            raise orca_printers.PrinterNotFound(f"no printer {printer!r} in OrcaSlicer")
        return found[0]["ip"], found[0]["serial"], "code"
    monkeypatch.setattr(orca_printers, "printers", lambda: [dict(A), dict(B)])
    monkeypatch.setattr(orca_printers, "connection", connection)
    monkeypatch.setattr(server, "Printer", FakePrinter)
    monkeypatch.setattr(server, "Monitor", FakeMonitor)
    monkeypatch.setattr(server, "WORK", tmp_path)
    monkeypatch.setattr(server, "_monitors", {})
    monkeypatch.setattr(server, "_hms_data", lambda model: None)
    monkeypatch.setattr(server, "_machine_model", lambda serial: "Bambu Lab P2S")
    monkeypatch.setattr(FakePrinter, "reports", {A["serial"]: _report(), B["serial"]: _report("0.6")})
    monkeypatch.setattr(FakePrinter, "asked", [])


def _needs_orca():
    try:
        orca._profile_path("machine", P2S)
        orca._profile_path("machine", P2S_06)
    except Exception as e:  # no OrcaSlicer, so no profile tree
        pytest.skip(f"OrcaSlicer profiles not available: {e}")


# ---- one monitor per printer ----

def test_each_printer_gets_its_own_monitor_and_log_folder():
    a = server.start_monitoring()  # default: the one selected in Orca
    b = server.start_monitoring(printer="Right P2S")
    assert a["started"] and a["printer"] == "Left P2S"
    assert b["started"] and b["printer"] == "Right P2S"
    assert set(server._monitors) == {A["serial"], B["serial"]}
    assert a["log_dir"] != b["log_dir"]
    assert "Left-P2S" in a["log_dir"] and "Right-P2S" in b["log_dir"]
    assert str(server.WORK / "monitor") in a["log_dir"]


def test_starting_again_reports_that_printers_monitor_only():
    first = server.start_monitoring(printer="Right P2S")
    again = server.start_monitoring(printer=B["serial"])
    assert again == {"already_running": True, "printer": "Right P2S", "last_seq": 1,
                     "log_dir": first["log_dir"]}
    assert server.start_monitoring()["started"]  # the other printer is not "already running"


def test_events_and_stop_reach_the_named_printers_monitor():
    server.start_monitoring()
    server.start_monitoring(printer="Right P2S")
    left, right = server.monitor_events(), server.monitor_events(printer="Right P2S")
    assert (left["printer"], left["events"][0]["to"]) == ("Left P2S", A["serial"])
    assert (right["printer"], right["events"][0]["to"]) == ("Right P2S", B["serial"])
    assert server.monitor_events(since_seq=1, printer="Right P2S")["events"] == []
    stopped = server.stop_monitoring(printer="Right P2S")
    assert stopped["stopped"] and stopped["watching"] == ["Left P2S"]
    assert set(server._monitors) == {A["serial"]}
    assert server.monitor_events()["printer"] == "Left P2S"


def test_events_without_a_monitor_name_the_watched_printers():
    with pytest.raises(Exception, match="No printer is being watched"):
        server.monitor_events()
    server.start_monitoring(printer="Right P2S")
    with pytest.raises(Exception, match=r"Left P2S is not being monitored.*Watching: Right P2S"):
        server.monitor_events()
    assert server.stop_monitoring() == {"running": False, "printer": "Left P2S",
                                        "watching": ["Right P2S"]}


def test_start_print_reports_the_printed_printers_monitor(monkeypatch, tmp_path):
    monkeypatch.setattr(server.guards, "preflight", lambda *a, **kw: {
        "use_ams": True, "ams_mapping": [0], "ams_mapping2": None, "plan": None, "warnings": []})
    server.start_monitoring()  # printer A is watched already
    out = server.start_print(str(tmp_path / "part.gcode.3mf"), user_confirmed=True,
                             printer="Right P2S")
    assert out["monitoring"]["started"] and out["monitoring"]["printer"] == "Right P2S"
    assert server._monitors[B["serial"]].pr.serial == B["serial"]
    again = server.start_print(str(tmp_path / "part.gcode.3mf"), user_confirmed=True)
    assert again["monitoring"]["already_running"] and again["monitoring"]["printer"] == "Left P2S"


# ---- slice(printer=...): the machine profile for the printer's model and nozzle ----

def test_machine_profile_from_model_and_nozzle():
    _needs_orca()
    assert choices.printer_machine("Bambu Lab P2S", "0.4") == (P2S, None)
    assert choices.printer_machine("Bambu Lab P2S", 0.6) == (P2S_06, None)


def test_no_machine_profile_for_an_unknown_model_or_nozzle():
    name, why = choices.printer_machine("N9", "0.4")  # a model code Orca has no name for
    assert name is None and "N9 0.4 nozzle" in why
    assert choices.printer_machine("", "0.4") == (None, "Orca has no model saved for this printer")
    assert choices.printer_machine("Bambu Lab P2S", None)[0] is None
    assert choices.printer_machine("Bambu Lab P2S", "")[0] is None


def test_printer_ranks_after_the_caller_and_before_orca():
    _needs_orca()
    found = {"name": "Left P2S", "machine": P2S, "skipped": None}
    used = choices.resolve_slice(cfg=ORCA_CFG, printer=found)
    assert used["machine"] == {"value": P2S, "source": "printer", "printer": "Left P2S"}
    assert used["nozzle"] == {"value": "0.4", "source": "printer"}
    assert choices.resolve_machine(P2S_06, ORCA_CFG, found) == {"value": P2S_06, "source": "caller"}
    assert choices.resolve_machine(None, ORCA_CFG) == {"value": P2S_06, "source": "orca"}


def test_a_skipped_printer_falls_through_and_says_so():
    _needs_orca()
    skipped = {"name": "Left P2S", "machine": None, "skipped": "could not read the printer"}
    assert choices.resolve_machine(None, ORCA_CFG, skipped) == {
        "value": P2S_06, "source": "orca",
        "printer_skipped": "Left P2S: could not read the printer"}
    out = choices.resolve_machine(None, {}, skipped)
    assert (out["value"], out["source"]) == (choices.MACHINE, "default")
    assert "printer_skipped" in out


def test_the_servers_lookup_reads_that_printers_nozzle():
    _needs_orca()
    assert server._printer_machine("Left P2S") == {"name": "Left P2S", "machine": P2S,
                                                   "skipped": None}
    assert server._printer_machine(B["serial"])["machine"] == P2S_06
    assert [serial for serial, _ in FakePrinter.asked] == [A["serial"], B["serial"]]


def test_an_unreachable_printer_is_skipped_not_raised():
    FakePrinter.reports[B["serial"]] = TimeoutError("no matching report in 15s")
    out = server._printer_machine("Right P2S")
    assert out["machine"] is None and out["name"] == "Right P2S"
    assert "TimeoutError" in out["skipped"]


def test_an_unknown_model_is_skipped_with_the_reason(monkeypatch):
    monkeypatch.setattr(server, "_machine_model", lambda serial: "N9")
    out = server._printer_machine("Left P2S")
    assert out["machine"] is None and "N9 0.4 nozzle" in out["skipped"]


def test_a_printer_orca_does_not_have_is_an_error():
    with pytest.raises(orca_printers.PrinterNotFound):
        server._printer_machine("Garage")


# ---- list_printers ----

def test_list_printers_is_config_only_by_default():
    out = server.list_printers()
    assert out == {"printers": [A, B]}
    assert FakePrinter.asked == []


def test_list_printers_status_survives_one_printer_raising():
    FakePrinter.reports[A["serial"]] = TimeoutError("no matching report in 6s")
    FakePrinter.reports[B["serial"]] = _report("0.6", "RUNNING", "benchy",
                                               (("PETG", "00FF00FF"), ("PLA", "FFFFFFFF")))
    left, right = server.list_printers(status=True)["printers"]
    assert left["name"] == "Left P2S" and left["reachable"] is False
    assert "TimeoutError" in left["error"]
    assert right["reachable"] is True and right["serial"] == B["serial"]
    assert (right["state"], right["job"], right["nozzle_diameter"]) == ("RUNNING", "benchy", "0.6")
    assert right["filaments"] == [
        {"ams": "0", "slot": "0", "type": "PETG", "color": "00FF00FF"},
        {"ams": "0", "slot": "1", "type": "PLA", "color": "FFFFFFFF"}]
    assert FakePrinter.asked == [(A["serial"], server.LIST_STATUS_TIMEOUT),
                                 (B["serial"], server.LIST_STATUS_TIMEOUT)]
