# Triage Labels

五个 triage 角色与标签字符串的映射（当前全部使用默认名）：

| 角色 | 本仓标签 | 含义 |
| --- | --- | --- |
| `needs-triage` | `needs-triage` | 维护者需要评估 |
| `needs-info` | `needs-info` | 等待提问人补充信息 |
| `ready-for-agent` | `ready-for-agent` | 描述完整，可交给 AFK agent |
| `ready-for-human` | `ready-for-human` | 需要人工实现 |
| `wontfix` | `wontfix` | 不会处理 |

skill 提到某个角色时（例如“apply the AFK-ready triage label”），使用对应标签字符串。

仓库现状：`ready-for-agent`、`wontfix` 已存在；`needs-triage`、`needs-info`、`ready-for-human` 未创建，第一次需要时用 `gh label create` 补建。
