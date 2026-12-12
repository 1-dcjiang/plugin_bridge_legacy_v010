"""流程表校验：拼错字段、引用错位、超时越界都要在加载期暴露。"""

from __future__ import annotations

import unittest

from bridge.errors import FlowConfigError
from bridge.flows import MAX_TIMEOUT, load_flows

_MINIMAL = """
[flows.demo]
name = "演示"
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:list_items"
"""


def _load(body: str) -> dict:
    return load_flows(body).flows


class HappyPathTest(unittest.TestCase):
    def test_minimal_flow(self) -> None:
        flows = _load(_MINIMAL)
        flow = flows["demo"]
        self.assertEqual(flow.name, "演示")
        self.assertEqual(flow.plugins, ["a_plugin"])
        self.assertEqual(flow.steps[0].timeout, 10.0)
        self.assertEqual(flow.steps[0].on_error, "stop")
        self.assertEqual(flow.steps[0].alias, "item")

    def test_defaults_and_public_payload(self) -> None:
        flow = _load(
            """
[flows.demo]
name = "演示"
[flows.demo.args]
limit = 20
topic = "今日"
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:list_items"
params = { limit = "{{ args.limit }}" }
"""
        )["demo"]
        self.assertEqual(flow.defaults, {"limit": 20, "topic": "今日"})
        public = flow.to_public()
        self.assertEqual(public["steps"][0]["params"], {"limit": "{{ args.limit }}"})
        self.assertEqual(public["entries"], ["a_plugin:list_items"])

    def test_timeout_over_cap_is_clamped_with_warning(self) -> None:
        book = load_flows(
            """
[flows.demo]
[[flows.demo.steps]]
id = "slow"
entry = "a_plugin:work"
timeout = 300
"""
        )
        self.assertEqual(book.flows["demo"].steps[0].timeout, MAX_TIMEOUT)
        self.assertEqual(len(book.warnings), 1)
        self.assertIn("60", book.warnings[0])

    def test_entry_array_is_kept_in_order(self) -> None:
        flow = _load(
            """
[flows.demo]
[[flows.demo.steps]]
id = "notify"
entry = ["a_plugin:push", "b_plugin:save"]
"""
        )["demo"]
        self.assertEqual(flow.steps[0].entries, ("a_plugin:push", "b_plugin:save"))

    def test_each_with_alias(self) -> None:
        flow = _load(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:list"
[[flows.demo.steps]]
id = "send"
entry = "a_plugin:push"
each = "{{ steps.fetch.out.items }}"
as = "row"
params = { text = "{{ row.title }}" }
"""
        )["demo"]
        self.assertEqual(flow.steps[1].alias, "row")


class RejectTest(unittest.TestCase):
    def assertConfigError(self, body: str, needle: str) -> None:
        with self.assertRaises(FlowConfigError) as ctx:
            load_flows(body)
        self.assertIn(needle, ctx.exception.message)

    def test_unknown_top_level_field(self) -> None:
        self.assertConfigError("extra = 1\n" + _MINIMAL, "顶层")

    def test_typo_in_step_field(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:list"
timeou = 5
""",
            "未知字段",
        )

    def test_flow_needs_steps(self) -> None:
        self.assertConfigError("[flows.demo]\nname = 'x'\n", "至少要有一个")

    def test_bad_ref_format(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "no_colon_here"
""",
            "插件:入口",
        )

    def test_duplicate_step_id(self) -> None:
        self.assertConfigError(_MINIMAL + '\n[[flows.demo.steps]]\nid = "fetch"\nentry = "b_plugin:go"\n', "重复")

    def test_forward_reference_rejected(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "first"
entry = "a_plugin:go"
params = { text = "{{ steps.second.out.text }}" }
[[flows.demo.steps]]
id = "second"
entry = "a_plugin:go"
""",
            "排在当前步骤之后",
        )

    def test_self_reference_rejected(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "loop"
entry = "a_plugin:go"
params = { text = "{{ steps.loop.out.text }}" }
""",
            "不能引用自己",
        )

    def test_unknown_root_rejected(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:go"
params = { text = "{{ env.HOME }}" }
""",
            "不可用",
        )

    def test_timeout_must_be_positive_number(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:go"
timeout = 0
""",
            "必须大于 0",
        )
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:go"
timeout = "10s"
""",
            "必须是数字",
        )

    def test_on_error_values(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:go"
on_error = "retry"
""",
            "on_error",
        )

    def test_each_must_be_full_template(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:go"
each = "steps.fetch.out.items"
""",
            "整值模板",
        )

    def test_each_and_entry_array_conflict(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:go"
[[flows.demo.steps]]
id = "send"
entry = ["a_plugin:push", "b_plugin:push"]
each = "{{ steps.fetch.out.items }}"
""",
            "不能和 entry 数组",
        )

    def test_reserved_alias(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:go"
[[flows.demo.steps]]
id = "send"
entry = "a_plugin:push"
each = "{{ steps.fetch.out.items }}"
as = "steps"
""",
            "保留名",
        )

    def test_duplicate_entry_in_array(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "notify"
entry = ["a_plugin:push", "a_plugin:push"]
""",
            "重复",
        )

    def test_broken_toml(self) -> None:
        self.assertConfigError("flows = [", "不是合法 TOML")

    def test_date_value_rejected(self) -> None:
        self.assertConfigError(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "a_plugin:go"
params = { when = 2026-12-12 }
""",
            "JSON 类型",
        )


class SourceTest(unittest.TestCase):
    def test_source_is_recorded(self) -> None:
        book = load_flows(_MINIMAL, source="user-flows.toml")
        self.assertEqual(book.source, "user-flows.toml")
        self.assertTrue(book.exists)

    def test_empty_book_is_allowed(self) -> None:
        book = load_flows("version = 1\n")
        self.assertEqual(book.flows, {})