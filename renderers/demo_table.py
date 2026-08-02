"""Render the demo.table Markdown block."""

from __future__ import annotations


def render_table() -> str:
    """Return a deterministic example Markdown table."""

    return (
        "| 项目 | 数值 |\n"
        "| --- | ---: |\n"
        "| 示例 A | 12.34 |\n"
        "| 示例 B | 56.78 |"
    )
