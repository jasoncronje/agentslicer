"""Move the bed to several heights and save a camera frame at each.

MOVES THE PRINTER. Assumes it is homed (e.g. right after a print) and the
calibration plate is on the bed. Usage:
  uv run python -m agentslicer.render.capture_calib OUT_DIR [z1 z2 ...]
"""

import json
import sys
import time
from pathlib import Path

from agentslicer.server import _printer

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
zs = [float(z) for z in sys.argv[2:]] or [5, 30, 60, 100, 150]
pr = _printer()
pr.light(True)
frames, last_z = [], None
for z in zs:
    # park the toolhead at the back so it does not hide the plate
    pr.gcode(f"G90\nG1 X128 Y250 F6000\nG1 Z{z:.1f} F600\nM400")
    travel = abs(z - (last_z if last_z is not None else 150)) / 10 + 8
    time.sleep(travel)
    path = out / f"calib-z{int(z)}.jpg"
    pr.frame(path)
    frames.append({"image": str(path), "nozzle_z": z})
    print(f"z={z}: {path}", flush=True)
    last_z = z
(out / "frames.json").write_text(json.dumps(frames, indent=1), encoding="utf-8")
