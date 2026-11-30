"""Browse, search and describe every OrcaSlicer setting.

The catalogue is built from the installed Orca version's own source (definitions
from PrintConfig.cpp, layout from the settings tabs in Tab.cpp) by slicer.sync,
and rebuilt automatically when Orca is updated.

Three levels, so an agent can find settings it doesn't know exist:
- overview(): the tabs and pages (process / filament / machine), with counts
- browse(kind, page): every setting on a page, one short line each
- search(text): matches keys, labels, group names and Orca's tooltips, so a goal
  ("stringing", "warping") finds the settings that address it
- describe(keys): full detail plus the value in the chosen profiles
"""

from __future__ import annotations

import functools
import json
import re
from pathlib import Path

from . import orca, sync

KINDS = ("process", "filament", "machine")


@functools.cache
def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _catalog() -> dict:
    return _load(sync.catalog_file())


def _settings() -> dict[str, dict]:
    return _catalog()["settings"]


def _short(s: dict, key: str) -> dict:
    out = {"key": key, "label": s.get("full_label") or s.get("label") or key, "group": s["group"]}
    if s.get("unit"):
        out["unit"] = s["unit"]
    return out


def overview() -> dict:
    pages: dict[tuple, dict] = {}
    for s in _settings().values():
        p = pages.setdefault((s["kind"], s["page"]), {"kind": s["kind"], "page": s["page"],
                                                      "count": 0, "groups": []})
        p["count"] += 1
        if s["group"] and s["group"] not in p["groups"]:
            p["groups"].append(s["group"])
    return {"orca_version": _catalog()["orca_version"], "total": len(_settings()),
            "warnings": sync.status().get("warnings", []),
            "pages": list(pages.values()),
            "next": "browse a page, search by goal, or describe keys for full detail"}


def browse(kind: str, page: str) -> list[dict]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    rows = [_short(s, k) for k, s in _settings().items()
            if s["kind"] == kind and s["page"].lower() == page.lower()]
    if not rows:
        names = sorted({s["page"] for s in _settings().values() if s["kind"] == kind})
        raise ValueError(f"no page {page!r} for {kind}; pages: {', '.join(names)}")
    return rows


STOP = {"the", "to", "and", "or", "of", "for", "in", "on", "my", "make", "more", "less", "too",
        "is", "it", "a", "an", "with", "how", "do", "i", "parts", "print", "prints", "easier"}
# Orca's descriptions name the fix, not the symptom ("retraction", not "stringing"),
# so common print problems list the settings that address them; these come first.
PROBLEMS = {
    "stringing": ["retraction_length", "retraction_speed", "filament_retraction_length", "wipe",
                  "wipe_distance", "z_hop", "retraction_minimum_travel", "nozzle_temperature",
                  "travel_speed", "reduce_infill_retraction"],
    "oozing": ["retraction_length", "filament_retraction_length", "wipe", "nozzle_temperature",
               "ooze_prevention"],
    "warping": ["brim_type", "brim_width", "raft_layers", "supertack_plate_temp_initial_layer",
                "supertack_plate_temp", "chamber_temperature", "close_fan_the_first_x_layers",
                "initial_layer_speed", "fan_min_speed"],
    "adhesion": ["brim_type", "brim_width", "raft_layers", "supertack_plate_temp_initial_layer",
                 "initial_layer_speed", "initial_layer_print_height", "initial_layer_line_width"],
    "strength": ["wall_loops", "sparse_infill_density", "sparse_infill_pattern", "top_shell_layers",
                 "bottom_shell_layers", "infill_wall_overlap", "outer_wall_line_width"],
    "blobs": ["seam_position", "seam_slope_type", "seam_gap", "wipe", "retraction_length"],
    "zits": ["seam_position", "seam_slope_type", "seam_gap", "wipe", "retraction_length"],
    "remove": ["support_top_z_distance", "support_bottom_z_distance", "support_interface_spacing",
               "support_interface_top_layers", "support_object_xy_distance", "support_type"],
    "faster": ["layer_height", "outer_wall_speed", "inner_wall_speed", "sparse_infill_speed",
               "default_acceleration", "wall_loops", "sparse_infill_density"],
    "smoother": ["ironing_type", "layer_height", "top_surface_pattern", "top_surface_speed",
                 "outer_wall_speed"],
}
ALIASES = {"string": "stringing", "strings": "stringing", "ooze": "oozing", "warp": "warping",
           "warps": "warping", "lifting": "warping", "sticking": "adhesion", "stick": "adhesion",
           "stronger": "strength", "strong": "strength", "weak": "strength", "blob": "blobs",
           "zit": "zits", "removal": "remove", "removable": "remove", "speed": "faster",
           "quicker": "faster", "smooth": "smoother", "surface": "smoother"}


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1 and w not in STOP]


def _hit(word: str, text_words: set[str]) -> bool:
    # whole-word or shared stem (support/supports, retract/retraction), never "to" in "top"
    stem = word[:max(4, len(word) - 3)] if len(word) >= 5 else word
    return any(t == word or (len(word) >= 4 and t.startswith(stem)) for t in text_words)


def search(text: str, kind: str | None = None, limit: int = 25) -> list[dict]:
    words = _words(text)
    if not words:
        raise ValueError("search text is empty")
    picked = []
    for word in words:
        for key in PROBLEMS.get(ALIASES.get(word, word), []):
            d = _settings().get(key)
            if d and key not in picked and (not kind or d["kind"] == kind):
                picked.append(key)
    scored = []
    for key, s in _settings().items():
        if kind and s["kind"] != kind:
            continue
        name = set(_words(" ".join([key.replace("_", " "), s.get("label", ""),
                                     s.get("full_label", "")])))
        where = set(_words(f"{s['page']} {s['group']}"))
        tip = set(_words(s.get("tooltip", "")))
        score = 0
        for w in words:
            score += 5 * _hit(w, name) + 2 * _hit(w, where) + _hit(w, tip)
        if key in picked:
            score = 1000 - picked.index(key)
        if score:
            row = _short(s, key)
            row["where"] = f"{s['kind']} > {s['page']} > {s['group']}".rstrip(" >")
            if s.get("tooltip"):
                row["about"] = s["tooltip"].split("\n")[0][:160]
            scored.append((score, row))
    scored.sort(key=lambda x: -x[0])
    # at most 4 per option group, so one group (e.g. eight plate temperatures) can't
    # crowd out the rest; the agent can browse the group for the others
    out, per_group = [], {}
    for score, r in scored:
        n = per_group.get(r["where"], 0)
        if n < 4 or score >= 900:
            per_group[r["where"]] = n + 1
            out.append(r)
        if len(out) == limit:
            break
    return out


def describe(keys: list[str], machine: str | None = None, process: str | None = None,
             filament: str | None = None) -> dict[str, dict]:
    """Full definition per key, plus its value in the given profiles."""
    profile = {"machine": machine, "process": process, "filament": filament}
    out = {}
    for key in keys:
        s = _settings().get(key)
        if s is None:
            close = [k for k in _settings() if key.lower() in k][:8]
            out[key] = {"error": "unknown setting", "did_you_mean": close}
            continue
        d = {k: v for k, v in s.items() if v is not None}
        d["override_as"] = f'"{key}": "<value>" in slice(overrides=...)'
        name = profile.get(s["kind"])
        if name:
            try:
                value = orca.profile_value(s["kind"], name, key)
            except orca.SliceError as e:
                value = f"({e})"
            d["profile_value"] = {"profile": name, "value": value if value is not None
                                  else "not set in profile: Orca default applies"}
        out[key] = d
    return out
