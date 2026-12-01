"""The user's own choices saved in OrcaSlicer.conf, used instead of fixed defaults.

Every reader returns None when the config or the key is missing or malformed: a
tool must never fail because Orca has no saved value. Ported from OrcaSlicer v2.5.3:
- selected printer: "presets" -> "machine" (PresetBundle::export_selections; the
  section is cleared and only the printer written back).
- per-printer choices: "orca_presets", a list with one entry per printer preset
  (AppConfig m_printer_settings, written by export_selections): "machine",
  "process", "filament" (slot 1), "filament_01".. (slots 2+), "curr_bed_type".
- bed type: the BedType enum's number as a string (PrintConfig.hpp: 1 Cool, 2
  Engineering, 3 High Temp, 4 Textured PEI, 5 Textured Cool, 6 Supertack; 0 is
  btDefault and never a choice). Plater::priv::on_select_bed_type saves it under
  "app" -> "curr_bed_type" (the selected printer's) and in that printer's
  "orca_presets" entry; PresetBundle::load_selections reads the per-printer one.
- Print dialog options: a section named after the printer's model code (P2S = N7),
  SelectMachineDialog::save_option_vals: "timelapse" on | off, "bed_leveling",
  "flow_cali", "nozzle_offset_cali" off | on | auto. The "print" section ("1"/"0")
  is not the Print dialog's: AppConfig::set_defaults fills it with "1" and only the
  multi-printer send page reads it, so it is ignored here.
"""

from __future__ import annotations

from agentslicer.slicer import orca

# BedType enum value -> alias in orca.BED_TYPES
BED_TYPE_NUMBERS = {1: "cool", 2: "engineering", 3: "smooth_pei", 4: "textured_pei",
                    5: "textured_cool", 6: "supertack"}

MACHINE = "Bambu Lab P2S 0.4 nozzle"
PROCESS = "0.20mm Standard @BBL P2S"
FILAMENT = "Bambu PLA Basic @BBL P2S"
BED_TYPE = "supertack"

MODES = ("off", "on", "auto")
# start_print option -> (key in Orca's model section, default when Orca has none)
PRINT_OPTIONS = {"timelapse": ("timelapse", False), "bed_leveling": ("bed_leveling", "auto"),
                 "flow_calibration": ("flow_cali", "auto"),
                 "nozzle_offset_calibration": ("nozzle_offset_cali", "auto")}


def load() -> dict:
    """Orca's config, {} when there is none or it can't be read."""
    try:
        from agentslicer.bridge import orca_printers
        cfg = orca_printers._load()
    except Exception:
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _section(cfg: dict | None, key: str) -> dict:
    v = (cfg or {}).get(key) if isinstance(cfg, dict) else None
    return v if isinstance(v, dict) else {}


def _name(v) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


def machine(cfg: dict | None) -> str | None:
    """The printer preset selected in Orca."""
    return _name(_section(cfg, "presets").get("machine"))


def _saved(cfg: dict | None, machine_name: str | None) -> dict:
    """Orca's saved choices for one printer preset."""
    entries = cfg.get("orca_presets") if isinstance(cfg, dict) else None
    if not machine_name or not isinstance(entries, list):
        return {}
    return next((e for e in entries if isinstance(e, dict) and e.get("machine") == machine_name), {})


def process(cfg: dict | None, machine_name: str | None) -> str | None:
    """The process preset last used with this printer preset."""
    return _name(_saved(cfg, machine_name).get("process"))


def filaments(cfg: dict | None, machine_name: str | None) -> list[str] | None:
    """The filament presets last selected for this printer preset, slot 1 first."""
    saved = _saved(cfg, machine_name)
    first = _name(saved.get("filament"))
    if first is None:
        return None
    out = [first]
    while (more := _name(saved.get(f"filament_{len(out):02d}"))) is not None:
        out.append(more)
    return out


def _bed_alias(v) -> str | None:
    try:
        return BED_TYPE_NUMBERS.get(int(str(v).strip()))
    except (TypeError, ValueError):
        return None


def bed_type(cfg: dict | None, machine_name: str | None = None) -> str | None:
    """The plate last chosen for this printer preset, as an orca.BED_TYPES alias. The
    app-wide value belongs to the printer selected in Orca, so it only counts for that one."""
    saved = _bed_alias(_saved(cfg, machine_name).get("curr_bed_type"))
    if saved or (machine_name and machine_name != machine(cfg)):
        return saved
    return _bed_alias(_section(cfg, "app").get("curr_bed_type"))


def print_options(cfg: dict | None, model: str | None) -> dict:
    """The Print dialog options last used for a printer model code (P2S = N7):
    timelapse as a bool, the calibrations as off | on | auto; None where unsaved."""
    saved = _section(cfg, model) if model else {}
    out = {}
    for name, (key, _) in PRINT_OPTIONS.items():
        v = saved.get(key)
        if name == "timelapse":
            out[name] = {"on": True, "off": False}.get(v) if isinstance(v, str) else None
        else:
            out[name] = v if v in MODES else None
    return out


# ---- choosing: the caller's value, else the actual printer's (machine only), else
# Orca's when valid, else the default ----

def _unusable(kind: str, name: str, machine_name: str | None = None) -> str | None:
    """Why a saved profile can't be used for this slice, None when it can."""
    try:
        orca._profile_path(kind, name)
        if machine_name and not orca.compatible(kind, name, machine_name):
            return f"{name!r} is not compatible with {machine_name!r}"
    except Exception as e:
        return str(e)
    return None


def _choose(caller, saved, default, why_not: str | None = None) -> dict:
    if caller is not None:
        return {"value": caller, "source": "caller"}
    if saved is not None and why_not is None:
        return {"value": saved, "source": "orca"}
    out = {"value": default, "source": "default"}
    if saved is not None:
        out["orca_skipped"] = why_not
    return out


def _machine_default(machine_name: str, key: str, fixed: str, kind: str) -> str:
    """The printer preset's own default profile, as Orca picks one for a new printer
    (default_print_profile / default_filament_profile); else the fixed fallback."""
    try:
        v = orca.profile_value("machine", machine_name, key)
        v = v[0] if isinstance(v, list) and v else v
        if isinstance(v, str) and v and _unusable(kind, v) is None:
            return v
    except Exception:
        pass
    return fixed


def _nozzle(machine_name: str) -> str | None:
    try:
        v = orca.profile_value("machine", machine_name, "nozzle_diameter")
    except Exception:
        return None
    v = v[0] if isinstance(v, list) and v else v
    return str(v) if v not in (None, "", []) else None


def printer_machine(model: str | None, nozzle) -> tuple[str | None, str | None]:
    """(machine preset, None) for a printer's model name and installed nozzle, as Orca
    names them ("Bambu Lab P2S 0.4 nozzle"); (None, why) when there is no such preset."""
    try:
        size = float(nozzle)
    except (TypeError, ValueError):
        return None, "the printer did not report its nozzle size"
    if not model:
        return None, "Orca has no model saved for this printer"
    name = f"{model} {size:g} nozzle"
    why = _unusable("machine", name)
    return (None, f"no machine profile {name!r}: {why}") if why else (name, None)


def resolve_machine(caller: str | None = None, cfg: dict | None = None,
                    printer: dict | None = None) -> dict:
    """{"value", "source"} for the printer preset. printer: the actual printer the job
    is for, {"name", "machine", "skipped"} (machine from printer_machine, or None with
    the reason in skipped). It ranks after the caller and before Orca's saved choice."""
    cfg = load() if cfg is None else cfg
    if caller is None and printer and printer.get("machine"):
        return {"value": printer["machine"], "source": "printer", "printer": printer.get("name")}
    saved = machine(cfg)
    out = _choose(caller, saved, MACHINE, saved and _unusable("machine", saved))
    if caller is None and printer:
        out["printer_skipped"] = f"{printer.get('name')}: {printer.get('skipped')}"
    return out


def tray_filament(tray: dict, machine_name: str) -> tuple[str | None, str | None, list[str]]:
    """(profile, None, other matches) for what an AMS tray holds: the filament profile
    with the tray's filament id that fits the machine preset, a system or library one
    before the user's own (which share their parent's id), one made for this machine
    before a generic one. (None, why, []) when there is none here."""
    fid, label = tray.get("filament_id"), f"{tray.get('type') or 'filament'} ({tray.get('bambu_id') or 'no id'})"
    if not fid:
        return None, f"{tray['tray']} has no filament set (see set_ams_filament)", []
    try:
        names = orca.filaments_with_id(fid)
        fits = [n for n in names if orca.compatible("filament", n, machine_name)]
    except Exception as e:
        return None, f"could not read the filament profiles ({e})", []
    if not names:
        return None, f"no filament profile here for {tray['tray']}'s {label}", []
    if not fits:
        return None, (f"{tray['tray']}'s {label} has no profile compatible with "
                      f"{machine_name!r} (found: {', '.join(names[:5])})"), []
    made_for = lambda n: machine_name in (orca.profile_value("filament", n, "compatible_printers") or [])
    fits.sort(key=lambda n: (orca.is_user_preset("filament", n), not made_for(n)))
    return fits[0], None, fits[1:]


def printer_filaments(printer: dict | None, machine_name: str) -> dict | None:
    """The `used` entry for slicing with what the printer has loaded, or {"skipped": why}.
    One filament: the tray feeding the nozzle now when the printer says which, else the
    first loaded tray (lowest AMS slot, the external spool last). printer: resolve_machine's
    dict plus "trays" (ams.printer_trays, each with "tray" = its name) and "current"
    (the tray index feeding the nozzle, or None). None when no trays were read."""
    if not printer or printer.get("trays") is None:
        return None
    trays = printer["trays"]
    if not trays:
        return {"skipped": f"{printer.get('name')}: no filament is loaded"
                           + (f" ({printer['skipped']})" if printer.get("skipped") else "")}
    now = next((t for t in trays if t["index"] == printer.get("current")), None)
    tray = now or trays[0]
    profile, why, others = tray_filament(tray, machine_name)
    if profile is None:
        return {"skipped": f"{printer.get('name')}: {why}"}
    out = {"value": [profile], "source": "printer", "printer": printer.get("name"),
           "tray": tray["tray"], "tray_index": tray["index"],
           "picked_because": "it feeds the nozzle now" if now else
                             "it is the first loaded tray (the printer doesn't say which one is in use)",
           "color": "#" + tray["color"][:6] if tray.get("color") else None}
    if others:
        out["also_matching"] = others
    if len(trays) > 1:
        out["other_trays"] = [f"{t['tray']}: {t['type']} #{(t.get('color') or '')[:6]}"
                              for t in trays if t is not tray]
    return out


def resolve_slice(machine_name: str | None = None, process_name: str | None = None,
                  filament_names: list[str] | None = None, bed: str | None = None,
                  cfg: dict | None = None, printer: dict | None = None) -> dict:
    """What a slice uses and where each value came from: the `used` block. Orca's
    saved process and filament are the ones for the chosen printer preset, and are
    skipped (with the reason in orca_skipped) when missing here or not compatible
    with it. Only slot 1's filament is taken from Orca: its other slots belong to
    the project that was open, not to this model. printer: see resolve_machine; when
    it also carries the printer's loaded trays and no filaments are given, the filament
    is the one loaded there (printer_filaments), ranking before Orca's saved choice."""
    cfg = load() if cfg is None else cfg
    m = resolve_machine(machine_name, cfg, printer)
    name = m["value"]
    p_saved = process(cfg, name)
    f_saved = (filaments(cfg, name) or [None])[0]
    loaded = None if filament_names else printer_filaments(printer, name)
    used = {
        "machine": m,
        "nozzle": {"value": _nozzle(name), "source": m["source"]},
        "process": _choose(process_name, p_saved,
                           _machine_default(name, "default_print_profile", PROCESS, "process"),
                           p_saved and _unusable("process", p_saved, name)),
        "filaments": _choose(filament_names or None, f_saved and [f_saved],
                             [_machine_default(name, "default_filament_profile", FILAMENT, "filament")],
                             f_saved and _unusable("filament", f_saved, name)),
        "bed_type": _choose(bed, bed_type(cfg, name), BED_TYPE),
    }
    if loaded and "value" in loaded:
        color = loaded.pop("color")
        used["filaments"] = loaded
        if color:  # the tray's colour, so AMS matching finds the same tray again
            used["filament_colors"] = {"value": [color], "source": "printer"}
    elif loaded:
        used["filaments"]["printer_skipped"] = loaded["skipped"]
    return used


def resolve_print(model: str | None, cfg: dict | None = None, **caller) -> dict:
    """start_print's options and where each came from: the caller, the Print dialog
    choices Orca saved for this printer model, or the defaults."""
    cfg = load() if cfg is None else cfg
    saved = print_options(cfg, model)
    used = {}
    for name, (_, default) in PRINT_OPTIONS.items():
        value = caller.get(name)
        if value is not None and name != "timelapse" and value not in MODES:
            raise ValueError(f"{name} must be off, on or auto, not {value!r}")
        used[name] = _choose(value, saved[name], default)
    return used


def values(used: dict) -> dict:
    return {k: v["value"] for k, v in used.items()}
