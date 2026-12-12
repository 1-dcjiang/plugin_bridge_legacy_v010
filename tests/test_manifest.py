"""清单与文案的一致性：manifest、i18n、示例流程表、版本号。"""

from __future__ import annotations

import json
import re
import tomllib
import unittest
from pathlib import Path

from bridge.flows import load_flows_file

ROOT = Path(__file__).resolve().parents[1]


def _manifest() -> dict:
    return tomllib.loads((ROOT / "plugin.toml").read_text(encoding="utf-8"))


class ManifestTest(unittest.TestCase):
    def test_entry_points_at_this_package(self) -> None:
        manifest = _manifest()
        self.assertEqual(manifest["plugin"]["id"], "plugin_bridge")
        self.assertEqual(
            manifest["plugin"]["entry"],
            "plugin.plugins.plugin_bridge:PluginBridgePlugin",
        )

    def test_version_matches_pyproject(self) -> None:
        version = _manifest()["plugin"]["version"]
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["version"], version)

    def test_class_is_defined_in_package_entry(self) -> None:
        source = (ROOT / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("class PluginBridgePlugin(", source)

    def test_i18n_configured(self) -> None:
        manifest = _manifest()
        i18n = manifest["plugin"]["i18n"]
        self.assertEqual(i18n["default_locale"], "zh-CN")
        self.assertTrue((ROOT / i18n["locales_dir"] / "zh-CN.json").is_file())
        self.assertTrue((ROOT / i18n["locales_dir"] / "en.json").is_file())


class I18nTest(unittest.TestCase):
    def setUp(self) -> None:
        source = (ROOT / "__init__.py").read_text(encoding="utf-8")
        self.keys = sorted(set(re.findall(r'tr\(\s*"([^"]+)"', source)))
        self.zh = json.loads((ROOT / "i18n" / "zh-CN.json").read_text(encoding="utf-8"))
        self.en = json.loads((ROOT / "i18n" / "en.json").read_text(encoding="utf-8"))

    def test_every_tr_key_exists_in_both_locales(self) -> None:
        self.assertTrue(self.keys)
        for key in self.keys:
            self.assertIn(key, self.zh, f"zh-CN 缺 {key}")
            self.assertIn(key, self.en, f"en 缺 {key}")

    def test_locales_have_the_same_keys(self) -> None:
        self.assertEqual(sorted(self.zh), sorted(self.en))

    def test_entries_have_name_and_description(self) -> None:
        for key in self.keys:
            self.assertTrue(self.zh[key].strip(), key)
            self.assertTrue(self.en[key].strip(), key)


class ExampleFlowsTest(unittest.TestCase):
    def test_example_file_is_valid(self) -> None:
        book = load_flows_file(ROOT / "flows.example.toml")
        self.assertIn("daily_digest", book.flows)
        self.assertIn("tags_to_each", book.flows)
        self.assertEqual(book.warnings, ())