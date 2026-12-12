"""插件桥 —— 按用户写定的流程表执行固定步骤。

定位（维护方在 #3859 的结论）：**不做通用路由**。跨插件调用仍然是一次一次显式的
``call_entry``，只是把「第几步调谁、参数从哪来、失败怎么办」从对话里挪到
``flows.toml`` 里，保证每次执行走同一条路。

因此这里刻意不做这些事：

* 不订阅别的插件的完成事件，不等待回调——流程表里没有「等 B 完成」这种步骤；
* 不从输出里猜下一跳，参数只能来自 ``{{args.x}}`` / ``{{steps.id.out.y}}``；
* 不接管对话、不注入提示词、不起定时器；被调用一次就做一次；
* 不重试：失败按 ``on_error`` 决定停或继续，要重试就自己多写一步。

流程表位置：数据目录下的 ``flows.toml`` 优先（改完下次调用即生效，按 mtime 重读），
没有就用插件包内自带的 ``flows.toml``；两者都没有时 ``list_flows`` 返回 ``exists=false``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from plugin.sdk.plugin import Err, NekoPluginBase, Ok, SdkError, neko_plugin, plugin_entry, tr

from .bridge.errors import BridgeError, FlowNotFound, StepFailed
from .bridge.flows import Flow, FlowBook, load_flows_file
from .bridge.runner import FlowRunner

PLUGIN_ROOT = Path(__file__).resolve().parent

_FLOW_ID_DOC = "流程 id，见 list_flows / describe_flow"
_ARGS_DOC = "流程参数：只能填该流程在 [flows.<id>.args] 里声明过的键，没声明的会被拒绝"


@neko_plugin
class PluginBridgePlugin(NekoPluginBase):
    """固定流程执行器。"""

    def __init__(self, ctx):
        super().__init__(ctx)
        self._cache: tuple[str, float, FlowBook] | None = None

    # ------------------------------------------------------------------ 流程表
    def _flows_path(self) -> tuple[Path, bool]:
        user = Path(self.data_path("flows.toml"))
        if user.is_file():
            return user, True
        return PLUGIN_ROOT / "flows.toml", False

    def _book(self) -> FlowBook:
        path, is_user = self._flows_path()
        if not path.is_file():
            return FlowBook(flows={}, source=str(path), exists=False)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        cached = self._cache
        if cached is not None and cached[0] == str(path) and cached[1] == mtime:
            return cached[2]
        book = load_flows_file(path)
        self._cache = (str(path), mtime, book)
        self._log("info", f"loaded {len(book.flows)} flow(s) from {path.name} (user={is_user})")
        return book

    def _flow(self, flow_id: str) -> tuple[Flow, FlowBook]:
        book = self._book()
        wanted = (flow_id or "").strip()
        flow = book.flows.get(wanted)
        if flow is None:
            raise FlowNotFound(
                f"没有流程 {wanted!r}" if wanted else "flow_id 不能为空",
                details={"flow": wanted, "available": sorted(book.flows)},
            )
        return flow, book

    # ------------------------------------------------------------------ 查询
    @plugin_entry(
        id="list_flows",
        name=tr("entries.listFlows.name", default="列出流程"),
        description=tr(
            "entries.listFlows.description",
            default="列出 flows.toml 里写定的流程、依赖的插件当前是否装了，以及流程表有没有校验告警。",
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["count", "exists"],
    )
    async def list_flows(self, **_):
        try:
            book = self._book()
        except BridgeError as exc:
            return _error_result(exc)
        flows = []
        for flow in book.flows.values():
            payload = flow.to_public()
            payload["plugins_present"] = {pid: await self._plugin_present(pid) for pid in flow.plugins}
            flows.append(payload)
        path, is_user = self._flows_path()
        return Ok(
            {
                "count": len(flows),
                "exists": book.exists,
                "source": book.source,
                "user_file": is_user,
                "flows_file": str(path),
                "warnings": list(book.warnings),
                "flows": flows,
            }
        )

    @plugin_entry(
        id="describe_flow",
        name=tr("entries.describeFlow.name", default="查看流程"),
        description=tr(
            "entries.describeFlow.description",
            default="展开一条流程的每一步：调哪个 entry、参数模板、超时、失败策略。执行前先看这个。",
        ),
        input_schema={
            "type": "object",
            "properties": {"flow_id": {"type": "string", "description": _FLOW_ID_DOC}},
            "required": ["flow_id"],
        },
        llm_result_fields=["id", "steps"],
    )
    async def describe_flow(self, flow_id: str = "", **_):
        try:
            flow, book = self._flow(flow_id)
        except BridgeError as exc:
            return _error_result(exc)
        payload = flow.to_public()
        payload["source"] = book.source
        payload["plugins_present"] = {pid: await self._plugin_present(pid) for pid in flow.plugins}
        return Ok(payload)

    # ------------------------------------------------------------------ 执行
    @plugin_entry(
        id="run_flow",
        name=tr("entries.runFlow.name", default="执行流程"),
        description=tr(
            "entries.runFlow.description",
            default="严格按 flows.toml 的顺序执行一条写定的流程；每一步调哪家插件的哪个入口都来自流程表，不做自动路由。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "flow_id": {"type": "string", "description": _FLOW_ID_DOC},
                "args": {"type": "object", "description": _ARGS_DOC},
                "include_outputs": {
                    "type": "boolean",
                    "description": "返回里是否带上每一步的完整输出；默认只给摘要，避免把大对象灌进对话",
                },
            },
            "required": ["flow_id"],
        },
        llm_result_fields=["ok", "flow", "duration_ms"],
    )
    async def run_flow(
        self,
        flow_id: str = "",
        args: dict[str, Any] | None = None,
        include_outputs: bool = False,
        **_,
    ):
        try:
            flow, _book = self._flow(flow_id)
        except BridgeError as exc:
            return _error_result(exc)

        runner = FlowRunner(self._call_entry, log=self._log)
        try:
            report = await runner.run(flow, args, include_outputs=bool(include_outputs))
        except BridgeError as exc:
            return _error_result(exc)

        if report.get("ok"):
            return Ok(report)
        error = report.get("error") or {}
        return Err(
            SdkError(
                error.get("message") or f"流程 {flow.id!r} 失败",
                code=str(error.get("code") or "STEP_FAILED"),
                details=report,
            )
        )

    # ------------------------------------------------------------------ 宿主调用
    async def _call_entry(self, ref: str, params: dict[str, Any], timeout: float) -> Any:
        result = await self.plugins.call_entry(ref, params, timeout=timeout)
        if isinstance(result, Err):
            detail = result.error
            raise StepFailed(
                f"{ref} 返回错误：{detail}",
                details={"entry": ref, "host_error": _describe_error(detail)},
            )
        return result.value

    async def _plugin_present(self, plugin_id: str) -> bool | None:
        try:
            return bool(await self.plugins.exists(plugin_id))
        except Exception as exc:  # noqa: BLE001 - 查询失败不该让整个列表挂掉
            self._log("warning", f"plugins.exists({plugin_id}) failed: {exc}")
            return None

    def _log(self, level: str, message: str) -> None:
        try:
            logger = self.logger
            getattr(logger, level, logger.info)(message)
        except Exception:  # noqa: BLE001 - 日志失败不该影响主流程
            pass


def _error_result(exc: BridgeError):
    payload = exc.to_dict()
    return Err(SdkError(payload["message"], code=payload["code"], details=payload.get("details")))


def _describe_error(error: Any) -> str:
    return str(error)[:600]