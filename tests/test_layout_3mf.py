"""3MF reading for plate layout: part subtypes, units and non-printable items.

Run: uv run --with pytest pytest tests/test_layout_3mf.py
"""

import zipfile
from pathlib import Path

import numpy as np
import pytest

from agentslicer.slicer import layout

REPO = Path(__file__).resolve().parent.parent
CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
_CORNERS = [(x, y, z) for x in (0, 1) for y in (0, 1) for z in (0, 1)]
_FACES = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
          (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]


def cube(oid: int, size: float) -> str:
    """A mesh object: a cube from the origin to (size, size, size)."""
    v = "".join(f'<vertex x="{x * size}" y="{y * size}" z="{z * size}"/>' for x, y, z in _CORNERS)
    t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in _FACES)
    return (f'<object id="{oid}" type="model"><mesh><vertices>{v}</vertices>'
            f'<triangles>{t}</triangles></mesh></object>')


def model(resources: str, build: str = "", unit: str | None = "millimeter") -> str:
    u = f' unit="{unit}"' if unit else ""
    return (f'<?xml version="1.0" encoding="UTF-8"?><model{u} xmlns="{CORE}" xmlns:p="{PROD}">'
            f'<resources>{resources}</resources><build>{build}</build></model>')


def settings(parts: str, oid: int = 3, name: str = "bracket.stl") -> str:
    return (f'<?xml version="1.0" encoding="UTF-8"?><config><object id="{oid}">'
            f'<metadata key="name" value="{name}"/>{parts}</object></config>')


def part(pid: int, subtype: str, name: str) -> str:
    return (f'<part id="{pid}" subtype="{subtype}"><metadata key="name" value="{name}"/>'
            f'</part>')


def project(tmp_path: Path, second: str | None, config: bool = True, unit: str = "millimeter",
            item: str = "") -> Path:
    """Orca-style project: object 3 = a 20 mm cube (mesh 1) plus, when `second` is a
    subtype, a 5 mm cube (mesh 2) of that kind moved 30 mm along X, outside the first."""
    comps = '<component p:path="/3D/Objects/object_1.model" objectid="1"/>'
    meshes, parts = cube(1, 20), part(1, "normal_part", "body")
    if second:
        comps += ('<component p:path="/3D/Objects/object_1.model" objectid="2" '
                  'transform="1 0 0 0 1 0 0 0 1 30 0 0"/>')
        meshes += cube(2, 5)
        parts += part(2, second, "extra")
    root = model(f'<object id="3" type="model"><components>{comps}</components></object>',
                 f'<item objectid="3" transform="1 0 0 0 1 0 0 0 1 100 100 0" {item}/>', unit)
    path = tmp_path / "project.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", root)
        z.writestr("3D/Objects/object_1.model", model(meshes, unit=unit))
        if config:
            z.writestr("Metadata/model_settings.config", settings(parts))
    return path


def size(p: layout.Part) -> list[float]:
    flat = p.tris.reshape(-1, 3)
    return [round(float(s), 3) for s in flat.max(axis=0) - flat.min(axis=0)]


def read(path: Path) -> layout.Part:
    parts = layout.read_parts([path])
    assert len(parts) == 1
    return parts[0]


def test_normal_part_only(tmp_path):
    p = read(project(tmp_path, None))
    assert p.name == "bracket"
    assert size(p) == [20, 20, 20]
    assert len(p.tris) == 12
    assert p.dropped == []
    assert layout.dropped_warnings([p]) == []


def test_two_normal_parts_are_merged(tmp_path):
    p = read(project(tmp_path, "normal_part"))
    assert size(p) == [35, 20, 20]
    assert len(p.tris) == 24
    assert p.dropped == []


@pytest.mark.parametrize("subtype, label", [("modifier_part", "modifier"),
                                            ("support_blocker", "support blocker"),
                                            ("support_enforcer", "support enforcer")])
def test_modifier_dropped_and_reported(tmp_path, subtype, label):
    p = read(project(tmp_path, subtype))
    assert size(p) == [20, 20, 20]
    assert len(p.tris) == 12
    assert p.dropped == [f"{label} 'extra'"]
    warnings = layout.dropped_warnings([p, p])  # same file listed twice: one warning
    assert len(warnings) == 1
    assert f"{label} 'extra'" in warnings[0] and "'bracket'" in warnings[0]
    assert "project.3mf" in warnings[0] and "orca" in warnings[0]


def test_negative_part_raises(tmp_path):
    with pytest.raises(layout.LayoutError) as e:
        layout.read_parts([project(tmp_path, "negative_part")])
    msg = str(e.value)
    assert "'bracket'" in msg and "negative part" in msg and "'extra'" in msg
    assert 'arrange="orca"' in msg and 'arrange="off"' in msg


def test_no_model_settings_keeps_every_component(tmp_path):
    p = read(project(tmp_path, "negative_part", config=False))
    assert p.name == "object 3"
    assert size(p) == [35, 20, 20]
    assert p.dropped == []


def test_unit_inch_scales_to_mm(tmp_path):
    p = read(project(tmp_path, "normal_part", unit="inch"))
    # 20 in cube plus a 5 in cube moved 30 in: 35 x 20 x 20 in
    assert size(p) == [889.0, 508.0, 508.0]
    assert round(float(p.tris[:, :, 0].min()), 3) == 2540.0  # item moved 100 in along X


def test_missing_unit_is_millimeter(tmp_path):
    path = tmp_path / "plain.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", model(cube(1, 20), '<item objectid="1"/>', unit=None))
    assert size(read(path)) == [20, 20, 20]


def test_printable_0_is_skipped(tmp_path):
    root = model(cube(1, 20) + cube(2, 5),
                 '<item objectid="1" printable="0"/><item objectid="2" printable="1"/>')
    path = tmp_path / "two.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", root)
    assert size(read(path)) == [5, 5, 5]


def test_only_non_printable_items_raises(tmp_path):
    with pytest.raises(layout.LayoutError, match="no printable objects"):
        layout.read_parts([project(tmp_path, None, item='printable="0"')])


def test_object_with_only_a_modifier_raises(tmp_path):
    path = tmp_path / "mod.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", model(cube(1, 20), '<item objectid="1"/>'))
        z.writestr("Metadata/model_settings.config",
                   settings(part(1, "modifier_part", "m"), oid=1))
    with pytest.raises(layout.LayoutError, match="no printable part"):
        layout.read_parts([path])


def test_real_project_file_is_one_20mm_cube():
    p = read(REPO / "test" / "cube20-p2s.3mf")
    assert p.name == "cube20"
    assert size(p) == [20, 20, 20]
    assert len(p.tris) == 12
    assert p.dropped == []
    assert np.allclose(p.tris.reshape(-1, 3).min(axis=0), [118, 118, 0], atol=1e-3)
