# TESTING.md - 验证指南
> 增量 tick、SQLite checkpoint、finalize/materializer 与历史 identity 回归命令见 [第一步增量调度手册](docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md)。
> 自动化测试与生产验收分开。测试不能调用真实 `/add`、审批、推送、SQL 或本地爬虫；只有用户明确要求执行某一步时，才按对应 runbook 做生产验收。

## 1. 环境
- Python 3.11+；当前机器使用 Python 3.14（`E:\Python314\python.exe -B`）。
- 安装：`python -m pip install -r requirements.txt`（FastAPI、Pydantic、PyYAML、pytest、httpx、openpyxl、PyMySQL、psutil）。
- 敏感输入位于被忽略的 `data/*.curl`、`data/*.env`、`data/*.json` 或当前进程环境变量；不得打印其值。
- **PowerShell 7 (`pwsh`) 必须有**：`.ps1` 调度/注册用例按 PowerShell 7 语义编写（UTF-8 无 BOM 脚本、`pwsh -File`）。本机若无系统安装，可用 E 盘便携版（如 `E:\_zcode_tmp\pwsh7`）并加入 PATH；用 Windows PowerShell 5.1 冒充会因 ANSI 解析/执行策略产生假失败。
- 统一环境（禁止写 C 盘、禁止 .pyc 落生产树）：
```powershell
$env:PYTHONDONTWRITEBYTECODE='1'; $env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'
$env:TEMP='E:\_zcode_tmp'; $env:TMP='E:\_zcode_tmp'
$env:PATH='E:\_zcode_tmp\pwsh7;'+$env:PATH   # 真实 PowerShell 7；无则先安装/解压便携版
$env:PSExecutionPolicyPreference='Bypass'    # 仅当本机策略阻止 E 盘未签名脚本时
```
运行：`E:\Python314\python.exe -B -m pytest <files> -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-<name>`

## 2. 自动化测试
### 收集和全量
```powershell
python -m pytest --collect-only -q
python -m pytest tests -q
```
TESTING.md 不长期写死任何测试总数或通过数；以 `--collect-only` 与实际执行实时输出为准，带日期的实测数量/结果只记录在 `docs/audits/` 的交付报告中。`StarletteDeprecationWarning` 与本机 requests 依赖兼容警告不等于测试失败。

### 按改动范围（关键回归）
```powershell
# 快照一致性/恢复（重放、跨页重叠、合法重复、漂移重试上限、双侧时间戳、freeze 内容哈希）
python -m pytest tests\test_step1_snapshot_hardening.py tests\test_cnnc_saas_snapshot_adapter.py tests\test_snapshot_consistency_drift.py -q
# 模型调度门禁（代码硬上限 256、Provider 配额 min 收敛、迟到成功可重试、429 持久熔断、预算预留、worker deadline、skip 后继状态；含启动日志真实 bound）
python -m pytest tests\test_model_scheduler_gate.py tests\test_model_parallel_batches.py tests\test_title_match_model_retry.py tests\test_issue55_model_concurrency.py -q
# 跨入口/预算/恢复
python -m pytest tests\test_incremental_audit_runtime.py tests\test_incremental_price_audit.py tests\test_incremental_audit_recovery.py -q
# COMPLETE 完整性状态机（四计数、CWX 例外、BLOCKED、ALREADY/legacy/recovering、Dashboard 投影）
python -m pytest tests\test_completion_state_machine.py tests\test_missing_price_exception.py tests\test_incremental_price_audit_finalize.py tests\test_incremental_price_audit_force_finalize.py -q
# 价格合理性与包装单位（异常价→人工复核、1:12 归一、宝克 PC1888 硬规则、叙述列一致）
python -m pytest tests\test_price_anomaly_review.py tests\test_packaging_unit_compare.py tests\test_customer_price_semantics.py tests\test_title_match_hard_rules.py tests\test_work_01_saas_approval_json_audit.py -q
# 爬虫生命周期/结果恢复 + 招商局身份证据（COMPLETED+NULL 禁止、终态 sweep、6 列证据迁移）
python -m pytest tests\test_harvest_result_recovery.py tests\test_zhaoshang_identity_persistence.py tests\test_harvest_only.py tests\test_partial_exact_harvest.py -q
# Issue #55 第二轮（batch harvest 只读 ≤3 路 / MODEL 持久化与错误分类 / F2 认证传播 / F3 收口门禁 / F4 fail-closed 计数）
python -m pytest tests\test_issue55_harvest_read_concurrency.py tests\test_issue55_model_persistence.py tests\test_issue55_completion_counts.py tests\test_issue55_finalize_readiness.py tests\test_issue55_detail_auth_propagation.py tests\capacity\test_persistence_profile_contract.py -q
# 认证×STEP_1（preflight 消费、cURL 业务状态、prewarm 暂停闩锁、认证中断不烧 attempt、M2 合并顺序契约）
python -m pytest tests\test_customer_prewarm_step1_isolation.py tests\test_auth_outage_attempts.py tests\test_customer_prewarm_auth_pause.py tests\test_m2_step1_cross_contract.py tests\test_auth_manager.py tests\test_cnnc_auth_recover.py -q
# 2026-12-13 最终恢复轮（启动日志真实 bound / transient auth status 不误报人工重登 / 跨日 pause re-arm /
# DETAIL 生产 seam：ensure_valid 单次重试、失败即停、第二次仍被拒有界停止）
python -m pytest tests\test_issue55_model_concurrency.py tests\test_auth_outage_attempts.py tests\test_customer_prewarm_auth_pause.py tests\test_issue55_detail_auth_propagation.py -q
# 2026-12-14/15/16 认证异常恢复（第三轮 AUTH-01..11 + 第四轮 AUD-01..08）
# 集合清单（名称互斥，不可混称；以下 PowerShell 代码块可整体执行）：
#   文件清单以下方 PowerShell 数组为准：O12=任务书旧 12 文件；O8=O12 中被 22 文件命令包含的 8 文件；
#   R2=第 2 轮 1 文件；R3=第 3 轮 9 文件；R4=第 4 轮 7 文件；X4=22 文件命令独有的 4 文件；I5=集成 5 文件。
# 集合关系：13 文件任务书集合=O12+R2；22 文件命令=O8+X4+R2+R3；26 文件并集=O12+X4+R2+R3=13∪22；
#   13∩22=O8+R2（9 文件）；22 是 26 并集的子集；R4 与 13/22/26 均无文件交集；I5 与 26 仅交于
#   test_customer_prewarm_step1_isolation.py。禁止把不同集合称为同一范围，禁止把各集合通过数相加。
$o12 = @(
  'tests\test_auth_outage_attempts.py', 'tests\test_cnnc_auth_provider_autorenew.py',
  'tests\test_cnnc_auth_write_amplification.py', 'tests\test_cnnc_auth_recover.py',
  'tests\test_cnnc_new_portal_auth.py', 'tests\test_issue55_detail_auth_propagation.py',
  'tests\test_cnnc_curl_refresh.py', 'tests\test_cnnc_daily_curl_guard.py',
  'tests\test_customer_prewarm_step1_isolation.py', 'tests\test_customer_prewarm_auth_pause.py',
  'tests\test_m2_step1_cross_contract.py', 'tests\test_auth_manager.py')
$o8 = $o12 | Where-Object { $_ -notin @('tests\test_cnnc_curl_refresh.py',
  'tests\test_cnnc_daily_curl_guard.py', 'tests\test_customer_prewarm_step1_isolation.py',
  'tests\test_m2_step1_cross_contract.py') }
$r2 = @('tests\test_cnnc_auth_transient_recovery.py')
$r3 = @(
  'tests\test_cnnc_auth_harvest_exit_recovery.py', 'tests\test_cnnc_auth_state_integrity.py',
  'tests\test_cnnc_auth_detail_refund.py', 'tests\test_cnnc_auth_cooldown_recovery.py',
  'tests\test_cnnc_auth_preflight_status.py', 'tests\test_cnnc_auth_status_consistency.py',
  'tests\test_cnnc_auth_at_format_validation.py', 'tests\test_cnnc_auth_diagnostics.py',
  'tests\test_customer_prewarm_auth_recovery.py')
$r4 = @(
  'tests\test_cnnc_auth_concurrent_recovery.py', 'tests\test_customer_prewarm_auth_autoresume.py',
  'tests\test_cnnc_auth_manual_status_consistency.py', 'tests\test_cnnc_auth_persisted_format_guard.py',
  'tests\test_customer_prewarm_auth_fail_closed.py', 'tests\test_cnnc_auth_exception_boundary.py',
  'tests\test_cnnc_auth_verify_template_errors.py')
$x4 = @(
  'tests\test_cnnc_auth_browser_harvest.py', 'tests\test_cnnc_auth_browser_login_autofill.py',
  'tests\test_cnnc_auth_browser_tmp_root.py', 'tests\test_customer_prewarm_scan_cli.py')
$i5 = @(
  'tests\test_closeout_transient_recovery.py', 'tests\test_incremental_audit_runtime.py',
  'tests\test_customer_prewarm_customer_recovery.py', 'tests\test_customer_prewarm_step1_isolation.py',
  'tests\test_dashboard_api.py')
# 13 文件任务书集合（历史口径；不是当前 22/29 文件集合）
python -m pytest @($o12 + $r2) -q
# 22 文件命令（第三轮 TESTING 认证集合）
python -m pytest @($o8 + $x4 + $r2 + $r3) -q
# 26 文件历史并集（= 13 文件集合 ∪ 22 文件命令）
python -m pytest @($o12 + $x4 + $r2 + $r3) -q
# 第四轮定向回归 R4
python -m pytest @($r4) -q
# 当前认证全量 = 22 文件命令 + R4（29 文件）
python -m pytest @($o8 + $x4 + $r2 + $r3 + $r4) -q
# 受影响 DETAIL / Prewarm / Dashboard 集成 I5（与认证集合仅交于 step1_isolation）
python -m pytest @($i5) -q
# 备份验证器 fail-closed 负向套件（额外/缺失/哈希/不可读/空清单/DB failed/伪 SQLite/恢复副本不一致）
python -m pytest tests\test_backup_verifier.py -q
# 配置显式降级/校验
python -m pytest tests\test_config_validation.py tests\test_same_product_binary_policy.py -q
# 文档预算/结构
python -m pytest tests\test_context_documents.py -q
```
第三轮/第四轮各缺陷对应的新增测试、命令、带日期实测结果与退出码见
`docs/audits/CNNC_AUTH_TRANSIENT_RECOVERY_ROUND4_20261216.md`（第三轮见
`docs/audits/CNNC_AUTH_TRANSIENT_RECOVERY_ROUND3_20261215.md`）。不要把
`pytest --collect-only` 描述为测试通过，也不要把不同集合的通过数量简单相加。
新测试文件不得命名为含 `token` 的名称（`.gitignore` 会忽略）。
### 增量价格审计（固定本地预爬二阶段契约）
必须用真实临时 Store/Cache 和 fake clock 验证：首次 ready 前的缓存同步/缺脚本维护不饿死后续 zdet；待采执行和结算先于未 claim 维护；无待采、慢 lookup 时仍按边界保留维护余量；维护只读重检前后及逐文档引用读取/attach 均保留 10 秒余量；精确 key/identity 已同步引用不重复写；错 mall/URL 或冲突 identity 不误跳过；过时 cache/identity 或已恢复 capability 不回写旧证据，保护既有 RISK_STOP/FAILED/CLAIMED job；当日优先和 ID 顺序、两次 exact 预检、风险和未知提交阻断同时通过；canary 不扩散维护范围；不得增加总预算、重试或并发。零价和身份不一致不得成为完整缓存或导入数据；不改变注册商城、自动接管域名、风险不重试和生产锁契约。离线通过、发布、真实采集分别报告。
统一本地兜底回归额外包含 `test_local_crawler_capability.py`、`test_customer_prewarm_local*.py`、`test_customer_prewarm_store.py`，必须连同 `test_incremental_local_fallback.py`、`test_incremental_audit_runtime.py`、`test_incremental_price_audit_finalize.py`、`test_harvest_only.py`、`test_customer_prewarm_dispatch.py`、`test_customer_prewarm_lifecycle.py`、`test_staples_prewarm.py`、`test_dashboard_projection.py`、`test_prewarm_dashboard_projection.py` 一起运行。新增 RED→GREEN 覆盖过期 claim 恢复、临时错误退避和次数上限、风险不重试、总预算与单批 child、claim 后第二次远端预检，以及 Staples 失败后 generic 仍执行。数据完整性专项还需验证 XLSX 解析保留真实 SKU/标题、完整 `CONFIRMED` 缓存、placeholder/缺字段拒绝，以及 fake executor 经 SharedCrawlCache 到 `apply_cached_customer_results()` 的 STEP3 离线 E2E。
### Scheduler / 重叠 / 回收
```powershell
python -m pytest tests\test_incremental_audit_operations.py -k "scheduler or scheduled" -q
python -m pytest tests\test_scheduler_frequency_simulation.py tests\test_harvest_only.py tests\test_incremental_tick_harvest_conflict.py -q
python -m pytest tests\test_remote_running_recovery.py tests\test_partial_exact_harvest.py -q
python -m pytest tests\test_daily_audit_store.py tests\test_incremental_audit_runtime.py tests\test_incremental_audit_operations.py -k "process_lock or writer_lock or lock_conflict or lock_status or active_writer or materialization_remains" -q
```
Scheduler 回归覆盖：白天 15 分钟、17:00-17:57 每 3 分钟完整 tick、18:00-20:00 每 5 分钟 closeout、20:35 safety closeout；snapshot 180 秒有限重试、公平/post harvest、freeze gate、writer lock、只读 status；simulation 另证四 trigger 时间线 + IgnoreNew 重叠丢弃/不堆积/单 writer；runtime 测试还覆盖 Windows Junction 别名不解析到其他 worktree、`daily_status.json` 原子替换短暂 `PermissionError` 有界重试且耗尽不反转已完成业务命令、BATCH_STATE 兼容文件被占用时不反转已 checkpoint 命令、不可变 `batch_state_snapshots/` 持续生成且 newest 可解析。相关套件同时覆盖固定 8 站 remote 终态转 local、按站预检及 partial settle、exit 2/3、启动前 live tick 预算与未启动 claim 退还尝试次数，以及最终物化 intent、FINALIZED/manifest/最终 metrics 同事务回滚和幂等、晚到采集重试、prewarm 不漂移；文件与 DB 不具备跨系统 ACID。
### Dashboard / 投影
`tests\test_dashboard_projection.py`（投影/分级/日历/scheduler 降级/fingerprint/完整性状态分色）+ `tests\test_dashboard_api.py`（GET-only、400/503、ETag/304、自启脚本 `-Apply` 门控）：
```powershell
python -m pytest tests\test_dashboard_projection.py tests\test_remote_diagnostics.py tests\test_dashboard_api.py tests\test_dashboard_action_runner.py tests\test_dashboard_actions_api.py tests\test_manual_reexport.py tests\test_manual_rebuild.py tests\test_live_proof_fallback.py tests\test_incremental_price_audit_force_finalize.py tests\test_incremental_audit_status.py -q --basetemp=E:\_zcode_tmp\bt-dash
node tests\js\run_dashboard_js_tests.js
```
受控操作台均用 fake runner/tmp SQLite，不触网、不碰生产 runtime；投影/JS 覆盖 MANUAL priority 具体原因、SUBMIT_UNKNOWN 原始诊断、最近 reconcile、`1/4`、历史诊断不可恢复诚实文案，以及 Token/Cookie/Authorization/JWT/Windows 与 Unix 私有路径脱敏（含 X-API-Key、Proxy-Authorization、多值 Cookie/Set-Cookie、Basic Authorization、escaped quoted secret），并验证 SUBMIT_UNKNOWN durable 写边界不落原始值。`test_live_proof_fallback.py` 覆盖历史 collapsed MANUAL 仅在 exact durable `PRIORITY_UNCONFIRMED(reason=PriorityScopeSafetyError,retryable=false)` + live `REMOTE_TERMINAL` 六计数严格满足时才允许 re-export existing task；计数缺失/规模不一致/任一失败、ACTIVE/UNKNOWN/身份冲突、可重试或其他非重试型 reason 保持 fail-closed；同时覆盖 exact customer-prewarm producer group 切 `prewarm_payload`、缺 link/错 producer/额外 candidate 继续 frozen-snapshot fail-closed；re-export 绝不 create/prioritize/stop。
`tests\test_saas_flow_diagnostic.py`（SaaS 链路诊断：SQL registry 只读、降级/缓存/限流、分支分类、跨天未收口口径、18:00 前增长分叉、summary 隔离；分支与分类用例全部走 fake connection 或 tmp SQLite）。**注意**：两个“未配置”用例（`test_unconfigured_env_returns_unconfigured_payload_without_db_calls`、`test_saas_flow_endpoint_unconfigured_returns_200_degraded`）依赖本机既无 `data/CNNC_DIAG_DB.env`、又无该业务日 `state.sqlite3`；装有生产只读配置的机器上这 2 个已知失败为准，不要为过测试改它们。
`tests\test_production_identity.py`（fake runner + tmp git 迷你仓库，不碰生产 git/调度器/网络）：
```powershell
python -m pytest tests\test_production_identity.py -q --basetemp=E:\_zcode_tmp\bt-prodidentity
```
### 客户预爬看板 / 跨日生命周期
```powershell
python -m pytest tests\test_prewarm_dashboard_projection.py tests\test_prewarm_manual_recrawl.py tests\test_customer_prewarm_dispatch_exact.py tests\test_customer_prewarm_cross_day_reconcile.py tests\test_customer_prewarm_lifecycle.py tests\test_prewarm_priority_recovery_contract.py tests\test_prewarm_cross_day_lifecycle.py tests\test_prewarm_cross_day_production_shape.py tests\test_prewarm_dashboard_api.py tests\test_prewarm_page_smoke.py tests\test_prewarm_round2_infra.py -q
```
覆盖：身份恢复、跨轮 priority、pre-remote linkage guard、Batch 已 claim 但无 identity 的手工/调度恢复、MANUAL 阻断 A3、真实 recovered job harvest→SUCCESS→shared cache→CACHE_HIT、(owning_day,job_id) 去重、两个 durable fairness cursor、dispatch 超时后 lifecycle 独立保底窗口、日锁 LOCK_BUSY 时历史 reconcile/harvest 仍运行（SKIPPED_ALREADY_RUNNING 不双跑）、错绑防护、manual/同步错误报告、四库 plan-only 零写；A3 扫描互斥和候选重检、多候选原子重绑与 prior crawl 恢复、退役后中断恢复、POST 前 marker 和跨日不确定提交人工阻断、预算/NOT_ATTEMPTED 跨日重试、max-jobs 硬限额、无关联当天 SUBMIT_UNKNOWN 不触发远程读写。fixture 原则：只用 `tmp_path` 临时 SQLite/`daily_status.json` 或 monkeypatch 替身，不碰生产 `runtime\incremental_price_audit`；不注册真实计划任务，自启用例只读文本、从不执行 `-Apply`。历史 fixture 缺失时相关用例会 skip；不得用生产接口补齐它。
### 编译检查
```powershell
python -m py_compile scripts\audit_saas_excel_file.py scripts\export_current_monitor_status.py scripts\process_monitor_no_push_zhaoshang.py scripts\reject_saas_audit_excel.py scripts\approve_saas_audit_excel.py scripts\push_saas_commodity_price.py scripts\auth_manager.py scripts\curl_utils.py
```
只有修改外部招商局项目时才编译其脚本；不要为了查看帮助而创建真实任务。
### 10,000 条容量实验室（离线，不碰生产；Issue #55 第二轮含只读并发/全天真并发改动）
```powershell
python tools\capacity_lab\run_capacity.py --rows 1000 6000 10000 12000 --profile conservative --out E:\_zcode_tmp\cap-run
python tools\capacity_lab\run_capacity.py --profile ceiling-256 --rows 10000 --no-scenarios --out E:\_zcode_tmp\cap-256
python -m pytest tests\capacity -q
python -m pytest tests\test_issue55_model_persistence.py tests\test_issue55_model_concurrency.py tests\test_issue55_model_cross_process.py tests\test_issue55_quota_authority.py tests\test_issue55_audit_spill.py tests\capacity\test_persistence_profile_contract.py -q
```
模型并发口径（Issue #55 起）：**代码硬上限 256**；启动 resolver 解析 `min(TITLE_MATCH_MODEL_MAX_CONCURRENCY, TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY, 256)` 并打印 `model_config_effective`（含 `provider_quota` / `provider_quota_source`）；`TITLE_MATCH_MODEL_MAX_CONCURRENCY` 超过 256 启动即失败，`TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` 超过 256 时按 256 上限解析（只降不升，绝不扩大），非法/非正值的 Provider 配额是启动错误。Provider 配额可来自进程环境或 `data/model.env`（tick/closeout/`audit_saas_excel_file.py` 会加载并导出；`audit_saas_json_file.py`/Dashboard 未加载时采用共享权威文档）。注意增量 tick 是两段解析：生产 `attributes_binary_v1` 会在 MODEL 阶段前由 `_config_for_policy` 采用批次策略的 `max_concurrency`（`config/same_product_match.json` 当前 256）。2026-12-13 起启动日志 `effective_concurrency` 报告策略覆盖后的真实 bound，`tuning_concurrency` 才是覆盖前的 seed，`policy_max_concurrency`/`concurrency_notes` 标明是否存在覆盖或配置漂移（详见 `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md`）。旧文档中的 C=12 是 `ca1f8f7` 整改提交自造的钳制，已作废，只能作为历史敏感性保留。容量实验的 `L/C` 聚合吞吐是投影、不是真实并行测量；真实线程/真实 loopback socket 的并发与错误分类见 `tools\capacity_lab\real_concurrency.py` 与 `tools\capacity_lab\persistence_profile.py`。六个外部边界（SaaS 快照/客户快照/DETAIL/建任务/远端回收/模型）+ 18 项故障注入；模拟模型只证明逻辑，不证明真实 Provider 吞吐。结果与判定见 `docs\runbooks\CAPACITY_10K.md`；`CNNC_10K_CAPACITY_VERDICT` 只能由实测/离线证据决定，禁止伪造 READY。
跨进程并发口径（Issue #55 最终收口轮）：进程内 `ModelExecutionGate` 仍是每个进程自己的上限；所有入口的 admission 另外在**一个权威协调根**下的 `<coordination root>/_model_gate/<provider-scope>/` 通过既有 `ProcessLock` 申请**跨进程共享槽位**。协调根优先级：`CNNC_MODEL_GATE_ROOT` > `CNNC_MODEL_RUNTIME_ROOT` > scope run dir 的部署根（business date 取父目录）> 项目 runtime；业务日期不产生独立池；env root 与 scoped root 冲突时 `ModelGateConfigurationError` fail closed。Provider scope = 规范化 base URL + model + 可选非秘密 `CNNC_MODEL_PROVIDER_ACCOUNT_LABEL`，不同 Provider 不共用槽位。每个 scope 只有一个 `provider_quota.json`（原子创建、不含秘密）：第一个显式配额的进程在控制锁内初始化；后续进程显式值必须一致，未显式设置则采用共享值；不一致 fail closed `ProviderQuotaMismatch`，不会自动扩大。配额变更规则：停止该 scope 的模型入口 → 无在途槽位 → `set_provider_quota()`（marker 两阶段探测，`generation + 1`）；仍用旧值的进程下一次 admission fail closed，需用新值重启。进程崩溃由 OS 释放槽位/控制锁；崩溃遗留的 updating marker 由下一个控制锁持有者清理。审计 `model_call_audit.jsonl` 正常路径仍是 `<audit>.lock` 跨进程串行、只 `flush`；**锁等待上限 0.5 s**（不让审计锁把模型业务拖住十几秒），超时或不可用时不再写共享 JSONL，改为 `<audit>.spill/spill_<pid>_<token>_<ns>.jsonl`（每行完整 JSON，带 `audit_spill`/`audit_spill_reason`，stderr 打印 `model_gate_audit_spill`），锁恢复后由下一次成功追加、`model_scope` 退出时的 0.5 s best-effort recovery 或 `recover_spilled_audit(audit_path)`（运维默认等锁 10 s）合并；进程退出/被杀后 spill 保留。真实多进程断言见 `tests\test_issue55_model_cross_process.py`、`tests\test_issue55_quota_authority.py`、`tests\test_issue55_audit_spill.py`。
### 备份验证器
```powershell
python -m pytest tests\test_backup_verifier.py -q
python tools\backup_verify\verify_backup.py --backup-root D:\CNNC_PROD_BACKUP\cnnc-prod-runtime\20261209T125323Z --evidence-dir E:\_zcode_tmp\bk-evidence --json
```
任何 manifest/额外文件/哈希/DB failed/命令失败/权限不足/空清单/恢复副本不一致都必须 FAIL；禁止手工汇总覆盖。详见 `docs\runbooks\BACKUP_VERIFICATION.md`。

## 3. 文档与交接验证
只改文档时至少运行：
```powershell
python -m pytest tests\test_context_documents.py -q
git diff --check
```
并做密钥模式扫描（不得打印命中值，只报文件/行）：
```powershell
$secretPatterns = @(
  ('x-access-token=' + 'eyJ'), ('auth-token=' + 'eyJ'), ('Bearer ' + 'eyJ'),
  ('sk-' + '[A-Za-z0-9]{20,}'), ('password' + '\s*=\s*[^<]')
)
Select-String -Path AGENTS.md,CURRENT_STATE.md,TESTING.md,README.md,docs\runbooks\*.md -Pattern $secretPatterns
Get-ChildItem runtime -Recurse -Filter BATCH_STATE.md -ErrorAction SilentlyContinue | Select-String -Pattern $secretPatterns
```
验收：AGENTS.md 仍是短总规则；CURRENT_STATE.md 只描述并行发现和交接协议；每个活跃批次只更新自身运行目录 `BATCH_STATE.md`；其他批次状态不构成当前批次启动门；三个 runbook 的输入、授权门、暂停条件和输出与当前代码一致；README 只承担项目概览；没有真实密钥/Cookie/Token/账号/密码/连接串。

## 4. 第一步验收（权威流程：`docs/runbooks/STEP_1_PRICE_AUDIT.md`）
### 运行前
- 本轮批次目录新目录，`BATCH_STATE.md` 为 `ACTIVE / STEP_1`；其他批次状态不影响本轮。
- 五份 cURL 均由 `scripts/curl_utils.py` 本地解析；没有通过 `/add` 探测认证。
- `data/auth_state.json` 不存在时由 `scripts/auth_manager.py` 一次性从 cURL 初始化 SaaS/招商局两组 Token；存在后不再从 cURL 读取运行时 Token。
- refresh 同时返回并原子保存新的 accessToken、refreshToken；日志不含完整 Token。招商局 `/add` 只在调用前刷新，任何异常都不自动重试创建。
- SaaS 与中核快照都满足 `实际行数 == count`，并已保存 `fetch_summary.json`；快照 evidence 必须带双侧观测时间与内容哈希，`snapshot_observation_provable=false` 时禁止 freeze/发布（无法证明完整性 → fail-closed）。
- 模型固定现有 Seed mini，每次 HTTP 一对标题；代码硬上限 256，有效并发 = `min(配置, Provider 配额, 256)`（超硬上限/非整数/≤0 的显式配置启动即失败并打印 `model_config_effective`；Provider 配额只降不升），历史批大小变量不放大单请求。
- 已通过既有受控加载器从 `data/ZHAOSHANG_DB.env` 向当前进程加载完整 `ZHAOSHANG_DB_*`，日志不显示值。
- 初始命令没有 `--enable-crawler` 或 `--auto-stbchina-fallback`，除非用户明确授权。
### 结果
- 最终 Excel 有 `summary`、`record_results`，记录数等于 SaaS 快照总数。
- detail 状态区分成功、单参考价、无参考价、请求失败；认证中断（`CnncAuthUnavailable`）按 auth-paused 处理，不烧 DETAIL attempt、不判终态。
- 同款只有“同款 / 非同款”；HTTP/超时/解析/第三标签是技术失败，不伪装成业务答案。包装规格（如 12支/盒、销售单位=盒）是必须核验的身份维度：商城标题未表达且客户侧有多件包装要求时，模型 SAME 必须被 `evaluate_binary_contract_guard` 否决；单件/基本单位（1片/片、单位换算系数 1:1）不构成包装要求。
- 发布门禁使用实际二分类 adapter 重新请求 Seed：固定 308 行（缺标题仍计失败）至少 293 行同款，14 条独立护栏的标签及必要包装提醒全通过；目标 query 或 SKU 相同的案例须排除，原始请求/回包可回放；这是表内用户口径校准，不是未知商品准确率。
- 每个招商局任务都有 taskId/taskNumber、链接数、导出状态和提优结论；单商城模板必须有商品编码，URL 可空，仅 URL 无商品编码必须拒绝，有 URL 时商城分组以域名为准；“已提优”都有 `affected_rows>0`。
- 页面价 0 使用 `PRICE_IS_ZERO`/“价格为0”并整行高亮；商城明确 `NOT_FOUND` 按业务零价完成；认证/验证码/401/403/405/超时以及 `FAILED`/`UNKNOWN` 即使提及下架也不得转 0。
- 价格合理性：页面价与 SaaS/客户价比值 >50×、同文档分布异常、单位口径不一致时进入 `价格异常待复核`/`人工复核`，不得自动 `REJECT_BOTH`；无全局价格上限。页面价存在或变化时必须同操作重算 `价格检查/原因/证据/最终决策`。
- 任意后补价格都重新计算 `page_vs_customer_check`、`price_changed`、`over_30pct`、`final_decision`；缺价时先生成清单和授权门，未授权不启动本地脚本。
- **完整性收口**：普通 finalize 与 force-finalize 共用 `assess_completeness`；`COMPLETE` 要求冻结快照四计数全 0（`remote_incomplete`、`unresolved_remote_tasks`、`unaccounted_input_rows`、`missing_price_rows`）；缺价只有逐条 `record_id + approved_by/at + frozen_snapshot_id + SHA-256` 的业务例外才可 `COMPLETE_WITH_EXCEPTIONS`；远端未完成/未决/输入丢失不可例外，必为 `BLOCKED`；`ALREADY_FINALIZED` 保留原降级状态，旧 metrics 显示 `COMPLETE_LEGACY_UNVERIFIED`（非绿）。
- 缺价清单、multi-site manifest 首次只生成 review/manifest 并锁候选数/清单/SHA-256/已审查 Git 提交，设 `WAITING_USER` 且零爬取；二次授权后独立续跑不重跑招商局；初始化/建任务/启用/提优证据异常、exit 2/3、部分/外来/重复输出都不生成 formal final。
- 驳回/通过不是第一步默认动作：驳回仅限指定最终 Excel 且 F 列黄色（`--fill-colors yellow-only --require-customer-price`）；通过固定排除 F 列红/黄色行并排除客户价空值（0 视为非空）；均需逐批 `rspCode=0000` 证据与写后目标无遗留。

## 5. 第二步验收（权威流程：`docs/runbooks/STEP_2_MONITOR_STATUS.md`）
先验证帮助不发网络请求：`python scripts\export_current_monitor_status.py --help`；生产运行只在用户要求第二步时执行。
验收：中核实际行数等于接口 `count`；SaaS 每批最多 200 个编码且每批成功；`saas_matched + saas_missing = cnnc_total`；`pushable + needs_processing + saas_missing = cnnc_total`；五个固定 Sheet 存在且全量表保留原始 `newPrice`；可推送条件严格为 `isSync=1`、`isSyncStandard=1`、`syncPriceStatus!=5`、`newPrice` 为有限正数；`syncPriceStatus=5` 优先归为价格检测校验失败；SaaS 只读分批明确返回 401 时只刷新并重试一次，第二次失败或任一分批异常时不生成“全量”输出。

## 6. 第三步验收（权威流程：`docs/runbooks/STEP_3_NO_PUSH_PROCESSING.md`）
只处理指定监控表中 `是否可推送=否`；每条否记录有 detail 状态，`>=2` 与 `0/1` 分流可按记录对账；基础三文件和待确认清单写入同一新批次目录，不覆盖输入或历史文件；招商局先顺序完成全部 add、启用和提优，再以 `--zs-wait-concurrency` 有界并发等待/导出，并发 worker 没有写操作；每商城都有精确 task_name、taskNumber、mall code 和提优证据；断点重跑复用同批次已有任务或有效导出，不重复 add/启用/提优；`BATCH_STATE.md` 在 `/add` 前已有 `ADD_INTENT`，已有 add 事件但查无任务时 fail-closed；导出使用临时 XLSX 原子替换，复用前表头有效且输入/结果行数一致；结果解析保留页面真实 `商品最小品类单元id`、标题、价格、商城标识和评论，页面 SKU 合法时写 `CONFIRMED`，不得继续把 `zhpq-*` 占位码当真实 SKU；Shared Crawl Cache 命中必须在招商局建任务之前，只有价格、标题、真实 SKU 齐全才直接复用（京东/苏宁还必须有评论证据；`1万+` 等原文可走 `comment_count_raw` 换算）；没有价格的行不填商城标题，京东/苏宁有价格但缺评论数必须显式标记并排除出可导入完整结果模板；`--skip-zhaoshang` 模式没有 add、启用、SQL 或脚本日志；`--auto-stbchina-fallback` 只处理仍缺价的 `stbchina.cn` URL 且须本批次授权；`apply_step3_local_fallback.py` 只消费完整 URL 且 `采集状态=成功`、价格为有限正数的结果；`--detail-reference-fallback` 只补同 `documentId + 完整 URL` 且价格/标题同时为空的行，来源标记 `中核detail参考回填`。

## 7. SaaS 受控价格补推与推送失败构造（权威流程：`docs/runbooks/SAAS_CONTROLLED_PUSH.md`、`SAAS_PUSH_FAILURE_LAB.md`）
ID 文件只接受 1 至 500 个不重复纯数字文档 ID；预览不得刷新认证或调用推送，并须将每个 ID 唯一映射到关系 `id`；预览锁定 `push_candidate_count` 和包含状态/关系 `id`/人工跳过动作的 `execution_plan_sha256`，执行参数、保存的 manifest 和刷新认证后的复查必须完全一致；已手工发送或结果不确定的关系 `id` 必须 `SKIP_MANUAL_ATTEMPT`；每项写请求无自动重试，任一失败停止后续项目；成功项逐条 fsync，已有事件或汇总文件时拒绝整批重跑；只有汇总 `COMPLETED` 且确认数等于候选数才能报告成功。推送失败构造只接受一个文档 ID，预览锁定监控行 `id`、有效链接清单和 SHA-256，解绑数量不一致即零写，推送前必须复查 0 条有效链接，`rspCode!=0000` 记 `PUSH_FAILED`（退出码 0），意外成功退出码 2 并转 `BLOCKED`。

## 8. 常见阻塞
| 症状 | 先检查 | 处理边界 |
|---|---|---|
| `rspCode=3333 / 请重新登录` | `data/auth_state.json` 是否完整、refresh 是否失败、代理是否已清除 | refreshToken 失效则暂停并要求人工登录；不得回退旧 cURL |
| detail 全失败 | cURL 请求体是 `documentId+fourCategoryId` 或受支持的 standard detail 形式 | 更新登录态后重跑；不用列表价冒充 |
| 模型持续失败 | 三个模型变量、固定 Seed、无代理 opener、单 target/并发硬上限 256（Provider 配额可降）、严格六字段契约 | 有界重试或暂停；不降级成同款/非同款/人工复核 |
| `/add` 失败 | 调用前 refresh 证据、payload、模板字段 | 输出完整脱敏错误并暂停；请求发出后绝不自动重试 |
| 优先级 0 行 | 精确 task_name、taskNumber、mall code、marker 窗口、payload 有效子任务数 | 轮询数量必须等于 payload 数；预查已全为 -1 只记录幂等；0 行或回读不全为 -1 都暂停，不放宽 SQL |
| 导出无价格 | 任务完成状态、export 返回、结果表头和 URL/SKUID 映射 | 生成缺价清单；未经授权不跑脚本 |
| Excel `PermissionError` | Excel/WPS 是否占用 | 关闭后重跑或使用新文件；不覆盖旧批次 |
| 403/405/验证码 | 商城登录/风控状态 | 立即停止，不规避 |

## 9. FastAPI 旧服务
仅修改旧诊断或 workflow API 时：`uvicorn app.main:app --reload --host 127.0.0.1 --port 8000`；`python -m pytest tests\test_diagnose_integration.py tests\test_workflow_api.py -q`。健康检查 `GET http://127.0.0.1:8000/health`；旧 `/diagnose` 只返回模板，不执行 SQL。

## 10. 生产就绪只读检查
`python scripts\production_readiness_check.py --json`（退出码 0=READY、1=NOT READY、2=意外错误）；只读不注册任务/不连库/不刷新认证/不发网络请求，详见 `docs/runbooks/PRODUCTION_READINESS.md`。

## 11. 2026-12-17/18 并发 / 持久化 / 聚合 / 监控 / 恢复专项
统一环境：`$env:PYTHONDONTWRITEBYTECODE='1'; $env:PYTHONUTF8='1'; $env:TEMP=$env:TMP='E:\_zcode_tmp\...'`（全部临时物写 E 盘）。

```powershell
python -B -m pytest tests/test_issue55_quota_io_reliability.py tests/test_issue55_quota_authority.py -q -p no:cacheprovider
python -B -m pytest tests/test_issue55_model_lease_transaction.py tests/test_daily_audit_store.py -q -p no:cacheprovider
python -B -m pytest tests/test_crawl_submit_aggregation.py tests/test_crawl_same_tick_submit_20261218.py tests/test_crawl_model_decoupling.py tests/capacity -q -p no:cacheprovider
python -B -m pytest tests/test_performance_monitor.py tests/test_dashboard_projection.py -q -p no:cacheprovider
node tests\js\run_dashboard_js_tests.js
python -B -m tools.capacity_lab.incremental_day --rows 10000 --mode both --keep-temp --out <E盘证据目录>
```

- QUOTA-RACE-01：真实 Windows 多进程读写/首次初始化/更新与准入竞争/强杀/损坏 JSON/持续权限拒绝用例在 `test_issue55_quota_io_reliability.py`；故障注入只验证有界重试、退避、异常分类与 cleanup 不遮盖原始错误。
- SQLite：MODEL 每批的 lease renew 合入 claim 同一事务（`claim_stage_work_batch(renew_lease_ttl=...)`）；`renew_lease` 独立调用与 fencing 语义保留。性能对照用 E 盘隔离库，不使用生产库压测。
- 招商局聚合：生产默认 `crawl_submit_same_tick_only=True`：每个 submit pass 把当前就绪成员按既有 planner 同 tick 分组≤100 并立即提交，不跨 tick 凑批；`test_crawl_submit_aggregation.py` 固定旧跨 tick 开关做可选能力回归，`test_crawl_same_tick_submit_20261218.py` 覆盖同 tick/历史 pending/孤儿恢复/预算不足原因/100–10000 规模，`test_final_blocker_recovery_20261218.py` 与 `test_monitoring_timings_20261218.py` 覆盖冻结范围阻塞、陈旧远端关闭、计时与未知值。
- 监控：`performance_monitor.py` 只读派生 `model_call_audit.jsonl`、SQLite、auth ledger、`closeout_timings.json` 与 `materialization_timings.json`；未知显示“暂无数据”，真实 0 保留 0。`test_release_rollback.py` 覆盖严格 HEAD 校验、备份防篡改、拒绝覆盖 DB 与隔离回滚演练。
- 10K 结果只能是**隔离假边界模拟**，不得写成真实生产容量验收；真实生产仅用自然流量/只读日志核对。
## 12. 2026-12-21 v1.3 六项修复（fix02）与 2026-12-22 fix03 离线返修
统一环境：`$env:PYTHONDONTWRITEBYTECODE='1'; $env:PYTHONUTF8='1'; $env:TEMP=$env:TMP='E:\CodexData\temp'`；`--basetemp` 与 `--cache-dir` 均放 E 盘，不调用真实认证/网络/业务入口。
```powershell
E:\Python314\python.exe -B -m pytest tests/test_cnnc_file_identity_gate.py tests/test_cnnc_legacy_loader_identity_p0.py tests/test_cnnc_login_coordinator.py tests/test_cnnc_auth_publish_fence.py tests/test_cnnc_login_api.py tests/test_cnnc_login_worker.py tests/test_cnnc_login_reminder.py tests/test_login_reminder_lifecycle.py tests/test_customer_growth_watch.py tests/test_closeout_handoff_e2.py tests/test_closeout_handoff_r2.py tests/test_scheduler_handoff_host_ps.py tests/test_instant_audit_export.py tests/test_instant_export_api.py tests/test_dashboard_live.py tests/test_audit_display_v2_c2.py tests/test_context_documents.py tests/test_incremental_audit_materializer.py tests/test_approve_saas_audit_excel.py tests/test_reject_saas_audit_excel.py tests/test_saas_flow_diagnostic.py::test_cache_expiry_triggers_fresh_read -q -p no:cacheprovider --basetemp ("E:\CodexData\temp\bt-cnnc-" + [guid]::NewGuid().ToString())
node tests\js\run_dashboard_js_tests.js
E:\Python314\python.exe -B scripts\benchmark_instant_export.py --rows 600 --iterations 30 --out E:\CodexDownloads\<新目录>\performance.json
```
- fix03（仅离线候选中返修，未上线）：R1 在 `test_cnnc_login_worker.py` 增测替换后/前被改、缺文件/无变化模板、版本/代际、旧备份诱饵、手工 POST 权威证据及最终发布/回滚入口外部写（move-away→link 无覆盖）；R2 新增 `test_closeout_handoff_r2.py` 并强化 e2/真实 PowerShell 宿主（20:35:45 final_attempt、20:36 后、锁探测、过期占锁/释放、迟到回执、重复、次日、DONE 失效），脚本未改；R3/R4 在 `test_dashboard_live.py`/`test_instant_audit_export.py` 增测热缓存登记/指标/文件变化与 mtime 恢复、fresh 权威读取、普通看板复用计数、DONE 失效、真实延迟 link、暂停窗口第二独立进程读者、link 后崩溃、COMMITTED 暂记/最终 CONFIRMED 越界崩溃（watchdog ABORTED+quarantine+零写读者）、watchdog 暂停窗口、同/异键并发、磁盘满、超时重试、旧版本仍可下载。性能基准只对最终版本跑一次，结果写入当轮新证据目录 `performance.json`。fix04（仅离线候选、未上线；R2/R3 冻结）：R1 手工登录恢复绑定协调锁内持久任务完整三元组/版本，provider 锁内严验文件摘要与任务，I/O 后重核任务/状态/代次/worker；R4 以独占 attempts/<attempt_id> 私有尝试与原子无覆盖 commits/<export_id>.json（schema_version=2）为唯一提交事实，移除 watchdog/delivery_tx 放行，统一判定快照/下载/最新/同键/缓存；超时在闸门内只撤销本次同 inode 提交并隔离有归属证据的私有尝试，冲突不触碰旧登记/工作簿/事务，旧无 tx 快照兼容可用、旧 tx（含 CONFIRMED）待核不可用。新增回归并入 test_cnnc_login_worker.py、test_cnnc_login_api.py、test_cnnc_login_coordinator.py、test_cnnc_auth_publish_fence.py、test_instant_audit_export.py、test_instant_export_api.py；候选与证据以本轮独立审计和最终清单为准。fix05（仅 R4 返修，R1/R2/R3 冻结）：统一读取先拒绝 revocations/<attempt_id>.json 持久撤销墓碑；超时提交先写墓碑，墓碑成功即不可下载且同键不再复用，墓碑写入失败且提交仍有效时返回与可见成品一致的成功；同键查找对已存在候选读取失败不再当作不存在，返回 EXPORT_REGISTRY_UNVERIFIABLE（503）且不新建，并用重算的 request_fingerprint 与键摘要双重绑定识别同键候选（单字段被改写/大写/损坏也不会重复生成）；返回视图分别记录 pre_register_ms、register_ms、total_server_ms，持久 record 只含提交前真实阶段。回归覆盖真实 Windows CreateFileW 占用公开提交/attempt目录、不可读 commit/record、不可撤销回滚一致成功、分阶段计时实测及原有超时/崩溃/冲突/并发/旧格式边界。
- fix02 历史：P0 共享身份/旧审批拒绝，A1/A2 登录代际与条件发布，B 单所有者原生提醒与 SHOW 回执，F1/D/F2 本地 live/客户增长/前端合并补取，E2 跨 18 点宿主交接，E1 独立即时出表，C1/C2 `formal_final_v2` 仅 F 实填；并含 writer 别名、末次机会/跨日/预算/旧租约、即时出表回读/登记故障、登录摘要、live 多页签重连/剩余 TTL 等回归。真实桌面窗口/Chrome 人工登录未做，不把离线模拟写成通过；历史自测报告仅供追溯，复验以当轮独立报告为准。
