# Dynamic Markdown Render with Jinja2

这个目录使用 Jinja2 模板实现 Markdown 动态渲染。默认情况下源模板和生成结果分离（也支持 `--source`/`--output` 指向同一个文件、原地更新，见下文）：

```text
template.md           Jinja2 源模板，人工维护
renderers/            每个 key 对应一个 Markdown render function
renderer_registry.py  key 到函数和默认参数的静态注册表
render_protocol.py    RENDER:START/END 标记的解析、校验与原子写入
render_template.py    CLI 入口，渲染并生成 output/template.md
output/template.md    最终 Markdown 文档
tests/                单元测试
```

## 主要文件

- **`template.md`**：人工维护的 Jinja2 源模板。用 `<!-- RENDER:START/END key="..." -->` 标记出每个动态区块，区块内容用 `{{ render("函数名", 参数...) }}` 调用注册表里的渲染函数；标记外的文字保持不变。
- **`renderers/`**：具体的渲染函数实现，每个函数接收关键字参数、返回一段 Markdown 字符串（例如 `demo_summary.py` 的 `render_summary`、`demo_table.py` 的 `render_table`）。这一层只管生成内容，不关心自己会被放进文档的哪个位置。
- **`renderer_registry.py`**：key 到渲染函数的静态白名单注册表（`RENDERERS`）。负责校验函数名/参数/返回内容是否合法，只允许调用显式注册过的函数，不接受动态 import 或按名字反射调用任意代码。`render_function`/`render_block`/`render_blocks` 是它对外暴露的调用入口。
- **`render_protocol.py`**：处理 `RENDER:START/END` 标记本身的通用逻辑，和具体渲染内容无关。包括：解析/校验标记格式（`validate_key`）、从源模板里按 key 提取区块内容（`extract_block_templates`）、以及把新内容写回目标文件时的流式扫描、原子替换（临时文件 + `fsync` + `os.replace`）和符号链接防护（`update_blocks_file`/`update_block_file`）。
- **`render_template.py`**：命令行入口，把上面几层串起来。`render_document`/`render_to_path` 做全量渲染（用 Jinja2 渲染整份 `template.md`），`render_selected_blocks` 结合 `render_protocol` 只渲染指定 key 对应的模板片段，供 `--key` 局部更新使用。也负责 `--check`（只检查是否需要更新）等 CLI 参数解析。
- **`output/template.md`**：渲染结果，不建议手工编辑——下次全量/局部渲染都会覆盖对应内容。
- **`tests/`**：单元测试，覆盖全量渲染、局部更新、`--check`、符号链接拒绝等场景。

## 模板写法

```markdown
## 摘要

<!-- RENDER:START key="demo.summary" -->
{{ render("render_summary", title="自动生成摘要") }}
<!-- RENDER:END key="demo.summary" -->

## 数据表

<!-- RENDER:START key="demo.table" -->
{{ render("render_table") }}
<!-- RENDER:END key="demo.table" -->
```

`render()` 是渲染入口，第一个参数是注册的函数名，后续是传给函数的关键字参数。`RENDER:START/END` 中的 `key` 仍然是局部更新使用的 render block key。

## 使用

使用 uv 创建环境并安装锁定依赖：

```bash
uv sync
```

生成 Markdown：

```bash
uv run render_template.py
```

检查生成结果是否需要更新：

```bash
uv run render_template.py --check
```

只更新已有输出文档中的一个 block：

```bash
uv run render_template.py --key demo.summary
```

指定其他 Jinja2 源模板（默认是 `template.md`）：

```bash
uv run render_template.py --source other_template.md
```

指定输出文件路径（默认是 `output/template.md`）：

```bash
uv run render_template.py --output other_output.md
```

`--key` 局部更新依赖 `RENDER:START/END` 锚点定位内容，但不要求 `--output` 指向的文件已经存在。如果它不存在，程序会用 `--source` 模板的**原始字节**（未经 Jinja 渲染）创建这个文件，只渲染你指定的 key，其他 block 保持字面上未渲染的 `{{ render(...) }}` 文本、不执行任何其他渲染函数：

```bash
uv run render_template.py --key demo.summary --output output/template.md
```

这样能保证"只激活指定 key 对应的 render block，其他内容和 render block 都不变化"——即使是第一次生成也不会意外触发别的渲染函数。之后再对同一个输出文件用其他 key 跑 `--key`，同样只会改动那个 key 对应的内容，此前已渲染的 block 不受影响。想要一次性渲染所有 block，运行不带 `--key` 的全量渲染即可。

`--source` 和 `--output` 可以指向同一个文件，原地更新：

```bash
uv run render_template.py --source draft.md --output draft.md
uv run render_template.py --source draft.md --output draft.md --key demo.summary
```

全量渲染原地更新会用渲染结果整体覆盖这个文件——Jinja 在开始写入前已经把模板完整读入内存编译好，写入时又是"临时文件 + `os.replace`"原子替换，不存在边读边写的问题；但覆盖之后，这个文件里被渲染过的 block 就只剩静态 Markdown，`{{ render(...) }}` 调用不会再保留，之后再原地渲染就是简单的内容比对、不会有新变化。`--key` 原地更新则更克制：只把指定 key 对应的 `{{ render(...) }}` 换成渲染结果，其他 block 保持原样未渲染，可以分批"固化"某几个 block，其余的留着以后继续用 Jinja 渲染。

**项目默认的 `template.md`（即省略 `--source` 时的路径）不允许作为原地更新的目标**：如果 `--source` 和 `--output` 同时解析到这个默认路径，命令会直接报错退出，不会执行任何渲染。这是为了防止手滑把项目的主模板"烧成"静态文档、丢失里面的 `{{ render(...) }}` 调用。想要原地更新，请先把模板复制成别的文件名（如上面的 `draft.md`）再操作；`template.md` 本身作为 `--source`、输出到其他路径（包括默认的 `output/template.md`）不受这条限制影响。

每个 render function 返回 Markdown 字符串。函数名和默认参数在 `renderer_registry.py` 中显式注册：

```python
import renderer_registry


renderer_registry.render_block(
    "demo.summary",
    parameters={"title": "自定义摘要"},
)
```

模板中的函数调用和参数会在全量渲染时直接生效。使用 `--key` 局部更新时，程序只提取并渲染对应 key 的模板内容，因此模板中指定的函数和参数同样会生效。

## 设计要点

- 使用 `StrictUndefined`，模板变量缺失时直接失败。
- 模板路径固定在项目目录，不接受动态导入或 Shell 命令。
- Jinja2 使用 `autoescape=False`，因为输出目标是 Markdown；生成器负责提供已校验的 Markdown 文本。
- 输出通过临时文件、`fsync` 和 `os.replace` 原子替换。
- 生成结果未变化时跳过替换。
- 使用 Jinja2 的流式输出，避免把完整长文档额外保存在一个渲染字符串中。

## 测试

```bash
uv run python -m unittest discover -s tests -v
```
