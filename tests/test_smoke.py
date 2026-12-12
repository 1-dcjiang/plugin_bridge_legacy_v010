"""冒烟：包能按 unittest 发现规则导入，三个入口都在。"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ENTRIES = ("list_flows", "describe_flow", "run_flow")


class EntryPointsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tree = ast.parse((ROOT / "__init__.py").read_text(encoding="utf-8"))

    def _entry_ids(self) -> set[str]:
        found: set[str] = set()
        for node in ast.walk(self.tree):
            if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                if getattr(decorator.func, "id", "") != "plugin_entry":
                    continue
                for keyword in decorator.keywords:
                    if keyword.arg == "id" and isinstance(keyword.value, ast.Constant):
                        found.add(str(keyword.value.value))
        return found

    def test_declared_entries(self) -> None:
        self.assertEqual(self._entry_ids(), set(ENTRIES))

    def test_no_event_or_timer_handlers(self) -> None:
        """桥不订阅事件、不起定时器：出现这些装饰器就说明越界了。"""
        banned = {"on_event", "timer", "chat_command"}
        for node in ast.walk(self.tree):
            for decorator in getattr(node, "decorator_list", []):
                name = getattr(decorator.func, "id", "") if isinstance(decorator, ast.Call) else ""
                self.assertNotIn(name, banned)