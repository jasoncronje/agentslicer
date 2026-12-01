"""OrcaSlicer.conf parsing. Run: uv run --with pytest pytest tests/test_orca_config.py"""

import json

from agentslicer.bridge import orca_printers

CONF = json.dumps({"app": {"version": "2.5.3"}, "local_machines": {}}, indent=4)


def test_plain_json_is_unchanged():
    assert json.loads(orca_printers._json_text(CONF)) == json.loads(CONF)


def test_windows_checksum_line_is_dropped():
    text = CONF + "\n# MD5 checksum 0123456789ABCDEF0123456789ABCDEF\n"
    assert json.loads(orca_printers._json_text(text)) == json.loads(CONF)


def test_checksum_text_inside_a_value_is_kept():
    conf = json.dumps({"note": "x\n# MD5 checksum not the end", "k": 1})
    assert json.loads(orca_printers._json_text(conf))["k"] == 1
