"""What a project .3mf was made for: its filaments, which of them its objects use, and
its printer. Read straight from the zip, no Orca install needed.

Format: OrcaSlicer v2.5.3 src/libslic3r/Format/bbs_3mf.cpp. What the CLI does with a
project that has more filaments than --load-filaments gives: src/OrcaSlicer.cpp.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from . import orca

# Parts that put plastic down in their own filament; negative parts and support
# blockers/enforcers don't.
_FILAMENT_PARTS = {"", "normal_part", "modifier_part"}
_PAINT = re.compile(rb'\spaint_color="([0-9A-Fa-f]+)"')


def _list(v) -> list[str]:
    if v is None:
        return []
    return [str(x) for x in v] if isinstance(v, list) else [str(v)]


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _meta(el: ET.Element, key: str):
    for m in el.findall("metadata"):
        if m.get("key") == key:
            return m.get("value")
    return None


def _object_filaments(xml: bytes, count: int) -> set[int]:
    """Filament numbers named by `extruder` on objects and parts in
    Metadata/model_settings.config. As _BBS_3MF_Importer reads them: an object without
    one, with 0 or with one above the filament count prints in filament 1; a part
    without one or with 0 follows its object; an object's only part always does."""
    used = set()
    for obj in ET.fromstring(xml).findall("object"):
        own = _int(_meta(obj, "extruder"))
        own = own if 1 <= own <= count else 1
        used.add(own)
        parts = obj.findall("part")
        if len(parts) < 2:
            continue
        for part in parts:
            n = _int(_meta(part, "extruder"))
            if n and (part.get("subtype") or "") in _FILAMENT_PARTS:
                used.add(n if n <= count else 1)
    return used


def paint_filaments(code: str) -> set[int]:
    """Filament numbers painted on one triangle, from its paint_color attribute.
    The string is hex nibbles, last first (FacetsAnnotation::get_triangle_as_string).
    Each node of the triangle's split tree is one nibble, children following their
    parent (TriangleSelector::serialize): low two bits = number of split sides; for a
    leaf (0) the high two bits are the state, where 3 means "next nibble + 3" and a
    next nibble of 15 means "the one after + 18". State n is filament n, 0 unpainted."""
    nibbles = [int(c, 16) for c in reversed(code)]
    out, i = set(), 0
    while i < len(nibbles):
        x = nibbles[i]
        i += 1
        if x & 0b11:
            continue
        state = x >> 2
        if state == 3 and i < len(nibbles):
            state, i = nibbles[i] + 3, i + 1
            if state == 18 and i < len(nibbles):
                state, i = nibbles[i] + 18, i + 1
        out.add(state)
    return out - {0}


def _painted_filaments(z: zipfile.ZipFile, count: int) -> set[int]:
    """Filaments used through multi-colour painting, which no object names: the mesh
    files carry paint_color on the painted triangles."""
    used, seen = set(), set()
    for name in z.namelist():
        if not name.lower().endswith(".model"):
            continue
        for code in set(_PAINT.findall(z.read(name))) - seen:
            seen.add(code)
            used |= paint_filaments(code.decode())
    return {n for n in used if n <= count}


def _first_float(v) -> float | None:
    try:
        return float(_list(v)[0])
    except (IndexError, ValueError):
        return None


def model_wants(path: Path) -> dict | None:
    """What a project .3mf asks for, or None for a plain 3MF (no project settings):
    {"file", "filaments": [{"slot", "type", "colour", "profile", "used"}], "printer",
    "printer_model", "nozzle", "bed_type"}. `used` is false for a filament the project
    lists but no object, part or painted triangle prints with."""
    cfg = orca._project_config(Path(path))
    if cfg is None:
        return None
    names, types, colours = (_list(cfg.get(k)) for k in
                             ("filament_settings_id", "filament_type", "filament_colour"))
    count = max(len(names), len(types), len(colours))
    if not count:
        return None
    with zipfile.ZipFile(path) as z:
        try:
            used = _object_filaments(z.read("Metadata/model_settings.config"), count)
        except (KeyError, ET.ParseError):
            used = {1}  # no per-object data: everything prints in filament 1
        used |= _painted_filaments(z, count)

    def at(values, i):
        return values[i] if i < len(values) and values[i] else None

    return {
        "file": Path(path).name,
        "filaments": [{"slot": i + 1, "type": at(types, i), "colour": at(colours, i),
                       "profile": at(names, i), "used": i + 1 in used}
                      for i in range(count)],
        "printer": cfg.get("printer_settings_id") or None,
        "printer_model": cfg.get("printer_model") or None,
        "nozzle": _first_float(cfg.get("nozzle_diameter")),
        "bed_type": cfg.get("curr_bed_type") or None,
    }


def first_wants(models: list) -> dict | None:
    """model_wants of the first project 3MF among the models."""
    for m in models:
        if str(m).lower().endswith(".3mf"):
            wants = model_wants(Path(m))
            if wants:
                return wants
    return None


def _used(wants: dict) -> list[dict]:
    return [f for f in wants["filaments"] if f["used"]]


def _named(filaments: list[dict]) -> str:
    return ", ".join(f"slot {f['slot']} {f['type'] or 'unknown type'}"
                     + (f" {f['colour']}" if f["colour"] else "") for f in filaments)


def _missing(wants: dict, given: int) -> list[dict]:
    return [f for f in _used(wants) if f["slot"] > given]


def refuse_fewer_filaments(wants: dict, filaments: list[str]) -> None:
    """Raise when the model prints with a filament slot the slice wasn't given.

    Orca's CLI neither fails nor merges the colours then (OrcaSlicer.cpp, v2.5.3): the
    filament count stays the project's (filament_count = current_filaments_name.size()),
    each --load-filaments entry replaces its own slot, and the other slots keep the
    filament values saved in the file, because their refresh from system presets only
    runs without a new machine (`is_bbl_3mf && new_printer_name.empty()`). When every
    loaded filament is the same preset it also sets disable_wipe_tower_after_mapping,
    which turns enable_prime_tower off."""
    missing = _missing(wants, len(filaments))
    if not missing:
        return
    used, top = _used(wants), max(f["slot"] for f in missing)
    raise orca.SliceError(
        f"{wants['file']} prints in {len(used)} filaments ({_named(used)}), but only "
        f"{len(filaments)} filament profile{'s were' if len(filaments) != 1 else ' was'} "
        f"given. Orca would not merge the colours: it would still slice every one, with "
        f"{_named(missing)} taken from the filament settings saved in the file (made for "
        f"{wants['printer'] or 'another printer'}) instead of a profile you chose. Tell the "
        f"user what the model needs and pass one filament profile per slot up to slot {top}, "
        f"with matching material types and filament_colors. To slice with the file's saved "
        f"filaments for the slots you didn't give, pass keep_model_filaments=true. To print "
        f"it in one colour on purpose, give every part \"filament\": 1 (in placements, or in "
        f"`parts` with arrange=\"pack\"): the parts are then re-written as plain meshes in "
        f"that filament.")


def _type(name: str, value) -> str | None:
    try:
        return orca._norm(value("filament", name, "filament_type"))
    except orca.SliceError:  # unknown profile: the slice itself reports it
        return None


def _flattened_type_warnings(wants: dict, filaments: list[str], slots: list[int],
                             value) -> list[str]:
    """Re-written parts print in the slots their placements name, whatever slot the
    model gave them: warn for each material the model uses that none of those slots is."""
    given = {s: _type(filaments[s - 1], value) for s in slots if 0 < s <= len(filaments)}
    given = {s: t for s, t in given.items() if t}
    if not given:
        return []
    now = ", ".join(f"filament {s} ({filaments[s - 1]}, {t})" for s, t in given.items())
    return [
        f"{wants['file']} was made for {f['type']} in filament slot {f['slot']}"
        + (f" ({f['profile']})" if f["profile"] else "")
        + f", but its re-written parts print in {now}. Tell the user: the maker's settings "
        f"and the part itself may rely on {f['type']}. Give the parts that need it a "
        f"{f['type']} profile (a placement's \"filament\") unless they want it this way."
        for f in _used(wants)
        if f["type"] and f["type"].upper() not in {t.upper() for t in given.values()}]


def _type_warnings(wants: dict, filaments: list[str], value) -> list[str]:
    out = []
    for f in _used(wants):
        i = f["slot"] - 1
        if not f["type"] or i >= len(filaments):
            continue
        given = _type(filaments[i], value)
        if given and given.upper() != f["type"].upper():
            out.append(
                f"{wants['file']} was made for {f['type']} in filament slot {f['slot']}"
                + (f" ({f['profile']})" if f["profile"] else "")
                + f", but it is being sliced with {filaments[i]}, which is {given}. Tell the "
                f"user: the maker's settings and the part itself may rely on {f['type']}. "
                f"Pass a {f['type']} profile for that slot unless they want {given}.")
    return out


def _nozzle_warning(wants: dict, machine: str, value) -> list[str]:
    try:
        chosen = _first_float(value("machine", machine, "nozzle_diameter"))
    except orca.SliceError:
        return []
    if not wants["nozzle"] or not chosen or abs(chosen - wants["nozzle"]) < 1e-6:
        return []
    return [f"{wants['file']} was made for a {wants['nozzle']:g} mm nozzle"
            + (f" ({wants['printer']})" if wants["printer"] else "")
            + f", but it is being sliced for {machine} ({chosen:g} mm). Tell the user: thin "
            f"walls, small text and the maker's layer height may not suit this nozzle."]


def _same_preset_warning(wants: dict, filaments: list[str], colours: list[str] | None) -> list[str]:
    """Orca drops the prime tower when every loaded filament is one preset, unless
    --filament-colour names more than one colour (OrcaSlicer.cpp
    disable_wipe_tower_after_mapping)."""
    if len(_used(wants)) < 2 or len(set(filaments)) != 1 or len({c for c in colours or [] if c}) > 1:
        return []
    return [f"{wants['file']} prints in {len(_used(wants))} filaments, and every filament "
            f"given is the same profile ({filaments[0]}) with no differing filament_colors. "
            f"Orca then treats the print as one filament and turns the prime tower off. Pass "
            f"each slot's colour as filament_colors (or different profiles) to keep it."]


def _colours_lost(wants: dict, filaments: list[str], slots: list[int]) -> str:
    used = _used(wants)
    if slots == [1]:
        now = f"every part prints in filament 1 ({filaments[0]})"
    else:
        now = ("each part prints in the filament its placement names (filament "
               + ", ".join(str(s) for s in slots) + "; 1 where none is named)")
    return (f"{wants['file']} prints in {len(used)} filaments ({_named(used)}), but this "
            f"layout re-writes its parts as plain meshes, so the colours saved in the file "
            f"(per object, per part and painted) are lost: {now}. Tell the user. To keep "
            f"them, slice the 3MF itself: arrange=\"orca\" or \"off\", or pack / placements "
            f"with only x, y and rotation when it is the one model, saved for this bed with "
            f"one plate. To colour whole parts instead, give each placement a \"filament\".")


def model_warnings(wants: dict, machine: str, filaments: list[str], *, flattened: bool = False,
                   part_filaments: list[int] | None = None,
                   colours: list[str] | None = None, value=orca.profile_value) -> list[str]:
    """Plain sentences for the agent to pass on, about where the slice differs from
    what the model was made for. filaments: the profiles the slice uses, one per slot.
    flattened: the parts were re-written as plain meshes (pack / placements with a
    transform or filament, several models, or another bed), so the file's own colours
    are gone and each part prints in the slot its placement names. part_filaments:
    those slots (default: all in filament 1). value: profile_value, replaceable in
    tests."""
    out, used = [], _used(wants)
    slots = sorted(set(part_filaments or [1]))
    if flattened and len(used) > 1:
        out.append(_colours_lost(wants, filaments, slots))
    if not flattened:
        if missing := _missing(wants, len(filaments)):
            out.append(
                f"{wants['file']} prints in {len(used)} filaments but only {len(filaments)} "
                f"were given: {_named(missing)} use the filament settings saved in the file"
                + (f" (made for {wants['printer']})" if wants["printer"] else "")
                + ", not a profile you chose. Tell the user, and check those slots' material "
                "and temperatures against what is loaded before printing.")
        out += _same_preset_warning(wants, filaments, colours)
    types = (_flattened_type_warnings(wants, filaments, slots, value) if flattened
             else _type_warnings(wants, filaments, value))
    return out + types + _nozzle_warning(wants, machine, value)


def check(models: list, machine: str, filaments: list[str], *, flattened: bool = False,
          part_filaments: list[int] | None = None,
          keep_model_filaments: bool = False, colours: list[str] | None = None,
          value=orca.profile_value) -> tuple[dict | None, list[str]]:
    """(model_wants, model_warnings) for a slice, refusing one that was given fewer
    filaments than the model prints with unless keep_model_filaments says so."""
    wants = first_wants(models)
    if wants is None:
        return None, []
    if not flattened and not keep_model_filaments:
        refuse_fewer_filaments(wants, filaments)
    return wants, model_warnings(wants, machine, filaments, flattened=flattened,
                                 part_filaments=part_filaments, colours=colours, value=value)
