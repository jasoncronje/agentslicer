"""Headless slicing through the OrcaSlicer CLI.

Profiles come from Orca's own source tree for the installed Orca version
(slicer.sync keeps them in the user cache, rebuilt on Orca updates). Passing system
profile files from a vendor tree lets the CLI resolve `inherits` itself
(PresetBundle::resolve_preset_config, manifest-backed path).

Setting overrides are passed as CLI flags (--sparse-infill-density 40%).
"""

from __future__ import annotations

import functools
import json
import re
import secrets
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

from . import plates, sync

VENDOR = "BBL"
# PresetBundle::ORCA_FILAMENT_LIBRARY: filaments only, mostly other brands. The CLI
# resolves a file from this tree as it does one from a vendor's (resolve_preset_config
# finds the manifest beside the folder), and already loads it as the base of every vendor.
LIBRARY = "OrcaFilamentLibrary"

# Names accepted by --curr-bed-type, keyed by short alias.
BED_TYPES = {
    "supertack": "Supertack Plate", "cool": "Cool Plate",
    "textured_cool": "Textured Cool Plate", "engineering": "Engineering Plate",
    "smooth_pei": "High Temp Plate", "textured_pei": "Textured PEI Plate",
}


class SliceError(RuntimeError):
    pass


def _profiles() -> Path:
    try:
        return sync.profiles_dir()
    except sync.SyncError as e:
        raise SliceError(str(e)) from e


def _manifest() -> dict:
    return json.loads((_profiles() / f"{VENDOR}.json").read_text(encoding="utf-8"))


KIND_KEYS = {"machine": "machine_list", "process": "process_list", "filament": "filament_list"}


def list_profiles(kind: str, contains: str = "", user: bool = True) -> list[str]:
    """kind: machine | process | filament. Instantiable system presets, then the user's
    own presets from Orca (user=False leaves those out)."""
    out = []
    for entry in _manifest()[KIND_KEYS[kind]]:
        name = entry["name"]
        if name.startswith("fdm_") or name.endswith("@base") or "common" in name or " template " in name:
            continue
        if contains.lower() in name.lower():
            out.append(name)
    if user:
        out += [n for n in user_custom(kind, contains) if n not in out]
    return out


@functools.lru_cache(maxsize=2)
def _library(root: Path) -> dict[str, dict]:
    """name -> {path, usable, printers} for every filament in Orca's filament library.
    usable: a preset to print with, not a parent; printers: its compatible_printers,
    empty when it fits every printer (as the "@System" ones do)."""
    try:
        entries = json.loads((root / f"{LIBRARY}.json").read_text(encoding="utf-8"))["filament_list"]
    except (OSError, KeyError, ValueError):  # an Orca without the library
        return {}
    out = {}
    for e in entries:
        path = root / LIBRARY / e["sub_path"]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out[e["name"]] = {"path": path, "usable": data.get("instantiation") == "true",
                          "inherits": data.get("inherits"),
                          "printers": data.get("compatible_printers")}
    for name, p in out.items():  # compatible_printers may come from a parent
        seen = {name}
        while p["printers"] is None:
            parent = out.get(p["inherits"])
            if parent is None or p["inherits"] in seen:
                break
            seen.add(p["inherits"])
            p = parent
        out[name]["printers"] = p["printers"] or []
    return out


def library_filaments(contains: str = "") -> list[str]:
    """Filaments from Orca's filament library whose name, or a printer they are made
    for, contains `contains`. Bambu's own manifest wins a shared name."""
    c = contains.lower()
    own = _system_paths("filament", library=False)
    return [n for n, p in _library(_profiles()).items()
            if p["usable"] and n not in own
            and (c in n.lower() or any(c in m.lower() for m in p["printers"]))]


def user_custom(kind: str, contains: str = "") -> list[str]:
    """The user's presets whose name, or the system preset they build on, contains
    `contains` (so "Overture TPU 95A" on Generic TPU @BBL P2S matches "P2S")."""
    c = contains.lower()
    out = []
    for n in user_presets(kind):
        try:
            base = system_base(kind, n) or ""
        except SliceError:
            base = ""
        if c in n.lower() or c in base.lower():
            out.append(n)
    return out


# ---- the user's own presets, as Orca loads them ----

def user_dir() -> Path | None:
    """Orca's active user preset folder: <data dir>/user/<app.preset_folder>, or
    user/default when nobody is signed in (PresetBundle::load_presets)."""
    from agentslicer.bridge import orca_printers
    try:
        conf = orca_printers.config_path()
        folder = (json.loads(conf.read_text(encoding="utf-8")).get("app") or {}).get("preset_folder")
    except Exception:  # no Orca config (e.g. a container without Orca's data dir)
        return None
    d = conf.parent / "user" / (folder or "default")
    return d if d.is_dir() else None


_USER_CACHE: dict = {}


def user_presets(kind: str) -> dict[str, Path]:
    """name -> file for the user's presets of a kind, including custom roots in base/
    (PresetCollection::load_presets loads base/ first)."""
    d = user_dir()
    if d is None:
        return {}
    dirs = [d / kind / "base", d / kind]
    stamp = tuple((x, x.stat().st_mtime_ns) for x in dirs if x.is_dir())
    hit = _USER_CACHE.get(kind)
    if hit and hit[0] == stamp:
        return hit[1]
    out: dict[str, Path] = {}
    for x, _ in stamp:
        for f in sorted(x.glob("*.json")):
            try:
                name = json.loads(f.read_text(encoding="utf-8")).get("name") or f.stem
            except (OSError, ValueError):
                continue
            out.setdefault(name, f)
    _USER_CACHE[kind] = (stamp, out)
    return out


def is_user_preset(kind: str, name: str) -> bool:
    return name not in _system_paths(kind) and name in user_presets(kind)


def _system_paths(kind: str, library: bool = True) -> dict[str, Path]:
    root = _profiles() / VENDOR
    own = {e["name"]: root / e["sub_path"] for e in _manifest()[KIND_KEYS[kind]]}
    if kind != "filament" or not library:
        return own
    return {**{n: p["path"] for n, p in _library(_profiles()).items()}, **own}


def _profile_path(kind: str, name: str) -> Path:
    path = _system_paths(kind).get(name) or user_presets(kind).get(name)
    if path is None:
        raise SliceError(f"unknown {kind} profile: {name!r} (use list_profiles)")
    return path


def _load_profile(kind: str, name: str) -> dict:
    return json.loads(_profile_path(kind, name).read_text(encoding="utf-8"))


def profile_value(kind: str, name: str, key: str):
    """A setting's value for a system or user profile, following its inherits chain."""
    seen = set()
    while name and name not in seen:
        seen.add(name)
        data = _load_profile(kind, name)
        if key in data:
            return data[key]
        name = data.get("inherits")
    return None


def system_base(kind: str, name: str) -> str | None:
    """The first system preset in a profile's inherits chain (itself if it is one);
    None for a custom root preset."""
    seen = set()
    while name and name not in seen:
        seen.add(name)
        if not is_user_preset(kind, name):
            return name
        name = _load_profile(kind, name).get("inherits")
    return None


def compatible(kind: str, name: str, machine: str) -> bool:
    """Whether a process or filament profile can be used with a machine preset, as
    Preset.cpp is_compatible_with_printer decides it from compatible_printers: an
    empty list fits every printer (compatible_printers_condition is not evaluated
    here); a user's machine preset also fits where the preset it inherits is listed."""
    listed = profile_value(kind, name, "compatible_printers") or []
    if not listed or machine in listed:
        return True
    return (is_user_preset("machine", machine)
            and _load_profile("machine", machine).get("inherits") in listed)


def filament_id(name: str) -> str:
    """Preset::filament_id as Orca loads it: a user preset that inherits takes its
    parent's id, whatever its own file says (PresetCollection::resolve_user_preset);
    a custom root keeps its own; system presets take theirs from their chain."""
    seen = set()
    while name and name not in seen:
        seen.add(name)
        data = _load_profile("filament", name)
        if is_user_preset("filament", name):
            if data.get("inherits"):
                name = data["inherits"]
                continue
            return data.get("filament_id") or ""
        return profile_value("filament", name, "filament_id") or ""
    return ""


@functools.lru_cache(maxsize=2)
def _system_filament_ids(root: Path) -> dict[str, list[str]]:
    """filament_id -> the system and library filament profiles that carry it. Every
    file is read once and the inherits chains followed in memory: going through
    filament_id() per profile takes most of a minute."""
    raw = {}
    for name, path in _system_paths("filament").items():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw[name] = (data.get("filament_id"), data.get("inherits"))
    out: dict[str, list[str]] = {}
    for name in list_profiles("filament", user=False) + library_filaments():
        fid, parent, seen = None, name, set()
        while parent in raw and parent not in seen and not fid:
            seen.add(parent)
            fid, parent = raw[parent]
        if fid:
            out.setdefault(fid, []).append(name)
    return out


def filaments_with_id(fid: str) -> list[str]:
    """Filament profiles whose Orca filament_id is `fid` (what an AMS slot holds, see
    bridge/ams.py): system and library profiles first, then the user's own, which take
    their parent's id."""
    if not fid:
        return []
    mine = []
    for name in user_custom("filament"):
        try:
            if filament_id(name) == fid:
                mine.append(name)
        except (SliceError, OSError, ValueError):
            continue
    system = _system_filament_ids(_profiles()).get(fid, [])
    return system + [n for n in mine if n not in system]


def user_setting_id(kind: str, name: str) -> str:
    """The cloud setting id Orca keeps for a user preset in its .info file."""
    path = user_presets(kind).get(name)
    info = path.with_suffix(".info") if path else None
    if not info or not info.is_file():
        return ""
    m = re.search(r"^setting_id\s*=\s*(\S*)", info.read_text(encoding="utf-8"), re.M)
    return "" if not m or m.group(1) == "null" else m.group(1)


# Settings that carry a maker's intent when their base profile can't be resolved here.
INTENT_KEYS = ("enable_support", "support_type", "support_style", "support_threshold_angle",
               "support_on_build_plate_only", "support_top_z_distance", "support_object_xy_distance",
               "sparse_infill_density", "sparse_infill_pattern", "wall_loops", "top_shell_layers",
               "bottom_shell_layers", "brim_type", "brim_width", "layer_height", "raft_layers",
               "seam_position", "ironing_type")
NOT_CARRIED = {"compatible_printers", "compatible_printers_condition", "inherits",
               "print_settings_id", "print_compatible_printers"}


def _norm(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, list):
        v = v[0] if len(v) == 1 else ",".join(map(str, v))
    return str(v).strip() if v is not None else None


# What a maker sets on purpose for a model: supports, strength, layer height, seam,
# ironing, brim and raft. Speeds, accelerations and flush/G-code settings are machine
# and slicer-version tuning, which the target profile should keep.
INTENT_PAGES = {"Strength", "Support"}
INTENT_GROUPS = {"Layer height", "Seam", "Ironing", "Brim", "Skirt", "Raft"}


def _is_intent(key: str, catalog: dict) -> bool:
    if re.search(r"speed|acceleration|jerk|flush|gcode", key):
        return False
    s = catalog.get(key)
    if not s:
        return key in INTENT_KEYS
    return s["kind"] == "process" and (s["page"] in INTENT_PAGES or s["group"] in INTENT_GROUPS)


def _project_config(path: Path) -> dict | None:
    try:
        with zipfile.ZipFile(path) as z:
            cfg = json.loads(z.read("Metadata/project_settings.config"))
    except (KeyError, OSError, ValueError, zipfile.BadZipFile):
        return None
    return cfg if isinstance(cfg, dict) else None


def _first(v) -> str:
    """The process entry of a per-preset list: the print preset comes first, then one
    entry per filament, then the printer (PresetBundle::full_fff_config)."""
    if isinstance(v, list):
        v = v[0] if v else ""
    return v if isinstance(v, str) else ""


def _changed_keys(cfg: dict) -> set[str] | None:
    """The process keys the project records as differing from its system parent
    (different_settings_to_system[0], read back by PresetBundle::load_config_file_config
    as different_values[0]); None when the file doesn't carry the list. Orca leaves the
    list out when every entry is empty, so None is not "nothing changed"."""
    if "different_settings_to_system" not in cfg:
        return None
    # escape_strings_cstyle: ';'-separated, quoted only when an item needs it.
    return {k.strip().strip('"') for k in _first(cfg["different_settings_to_system"]).split(";")
            if k.strip().strip('"')}


def _known_base(cfg: dict) -> str | None:
    """The process profile to compare against: the one the project names, else the
    parent it inherits from, whichever resolves here (system or user preset)."""
    for name in (cfg.get("print_settings_id"), _first(cfg.get("inherits_group")),
                 _first(cfg.get("inherits"))):
        if not name or not isinstance(name, str):
            continue
        try:
            _profile_path("process", name)
            return name
        except SliceError:
            continue
    return None


def _carriable(key: str, value, catalog: dict) -> str | None:
    """The value to pass on for a maker's setting, None when it shouldn't travel."""
    if key in NOT_CARRIED or not _is_intent(key, catalog):
        return None
    v = _norm(value)
    if v is None:
        return None
    spec = catalog.get(key, {})
    allowed = [a["value"] for a in spec.get("values") or []]
    if allowed and v not in allowed:
        return None  # e.g. another slicer's or an older Orca's value: the CLI rejects it
    if not _in_range(v, spec):
        return None  # e.g. -1 as "auto" from another slicer; Orca's CLI rejects it
    return v


def _differs(key: str, v: str, base: str, catalog: dict) -> bool:
    ref = profile_value("process", base, key)
    if ref is None:  # not set in the profile chain: Orca's default applies
        ref = catalog.get(key, {}).get("default")
    return _norm(ref) != v


def project_kept_settings(path: Path) -> tuple[dict, str]:
    """(settings, note): the print (process) settings a project .3mf's maker changed on
    purpose, e.g. a MakerWorld maker turning supports on, to carry over to another
    profile. Evidence, in order: the file's own different_settings_to_system list; else
    a diff against the profile it names or inherits from; else nothing, with a note
    saying why. A value is never carried just because its base is unknown here."""
    cfg = _project_config(path)
    if cfg is None:
        return {}, ""
    try:
        from .settings import _settings
        catalog = _settings()
    except Exception:
        catalog = {}
    changed = _changed_keys(cfg)
    if changed:
        kept = {k: _carriable(k, cfg[k], catalog) for k in changed if k in cfg}
        return {k: v for k, v in kept.items() if v is not None}, ""
    base = _known_base(cfg)
    if base is None:
        # An empty list under a named parent means "unchanged". Without a parent it is
        # also what a custom root preset writes, so that case is unknown, not unchanged.
        parent = _first(cfg.get("inherits_group")) or _first(cfg.get("inherits"))
        return {}, "" if changed is not None and parent else _unknown_base_note(path, cfg)
    if changed is not None:
        return {}, ""
    out = {}
    for key, value in cfg.items():
        v = _carriable(key, value, catalog)
        if v is not None and _differs(key, v, base, catalog):
            out[key] = v
    return out, ""


def _unknown_base_note(path: Path, cfg: dict) -> str:
    name = cfg.get("print_settings_id") or "an unnamed profile"
    return (f"{Path(path).name} was saved with the process profile {name!r}, which isn't "
            f"known here, and the file doesn't list what its maker changed from a system "
            f"profile. None of its print settings (supports, walls, infill, layer height...) "
            f"were applied: the chosen profile is used as is. Tell the user, and pass any "
            f"they want as overrides.")


def project_process_settings(path: Path) -> dict:
    """The settings half of project_kept_settings."""
    return project_kept_settings(path)[0]


def _in_range(v: str, spec: dict) -> bool:
    lo, hi = spec.get("min"), spec.get("max")
    if lo is None and hi is None or spec.get("type") not in ("int", "float", "percent",
                                                              "float or percent"):
        return True
    try:
        nums = [float(x.rstrip("%")) for x in v.split(",")]
    except ValueError:
        return True
    return all((lo is None or n >= lo) and (hi is None or n <= hi) for n in nums)


def _model_id(machine_profile: str) -> str:
    """Vendor model id (P2S = N7) from the machine's printer_model."""
    data = json.loads(_profile_path("machine", machine_profile).read_text(encoding="utf-8"))
    model = data.get("printer_model")
    for entry in _manifest()["machine_model_list"]:
        if entry["name"] == model:
            m = json.loads((_profiles() / VENDOR / entry["sub_path"]).read_text(encoding="utf-8"))
            return m.get("model_id", "")
    return ""


def _flag(key: str, value) -> list[str]:
    # --key=value works for every option type; a bare "--key value" would make
    # boolean options swallow the value as an input file (Config.cpp read_cli).
    if isinstance(value, bool):
        value = "1" if value else "0"
    return [f"--{key.replace('_', '-')}={value}"]


def output_name(stem: str, now: float | None = None) -> str:
    """A unique, readable name for a sliced file: <stem>-<YYYYMMDD-HHMMSS>-<4 hex>.gcode.3mf.
    It is also the job name on the printer's screen (bambu.job_name), so the stem is
    kept short."""
    stem = stem[:40].rstrip(" ._-") or "model"
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    return f"{stem}-{stamp}-{secrets.token_hex(2)}.gcode.3mf"


def job_dir(root: Path, now: float | None = None) -> Path:
    """A fresh scratch folder path for one slice (not created yet)."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    return root / f"{stamp}-{secrets.token_hex(4)}"


def prune(folder: Path, keep: int, min_age: float = 86400, pattern: str = "*",
          now: float | None = None) -> list[Path]:
    """Delete all but the `keep` newest entries matching `pattern`, never one changed
    in the last `min_age` seconds (a print may still be running from it). Returns
    what was deleted."""
    now = time.time() if now is None else now
    aged = []
    for f in folder.glob(pattern):
        try:
            aged.append((f.stat().st_mtime, f))
        except OSError:  # another call pruned it first
            pass
    aged.sort(key=lambda a: (a[0], a[1].name), reverse=True)
    gone = []
    for mtime, f in aged[max(keep, 0):]:
        if now - mtime < min_age:
            continue
        if f.is_dir():
            shutil.rmtree(f, ignore_errors=True)
        else:
            f.unlink(missing_ok=True)
        gone.append(f)
    return gone


def slice_models(models: list[Path], out_dir: Path, machine: str, process: str,
                 filaments: list[str], bed_type: str = "supertack",
                 overrides: dict | None = None, arrange: bool = True,
                 orient: bool = False, arrange_rotations: bool = False,
                 timeout: int = 600, work_dir: Path | None = None) -> dict:
    """Slice into out_dir under a unique name (output_name), so a re-slice never
    replaces a file a print was started from. Orca runs in work_dir, a scratch folder
    of this call's own (default: a fresh one under out_dir/jobs): its log and temp
    files have fixed names, so two slices must not share one. The folder is removed
    after a successful slice and kept after a failed one, for its orca.log."""
    out_dir.mkdir(parents=True, exist_ok=True)
    work = work_dir or job_dir(out_dir / "jobs")
    name = output_name(Path(models[0]).stem)
    while (out_dir / name).exists():
        name = output_name(Path(models[0]).stem)
    tmp_3mf = work / name
    try:
        exe = sync.orca_binary()
    except sync.SyncError as e:
        raise SliceError(str(e)) from e
    cmd = [str(exe), "--slice", "0",
           "--curr-bed-type", BED_TYPES.get(bed_type, bed_type),
           "--load-settings", f"{_profile_path('machine', machine)};{_profile_path('process', process)}",
           "--load-filaments", ";".join(str(_profile_path("filament", f)) for f in filaments),
           "--outputdir", str(work), "--export-3mf", name,
           # Orca's slicing warnings (e.g. "needs support" while support is off) only
           # reach result.json on Linux; its log has them on every platform.
           "--debug", "2", "--logfile", str(work / "orca.log")]
    # The CLI resolves a user preset's `inherits` through a preset bundle loaded from its
    # data dir, which is empty unless --datadir is given (OrcaSlicer.cpp resolve_preset).
    used = [("machine", machine), ("process", process)] + [("filament", f) for f in filaments]
    if any(is_user_preset(k, n) for k, n in used):
        cmd += ["--datadir", str(user_dir().parent.parent)]
    # --arrange 0 keeps every object where the input file puts it
    cmd += ["--arrange", "1" if arrange else "0"]
    if arrange and arrange_rotations:
        cmd += _flag("allow_rotations", True)
    if orient:
        cmd += ["--orient", "1"]
    for k, v in (overrides or {}).items():
        cmd += _flag(k, v)
    cmd += [str(Path(m).resolve()) for m in models]
    # The CLI writes its temp 3MF relative to the cwd, so run inside the scratch folder.
    work.mkdir(parents=True, exist_ok=True)
    def run(extra: list[str]):
        r = subprocess.run(cmd[:1] + extra + cmd[1:], cwd=work, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return r, (r.stdout + r.stderr).strip()

    r, log = run([])
    newer = None
    if r.returncode != 0 or not tmp_3mf.exists():
        newer = _newer_file(work / "orca.log")
        if newer:  # a project saved by a newer slicer: Orca's GUI opens these with a warning
            (work / "orca.log").unlink(missing_ok=True)
            r, log = run(["--allow-newer-file"])
    if r.returncode != 0 or not tmp_3mf.exists():
        errors = [l for l in log.splitlines() if re.search(r"error|fail|can not|invalid", l, re.I)]
        errors = _log_errors(work / "orca.log") + errors[-5:]
        raise SliceError(f"orca exit {r.returncode}: " + ("; ".join(errors) or log[-500:])
                         + f" (log: {work / 'orca.log'})")
    _patch_model_id(tmp_3mf, _model_id(machine))
    warnings = _slicing_warnings(work / "orca.log")
    if newer:
        warnings.insert(0, f"This project was saved by a newer slicer (file version {newer}) than "
                           "the installed OrcaSlicer; it was sliced anyway, but settings this "
                           "Orca doesn't know were ignored. Check the preview.")
    # moved in only once complete, so a reader never sees a half-written file
    out_3mf = Path(shutil.move(tmp_3mf, out_dir / name))
    shutil.rmtree(work, ignore_errors=True)
    result = {"file": str(out_3mf), **slice_info(out_3mf)}
    if warnings:
        result["orca_warnings"] = warnings
    return result


def _newer_file(logfile: Path) -> str | None:
    """The file version Orca's CLI refused as newer than itself ("Version Check: File
    Version X not supported by current cli version Y", OrcaSlicer.cpp), else None."""
    try:
        m = re.search(r"File Version (\S+) not supported by current cli version",
                      logfile.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    return m.group(1) if m else None


def _log_errors(logfile: Path, limit: int = 5) -> list[str]:
    """The last error lines of Orca's log, without their timestamp prefix: the CLI often
    prints only "run found error" and keeps the reason here."""
    try:
        lines = logfile.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    hits = [re.sub(r"^\[[^\]]*\]\s*(\[[^\]]*\]\s*)*", "", l).strip()
            for l in lines if re.search(r"\[error\]|\[fatal\]|not supported", l, re.I)]
    return list(dict.fromkeys(h for h in hits if h))[-limit:]


def _slicing_warnings(logfile: Path) -> list[str]:
    """Orca's NON_CRITICAL slicing warnings, as the GUI shows them (OrcaSlicer.cpp logs
    "plate N: found NON_CRITICAL slicing warnings: <text>"), e.g. PrintObject's
    "It seems object X has large overhangs. Please re-orient the object or enable
    support generation."."""
    try:
        text = logfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for m in re.finditer(r"found NON_CRITICAL slicing warnings: (.+)", text):
        w = m.group(1).strip()
        if w not in out:
            out.append(w)
    return out


def _patch_model_id(path: Path, model_id: str) -> None:
    """The CLI leaves printer_model_id blank; the GUI writes it (P2S = N7)."""
    if not model_id:
        return
    tmp = path.with_suffix(".tmp")
    with zipfile.ZipFile(path) as zi, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zo:
        for item in zi.infolist():
            data = zi.read(item.filename)
            if item.filename == "Metadata/slice_info.config":
                data = data.replace(b'key="printer_model_id" value=""',
                                    f'key="printer_model_id" value="{model_id}"'.encode())
            zo.writestr(item, data)
    shutil.move(tmp, path)


def _readable_time(secs: int) -> str:
    return f"{secs // 3600}h {secs % 3600 // 60}m"


def _plate_detail(index: int, block: str, objects: list[str] | None) -> dict:
    """One plate's estimates from its slice_info block. objects: the names in its
    plate_N.json, or None when the file has none (the block's <object> rows then)."""
    secs = int(float(plates.meta(block, "prediction") or 0))
    return {
        "plate": index,
        "print_time_s": secs,
        "print_time": _readable_time(secs),
        "weight_g": float(plates.meta(block, "weight") or 0),
        "filaments": [{"slot": int(f["id"]), "type": f.get("type"), "color": f.get("color"),
                       "used_g": float(f.get("used_g") or 0), "used_m": float(f.get("used_m") or 0)}
                      for f in plates.filament_rows(block) if f.get("id", "").isdigit()],
        "objects": objects if objects is not None else plates.object_names(block),
    }


def _plate_totals(details: list[dict]) -> dict:
    """Time, weight and filament use (per slot) summed over the plates."""
    slots: dict[int, dict] = {}
    for f in (f for d in details for f in d["filaments"]):
        t = slots.setdefault(f["slot"], dict(f, used_g=0.0, used_m=0.0))
        t["used_g"] = round(t["used_g"] + f["used_g"], 2)
        t["used_m"] = round(t["used_m"] + f["used_m"], 2)
    secs = sum(d["print_time_s"] for d in details)
    return {"print_time_s": secs, "print_time": _readable_time(secs),
            "weight_g": round(sum(d["weight_g"] for d in details), 2),
            "filaments": [slots[k] for k in sorted(slots)]}


def slice_info(path: Path, plate: int | None = None) -> dict:
    """Estimates and key settings from a sliced 3MF. Each plate is its own print job:
    plates_detail has one entry per plate with G-code, total sums them, and the
    top-level print_time/weight_g/filaments describe one plate, named in `plate`:
    the one asked for, else the first with G-code."""
    with zipfile.ZipFile(path) as z:
        info = z.read("Metadata/slice_info.config").decode()
        cfg = json.loads(z.read("Metadata/project_settings.config"))
        names = z.namelist()
        plate_objects = {}
        for n in names:
            m = re.fullmatch(r"Metadata/plate_(\d+)\.json", n)
            if m:
                objs = json.loads(z.read(n)).get("bbox_objects", [])
                plate_objects[int(m.group(1))] = [o.get("name") for o in objs]
        plate_objects = dict(sorted(plate_objects.items()))

    blocks = plates.blocks(info)
    sliced = sorted(int(m.group(1)) for n in names
                    if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n)))
    # a file without any G-code entry (a bare slice_info) still reports its blocks
    details = [_plate_detail(i, blocks.get(i, ""), plate_objects.get(i))
               for i in (sliced or sorted(blocks))]
    empty = sorted((set(blocks) | set(plate_objects)) - {d["plate"] for d in details})
    if plate is not None and plate not in {d["plate"] for d in details}:
        have = ", ".join(str(d["plate"]) for d in details) or "none"
        raise ValueError(f"no sliced plate {plate} in {path.name} (plates with G-code: {have})")
    top = next((d for d in details if plate in (None, d["plate"])),
               _plate_detail(1, info, None))
    result = {
        "print_time_s": top["print_time_s"],
        "print_time": top["print_time"],
        "weight_g": top["weight_g"],
        "plates": len(sliced),
        "plate": top["plate"],
        "plate_objects": plate_objects,
        "filaments": top["filaments"],
        "plates_detail": details,
        "total": _plate_totals(details),
        "bed_type": cfg.get("curr_bed_type"),
        "printer": cfg.get("printer_settings_id"),
        "process": cfg.get("print_settings_id"),
        "layer_height": cfg.get("layer_height"),
        "infill": (cfg.get("sparse_infill_density") or [None])[0]
                  if isinstance(cfg.get("sparse_infill_density"), list) else cfg.get("sparse_infill_density"),
        "supports": cfg.get("enable_support"),
    }
    if empty:
        result["empty_plates"] = empty
    if len(details) > 1:
        result["plate_note"] = (
            f"{len(details)} plates, each a separate print job. The top-level print_time, "
            f"weight_g and filaments are plate {top['plate']} only; plates_detail has every "
            f"plate and total their sum.")
    return result
