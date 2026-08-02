"""Render the demo.summary Markdown block."""

from __future__ import annotations


def render_summary(title: str = "自动生成摘要") -> str:
    """Return a summary block.

    ``title`` demonstrates how a registered function can expose ordinary
    keyword arguments to callers.
    """

    return (
        f"> {title}。\n\n"
        "这是由 render function 生成的 Markdown 内容。"
    )
