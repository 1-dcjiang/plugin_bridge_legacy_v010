"""按流程表顺序执行步骤。

边界（对应维护方在 #3859 的结论）：这里只做「用户写定的固定流程」——
每一步调哪家插件的哪个 entry、参数从哪来，全部写在 flows.toml 里；
执行器不猜下一步、不重试、不订阅别人的完成事件，也不因为某个输出「看起来像」
另一个 entry 的参数就自动转发。

失败语义只有两种：
* ``on_error = "stop"``（默认）：该步失败即整轮失败，剩余步骤标 skipped；
* ``on_error = "continue"``：记下错误继续跑，但这一步的 out 置为 None，
  后续任何对它取值的引用都会报错——不会悄悄用空值凑出一个「成功」。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from . import templating
from .errors import BridgeError, FlowArgsError, StepFailed
from .flows import Flow, Step

#: 宿主 call_entry 的签名：ref、params、timeout。
CallEntry = Callable[[str, dict[str, Any], float], Awaitable[Any]]

_PREVIEW_LIMIT = 400
_KEY_LIMIT = 20


class FlowRunner:
    """跑一条 :class:`~bridge.flows.Flow`。"""

    def __init__(self, call_entry: CallEntry, log: Callable[[str, str], None] | None = None) -> None:
        self._call = call_entry
        self._log = log

    async def run(
        self,
        flow: Flow,
        args: dict[str, Any] | None = None,
        *,
        include_outputs: bool = False,
    ) -> dict[str, Any]:
        payload = self._merge_args(flow, args)
        scope: dict[str, Any] = {"args": payload, "steps": {}}

        started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        started = time.perf_counter()
        records: list[dict[str, Any]] = []
        fatal: dict[str, Any] | None = None

        for step in flow.steps:
            if fatal is not None:
                records.append({"id": step.id, "entry": _entry_field(step), "status": "skipped"})
                continue
            record = await self._run_step(step, scope)
            records.append(record)
            if record["status"] == "error" and step.on_error == "stop":
                fatal = record.get("error")

        report: dict[str, Any] = {
            "flow": flow.id,
            "ok": fatal is None,
            "started_at": started_at,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "args": payload,
            "steps": [_public_record(record, include_outputs) for record in records],
        }
        if fatal is not None:
            report["error"] = fatal
        self._info(f"flow {flow.id} {'ok' if fatal is None else 'failed'} in {report['duration_ms']}ms")
        return report

    # ------------------------------------------------------------------ 内部
    def _merge_args(self, flow: Flow, args: dict[str, Any] | None) -> dict[str, Any]:
        payload = dict(flow.defaults)
        supplied = args or {}
        if not isinstance(supplied, dict):
            raise FlowArgsError("args 必须是对象", details={"flow": flow.id})
        unknown = sorted(set(supplied) - set(flow.defaults))
        if unknown:
            raise FlowArgsError(
                f"流程 {flow.id!r} 没声明参数 {unknown}；" f"可用的只有 {sorted(flow.defaults)}，新参数要写进 [flows.{flow.id}.args]",
                details={"flow": flow.id, "unknown": unknown, "accepted": sorted(flow.defaults)},
            )
        payload.update(supplied)
        return payload

    async def _run_step(self, step: Step, scope: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        record: dict[str, Any] = {
            "id": step.id,
            "entry": _entry_field(step),
            "status": "ok",
            "timeout": step.timeout,
            "attempts": 0,
        }
        try:
            if step.each is not None:
                items = self._each_items(step, scope)
                record["attempts"] = len(items)
                record["items"] = len(items)
                values = []
                for index, item in enumerate(items):
                    local = dict(scope)
                    local[step.alias] = item
                    params = templating.render(step.params, local)
                    values.append(await self._call_ref(step, step.entries[0], params))
                out: Any = values
            else:
                params = templating.render(step.params, scope)
                record["attempts"] = len(step.entries)
                values = [await self._call_ref(step, ref, params) for ref in step.entries]
                out = values[0] if len(values) == 1 else values
            scope["steps"][step.id] = {"out": out, "ok": True}
            record["out"] = out
        except BridgeError as exc:
            scope["steps"][step.id] = {"out": None, "ok": False, "error": exc.to_dict()}
            record["status"] = "error"
            record["error"] = exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - 未预期异常也要变成可读的步骤失败
            wrapped = StepFailed(
                f"步骤 {step.id!r} 抛出未预期异常：{type(exc).__name__}: {exc}",
                details={"step": step.id},
            )
            scope["steps"][step.id] = {"out": None, "ok": False, "error": wrapped.to_dict()}
            record["status"] = "error"
            record["error"] = wrapped.to_dict()
        record["duration_ms"] = int((time.perf_counter() - started) * 1000)
        if record["status"] == "error":
            self._info(f"flow step {step.id} failed: {record['error']['message']}")
        return record

    def _each_items(self, step: Step, scope: dict[str, Any]) -> list[Any]:
        expr = templating.full_expression(step.each or "")
        if expr is None:  # 配置期已校验，这里只兜底
            raise StepFailed("each 不是整值模板", details={"step": step.id})
        items = templating.resolve(scope, expr)
        if not isinstance(items, list):
            raise StepFailed(
                f"步骤 {step.id!r} 的 each 取到的不是数组",
                details={"step": step.id, "expr": expr, "type": type(items).__name__},
            )
        return items

    async def _call_ref(self, step: Step, ref: str, params: dict[str, Any]) -> Any:
        try:
            return await self._call(ref, params, step.timeout)
        except BridgeError:
            raise
        except Exception as exc:  # noqa: BLE001 - 宿主抛什么都要落到 STEP_FAILED
            raise StepFailed(
                f"调用 {ref} 失败：{type(exc).__name__}: {exc}",
                details={"step": step.id, "entry": ref, "timeout": step.timeout},
            ) from exc

    def _info(self, message: str) -> None:
        if self._log is not None:
            self._log("info", message)


def _entry_field(step: Step) -> Any:
    return step.entries[0] if len(step.entries) == 1 else list(step.entries)


def _public_record(record: dict[str, Any], include_outputs: bool) -> dict[str, Any]:
    public = dict(record)
    out = public.pop("out", None)
    if include_outputs and "status" in public and public["status"] == "ok":
        public["out"] = out
    elif out is not None:
        public["preview"] = preview(out)
    return public


def preview(value: Any) -> dict[str, Any]:
    """给面板/聊天用的输出摘要：不把整个大对象塞进返回里。"""
    if isinstance(value, dict):
        return {
            "type": "object",
            "keys": sorted(str(key) for key in value)[:_KEY_LIMIT],
            "size": len(value),
        }
    if isinstance(value, (list, tuple)):
        return {
            "type": "array",
            "size": len(value),
            "first": preview(value[0]) if value else None,
        }
    text = value if isinstance(value, str) else _dump(value)
    return {
        "type": _type_name(value),
        "preview": text[:_PREVIEW_LIMIT],
        "truncated": len(text) > _PREVIEW_LIMIT,
    }


def _dump(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return repr(value)


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    return type(value).__name__