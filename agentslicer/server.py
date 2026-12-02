"""AgentSlicer MCP server: slice with OrcaSlicer and drive a Bambu printer on LAN.

Printers come from OrcaSlicer: any printer connected in Orca's Device tab (LAN
mode) is available, with no setup here (bridge/orca_printers.py).
"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from agentslicer.bridge import ams as amsmap
from agentslicer.bridge import guards
from agentslicer.bridge import orca_printers
from agentslicer.bridge.bambu import (Printer, job_name, pause_refusal, resume_refusal,
                                      same_job, summarize)
from agentslicer.bridge.monitor import Monitor
from agentslicer.render import filaments as rfilaments
from agentslicer.render import gcode as rgcode
from agentslicer.render import preview as rpreview
from agentslicer.slicer import layout
from agentslicer.slicer import meshcheck
from agentslicer.slicer import orca
from agentslicer.slicer import orca_choices
from agentslicer.slicer import project
from agentslicer.slicer import settings as slicer_settings

WORK = Path(os.environ.get("AGENTSLICER_WORK", "~/.cache/agentslicer")).expanduser()
HMS_HOST = "e.bambulab.com"  # AppConfig::get_hms_host (product environment)
HMS_MAX_AGE = 7 * 86400
LIST_STATUS_TIMEOUT = 6  # seconds per printer in list_printers(status=true)
MAX_PLATE_IMAGES = 6  # plate views returned with one slice; preview() renders the rest
KEEP_SLICED = 50  # newest sliced files kept; nothing younger than a day is ever deleted

mcp = MCPServer(
    name="agentslicer",
    instructions=(
        "Slice 3D models with OrcaSlicer and control a Bambu Lab printer on the local network. "
        "Typical flow: list_profiles -> check_model (mesh lint: read its errors and warnings to the user) -> slice (returns preview images: always show them to the user) -> analyze_print + preview (look for bridges, "
        "overhangs, missing supports; read the slice's `used` block back to the user) -> list_printers (printers connected in OrcaSlicer) -> printer_status -> camera_frame (check the bed is "
        "empty) -> ask the user -> start_print. Never start a print, or send anything that heats "
        "or moves the printer, without the user's explicit OK in this conversation. "
        "When the user loads a new spool, record it with set_ams_filament; before slicing for "
        "a printer pass `printer` so the filament matches what is loaded. load_filament and "
        "unload_filament heat the nozzle and move filament: only with the user's OK. "
        "If you are not sure what the camera shows, pause_print (resume_print continues it, "
        "with the user's OK); stop_print cannot be undone. "
        "Errors in status are explained: 'error_text' for the print error code, and a 'text' "
        "on each entry of 'errors' (the printer's HMS messages); null means no text is known. "
        "With several printers: list_printers(status=true) shows each one's state, nozzle and "
        "loaded filaments; tell the user which one you will use, and pass `printer` to slice "
        "and to every printer tool (each printer has its own monitor)."
    ),
)

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
ACT = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DANGER = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


def _readable(fn):
    """Turn expected failures into tool errors the agent can read."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except subprocess.TimeoutExpired as e:
            raise ToolError(_timed_out(e)) from e
        except zipfile.BadZipFile as e:
            raise ToolError(f"BadZipFile: {e}. A 3MF is a zip archive and this file isn't one: "
                            "pass a .3mf, for a sliced file the .gcode.3mf path that slice "
                            "returned (an STL, STEP or OBJ has to be sliced first), and slice "
                            "again if the file is damaged or still being written.") from e
        except (orca.SliceError, layout.LayoutError, orca_printers.PrinterNotFound, RuntimeError, TimeoutError, OSError, KeyError, ValueError) as e:
            raise ToolError(f"{type(e).__name__}: {e}") from e
    return wrapper


def _timed_out(e: subprocess.TimeoutExpired) -> str:
    cmd = e.cmd if isinstance(e.cmd, (list, tuple)) else [e.cmd]
    if "--slice" not in cmd:
        return f"TimeoutExpired: {Path(str(cmd[0])).name} ran longer than {e.timeout:g} seconds and was stopped"
    return (f"SliceTimeout: the slice ran longer than {e.timeout:g} seconds and was stopped; "
            "nothing was sliced. Try fewer models per slice, a thicker layer_height, less "
            "support or infill, or a simpler mesh (a very dense STL slices slowly). Slicing "
            "the same input again unchanged will most likely time out again.")


def _printer(name: str | None = None) -> Printer:
    """A printer connected in OrcaSlicer, by name or serial; default: Orca's selected one."""
    return Printer(*orca_printers.connection(name))


def _error_text(code: str | None, serial: str, table: str = "device_error") -> str | None:
    """Look up a code in Bambu's HMS tables for this printer family, as Orca's HMSQuery
    does: `device_error` for a print_error (_query_error_msg), `device_hms` for the long
    code of an HMS entry (_query_hms_msg). None when unknown, blank or not available."""
    if not code:
        return None
    try:
        rows = (_hms_data(serial[:3]) or {})[table]["en"]
    except (KeyError, TypeError):
        return None
    return next((e.get("intro") for e in rows if str(e.get("ecode", "")).upper() == code), None) or None


def _explain(status: dict, serial: str) -> dict:
    """Add the texts to a status summary: error_text, and text on each HMS entry."""
    status["error_text"] = _error_text(status.get("print_error"), serial)
    status["errors"] = _with_text(status.get("errors"), serial)
    return status


def _with_text(hms: list | None, serial: str) -> list:
    return [{**e, "text": _error_text(e.get("code"), serial, "device_hms")} for e in hms or []]


def _hms_data(model: str) -> dict | None:
    """Printer error texts (device_error and device_hms), as Orca's HMSQuery fetches them
    (query.php?lang=en&d=<model>), cached for a week. Only the 3-character model prefix
    of the serial is sent."""
    import urllib.request
    path = WORK / "hms" / f"hms_en_{model}.json"
    fresh = path.exists() and time.time() - path.stat().st_mtime < HMS_MAX_AGE
    if not fresh:
        try:
            url = f"https://{HMS_HOST}/query.php?lang=en&d={model}"
            req = urllib.request.Request(url, headers={"User-Agent": "agentslicer"})
            with urllib.request.urlopen(req, timeout=10) as r:
                j = json.loads(r.read())
            if j.get("result") == 0 and "data" in j:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"data": j["data"]}), encoding="utf-8")
        except (OSError, ValueError):
            pass  # offline: use the stale copy if there is one
    try:
        return json.loads(path.read_text(encoding="utf-8"))["data"]
    except (OSError, KeyError, ValueError):
        return None


def _status(pr: Printer) -> dict:
    return _explain(summarize(pr.report()), pr.serial)


@mcp.tool(annotations=READ)
@_readable
def list_profiles(kind: str, contains: str = "P2S") -> dict:
    """List OrcaSlicer profiles. kind: machine | process | filament.
    `contains` filters by substring, e.g. "@BBL P2S" for P2S process/filament profiles
    (names without a nozzle suffix are for the 0.4 mm nozzle).
    `custom` are the user's own presets from Orca (matched on their name or the system
    preset they build on); prefer one when it fits the user's filament or job. Every
    tool that takes a profile name takes these too.
    `library` (filaments only) are from Orca's filament library: other brands (Overture,
    eSUN, Polymaker, Elegoo...), matched on their name or a printer they are made for.
    Search by brand or material (contains="Overture"): the ones ending "@System" fit
    every printer and never match a printer name. slice takes them by name."""
    out = {"system": orca.list_profiles(kind, contains, user=False),
           "custom": orca.user_custom(kind, contains)}
    if kind == "filament":
        out["library"] = orca.library_filaments(contains)
    return out


@mcp.tool(annotations=READ)
@_readable
def find_settings(search: str | None = None, page: str | None = None, kind: str | None = None,
                  keys: list[str] | None = None, machine: str | None = None,
                  process: str | None = None, filament: str | None = None) -> dict:
    """Every OrcaSlicer setting (600+), from Orca's own source, for slice(overrides=...).

    No arguments: the settings tabs and pages, as in Orca's UI (kind = process |
    filament | machine), with counts and groups. page (+ kind): every setting on that
    page, one line each. search: matches names, groups and Orca's descriptions, so a
    goal or problem works ("stringing", "warping", "stronger parts", "seam").
    keys: full detail (type, unit, min/max, allowed values, Orca default, description)
    plus the value in the given machine/process/filament profiles (default: the ones
    slice would use, see its `used` block; each value names its profile)."""
    if keys:
        used = orca_choices.values(orca_choices.resolve_slice(
            machine, process, [filament] if filament else None))
        return slicer_settings.describe(keys, used["machine"], used["process"],
                                        used["filaments"][0])
    if search:
        return {"results": slicer_settings.search(search, kind)}
    if page:
        if not kind:
            kinds = {s["kind"] for s in slicer_settings._settings().values()
                     if s["page"].lower() == page.lower()}
            if len(kinds) != 1:
                raise ValueError(f"page {page!r} exists for {sorted(kinds) or 'no kind'}: pass kind")
            kind = kinds.pop()
        return {"kind": kind, "page": page, "settings": slicer_settings.browse(kind, page)}
    return slicer_settings.overview()


@mcp.tool(annotations=ACT)
@_readable
def slice(models: list[str], machine: str | None = None, process: str | None = None,
          filaments: list[str] | None = None, bed_type: str | None = None,
          overrides: dict[str, str] | None = None, auto_orient: bool = False,
          filament_colors: list[str] | None = None,
          keep_model_settings: bool = True, arrange: str = "orca",
          placements: list[dict] | None = None, spacing: float = 3.0,
          arrange_rotations: bool = False,
          keep_model_filaments: bool = False, printer: str | None = None,
          parts: list[dict] | None = None) -> list:
    """Slice STL/3MF/STEP/OBJ files into a printable .gcode.3mf with OrcaSlicer.

    models: absolute paths. machine, process, filaments: system or the user's own
    (custom) Orca presets, see list_profiles. filaments: one profile per filament slot.
    bed_type: supertack | cool | textured_cool | engineering | smooth_pei |
    textured_pei. Leave any of the four out to follow the user's own setup: the
    printer selected in OrcaSlicer, the process, filament (slot 1) and plate last used
    with it there; where Orca has none, or its process/filament doesn't exist here or
    isn't compatible with the machine, the machine's default profile and Supertack.
    printer: the printer this job is for (name or serial, see list_printers). Without
    `machine`, the machine profile is then the one for that printer's model and
    installed nozzle (one status read of the printer), and process, filament and plate
    follow what Orca saved for that profile. Pass it whenever there are several
    printers. If the printer can't be reached or has no matching profile, the slice
    still runs with the next choice and used.machine.printer_skipped says why.
    With `printer` and no `filaments`, the filament is the one loaded in that printer:
    the tray feeding the nozzle now, else the first loaded tray (lowest AMS slot, the
    external spool last), as the profile with that tray's filament id that fits the
    machine, and filament_colors defaults to that tray's colour. used.filaments then has
    source "printer" and names the tray (tray, tray_index, picked_because, other_trays;
    also_matching lists other profiles with the same id, e.g. the user's own): tell the
    user which spool the slice is for, and pass `filaments` yourself when they want
    another one or the model needs several. A tray with no filament set, or with no
    profile here for this machine, is skipped: used.filaments.printer_skipped says why
    and Orca's saved filament or the default is used.
    The result's `used` block names the machine, nozzle, process, filaments and
    bed_type with each one's source: "caller", "printer" (machine, nozzle and the
    loaded filament: the actual printer), "orca" (the user's saved choice in Orca) or "default"
    (orca_skipped says why Orca's choice wasn't used). Read `used`
    back to the user before printing; a wrong bed_type means wrong bed temperatures.
    overrides: Orca setting keys to values,
    e.g. {"sparse_infill_density": "25%", "wall_loops": "3", "enable_support": "1"};
    find_settings lists every key with its allowed values. An unknown key fails the slice.
    keep_model_settings (default true): for a project .3mf (e.g. from MakerWorld),
    keep the maker's deliberate print settings (supports, walls, infill, layer height,
    seam, brim...) on top of the chosen profile; returned as kept_from_model. Your
    overrides win. Set false only if the user wants plain profile defaults.
    A project .3mf also says what it was made for, returned as model_wants: its
    filaments (slot, type, colour, profile, used or not), printer, nozzle and bed type.
    model_warnings lists where this slice differs (a slot's material type, the nozzle
    size, colours lost): read each one to the user. A model that prints in more
    filaments than you gave is refused, naming the slots and types it needs: pass one
    matching filament per slot. keep_model_filaments=true slices it anyway, the slots
    you didn't give keeping the filament settings saved in the file.
    filament_colors: one "#RRGGBB" per filament, e.g. the loaded AMS colours from
    printer_status; AMS matching uses them (Orca's default is orange #F2754E).
    orca_warnings carries Orca's own slicing warnings; needs_support=true means Orca's
    support check found floating regions, cantilevers or large overhangs while support
    is off.
    Plate layout. arrange: "orca" (default, Orca's own arrange; on a crowded plate it
    moves what doesn't fit to plate 2+, reported in plates_detail + plate_warning),
    "pack" (packs every part tightly onto ONE plate by rotated bounding boxes, `spacing`
    mm apart; fails naming the parts that don't fit), or "off" (keep the positions saved
    in the files, e.g. a maker's 3MF layout). placements: put each part exactly where
    you say, one {"x", "y", "rotation"} per part in plate_layout's order (x, y = centre
    of the footprint in bed mm, rotation = degrees counterclockwise about Z).
    A placement may also carry, all optional:
    "scale": one factor, or [x, y, z] along the file's axes (2 = twice the size);
    "mirror": "x", "y" or "z" (or several, "xy"), flipping along that axis of the file;
    "rotate_x", "rotate_y": degrees about the bed's X / Y axis, counterclockwise seen
    from the axis' positive end, to choose the face on the bed: rotate_x=90 lays the
    part on its front (-Y) face, -90 on its back (+Y), rotate_y=90 on its right (+X)
    face, -90 on its left (-X), 180 on its top;
    "filament": the 1-based slot in `filaments` this part prints in (default 1).
    Order: scale, mirror, rotate_x, rotate_y, then rotation about Z; the part is then
    set down on the bed (lowest point at z = 0) with the centre of its footprint at
    x, y. plate_layout(models, parts=...) gives the resulting sizes.
    parts: the same optional keys (not x, y, rotation) per part, for arrange="pack",
    which then packs the scaled / re-oriented sizes; with placements, a placement's
    own keys win. A filament beyond the `filaments` given is an error.
    "pack" and placements read STL/OBJ/3MF and split 3MFs into one part per object.
    What a 3MF carries: when the only model is one Orca/Bambu project 3MF saved for
    this printer's bed with one plate, and parts are only moved and turned about Z
    (x, y, rotation), the file itself is sliced with its objects moved, so
    modifiers, negative parts, per-object settings, paint and colours are all kept
    (result: layout_kept_project=true). Otherwise the parts are re-written as plain
    meshes: per-object settings and paint are not kept (the file's print settings
    are), dropped modifiers are listed in layout_warnings, a negative part is
    refused, and each part prints in its `filament` (filament 1 unless given).
    arrange_rotations: let Orca's arrange rotate parts (denser).
    Every slice writes a new file with a unique name (<model>-<date>-<time>-<id>
    .gcode.3mf, also the job name on the printer's screen); earlier slices are kept, so
    pass the returned `file` on to preview, analyze_print, start_print and check_progress.
    Returns the output file plus print time, weight and filament use, an iso preview of
    the toolpaths and a plate view of the whole bed with each part labelled (paths in
    preview_image / plate_image). Always show both images to the user, e.g. as
    Markdown images with their absolute paths.
    More than one plate (a multi-plate project, or parts Orca moved to plate 2+): each
    plate is a separate print job. plates_detail gives every plate's print time,
    weight, filaments and objects, total their sum, and the top-level print_time,
    weight_g and filaments are the plate named in `plate` (plate 1) only. A plate view
    is returned for each plate (plate_images, the first 6; plate_images_note says when
    there are more) and the iso preview shows plate 1. Read plate_warning to the user
    and show every plate view."""
    out, job = WORK / "sliced", orca.job_dir(WORK / "jobs")
    used = orca_choices.resolve_slice(
        machine, process, filaments, bed_type,
        printer=_printer_machine(printer, trays=not filaments)
        if printer and not (machine and filaments) else None)
    machine, process, filaments, bed_type = (
        used[k]["value"] for k in ("machine", "process", "filaments", "bed_type"))
    if filament_colors:
        used.pop("filament_colors", None)
    elif "filament_colors" in used:
        filament_colors = used["filament_colors"]["value"]
    kept, kept_notes = {}, []
    if keep_model_settings:
        for m in models:
            if str(m).lower().endswith(".3mf"):
                settings, note = orca.project_kept_settings(Path(m))
                kept.update(settings)
                kept_notes += [note] if note else []
        kept = {k: v for k, v in kept.items() if k not in (overrides or {})}
        if kept:
            overrides = dict(kept, **(overrides or {}))
    if filament_colors:
        overrides = dict(overrides or {}, filament_colour=";".join(filament_colors))
    if arrange not in ("orca", "pack", "off"):
        raise ValueError(f"arrange must be orca, pack or off, not {arrange!r}")
    paths, laid_out, layout_warnings, kept_project = [Path(m) for m in models], None, [], False
    if placements is not None or arrange == "pack":
        if auto_orient:
            raise ValueError("auto_orient changes footprints after placing: orient the "
                             "parts first (rotate_x / rotate_y), or use arrange='orca'")
        paths, laid_out, layout_warnings, kept_project = _lay_out(
            paths, machine, len(filaments), placements, parts, spacing, job / "placed")
    elif parts is not None:
        raise ValueError("parts (per-part scale, mirror, rotate_x, rotate_y, filament) "
                         "needs arrange='pack' or placements")
    flattened = laid_out is not None and not kept_project
    wants, model_warnings = project.check(
        models, machine, filaments, flattened=flattened,
        part_filaments=sorted({pl.get("filament", 1) for pl in laid_out}) if flattened else None,
        keep_model_filaments=keep_model_filaments, colours=filament_colors)
    result = orca.slice_models(paths, out, machine, process, filaments, bed_type,
                               overrides, orient=auto_orient,
                               arrange=laid_out is None and arrange == "orca",
                               arrange_rotations=arrange_rotations, work_dir=job)
    _tidy_work()
    result["used"] = used
    if laid_out is not None:
        result["placements"] = laid_out
    if kept_project:
        result["layout_kept_project"] = True
    if layout_warnings:
        result["layout_warnings"] = layout_warnings
    if warning := _plate_warning(result):
        result["plate_warning"] = warning
    if kept:
        result["kept_from_model"] = kept
        result["kept_note"] = ("The model's own print settings (as its maker saved them, e.g. "
                               "supports) were applied on top of the chosen profile. Tell the "
                               "user which ones matter.")
    if kept_notes:
        result["kept_note"] = " ".join([result.get("kept_note", "")] + kept_notes).strip()
    if wants:
        result["model_wants"] = wants
    if model_warnings:
        result["model_warnings"] = model_warnings
    if any("support generation" in w for w in result.get("orca_warnings", [])):
        result["needs_support"] = True
        result["advice"] = ("Orca's support check says this model needs support, and support is "
                            "off. Tell the user before printing; re-slice with overrides "
                            "{'enable_support': '1'} (tree supports are Orca's default style) "
                            "or re-orient, then show the new preview.")
    return [*_slice_previews(result), json.dumps(result)]


def _plate_warning(result: dict) -> str | None:
    """What to tell the user when a slice holds more than one plate, else None."""
    plates = result.get("plates_detail", [])
    if len(plates) < 2:
        return None
    each = "; ".join(f"plate {p['plate']}: {p['print_time']}, {p['weight_g']} g, "
                     f"{layout.counted(p['objects']) or 'no parts listed'}" for p in plates)
    total = result["total"]
    return (f"This file has {len(plates)} plates, and each one is a separate print job: "
            f"start them one at a time with start_print(plate=N). {each}. All plates "
            f"together: {total['print_time']}, {total['weight_g']} g. The top-level "
            f"print_time, weight_g and filaments are plate {result['plate']} only. Tell the "
            f"user; to keep the parts on one plate re-slice with arrange='pack' (smaller "
            f"spacing packs tighter) or placements.")


def _slice_previews(result: dict) -> list:
    """Render a slice's pictures and record their paths in result: an iso preview of
    the first plate (and one coloured by filament when it prints in several) and a
    plate view of every plate, up to MAX_PLATE_IMAGES."""
    file = Path(result["file"])
    plates = [p["plate"] for p in result.get("plates_detail", [])] or [result.get("plate", 1)]
    shown, errors, plate_images = plates[:MAX_PLATE_IMAGES], [], {}
    try:
        iso, _ = _render_preview(file, "iso", plate=shown[0])
        result["preview_image"] = str(iso)
    except Exception as e:  # a slice is still usable without its pictures
        iso = None
        errors.append(str(e))
    for n in shown:
        try:
            plate_images[n] = _render_preview(file, "plate", plate=n)[0]
        except Exception as e:
            errors.append(f"plate {n}: {e}")
    by_filament = None
    if iso and len(result.get("filaments") or []) > 1:
        try:
            by_filament, _ = _render_preview(file, "iso", plate=shown[0], color_by="filament")
            result["filament_preview_image"] = str(by_filament)
        except Exception as e:
            errors.append(f"by filament: {e}")
    if plate_images:
        result["plate_image"] = str(next(iter(plate_images.values())))
    if len(plates) > 1:
        result["plate_images"] = {n: str(p) for n, p in plate_images.items()}
    if len(plates) > len(shown):
        result["plate_images_note"] = (
            f"Plate views are shown for the first {len(shown)} of {len(plates)} plates; "
            f"call preview(view='plate', plate=N) for plates "
            f"{', '.join(str(n) for n in plates[len(shown):])}.")
    if errors:
        result["preview_error"] = "; ".join(errors)
    paths = [p for p in (iso, by_filament) if p] + list(plate_images.values())
    if paths:
        labels = (["preview"] if iso else []) + (["by filament"] if by_filament else []) + [
            f"plate {n}" if len(plates) > 1 else "plate" for n in plate_images]
        result["show_user"] = (
            f"Show {'both' if len(paths) == 2 else 'all'} previews to the user: "
            + " ".join(f"![{label}]({path})" for label, path in zip(labels, paths)))
    return [Image(path=path) for path in paths]


def _tidy_work() -> None:
    """Old sliced files beyond the newest KEEP_SLICED, and scratch folders that failed
    slices left behind. Never anything from the last day: a print may be running from it."""
    orca.prune(WORK / "sliced", KEEP_SLICED, pattern="*.gcode.3mf")
    orca.prune(WORK / "jobs", 0)
    placed = WORK / "placed"  # where slices put their parts before they got job folders
    if placed.is_dir():
        orca.prune(placed, 0)
        try:
            placed.rmdir()
        except OSError:  # still holds something from the last day
            pass


def _lay_out(paths: list[Path], machine: str, filaments: int, placements: list[dict] | None,
             per_part: list[dict] | None, spacing: float, out_dir: Path):
    """Place or pack the parts and write what Orca slices with its arrange off.
    Returns (files to slice, placements, layout warnings, kept_project): kept_project
    means the project 3MF itself is sliced with its objects moved (layout.keeps_project)."""
    bed = _machine_bed(machine)
    keep = layout.keeps_project(paths, (placements or []) + (per_part or []), {
        k: orca.profile_value("machine", machine, k)
        for k in ("printable_area", "bed_exclude_area", "printable_height")})
    read = layout.read_parts(paths, whole=keep)
    specs = layout.specs(read, placements, per_part, filaments)
    parts = layout.shaped(read, specs)
    laid_out = specs if placements is not None else layout.carried(
        layout.pack(parts, bed, spacing, rotate=True), specs)
    warnings = layout.dropped_warnings(parts) + layout.check(parts, laid_out, bed)
    if keep:
        files = [layout.place_in_project(paths[0], parts, laid_out, out_dir)]
    elif any("filament" in pl for pl in laid_out):
        files = [layout.write_placed_3mf(parts, laid_out, out_dir / f"{paths[0].stem}.3mf")]
    else:
        files = layout.write_placed(parts, laid_out, out_dir)
    return files, laid_out, warnings, keep


def _machine_bed(machine: str) -> dict:
    area = orca.profile_value("machine", machine, "printable_area")
    if not area:
        raise ValueError(f"no printable_area in machine profile {machine!r}")
    return layout.bed(area, orca.profile_value("machine", machine, "bed_exclude_area"))


@mcp.tool(annotations=READ)
@_readable
def plate_layout(models: list[str], machine: str | None = None,
                 spacing: float = 3.0, parts: list[dict] | None = None) -> dict:
    """Bed size and every part's footprint, to plan a plate before slice(placements=...).

    models: STL/OBJ/3MF paths (a 3MF counts one part per object, in file order; list
    a file twice for two copies). Returns the bed (x/y range in mm, excluded areas),
    each part's size [w, d, h] as loaded, its tightest_rotation (smallest bounding box)
    and that size, and `packed`: a one-plate layout at `spacing` mm that slice(
    placements=packed) would use, or `pack_error` when they don't all fit.
    parts: optional, one entry per part in the same order, any of "scale" (a factor
    or [x, y, z]), "mirror" ("x", "y", "z"), "rotate_x", "rotate_y" (degrees, to lay
    the part on another face) and "filament" (1-based slot), as in slice's placements.
    The sizes, footprints and `packed` are then those of the scaled / re-oriented
    parts, each part's entry names what was applied, and `packed` carries the same
    keys, so slice(placements=packed) prints exactly this.
    machine: default as in slice (the printer selected in OrcaSlicer, else the P2S
    0.4 nozzle); `machine` in the result names it and its source."""
    read = layout.read_parts([Path(m) for m in models])
    specs = layout.specs(read, None, parts)
    parts = layout.shaped(read, specs)
    chosen = orca_choices.resolve_machine(machine)
    bed = _machine_bed(chosen["value"])
    out = {"machine": chosen, "bed": bed,
           "parts": [{**d, **s} for d, s in zip(layout.describe(parts), specs)],
           "parts_area_mm2": None, "bed_area_mm2": bed["size"][0] * bed["size"][1]}
    out["parts_area_mm2"] = round(sum(p["footprint_area_mm2"] for p in out["parts"]), 1)
    if dropped := layout.dropped_warnings(parts):
        out["layout_warnings"] = dropped
    try:
        out["packed"] = layout.carried(layout.pack(parts, bed, spacing), specs)
    except layout.LayoutError as e:
        out["pack_error"] = str(e)
    return out


def _render_preview(file: Path, view: str, layer: int | None = None, plate: int = 1,
                    highlight: list[str] | None = None, internal: bool = False,
                    color_by: str = "feature"):
    """Render to WORK/previews; returns (png path, render info with 1-based layer)."""
    tp = rgcode.load(file, plate)
    by = dict(color_by=color_by,
              filaments=rfilaments.read(file, plate) if color_by == "filament" else None)
    tag = "-filament" if color_by == "filament" else ""
    if view == "plate":
        out = (WORK / "previews" / f"{file.name.removesuffix('.gcode.3mf').removesuffix('.3mf')}"
               f"-plate{plate}{tag}-{time.strftime('%Y%m%d-%H%M%S')}.png")
        bed, objects, plates = _plate_meta(file, plate)
        return out, rpreview.render_plate(tp, out, bed, objects, plate, plates, **by)
    # unique per render, so an image already shown in a chat never changes underneath it
    name = file.name.removesuffix(".gcode.3mf").removesuffix(".3mf")
    out = (WORK / "previews" / f"{name}-{view}{'-' + str(layer) if layer else ''}{tag}"
           f"-{time.strftime('%Y%m%d-%H%M%S')}.png")
    info = rpreview.render(tp, out, view=view, layer=(layer - 1) if layer else None,
                           highlight=highlight, internal=internal, **by)
    if info.get("layer") is not None:
        info["layer"] += 1
    return out, info


def _plate_meta(file: Path, plate: int):
    """Bed, objects on the plate (name + bbox) and plate count, from a sliced 3MF."""
    import zipfile
    with zipfile.ZipFile(file) as z:
        cfg = json.loads(z.read("Metadata/project_settings.config"))
        names = z.namelist()
        try:
            objects = json.loads(z.read(f"Metadata/plate_{plate}.json")).get("bbox_objects", [])
        except KeyError:
            objects = []
    plates = sum(1 for n in names if n.startswith("Metadata/plate_") and n.endswith(".gcode"))
    return layout.bed(cfg["printable_area"], cfg.get("bed_exclude_area")), objects, plates


@mcp.tool(annotations=READ)
@_readable
def sliced_info(file: str, plate: int | None = None) -> dict:
    """Estimates and key settings of an already sliced .gcode.3mf.

    A file can hold several plates, and each plate is a separate print job.
    plates_detail lists every plate with G-code: its number, print time, weight,
    filaments and objects; total sums them; empty_plates names plates without G-code.
    The top-level print_time, weight_g and filaments describe ONE plate, named in
    `plate`: the one you pass, else the first with G-code (plate 1 normally)."""
    return orca.slice_info(Path(file), plate)


@mcp.tool(annotations=READ)
@_readable
def analyze_print(file: str, plate: int = 1) -> dict:
    """Toolpath analysis of a sliced .gcode.3mf: layer count, path length and filament
    per feature, which layers have bridges / overhang walls / supports (1-based), first
    layer footprint and seam count. Use it to pick layers worth a preview.

    filaments lists every filament that prints something: slot, type, colour, path
    length, filament_mm and filament_g (null when the file gives no density). It counts
    printed moves only, not what is purged at a change. filament_changes is how often
    the print switches filament, and filament_change_layers the layers where it does
    (1-based ranges). A single-colour print has one filament and 0 changes.
    solid_infill_warning appears when the inside prints mostly as solid infill instead
    of sparse infill (100% density, regions too small or thin for infill, heavy shells):
    read its text to the user."""
    file = Path(file)
    text = rgcode.read_gcode(file, plate)
    out = rpreview.analyze(rgcode.parse(text), rfilaments.read(file, plate))
    settings = dict(re.findall(r"^; (\w+) = (.*)$", text, re.M))
    if solid := meshcheck.solid_check(out["features"], settings):
        out["solid_infill_warning"] = solid
    return out


@mcp.tool(annotations=READ)
@_readable
def check_model(models: list[str], machine: str | None = None,
                filament: str | None = None) -> dict:
    """Lint models before slicing: geometry problems that make a slice fail or print wrong.

    models: STL/OBJ/3MF paths (a 3MF gives one entry per object). Per part: triangle
    count, size_mm, volume_cm3 (null unless watertight), shells, watertight, ok (no
    errors) and issues, each {severity: error|warning|info, check, text}. Checks:
    open_edges (holes), non_manifold_edges, flipped_faces, inside_out, nested_shells
    (an inner shell facing outward prints walls and solid skin instead of infill),
    floating_shells (pieces starting above the bed), tiny (wrong unit?), thin (part
    under two nozzle widths), too_big / too_tall for the machine's bed, and:
    thin_walls (walls, pins or text thinner than the nozzle: won't print) and
    thin_walls_single_line (under two nozzle widths: weak), narrow_gaps (under 0.3 mm:
    clearances and engraving fuse shut), each with thinnest_mm, area_mm2 and
    around_mm (where, in file coordinates); self_intersecting (the surface folds
    through itself) vs overlapping_shells (separate bodies, merged: fine);
    bed_contact (point or edge contact, or a tiny first layer), tipping (tall on a
    narrow base), warping (shrink-prone filament such as ABS/ASA/PA/PC on a long or
    large base). Orientation is as loaded. Each part also gives bed_contact_mm2 and
    footprint_mm2; `skipped` names checks that could not run. Read every error and
    warning to the user before slicing.
    machine, filament: defaults as in slice; filament (a profile name or a type like
    "ABS") sets the warping check, the machine's nozzle the thin-wall limits. Whether
    the inside prints as infill is analyze_print's solid_infill_warning, after slicing."""
    parts = layout.read_parts([Path(m) for m in models])
    used = orca_choices.resolve_slice(machine, filament_names=[filament] if filament else None)
    chosen = used["machine"]
    bed = _machine_bed(chosen["value"])
    try:
        nozzle = float(used["nozzle"]["value"])
    except (TypeError, ValueError, KeyError):
        nozzle = 0.4
    fname = (used["filaments"].get("value") or [None])[0]
    try:
        material = orca.profile_value("filament", fname, "filament_type") if fname else None
    except Exception:  # not a profile name: take it as the type itself
        material = fname
    if isinstance(material, list):
        material = material[0] if material else None
    height = orca.profile_value("machine", chosen["value"], "printable_height")
    try:
        height = float(height) if height else None
    except (TypeError, ValueError):
        height = None
    out = [{"model": p.model, "name": p.name,
            **meshcheck.check(p.tris, bed, height, nozzle, material)} for p in parts]
    return {"machine": chosen, "nozzle_mm": nozzle,
            "filament": {"value": fname, "type": material,
                         "source": used["filaments"].get("source")},
            "ok": all(p["ok"] for p in out), "parts": out}


@mcp.tool(annotations=READ)
@_readable
def preview(file: str, view: str = "iso", layer: int | None = None,
            highlight: list[str] | None = None, internal: bool = False,
            plate: int = 1, color_by: str = "feature") -> list:
    """Render the sliced toolpaths of a .gcode.3mf as an image, coloured by feature.

    view: iso | top | front | layer | plate. layer: 1-based layer number for view=layer
    (seams are marked as white dots). plate: the whole bed from above with each part
    labelled where it sits (use it to check a layout or which parts landed on a plate). highlight: feature names to show in colour on top of a grey
    model, e.g. ["Bridge", "Overhang wall", "Support"]. internal: also draw infill and
    inner walls in 3D views. color_by: "feature" (default) or "filament", which draws
    every move (supports and prime tower too) in its filament's real colour with a
    legend of slot, material and colour: use it to check which colour prints where in
    a multi-colour print. filaments_shown lists them; a `note` there says when a colour
    is drawn differently (a dark one lightened to show on the dark background, or one
    shifted because two slots have the same colour). With highlight, only the
    highlighted features keep their filament colour. The image is also saved at the
    returned `image` path; show it to the user (e.g. a Markdown image) whenever you
    discuss the slice."""
    out, info = _render_preview(Path(file), view, layer, plate, highlight, internal, color_by)
    info["image"] = str(out)
    info["show_user"] = f"Show it to the user: ![preview]({out})"
    return [Image(path=out), json.dumps(info)]


@mcp.tool(annotations=READ)
@_readable
def plan_ams_mapping(file: str, plate: int = 1, printer: str | None = None) -> dict:
    """Which AMS slot (or external spool) each filament in a sliced .gcode.3mf would print
    from, chosen exactly like Orca's Print dialog: same material type required, then
    closest colour, ties to the same filament. Includes warnings (nothing loaded for a
    material, colour far off, spool nearly empty, a spool that holds less than the plate
    needs from it (only for spools that report what is left: Bambu RFID spools with the
    remaining estimate on, see ams_settings), two filaments on one spool).
    start_print uses this automatically when ams_slots is omitted, and won't start while
    it has warnings."""
    return amsmap.plan(Path(file), _printer(printer).report(), plate)


def _compatible(name: str, machine: str) -> bool | None:
    """True if the profile names this machine preset, None if it lists none (generic)."""
    cp = orca.profile_value("filament", name, "compatible_printers") or []
    if not cp:
        return None
    return machine in cp


def _filament_preset(name: str, model: str, nozzle: float | None, fun: str = "") -> dict:
    """An Orca filament profile (system or the user's own) by name; a name without its
    '@...' suffix picks the variant made for this printer and nozzle."""
    machine = f"{model} {nozzle or 0.4:g} nozzle" if model else ""
    every = orca.list_profiles("filament", "") + orca.library_filaments("")
    if name not in every or (machine and _compatible(name, machine) is False):
        stem = name.lower()
        cands = [n for n in every if n.lower() == stem or n.lower().startswith(stem + " @")]
        fits = [n for n in cands if not machine or _compatible(n, machine)]
        generic = [n for n in cands if _compatible(n, machine) is None]
        # The user's own preset first: it is the one they tuned for this spool.
        pick = sorted(fits, key=lambda n: not orca.is_user_preset("filament", n)) or generic
        if not pick:
            near = [n for n in every if stem.split()[0] in n.lower() and _compatible(n, machine)][:10]
            raise ValueError(f"no filament profile {name!r} for {machine or 'this printer'}"
                             + (f"; close: {', '.join(near)}" if near else "; see list_profiles kind=filament"))
        name = pick[0]
    get = lambda k: orca.profile_value("filament", name, k)
    first = lambda v: v[0] if isinstance(v, list) else v
    custom = orca.is_user_preset("filament", name)
    base = orca.system_base("filament", name)
    if custom and base is None:  # a custom root preset: the printer must accept user presets
        if not _flag_bit(fun, 11):  # MachineObject: is_support_user_preset = fun bit 11
            raise RuntimeError(f"{name!r} is a custom filament with no Orca base preset and this "
                               "printer's firmware doesn't take custom presets")
        setting_id = orca.user_setting_id("filament", name)
    else:  # Orca gives a custom preset its base's filament id; keep the setting id with it
        setting_id = orca.profile_value("filament", base, "setting_id") or ""
    orca_id = orca.filament_id(name)
    to_bambu = {o: b for b, o in amsmap._bambu_to_orca().items()}
    return {"profile": name, "custom": custom, "base": base if custom else None,
            "bambu_id": to_bambu.get(orca_id, orca_id), "setting_id": setting_id,
            "type": first(get("filament_type")) or "",
            "temp_min": int(first(get("nozzle_temperature_range_low")) or 0),
            "temp_max": int(first(get("nozzle_temperature_range_high")) or 0),
            "color": first(get("default_filament_colour")) or ""}


def _flag_bit(hexstr: str, bit: int) -> bool:
    try:
        return bool((int(hexstr, 16) >> bit) & 1)
    except (TypeError, ValueError):
        return False


def _machine_model(serial: str) -> str:
    code = next((p["model"] for p in orca_printers.printers() if p["serial"] == serial), "")
    for entry in orca._manifest().get("machine_model_list", []):
        try:
            data = json.loads((orca._profiles() / orca.VENDOR / entry["sub_path"]).read_text(encoding="utf-8"))
        except (OSError, KeyError, ValueError):
            continue
        if data.get("model_id") == code:
            return data.get("name", "")
    return code


def _printer_name(serial: str) -> str:
    return next((p["name"] for p in orca_printers.printers() if p["serial"] == serial), serial)


def _printer_machine(printer: str, trays: bool = False) -> dict:
    """The machine profile for a connected printer's model and installed nozzle, for
    orca_choices.resolve_machine. Reads the printer's report (one network call); a
    printer that can't be reached is skipped with the reason, so the slice still runs.
    A name that is no printer in Orca raises: that is the caller's mistake.
    trays=true adds what is loaded, from the same report, for
    orca_choices.printer_filaments: "trays" and "current"."""
    pr = _printer(printer)
    out = {"name": _printer_name(pr.serial), "machine": None, "skipped": None}
    if trays:
        out.update(trays=[], current=None)
    try:
        report = pr.report()
        if trays:
            out.update(_loaded(report))
        nozzle = guards.printer_nozzle(report)
        out["machine"], out["skipped"] = orca_choices.printer_machine(
            _machine_model(pr.serial), nozzle)
    except Exception as e:
        out["skipped"] = f"could not read the printer ({type(e).__name__}: {e})"
    return out


def _loaded(report: dict) -> dict:
    """The printer's loaded trays, each with its name, and the index of the one feeding
    the nozzle (None when the report doesn't say)."""
    trays = [{**t, "tray": amsmap.tray_name(t["ams_id"], t["slot_id"])}
             for t in amsmap.printer_trays(report)]
    now = amsmap.current_tray(report)
    if now is None:
        current = None
    elif now["external"]:
        current = next((t["index"] for t in trays if t["external"]), None)
    else:
        current = amsmap.tray_index(now["ams_id"], now["slot_id"])
    return {"trays": trays, "current": current}


def _live(serial: str) -> dict:
    """One printer's live state for list_printers; an unreachable printer is an entry
    with reachable=false and the reason, never an exception."""
    try:
        s = summarize(_printer(serial).report(timeout=LIST_STATUS_TIMEOUT))
    except Exception as e:
        return {"reachable": False, "error": f"{type(e).__name__}: {e}"}
    return {"reachable": True, "state": s.get("state"), "job": s.get("file"),
            "progress_pct": s.get("progress_pct"),
            "nozzle_diameter": (s.get("nozzle") or {}).get("diameter"),
            "filaments": [{k: t.get(k) for k in ("ams", "slot", "type", "color")}
                          for t in s.get("ams_trays") or []]}


@mcp.tool(annotations=ACT)
@_readable
def set_ams_filament(filament: str | None = None, color: str | None = None,
                     slot: int | None = None, external_spool: bool = False,
                     clear: bool = False, printer: str | None = None) -> dict:
    """Tell the printer what is loaded in an AMS slot or the external spool, like editing
    a slot in Orca's Device tab. Doesn't heat or move anything. Use it when the user
    loads a new spool; check printer_status first to see what each slot holds.

    slot: tray index, AMS 1 slot 1 = 0 (same as start_print's ams_slots).
    filament: an Orca filament profile, system, from Orca's filament library or the
    user's own (list_profiles kind=filament: `system`, `library`, `custom`), e.g.
    "Bambu PETG HF" or "Overture Matte PLA"; without the
    '@...' suffix the variant for this printer and nozzle is picked, the user's own first.
    color: hex like "#1A1A1A". clear=true empties the slot's info.
    Bambu spools with an RFID tag are read from the tag and can't be changed (as in Orca).
    Refused while printing."""
    pr = _printer(printer)
    report = pr.report()
    p = report["print"]
    if p.get("gcode_state") in ("RUNNING", "PAUSE", "PREPARE", "SLICING"):
        raise RuntimeError(f"printer is busy ({p.get('gcode_state')}): set filament after the print")
    ams_id, slot_id, tray = amsmap.find_tray(report, slot, external_spool)
    where = "external spool" if external_spool else f"AMS {ams_id + 1} slot {slot_id + 1}"
    if amsmap.is_rfid(tray):
        raise RuntimeError(f"{where} holds a Bambu RFID spool ({tray.get('tray_type')}); "
                           "the printer reads it from the tag and won't take changes")
    if clear:
        preset, col = None, ""
    else:
        if not filament:
            raise ValueError("give filament (an Orca filament profile) or clear=true")
        preset = _filament_preset(filament, _machine_model(pr.serial),
                                  p.get("nozzle_diameter") and float(p["nozzle_diameter"]), p.get("fun", ""))
        col = amsmap.tray_color(color or tray.get("tray_color") or preset["color"] or "#FFFFFF")
    pr.set_tray(amsmap.filament_setting(ams_id, slot_id, preset, col))
    now = {}
    for _ in range(5):  # the report can lag the command by a second or two
        time.sleep(1.5)
        _, _, now = amsmap.find_tray(pr.report(), slot, external_spool)
        if clear or (now.get("tray_info_idx") == preset["bambu_id"] and now.get("tray_color") == col):
            break
    out = {"tray": where, "now": {"type": now.get("tray_type"), "color": now.get("tray_color"),
                                  "filament_id": now.get("tray_info_idx"),
                                  "nozzle_temp": [now.get("nozzle_temp_min"), now.get("nozzle_temp_max")]}}
    if preset:
        out["profile"] = preset["profile"]
        if preset["base"]:
            out["note"] = (f"custom preset: the printer and Bambu's apps list this slot as "
                           f"{preset['base']} (Orca gives a custom preset its base's filament id); "
                           "type, colour and nozzle temperatures are the custom preset's")
        if now.get("tray_info_idx") != preset["bambu_id"] or now.get("tray_color") != col:
            out["warning"] = "the printer hasn't reported the change yet; check printer_status"
    return out


def _change_status(done: dict) -> dict:
    return {k: done[k] for k in ("loading", "unloading", "state", "step", "nozzle") if k in done}


@mcp.tool(annotations=DANGER)
@_readable
def load_filament(slot: int | None = None, external_spool: bool = False,
                  user_confirmed: bool = False, printer: str | None = None) -> dict:
    """Feed filament to the nozzle from an AMS slot or the external spool, like Load in
    Orca's Device tab. The nozzle heats and filament moves (the printer purges some into
    the waste chute; with another tray loaded it unloads that first), so set
    user_confirmed=true ONLY after the user has explicitly said to load it.

    slot: tray index, AMS 1 slot 1 = 0 (as in start_print's ams_slots);
    external_spool=true for the spool holder. Refused while a print is running, paused or
    being prepared, while the printer is already changing filament, when that tray is
    already loaded, when the AMS slot is empty, and on printers with more than one
    extruder. It takes a minute or two: `step` shows "Filament loading" in
    printer_status while it runs, and errors show there."""
    if not user_confirmed:
        raise RuntimeError("refusing to load filament without user_confirmed=true (ask the "
                           "user first: the nozzle heats and filament moves)")
    done = _printer(printer).load_filament(slot, external_spool)
    return {**_change_status(done), "note": "loading takes a minute or two; check "
                                            "printer_status for the step and any error"}


@mcp.tool(annotations=DANGER)
@_readable
def unload_filament(user_confirmed: bool = False, printer: str | None = None) -> dict:
    """Pull the loaded filament back out of the nozzle (to its AMS slot, or free of the
    extruder for the external spool), like Unload in Orca's Device tab. The nozzle heats
    and filament moves, so set user_confirmed=true ONLY after the user has explicitly
    said to unload. Unloads whatever feeds the nozzle now. Refused while a print is
    running, paused or being prepared, while the printer is changing filament, when the
    printer reports nothing loaded, and on printers with more than one extruder."""
    if not user_confirmed:
        raise RuntimeError("refusing to unload filament without user_confirmed=true (ask "
                           "the user first: the nozzle heats and filament moves)")
    done = _printer(printer).unload_filament()
    return {**_change_status(done), "note": "unloading takes a minute or so; check "
                                            "printer_status for the step and any error"}


@mcp.tool(annotations=ACT)
@_readable
def ams_settings(read_on_insert: bool | None = None, read_on_power_up: bool | None = None,
                 remaining_estimate: bool | None = None, auto_refill: bool | None = None,
                 air_print_detect: bool | None = None, printer: str | None = None) -> dict:
    """Show the printer's AMS settings, and change the ones you pass (as Orca's AMS
    settings dialog). Doesn't heat or move anything by itself. With no setting given it
    only reads.

    read_on_insert: read a spool's RFID tag when it is inserted (the AMS turns the spool).
    read_on_power_up: read every slot's tag when the printer starts.
    remaining_estimate: estimate how much is left on Bambu spools (remain_pct in
    printer_status; start_print's warning that a spool won't finish needs it).
    auto_refill: when a spool runs out, carry on from another slot holding the same
    filament (same brand, type and colour).
    air_print_detect: stop when the nozzle prints in the air (clog or grinding).
    A value is null when this printer's report doesn't show it; such a setting can't be
    changed here. `settings` is what the printer reports after the change; `not_applied`
    lists what it hasn't taken (a printer or AMS without that feature ignores it)."""
    want = {"read_on_insert": read_on_insert, "read_on_power_up": read_on_power_up,
            "remaining_estimate": remaining_estimate, "auto_refill": auto_refill,
            "air_print_detect": air_print_detect}
    now = _printer(printer).ams_settings(**want)
    out = {"settings": now}
    if asked := {k: v for k, v in want.items() if v is not None}:
        out["changed"] = {k: v for k, v in asked.items() if now.get(k) == v}
        if missed := [k for k, v in asked.items() if now.get(k) != v]:
            out["not_applied"] = missed
    return out


@mcp.tool(annotations=ACT)
@_readable
def ams_k_profile(slot: int | None = None, external_spool: bool = False,
                  cali_idx: int | None = None, printer: str | None = None) -> dict:
    """The pressure-advance (K, flow dynamics) profile of an AMS slot or the external
    spool, as the PA Profile list in Orca's slot editor. Doesn't heat or move anything.

    Without cali_idx: the slot's current K and profile index (-1 = the default), and
    the printer's saved profiles for the filament in that slot and the installed
    nozzle (cali_idx, name, k). With cali_idx: select that profile for the slot
    (-1 = back to the default). Profiles are made by a flow-dynamics calibration on the
    printer or in Orca. Refused while printing, and on printers whose firmware keeps no
    profile list."""
    pr = _printer(printer)
    report = pr.report()
    p = report["print"]
    if int(p.get("cali_version", -1)) < 0:  # Orca offers the list only with cali_version >= 0
        raise RuntimeError("this printer's firmware reports no pressure-advance profile list")
    ams_id, slot_id, tray = amsmap.find_tray(report, slot, external_spool)
    where = amsmap.tray_name(ams_id, slot_id)
    fid, nozzle = tray.get("tray_info_idx") or "", p.get("nozzle_diameter")
    if not fid:
        raise RuntimeError(f"{where} has no filament set (see set_ams_filament)")
    to_orca = amsmap._bambu_to_orca()
    profiles = [f for f in pr.k_profiles(nozzle)
                if f["filament_id"] in (fid, to_orca.get(fid, fid))]
    out = {"tray": where, "filament_id": fid, "nozzle": amsmap.nozzle_text(nozzle),
           "current": {"cali_idx": tray.get("cali_idx"), "k": tray.get("k")}, "profiles": profiles}
    if cali_idx is None:
        return out
    if p.get("gcode_state") in amsmap.PRINTING:
        raise RuntimeError(f"printer is busy ({p.get('gcode_state')}): choose the profile after the print")
    pick = next((f for f in profiles if f["cali_idx"] == cali_idx), None)
    if cali_idx != -1 and pick is None:
        raise ValueError(f"no K profile {cali_idx} for {where}'s filament; "
                         f"choose from {[f['cali_idx'] for f in profiles]} or -1 (default)")
    pr.request(amsmap.k_select(report, ams_id, slot_id, cali_idx,
                               pick["filament_id"] if pick else fid, nozzle))
    now = tray
    for _ in range(4):  # the report can lag the command by a second or two
        time.sleep(1.5)
        _, _, now = amsmap.find_tray(pr.report(), slot, external_spool)
        if now.get("cali_idx") == cali_idx:
            break
    out["current"] = {"cali_idx": now.get("cali_idx"), "k": now.get("k")}
    if now.get("cali_idx") != cali_idx:
        out["warning"] = "the printer hasn't reported the change yet; check again"
    return out


@mcp.tool(annotations=READ)
@_readable
def list_printers(status: bool = False) -> dict:
    """Printers connected in OrcaSlicer (Device tab, LAN mode): name, serial, ip, model
    code and which one is selected in Orca. slice and every printer tool take `printer`
    (name or serial); without it, the one selected in Orca is used.
    status=true also asks each printer, one at a time (a few seconds each), and adds:
    reachable, state (IDLE, RUNNING, PAUSE, FINISH, FAILED...), job, progress_pct,
    nozzle_diameter and filaments (ams, slot, type, color per loaded tray). A printer
    that doesn't answer has reachable=false and an `error`; the others are still
    listed. Use it to pick the idle printer or the one with the right filament, and
    tell the user which printer you will use."""
    found = orca_printers.printers()
    if status:
        found = [{**p, **_live(p["serial"])} for p in found]
    return {"printers": found}


@mcp.tool(annotations=READ)
@_readable
def printer_status(printer: str | None = None) -> dict:
    """Printer state, current step, progress, temperatures, AMS trays and errors.
    Errors are explained: `error_text` is the text for `print_error`, and each entry of
    `errors` (the printer's HMS messages) has `code`, `level` (fatal | serious | common |
    info | unknown) and `text`. A text is null when Bambu's table has none for the code
    or the table could not be downloaded."""
    return _status(_printer(printer))


@mcp.tool(annotations=READ)
@_readable
def camera_frame(width: int = 1280, printer: str | None = None) -> Image:
    """One frame from the printer's chamber camera. Turn the chamber light on first
    if the frame is dark. Use it to check the bed is empty before printing."""
    pr = _printer(printer)
    fd, tmp = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        pr.frame(Path(tmp), width=width)
        return Image(data=Path(tmp).read_bytes(), format="jpeg")
    finally:
        Path(tmp).unlink(missing_ok=True)


@mcp.tool(annotations=ACT)
@_readable
def chamber_light(on: bool, printer: str | None = None) -> dict:
    """Turn the chamber light on or off."""
    return _printer(printer).light(on)


def _print_options(printer: str | None, **caller) -> dict:
    """start_print's `used` block. Orca saves the Print dialog options per printer
    model, so the model comes from Orca's own printer list; no printer is contacted."""
    try:
        model = guards.printer_model(orca_printers.connection(printer)[1])
    except Exception:  # no such printer: the start itself reports that
        model = ""
    return orca_choices.resolve_print(model, **caller)


@mcp.tool(annotations=DANGER)
@_readable
def start_print(file: str, ams_slots: list[int] | None = None, user_confirmed: bool = False,
                bed_leveling: str | None = None, flow_calibration: str | None = None,
                nozzle_offset_calibration: str | None = None,
                first_layer_inspection: bool = True,
                plate: int = 1, external_spool: bool = False, printer: str | None = None,
                accept_ams_warnings: bool = False, timelapse: bool | None = None) -> dict:
    """Upload a sliced .gcode.3mf and start printing it. The printer heats and moves.

    Only call after checking camera_frame shows an empty bed AND the user has said yes
    in this conversation; set user_confirmed=true to record that.
    Returns {"error": "not started, ..."} without starting when:
    - the file was sliced for another printer model or nozzle size than this printer
      (slice again for this printer). A side that can't be read doesn't block: the print
      starts and "warnings" says what was not checked.
    - the automatic AMS plan (see plan_ams_mapping) has no matching spool, or has any
      warning: colour far off, spool under 10%, two filaments on one spool. The result
      then holds the plan in ams_plan; show it to the user, then either pass the
      returned ams_slots back or set accept_ams_warnings=true.
    ams_slots overrides the plan: tray index per filament preset in the file, 0-based
    (AMS 1 slot 1 = 0, -1 = unused). external_spool=true prints from the external
    spool. Neither is checked for warnings.
    plate: which plate of the file to print (default 1). A file with several plates
    (see plates_detail from slice or sliced_info) is one print job per plate: start
    plate 1, and after it finishes and the bed is cleared, call again with plate=2.
    Options. bed_leveling, flow_calibration, nozzle_offset_calibration: off | on |
    auto; timelapse: true | false. Leave one out to use what the user last chose in
    Orca's Print dialog for this printer model; where Orca has none: auto, and
    timelapse off. The result's `used` block names each option's value and source
    ("caller", "orca" or "default"). It is also returned with the not-confirmed
    error, so call once without user_confirmed to tell the user the options first."""
    used = _print_options(printer, timelapse=timelapse, bed_leveling=bed_leveling,
                          flow_calibration=flow_calibration,
                          nozzle_offset_calibration=nozzle_offset_calibration)
    if not user_confirmed:
        return {"error": "not started: get the user's explicit OK, then pass user_confirmed=true",
                "used": used}
    opts = orca_choices.values(used)
    pr = _printer(printer)
    pre = guards.preflight(Path(file), pr.report(), guards.printer_model(pr.serial), plate=plate,
                           ams_slots=ams_slots, external_spool=external_spool,
                           accept_ams_warnings=accept_ams_warnings)
    if "error" in pre:
        return pre
    pr.print_file(Path(file), plate=plate, use_ams=pre["use_ams"], ams_mapping=pre["ams_mapping"],
                  ams_mapping2=pre["ams_mapping2"], leveling=opts["bed_leveling"],
                  flow=opts["flow_calibration"], nozzle_offset=opts["nozzle_offset_calibration"],
                  layer_inspect=first_layer_inspection, timelapse=opts["timelapse"])
    status = _status(pr)
    status["used"] = used
    if pre["plan"]:
        status["ams_plan"] = pre["plan"]
    if pre["warnings"]:
        status["warnings"] = pre["warnings"]
    # Start the background watcher so frames and events are recorded from layer 1.
    try:
        status["monitoring"] = _start_monitor(pr)
    except Exception as e:
        status["monitoring"] = {"error": str(e)}
    status["watch"] = ("Nobody is looking at this print yet. Call check_progress after the first "
                       "layer and then every few minutes (compare the camera to the expected "
                       "render: spaghetti, webbing, a detached part or a missing section mean "
                       "stop_print and tell the user). If you can't keep checking, say so plainly "
                       "to the user: only the printer's own spaghetti detector is watching.")
    return status


@mcp.tool(annotations=DANGER)
@_readable
def stop_print(printer: str | None = None) -> dict:
    """Stop (cancel) the current print. It cannot be resumed."""
    pr = _printer(printer)
    pr.stop()
    return _status(pr)


def _sent(status: dict, want: str, what: str) -> dict:
    """The printer finishes its current move first, so the first report can be the old state."""
    if status.get("state") != want:
        status["note"] = (f"{what} sent, but the printer still reports {status.get('state')}. "
                          "It may take a few seconds: check printer_status.")
    return status


@mcp.tool(annotations=ACT)
@_readable
def pause_print(printer: str | None = None) -> dict:
    """Pause the running print; resume_print continues it. Always allowed: use it when
    the camera shows something you are not sure about, and stop_print only when you
    are sure, since a stop cannot be undone. Tell the user what you saw.
    Returns {"error": "not paused: ..."} when no print is RUNNING."""
    pr = _printer(printer)
    refusal = pause_refusal(pr.report())
    if refusal:
        return {"error": refusal}
    return _sent(_explain(pr.pause(), pr.serial), "PAUSE", "pause")


@mcp.tool(annotations=DANGER)
@_readable
def resume_print(user_confirmed: bool = False, printer: str | None = None) -> dict:
    """Continue a paused print. The printer heats and moves.

    Only call after the user has said yes in this conversation, having seen why the
    print was paused (show them camera_frame); set user_confirmed=true to record that.
    Returns {"error": "not resumed: ..."} without that, and when the printer is not
    paused (state PAUSE)."""
    if not user_confirmed:
        return {"error": "not resumed: get the user's explicit OK, then pass user_confirmed=true"}
    pr = _printer(printer)
    refusal = resume_refusal(pr.report())
    if refusal:
        return {"error": refusal}
    return _sent(_explain(pr.resume(), pr.serial), "RUNNING", "resume")


@mcp.tool(annotations=ACT)
@_readable
def clear_error(printer: str | None = None) -> dict:
    """Dismiss the printer's pending print error (same as Orca's error dialog OK).
    A cancelled task leaves error 0300400C; that one does not block new prints."""
    pr = _printer(printer)
    pr.clear_error()
    return _status(pr)


_monitors: dict[str, Monitor] = {}  # one background watcher per printer serial


def _monitor_dir(name: str, serial: str) -> Path:
    """A printer's own log folder: its name (plus the serial's tail, since two printers
    can share a name), then one folder per start."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "printer"
    return WORK / "monitor" / f"{slug}-{serial[-4:]}" / time.strftime("%Y%m%d-%H%M%S")


def _start_monitor(pr: Printer, frame_every_layers: int = 10, frame_every_minutes: int = 5) -> dict:
    name, running = _printer_name(pr.serial), _monitors.get(pr.serial)
    if running and running.client:
        return {"already_running": True, "printer": name, "last_seq": running.seq,
                "log_dir": str(running.dir)}
    mon = Monitor(pr, _monitor_dir(name, pr.serial), frame_every_layers, frame_every_minutes * 60)
    mon.start()
    _monitors[pr.serial] = mon
    return {"started": True, "printer": name, "log_dir": str(mon.dir)}


def _watching() -> list[str]:
    return [_printer_name(serial) for serial in _monitors]


def _monitor_of(printer: str | None) -> tuple[str, Monitor | None]:
    """(printer name, its monitor or None), without contacting the printer."""
    serial = orca_printers.connection(printer)[1]
    return _printer_name(serial), _monitors.get(serial)


@mcp.tool(annotations=ACT)
@_readable
def start_monitoring(frame_every_layers: int = 10, frame_every_minutes: int = 5, printer: str | None = None) -> dict:
    """Start watching a printer in the background (one live connection per printer; each
    printer has its own monitor and log folder). Logs state and step changes, errors,
    every 10th layer, and saves camera frames every N layers / minutes and when a print
    pauses, fails or finishes. Read it with monitor_events(printer=...). start_print
    starts it for the printer it prints on. already_running=true means this printer is
    watched already (its settings are unchanged)."""
    return _start_monitor(_printer(printer), frame_every_layers, frame_every_minutes)


@mcp.tool(annotations=READ)
@_readable
def monitor_events(since_seq: int = 0, printer: str | None = None) -> dict:
    """One printer's events since a sequence number, plus its live status. Poll with the
    returned last_seq (sequence numbers are per printer). Event kinds: state, step,
    layer, error, hms, frame, frame_failed, disconnected. Look at 'frame' events'
    images to check the print visually.
    The status and 'hms' events carry the error texts, as in printer_status.
    printer: default the one selected in Orca; when that printer has no monitor the
    error names the printers that are being watched."""
    name, mon = _monitor_of(printer)
    if not mon:
        watching = ", ".join(_watching())
        raise RuntimeError(f"{name} is not being monitored; call start_monitoring. "
                           + (f"Watching: {watching} (pass printer=...)" if watching
                              else "No printer is being watched"))
    serial = mon.pr.serial
    events = [{**e, "hms": _with_text(e["hms"], serial)} if e["event"] == "hms" else e
              for e in mon.since(since_seq)]
    status = mon.snapshot()
    if status:
        _explain(status, serial)
    return {"printer": name, "connected": mon.connected, "status": status, "events": events,
            "last_seq": events[-1]["seq"] if events else since_seq}


@mcp.tool(annotations=ACT)
@_readable
def stop_monitoring(printer: str | None = None) -> dict:
    """Stop one printer's background monitor (default: the printer selected in Orca).
    Other printers' monitors keep running; `watching` lists them."""
    name, mon = _monitor_of(printer)
    if not mon:
        return {"running": False, "printer": name, "watching": _watching()}
    mon.stop()
    del _monitors[mon.pr.serial]
    return {"stopped": True, "printer": name, "log_dir": str(mon.dir), "watching": _watching()}


def _camera_image(pr: Printer) -> Image:
    fd, tmp = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        pr.frame(Path(tmp), width=1280)
        return Image(data=Path(tmp).read_bytes(), format="jpeg")
    finally:
        Path(tmp).unlink(missing_ok=True)


@mcp.tool(annotations=READ)
@_readable
def check_progress(file: str, plate: int = 1, printer: str | None = None) -> list:
    """Compare reality with the plan: a fresh camera frame next to a render of what the
    sliced file should look like at the printer's current layer, from the same camera
    viewpoint (calibrated P2S fisheye model). Use it to spot spaghetti, detached or
    shifted parts, or missing sections.

    file: the sliced file the print was started from. If the printer reports a different
    job, only the camera frame comes back, with file_matches=false and both names: there
    is nothing valid to compare. file_matches=null means the printer reported no job name,
    so the file could not be confirmed. Before layer 1 there is no expected render either."""
    pr = _printer(printer)
    report = pr.report()
    status = summarize(report)
    job = (report.get("print", {}).get("subtask_name") or "").strip() or None
    matches = same_job(file, job)
    layer = (status.get("layer") or [0, 0])[0] or 0
    info = {"printer_layer": layer, "state": status.get("state"), "step": status.get("step"),
            "progress_pct": status.get("progress_pct"), "printer_job": job,
            "file_job": job_name(file), "file_matches": matches}
    if matches is False:
        info["note"] = (f"Not compared: the printer's job is {job!r}, but this file would "
                        f"print as {job_name(file)!r}. The image is the camera frame only. "
                        f"Call again with the file the print was started from.")
        return [_camera_image(pr), json.dumps(info)]
    unconfirmed = ("" if matches else " The printer reported no job name, so it could not be "
                   "confirmed that it is printing this file.")
    if layer < 1:
        info["note"] = ("The printer has not started layer 1 yet, so there is nothing to "
                        "compare. The image is the camera frame only." + unconfirmed)
        return [_camera_image(pr), json.dumps(info)]
    tp = rgcode.load(Path(file), plate)
    upto = min(layer, len(tp.layer_z)) - 1
    # unique per render, so an image already shown in a chat never changes underneath it
    expected = (WORK / "previews" / f"{job_name(file)}-camera-{upto + 1}"
                f"-{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(2).hex()}.png")
    rpreview.render_camera(tp, expected, upto_layer=upto, width=1280)
    info.update(expected_upto_layer=upto + 1, file_layers=len(tp.layer_z),
                expected_image=str(expected),
                note="First image: camera. Second: expected print so far, rendered through the "
                     "calibrated camera model (same viewpoint and lens), so parts should line "
                     "up." + unconfirmed)
    return [_camera_image(pr), Image(path=expected), json.dumps(info)]


def main() -> None:
    from agentslicer.slicer import sync
    sync.warm()  # build profiles + settings catalogue for a new Orca version in the background
    mcp.run("stdio")


if __name__ == "__main__":
    main()
