"""Streaming replacement for one or more keyed blocks in Markdown output."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Dict, Iterable, Iterator, Mapping, Set, Tuple


KEY_MAX_LENGTH = 96
MAX_BLOCK_BYTES = 8 * 1024 * 1024
_KEY_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
_MARKER_RE = re.compile(
    r'^<!-- RENDER:(?P<kind>START|END) key="(?P<key>[^"]+)" -->$'
)


class RenderBlockError(ValueError):
    """Raised when the rendered output has invalid keyed block markers."""


def validate_key(key: str) -> str:
    if not isinstance(key, str) or not 1 <= len(key) <= KEY_MAX_LENGTH:
        raise RenderBlockError("render block key 长度或类型无效")
    if _KEY_RE.fullmatch(key) is None:
        raise RenderBlockError(
            "render block key 只能包含小写字母、数字、点、短横线和下划线"
        )
    return key


def _marker(kind: str, key: str) -> str:
    if kind not in {"START", "END"}:
        raise RenderBlockError("marker 类型无效")
    return f'<!-- RENDER:{kind} key="{validate_key(key)}" -->'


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

    try:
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
                    raise RenderBlockError(
                        f"render block {key!r} 没有对应的 START 标记"
                    )
                if key in seen_keys:
                    raise RenderBlockError(f"render block key {key!r} 重复")
                seen_keys.add(key)
                active_key = key
                body = []

            if active_key is not None:
                raise RenderBlockError(
                    f"render block {active_key!r} 缺少 END 标记"
                )
    except (OSError, UnicodeError):
        raise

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
    original_digest = hashlib.sha256()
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
                        original_digest.update(first_line.encode("utf-8"))
                        yield first_line
                    for line in source:
                        original_digest.update(line.encode("utf-8"))
                        yield line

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
