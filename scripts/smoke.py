"""End-to-end check that needs no printer: Orca found, data synced, a real slice,
settings lookup and AMS matching. Run: uv run python scripts/smoke.py"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentslicer.bridge import ams  # noqa: E402
from agentslicer.slicer import orca, settings, sync  # noqa: E402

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

    # Orca's own support check: a 15 mm cantilever with support off must warn
    t = orca.slice_models([ROOT / "test/cantilever_t.stl"], Path(tmp), "Bambu Lab P2S 0.4 nozzle",
                          "0.20mm Standard @BBL P2S", ["Bambu PLA Basic @BBL P2S"], "supertack")
    print("support warning:", t.get("orca_warnings"))
    assert any("support generation" in w for w in t.get("orca_warnings", [])), t
    assert not r.get("orca_warnings"), r

hits = [h["key"] for h in settings.search("stringing")]
assert "retraction_length" in hits, hits
assert settings.describe(["wall_loops"])["wall_loops"]["type"] == "int"
print("settings:", settings.overview()["total"], "ok")
print("SMOKE OK")
