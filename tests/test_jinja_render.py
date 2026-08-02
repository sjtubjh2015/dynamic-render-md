from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from jinja2 import StrictUndefined
from jinja2.exceptions import TemplateSyntaxError, UndefinedError

from render_template import (
    OUTPUT_PATH,
    SOURCE_PATH,
    RendererError,
    available_function_names,
    create_environment,
    main,
    render_document,
    render_function,
    render_selected_blocks,
    render_to_path,
    update_block_file,
    update_blocks_file,
)


PROJECT_DIR = Path(__file__).resolve().parents[1]
SOURCE_TEMPLATE = PROJECT_DIR / "template.md"


class JinjaTemplateTests(unittest.TestCase):
    def test_render_document_injects_all_keyed_blocks(self) -> None:
        rendered = render_document(SOURCE_TEMPLATE)
        self.assertIn("自动生成摘要", rendered)
        self.assertIn("| 示例 A | 12.34 |", rendered)
        self.assertIn("人工维护的内容", rendered)
        self.assertIn('<!-- RENDER:START key="demo.summary" -->', rendered)
        self.assertIn('<!-- RENDER:END key="demo.table" -->', rendered)
        self.assertNotIn("{{ blocks", rendered)

    def test_render_is_deterministic(self) -> None:
        first = render_document(SOURCE_TEMPLATE)
        second = render_document(SOURCE_TEMPLATE)
        self.assertEqual(first, second)

    def test_template_can_call_named_function_with_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "template.md"
            source.write_text(
                '<!-- RENDER:START key="demo.summary" -->\n'
                '{{ render("render_summary", title="模板参数") }}\n'
                '<!-- RENDER:END key="demo.summary" -->\n',
                encoding="utf-8",
            )
            rendered = render_document(source)
        self.assertIn("> 模板参数。", rendered)

    def test_strict_undefined_rejects_missing_variable(self) -> None:
        environment = create_environment(PROJECT_DIR)
        environment.undefined = StrictUndefined
        with self.assertRaises(UndefinedError):
            environment.from_string("{{ missing_value }}").render()

    def test_template_syntax_error_is_rejected(self) -> None:
        environment = create_environment(PROJECT_DIR)
        with self.assertRaises(TemplateSyntaxError):
            environment.from_string("{% if %}").render()

    def test_markdown_is_not_html_escaped(self) -> None:
        environment = create_environment(PROJECT_DIR)
        rendered = environment.from_string("{{ value }}").render(value="**bold**")
        self.assertEqual(rendered, "**bold**")


class JinjaOutputTests(unittest.TestCase):
    def test_output_is_atomically_created_and_then_skipped_when_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "template.md"
            first = render_to_path(SOURCE_TEMPLATE, output)
            second = render_to_path(SOURCE_TEMPLATE, output)
            self.assertTrue(first)
            self.assertFalse(second)
            self.assertIn("自动生成摘要", output.read_text(encoding="utf-8"))

    def test_partial_update_changes_only_requested_block(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "template.md"
            render_to_path(SOURCE_TEMPLATE, output)
            before = output.read_text(encoding="utf-8")

            changed = update_block_file(
                output,
                "demo.summary",
                render_function("render_summary", parameters={"title": "自定义摘要"}),
            )
            after = output.read_text(encoding="utf-8")

            self.assertTrue(changed)
            self.assertIn("自定义摘要", after)
            self.assertNotIn("自动生成摘要", after)
            self.assertIn("| 示例 A | 12.34 |", after)
            self.assertIn("人工维护的内容", after)
            self.assertEqual(after.count('key="demo.summary"'), 2)
            self.assertEqual(after.count('key="demo.table"'), 2)
            self.assertEqual(
                before.split("## 数据表", 1)[1],
                after.split("## 数据表", 1)[1],
            )

    def test_partial_check_does_not_write_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "template.md"
            render_to_path(SOURCE_TEMPLATE, output)
            before = output.read_text(encoding="utf-8")
            changed = update_block_file(
                output,
                "demo.summary",
                render_function("render_summary", parameters={"title": "自定义摘要"}),
                check_only=True,
            )
            self.assertTrue(changed)
            self.assertEqual(output.read_text(encoding="utf-8"), before)

    def test_partial_update_silently_skips_key_missing_from_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "template.md"
            output.write_text("plain Markdown\n", encoding="utf-8")
            changed = update_block_file(output, "demo.summary", "new")
            self.assertFalse(changed)
            self.assertEqual(output.read_text(encoding="utf-8"), "plain Markdown\n")

    def test_partial_update_can_replace_multiple_selected_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "template.md"
            render_to_path(SOURCE_TEMPLATE, output)
            update_result = update_blocks_file(
                output,
                {
                    "demo.summary": render_function("render_summary"),
                    "demo.table": render_function("render_table"),
                },
            )
            self.assertTrue(update_result.changed)
            self.assertEqual(update_result.updated_keys, ("demo.summary", "demo.table"))
            result = output.read_text(encoding="utf-8")
            self.assertIn("自动生成摘要", result)
            self.assertIn("| 示例 A | 12.34 |", result)

    def test_partial_render_uses_function_and_parameters_from_source_template(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "template.md"
            source.write_text(
                '# 示例\n\n'
                '<!-- RENDER:START key="demo.summary" -->\n'
                '{{ render("render_summary", title="模板参数") }}\n'
                '<!-- RENDER:END key="demo.summary" -->\n\n'
                '<!-- RENDER:START key="demo.table" -->\n'
                '{{ render("render_table") }}\n'
                '<!-- RENDER:END key="demo.table" -->\n',
                encoding="utf-8",
            )
            output = Path(directory) / "output.md"
            render_to_path(source, output)
            before = output.read_text(encoding="utf-8")

            update_result = update_blocks_file(
                output,
                render_selected_blocks(["demo.summary"], source),
            )
            after = output.read_text(encoding="utf-8")

            self.assertTrue(update_result.changed)
            self.assertIn("> 模板参数。", after)
            self.assertEqual(
                before.split('key="demo.table"', 1)[1],
                after.split('key="demo.table"', 1)[1],
            )

    def test_check_only_does_not_write_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "template.md"
            changed = render_to_path(SOURCE_TEMPLATE, output, check_only=True)
            self.assertTrue(changed)
            self.assertFalse(output.exists())

    def test_source_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "template.md"
            link = Path(directory) / "link.md"
            source.write_text("{{ value }}", encoding="utf-8")
            try:
                link.symlink_to(source)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"当前文件系统不支持符号链接：{exc}")
            with self.assertRaises(ValueError):
                render_document(link)

    def test_output_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "template.md"
            source.write_text("static", encoding="utf-8")
            real_output = Path(directory) / "real.md"
            link_output = Path(directory) / "link.md"
            real_output.write_text("old", encoding="utf-8")
            try:
                link_output.symlink_to(real_output)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"当前文件系统不支持符号链接：{exc}")
            with self.assertRaises(ValueError):
                render_to_path(source, link_output)

    def test_full_render_can_overwrite_source_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "mine.md"
            target.write_text(SOURCE_TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8")

            changed = render_to_path(target, target)
            content = target.read_text(encoding="utf-8")

            self.assertTrue(changed)
            self.assertNotIn("{{", content)
            self.assertIn("自动生成摘要", content)
            self.assertIn("| 示例 A | 12.34 |", content)
            self.assertIn("人工维护的内容", content)

            self.assertFalse(render_to_path(target, target))

    def test_cli_rejects_default_template_as_both_source_and_output(self) -> None:
        before = OUTPUT_PATH.read_text(encoding="utf-8")
        exit_code = main(
            [
                "--source",
                str(SOURCE_PATH),
                "--output",
                str(SOURCE_PATH),
                "--check",
            ]
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(OUTPUT_PATH.read_text(encoding="utf-8"), before)

    def test_cli_allows_default_source_with_different_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.md"
            exit_code = main(
                ["--source", str(SOURCE_PATH), "--output", str(output)]
            )
            self.assertEqual(exit_code, 0)
            self.assertTrue(output.exists())


class CliKeyedBootstrapTests(unittest.TestCase):
    """--key against an --output that does not exist yet."""

    def test_check_reports_missing_output_without_creating_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.md"
            exit_code = main(
                [
                    "--source",
                    str(SOURCE_TEMPLATE),
                    "--output",
                    str(output),
                    "--key",
                    "demo.summary",
                    "--check",
                ]
            )
            self.assertEqual(exit_code, 1)
            self.assertFalse(output.exists())

    def test_only_requested_block_is_rendered_others_stay_literal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.md"
            exit_code = main(
                [
                    "--source",
                    str(SOURCE_TEMPLATE),
                    "--output",
                    str(output),
                    "--key",
                    "demo.summary",
                ]
            )
            self.assertEqual(exit_code, 0)
            content = output.read_text(encoding="utf-8")
            self.assertIn("自动生成摘要", content)
            self.assertIn('{{ render("render_table") }}', content)
            self.assertIn("人工维护的内容", content)

    def test_second_keyed_bootstrap_leaves_first_block_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.md"
            main(
                [
                    "--source",
                    str(SOURCE_TEMPLATE),
                    "--output",
                    str(output),
                    "--key",
                    "demo.summary",
                ]
            )
            main(
                [
                    "--source",
                    str(SOURCE_TEMPLATE),
                    "--output",
                    str(output),
                    "--key",
                    "demo.table",
                ]
            )
            content = output.read_text(encoding="utf-8")
            self.assertIn("自动生成摘要", content)
            self.assertIn("| 示例 A | 12.34 |", content)
            self.assertNotIn('{{ render(', content)

    def test_keyed_update_can_target_the_source_file_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "mine.md"
            target.write_text(SOURCE_TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8")

            exit_code = main(
                [
                    "--source",
                    str(target),
                    "--output",
                    str(target),
                    "--key",
                    "demo.summary",
                ]
            )
            content = target.read_text(encoding="utf-8")

            self.assertEqual(exit_code, 0)
            self.assertIn("自动生成摘要", content)
            self.assertIn('{{ render("render_table") }}', content)
            self.assertIn("人工维护的内容", content)

    def test_unknown_key_against_existing_output_does_not_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.md"
            render_to_path(SOURCE_TEMPLATE, output)
            before = output.read_text(encoding="utf-8")

            exit_code = main(
                [
                    "--source",
                    str(SOURCE_TEMPLATE),
                    "--output",
                    str(output),
                    "--key",
                    "not.a.real.key",
                ]
            )

            self.assertEqual(exit_code, 0)
            self.assertEqual(output.read_text(encoding="utf-8"), before)

    def test_check_reports_zero_of_requested_when_key_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.md"
            render_to_path(SOURCE_TEMPLATE, output)

            exit_code = main(
                [
                    "--source",
                    str(SOURCE_TEMPLATE),
                    "--output",
                    str(output),
                    "--key",
                    "not.a.real.key",
                    "--check",
                ]
            )
            self.assertEqual(exit_code, 0)

    def test_mixed_known_and_unknown_keys_updates_only_the_known_one(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.md"
            exit_code = main(
                [
                    "--source",
                    str(SOURCE_TEMPLATE),
                    "--output",
                    str(output),
                    "--key",
                    "demo.summary",
                    "--key",
                    "not.a.real.key",
                ]
            )
            content = output.read_text(encoding="utf-8")

            self.assertEqual(exit_code, 0)
            self.assertIn("自动生成摘要", content)
            self.assertIn('{{ render("render_table") }}', content)

    def test_reports_a_per_key_block_count(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.md"
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                main(
                    [
                        "--source",
                        str(SOURCE_TEMPLATE),
                        "--output",
                        str(output),
                        "--key",
                        "demo.summary",
                        "--key",
                        "not.a.real.key",
                    ]
                )
            lines = captured.getvalue().splitlines()
            self.assertIn("demo.summary：1 个 block", lines)
            self.assertIn("not.a.real.key：0 个 block", lines)


class RendererContractTests(unittest.TestCase):
    def test_registry_exposes_function_names(self) -> None:
        self.assertEqual(
            available_function_names(),
            ("render_summary", "render_table"),
        )

    def test_registered_functions_render_stable_output(self) -> None:
        for function_name in available_function_names():
            content = render_function(function_name)
            self.assertIsInstance(content, str)
            self.assertNotIn("{{", content)

    def test_render_function_rejects_unregistered_name(self) -> None:
        with self.assertRaises(RendererError):
            render_function("not_a_registered_function")

    def test_render_function_accepts_named_parameters(self) -> None:
        content = render_function(
            "render_summary",
            parameters={"title": "自定义摘要"},
        )
        self.assertIn("> 自定义摘要。", content)


if __name__ == "__main__":
    unittest.main()
