"""Static registry for Markdown block render functions.

Each key maps to an explicitly imported Python function.  The registry is
deliberately static: a key supplied by a caller can select a registered
function, but cannot choose an import path or execute arbitrary code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Mapping, Tuple

from render_protocol import validate_key
from renderers.demo_summary import render_summary
from renderers.demo_table import render_table


MAX_RENDERED_BLOCK_BYTES = 8 * 1024 * 1024
RendererFunction = Callable[..., str]


@dataclass(frozen=True)
class RendererSpec:
    """Describe one registered function and its optional default arguments."""

    function_name: str
    function: RendererFunction
    default_kwargs: Mapping[str, object] = field(default_factory=dict)


class RendererError(ValueError):
    """Raised when a registered render function fails or returns bad data."""


RENDERERS: Mapping[str, RendererSpec] = {
    "demo.summary": RendererSpec(
        function_name="render_summary",
        function=render_summary,
        default_kwargs={"title": "自动生成摘要"},
    ),
    "demo.table": RendererSpec(
        function_name="render_table",
        function=render_table,
    ),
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
    return render_function(
        spec.function_name,
        parameters=parameters,
    )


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
            rendered[validated_key] = render_block(
                validated_key, parameters=parameters
            )

    unknown_parameter_keys = set(normalized_parameters) - set(rendered)
    if unknown_parameter_keys:
        unknown = ", ".join(sorted(unknown_parameter_keys))
        raise RendererError(f"parameters_by_key 包含未选择的 key：{unknown}")
    if not rendered:
        raise RendererError("至少需要选择一个 render block")
    return rendered
