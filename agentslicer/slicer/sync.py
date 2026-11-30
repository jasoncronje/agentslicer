"""Everything AgentSlicer needs from OrcaSlicer, read from the installed Orca.

- Profiles: unpacked from the preset caches Orca itself loads (<vendor>.opc):
  the newer of the copy bundled with the app (resources/profiles) and the copy
  Orca's profile updater keeps in its data dir (system/). The unpacked JSON
  tree, which the CLI resolves `inherits` against, lives in
  ~/.cache/agentslicer/orca/profiles/<versions>/ and is rebuilt whenever Orca's
  caches change (app update or profile update), offline, in about a second.
- Bambu <-> Orca filament ids: resources/printers/bambu_filament_ids.json in
  the app.
- Settings catalogue (find_settings only): setting labels, ranges and tab layout
  exist only in Orca's C++ source, so three source files are downloaded over
  HTTPS for the installed version, once, into
  ~/.cache/agentslicer/orca/<version>/settings_catalog.json.

Orca is found via $AGENTSLICER_ORCA or the usual install locations on macOS,
Linux (package, AppImage, Docker) and Windows. Every check is cheap (file stats,
Info.plist), so an Orca or profile update is picked up on the next call.

`python -m agentslicer.slicer.sync` builds everything and prints the status; `--force`
rebuilds.
"""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import catalog, opc

RAW = "https://raw.githubusercontent.com/OrcaSlicer/OrcaSlicer/v{version}/{path}"
CACHE = Path(os.environ.get("AGENTSLICER_CACHE", Path.home() / ".cache" / "agentslicer")) / "orca"
VENDORS = ("BBL", "OrcaFilamentLibrary")
KEEP = 2
FORMAT = 3  # bump when the cache contents change, so existing caches rebuild
_lock = threading.Lock()


class SyncError(RuntimeError):
    pass


def _candidates() -> list[Path]:
    home = Path.home()
    out = [Path("/Applications/OrcaSlicer.app"), home / "Applications/OrcaSlicer.app"]  # macOS
    for name in ("orca-slicer", "OrcaSlicer", "orcaslicer"):  # Linux packages, Windows PATH
        found = shutil.which(name)
        if found:
            out.append(Path(found))
    out += [Path("/opt/orca-slicer/AppRun"), Path("/opt/OrcaSlicer/AppRun"),  # extracted AppImage
            Path("/usr/bin/orca-slicer"), Path("/usr/local/bin/orca-slicer")]
    for base in filter(None, (os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA"))):
        out.append(Path(base) / "OrcaSlicer" / "orca-slicer.exe")  # Windows
    return out


def orca_binary() -> Path:
    """The Orca executable: $AGENTSLICER_ORCA (binary, AppRun or .app), else the usual places."""
    env = os.environ.get("AGENTSLICER_ORCA")
    for p in ([Path(env).expanduser()] if env else _candidates()):
        if p.suffix == ".app":
            p = p / "Contents" / "MacOS" / "OrcaSlicer"
        if p.is_file():
            return p
    raise SyncError("OrcaSlicer not found; install it or set AGENTSLICER_ORCA to its executable "
                    "(e.g. /opt/orca-slicer/AppRun for an extracted AppImage)")


def installed_version() -> str:
    """Orca's version: Info.plist on macOS, else the CLI's --help banner ("OrcaSlicer-2.5.3:"),
    remembered per binary path + mtime so it runs once per install."""
    exe = orca_binary()
    plist = exe.parent.parent / "Info.plist"
    if plist.is_file():
        try:
            with plist.open("rb") as f:
                return plistlib.load(f)["CFBundleShortVersionString"]
        except (OSError, KeyError, plistlib.InvalidFileException):
            pass
    memo = CACHE / "versions.json"
    key = f"{exe.resolve()}:{exe.stat().st_mtime_ns}"
    try:
        known = json.loads(memo.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    if key in known:
        return known[key]
    try:
        r = subprocess.run([str(exe), "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SyncError(f"could not run {exe}: {e}")
    out = (r.stdout or "") + (r.stderr or "")
    m = re.search(r"OrcaSlicer-(\d[\w.\-]*?):?\s", out)
    version = m.group(1) if m else _embedded_version(exe)
    if not version:
        raise SyncError(f"could not read Orca's version from `{exe} --help` "
                        f"(exit {r.returncode}): {out.strip()[-600:]!r}")
    CACHE.mkdir(parents=True, exist_ok=True)
    known[key] = version
    memo.write_text(json.dumps(known), encoding="utf-8")
    return version


def _embedded_version(exe: Path) -> str | None:
    """The "OrcaSlicer/X.Y.Z" user-agent string compiled into Orca. Needed on Windows,
    where orca-slicer.exe is a GUI-subsystem launcher whose --help prints nothing and
    the code lives in OrcaSlicer.dll; also covers AppImage's AppRun wrapper."""
    import mmap
    pat = re.compile(rb"OrcaSlicer/(\d+\.\d+\.\d+[\w.\-]*)\x00")
    for f in (exe.parent / "OrcaSlicer.dll", exe.parent / "bin" / "orca-slicer", exe):
        if not f.is_file():
            continue
        with f.open("rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            m = pat.search(mm)
            if m:
                return m.group(1).decode()
    return None


def resources_dir() -> Path:
    """Orca's resources folder (macOS .app Resources, AppImage/Windows resources/)."""
    exe = orca_binary()
    for d in (exe.parent.parent / "Resources", exe.parent / "resources",
              exe.parent.parent / "resources", Path("/usr/share/OrcaSlicer/resources"),
              Path("/usr/share/orca-slicer/resources")):
        if (d / "profiles").is_dir():
            return d
    raise SyncError(f"Orca's resources folder not found next to {exe}")


def filament_ids_file() -> Path:
    return resources_dir() / "printers" / "bambu_filament_ids.json"


def _vendor_caches() -> dict[str, Path]:
    """Per vendor, the .opc Orca would load: the newer of bundled and updated."""
    from agentslicer.bridge import orca_printers  # Orca's data dir lookup
    bundled = resources_dir() / "profiles"
    out = {}
    for v in VENDORS:
        found = [bundled / f"{v}.opc"] + [d / "system" / f"{v}.opc" for d in orca_printers.data_dirs()]
        versions = [(f, opc.peek_version(f)) for f in found if f.is_file()]
        versions = [(f, ver) for f, ver in versions if ver]
        if not versions:
            raise SyncError(f"no readable {v}.opc in {bundled}: Orca's profile format may have changed "
                            "(update slicer/opc.py)")
        out[v] = max(versions, key=lambda fv: _vkey(fv[1]))[0]
    return out


def _vkey(v: str) -> list[int]:
    return [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v)]


def profiles_dir() -> Path:
    """The unpacked JSON profile tree for Orca's current preset caches."""
    caches = _vendor_caches()
    stamp = hashlib.sha1(json.dumps(
        [FORMAT] + [[str(f), f.stat().st_size, f.stat().st_mtime_ns] for f in caches.values()]
    ).encode()).hexdigest()[:12]
    d = CACHE / "profiles" / stamp
    if (d / "done.json").exists():
        return d
    with _lock:
        if not (d / "done.json").exists():
            d.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=d.parent) as tmp:
                stage = Path(tmp) / "out"
                try:
                    report = [opc.unpack(f, stage) for f in caches.values()]
                except opc.OpcError as e:
                    raise SyncError(f"could not read Orca's profiles: {e}") from e
                (stage / "done.json").write_text(json.dumps(
                    {"built_at": time.time(), "from": [str(f) for f in caches.values()],
                     "vendors": report}, indent=1), encoding="utf-8")
                if d.exists():
                    shutil.rmtree(d)
                stage.rename(d)
            _prune(d.parent)
    return d


def _fetch(version: str, path: str) -> bytes | None:
    url = RAW.format(version=version, path=path)
    req = urllib.request.Request(url, headers={"User-Agent": "agentslicer"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise SyncError(f"could not download {url}: {e}") from e
    except OSError as e:
        raise SyncError(f"could not download {url} (offline?): {e}") from e


def catalog_file() -> Path:
    """settings_catalog.json for the installed Orca, downloading its source once."""
    version = installed_version()
    d = CACHE / version
    f = d / "settings_catalog.json"
    if _ready(d):
        return f
    with _lock:
        if not _ready(d):
            build_catalog(version)
    return f


def build_catalog(version: str) -> dict:
    CACHE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
        src = Path(tmp) / "src"
        for name, path in catalog.FILES.items():
            data = _fetch(version, path)
            if data is None:
                if name == "PublishSettings.cpp":  # newer Orca only
                    continue
                raise SyncError(f"Orca {version} has no source tag on GitHub (nightly build?), "
                                "so find_settings can't be built; slicing still works")
            (src / path).parent.mkdir(parents=True, exist_ok=True)
            (src / path).write_bytes(data)
        try:
            cat = catalog.build(src, version)
        except (OSError, ValueError, AttributeError) as e:
            raise SyncError(f"could not parse Orca {version}'s settings (fix slicer/catalog.py): {e}")
        if cat["count"] < 300:
            raise SyncError(f"catalogue parse found only {cat['count']} settings for Orca {version}; "
                            "Orca's source layout changed (fix slicer/catalog.py)")
        warnings = []
        prev = _previous(version)
        if prev and _newer(version, prev["version"]) and cat["count"] < 0.9 * prev["settings"]:
            warnings.append(f"only {cat['count']} settings found vs {prev['settings']} for Orca "
                            f"{prev['version']}: Orca's source layout may have changed, so the "
                            "catalogue parser (slicer/catalog.py) may be missing settings")
        stage = Path(tmp) / "out"
        stage.mkdir()
        (stage / "settings_catalog.json").write_text(json.dumps(cat, ensure_ascii=False), encoding="utf-8")
        report = {"format": FORMAT, "version": version, "built": True, "built_at": time.time(),
                  "settings": cat["count"], "warnings": warnings,
                  "previous": prev and prev["version"]}
        (stage / "sync.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
        final = CACHE / version
        if final.exists():
            shutil.rmtree(final)
        stage.rename(final)
    _prune(CACHE, versions=True)
    return report


def _ready(d: Path) -> bool:
    try:
        return json.loads((d / "sync.json").read_text(encoding="utf-8")).get("format") == FORMAT
    except (OSError, ValueError):
        return False


def status() -> dict:
    """Sync report for the installed version (warnings included), without building."""
    version = installed_version()
    f = CACHE / version / "sync.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"version": version, "built": False}


def _newer(a: str, b: str) -> bool:
    return _vkey(a) > _vkey(b)


def _previous(version: str) -> dict | None:
    """sync.json of the newest other built version, to compare against."""
    reports = []
    for d in CACHE.glob("*/sync.json"):
        if d.parent.name != version:
            try:
                reports.append(json.loads(d.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
    return max((r for r in reports if "settings" in r), key=lambda r: r.get("built_at", 0), default=None)


def _prune(parent: Path, versions: bool = False) -> None:
    """Keep the newest KEEP builds under `parent`; drop leftovers of older formats."""
    marker = "sync.json" if versions else "done.json"
    dirs = [d for d in parent.iterdir() if d.is_dir() and not d.name.startswith("tmp")
            and not (versions and d.name == "profiles")]
    if versions:
        for d in dirs:
            if not _ready(d):
                shutil.rmtree(d, ignore_errors=True)
        dirs = [d for d in dirs if d.exists()]
    dirs.sort(key=lambda d: (d / marker).stat().st_mtime if (d / marker).exists() else 0, reverse=True)
    for d in dirs[KEEP:]:
        shutil.rmtree(d, ignore_errors=True)


def warm() -> None:
    """Unpack profiles and build the catalogue in the background at server start."""
    def run():
        for step in (profiles_dir, catalog_file):
            try:
                step()
            except Exception as e:  # reported again, with detail, on first real use
                print(f"agentslicer: {step.__name__} failed: {e}", file=sys.stderr)
    threading.Thread(target=run, daemon=True).start()


if __name__ == "__main__":
    v = installed_version()
    print("orca:", orca_binary(), v)
    print("profiles:", profiles_dir())
    print("filament ids:", filament_ids_file(), filament_ids_file().exists())
    if "--force" in sys.argv or not _ready(CACHE / v):
        print(json.dumps(build_catalog(v), indent=1))
    else:
        print(json.dumps(status(), indent=1))
