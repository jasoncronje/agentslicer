"""Settings catalogue parsed from OrcaSlicer's own source.

- src/libslic3r/PrintConfig.cpp: every setting's definition (PrintConfigDef:
  label, category, tooltip, type, unit, min/max, enum values, default, mode).
- src/slic3r/GUI/Tab.cpp (+ src/libslic3r/PublishSettings.cpp for its looped lists):
  where each setting sits in Orca's settings tabs (TabPrint / TabFilament /
  TabPrinter -> page -> option group), so the agent can browse settings the way a
  person browses Orca's UI.

slicer.sync fetches these files for the installed Orca version and calls build().
"""

from __future__ import annotations

import re
from pathlib import Path

FILES = {"PrintConfig.cpp": "src/libslic3r/PrintConfig.cpp", "Tab.cpp": "src/slic3r/GUI/Tab.cpp",
         "PublishSettings.cpp": "src/libslic3r/PublishSettings.cpp"}
TAB_KIND = {"TabPrint": "process", "TabFilament": "filament", "TabPrinter": "machine"}
TYPES = {  # ConfigOptionType -> plain type
    "coFloat": "float", "coFloats": "float list", "coInt": "int", "coInts": "int list",
    "coString": "string", "coStrings": "string list", "coPercent": "percent",
    "coPercents": "percent list", "coFloatOrPercent": "float or percent",
    "coFloatsOrPercents": "float or percent list", "coPoint": "point", "coPoints": "points",
    "coPoint3": "point3", "coBool": "bool", "coBools": "bool list", "coEnum": "enum",
    "coEnums": "enum list", "coPointsGroups": "point groups", "coIntsGroups": "int groups",
}
MODES = {"comSimple": "simple", "comAdvanced": "advanced", "comDevelop": "develop"}


def strip_comments(src: str) -> str:
    """Drop // and /* */ comments, keeping string literals intact."""
    out, i, n = [], 0, len(src)
    while i < n:
        c = src[i]
        if c == '"':
            j = i + 1
            while j < n and src[j] != '"':
                j += 2 if src[j] == "\\" else 1
            out.append(src[i:j + 1])
            i = j + 1
        elif src.startswith("//", i):
            i = src.find("\n", i)
            i = n if i < 0 else i
        elif src.startswith("/*", i):
            i = src.find("*/", i + 2)
            i = n if i < 0 else i + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def statements(block: str) -> list[str]:
    """Split on ';' outside string literals."""
    out, cur, i, n = [], [], 0, len(block)
    while i < n:
        c = block[i]
        if c == '"':
            j = i + 1
            while j < n and block[j] != '"':
                j += 2 if block[j] == "\\" else 1
            cur.append(block[i:j + 1])
            i = j + 1
            continue
        if c == ";":
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
        i += 1
    return out


def literal(expr: str) -> str | None:
    """Concatenated C string literals in an expression ("a" "b" -> "ab")."""
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', expr)
    if not parts:
        return None
    s = "".join(parts)
    s = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), s)
    return (s.replace("\\n", "\n").replace('\\"', '"').replace("\\t", "\t")
            .replace("\\\\", "\\"))


def number(expr: str):
    m = re.fullmatch(r"\s*(-?[\d.]+)[fF]?\s*", expr)
    if not m:
        return None
    v = float(m.group(1))
    return int(v) if v.is_integer() else v


def default_value(expr: str, enum_names: dict[str, str], enum_types: set[str] = frozenset()):
    """new ConfigOptionX(...) / {...} -> a readable default."""
    m = re.search(r"new\s+ConfigOption(\w+)(?:<[^>]*>)?\s*[({](.*)[)}]\s*$", expr, re.S)
    if not m:
        return None
    kind, body = m.groups()
    body = body.strip()
    if "nil_value" in body:  # nullable: unset means "use the printer/process value"
        return None
    s = literal(body)
    if s is not None and kind.startswith("String"):
        return s
    if kind.startswith("Enum"):
        names = [n.split("::")[-1] for n in re.findall(r"[A-Za-z_][\w:]*", body)
                 if n not in ("int", "std", "vector") and n.split("::")[-1] not in enum_types
                 and not n.endswith("Type")]
        vals = [enum_names.get(n, n) for n in names]
        return vals[0] if len(vals) == 1 and not kind.startswith("Enums") else vals
    if kind.startswith("Bool"):
        vals = re.findall(r"\b(true|false)\b", body)
        return vals[0] == "true" if len(vals) == 1 else [v == "true" for v in vals]
    nums = re.findall(r"-?\d+(?:\.\d+)?", body)
    if not nums:
        return body or None
    vals = [number(x) for x in nums]
    if kind == "FloatOrPercent" and "true" in body:
        return f"{vals[0]}%"
    if kind.startswith("Percent"):
        return f"{vals[0]}%" if len(vals) == 1 else [f"{v}%" for v in vals]
    return vals[0] if len(vals) == 1 and not kind.endswith("s") else vals


def parse_defs(src: str) -> dict[str, dict]:
    src = strip_comments(src)
    # enum constant -> serialized value, from the s_keys_map_* tables ({ "crosshatch", ipCrossHatch })
    # also per enum type (s_keys_map_<Enum>), since constants like "Default" repeat across enums
    enum_names, per_enum = {}, {}
    for t in re.finditer(r"s_keys_map_(\w+)\s*=?\s*\{(.*?)\n\}", src, re.S):
        table = {}
        for v, c in re.findall(r'\{\s*"([^"]+)"\s*,\s*(?:int\s*\()?\s*([\w:]+)\s*\)?\s*\}', t.group(2)):
            table[c.split("::")[-1]] = v
            enum_names.setdefault(c.split("::")[-1], v)
        per_enum[t.group(1)] = table
    heads = list(re.finditer(r'def\s*=\s*this->add(?:_nullable)?\(\s*"(\w+)"\s*,\s*(\w+)\s*\)\s*;', src))
    defs = {}
    for k, h in enumerate(heads):
        end = heads[k + 1].start() if k + 1 < len(heads) else len(src)
        key, typ = h.group(1), h.group(2)
        d = {"type": TYPES.get(typ, typ)}
        enum_values, enum_labels = [], []
        for st in statements(src[h.end():end]):
            m = re.match(r"def->(\w+)\s*(=|\s*\.\s*(?:push_back|emplace_back)\()(.*)$", st, re.S)
            if not m:
                m2 = re.match(r"def->set_default_value\((.*)\)$", st, re.S)
                if m2:
                    e = re.search(r"ConfigOptionEnum<(\w+)>", m2.group(1))
                    d["default"] = default_value(m2.group(1), {**enum_names, **per_enum.get(
                        e.group(1) if e else "", {})}, set(per_enum))
                continue
            field, op, rhs = m.groups()
            rhs = rhs.strip()
            if field == "enum_values" and "back" in op:
                v = literal(rhs)
                if v is not None:
                    enum_values.append(v)
            elif field == "enum_labels" and "back" in op:
                v = literal(rhs)
                if v is not None:
                    enum_labels.append(v)
            elif field in ("label", "full_label", "category", "tooltip", "sidetext"):
                v = literal(rhs)
                if v is not None:
                    d[{"sidetext": "unit"}.get(field, field)] = v
            elif field in ("min", "max"):
                v = number(rhs)
                if v is not None:
                    d[field] = v
            elif field == "mode":
                d["mode"] = MODES.get(rhs.split("::")[-1], rhs)
            elif field == "readonly" and rhs == "true":
                d["readonly"] = True
        if enum_values:
            d["values"] = ([{"value": v, "label": l} for v, l in zip(enum_values, enum_labels)]
                           if len(enum_labels) == len(enum_values) else enum_values)
        defs[key] = d
    # Filament overrides of printer retraction settings are generated in a loop from
    # filament_extruder_override_keys, copying the printer setting's definition.
    m = re.search(r"filament_extruder_override_keys\s*=\s*\{(.*?)\}", src, re.S)
    for key in re.findall(r'"(\w+)"', m.group(1) if m else ""):
        raw = key[len("filament_"):]
        if raw in defs and key not in defs:
            defs[key] = dict(defs[raw], default=None, overrides=raw,
                             mode="simple" if key in ("filament_retraction_length", "filament_z_hop",
                                                      "filament_long_retractions_when_cut",
                                                      "filament_retraction_distances_when_cut")
                             else "advanced")
    return defs


def publishable_lists(src: str) -> dict[str, list[str]]:
    """publishable_*_options() -> keys (PublishSettings.cpp), used by Tab.cpp loops."""
    src = strip_comments(src)
    out = {}
    for m in re.finditer(r"(publishable_\w+_options)\(\)\s*\{(.*?)\n\}", src, re.S):
        out[m.group(1)] = re.findall(r'\{\s*"(\w+)"\s*,', m.group(2))
    return out


def parse_tabs(src: str, lists: dict[str, list[str]]) -> list[dict]:
    """(kind, page, group, key) in UI order from TabPrint/TabFilament/TabPrinter."""
    src = strip_comments(src)
    func = re.compile(r"^\S[^\n;]*?\b(Tab\w+)::(\w+)\s*\([^;{]*\)\s*(?:const\s*)?\{", re.M)
    rows, seen = [], set()
    marks = list(func.finditer(src))
    for k, f in enumerate(marks):
        kind = TAB_KIND.get(f.group(1))
        if not kind:
            continue
        body = src[f.end():marks[k + 1].start() if k + 1 < len(marks) else len(src)]
        page = group = None
        token = re.compile(r'add_options_page\(\s*L\("([^"]+)"\)|new_optgroup\(\s*L\("([^"]+)"\)'
                           r'|(?:append_single_option_line|get_option|create_single_option_line)'
                           r'\(\s*"(\w+)"'
                           r'|for\s*\((?:[^:;{]|::)*:\s*\{([^}]*)\}\s*\)'
                           r'|for\s*\((?:[^:;{]|::)*:\s*(publishable_\w+_options)\(\)\s*\)')
        for t in token.finditer(body):
            if t.group(1):
                page, group = t.group(1), None
            elif t.group(2):
                group = t.group(2)
            elif page:
                keys = ([t.group(3)] if t.group(3) else
                        re.findall(r'"(\w+)"', t.group(4)) if t.group(4) is not None else
                        lists.get(t.group(5), []))
                for key in keys:
                    if (kind, key) not in seen:
                        seen.add((kind, key))
                        rows.append({"kind": kind, "page": page, "group": group or "", "key": key})
    return rows


def build(src_dir: Path, version: str) -> dict:
    """src_dir: an Orca checkout (or any dir with the FILES paths below it)."""
    defs = parse_defs((src_dir / FILES["PrintConfig.cpp"]).read_text(encoding="utf-8"))
    pub = src_dir / FILES["PublishSettings.cpp"]  # newer Orca only
    lists = publishable_lists(pub.read_text(encoding="utf-8")) if pub.exists() else {}
    tabs = parse_tabs((src_dir / FILES["Tab.cpp"]).read_text(encoding="utf-8"), lists)
    settings = {}
    for row in tabs:
        d = defs.get(row["key"])
        if d is None or row["key"] in settings:
            continue
        settings[row["key"]] = dict(kind=row["kind"], page=row["page"], group=row["group"], **d)
    return {"orca_version": version, "source": "PrintConfig.cpp + Tab.cpp + PublishSettings.cpp",
            "count": len(settings), "settings": settings}

