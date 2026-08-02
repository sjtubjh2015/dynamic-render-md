#!/usr/bin/env python3
"""Render the Jinja2 source template.md into output/template.md."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional, Sequence

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from jinja2.exceptions import TemplateError

import renderer_registry
from render_protocol import (
    RenderBlockError,
    extract_block_templates,
    update_blocks_file,
)


BASE_DIR = Path(__file__).resolve().parent
SOURCE_PATH = BASE_DIR / "template.md"
OUTPUT_PATH = BASE_DIR / "output" / "template.md"
MAX_OUTPUT_BYTES = 20 * 1024 * 1024


class RenderError(ValueError):
    """Raised when a render cannot be safely completed."""


def _validate_regular_file(path: Path, description: str) -> None:
    if path.is_symlink():
        raise RenderError(f"拒绝使用符号链接作为 {description}")
    if not path.exists() or not path.is_file():
        raise RenderError(f"{description} 不存在或不是普通文件：{path}")


def create_environment(template_directory: Path) -> Environment:
    """Create a restricted environment for trusted local Markdown templates."""
    return Environment(
        loader=FileSystemLoader(str(template_directory)),
        undefined=StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
        trim_blocks=False,
        lstrip_blocks=False,
    )


def _template_context() -> Dict[str, object]:
    def render(function_name: str, **parameters: object) -> str:
        return renderer_registry.render_function(
            function_name,
            parameters=parameters,
        )

    return {"render": render}


def render_document(source_path: Path = SOURCE_PATH) -> str:
    """Render the complete document in memory for tests and small callers."""
    source = Path(source_path)
    _validate_regular_file(source, "Jinja2 源模板")
    environment = create_environment(source.parent)
    template = environment.get_template(source.name)
    rendered = template.render(**_template_context())
    if len(rendered.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise RenderError("渲染结果超过允许大小")
    return rendered


def render_selected_blocks(
    keys: Sequence[str],
    source_path: Path = SOURCE_PATH,
) -> Dict[str, str]:
    """Render only selected block bodies from the source template."""

    source = Path(source_path)
    _validate_regular_file(source, "Jinja2 源模板")
    environment = create_environment(source.parent)
    block_templates = extract_block_templates(source, keys)
    context = _template_context()
    return {
        key: environment.from_string(block_template).render(**context)
        for key, block_template in block_templates.items()
    }


def _sha256_file(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


def render_to_path(
    source_path: Path = SOURCE_PATH,
    output_path: Path = OUTPUT_PATH,
    *,
    check_only: bool = False,
) -> bool:
    """Stream-render a template and atomically update the output file.

    Returns True if the rendered bytes differ from the existing output. With
    ``check_only=True``, the output is never replaced.
    """
    source = Path(source_path)
    output = Path(output_path)
    _validate_regular_file(source, "Jinja2 源模板")
    if output.is_symlink():
        raise RenderError("拒绝写入符号链接输出文件")
    if output.exists() and not output.is_file():
        raise RenderError(f"输出路径不是普通文件：{output}")
    output.parent.mkdir(parents=True, exist_ok=True)

    original_mode = output.stat().st_mode & 0o7777 if output.exists() else 0o644
    environment = create_environment(source.parent)
    template = environment.get_template(source.name)
    stream = template.stream(**_template_context())
    stream.enable_buffering(32)

    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.",
        suffix=".tmp",
        dir=str(output.parent),
        text=True,
    )
    temporary_path = Path(temporary_name)
    temporary_digest = hashlib.sha256()
    rendered_bytes = 0

    try:
        with os.fdopen(
            file_descriptor, "w", encoding="utf-8", newline=""
        ) as destination:
            file_descriptor = -1
            for chunk in stream:
                chunk_bytes = chunk.encode("utf-8")
                rendered_bytes += len(chunk_bytes)
                if rendered_bytes > MAX_OUTPUT_BYTES:
                    raise RenderError("渲染结果超过允许大小")
                destination.write(chunk)
                temporary_digest.update(chunk_bytes)
            destination.flush()
            os.fsync(destination.fileno())

        unchanged = output.exists() and _sha256_file(output) == temporary_digest.digest()
        if unchanged or check_only:
            temporary_path.unlink()
            return not unchanged

        os.chmod(temporary_path, original_mode)
        os.replace(temporary_path, output)
        return True
    except (OSError, UnicodeError, TemplateError, RenderError):
        if file_descriptor >= 0:
            try:
                os.close(file_descriptor)
            except OSError:
                pass
        try:
            temporary_path.unlink()
        except OSError:
            pass
        raise


def _seed_output_from_source(source: Path, output: Path) -> None:
    """Create ``output`` as a byte-for-byte copy of the raw source template.

    Used to bootstrap a keyed partial update when ``output`` does not exist
    yet: blocks other than the requested ones must stay untouched, so they
    are left as their literal, unrendered Jinja source rather than being
    evaluated.
    """
    if output.is_symlink():
        raise RenderError("拒绝写入符号链接输出文件")
    output.parent.mkdir(parents=True, exist_ok=True)

    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".tmp", dir=str(output.parent)
    )
    temporary_path = Path(temporary_name)
    try:
        with source.open("rb") as src, os.fdopen(file_descriptor, "wb") as dst:
            file_descriptor = -1
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(temporary_path, output)
    except OSError:
        if file_descriptor >= 0:
            try:
                os.close(file_descriptor)
            except OSError:
                pass
        try:
            temporary_path.unlink()
        except OSError:
            pass
        raise


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="使用 Jinja2 将 template.md 渲染为 output/template.md"
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=SOURCE_PATH,
        metavar="PATH",
        help="Jinja2 源模板路径，默认 template.md",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_PATH,
        metavar="PATH",
        help="渲染结果输出路径，默认 output/template.md",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只检查生成结果是否需要更新，不写入文件",
    )
    parser.add_argument(
        "--key",
        dest="keys",
        action="append",
        choices=renderer_registry.available_keys(),
        metavar="KEY",
        help="只更新指定 render block；可重复传入；省略时全量渲染",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    default_source = SOURCE_PATH.resolve()
    if args.source.resolve() == default_source and args.output.resolve() == default_source:
        print(
            f"错误：--source 和 --output 不能同时指向项目默认模板 {SOURCE_PATH}",
            file=sys.stderr,
        )
        return 1
    try:
        if not args.keys:
            changed = render_to_path(
                args.source, args.output, check_only=args.check
            )
        elif not args.output.exists():
            _validate_regular_file(args.source, "Jinja2 源模板")
            if args.check:
                changed = True
            else:
                _seed_output_from_source(args.source, args.output)
                changed = update_blocks_file(
                    args.output,
                    render_selected_blocks(args.keys, args.source),
                )
        else:
            changed = update_blocks_file(
                args.output,
                render_selected_blocks(args.keys, args.source),
                check_only=args.check,
            )
    except (
        OSError,
        UnicodeError,
        TemplateError,
        RenderError,
        RenderBlockError,
        renderer_registry.RendererError,
    ) as exc:
        print(f"错误：Jinja2 渲染失败：{exc}", file=sys.stderr)
        return 1

    target = f"blocks {', '.join(args.keys)}" if args.keys else str(args.output)

    if args.check:
        if changed:
            print(f"{target} 需要更新")
            return 1
        print(f"{target} 已是最新")
        return 0

    if changed:
        if args.keys:
            print(f"已更新 {target}：{args.output}")
        else:
            print(f"已生成：{args.output}")
    else:
        print(f"内容未变化：{args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
