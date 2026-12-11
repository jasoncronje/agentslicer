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

    # External spool: Orca sends one entry per filament preset, -1 in ams_mapping and
    # ams_id 255 / slot_id 0 in ams_mapping2. Empty lists make the P2S pause at
    # "Changing filament" with 07FF8012 (failed to get AMS mapping table).
    from agentslicer.bridge import guards
    ext = guards.choose_ams(Path(r["file"]), report, external_spool=True)
    assert ext == {"use_ams": False, "ams_mapping": [-1],
                   "ams_mapping2": [{"ams_id": 255, "slot_id": 0}], "plan": None}, ext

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

    # Per-part transforms and filaments: the plate goes to Orca as one 3MF
    cubes = layout.read_parts([ROOT / "test/cube20.stl"] * 2)
    want = layout.specs(cubes, [{"x": 60, "y": 60, "scale": [1, 2, 0.5]},
                                {"x": 180, "y": 180, "rotate_x": 90, "filament": 2}], None, 2)
    plate = layout.write_placed_3mf(layout.shaped(cubes, want), want, Path(tmp) / "placed3mf" / "cubes.3mf")
    two = orca.slice_models([plate], Path(tmp), "Bambu Lab P2S 0.4 nozzle", "0.20mm Standard @BBL P2S",
                            ["Bambu PLA Basic @BBL P2S"] * 2, arrange=False,
                            overrides={"filament_colour": "#FF0000;#0000FF"})
    cube_boxes = sorted([round(v) for v in b["bbox"]] for b in json.loads(zipfile.ZipFile(
        two["file"]).read("Metadata/plate_1.json"))["bbox_objects"] if b["name"] != "wipe_tower")
    print("placed 3mf:", cube_boxes, [f["used_g"] for f in two["filaments"]])
    assert cube_boxes == [[50, 40, 70, 80], [170, 170, 190, 190]], cube_boxes
    grams = [f["used_g"] for f in two["filaments"]]
    assert len(grams) == 2 and all(g > 0 for g in grams), two["filaments"]
    img = rpreview.render_plate(rgcode.load(Path(pl["file"])), Path(tmp) / "plate.png", bed, boxes)
    assert Path(img["image"]).stat().st_size > 10000, img

# The user's own presets, as Orca loads them, from a throwaway Orca data dir
import json  # noqa: E402
from agentslicer.bridge import orca_printers  # noqa: E402
real_system = next((d / "system" for d in orca_printers.data_dirs() if (d / "system").is_dir()), None)
with tempfile.TemporaryDirectory() as tmp:
    data = Path(tmp)
    (data / "OrcaSlicer.conf").write_text(json.dumps({"app": {"preset_folder": "u1"}}))
    fil = data / "user" / "u1" / "filament"
    (fil / "base").mkdir(parents=True)
    (fil / "Test PLA @Bambu Lab P2S 0.4 nozzle.json").write_text(json.dumps({
        "name": "Test PLA @Bambu Lab P2S 0.4 nozzle", "from": "User", "inherits": "Generic PLA @BBL P2S",
        "filament_id": "Pdeadbee", "nozzle_temperature": ["211"], "version": "2.5.0.0",
        "filament_settings_id": ["Test PLA @Bambu Lab P2S 0.4 nozzle"],
        "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]}))
    (fil / "base" / "Root PLA.json").write_text(json.dumps({
        "name": "Root PLA", "from": "User", "inherits": "", "filament_id": "Proot001",
        "filament_type": ["PLA"]}))
    (fil / "base" / "Root PLA.info").write_text("setting_id = abc-123\nbase_id = null\n")
    real_conf, orca._USER_CACHE = orca_printers.config_path, {}
    orca_printers.config_path = lambda: data / "OrcaSlicer.conf"
    try:
        assert orca.user_custom("filament", "P2S") == ["Test PLA @Bambu Lab P2S 0.4 nozzle"], orca.user_custom("filament", "P2S")
        assert "Root PLA" in orca.list_profiles("filament", "Root")
        # Orca: a user preset that inherits takes its parent's filament id; a root keeps its own
        assert orca.filament_id("Test PLA @Bambu Lab P2S 0.4 nozzle") == orca.filament_id("Generic PLA @BBL P2S")
        assert orca.filament_id("Root PLA") == "Proot001"
        assert orca.system_base("filament", "Test PLA @Bambu Lab P2S 0.4 nozzle") == "Generic PLA @BBL P2S"
        assert orca.system_base("filament", "Root PLA") is None
        assert orca.user_setting_id("filament", "Root PLA") == "abc-123"
        assert orca.profile_value("filament", "Test PLA @Bambu Lab P2S 0.4 nozzle", "nozzle_temperature") == ["211"]
        assert orca.profile_value("filament", "Test PLA @Bambu Lab P2S 0.4 nozzle", "filament_type") == ["PLA"]
        if real_system:  # the CLI resolves a user preset against <datadir>/system
            (data / "system").symlink_to(real_system, target_is_directory=True)
            u = orca.slice_models([ROOT / "test/cube20.stl"], data / "out", "Bambu Lab P2S 0.4 nozzle",
                                  "0.20mm Standard @BBL P2S", ["Test PLA @Bambu Lab P2S 0.4 nozzle"])
            cfg = json.loads(zipfile.ZipFile(u["file"]).read("Metadata/project_settings.config"))
            assert cfg["nozzle_temperature"][0] == "211", cfg["nozzle_temperature"]
            print("user preset slice:", cfg["filament_settings_id"], cfg["nozzle_temperature"][0])
        else:
            print("user preset slice: skipped (no Orca data dir with system profiles)")
    finally:
        orca_printers.config_path, orca._USER_CACHE = real_conf, {}

hits = [h["key"] for h in settings.search("stringing")]
assert "retraction_length" in hits, hits
assert settings.describe(["wall_loops"])["wall_loops"]["type"] == "int"
print("settings:", settings.overview()["total"], "ok")
print("SMOKE OK")
