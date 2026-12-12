# 插件桥（plugin_bridge）

把「第几步调哪家插件的哪个入口、参数从哪来、失败怎么办」写进一份 `flows.toml`，每次按表执行。
适合流程已经想清楚的场景：**取数据 → 处理 → 通知**，或者同一份内容按顺序投给几个插件。

它不接管对话、不生成内容、不猜下一步。跨插件调用仍然是一次一次显式的 `call_entry`，
桥只负责顺序、参数绑定和失败策略。

## 能做什么

- **固定流程**：一条流程写成若干步骤，步骤按书写顺序执行，后面的只能引用前面的输出。
- **参数只走显式引用**：`{{args.x}}`（调用时传的参数）、`{{steps.id.out.y}}`（前一步的输出）。
  取不到就报错，不返回空串、不猜默认值。
- **一对多**：
  - `entry = ["a:push", "b:save"]`：固定多目标，按顺序各调一次，参数相同；
  - `each = "{{steps.fetch.out.items}}"`：按条数展开，每条调一次，参数里用 `{{item.title}}` 取当前条目。
- **失败策略**：`on_error = "stop"`（默认，失败即停，剩余步骤标 skipped）或 `"continue"`
  （记下错误继续，但该步输出不可用——后续读它会直接报错，不会拿空值凑成功）。
- **超时收口**：单步 `timeout` 上限 60s（宿主跨插件调用的硬限制），超过会被夹到 60 并给一条校验告警。

## 不能做什么（刻意的边界）

- 不做自动路由：没有「让模型决定下一步调谁」的路径；
- 不订阅别的插件的完成事件，流程里没有「等 B 完成再继续」这种步骤；
- 不从输出里猜下一跳：参数只能来自上面那两种引用；
- 不重试：要重试就自己多写一步，或把重试放在被调插件里；
- 不修改别的插件的状态：只调它们已经对外暴露的 entry。

## 三个入口

| 入口 | 作用 |
|---|---|
| `list_flows` | 列出流程、每步依赖的插件当前装没装、流程表的校验告警 |
| `describe_flow` | 展开一条流程：每步调用哪个 entry、参数模板、超时、失败策略 |
| `run_flow` | 按表执行；`args` 只能填该流程声明过的键，`include_outputs` 决定返回里带不带每步完整输出（默认只给摘要） |

## 流程表放哪

- 优先读插件数据目录下的 `flows.toml`（改完下次调用即生效，按文件修改时间重读）；
- 没有就读插件包内自带的 `flows.toml`；
- 两个都没有时 `list_flows` 返回 `exists = false`，并给出应该放到哪。

`list_flows` 返回的 `flows_file` 就是当前生效文件的绝对路径，照着建就行。
仓库里的 [`flows.example.toml`](flows.example.toml) 可以直接抄，完整字段说明见 [`docs/flows.md`](docs/flows.md)。

最小例子：

```toml
version = 1

[flows.daily_digest]
name = "每日摘要"

[flows.daily_digest.args]
limit = 20

[[flows.daily_digest.steps]]
id = "fetch"
entry = "your_source_plugin:list_items"
params = { limit = "{{args.limit}}" }

[[flows.daily_digest.steps]]
id = "notify"
entry = ["your_notify_plugin:push_text", "your_archive_plugin:save_note"]
on_error = "continue"
params = { text = "{{steps.fetch.out.text}}" }
```

## 错误码

返回的 `Err.code` 稳定，可直接用来分支：

| code | 含义 |
|---|---|
| `FLOW_CONFIG_INVALID` | `flows.toml` 不合法（未知字段、引用错位、超时非法），`details.location` 给到具体字段路径 |
| `FLOW_NOT_FOUND` | 没有这条流程；`details.available` 列出当前可用的 |
| `FLOW_ARG_UNKNOWN` | 调用时给了流程没声明的参数；`details.accepted` 列出可用键 |
| `TEMPLATE_UNRESOLVED` | 模板引用取不到值，或引用了一个失败步骤的输出 |
| `STEP_FAILED` | 某步的 `call_entry` 失败，或对方返回了错误；`details.entry` 是那一步的入口 |

流程跑失败时 `run_flow` 返回 `Err`，`details` 里是完整报告（哪步成功、哪步跳过、耗时），不会只剩一句错误消息。

## 与调用链权限的关系

宿主目前只记录跨插件调用链，后续才会按「链上每个插件都被批准过这项能力」拦截。
也就是说：如果某一步的目标 entry 会读记忆 / 读对话 / 推消息，那么**桥自己**也需要被批准同样的权限，
否则等宿主开始拦截时这条流程会被拦在目标插件里。桥本身不读这些内容，只做转发。

## 测试

```bash
python -m unittest discover -s tests -t .
```

用例覆盖：模板解析（含失败步骤不可读）、流程表校验（拼错字段 / 前向引用 / 超时越界 / 别名冲突）、
执行语义（顺序、参数绑定、stop/continue、一对多、返回摘要），以及 manifest / i18n / 示例流程表一致性。
测试只依赖标准库，不需要起宿主。

---

MIT，见 [LICENSE](LICENSE)。仓库骨架与 CI 工作流由官方 `neko-plugin` CLI 生成，说明见 [NOTICE.md](NOTICE.md)。