"""Chamber camera model: fisheye (Kannala-Brandt, as OpenCV's fisheye module)
with a fixed pose relative to the printer frame. The bed moves in Z, so the
camera's height above the bed is z0 + nozzle Z.

Parameters are fitted by calibrate.py from frames of the calibration plate
(test/camera_calib_plate.stl) at several bed heights.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

CAMERA_DIR = Path(__file__).parent / "cameras"
PARAMS = ("x", "y", "z0", "yaw", "pitch", "roll", "f", "cx", "cy", "k1", "k2")


def load(name: str = "p2s") -> dict:
    return json.loads((CAMERA_DIR / f"{name}.json").read_text(encoding="utf-8"))


def rotation(yaw: float, pitch: float, roll: float) -> np.ndarray:
    """Camera-to-world rotation; degrees. Camera looks along its +y axis, z up."""
    yaw, pitch, roll = np.radians([yaw, pitch, roll])
    rz = np.array([[np.cos(yaw), -np.sin(yaw), 0], [np.sin(yaw), np.cos(yaw), 0], [0, 0, 1]])
    rx = np.array([[1, 0, 0], [0, np.cos(pitch), -np.sin(pitch)], [0, np.sin(pitch), np.cos(pitch)]])
    ry = np.array([[np.cos(roll), 0, np.sin(roll)], [0, 1, 0], [-np.sin(roll), 0, np.cos(roll)]])
    return rz @ rx @ ry


def project(pts: np.ndarray, cam: dict, nozzle_z: float = 0.0):
    """Bed-coordinate points (n, 3) -> pixel coordinates (n, 2) and distance (n,).

    Points behind the camera get NaN."""
    pos = np.array([cam["x"], cam["y"], cam["z0"] + nozzle_z])
    d = (np.asarray(pts, float) - pos) @ rotation(cam["yaw"], cam["pitch"], cam["roll"])
    x, fwd, z = d[:, 0], d[:, 1], d[:, 2]
    rho = np.hypot(x, z)
    theta = np.arctan2(rho, fwd)
    t2 = theta * theta
    theta_d = theta * (1 + cam["k1"] * t2 + cam["k2"] * t2 * t2)
    scale = np.where(rho > 1e-9, cam["f"] * theta_d / np.maximum(rho, 1e-9), 0.0)
    u = cam["cx"] + scale * x
    v = cam["cy"] - scale * z
    uv = np.stack([u, v], 1)
    uv[fwd <= 0] = np.nan
    return uv, np.linalg.norm(d, axis=1)


def hfov_deg(cam: dict) -> float:
    """Horizontal field of view implied by the model across the image width."""
    w = cam["w"]
    r = max(cam["cx"], w - cam["cx"])  # pixels from centre to the far edge
    # invert theta_d(theta) * f = r numerically
    th = np.linspace(0, np.pi / 2 * 1.2, 4000)
    td = th * (1 + cam["k1"] * th ** 2 + cam["k2"] * th ** 4) * cam["f"]
    return float(np.degrees(2 * th[np.argmin(np.abs(td - r))]))
