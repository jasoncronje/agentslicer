"""Read OrcaSlicer's packed system profiles (<vendor>.opc) from the installed app.

Orca ships its vendor profiles as per-vendor preset caches instead of loose JSON.
Ported from OrcaSlicer v2.5.3 src/libslic3r/PresetCacheFormat.{hpp,cpp}
(VendorCacheFile, CacheDictionary) and the cereal serialize() members it relies
on (Config.hpp option types, Preset.hpp VendorProfile, Point.hpp Eigen vectors):

  header (20 bytes): magic "ZCRO" (0x4F52435A LE), format version, body size, CRC32
  body (cereal binary, little endian; sizes are uint64, strings length-prefixed):
    uint32 cache version, vendor name, vendor profile version,
    dictionary: option keys, their ConfigOptionType (uint16), enum value names,
    VendorMap (map<string, VendorProfile>),
    process / filament / machine entries: uint32 count, then per preset
      name, sub_path, config (uint32 n, then n x [uint16 key index, value]),
      inherits, includes, description, instantiation, setting_id, filament_id,
      renamed_from
    uint64 parse_errors

Values are turned back into the text a JSON profile carries (ConfigOption
serialize/vserialize), so the rest of AgentSlicer, and Orca's CLI, see the same
JSON profiles Orca's source tree has.
"""

from __future__ import annotations

import json
import math
import struct
import zlib
from pathlib import Path

MAGIC = 0x4F52435A
CACHE_VERSION = 2
VEC = 0x4000
(coFloat, coInt, coString, coPercent, coFloatOrPercent, coPoint, coPoint3, coBool,
 coEnum) = 1, 2, 3, 4, 5, 6, 7, 8, 9
coPointsGroups, coIntsGroups = 10 + VEC, 11 + VEC
INT_NIL = 2**31 - 1
BOOL_NIL = 255
ENUM_UNNAMED = 0


class OpcError(ValueError):
    pass


class _Reader:
    def __init__(self, data: bytes):
        self.b, self.i = data, 0

    def take(self, n: int) -> bytes:
        if self.i + n > len(self.b):
            raise OpcError("truncated preset cache")
        out = self.b[self.i:self.i + n]
        self.i += n
        return out

    def unpack(self, fmt: str):
        size = struct.calcsize("<" + fmt)
        return struct.unpack("<" + fmt, self.take(size))

    def u8(self): return self.unpack("B")[0]
    def u16(self): return self.unpack("H")[0]
    def u32(self): return self.unpack("I")[0]
    def u64(self): return self.unpack("Q")[0]
    def i32(self): return self.unpack("i")[0]
    def f64(self): return self.unpack("d")[0]

    def size(self) -> int:
        n = self.u64()
        if n > len(self.b):
            raise OpcError("size out of bounds")
        return n

    def string(self) -> str:
        return self.take(self.size()).decode("utf-8")

    def strings(self) -> list[str]:
        return [self.string() for _ in range(self.size())]


# ---- values as JSON profile text (ConfigOption::serialize / vserialize) ----

def _num(v: float) -> str:
    # Orca writes floats via float_to_string_decimal_point: shortest round-trip text
    if math.isnan(v):
        return "nil"
    s = repr(float(v))
    return s[:-2] if s.endswith(".0") else s


def _point(x: float, y: float) -> str:
    return f"{_num(x)}x{_num(y)}"


def _value(r: _Reader, typ: int, enums: list[str]):
    """One option's bytes -> JSON text: a string, or a list of strings for vectors."""
    if typ in (coEnum, coEnum + VEC):
        names = []
        for _ in range(r.u32()):
            idx = r.u16()
            if idx == ENUM_UNNAMED:
                raw = r.i32()
                names.append("nil" if raw == INT_NIL else str(raw))
            else:
                names.append(enums[idx])
        return names[0] if typ == coEnum else names
    if typ == coFloat:
        return _num(r.f64())
    if typ == coFloat + VEC:
        return [_num(r.f64()) for _ in range(r.size())]
    if typ == coInt:
        return str(r.i32())
    if typ == coInt + VEC:
        return ["nil" if (v := r.i32()) == INT_NIL else str(v) for _ in range(r.size())]
    if typ == coString:
        return r.string()
    if typ == coString + VEC:
        return r.strings()
    if typ == coPercent:
        return _num(r.f64()) + "%"
    if typ == coPercent + VEC:
        return [(lambda v: "nil" if math.isnan(v) else _num(v) + "%")(r.f64()) for _ in range(r.size())]
    if typ == coFloatOrPercent:
        v, pct = r.f64(), r.u8()
        return _num(v) + ("%" if pct else "")
    if typ == coFloatOrPercent + VEC:
        out = []
        for _ in range(r.size()):
            v, pct = r.f64(), r.u8()
            out.append("nil" if math.isnan(v) else _num(v) + ("%" if pct else ""))
        return out
    if typ == coPoint:
        return _point(r.f64(), r.f64())
    if typ == coPoint + VEC:
        return [_point(r.f64(), r.f64()) for _ in range(r.size())]
    if typ == coPoint3:
        return ",".join(_num(r.f64()) for _ in range(3))
    if typ == coBool:
        return "1" if r.u8() else "0"
    if typ == coBool + VEC:
        return ["nil" if (v := r.u8()) == BOOL_NIL else ("1" if v else "0") for _ in range(r.size())]
    if typ == coPointsGroups:
        groups = []
        for _ in range(r.size()):
            groups.append(",".join(_point(r.f64(), r.f64()) for _ in range(r.size())))
        return groups
    if typ == coIntsGroups:
        groups = []
        for _ in range(r.size()):
            groups.append(",".join(str(r.i32()) for _ in range(r.size())))
        return groups
    raise OpcError(f"unknown option type {typ:#x}")


# ---- vendor profile ----

def _vendor_profile(r: _Reader) -> dict:
    v = {"name": r.string(), "id": r.string(), "config_version": r.string(),
         "config_update_url": r.string(), "changelog_url": r.string(), "models": []}
    for _ in range(r.size()):
        m = {"id": r.string(), "name": r.string(), "model_id": r.string(),
             "technology": r.u8(), "family": r.string(),
             "variants": [r.string() for _ in range(r.size())],
             "default_materials": r.strings(), "not_support_bed_types": r.strings()}
        for k in ("bed_model", "bed_texture", "image_bed_type", "bottom_texture_end_name",
                  "use_double_extruder_default_texture", "bottom_texture_rect",
                  "bottom_texture_rect_longer", "middle_texture_rect", "hotend_model"):
            m[k] = r.string()
        v["models"].append(m)
    v["default_filaments"] = r.strings()
    v["default_sla_materials"] = r.strings()
    return v


def read(path: Path) -> dict:
    """{"vendor", "version", "vendors": {...}, "process"/"filament"/"machine": [preset]}.
    Each preset: name, sub_path, inherits, includes, description, instantiation,
    setting_id, filament_id, renamed_from, config (key -> JSON text)."""
    data = Path(path).read_bytes()
    if len(data) < 20:
        raise OpcError(f"{path}: not a preset cache")
    magic, version, size, crc = struct.unpack("<IIQI", data[:20])
    body = data[20:20 + size]
    if magic != MAGIC or len(body) != size:
        raise OpcError(f"{path}: not a preset cache")
    if zlib.crc32(body) != crc:
        raise OpcError(f"{path}: CRC mismatch")
    r = _Reader(body)
    if r.u32() != CACHE_VERSION:
        raise OpcError(f"{path}: preset cache format {version} (this reader knows {CACHE_VERSION}); "
                       "Orca changed its format, update slicer/opc.py")
    out = {"vendor": r.string(), "version": r.string()}
    keys, types, enums = r.strings(), [r.u16() for _ in range(r.size())], r.strings()
    if len(keys) != len(types):
        raise OpcError(f"{path}: bad dictionary")
    out["vendors"] = {}
    for _ in range(r.size()):
        name = r.string()
        out["vendors"][name] = _vendor_profile(r)
    for kind in ("process", "filament", "machine"):
        presets = []
        for _ in range(r.u32()):
            p = {"name": r.string(), "sub_path": r.string()}
            cfg = {}
            for _ in range(r.u32()):
                idx = r.u16()
                cfg[keys[idx]] = _value(r, types[idx], enums)
            p["config"] = cfg
            p["inherits"] = r.string()
            p["includes"] = r.strings()
            for k in ("description", "instantiation", "setting_id", "filament_id"):
                p[k] = r.string()
            p["renamed_from"] = r.strings()
            presets.append(p)
        out[kind] = presets
    out["parse_errors"] = r.u64()
    if r.i != len(body):
        raise OpcError(f"{path}: {len(body) - r.i} unread bytes")
    return out


def peek_version(path: Path) -> str | None:
    """The vendor profile version a cache was stamped with, without reading presets."""
    try:
        with Path(path).open("rb") as f:
            head = f.read(20 + 4 + 8 + 1024 + 8 + 1024)
        magic, _, _, _ = struct.unpack("<IIQI", head[:20])
        if magic != MAGIC:
            return None
        r = _Reader(head[20:])
        if r.u32() != CACHE_VERSION:
            return None
        r.string()
        return r.string()
    except (OSError, OpcError, struct.error, UnicodeDecodeError):
        return None


def _manifest_version(v: str) -> str:
    """2.8.0.16 -> 02.08.00.16, as the vendor JSON writes it."""
    return ".".join(p.zfill(2) for p in v.split("."))


def unpack(path: Path, dest: Path) -> dict:
    """Write a vendor cache out as Orca's source layout: <dest>/<vendor>.json (the
    manifest) and <dest>/<vendor>/{machine,process,filament}/*.json, the tree the
    CLI resolves `inherits` against. Returns counts."""
    d = read(path)
    vendor = d["vendor"]
    prof = d["vendors"].get(vendor, {})
    root = dest / vendor
    manifest = {"name": prof.get("name", vendor), "url": prof.get("config_update_url", ""),
                "version": _manifest_version(d["version"]), "force_update": "0",
                "description": "unpacked by AgentSlicer from Orca's installed preset cache",
                "machine_model_list": [], "process_list": [], "filament_list": [], "machine_list": []}
    for m in prof.get("models", []):
        sub = f"machine/{m['name']}.json"
        manifest["machine_model_list"].append({"name": m["name"], "sub_path": sub})
        model = {"type": "machine_model", "name": m["name"],
                 "nozzle_diameter": ";".join(m["variants"]), "bed_model": m["bed_model"],
                 "bed_texture": m["bed_texture"], "image_bed_type": m["image_bed_type"],
                 "bottom_texture_end_name": m["bottom_texture_end_name"],
                 "not_support_bed_type": ";".join(m["not_support_bed_types"]),
                 "family": m["family"], "machine_tech": "FFF" if m["technology"] == 0 else "SLA",
                 "model_id": m["model_id"], "default_materials": ";".join(m["default_materials"])}
        if m.get("hotend_model"):
            model["hotend_model"] = m["hotend_model"]
        _write(root / sub, model)
    for kind in ("process", "filament", "machine"):
        for p in d[kind]:
            manifest[f"{kind}_list"].append({"name": p["name"], "sub_path": p["sub_path"]})
            j = {"type": kind, "name": p["name"]}
            if p["inherits"]:
                j["inherits"] = p["inherits"]
            j["from"] = "system"
            for k in ("setting_id", "filament_id", "description", "instantiation"):
                if p[k]:
                    j[k] = p[k]
            if p["renamed_from"]:
                j["renamed_from"] = ";".join(p["renamed_from"])
            if p["includes"]:
                j["include"] = p["includes"]
            j.update(p["config"])
            _write(root / p["sub_path"], j)
    _write(dest / f"{vendor}.json", manifest)
    return {"vendor": vendor, "version": d["version"],
            **{k: len(d[k]) for k in ("process", "filament", "machine")}}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=4, ensure_ascii=False), encoding="utf-8")
