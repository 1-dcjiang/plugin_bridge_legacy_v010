"""显式引用模板：只认 ``{{args.x}}`` 与 ``{{steps.id.out.y}}``。

三条刻意的限制，对应「不做通用路由」的定位：

1. 引用必须落在 ``args`` / ``steps``（以及 ``each`` 步骤的分步别名）下，
   不读宿主全局状态，也不读别的插件的状态；
2. 取不到就是错误，不返回空串、不猜默认值——写错字段名要当场暴露；
3. 整个值就是一个模板时返回原始类型（dict / list / 数字 / 布尔），
   这样上一步的输出可以直接当下一步的结构化参数，不会被字符串化。

一个字符串里出现多个模板时按字符串拼接，非字符串值用 JSON 表示。
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from .errors import TemplateError

_FULL = re.compile(r"^\{\{\s*([^{}]+?)\s*\}\}$")
_ANY = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")

#: 模板表达式允许的根名。``each`` 步骤的别名会临时加进 scope。
ROOTS: tuple[str, ...] = ("args", "steps")

#: 失败时最多回报多少个可选字段名，避免错误信息淹没在长对象里。
_KEY_LIMIT = 20
#: 失败回显的值最多保留多少字符。
_PREVIEW_LIMIT = 120


def full_expression(value: Any) -> str | None:
    """``"{{ steps.a.out }}"`` → ``"steps.a.out"``；不是整值模板则返回 ``None``。"""
    if not isinstance(value, str):
        return None
    match = _FULL.match(value)
    return match.group(1).strip() if match else None


def expressions(value: Any) -> list[str]:
    """递归收集值里所有模板表达式（保持出现顺序，可重复）。"""
    found: list[str] = []
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            found.extend(match.group(1).strip() for match in _ANY.finditer(item))
        elif isinstance(item, dict):
            stack.extend(reversed(list(item.values())))
        elif isinstance(item, (list, tuple)):
            stack.extend(reversed(list(item)))
    return found


def step_refs(value: Any) -> list[str]:
    """收集 ``steps.<id>...`` 里被引用到的步骤 id（去重、保持顺序）。"""
    seen: list[str] = []
    for expr in expressions(value):
        parts = _split(expr)
        if len(parts) >= 2 and parts[0] == "steps" and parts[1] not in seen:
            seen.append(parts[1])
    return seen


def resolve(scope: dict[str, Any], expr: str) -> Any:
    """按 ``a.b.0.c`` 形式从 scope 取值；任何一环断了都抛 :class:`TemplateError`。"""
    parts = _split(expr)
    if not parts:
        raise TemplateError("模板引用是空的", details={"expr": expr})
    root = parts[0]
    if root not in scope:
        raise TemplateError(
            f"未知引用根 {root!r}：这里只能用 {' / '.join(sorted(scope))}",
            details={"expr": expr, "roots": sorted(scope)},
        )
    if root == "steps" and len(parts) >= 2:
        failed = _failed_step(scope.get("steps"), parts[1], parts[2:])
        if failed is not None:
            raise failed

    current: Any = scope[root]
    walked = root
    for part in parts[1:]:
        walked = f"{walked}.{part}"
        if isinstance(current, dict):
            if part not in current:
                raise TemplateError(
                    f"引用 {walked!r} 不存在",
                    details={
                        "expr": expr,
                        "missing": walked,
                        "available": sorted(str(key) for key in current)[:_KEY_LIMIT],
                    },
                )
            current = current[part]
        elif isinstance(current, (list, tuple)):
            if not part.isdigit():
                raise TemplateError(
                    f"引用 {walked!r} 需要数组下标，拿到的是 {part!r}",
                    details={"expr": expr, "length": len(current)},
                )
            index = int(part)
            if index >= len(current):
                raise TemplateError(
                    f"引用 {walked!r} 下标越界",
                    details={"expr": expr, "length": len(current)},
                )
            current = current[index]
        else:
            raise TemplateError(
                f"引用 {walked!r} 解析不下去：上一层是 {_type_name(current)}",
                details={"expr": expr, "value": _stringify(current)[:_PREVIEW_LIMIT]},
            )
    return current


def render(value: Any, scope: dict[str, Any]) -> Any:
    """把参数表里的模板全部展开；dict / list 递归处理，其余原样返回。"""
    if isinstance(value, str):
        inner = full_expression(value)
        if inner is not None:
            return copy.deepcopy(resolve(scope, inner))
        if "{{" not in value:
            return value
        if value.count("{{") != len(_ANY.findall(value)):
            raise TemplateError(
                "有未闭合的 {{",
                details={"value": value[:_PREVIEW_LIMIT]},
            )
        return _ANY.sub(lambda match: _stringify(resolve(scope, match.group(1).strip())), value)
    if isinstance(value, dict):
        return {key: render(item, scope) for key, item in value.items()}
    if isinstance(value, list):
        return [render(item, scope) for item in value]
    return value


def _failed_step(steps: Any, step_id: str, rest: list[str]) -> TemplateError | None:
    """失败的步骤只剩 ``{{steps.id.ok}}`` 能读——别的取值一律报错，不用空值糊过去。"""
    if not isinstance(steps, dict):
        return None
    node = steps.get(step_id)
    if not isinstance(node, dict) or node.get("ok") is not False:
        return None
    if rest == ["ok"]:
        return None
    detail = node.get("error") or {}
    message = detail.get("message") if isinstance(detail, dict) else None
    return TemplateError(
        f"步骤 {step_id!r} 失败了，输出不可用" + (f"：{message}" if message else ""),
        details={"step": step_id, "error": detail},
    )


def _split(expr: str) -> list[str]:
    return [part for part in expr.strip().split(".") if part]


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "对象"
    if isinstance(value, list):
        return "数组"
    return type(value).__name__


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)