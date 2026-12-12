"""执行器：顺序、参数绑定、失败策略、一对多展开、返回摘要。"""

from __future__ import annotations

import unittest

from bridge.errors import FlowArgsError, StepFailed
from bridge.flows import load_flows
from bridge.runner import FlowRunner, preview


class FakeHost:
    """记录每次 call_entry，按 ref 返回固定值或抛错。"""

    def __init__(self, returns: dict | None = None, errors: dict | None = None) -> None:
        self.calls: list[dict] = []
        self.returns = returns or {}
        self.errors = errors or {}

    async def __call__(self, ref: str, params: dict, timeout: float):
        self.calls.append({"ref": ref, "params": params, "timeout": timeout})
        if ref in self.errors:
            raise self.errors[ref]
        value = self.returns.get(ref, {"ok": True})
        return value(params) if callable(value) else value


def _flow(body: str):
    return load_flows(body).flows["demo"]


CHAIN = """
[flows.demo]
name = "链条"
[flows.demo.args]
limit = 20
[[flows.demo.steps]]
id = "fetch"
entry = "source:list"
params = { limit = "{{ args.limit }}" }
[[flows.demo.steps]]
id = "digest"
entry = "worker:summarize"
params = { text = "{{ steps.fetch.out.text }}", meta = "{{ steps.fetch.out.meta }}" }
[[flows.demo.steps]]
id = "notify"
entry = ["notify:push", "archive:save"]
params = { text = "{{ steps.digest.out.text }}" }
"""


class OrderAndBindingTest(unittest.IsolatedAsyncioTestCase):
    async def test_runs_in_order_and_binds_params(self) -> None:
        host = FakeHost(
            returns={
                "source:list": {"text": "hi", "meta": {"n": 2}},
                "worker:summarize": {"text": "摘要"},
                "notify:push": {"pushed": True},
                "archive:save": {"saved": True},
            }
        )
        report = await FlowRunner(host).run(_flow(CHAIN), {"limit": 5})

        self.assertTrue(report["ok"])
        self.assertEqual(
            [call["ref"] for call in host.calls],
            ["source:list", "worker:summarize", "notify:push", "archive:save"],
        )
        self.assertEqual(host.calls[0]["params"], {"limit": 5})
        self.assertEqual(host.calls[1]["params"], {"text": "hi", "meta": {"n": 2}})
        self.assertEqual(host.calls[2]["params"], {"text": "摘要"})
        self.assertEqual(host.calls[3]["params"], {"text": "摘要"})
        self.assertEqual([step["status"] for step in report["steps"]], ["ok", "ok", "ok"])

    async def test_defaults_used_when_args_omitted(self) -> None:
        host = FakeHost(returns={"source:list": {"text": "x", "meta": {}}, "worker:summarize": {"text": "y"},
                                 "notify:push": {}, "archive:save": {}})
        report = await FlowRunner(host).run(_flow(CHAIN))
        self.assertTrue(report["ok"])
        self.assertEqual(host.calls[0]["params"], {"limit": 20})
        self.assertEqual(report["args"], {"limit": 20})

    async def test_unknown_arg_rejected_before_any_call(self) -> None:
        host = FakeHost()
        with self.assertRaises(FlowArgsError) as ctx:
            await FlowRunner(host).run(_flow(CHAIN), {"limitt": 5})
        self.assertEqual(ctx.exception.code, "FLOW_ARG_UNKNOWN")
        self.assertEqual(ctx.exception.details["accepted"], ["limit"])
        self.assertEqual(host.calls, [])

    async def test_timeout_is_forwarded(self) -> None:
        host = FakeHost()
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "one"
entry = "a:go"
timeout = 25
"""
        )
        await FlowRunner(host).run(flow)
        self.assertEqual(host.calls[0]["timeout"], 25.0)

    async def test_multi_entry_step_returns_list(self) -> None:
        host = FakeHost(returns={"a:go": 1, "b:go": 2})
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "broadcast"
entry = ["a:go", "b:go"]
"""
        )
        report = await FlowRunner(host).run(flow, include_outputs=True)
        self.assertEqual(report["steps"][0]["out"], [1, 2])


class FailureTest(unittest.IsolatedAsyncioTestCase):
    async def test_stop_on_error_skips_remaining(self) -> None:
        host = FakeHost(returns={"source:list": {"text": "hi", "meta": {}}},
                        errors={"worker:summarize": RuntimeError("上游 500")})
        report = await FlowRunner(host).run(_flow(CHAIN))

        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["code"], "STEP_FAILED")
        self.assertIn("上游 500", report["error"]["message"])
        self.assertEqual([step["status"] for step in report["steps"]], ["ok", "error", "skipped"])
        self.assertNotIn("notify:push", [call["ref"] for call in host.calls])

    async def test_continue_keeps_going_but_blocks_reference(self) -> None:
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "source:list"
[[flows.demo.steps]]
id = "digest"
entry = "worker:summarize"
on_error = "continue"
[[flows.demo.steps]]
id = "notify"
entry = "notify:push"
params = { text = "{{ steps.digest.out.text }}" }
"""
        )
        host = FakeHost(errors={"worker:summarize": RuntimeError("timeout")})
        report = await FlowRunner(host).run(flow)

        self.assertFalse(report["ok"])
        self.assertEqual([step["status"] for step in report["steps"]], ["ok", "error", "error"])
        # 第三步确实被调了，但它拿不到第二步的输出——不是悄悄传空值
        self.assertNotIn("notify:push", [call["ref"] for call in host.calls])
        self.assertEqual(report["steps"][2]["error"]["code"], "TEMPLATE_UNRESOLVED")

    async def test_continue_without_reference_still_succeeds(self) -> None:
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "archive"
entry = "archive:save"
on_error = "continue"
[[flows.demo.steps]]
id = "notify"
entry = "notify:push"
params = { text = "fixed" }
"""
        )
        host = FakeHost(errors={"archive:save": RuntimeError("disk full")})
        report = await FlowRunner(host).run(flow)
        self.assertTrue(report["ok"])
        self.assertEqual(report["steps"][0]["status"], "error")
        self.assertEqual(report["steps"][1]["status"], "ok")

    async def test_host_exception_wrapped_with_entry_ref(self) -> None:
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "only"
entry = "a:go"
"""
        )
        host = FakeHost(errors={"a:go": ConnectionError("boom")})
        with self.assertRaises(StepFailed):
            await FlowRunner(host)._call_ref(flow.steps[0], "a:go", {})  # noqa: SLF001 - 单测直接打内部接缝


class EachTest(unittest.IsolatedAsyncioTestCase):
    async def test_fan_out_calls_once_per_item(self) -> None:
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "source:list"
[[flows.demo.steps]]
id = "send"
entry = "notify:push"
each = "{{ steps.fetch.out.items }}"
as = "row"
params = { text = "{{ row.title }}" }
"""
        )
        host = FakeHost(returns={"source:list": {"items": [{"title": "a"}, {"title": "b"}]}})
        report = await FlowRunner(host).run(flow, include_outputs=True)

        self.assertTrue(report["ok"])
        self.assertEqual([call["params"]["text"] for call in host.calls[1:]], ["a", "b"])
        self.assertEqual(report["steps"][1]["items"], 2)
        self.assertEqual(report["steps"][1]["out"], [{"ok": True}, {"ok": True}])

    async def test_each_requires_array(self) -> None:
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "source:list"
[[flows.demo.steps]]
id = "send"
entry = "notify:push"
each = "{{ steps.fetch.out }}"
params = { text = "x" }
"""
        )
        host = FakeHost(returns={"source:list": {"items": []}})
        report = await FlowRunner(host).run(flow)
        self.assertFalse(report["ok"])
        self.assertIn("不是数组", report["steps"][1]["error"]["message"])

    async def test_fan_out_item_failure_fails_step(self) -> None:
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "fetch"
entry = "source:list"
[[flows.demo.steps]]
id = "send"
entry = "notify:push"
each = "{{ steps.fetch.out.items }}"
params = { text = "{{ item.title }}" }
"""
        )
        host = FakeHost(returns={"source:list": {"items": [{"title": "a"}, {"title": "b"}]}})

        original = host.__call__

        async def flaky(ref: str, params: dict, timeout: float):
            if params.get("text") == "b":
                host.calls.append({"ref": ref, "params": params, "timeout": timeout})
                raise RuntimeError("second item failed")
            return await original(ref, params, timeout)

        report = await FlowRunner(flaky).run(flow)
        self.assertFalse(report["ok"])
        self.assertEqual(report["steps"][1]["status"], "error")


class ReportShapeTest(unittest.IsolatedAsyncioTestCase):
    async def test_output_hidden_by_default(self) -> None:
        host = FakeHost(returns={"a:go": {"text": "长" * 1000}})
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "one"
entry = "a:go"
"""
        )
        report = await FlowRunner(host).run(flow)
        step = report["steps"][0]
        self.assertNotIn("out", step)
        self.assertEqual(step["preview"]["type"], "object")
        self.assertEqual(step["preview"]["keys"], ["text"])

    async def test_output_included_on_request(self) -> None:
        host = FakeHost(returns={"a:go": {"text": "hi"}})
        flow = _flow(
            """
[flows.demo]
[[flows.demo.steps]]
id = "one"
entry = "a:go"
"""
        )
        report = await FlowRunner(host).run(flow, include_outputs=True)
        self.assertEqual(report["steps"][0]["out"], {"text": "hi"})

    def test_preview_truncates_long_text(self) -> None:
        payload = preview("x" * 1000)
        self.assertTrue(payload["truncated"])
        self.assertEqual(len(payload["preview"]), 400)

    def test_preview_of_array(self) -> None:
        payload = preview([{"a": 1}, {"b": 2}])
        self.assertEqual(payload["type"], "array")
        self.assertEqual(payload["size"], 2)