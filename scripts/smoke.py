"""End-to-end check that needs no printer: Orca found, data synced, a real slice,
settings lookup and AMS matching. Run: uv run python scripts/smoke.py"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentslicer.bridge import ams  # noqa: E402
from agentslicer.render import gcode as rgcode, preview as rpreview  # noqa: E402
from agentslicer.slicer import layout, orca, settings, sync  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

print("orca:", sync.orca_binary(), sync.installed_version())
print("profiles:", sync.profiles_dir())
print("catalogue:", sync.catalog_file())
assert orca.list_profiles("machine", "P2S"), "no P2S machine profiles"

with tempfile.TemporaryDirectory() as tmp:
    r = orca.slice_models([ROOT / "test/cube20.stl"], Path(tmp), "Bambu Lab P2S 0.4 nozzle",
                          "0.20mm Standard @BBL P2S", ["Bambu PLA Basic @BBL P2S"], "supertack",
                          {"wall_loops": "3", "sparse_infill_density": "20%"})
    print("slice:", r["print_time"], r["weight_g"], "g")
    assert r["weight_g"] > 0, r
    report = {"print": {"ams": {"ams": [{"id": "0", "tray": [
        {"id": "0", "tray_type": "PLA", "tray_color": "F2754EFF", "tray_info_idx": "GFA00"}]}]}}}
    p = ams.plan(Path(r["file"]), report)
    print("ams:", p["ams_mapping"], p["warnings"])
    assert p["ok"] and p["ams_mapping"] == [0], p

    # Setting a slot: Orca's ams_filament_setting payload; P2S reports the external spool as vir_slot
    vir = {"print": {"vir_slot": [{"id": "255", "tray_type": "TPU", "tag_uid": "0000000000000000"}]}}
    assert ams.find_tray(vir, None, True)[2]["tray_type"] == "TPU"
    assert [t["type"] for t in ams.printer_trays(vir)] == ["TPU"]
    pay = ams.filament_setting(0, 3, {"bambu_id": "GFG99", "setting_id": "GFSG99", "type": "PETG",
                                      "temp_min": 220, "temp_max": 270}, ams.tray_color("#161616"))["print"]
    assert (pay["tray_id"], pay["tray_color"], pay["tray_info_idx"]) == (3, "161616FF", "GFG99"), pay
    assert ams.filament_setting(255, 0, None, "")["print"]["tray_id"] == 254
    assert ams.is_rfid({"tag_uid": "A1B2"}) and not ams.is_rfid({"tag_uid": "0000"})

    # Orca's own support check: a 15 mm cantilever with support off must warn
    t = orca.slice_models([ROOT / "test/cantilever_t.stl"], Path(tmp), "Bambu Lab P2S 0.4 nozzle",
                          "0.20mm Standard @BBL P2S", ["Bambu PLA Basic @BBL P2S"], "supertack")
    print("support warning:", t.get("orca_warnings"))
    assert any("support generation" in w for w in t.get("orca_warnings", [])), t
    assert not r.get("orca_warnings"), r

    # Plate layout: placed parts must land exactly where asked (Orca's arrange off)
    parts = layout.read_parts([ROOT / "test/cube20.stl", ROOT / "test/cantilever_t.stl"])
    bed = layout.bed(orca.profile_value("machine", "Bambu Lab P2S 0.4 nozzle", "printable_area"))
    want = [{"x": 40, "y": 200, "rotation": 0}, {"x": 200, "y": 60, "rotation": 90}]
    placed = layout.write_placed(parts, want, Path(tmp) / "placed")
    pl = orca.slice_models(placed, Path(tmp), "Bambu Lab P2S 0.4 nozzle",
                           "0.20mm Standard @BBL P2S", ["Bambu PLA Basic @BBL P2S"],
                           arrange=False)
    import json, zipfile
    boxes = json.loads(zipfile.ZipFile(pl["file"]).read("Metadata/plate_1.json"))["bbox_objects"]
    centres = sorted(((b["bbox"][0] + b["bbox"][2]) / 2, (b["bbox"][1] + b["bbox"][3]) / 2)
                     for b in (o for o in boxes))
    print("placed:", centres)
    assert all(abs(a - b) < 0.5 for c, w in zip(centres, [(40, 200), (200, 60)]) for a, b in zip(c, w)), centres
    assert len(layout.pack(layout.read_parts([ROOT / "test/cube20.stl"] * 121), bed)) == 121
    img = rpreview.render_plate(rgcode.load(Path(pl["file"])), Path(tmp) / "plate.png", bed, boxes)
    assert Path(img["image"]).stat().st_size > 10000, img

hits = [h["key"] for h in settings.search("stringing")]
assert "retraction_length" in hits, hits
assert settings.describe(["wall_loops"])["wall_loops"]["type"] == "int"
print("settings:", settings.overview()["total"], "ok")
print("SMOKE OK")
