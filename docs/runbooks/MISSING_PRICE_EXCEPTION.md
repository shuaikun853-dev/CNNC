# 缺价例外与 COMPLETE 收口运行手册

> 适用：STEP_1 增量 tick / closeout / force-finalize 的完整性收口。实现见
> `app/services/completion_integrity.py`；状态机规格见
> `CNNC_PHASE1_COMPLETE_STATE_MACHINE_20261209.md`。

## 1. 状态语义（enforce 模式）

| 状态 | 条件 | 出表 |
|---|---|---|
| `COMPLETE` | 四计数全 0：`remote_incomplete`、`unresolved_remote_tasks`、`unaccounted_input_rows`、`missing_price_rows` | 允许 |
| `COMPLETE_WITH_EXCEPTIONS` | 仅 `missing_price_rows>0` 且被业务逐条例外完整覆盖；其余三计数必须 0 | 允许 |
| `BLOCKED` | 无合法例外的缺价、远端未完成/未决、输入未入账、证据冲突（含 `FORCE_FINALIZE_RECOVERY_EVIDENCE_DRIFT`） | 拒绝 |
| `WAITING_USER` | 人工复核/认证暂停 | 等待 |
| `ACTIVE` | tick/finalize 未完成 | 等待 |
| `COMPLETE_LEGACY_UNVERIFIED` | 部署前已 FINALIZED、metrics 无 completeness 的历史批次 | 已出表，不改写；不得计入 COMPLETE |

- `CNNC_COMPLETE_INTEGRITY_MODE` 默认 `enforce`（验收要求 COMPLETE 必须四计数全 0）。
  紧急回退可设 `observe`：只放行「仅完整性」阻断并大声告警，记录 `enforced=false`；
  不得把 observe 结果当作修复完成，需在报告中标注。
- 远端未完成 / 未决 / 输入未入账 **永不可由业务例外豁免**。

## 2. 缺价例外的产生（只能由业务批准）

代码从不自动生成或批准例外。运维在业务书面批准后，按以下 JSON 结构生成文件（不得放 C 盘或网络路径）：

```json
{
  "schema_version": 1,
  "kind": "MISSING_PRICE_EXCEPTION",
  "approved_by": "<业务审批人>",
  "approved_at": "2026-12-09T21:00:00+08:00",
  "reason": "<业务口径：为何该批缺价可发布>",
  "frozen_snapshot_id": 29,
  "business_date": "2026-12-09",
  "max_missing_price_rows": 10,
  "records": [
    {"record_id": "742869043185737728|sku-1|https://...", "document_id": "742869043185737728",
     "sku_id": "sku-1", "ext_url": "https://...", "reason_code": "PREWARM_FAILED_LINK"}
  ],
  "manifest_sha256": "<对 records 规范化 JSON 计算的 sha256>"
}
```

校验（任一失败即 BLOCKED，不得放宽）：
- `approved_by/approved_at/reason` 非空，`approved_at` 为 ISO-8601；
- `frozen_snapshot_id` 与本次冻结快照一致；`max_missing_price_rows == len(records)`；
- 例外 `record_id` 必须**逐条、多重集精确覆盖**投影出的缺价行：uncovered 或 unexpected 均为
  `EXCEPTION_COVERAGE_MISMATCH`；同一业务身份的两条合法重复缺价行无法用唯一 record 覆盖 →
  BLOCKED（人工处理，不得合并批准）；
- `manifest_sha256` 与操作员锁定值一致（force/dashboard 必须同时锁定预览 SHA 与条数）；
- 文件必须为本地绝对路径（拒绝 C 盘、UNC、相对路径）。

## 3. 普通收口（调度路径）

`closeout`/`finalize` 与 force 共用同一评估器。若业务已批准例外，通过环境变量交给调度进程：

```
CNNC_MISSING_PRICE_EXCEPTION_FILE=E:\...\missing_price_exception.json
CNNC_EXPECTED_EXCEPTION_SHA256=<64 hex>
CNNC_EXPECTED_EXCEPTION_COUNT=<n>
CNNC_MAX_REMOTE_INCOMPLETE=0
CNNC_MAX_UNRESOLVED_REMOTE_TASKS=0
CNNC_MAX_UNACCOUNTED_INPUT_ROWS=0
CNNC_MAX_MISSING_PRICE_ROWS=0
```

无例外文件时，缺价 >0 的普通收口会 `BLOCKED`（计划任务 STOP，非静默成功），这是预期行为。

## 4. 强制收口（人工/看板）

CLI：
```powershell
E:\Python314\python.exe -B scripts\incremental_price_audit.py force-finalize `
  --business-date 2026-12-09 `
  --runtime-root "E:\.A中核运维\cnnc-ops-agent\runtime\incremental_price_audit" `
  --max-remote-incomplete 0 --max-unresolved-remote-tasks 0 `
  --max-unaccounted-input-rows 0 --max-missing-price-rows 0 `
  --missing-price-exception E:\...\missing_price_exception.json `
  --expected-exception-sha256 <64 hex> --expected-exception-count 10
```
退出码：COMPLETE/CWX/ALREADY_FINALIZED = 0；BLOCKED = 2。看板对应端点返回：
缺价无例外 → 409 `EXCEPTION_REQUIRED`；有文件但未锁 SHA/条数 → 409
`EXCEPTION_SHA_REQUIRED` / `EXCEPTION_COUNT_REQUIRED`；缺价数变化 → 409
`STALE_MISSING_PRICE_COUNT`。

## 5. 发布后

- `metrics_json.completeness`（绑定 `frozen_snapshot_id`/`counts_snapshot_id`）、manifest
  `completeness`（schema v2，旧 v1 仍可读/复用）、BATCH_STATE `integrity:`/`exception:`
  三处一致；`FINALIZED` 后不可变，`ALREADY_FINALIZED` 不得重算成 COMPLETE。
- Dashboard：COMPLETE 绿、CWX amber、BLOCKED 红、legacy 灰+attention；禁止 finalized 一律绿色。
- 历史批次（2026-12-04/07/08/09）不写 DB、不改 workbook；仅按 metrics 显示为
  legacy/CWX 语义。

## 6. 回滚

- 代码回滚：部署上一 release / `git revert`（禁止 `git reset --hard` / `git clean`）。
- 判定回滚：设置 `CNNC_COMPLETE_INTEGRITY_MODE=observe` 只影响后续判定；已 BLOCKED 批次
  的人工处置需另行授权；禁止删除 `completeness` 键或改写 FINALIZED metrics。
