"""读取并校验 ``flows.toml``。

流程表是用户手写的，所以这里把「能写什么」收得很紧：

* 未知字段直接报错——拼错的 ``timeou`` 不会静默变成默认值；
* 步骤只能引用写在它前面的步骤，写错顺序在 describe_flow 就能看到，不必等真跑一遍；
* 超时按跨插件调用上限 60s 收口，并留一条 warning 说明改了哪里；
* 解析结果是不可变对象，执行期不再改配置。
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import templating
from .errors import FlowConfigError

#: 单次跨插件调用的生效上限（宿主硬限制）。
MAX_TIMEOUT = 60.0
#: 不写 timeout 时用的值。宿主 call_entry 的默认值是 10s。
DEFAULT_TIMEOUT = 10.0

_ALLOWED_TOP = {"version", "flows"}
_ALLOWED_FLOW = {"name", "description", "args", "steps"}
_ALLOWED_STEP = {"id", "entry", "params", "timeout", "on_error", "each", "as"}

_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_REF_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+$")
_ALIAS_RE = re.compile(r"^[a-z][a-z0-9_]{0,23}$")

_RESERVED_ALIASES = {"args", "steps"}
_ON_ERROR = ("stop", "continue")


@dataclass(frozen=True)
class Step:
    """一个固定步骤。"""

    id: str
    entries: tuple[str, ...]
    params: dict[str, Any]
    timeout: float
    on_error: str = "stop"
    each: str | None = None
    alias: str = "item"

    def to_public(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "entry": self.entries[0] if len(self.entries) == 1 else list(self.entries),
            "params": self.params,
            "timeout": self.timeout,
            "on_error": self.on_error,
        }
        if self.each is not None:
            payload["each"] = self.each
            payload["as"] = self.alias
        return payload


@dataclass(frozen=True)
class Flow:
    """一条写定的流程。"""

    id: str
    name: str
    description: str
    defaults: dict[str, Any]
    steps: tuple[Step, ...]
    warnings: tuple[str, ...] = ()

    @property
    def entries(self) -> list[str]:
        refs: list[str] = []
        for step in self.steps:
            refs.extend(ref for ref in step.entries if ref not in refs)
        return refs

    @property
    def plugins(self) -> list[str]:
        ids: list[str] = []
        for ref in self.entries:
            plugin_id = ref.split(":", 1)[0].strip()
            if plugin_id not in ids:
                ids.append(plugin_id)
        return ids

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "args": self.defaults,
            "steps": [step.to_public() for step in self.steps],
            "entries": self.entries,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class FlowBook:
    """一次读到的全部流程。"""

    flows: dict[str, Flow] = field(default_factory=dict)
    source: str = "flows.toml"
    warnings: tuple[str, ...] = ()
    exists: bool = True


def load_flows(text: str, *, source: str = "flows.toml") -> FlowBook:
    """把 TOML 文本解析成 FlowBook；任何不合规都抛 FlowConfigError。"""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise FlowConfigError(
            f"{source} 不是合法 TOML：{exc}",
            details={"source": source},
        ) from exc

    unknown = sorted(set(data) - _ALLOWED_TOP)
    if unknown:
        _fail(source, f"顶层出现未知字段 {unknown}；只支持 {sorted(_ALLOWED_TOP)}")

    raw_flows = data.get("flows", {})
    if not isinstance(raw_flows, dict):
        _fail("flows", "必须是表：[flows.<flow_id>]")

    flows: dict[str, Flow] = {}
    warnings: list[str] = []
    for flow_id, raw in raw_flows.items():
        flow = _parse_flow(flow_id, raw, f"flows.{flow_id}")
        flows[flow_id] = flow
        warnings.extend(flow.warnings)
    return FlowBook(flows=flows, source=source, warnings=tuple(warnings), exists=True)


def load_flows_file(path: Path, *, source: str | None = None) -> FlowBook:
    """从磁盘读流程表（UTF-8，容忍 BOM）。"""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise FlowConfigError(
            f"读不到流程表 {path}：{exc}",
            details={"path": str(path)},
        ) from exc
    return load_flows(text, source=source or Path(path).name)


def _parse_flow(flow_id: Any, raw: Any, location: str) -> Flow:
    if not isinstance(flow_id, str) or not _ID_RE.match(flow_id):
        _fail(location, f"流程 id {flow_id!r} 不合法：小写字母开头，只用 a-z0-9_，最长 32")
    if not isinstance(raw, dict):
        _fail(location, "必须写成 [flows.<flow_id>] 表")

    unknown = sorted(set(raw) - _ALLOWED_FLOW)
    if unknown:
        _fail(location, f"未知字段 {unknown}；只支持 {sorted(_ALLOWED_FLOW)}")

    name = _as_text(raw.get("name", flow_id), f"{location}.name")
    description = _as_text(raw.get("description", ""), f"{location}.description")

    raw_defaults = raw.get("args", {})
    if not isinstance(raw_defaults, dict):
        _fail(f"{location}.args", "必须是表，例如 args = { limit = 20 }")
    defaults = _jsonish(raw_defaults, f"{location}.args")

    raw_steps = raw.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        _fail(f"{location}.steps", "至少要有一个 [[flows.<flow_id>.steps]]")

    warnings: list[str] = []
    steps: list[Step] = []
    seen: set[str] = set()
    for index, raw_step in enumerate(raw_steps):
        step_location = f"{location}.steps[{index}]"
        step = _parse_step(raw_step, step_location, seen, warnings)
        if step.id in seen:
            _fail(step_location, f"步骤 id {step.id!r} 重复")
        seen.add(step.id)
        steps.append(step)

    for step in steps:
        expressions = templating.expressions(step.params)
        if step.each:
            expressions = expressions + templating.expressions(step.each)
        for expr in expressions:
            parts = [part for part in expr.split(".") if part]
            head = parts[0] if parts else ""
            if head not in {"args", "steps", step.alias}:
                _fail(
                    f"{location}.steps[{step.id}]",
                    f"引用 {expr!r} 的根 {head!r} 不可用：只支持 args / steps"
                    + (f" / {step.alias}" if step.each else ""),
                )

    return Flow(
        id=flow_id,
        name=name,
        description=description,
        defaults=defaults,
        steps=tuple(steps),
        warnings=tuple(warnings),
    )


def _parse_step(raw: Any, location: str, seen: set[str], warnings: list[str]) -> Step:
    if not isinstance(raw, dict):
        _fail(location, "必须是表")
    unknown = sorted(set(raw) - _ALLOWED_STEP)
    if unknown:
        _fail(location, f"未知字段 {unknown}；只支持 {sorted(_ALLOWED_STEP)}")

    step_id = raw.get("id")
    if not isinstance(step_id, str) or not _ID_RE.match(step_id):
        _fail(location, f"步骤 id {step_id!r} 不合法：小写字母开头，只用 a-z0-9_，最长 32")

    entries = _parse_entries(raw.get("entry"), f"{location}.entry")
    if "each" in raw and len(entries) > 1:
        _fail(location, "each（一对多展开）不能和 entry 数组（固定多目标）同时用")

    raw_params = raw.get("params", {})
    if not isinstance(raw_params, dict):
        _fail(f"{location}.params", "必须是表")
    params = _jsonish(raw_params, f"{location}.params")

    timeout = _parse_timeout(raw.get("timeout", DEFAULT_TIMEOUT), f"{location}.timeout", warnings)

    on_error = raw.get("on_error", "stop")
    if on_error not in _ON_ERROR:
        _fail(f"{location}.on_error", f"on_error 只能是 {list(_ON_ERROR)}，拿到 {on_error!r}")

    each = raw.get("each")
    if each is not None and templating.full_expression(each) is None:
        _fail(f"{location}.each", "必须是一个整值模板，例如 each = \"{{ steps.fetch.out.items }}\"")

    alias = raw.get("as", "item")
    if not isinstance(alias, str) or not _ALIAS_RE.match(alias):
        _fail(f"{location}.as", f"分步别名 {alias!r} 不合法：小写字母开头，只用 a-z0-9_，最长 24")
    if alias in _RESERVED_ALIASES:
        _fail(f"{location}.as", f"别名 {alias!r} 与保留名冲突：{sorted(_RESERVED_ALIASES)}")

    for ref_step in templating.step_refs(params):
        if ref_step == step_id:
            _fail(f"{location}.params", "步骤不能引用自己")
        if ref_step not in seen:
            _fail(
                f"{location}.params",
                f"引用了步骤 {ref_step!r}，但它不存在或排在当前步骤之后；流程是顺序执行的",
            )
    if each is not None:
        for ref_step in templating.step_refs(each):
            if ref_step not in seen:
                _fail(f"{location}.each", f"引用了步骤 {ref_step!r}，但它不存在或排在当前步骤之后")

    return Step(
        id=step_id,
        entries=entries,
        params=params,
        timeout=timeout,
        on_error=str(on_error),
        each=each,
        alias=alias,
    )


def _parse_entries(raw: Any, location: str) -> tuple[str, ...]:
    if isinstance(raw, str):
        candidates: list[Any] = [raw]
    elif isinstance(raw, list) and raw:
        candidates = list(raw)
    else:
        _fail(location, "必须是 \"插件:入口\"，或非空的 \"插件:入口\" 数组")

    entries: list[str] = []
    for item in candidates:
        if not isinstance(item, str) or not _REF_RE.match(item.strip()):
            _fail(location, f"引用 {item!r} 不是 \"插件:入口\" 形式")
        entries.append(item.strip())
    if len(set(entries)) != len(entries):
        _fail(location, f"引用重复：{entries}")
    return tuple(entries)


def _parse_timeout(raw: Any, location: str, warnings: list[str]) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        _fail(location, f"必须是数字（秒），拿到 {raw!r}")
    value = float(raw)
    if value <= 0:
        _fail(location, f"必须大于 0，拿到 {value}")
    if value > MAX_TIMEOUT:
        warnings.append(f"{location}: {value:g}s 超过单次跨插件调用上限，已按 {MAX_TIMEOUT:g}s 处理")
        return MAX_TIMEOUT
    return value


def _jsonish(value: Any, location: str) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _jsonish(item, f"{location}.{key}") for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonish(item, f"{location}[{index}]") for index, item in enumerate(value)]
    _fail(location, f"值 {value!r} 不是可传给 entry 的 JSON 类型")


def _as_text(value: Any, location: str) -> str:
    if not isinstance(value, str):
        _fail(location, f"必须是字符串，拿到 {value!r}")
    return value


def _fail(location: str, message: str) -> None:
    raise FlowConfigError(message, details={"location": location})