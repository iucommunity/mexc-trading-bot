"""Render backtest results (see results.py) into a self-contained HTML report."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

TEMPLATE = Path(__file__).with_name("report_template.html")
STANDALONE_HEAD = '<!doctype html>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'


def render_report(data: dict[str, Any], standalone: bool = True) -> str:
    """`standalone=False` omits the doctype/meta head, for hosts that wrap the page themselves."""
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8").replace("__DATA__", payload)
    return (STANDALONE_HEAD + html) if standalone else html


def write_report(data: dict[str, Any], path: Path, standalone: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(data, standalone), encoding="utf-8")
    return path
