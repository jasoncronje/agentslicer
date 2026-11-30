"""Fit the chamber camera model from frames of the calibration plate.

Plate (test/camera_calib_plate.stl): 12 mm black squares, 0.4 mm tall, centred
at bed X/Y in {40, 128, 216} except the centre, plus an L marker.

Pipeline: marker centres read off one frame seed the pose (ring order + the L
marker fix the orientation); then every frame is searched locally around the
model's predictions and all parameters are refit.

Usage:
  uv run --extra calib python -m agentslicer.render.calibrate DIR
DIR holds frames.json ([{"image", "nozzle_z"}], from render.capture_calib) and
seed.json ({"nozzle_z", "centres": [[u, v], ...], "l": [u, v]}). Writes
render/cameras/p2s.json.
"""

from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path

import cv2
import numpy as np

from . import camera

TOP = 0.4
CENTRES = [(x, y) for x in (40, 128, 216) for y in (40, 128, 216) if (x, y) != (128, 128)]
L_CENTRE = (64.0, 40.0, TOP)  # rough centroid of the L marker


def fit(observations, cam, free=camera.PARAMS, iters=100):
    """observations: list of (world (n,3), pixels (n,2), nozzle_z)."""
    keys = list(free)
    th = np.array([cam[k] for k in keys], float)

    def residual(t):
        c = dict(cam, **dict(zip(keys, t)))
        out = []
        for w, px, z in observations:
            uv, _ = camera.project(w, c, z)
            out.append((uv - px).ravel())
        r = np.concatenate(out)
        return np.nan_to_num(r, nan=1e3)

    lam = 1e-2
    r = residual(th)
    for _ in range(iters):
        J = np.zeros((r.size, th.size))
        for k in range(th.size):
            d = np.zeros_like(th)
            d[k] = 1e-5 * max(1.0, abs(th[k]))
            J[:, k] = (residual(th + d) - r) / d[k]
        A = J.T @ J
        step = np.linalg.solve(A + lam * np.diag(np.diag(A) + 1e-9), -J.T @ r)
        r_new = residual(th + step)
        if (r_new ** 2).sum() < (r ** 2).sum():
            th, r, lam = th + step, r_new, lam / 3
            if np.linalg.norm(step) < 1e-7:
                break
        else:
            lam *= 5
    out = dict(cam, **dict(zip(keys, th.tolist())))
    rms = float(np.sqrt(np.mean(r ** 2)))
    return out, rms


def centres_world() -> np.ndarray:
    return np.array([(cx, cy, TOP) for cx, cy in CENTRES], float)


def assign_ring(pix: np.ndarray, l_px) -> tuple[np.ndarray, np.ndarray, float]:
    """Match 6-8 marker centres (pixels) to world centres using ring order + L.
    Returns (world (n,3), pixels (n,2), L error px)."""
    w = centres_world()
    ring_w = list(np.argsort(np.arctan2(w[:, 1] - 128, w[:, 0] - 128)))
    c = pix.mean(0)
    ring_p = list(np.argsort(np.arctan2(pix[:, 1] - c[1], pix[:, 0] - c[0])))
    n = len(pix)
    best = None
    for flip in (False, True):
        rp = ring_p[::-1] if flip else ring_p
        for shift in range(8):
            for missing in itertools.combinations(range(8), 8 - n):
                ws = [ring_w[(i + shift) % 8] for i in range(8) if i not in missing]
                src = w[ws][:, :2].astype(np.float32)
                dst = pix[rp].astype(np.float32)
                H, _ = cv2.findHomography(src, dst)
                if H is None:
                    continue
                proj = cv2.perspectiveTransform(src.reshape(1, -1, 2), H)[0]
                err = np.linalg.norm(proj - dst, axis=1).mean()
                lp = cv2.perspectiveTransform(np.array([[L_CENTRE[:2]]], np.float32), H)[0, 0]
                score = err + np.linalg.norm(lp - np.array(l_px))
                if best is None or score < best[0]:
                    best = (score, w[ws], pix[rp])
    return best[1], best[2], float(best[0])


def find_centre(img: np.ndarray, guess, half: int = 60):
    """Dark blob nearest `guess` inside a window; Otsu threshold on the V channel."""
    h, w = img.shape[:2]
    x, y = int(round(guess[0])), int(round(guess[1]))
    x0, y0, x1, y1 = max(0, x - half), max(0, y - half), min(w, x + half), min(h, y + half)
    if x1 - x0 < 10 or y1 - y0 < 10:
        return None
    v = cv2.cvtColor(img[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)[:, :, 2]
    v = cv2.GaussianBlur(v, (5, 5), 0)
    t, mask = cv2.threshold(v, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    if np.median(v) - t < 25:  # no real contrast in the window
        return None
    n, lab, stats, cents = cv2.connectedComponentsWithStats(mask)
    best = None
    for i in range(1, n):
        if stats[i, cv2.CC_STAT_AREA] < 15:
            continue
        # blobs touching the window border are background (chamber walls etc.)
        bx, by, bw, bh = stats[i, :4]
        if bx == 0 or by == 0 or bx + bw >= x1 - x0 or by + bh >= y1 - y0:
            continue
        d = np.hypot(cents[i][0] + x0 - guess[0], cents[i][1] + y0 - guess[1])
        if best is None or d < best[0]:
            best = (d, (cents[i][0] + x0, cents[i][1] + y0))
    return None if best is None else np.array(best[1])


def calibrate_centres(images: list[tuple[np.ndarray, float]], seed: dict, start: dict):
    """seed: {"nozzle_z", "centres": [[u, v], ...], "l": [u, v]} read off one frame."""
    cam = dict(start)
    wc, pc, err = assign_ring(np.array(seed["centres"], float), seed["l"])
    obs = [(wc, pc, seed["nozzle_z"])]
    cam, rms = fit(obs, cam, ("x", "y", "z0", "yaw", "pitch", "roll", "f"))
    rounds = [{"round": "seed", "points": len(pc), "ring_score": round(err, 1), "rms_px": round(rms, 2)}]
    world = centres_world()
    for r in range(4):
        obs, counts = [], []
        for img, z in images:
            pred, _ = camera.project(world, cam, z)
            ws, ps = [], []
            for wpt, g in zip(world, pred):
                if np.isnan(g).any():
                    continue
                c = find_centre(img, g, half=90 if r == 0 else 45)
                if c is not None:
                    ws.append(wpt)
                    ps.append(c)
            counts.append(len(ps))
            if ps:
                obs.append((np.array(ws), np.array(ps), z))
        free = ("x", "y", "z0", "yaw", "pitch", "roll", "f") if r == 0 else camera.PARAMS
        cam, rms = fit(obs, cam, free)
        rounds.append({"round": r, "markers_per_frame": counts, "rms_px": round(rms, 2)})
    cam["fit"] = {"rounds": rounds, "hfov_deg": round(camera.hfov_deg(cam), 1),
                  "rms_px": rounds[-1]["rms_px"]}
    return cam


if __name__ == "__main__":
    d = Path(sys.argv[1])
    frames = json.loads((d / "frames.json").read_text(encoding="utf-8"))
    seed = json.loads((d / "seed.json").read_text(encoding="utf-8"))
    imgs = [(cv2.imread(str(d / Path(f["image"]).name)), float(f["nozzle_z"])) for f in frames]
    cam = calibrate_centres(imgs, seed, camera.load("p2s_initial"))
    (camera.CAMERA_DIR / "p2s.json").write_text(json.dumps(cam, indent=1), encoding="utf-8")
    print(json.dumps(cam["fit"]))
