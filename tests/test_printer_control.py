"""Pause, resume and HMS error texts: no printer, no network.

Run: uv run --with pytest pytest tests/test_printer_control.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentslicer import server  # noqa: E402
from agentslicer.bridge import bambu  # noqa: E402

SERIAL = "22E0000000000"

# A real row of Bambu's device_hms table (hms_en_22E.json). Its key follows Orca's
# DevHMSItem::get_long_error_code format "%02X%02X%02X00000%1X%04X": module 07 (AMS),
# module number 00, part 20, level 2 (serious), message 0001.
AMS_RUNOUT = {"attr": 0x07002000, "code": 0x00020001}
AMS_RUNOUT_CODE = "0700200000020001"
AMS_RUNOUT_TEXT = "AMS A Slot 1 filament has run out. Please insert a new filament."

TABLE = {
    "device_hms": {"ver": 1, "en": [
        {"ecode": AMS_RUNOUT_CODE, "intro": AMS_RUNOUT_TEXT},
        {"ecode": "0c0003000003000b", "intro": "Lower case key."},
        {"ecode": "0500020000030012", "intro": ""},
    ]},
    "device_error": {"ver": 1, "en": [{"ecode": "0300400C", "intro": "The task was canceled."}]},
}


class FakePrinter(bambu.Printer):
    """Records what would be published; a pushall is answered with a canned report."""

    def __init__(self, state="RUNNING", **extra):
        super().__init__("0.0.0.0", SERIAL, "code")
        self.print = {"gcode_state": state, **extra}
        self.sent = []

    def request(self, payload, wait_for=None, timeout=15):
        if "pushing" in payload:
            return {"print": self.print}
        self.sent.append(payload)
        return None


def use(monkeypatch, printer, table=TABLE):
    monkeypatch.setattr(server, "_printer", lambda name=None: printer)
    monkeypatch.setattr(server, "_hms_data", lambda model: table)
    return printer


# ---- HMS codes and texts ----

def test_long_code_is_built_as_orca_does():
    assert bambu.hms_item(AMS_RUNOUT) == {"code": AMS_RUNOUT_CODE, "level": "serious"}


def test_attr_low_byte_is_left_out_and_fields_are_zero_padded():
    item = bambu.hms_item({"attr": 0x030001FF, "code": 0x00010007})
    assert item == {"code": "0300010000010007", "level": "fatal"}


def test_levels():
    levels = [bambu.hms_item({"attr": 0, "code": n << 16})["level"] for n in range(1, 5)]
    assert levels == ["fatal", "serious", "common", "info"]


def test_level_out_of_range_is_unknown_and_written_as_zero():
    assert bambu.hms_item({"attr": 0x05000200, "code": 0x00090012}) == {
        "code": "0500020000000012", "level": "unknown"}


def test_summary_holds_built_codes_and_skips_entries_without_fields():
    s = bambu.summarize({"print": {"hms": [AMS_RUNOUT, {"attr": 1}, "junk"]}})
    assert s["errors"] == [{"code": AMS_RUNOUT_CODE, "level": "serious"}]
    assert bambu.summarize({"print": {}})["errors"] == []


def test_status_explains_each_hms_entry(monkeypatch):
    use(monkeypatch, FakePrinter(hms=[AMS_RUNOUT, {"attr": 0x0C000300, "code": 0x0003000B},
                                      {"attr": 0x05000200, "code": 0x00030012},
                                      {"attr": 0x03000100, "code": 0x00010007}],
                                 print_error=0x0300400C))
    s = server.printer_status()
    assert s["errors"] == [
        {"code": AMS_RUNOUT_CODE, "level": "serious", "text": AMS_RUNOUT_TEXT},
        {"code": "0C0003000003000B", "level": "common", "text": "Lower case key."},
        {"code": "0500020000030012", "level": "common", "text": None},  # blank in the table
        {"code": "0300010000010007", "level": "fatal", "text": None},   # not in the table
    ]
    assert s["print_error"] == "0300400C" and s["error_text"] == "The task was canceled."


def test_no_table_gives_no_text(monkeypatch):
    use(monkeypatch, FakePrinter(hms=[AMS_RUNOUT], print_error=0x0300400C), table=None)
    s = server.printer_status()
    assert s["errors"] == [{"code": AMS_RUNOUT_CODE, "level": "serious", "text": None}]
    assert s["error_text"] is None


def test_monitor_events_explain_status_and_hms_events(monkeypatch):
    class FakeMonitor:
        pr, connected = FakePrinter(), True
        hms = [bambu.hms_item(AMS_RUNOUT)]

        def since(self, seq):
            return [{"seq": 1, "event": "state", "to": "RUNNING"},
                    {"seq": 2, "event": "hms", "hms": self.hms}]

        def snapshot(self):
            return bambu.summarize({"print": {"gcode_state": "RUNNING", "hms": [AMS_RUNOUT]}})

    monitor = FakeMonitor()
    monkeypatch.setattr(server, "_monitors", {monitor.pr.serial: monitor})
    monkeypatch.setattr(server, "_monitor_of", lambda printer: ("P2S", monitor))
    monkeypatch.setattr(server, "_hms_data", lambda model: TABLE)
    out = server.monitor_events()
    assert out["status"]["errors"][0]["text"] == AMS_RUNOUT_TEXT
    assert out["events"][0] == {"seq": 1, "event": "state", "to": "RUNNING"}
    assert out["events"][1]["hms"][0]["text"] == AMS_RUNOUT_TEXT
    assert "text" not in monitor.hms[0], "the monitor's stored event must not be changed"
    assert out["last_seq"] == 2


# ---- pause and resume ----

def test_pause_payload_is_orcas():
    pr = FakePrinter("RUNNING")
    pr.pause()
    assert pr.sent == [{"print": {"sequence_id": "0", "command": "pause", "param": ""}}]


def test_resume_payload_is_orcas():
    pr = FakePrinter("PAUSE")
    pr.resume()
    assert pr.sent == [{"print": {"sequence_id": "0", "command": "resume", "param": ""}}]


def test_pause_print_sends_pause_when_running(monkeypatch):
    pr = use(monkeypatch, FakePrinter("RUNNING"))
    out = server.pause_print()
    assert [m["print"]["command"] for m in pr.sent] == ["pause"]
    assert "error" not in out
    assert "still reports RUNNING" in out["note"]  # the fake never changes state


def test_pause_print_refuses_unless_running(monkeypatch):
    for state in ("IDLE", "PAUSE", "FINISH", "FAILED", "PREPARE", None):
        pr = use(monkeypatch, FakePrinter(state))
        out = server.pause_print()
        assert out["error"].startswith("not paused"), out
        assert pr.sent == []


def test_resume_print_refuses_without_confirmation(monkeypatch):
    pr = use(monkeypatch, FakePrinter("PAUSE"))
    out = server.resume_print()
    assert "user_confirmed" in out["error"]
    assert pr.sent == []


def test_resume_print_refuses_unless_paused(monkeypatch):
    for state in ("RUNNING", "IDLE", "FINISH", "FAILED", None):
        pr = use(monkeypatch, FakePrinter(state))
        out = server.resume_print(user_confirmed=True)
        assert out["error"].startswith("not resumed"), out
        assert pr.sent == []


def test_resume_print_refuses_a_laser_job(monkeypatch):
    # Orca check_resume_condition: jobState_ (job_attr bits 4-7) above 1
    pr = use(monkeypatch, FakePrinter("PAUSE", job_attr=2 << 4))
    assert "on the printer" in server.resume_print(user_confirmed=True)["error"]
    assert pr.sent == []
    assert bambu.resume_refusal({"print": {"gcode_state": "PAUSE", "job_attr": 1 << 4}}) is None


def test_resume_print_sends_resume_when_paused_and_confirmed(monkeypatch):
    pr = use(monkeypatch, FakePrinter("PAUSE"))
    out = server.resume_print(user_confirmed=True)
    assert [m["print"]["command"] for m in pr.sent] == ["resume"]
    assert "error" not in out and out["state"] == "PAUSE"


def test_no_note_once_the_printer_reports_the_new_state(monkeypatch):
    pr = use(monkeypatch, FakePrinter("RUNNING"))
    real = pr.request

    def request(payload, wait_for=None, timeout=15):
        if "pushing" not in payload:
            pr.print["gcode_state"] = "PAUSE"
        return real(payload, wait_for, timeout)

    pr.request = request
    out = server.pause_print()
    assert out["state"] == "PAUSE" and "note" not in out


def test_cli_pause_and_resume_follow_the_same_rules():
    assert bambu._pause(FakePrinter("IDLE"))["error"].startswith("not paused")
    pr = FakePrinter("PAUSE")
    assert "--yes" in bambu._resume(pr, yes=False)["error"] and pr.sent == []
    assert bambu._resume(FakePrinter("RUNNING"), yes=True)["error"].startswith("not resumed")
    bambu._resume(pr, yes=True)
    assert [m["print"]["command"] for m in pr.sent] == ["resume"]
