# SaaS 推送失败构造手册

> 仅在用户明确要求「构造推送失败」「把这条数据的链接全部解绑后再推送」时使用。它不属于每日三步，也不得由其他步骤自动触发。

## 用途与固定边界

- 目标：把一条商品的**全部有效链接**解绑，再调用 `pushCommodityPrice`，得到可复核的推送失败响应和证据。
- 租户固定 `188605`，商品池固定 `222`。
- 入口固定 `scripts/saas_push_failure_lab.py`；查询模板固定 `data/saas_zhuangtai.curl`；运行时认证只来自 `data/auth_state.json`。
- 每次只处理一个文档 ID（监控行的 `commodityId`）。禁止批量拼接、禁止手工循环 cURL、禁止使用用户消息里的 Token。
- 每个写请求只发送一次；超时、连接中断、非 JSON、认证失败或非 `rspCode=0000` 都立即停止，不自动重试。

## 阶段

| 阶段 | 读/写 | 作用 |
|---|---|---|
| `preview` | 只读 | 按文档 ID 锁定监控行 `id`、`myCommodityId`、全部有效链接和清单 SHA-256 |
| `unbind` | 写 | 把预览锁定的每条有效链接置为 `isValid=0`；复查必须为 0 条有效链接 |
| `recalc` | 写 | 按门户抓包原样重算价格：`id` 传商品池 `222`，`myCommodityId` 传文档 ID |
| `push` | 写 | 在 0 条有效链接的前提下调用推送，记录 `rspCode`；非 `0000` 即预期中的推送失败 |
| `restore` | 写 | 按本批次 `unbind_events.jsonl` 逐条恢复 `isValid=1` |
| `run` | 写 | 一次执行 `unbind` → `recalc`（默认）→ `push`；`--skip-recalc` 可跳过重算 |

## 执行步骤

1. 新建时间戳批次目录并只读预览：

```powershell
python scripts\saas_push_failure_lab.py `
  --document-id <文档ID> `
  --output-dir runtime\push_failure_<时间戳> `
  --phase preview
```

2. 核对 `monitor_id`、`valid_relation_count`、`manifest_sha256` 和 `preview.json`。预览只有查询，不解绑、不重算、不推送。

3. 用户二次确认后解绑全部有效链接（数量必须等于预览）：

```powershell
python scripts\saas_push_failure_lab.py `
  --document-id <文档ID> `
  --output-dir runtime\push_failure_<时间戳> `
  --phase unbind `
  --expected-valid-count <预览数量>
```

4. 需要先重算价格时（可选，按门户抓包字段）：

```powershell
python scripts\saas_push_failure_lab.py --document-id <文档ID> --output-dir runtime\push_failure_<时间戳> --phase recalc
```

5. 推送并记录结果：

```powershell
python scripts\saas_push_failure_lab.py `
  --document-id <文档ID> `
  --output-dir runtime\push_failure_<时间戳> `
  --phase push `
  --confirm-push-id <monitor_id>
```

> 如果解绑后由用户在门户手工点击「推送」，不要再执行 `--phase push`，避免同一商品重复推送；把门户返回和截图证据补记到本批次 `BATCH_STATE.md` 即可。

已预览并完成二次授权后，也可以用一次调用完成解绑、重算和推送（任一步失败立即停止）：

```powershell
python scripts\saas_push_failure_lab.py `
  --document-id <文档ID> `
  --output-dir runtime\push_failure_<时间戳> `
  --phase run `
  --expected-valid-count <预览数量> `
  --confirm-push-id <monitor_id>
```

6. 需要撤销实验时，按解绑事件恢复链接：

```powershell
python scripts\saas_push_failure_lab.py --document-id <文档ID> --output-dir runtime\push_failure_<时间戳> --phase restore
```

## 判定

- `unbind`：数量或链接集合与预览不一致时拒绝执行且零写；任一返回非 `0000` 立即停止，已发送事件逐条 fsync；结束后复查有效链接必须为 0。
- `recalc`：可选阶段；`unbind` 完成后才能执行，返回非 `0000` 立即停止并转 `BLOCKED`。
- `push`：`unbind` 或 `recalc` 完成后才能执行；仍有有效链接时拒绝执行；`rspCode!=0000` 记为 `PUSH_FAILED`（预期，退出码 0）；`rspCode=0000` 记为 `UNEXPECTED_SUCCESS`（退出码 2，批次转 `BLOCKED`，必须停止排查为什么没有链接仍能推送）。
- `restore`：只恢复本批次解绑过的链接，并复查恢复数量。
- 批次进入 `BLOCKED` 后，`unbind`、`recalc`、`push` 都拒绝继续；只能 `restore` 或换新时间戳目录重新预览。

> 实测要点（2026-10-26，725499638730608640）：解绑全部链接后直接推送仍返回 `rspCode=0000`（服务端沿用监控行里已算好的 `newPrice`）；补调 `zhPriceMonitorConsume` 虽然返回 `0000`，但 `data=null`、`newPrice` 仍为 `5127.59`，再次推送仍然成功。该重算接口不保证清价，**构造失败前必须先确认 `newPrice` 已为空**，否则只会重复推送同一个价格。

## 证据与脱敏

- 批次目录内：`preview.json`、`unbind_events.jsonl`、`unbind_summary.json`、`recalc.json`、`recalc_monitor.json`、`push_result.json`、`summary.json`、`BATCH_STATE.md`。
- 事件只记录 `skuId`、`shopCode`、`rspCode`、`rspDesc` 和时间；不记录 Cookie、Token 或完整请求头。

## 授权

- 用户给出准确文档 ID 并明确要求构造推送失败，只授权预览。
- 解绑前必须报出有效链接数、清单 SHA-256 和监控行 id，用户确认后带 `--expected-valid-count` 执行。
- 推送前必须复查 0 条有效链接，并带 `--confirm-push-id` 执行。一次授权不得跨商品、跨批次或跨动作沿用。
- 解绑会直接影响线上价格指数，必须先向用户说明；需要撤销时使用 `--phase restore`。

## 验证

```powershell
python -m pytest tests\test_saas_push_failure_lab.py -q
python -m py_compile scripts\saas_push_failure_lab.py
```

自动化测试只能使用替身响应，不得调用真实解绑、重算或推送接口。
