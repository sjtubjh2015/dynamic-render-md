# 动态 Markdown 渲染示例

这段文字是人工维护的内容。重新渲染时不应修改它。

## 摘要

<!-- RENDER:START key="demo.summary" -->
{{ render("render_summary", title="自动生成摘要") }}
<!-- RENDER:END key="demo.summary" -->

## 数据表

<!-- RENDER:START key="demo.table" -->
{{ render("render_table") }}
<!-- RENDER:END key="demo.table" -->

文档结尾的人工内容也应保持不变。
