# 出处与第三方说明

本仓库没有内置、改写或再分发任何第三方代码。所有 `.py` 都是为这个插件新写的。

仓库骨架由官方 CLI 生成：

```bash
neko-plugin init plugin_bridge --name "插件桥"
```

生成物包括 `AGENTS.md`、`CLAUDE.md`、`.vscode/`、`.gitignore`、`ruff.toml`、`tests/test_smoke.py`
的初始版本，以及 `.github/workflows/verify.yml`、`.github/workflows/release.yml`。
两个工作流文件带 `# managed-template: plugin-market-actions-v1` 标记，属于 N.E.K.O 官方的标准模板，
调用的是 `Project-N-E-K-O/N.E.K.O/.github/workflows/plugin-market-*.yml@main`；
请按上游模板升级，不要手改成自定义流水线（`neko-plugin publish` 会把非标准工作流判为不合规）。

`.agents/skills/neko-plugin/` 是同一 CLI 附带的技能快照，用于本地开发时对齐官方约定，同样不含本项目的修改。

跨插件调用的能力来自 N.E.K.O 宿主 SDK（`self.plugins.call_entry`），这里只调用，不复制实现。
上游项目：<https://github.com/Project-N-E-K-O/N.E.K.O>（MIT）。

许可证：本仓库 MIT，见 [LICENSE](LICENSE)。