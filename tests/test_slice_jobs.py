"""Slice isolation (ROADMAP items 5 and 14): the parts that need no Orca and no printer."""

import os
import re
import time

import numpy as np

from agentslicer.bridge.bambu import job_name, same_job
from agentslicer.slicer import layout, orca


def _touch(path, age_s, now):
    path.write_bytes(b"x")
    os.utime(path, (now - age_s, now - age_s))
    return path


def test_output_names_differ_and_keep_the_stem():
    now = time.time()
    names = {orca.output_name("bracket", now) for _ in range(20)}
    assert len(names) > 1  # same model, same second: still different
    for n in names:
        assert re.fullmatch(r"bracket-\d{8}-\d{6}-[0-9a-f]{4}\.gcode\.3mf", n), n


def test_output_name_stays_short_for_the_printer_screen():
    n = orca.output_name("a very long model name " * 5)
    assert n.startswith("a very long model name")
    assert len(job_name(n)) <= 40 + len("-20261130-120000-abcd")
    assert orca.output_name("").startswith("model-")


def test_job_dirs_are_unique_and_not_created(tmp_path):
    a, b = orca.job_dir(tmp_path), orca.job_dir(tmp_path)
    assert a != b and a.parent == b.parent == tmp_path
    assert not a.exists()


def test_prune_keeps_the_newest(tmp_path):
    now = time.time()
    day = 86400
    files = [_touch(tmp_path / f"m-{i}.gcode.3mf", (i + 2) * day, now) for i in range(6)]
    other = _touch(tmp_path / "notes.txt", 30 * day, now)
    gone = orca.prune(tmp_path, 4, pattern="*.gcode.3mf", now=now)
    assert sorted(gone) == sorted(files[4:])
    assert all(f.exists() for f in files[:4]) and not any(f.exists() for f in files[4:])
    assert other.exists()  # not matched by the pattern


def test_prune_never_deletes_recent_files(tmp_path):
    now = time.time()
    recent = [_touch(tmp_path / f"new-{i}.gcode.3mf", i * 60, now) for i in range(5)]
    old = _touch(tmp_path / "old.gcode.3mf", 2 * 86400, now)
    assert orca.prune(tmp_path, 2, now=now) == [old]
    assert all(f.exists() for f in recent)


def test_prune_removes_stale_job_folders(tmp_path):
    now = time.time()
    stale, fresh = tmp_path / "stale", tmp_path / "fresh"
    for d in (stale, fresh):
        (d / "placed").mkdir(parents=True)
        (d / "orca.log").write_text("log")
    os.utime(stale, (now - 2 * 86400,) * 2)
    assert orca.prune(tmp_path, 0, now=now) == [stale]
    assert fresh.exists() and not stale.exists()
    assert orca.prune(tmp_path / "missing", 0) == []


def test_job_name_is_what_the_upload_is_called():
    name = orca.output_name("cube20")
    assert job_name(name) == name.removesuffix(".gcode.3mf")
    assert job_name("/some/dir/part.gcode.3mf") == "part"
    assert job_name("part.3mf") == "part"


def test_same_job_matches_the_printers_subtask_name():
    file = "/work/sliced/cube20-20261130-101500-a1b2.gcode.3mf"
    assert same_job(file, "cube20-20261130-101500-a1b2") is True
    assert same_job(file, "cube20-20261130-101500-a1b2.gcode.3mf") is True


def test_same_job_rejects_another_file():
    file = "/work/sliced/cube20-20261130-101500-a1b2.gcode.3mf"
    assert same_job(file, "cube20-20261130-101733-ffee") is False  # a re-slice
    assert same_job(file, "cube20") is False
    assert same_job(file, "benchy") is False


def test_same_job_is_unknown_without_a_job_name():
    assert same_job("cube20.gcode.3mf", None) is None
    assert same_job("cube20.gcode.3mf", "  ") is None


def test_write_placed_leaves_existing_stls(tmp_path):
    tri = np.array([[[0, 0, 0], [10, 0, 0], [0, 10, 0]],
                    [[0, 0, 5], [10, 0, 5], [0, 10, 5]]], dtype=float)
    earlier = tmp_path / "earlier.stl"
    earlier.write_bytes(b"someone else's part")
    paths = layout.write_placed([layout.Part("m.stl", "wedge", tri)],
                                [{"x": 50, "y": 60, "rotation": 0}], tmp_path)
    assert [p.name for p in paths] == ["wedge.stl"] and paths[0].exists()
    assert earlier.read_bytes() == b"someone else's part"


def test_same_job_accepts_a_shortened_printer_name():
    from agentslicer.bridge import bambu
    f = "bracket-20261130-171142-56e8.gcode.3mf"
    assert bambu.same_job(f, "bracket-20261130-17") is True
    assert bambu.same_job(f, "bracket") is False          # too short to identify it
    assert bambu.same_job(f, "bracket-20261201-090000-aaaa") is False


def test_newer_file_version_is_read_from_orcas_log(tmp_path):
    from agentslicer.slicer import orca
    log = tmp_path / "orca.log"
    log.write_text("cli mode, Current OrcaSlicer Version 2.5.3\n"
                   "Version Check: File Version 2.6.0.51 not supported by current cli version 2.5.3\n")
    assert orca._newer_file(log) == "2.6.0.51"
    assert orca._log_errors(log) == [
        "Version Check: File Version 2.6.0.51 not supported by current cli version 2.5.3"]
    log.write_text("cli mode, Current OrcaSlicer Version 2.5.3\n")
    assert orca._newer_file(log) is None and orca._log_errors(log) == []
    assert orca._newer_file(tmp_path / "missing.log") is None
