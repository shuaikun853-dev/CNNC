# M2 认证 × STEP_1 合并顺序（部署前必读）

状态：**只读核对完成；未 merge / 未 push / 未部署**。本文件记录 M2 认证候选分支与
STEP_1 生产热修的拓扑事实、必须的合并顺序与验证命令。任何"按分支树整体替换"的
部署方式都会回退 STEP_1（P0）。

## 1. 拓扑事实（2026-12-10 核对，PROD_VERIFIED）

| 对象 | 分支 / commit | 说明 |
|---|---|---|
| 生产运行代码 | `cnnc-prod-runtime`，HEAD `49bcd0d36f23b6e73223cf78a5d525baf2f1b660` | 实际运行 = HEAD + 43 modified / 12 untracked |
| 生产热修固化提交 | `380ec48f5319ab35dda3fb7e6a2882b74c5e02a8`（`prod/baseline-step1-20261209`） | **父提交 = 49bcd0d**；把生产工作树 30 文件（+4,665/−118）固化成一次提交 |
| M2 new-portal 认证（分支尖） | `fix/cnnc-new-portal-auth-20261207` = `49bcd0d` | 与生产 **HEAD** 同点，**不含** 380ec48 |
| M2 认证加固（交付候选） | `fix/cnnc-new-portal-auth-hardening-20261207` = `2e18dd9c…` | 是 49bcd0d 的后代，**不是** 380ec48 的后代 |
| v11 认证线 | `feat/cnnc-auth-v11-20261207` = `2706fb9` | 不是生产后代；**禁止**直接合并 |

结论：**M2 是"生产 HEAD 的后代"，但是"已部署热修提交 380ec48 的旁支 sibling"。**
`git merge-base 380ec48 fix/cnnc-new-portal-auth-hardening-20261207` = `49bcd0d`。

## 2. 为什么"M2 分支缺 STEP_1 热修"（部署即回退）

`git diff 380ec48..2e18dd9 -- 4 个 STEP_1 关键文件` = **+75 / −602**：

| 文件 | B1 `380ec48`（已部署） | M2 `2e18dd9` | 后果 |
|---|---|---|---|
| `app/services/incremental_audit_runtime.py` | `2cece847…` | `b7abc9d0…` | 丢 10 万页策略接线 |
| `app/workflows/incremental_price_audit.py` | `4369d91b…` | `35116023…`（= 生产 HEAD） | 丢 410 行热修 |
| `app/workflows/incremental_price_audit_finalize.py` | `85673664…` | `31630c2c…`（= 生产 HEAD） | 丢 130 行热修 |
| `app/services/cnnc_saas_snapshot_adapter.py` | `9e2af7ab…` | `cec20e76…` | 三方分叉（M2 只有 `audit_trigger`） |

- M2 的两个分支对 `saas_page_size|MAX_SAAS_PAGE_SIZE` **零命中**（仅在 adapter 里保留
  `SnapshotFetchPolicy` 类/构造器）；`build_default_dependencies` 只传 `audit_trigger=`，
  不传 `policy=` → 适配器回落 `SnapshotFetchPolicy()` = `page_size=200`。
- 部署 M2 现状会恢复 2026-12-04 故障类别（7×`SnapshotConsistencyDrift`、
  10×`RuntimeConfigurationError`），并丢失 `attributes_binary_v1` 整套策略
  （属性准入、model identity pin、marker 校验、`invalidate_stage_work`、late-callback 拒绝、
  model_max_attempts=1）。

## 3. 唯一允许的合并顺序

1. **先把已部署工作树固化成提交**（已存在 `380ec48`；以后的新热修也必须先提交，
   且**不得** `git clean` / 重新 clone，hotfix 依赖的文件必须随提交进入 Git）。
2. **在固化提交之上 3-way merge M2 加固分支**：
   `git merge 2e18dd9`（在 `fix/phase1-audit-findings-20261210` 之后的 release 分支上执行）。
3. **冲突只允许并集解决，禁止 theirs 整文件覆盖**：
   - `app/services/incremental_audit_runtime.py::build_default_dependencies`：
     同时保留 `policy=SnapshotFetchPolicy(saas_page_size=MAX_SAAS_PAGE_SIZE,
     customer_page_size=MAX_CUSTOMER_PAGE_SIZE)` **和** `audit_trigger="incremental-runtime"`。
   - `tests/test_incremental_audit_runtime.py`：spy 同时接受 `policy` 与 `audit_trigger`
     （`cnnc_provider=None, policy, **_kwargs`）。
   - `incremental_price_audit.py` / `..._finalize.py`：**必须保留 B1 版本**（B1 有热修，M2 无改动）。
4. 两处 conflict 之外均为 textual auto-merge；合并后必须跑第 4 节验证。
5. 部署只能发生在业务日之间；同一业务日的 `state.sqlite3` 不得混用两个代码 revision
   （新版本写入的 `_matching_*`/`_customer_attributes_key` 键会被旧版 `StrictModel(extra="forbid")`
   拒绝，回滚必须换库或清空当日 stage）。
6. 部署后运行一次 `python scripts/cnnc_auth_refresh.py --refresh-curl`（`trigger=manual` 或
   任意成功 trigger）清除 prewarm 认证闩锁；本仓已改为：凡 token 恢复成功（含 rc=4 部分
   success）都 resume。

## 4. 验证命令（离线；不得触网/不得写生产 runtime）

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'; $env:PYTHONIOENCODING='utf-8'
$env:TEMP='E:\_zcode_tmp'; $env:TMP='E:\_zcode_tmp'
Set-Location E:\.A中核运维\cnnc-phase1-fixes-20261210

# 1) 符号与接线
git grep -n "MAX_SAAS_PAGE_SIZE\|saas_page_size" -- app/services app/workflows
git grep -n "audit_trigger" -- app/services/cnnc_saas_snapshot_adapter.py app/services/incremental_audit_runtime.py
python -B -c "import app.workflows.incremental_price_audit, app.workflows.incremental_price_audit_finalize, app.services.incremental_audit_runtime"
python -B -c "from app.services.cnnc_saas_snapshot_adapter import MAX_SAAS_PAGE_SIZE; print(MAX_SAAS_PAGE_SIZE)"

# 2) 交叉契约测试（本仓已新增）
python -B -m pytest tests/test_m2_step1_cross_contract.py -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-m2

# 3) STEP_1 热修回归 + M2 认证回归
python -B -m pytest tests/test_customer_prewarm_step1_isolation.py tests/test_incremental_audit_runtime.py `
  tests/test_cnnc_saas_snapshot_adapter.py tests/test_same_product_audit_fixes.py `
  tests/test_same_product_binary_policy.py tests/test_same_product_file_entry.py `
  tests/test_same_product_release.py tests/test_cnnc_auth_recover.py `
  tests/test_cnnc_curl_refresh.py tests/test_customer_prewarm_auth_pause.py `
  -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-m2

# 4) 合并后禁止的形态
git grep -n "except Exception:" -- app/services/incremental_audit_runtime.py   # preflight 不得再吞结果
```

## 5. 回滚

- 合并前必须保留 `380ec48` 作为可回滚 SHA。回滚方式 = **部署上一 release / 备份代码目录，或在新分支上
  `git revert <merge-or-fix-commit>`**；**禁止** `git reset --hard`、`git clean -xfd` 或破坏性 stash（AGENTS §8）。
- 不得在业务日进行中回滚到"不含 attributes_binary_v1 的 M2 树"（数据不兼容，见 §3.5）。
- 本文件不授权任何 merge/push/deploy 动作；执行前需用户/维护窗口批准。
