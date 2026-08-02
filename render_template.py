#!/usr/bin/env python3
"""Render the Jinja2 source template.md into output/template.md.

This module owns the whole pipeline in one place: the RENDER:START/END
block protocol (parsing, validation, atomic in-place replacement), the
static renderer registry (key -> Python function whitelist), and the CLI
entry point that ties them together.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, Mapping, Optional, Sequence, Set, Tuple

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from jinja2.exceptions import TemplateError

# from renderers.demo_summary import render_summary
# from renderers.demo_table import render_table


BASE_DIR = Path(__file__).resolve().parent
SOURCE_PATH = BASE_DIR / "template.md"
OUTPUT_PATH = BASE_DIR / "output" / "template.md"
MAX_OUTPUT_BYTES = 20 * 1024 * 1024

KEY_MAX_LENGTH = 96
MAX_BLOCK_BYTES = 8 * 1024 * 1024
MAX_RENDERED_BLOCK_BYTES = 8 * 1024 * 1024

_KEY_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
_MARKER_RE = re.compile(
    r'^<!-- RENDER:(?P<kind>START|END) key="(?P<key>[^"]+)" -->$'
)


class RenderBlockError(ValueError):
    """Raised when the rendered output has invalid keyed block markers."""


class RendererError(ValueError):
    """Raised when a registered render function fails or returns bad data."""


class RenderError(ValueError):
    """Raised when a render cannot be safely completed."""


# ---------------------------------------------------------------------------
# RENDER:START/END block protocol: parsing, extraction, atomic replacement.
# ---------------------------------------------------------------------------


def validate_key(key: str) -> str:
    if not isinstance(key, str) or not 1 <= len(key) <= KEY_MAX_LENGTH:
        raise RenderBlockError("render block key 长度或类型无效")
    if _KEY_RE.fullmatch(key) is None:
        raise RenderBlockError(
            "render block key 只能包含小写字母、数字、点、短横线和下划线"
        )
    return key


def _parse_marker(line: str) -> Tuple[str, str] | None:
    if not line.startswith("<!-- RENDER:"):
        return None
    match = _MARKER_RE.fullmatch(line)
    if match is None:
        raise RenderBlockError(f"非法 render block 标记：{line!r}")
    return match.group("kind"), validate_key(match.group("key"))


def _line_text(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith("\n") or line.endswith("\r"):
        return line[:-1]
    return line


def _newline(first_line: str) -> str:
    return "\r\n" if first_line.endswith("\r\n") else "\n"


def _sha256_file(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


def extract_block_templates(path: Path, keys: Iterable[str]) -> Dict[str, str]:
    """Extract the Jinja body of selected keyed blocks from a source template."""

    requested = [validate_key(key) for key in keys]
    if not requested:
        raise RenderBlockError("至少需要选择一个 render block")
    if len(set(requested)) != len(requested):
        raise RenderBlockError("render block key 重复选择")

    target = Path(path)
    if target.is_symlink():
        raise RenderBlockError("拒绝读取符号链接模板文件")
    if not target.exists() or not target.is_file():
        raise RenderBlockError(f"模板文件不存在：{target}")

    requested_set = set(requested)
    extracted: Dict[str, str] = {}
    seen_keys: Set[str] = set()
    active_key: str | None = None
    body: list[str] = []

    with target.open("r", encoding="utf-8", newline="") as source:
        for raw_line in source:
            parsed = _parse_marker(_line_text(raw_line))
            if active_key is not None:
                if parsed is None:
                    body.append(raw_line)
                    continue
                kind, key = parsed
                if kind != "END":
                    raise RenderBlockError(
                        f"render block {active_key!r} 中出现嵌套 START"
                    )
                if key != active_key:
                    raise RenderBlockError(
                        f"render block 结束标记 {key!r} 与开始标记 "
                        f"{active_key!r} 不匹配"
                    )
                if active_key in requested_set:
                    extracted[active_key] = "".join(body)
                active_key = None
                body = []
                continue

            if parsed is None:
                continue
            kind, key = parsed
            if kind == "END":
                raise RenderBlockError(f"render block {key!r} 没有对应的 START 标记")
            if key in seen_keys:
                raise RenderBlockError(f"render block key {key!r} 重复")
            seen_keys.add(key)
            active_key = key
            body = []

        if active_key is not None:
            raise RenderBlockError(f"render block {active_key!r} 缺少 END 标记")

    missing = requested_set - set(extracted)
    if missing:
        missing_text = ", ".join(sorted(missing))
        raise RenderBlockError(f"模板中找不到 render block：{missing_text}")
    return {key: extracted[key] for key in requested}


def _prepared_content(content: str) -> Tuple[str, ...]:
    if not isinstance(content, str):
        raise RenderBlockError("render block 内容必须是字符串")
    if len(content.encode("utf-8")) > MAX_BLOCK_BYTES:
        raise RenderBlockError("render block 内容过大")
    if "<!-- RENDER:" in content:
        raise RenderBlockError("render block 内容不能包含嵌套 RENDER 标记")
    return tuple(content.strip("\r\n").splitlines())


def update_blocks_file(
    path: Path,
    replacements: Mapping[str, str],
    *,
    check_only: bool = False,
) -> bool:
    """Replace selected blocks in one streaming pass and atomically install it."""
    if not replacements:
        raise RenderBlockError("至少需要选择一个 render block")

    prepared: Dict[str, Tuple[str, ...]] = {}
    for key, content in replacements.items():
        validated_key = validate_key(key)
        if validated_key in prepared:
            raise RenderBlockError(f"render block key {key!r} 重复")
        prepared[validated_key] = _prepared_content(content)

    target = Path(path)
    if target.is_symlink():
        raise RenderBlockError("拒绝写入符号链接输出文件")
    if not target.exists() or not target.is_file():
        raise RenderBlockError(f"输出文件不存在：{target}")

    original_mode = target.stat().st_mode & 0o7777
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
        text=True,
    )
    temporary_path = Path(temporary_name)
    updated_digest = hashlib.sha256()
    seen_keys: Set[str] = set()
    replaced_keys: Set[str] = set()
    active_key: str | None = None
    replacing_active = False
    file_descriptor_open = True

    try:
        with target.open("r", encoding="utf-8", newline="") as source:
            first_line = source.readline()
            newline = _newline(first_line)
            with os.fdopen(
                file_descriptor, "w", encoding="utf-8", newline=""
            ) as destination:
                file_descriptor_open = False

                def write(chunk: str) -> None:
                    destination.write(chunk)
                    updated_digest.update(chunk.encode("utf-8"))

                def source_lines() -> Iterator[str]:
                    if first_line:
                        yield first_line
                    yield from source

                for raw_line in source_lines():
                    parsed = _parse_marker(_line_text(raw_line))

                    if active_key is not None:
                        if parsed is None:
                            if not replacing_active:
                                write(raw_line)
                            continue

                        kind, key = parsed
                        if kind != "END":
                            raise RenderBlockError(
                                f"render block {active_key!r} 中出现嵌套 START"
                            )
                        if key != active_key:
                            raise RenderBlockError(
                                f"render block 结束标记 {key!r} 与 "
                                f"开始标记 {active_key!r} 不匹配"
                            )
                        write(raw_line)
                        active_key = None
                        replacing_active = False
                        continue

                    if parsed is None:
                        write(raw_line)
                        continue

                    kind, key = parsed
                    if kind == "END":
                        raise RenderBlockError(
                            f"render block {key!r} 没有对应的 START 标记"
                        )
                    if key in seen_keys:
                        raise RenderBlockError(f"render block key {key!r} 重复")
                    seen_keys.add(key)

                    replacing_active = key in prepared
                    if replacing_active:
                        if not raw_line.endswith(("\n", "\r")):
                            raise RenderBlockError("START 标记必须独占一行")
                        replaced_keys.add(key)
                        write(raw_line)
                        write(newline)
                        for content_line in prepared[key]:
                            write(content_line + newline)
                        write(newline)
                    else:
                        write(raw_line)
                    active_key = key

                if active_key is not None:
                    raise RenderBlockError(
                        f"render block {active_key!r} 缺少 END 标记"
                    )
                missing = set(prepared) - replaced_keys
                if missing:
                    missing_text = ", ".join(sorted(missing))
                    raise RenderBlockError(
                        f"输出文件中找不到 render block：{missing_text}"
                    )
                destination.flush()
                os.fsync(destination.fileno())

        unchanged = _sha256_file(target) == updated_digest.digest()
        if unchanged or check_only:
            temporary_path.unlink()
            return not unchanged

        os.chmod(temporary_path, original_mode)
        os.replace(temporary_path, target)
        return True
    except (OSError, UnicodeError, RenderBlockError):
        if file_descriptor_open:
            try:
                os.close(file_descriptor)
            except OSError:
                pass
        try:
            temporary_path.unlink()
        except OSError:
            pass
        raise


def update_block_file(
    path: Path,
    key: str,
    content: str,
    *,
    check_only: bool = False,
) -> bool:
    """Backward-compatible single-block wrapper."""
    return update_blocks_file(path, {key: content}, check_only=check_only)


# ---------------------------------------------------------------------------
# Static renderer registry: key -> explicitly imported Python function.
#
# The registry is deliberately static: a key supplied by a caller can select
# a registered function, but cannot choose an import path or execute
# arbitrary code.
# ---------------------------------------------------------------------------

RendererFunction = Callable[..., str]


@dataclass(frozen=True)
class RendererSpec:
    """Describe one registered function and its optional default arguments."""

    function_name: str
    function: RendererFunction
    default_kwargs: Mapping[str, object] = field(default_factory=dict)


RENDERERS: Mapping[str, RendererSpec] = {
    # "demo.summary": RendererSpec(
    #     function_name="render_summary",
    #     function=render_summary,
    #     default_kwargs={"title": "自动生成摘要"},
    # ),
    # "demo.table": RendererSpec(
    #     function_name="render_table",
    #     function=render_table,
    # ),
}
FUNCTIONS: Mapping[str, RendererSpec] = {
    spec.function_name: spec for spec in RENDERERS.values()
}


def available_keys() -> Tuple[str, ...]:
    return tuple(sorted(RENDERERS))


def available_function_names() -> Tuple[str, ...]:
    return tuple(sorted(FUNCTIONS))


def _validate_parameters(parameters: Mapping[str, object] | None) -> Dict[str, object]:
    if parameters is None:
        return {}
    if not isinstance(parameters, Mapping):
        raise RendererError("render function 参数必须是 mapping")

    validated: Dict[str, object] = {}
    for name, value in parameters.items():
        if not isinstance(name, str) or not name.isidentifier():
            raise RendererError(f"无效的 render function 参数名：{name!r}")
        validated[name] = value
    return validated


def _validate_content(key: str, content: str) -> str:
    if not isinstance(content, str):
        raise RendererError(f"render function {key} 必须返回字符串")
    if not content.strip():
        raise RendererError(f"render function {key} 返回了空 Markdown")
    if len(content.encode("utf-8")) > MAX_RENDERED_BLOCK_BYTES:
        raise RendererError(f"render function {key} 输出过大")
    if "<!-- RENDER:" in content:
        raise RendererError(f"render function {key} 不能返回 RENDER 标记")
    return content


def render_function(
    function_name: str,
    *,
    parameters: Mapping[str, object] | None = None,
) -> str:
    """Call one explicitly registered function by its template-visible name."""

    if not isinstance(function_name, str) or not function_name.isidentifier():
        raise RendererError(f"无效的 render function 名称：{function_name!r}")
    spec = FUNCTIONS.get(function_name)
    if spec is None:
        raise RendererError(f"没有注册 render function：{function_name}")

    function_kwargs = dict(spec.default_kwargs)
    function_kwargs.update(_validate_parameters(parameters))
    try:
        content = spec.function(**function_kwargs)
    except Exception as exc:
        raise RendererError(
            f"render function {function_name} 执行失败：{exc}"
        ) from exc
    return _validate_content(function_name, content)


def render_block(
    key: str,
    *,
    parameters: Mapping[str, object] | None = None,
) -> str:
    """Call exactly one registered function."""

    validated_key = validate_key(key)
    if validated_key not in RENDERERS:
        raise RendererError(f"没有注册 render block key：{validated_key}")
    spec = RENDERERS[validated_key]
    return render_function(spec.function_name, parameters=parameters)


def render_blocks(
    keys: Iterable[str],
    *,
    parameters_by_key: Mapping[str, Mapping[str, object]] | None = None,
) -> Dict[str, str]:
    """Call only the selected functions, preserving the requested key order."""

    selected_parameters = {} if parameters_by_key is None else parameters_by_key
    if not isinstance(selected_parameters, Mapping):
        raise RendererError("parameters_by_key 必须是 mapping")

    normalized_parameters: Dict[str, Mapping[str, object]] = {}
    for key, parameters in selected_parameters.items():
        normalized_key = validate_key(key)
        if normalized_key in normalized_parameters:
            raise RendererError(f"parameters_by_key 中 key {key!r} 重复")
        normalized_parameters[normalized_key] = parameters

    rendered: Dict[str, str] = {}
    for key in keys:
        validated_key = validate_key(key)
        if validated_key in rendered:
            raise RendererError(f"render block key {validated_key!r} 重复选择")
        parameters = normalized_parameters.get(validated_key)
        if parameters is None:
            rendered[validated_key] = render_block(validated_key)
        else:
            rendered[validated_key] = render_block(validated_key, parameters=parameters)

    unknown_parameter_keys = set(normalized_parameters) - set(rendered)
    if unknown_parameter_keys:
        unknown = ", ".join(sorted(unknown_parameter_keys))
        raise RendererError(f"parameters_by_key 包含未选择的 key：{unknown}")
    if not rendered:
        raise RendererError("至少需要选择一个 render block")
    return rendered


# ---------------------------------------------------------------------------
# Jinja2 rendering and the CLI entry point.
# ---------------------------------------------------------------------------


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
        return render_function(function_name, parameters=parameters)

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
        choices=available_keys(),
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
            changed = render_to_path(args.source, args.output, check_only=args.check)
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
        RendererError,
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
