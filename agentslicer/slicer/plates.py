"""Per-plate reading of a sliced 3MF's Metadata/slice_info.config.

The file is XML with one <plate> element per sliced plate, each holding its own
<metadata key= value=/> rows (index, prediction, weight, printer_model_id...),
<object name=/> rows and <filament id type color used_m used_g/> rows. Every plate
is a separate print job, so nothing here may be read across plates.
"""

from __future__ import annotations

import html
import re


def blocks(info: str) -> dict[int, str]:
    """Each <plate> element's inner text by its plate index (file order when a block
    has no index row)."""
    out = {}
    for pos, m in enumerate(re.finditer(r"<plate>(.*?)</plate>", info, re.S), 1):
        index = meta(m.group(1), "index")
        out[int(index) if index and index.isdigit() else pos] = m.group(1)
    return dict(sorted(out.items()))


def block(info: str, plate: int) -> str | None:
    """One plate's block, or None when the file has none for it."""
    return blocks(info).get(plate)


def meta(text: str, key: str) -> str | None:
    """A metadata row's value in text, or None."""
    m = re.search(rf'key="{re.escape(key)}" value="([^"]*)"', text)
    return html.unescape(m.group(1)) if m else None


def _rows(text: str, tag: str) -> list[dict]:
    return [{k: html.unescape(v) for k, v in re.findall(r'(\w+)="([^"]*)"', attrs)}
            for attrs in re.findall(rf"<{tag}\s([^>]*?)/>", text)]


def filament_rows(text: str) -> list[dict]:
    """The attributes of every <filament/> row in text."""
    return _rows(text, "filament")


def object_names(text: str) -> list[str]:
    """The name of every <object/> row in text."""
    return [o["name"] for o in _rows(text, "object") if o.get("name")]
