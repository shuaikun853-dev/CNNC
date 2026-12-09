# TESTING.md - 验证指南
> 增量 tick、SQLite checkpoint、finalize/materializer 与历史 identity 回归命令见 [第一步增量调度手册](docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md)。

> 自动化测试与生产验收分开。测试不能调用真实 `/add`、审批、推送、SQL 或本地爬虫；只有用户明确要求执行某一步时，才按对应 runbook 做生产验收。

## 1. 环境
- Python 3.11+；当前机器使用 Python 3.14。
- 安装：`python -m pip install -r requirements.txt`
- 项目内主要依赖：FastAPI、Pydantic、PyYAML、pytest、httpx、openpyxl。
- 敏感输入位于被忽略的 `data/*.curl`、`data/*.env`、`data/*.json` 或当前进程环境变量；不得打印其值。
- 运行前设置：`$env:PYTHONIOENCODING='utf-8'`。

## 2. 自动化测试
### 收集和全量
```powershell
cd E:\.A中核运维\cnnc-ops-agent
$env:PYTHONIOENCODING='utf-8'
python -m pytest --collect-only -q
python -m pytest tests -q
```

不要在文档中长期写死测试总数；以收集命令实时输出为准。`StarletteDeprecationWarning` 和本机 requests 依赖兼容警告目前不等于测试失败，但应在升级依赖时单独处理。

### 按改动范围
```powershell
# 第一步审计、Excel/multi-site 安全门；人工模型逐条 fsync、真实 run_main 后续商城失败/并发技术失败仍保留成功回包，独立输入读回、去重/损坏/漂移/原子预留/写盘失败（全 fake worker/model）
python -m pytest tests\test_manual_title_checkpoint.py tests\test_model_parallel_batches.py tests\test_work_01_saas_approval_json_audit.py tests\test_category_control.py -q
# 下架/不存在 NOT_FOUND → 业务零价 → 完成；保留证据，清除陈旧远端 blocker，认证/风控/网络错误仍留空（全 fake worker/tmp SQLite）
python -m pytest tests\test_incremental_local_fallback.py tests\test_work_01_saas_approval_json_audit.py -k "not_found or unavailable" -q
# SaaS / 招商局 Token 初始化、Rotation、原子保存、并发锁和只读 401 单次重试
python -m pytest tests\test_auth_manager.py -q
# 中核法定工作日 18:00 维护：官方调休日历、未知年份 fail-closed、三份 cURL 全同步、互斥与有限预算、预览零写、fake Scheduler；生产发布/注册/自然验收另行授权。
python -m pytest tests\test_cnnc_curl_refresh_schedule.py tests\test_cnnc_curl_refresh.py tests\test_cnnc_daily_curl_guard.py tests\test_cnnc_auth_provider_autorenew.py tests\test_cnnc_auth_recover.py tests\test_cnnc_auth_write_amplification.py -q
# 安装/预览/验收见 docs/runbooks/CNNC_CURL_REFRESH_SCHEDULE.md；执行前 parser 校验新增 .ps1（含物理路径 guard），E→E/E→C junction 只做预览验证，TEMP/TMP、Python/包缓存和 pytest --basetemp 全部指向 E 盘。
# 第一步审计后受控驳回/通过（仅测试替身，不调真实写接口）
python -m pytest tests\test_reject_saas_audit_excel.py tests\test_approve_saas_audit_excel.py -q
# SaaS 文档 ID 受控价格补推与推送失败构造（仅测试替身，不调真实写接口）
python -m pytest tests\test_push_saas_commodity_price.py tests\test_saas_push_failure_lab.py -q --basetemp=.pytest_tmp_push_controlled
# 第二步状态判定和 Excel
python -m pytest tests\test_export_current_monitor_status.py -q

# 第三步授权开关、分阶段并行、恢复模式、回填和任务结果映射
python -m pytest tests\test_step3_manual_batch.py tests\test_manual_zhaoshang_batch.py tests\test_comment_count.py tests\test_apply_step3_local_fallback.py tests\test_monitor_stb_fallback.py tests\test_process_monitor_zs_result_mapping.py tests\test_step3_prewarm_cache.py tests\test_zhaoshang_task_phases.py tests\test_zhaoshang_resume_modes.py -q
# 招商局当前任务优先级保护（含 commit 期间 task_status 漂移仅观测、task-id/is_valid/weight 回读继续 fail-closed）
python -m pytest tests\test_zhaoshang_priority_boost.py tests\test_zhaoshang_resume_modes.py -q

# 招商局 batch fast path（含 STEP1/STEP3 人工入口 Batch-first、正常请求零 legacy create、unsupported URL 逐条 fallback、exact executeNumber/PK、单 schema、02/03 终态竞态仍要求全部精确有效行 `weight_type=-1`、UPDATE 不按 `task_status` 过滤且非幂等更新必须 `affected_rows == 待更新主键数`、priority/harvest 独立预算、3 SUCCESS + 2 MANUAL_REQUIRED 保留 durable CONFIRMED，缺失证据/未知提交/成功采集不得冒充提优、旧 SQLite migration、事务回滚、SQL 价格/title 语义、nbdeli-only 数字 `PCS` 等价、qstbg/lxwlmall 严格 URL 变体、mymro/ofs submitted URL code 身份、jslink→nbdeli 新建规范化、source_id scoped executeNumber→唯一 crawl_work、durable mixed harvest 和跨 tick/崩溃恢复；全 fake DB/HTTP/本地 SQLite）：`python -m pytest tests\test_manual_zhaoshang_batch.py tests\test_step1_manual_batch.py tests\test_step3_manual_batch.py tests\test_batch_zhaoshang_priority.py tests\test_batch_zhaoshang_adapter.py tests\test_batch_sql_result_adapter.py tests\test_daily_audit_store.py tests\test_incremental_price_audit.py tests\test_incremental_audit_runtime.py tests\test_legacy_zhaoshang_adapter.py tests\test_customer_prewarm_discovery.py -k "batch or priority or submit_unknown or sql_result or jslink or hybrid or manual" -q`
# 旧诊断和工作流安全边界
python -m pytest tests\test_safety_guard.py tests\test_scope_guard.py tests\test_workflow_scope_guard.py -q
python -m pytest tests\test_cnnc_auth_browser_harvest.py tests\test_cnnc_auth_browser_login_autofill.py tests\test_cnnc_auth_browser_tmp_root.py -q  # E 盘 Profile 根不可用即失败；孤儿清理须验证 owner、进程创建时间和 Chrome 引用，未知旧目录保留
python -m pytest tests\test_cnnc_auth_write_amplification.py tests\test_persistence_write_amplification.py tests\test_runtime_artifact_retention.py -q  # 自动认证退避、无变化 SQLite 零重写、扫描补收版本及 recovery 覆盖门、观察/成员复用、JSONL、临时文件生命周期

# 上下文文档体积、链接和必备规则
python -m pytest tests\test_context_documents.py -q
```
写盘专项的 canonical 认证目录、快照复用发布门禁和安全清理步骤见 [运行写放大维护手册](docs/runbooks/RUNTIME_WRITE_AMPLIFICATION.md)。快照复用默认关闭；测试显式开启，不代表生产已经启用。

### 增量价格审计
本地预爬二阶段回归须用真实临时 Store/Cache 和 fake clock 证明：首次 ready 前的 80 秒缓存同步/缺脚本维护不饿死后续 zdet，待采执行和结算先于未 claim 维护；无待采、慢 lookup 时仍按边界保留维护余量或诚实返回零维护，维护只读重检前后及逐文档引用读取/attach 均保留原 10 秒余量，精确 key/identity 已同步引用不重复写，分轮推进且保留首次 source，错 mall/URL 或冲突 identity 不误跳过。过时 cache/identity 或已恢复 capability 不回写旧证据，保护既有 RISK_STOP/FAILED/CLAIMED job。当日优先和 ID 顺序、首次 ready 前 70 秒/ready 后 90 秒收集门、60 秒执行与 10 秒结算、max-jobs、已 claim 缓存胜出、两次 exact 预检、风险和未知提交阻断同时通过；canary 不扩散维护范围。不得增加总预算、重试或并发，fake clock 不代表同步 IO 硬超时。固定爬虫升级还须验证精确 revision/路径、固定生产 Python、爬虫全套离线安全回归及实际 CLI XLSX 到 cache/STEP3 的读回；零价和身份不一致不得成为完整缓存或导入数据，不改变注册商城、自动接管域名、风险不重试和生产锁契约；离线通过、发布、真实采集分别报告。
统一本地兜底回归额外包含 `tests/test_local_crawler_capability.py`、`tests/test_customer_prewarm_local.py`、`tests/test_customer_prewarm_local_cli.py`、`tests/test_customer_prewarm_local_schedule.py`、`tests/test_customer_prewarm_store.py`；必须连同 `test_incremental_local_fallback.py`、`test_incremental_audit_runtime.py`、`test_incremental_price_audit_finalize.py`、`test_harvest_only.py`、`test_customer_prewarm_dispatch.py`、`test_customer_prewarm_lifecycle.py`、`test_staples_prewarm.py`、`test_dashboard_projection.py`、`test_prewarm_dashboard_projection.py` 一起运行。新增 RED→GREEN 覆盖过期 claim 恢复、临时错误退避和次数上限、风险不重试、总预算与单批 child、claim 后第二次远端预检，以及 Staples 失败后 generic 仍执行。数据完整性专项还需验证 XLSX 解析保留真实 SKU/标题、完整 `CONFIRMED` 缓存、placeholder/缺字段拒绝，以及 fake executor 经 SharedCrawlCache 到 `apply_cached_customer_results()` 的 STEP3 离线 E2E；Dashboard 测试验证本地预爬独立来源、KPI 与页面筛选。固定生产 Python 存在时，测试验证 zdet capability 为 ready、不会误报 `SCRIPT_MISSING`，不发真实 zdet 请求；本地预爬调度测试用 fake clock 和 registration sink 覆盖清晨、白天、晚间与午夜，验证通过 `ShouldProcess` 后才按注册时刻加 10 秒计算首个边界，单一 Daily trigger 每 5 分钟重复 23 小时 59 分钟、跨午夜可达且无双重复 trigger，并保留 `IgnoreNew` 与 5 分钟限时。默认/`-Preview` 必须零 Scheduler 写入；测试 `-Apply` 分支时用函数替身遮蔽外部 Scheduler cmdlet，不实际注册计划任务。测试前将 `TEMP`、`TMP`、`PYTHONPYCACHEPREFIX`、`PIP_CACHE_DIR`、pytest `--basetemp` 全部指向 E 盘；仅使用 fake executor/临时 SQLite，不调用真实商城或生产 DB。另需 PowerShell parser 校验两个新增 scheduled-task 脚本；人工验证只运行 `-Preview`/不带 `-Apply` 的注册预览，正式注册及 live canary 均另行授权。单条生产 canary 的离线门禁须证明 exact candidate、URL/result 漂移零执行、完整远端抢先胜出、单条上限和残缺 `CACHE_HIT` 只读计划；未通过不得 live crawler。
```powershell
# Scheduler 路由（白天 15 分钟、17:00-17:57 每 3 分钟完整 tick、18:00-20:00 每 5 分钟 closeout、20:35 一次性 safety closeout）、snapshot 180 秒有限重试、公平/post harvest、freeze gate、writer lock、只读 status；simulation 文件另证四 trigger 时间线 + IgnoreNew 重叠丢弃/不堆积/单 writer。runtime 测试还覆盖显式 runtime root 的 Windows Junction 别名不被解析到其他 worktree、`daily_status.json` 原子替换遇到短暂 `PermissionError` 时有界重试且重试耗尽不反转已完成业务命令，以及 BATCH_STATE 固定兼容文件被 Windows reader 占用时不反转已 checkpoint 的命令、不可变 `batch_state_snapshots/BATCH_STATE_*.md` 仍持续生成且 newest 可解析；固定 BATCH_STATE 未锁时继续原样刷新并保留外部招商局事件。相关套件同时覆盖固定 8 站 remote 终态转 local、按站预检及 partial settle、exit 2/3、启动前 live tick 预算与未启动 claim 退还尝试次数，以及最终物化 intent、FINALIZED/manifest/最终 metrics 同事务回滚和幂等、晚到采集重试、prewarm 不漂移；文件与 DB 不具备跨系统 ACID。
python -m pytest tests\test_incremental_audit_operations.py -k "scheduler or scheduled" -q; python -m pytest tests\test_scheduler_frequency_simulation.py -q
python -m pytest tests\test_harvest_only.py -q  # 白天 harvest-only：无 discovery/Detail/Model/submit/finalize、本地 NOOP、全量 sweep、幂等
python -m pytest tests\test_incremental_tick_harvest_conflict.py -q  # harvest 的 RemoteIntentConflict 只记录诊断，不阻断本轮 discover/快照落地（2026-11-05 事故回归；先 RED 后 GREEN）
python -m pytest tests\test_incremental_price_audit.py tests\test_incremental_audit_runtime.py -k "existing_remote_drain or drain_only" -q; python -m pytest tests\test_remote_running_recovery.py -q  # RUNNING 停滞判定/一次性精确重启/RECOVERY_EXHAUSTED 终态（全 fake adapter）
python -m pytest tests\test_daily_audit_store.py tests\test_incremental_audit_runtime.py tests\test_incremental_audit_operations.py -k "process_lock or writer_lock or lock_conflict or lock_status or active_writer or materialization_remains" -q
python -m pytest tests\test_daily_audit_store.py tests\test_cnnc_saas_snapshot_adapter.py tests\test_saas_audit_core.py tests\test_title_match_model_retry.py tests\test_title_match_calibration.py tests\test_title_match_calibrated_adapter.py tests\test_model_parallel_batches.py tests\test_incremental_price_audit.py tests\test_incremental_audit_runtime.py tests\test_harvest_only.py `
  tests\test_incremental_audit_operations.py tests\test_incremental_audit_resilience.py tests\test_incremental_audit_recovery.py tests\test_scheduler_frequency_simulation.py tests\test_partial_exact_harvest.py tests\test_incremental_price_audit_finalize.py tests\test_finalize_failed_link_rows.py tests\test_incremental_production_readiness_audit.py tests\test_incremental_audit_materializer.py tests\test_legacy_zhaoshang_adapter.py tests\test_incremental_price_audit_history.py tests\test_incremental_history_benchmark.py tests\test_incremental_local_fallback.py tests\test_customer_prewarm_lifecycle.py tests\test_customer_prewarm_dispatch.py -q
# Issue #9 客户参考链接预爬旁路:提取等价/发现状态/缓存复用/每日同步幂等/STEP1 隔离/customer-only 恢复（失败尝试受 5min 节流；认证失败持久暂停且无人值守不刷新，人工核验成功后解锁）/scanner CLI 与 installer 文本门禁
python -m pytest tests\test_customer_reference_links.py tests\test_customer_prewarm_store.py tests\test_customer_prewarm_discovery.py tests\test_customer_prewarm_daily_sync.py tests\test_zhaoshang_history_backfill.py tests\test_customer_prewarm_step1_isolation.py tests\test_customer_prewarm_customer_recovery.py tests\test_customer_prewarm_auth_pause.py tests\test_customer_prewarm_scan_cli.py tests\test_cnnc_auth_provider_autorenew.py tests\test_cnnc_auth_recover.py tests\test_cnnc_saas_snapshot_adapter.py -q
# Issue #11 史泰博本地预爬:URL 识别/失败分类/状态机与 claim 租约/暂缓退避/缓存同步幂等/plan-only 零写与 live 单次有界执行(覆盖 app/services/staples_prewarm.py 与 scripts/staples_prewarm_run.py)
# 同日修复:上海午夜/每日重观测优先、route与claim一致、固定bind上限、风险与远端gate不变；实际脱敏DOM片段→页面SKU来源与绑定→XLSX→完整cache→STEP3离线E2E，残缺旧缓存/待同步/新结果不伪报SUCCESS。固定47源快照校验、drift拒绝、单导航与无SKU拒绝在fake runner中验证，不用生产接口补fixture。
python -m pytest tests\test_staples_prewarm.py tests\test_customer_prewarm_today_priority.py tests\test_staples_prewarm_completeness.py tests\test_staples_page_evidence.py tests\test_staples_verified_adapter.py tests\test_staples_verified_crawler.py -q
# Issue #10×#11 集成契约:候选归属与 dispatcher 隔离/CACHE_HIT 终态/旧 schema additive 迁移保行/plan-only 双零写/同 DB 共存不互污染/STEP1 隔离
python -m pytest tests\test_customer_prewarm_integration.py -q
# Refresh v2 合并树交叉契约(Case H-K):客户缺席×prewarm intake 共存/intake 失败不破坏缺席收口/快照技术失败 fail-closed 不变缺席跳过/prewarm 在场时 finalize 投影 1:1 对齐
python -m pytest tests\test_refresh_v2_cross_contract.py -q
```
历史 fixture 缺失时，最后一项会 skip；不得用生产接口补齐它。
### Dashboard 测试（只读看板）

`tests/test_same_product_audit_fixes.py::test_customer_absence_skips_model_and_allows_final_workbook` 覆盖二元策略下客户侧本轮缺席的记录不发起模型调用、不进入看板和调度的模型待办，且仍以“本轮无需处理”写入正式 Excel。
Batch 兼容修复须额外运行 `tests/test_customer_prewarm_batch_reuse.py`、`tests/test_batch_dashboard_progress.py`、`tests/test_zhaoshang_progress_probe.py`、`tests/test_dashboard_projection.py`、`tests/test_dashboard_actions_api.py` 和 `tests/js/run_dashboard_js_tests.js`。必须先记录原代码 RED,再以 fake adapter/临时 SQLite 验证：STEP1 Batch 同日及跨日复用只读已有 exact priority 证据、不进入 legacy/不新增提优；缺证据及异常诚实计未确认、正常模式证据复用计数与 canary 原键集分离；durable contract/hash/商城/任务/日期/executeNumbers 冲突 fail-closed。进度验证完整六计数映射、排队与执行中分离、身份漂移和旧后台查询回写隔离、TTL/single-flight/限流、单行失败不影响 summary；Batch 查询 tripwire 禁止 AuthManager、SQL、POST 与 legacy adapter。只读 refresh-progress 可读取已验证 Batch,同一任务的 re-export/rebuild 仍拒绝且 runner 零调用；缺身份的 SUBMIT_UNKNOWN 不查询/不伪造/不重发。测试所有 TEMP/TMP、Python/包缓存和 pytest --basetemp 必须指向 E 盘,生产发布/重启/自然验收另行授权。
`tests\test_dashboard_projection.py`（投影/分级/日历/scheduler 降级/fingerprint）+ `tests\test_dashboard_api.py`（GET-only、400/503、ETag/304、自启脚本与 runbook 的 -Apply 门控）：
`E:\Python314\python.exe -m pytest tests\test_dashboard_projection.py tests\test_remote_diagnostics.py tests\test_dashboard_api.py tests\test_dashboard_action_runner.py tests\test_dashboard_actions_api.py tests\test_manual_reexport.py tests\test_manual_rebuild.py tests\test_live_proof_fallback.py tests\test_incremental_price_audit_force_finalize.py tests\test_incremental_audit_status.py -q --basetemp=runtime\pytest-tmp\dash; node tests\js\run_dashboard_js_tests.js`（受控操作台均用 fake runner/tmp SQLite,不触网、不碰生产 runtime；投影/JS 同时覆盖 MANUAL priority 具体原因、SUBMIT_UNKNOWN 原始诊断、最近 reconcile 与 `1/4`、历史诊断不可恢复诚实文案，以及 Token/Cookie/Authorization/camel-snake-hyphen credential/JWT/Windows 与 Unix 私有路径脱敏；其中包括任意 token/secret/API-key/Authorization 后缀键、X-API-Key、Proxy-Authorization、多值 Cookie/Set-Cookie、Basic Authorization、escaped quoted secret、无扩展名 Windows 路径，并验证 SUBMIT_UNKNOWN durable 写边界不落原始值。`test_live_proof_fallback.py` 额外覆盖历史 collapsed `MANUAL_REQUIRED` 只有在 exact durable `PRIORITY_UNCONFIRMED(reason=PriorityScopeSafetyError,retryable=false)`（`retryable` 必须是显式 JSON boolean false）+ live `REMOTE_TERMINAL` 六计数严格满足 `total=finished=immutable request count` 且 `pending=running=failed=waiting_db=0` 时才允许 re-export existing task；计数缺失/规模不一致/任一失败、ACTIVE/UNKNOWN/身份冲突/可重试或其它非重试型 priority reason 均保持 fail-closed；同文件还覆盖 collapsed MANUAL 的 exact customer-prewarm producer group 可切 `prewarm_payload`，以及缺 link/错 producer/额外 candidate 继续 frozen-snapshot fail-closed，普通 prewarm production-shape 仍由 lifecycle 独占；re-export 绝不 create/prioritize/stop）。
`tests\test_saas_flow_diagnostic.py`（SaaS 链路诊断：SQL registry 只读、降级/缓存/限流、分支分类、跨天未收口口径（`test_open_scope_queries_ignore_pool_created_time`、`test_open_scope_survives_next_day_pool_created_time`、`test_daily_pool_accounting_exposes_unlabeled_sync_standard`）、18:00 前增长分叉、summary 隔离；分支与分类用例全部走 fake connection 或 tmp SQLite。**注意**：两个“未配置”用例（`test_unconfigured_env_returns_unconfigured_payload_without_db_calls`、`test_saas_flow_endpoint_unconfigured_returns_200_degraded`）依赖本机既无 `data/CNNC_DIAG_DB.env`、又无该业务日 `state.sqlite3`；在装有生产只读配置的机器上它们必然失败，且端点用例会真的连上生产只读库——那种机器上以这 2 个已知失败为准，不要为过测试去改它们）一并执行，命令追加该文件名即可。
`tests\test_production_identity.py`（生产部署身份只读投影：fake runner + tmp git 迷你仓库，不碰生产 git/调度器/网络）：
`E:\Python314\python.exe -m pytest tests\test_production_identity.py -q --basetemp=runtime\pytest-tmp\prodidentity`
# Issue #13 客户链接预爬看板:projection/手动重爬/精确派发/API+页面 smoke；Batch 专项同时覆盖 purpose 隔离、placeholder→真实 SKU、returned URL、唯一 executeNumber、多结果 fail-closed、mall+backend 分组、redispatch/manual/cross-day mixed lifecycle、legacy 历史保持和 plan-only 零构造
# 跨日生命周期:tests\test_customer_prewarm_cross_day_reconcile.py 覆盖 identity recovery、跨轮 priority、pre-remote linkage guard、Batch 已 claim 但无 identity 的手工/调度恢复、MANUAL 阻断 A3、真实 recovered job harvest→SUCCESS→shared cache→CACHE_HIT、(owning_day,job_id) 去重、两个 durable fairness cursor、dispatch 超时后 lifecycle 独立保底窗口、当天日锁 LOCK_BUSY 时仍运行历史 reconcile/harvest（但 SKIPPED_ALREADY_RUNNING 不双跑）、同号/未来日错绑防护、manual/同步错误报告、lock busy/missing DB/预算及四库 plan-only 零写；tests\test_customer_prewarm_lifecycle.py 覆盖 A3 扫描互斥和候选重检、多候选原子重绑与 prior crawl 恢复、未发送大组缩小后原子退役并只重排剩余候选、旧 marker 精确判定、退出组员不残留 PENDING、退役后中断恢复、POST 前 marker 和跨日不确定提交人工阻断/报表、预算/NOT_ATTEMPTED 跨日重试、max-jobs 硬限额、无关联当天 SUBMIT_UNKNOWN 不触发远程读写，以及当天 MANUAL/不确定 NOT_FOUND fail-closed；tests\test_customer_prewarm_dispatch.py 覆盖跨日 PENDING 孤儿防重复和无精确 link 禁裸 ID 提优；tests\test_prewarm_manual_recrawl.py 覆盖 Dashboard 新请求 Batch 优先和 exact claimed Batch 无重复 POST 的跨日 continuation；tests\test_customer_prewarm_store.py 覆盖旧 schema 只读预览；tests\test_customer_prewarm_daily_sync.py 覆盖全入口共享同步锁；tests\test_finalize_failed_link_rows.py 覆盖 manual blocker 报表可见且错绑不冒认失败；tests\test_prewarm_priority_recovery_contract.py 是两轮 priority liveness 门禁
# production-shape 跨日收割:tests\test_prewarm_cross_day_production_shape.py 覆盖真实 dispatch 创建的 D1 任务(无 snapshot / 无关冻结 snapshot)经 prewarm-payload 溯源收割成 SUCCESS；并覆盖 exact nonretryable PriorityScopeSafetyError MANUAL 在 producer/link/payload identity + terminal 14/14 全成功 live proof 后同日或 D2 跨日仅 harvest 成 COMPLETED，13/14、failed>0、total 不符、可重试、错 reason/identity/producer、URL group/payload mismatch、缺 durable event 和 UNKNOWN live proof 均保留 MANUAL，且全过程以 tripwire 证明 recovery 不 create/prioritize/restart/disable/enable。`tests\test_customer_prewarm_lifecycle.py` 另证正常 harvest 不被旧 MANUAL 占满 cap、正常队列自身用 durable cursor 轮转、deadline 为 MANUAL probe 保留 bounded 时间片，MANUAL 独立 bounded cursor 多轮可达。普通 STEP1 run_manual_reexport 对同一任务继续 fail-closed
python -m pytest tests\test_prewarm_dashboard_projection.py tests\test_prewarm_manual_recrawl.py tests\test_customer_prewarm_dispatch_exact.py tests\test_customer_prewarm_cross_day_reconcile.py tests\test_customer_prewarm_lifecycle.py tests\test_prewarm_priority_recovery_contract.py tests\test_prewarm_cross_day_lifecycle.py tests\test_prewarm_cross_day_production_shape.py tests\test_prewarm_dashboard_api.py tests\test_prewarm_page_smoke.py tests\test_prewarm_round2_infra.py -q
fixture 原则：只用 `tmp_path` 下的临时 SQLite/`daily_status.json` 或 monkeypatch 替身，不碰生产 `runtime\incremental_price_audit`；不注册真实计划任务，自启用例只读文本、从不执行 `-Apply`。
### 编译检查
```powershell
python -m py_compile `
  scripts\audit_saas_excel_file.py `
  scripts\export_current_monitor_status.py `
  scripts\process_monitor_no_push_zhaoshang.py `
  scripts\reject_saas_audit_excel.py `
  scripts\approve_saas_audit_excel.py `
  scripts\push_saas_commodity_price.py `
  scripts\auth_manager.py scripts\curl_utils.py
```
只有修改外部招商局项目时才编译其脚本；不要为了查看帮助而创建真实任务。
## 3. 文档与交接验证
只改文档时，至少运行：

```powershell
python -m pytest tests\test_context_documents.py -q
git diff --check
git diff -- AGENTS.md CURRENT_STATE.md TESTING.md README.md docs\runbooks tests\test_context_documents.py docs\superpowers

$secretPatterns = @(
  ('x-access-token=' + 'eyJ'),
  ('auth-token=' + 'eyJ'),
  ('Bearer ' + 'eyJ'),
  ('sk-' + '[A-Za-z0-9]{20,}'),
  ('password' + '\s*=\s*[^<]')
)
Select-String `
  -Path AGENTS.md,CURRENT_STATE.md,TESTING.md,README.md,docs\runbooks\*.md `
  -Pattern $secretPatterns

Get-ChildItem runtime -Recurse -Filter BATCH_STATE.md |
  Select-String -Pattern $secretPatterns
```

验收：

1. `AGENTS.md` 仍是短总规则，没有重新复制三步全文或运行历史。
2. `CURRENT_STATE.md` 只描述并行发现和交接协议，不保存唯一当前批次。
3. 每个活跃批次只更新自身运行目录的 `BATCH_STATE.md`；多个步骤及同一步多个批次可以同时为 `ACTIVE`。
4. 其他批次状态不构成当前批次的启动门；约 20/30 轮只提醒和准备交接，不拒绝继续执行。
5. 三个 runbook 的输入、授权门、暂停条件和输出与当前代码一致。
6. `README.md` 只承担项目概览和快速入口。
7. 没有真实密钥、Cookie、Token、账号、密码或连接串。

## 4. 第一步验收（权威流程：`docs/runbooks/STEP_1_PRICE_AUDIT.md`）

### 运行前

- 本轮批次目录为新目录，目录内 `BATCH_STATE.md` 为 `ACTIVE / STEP_1`；其他批次状态不影响本轮。
- 五份 cURL 均由 `scripts/curl_utils.py` 本地解析；没有通过 `/add` 探测认证。
- `data/auth_state.json` 不存在时由 `scripts/auth_manager.py` 一次性从 cURL 初始化 SaaS/招商局两组 Token；存在后不再从 cURL 读取运行时 Token。
- refresh 同时返回并原子保存新的 accessToken、refreshToken；日志不含完整 Token。招商局 `/add` 只在调用前刷新，任何异常都不自动重试创建。
- SaaS 与中核快照都满足 `实际行数 == count`，并已保存 `fetch_summary.json`。
- 同款模型固定现有 Seed mini，每次 HTTP 一对标题，并发最多 4；历史批大小变量不放大单请求，过大的并发值封顶。旧硬规则测试只验证历史私有路径，不代表当前生产策略。
- 已通过既有受控加载器从 `data/ZHAOSHANG_DB.env` 向当前进程加载完整 `ZHAOSHANG_DB_*`，但日志不显示值。
- 初始命令没有 `--enable-crawler` 或 `--auto-stbchina-fallback`，除非用户已明确授权。

### 结果

- 最终 Excel 有 `summary`、`record_results`，记录数等于 SaaS 快照总数。
- detail 状态区分成功、单参考价、无参考价、请求失败。
- 同款只有“同款 / 非同款”；HTTP/超时/解析/第三标签是技术失败，不伪装成业务答案。新策略保留 raw、实际请求 SHA 和校准版本，包装提醒与身份判断分离；不改变价格/链接独立门。
- 发布门禁使用实际二分类 adapter 重新请求 Seed：固定 308 行（缺标题仍计失败）至少 293 行同款，14 条独立护栏的标签及必要包装提醒全通过。目标 query 或 SKU 相同的案例须排除，原始请求/回包可回放；这是表内用户口径校准，不是未知商品准确率，不沿用旧三分类的 95.45%。离线、模型复测、生产发布和自然运行验收分别报告。
- 每个招商局任务都有 taskId/taskNumber、链接数、导出状态和提优结论。
- 招商局单商城模板必须有商品编码；URL 可空，仅 URL 无商品编码必须拒绝；有 URL 时商城分组以域名为准。
- “已提优”都有 `affected_rows>0`；已按精确主键范围确认全为 `-1` 的幂等状态单独统计且不冒充本次提优。`task_status=00/01/02` 都不影响 priority 更新资格，完成任务也必须回读确认全部精确有效行均为 `-1`。
- 同一 taskNumber 可对应多个商城；测试必须证明以配置 mall code、taskNumber、marker create_time 窗口定位子任务，并且 UPDATE 只含目标 `task_id` 主键。
- 页面价 0 使用 `PRICE_IS_ZERO`/“价格为0”并整行高亮；商城明确 `NOT_FOUND` 的下架/不存在也按业务零价完成、来源保留原证据，不增加缺价和 remote blocker。认证/验证码/401/403/405/超时以及 `FAILED`/`UNKNOWN` 即使提及下架也不得转 0；客户详情或远端任务查询的 `NOT_FOUND` 不受此商城结果规则影响。
- 任意后补价格都重新计算 `page_vs_customer_check`、`price_changed`、`over_30pct`、`final_decision`。
- 缺价时先有清单和授权门，未授权不启动本地脚本。大江 exact `b.zdet.net` URL 不进招商局，只在完整 STEP_1 的 multi-site manifest 候选数/SHA-256 二次授权后进入固定 revision 的 `zdet` 脚本；不将它加入固定 8 站增量自动范围。
- multi-site 首轮只生成 review/manifest 并锁定候选数、清单及文件 SHA-256、已审查 Git 提交 `08abb74089cfa9007dc6f6ddc850f9fd41990a24`，设 `WAITING_USER`且零爬取；计划失败只用 review 恢复入口，不重跑第一步；二次授权后的独立续跑不重跑招商局，不继承认证/模型/数据库密钥，并严格对账每站输入输出；初始化/建任务/启用/提优证据异常、exit 2/3、部分/外来/重复输出都不生成 formal final，也不自动重跑。
- 驳回和通过都不是第一步默认动作；驳回仅限指定最终 Excel，受控通过可用指定最终 Excel，或用户在同一授权消息中明确指定为本轮结果表的 `saas_audit_review_*.xlsx`。两者都必须有候选数、清单 SHA-256、写前待审核对、逐批 `rspCode=0000` 证据和写后目标无遗留；驳回固定使用 `data/sass-bohui.curl`，`--fill-colors yellow-only --require-customer-price` 必须只选 F 列黄色且表头“客户价”非空的行；通过固定使用 `data/sass-tongguo.curl` 并排除 F 列红/黄色行，`--require-customer-price` 必须再排除表头“客户价”的空值和空白字符串，数值 0 视为非空。

重点回归：
```powershell
python -m pytest tests\test_work_01_saas_approval_json_audit.py -q -k "Zhaoshang or zero_price or model or curl or fallback"
python -m pytest tests\test_zhaoshang_priority_boost.py -q
```

## 5. 第二步验收
权威流程：`docs/runbooks/STEP_2_MONITOR_STATUS.md`。

先验证帮助不会发网络请求：

```powershell
python scripts\export_current_monitor_status.py --help
python -m pytest tests\test_export_current_monitor_status.py -q
```

生产运行只有用户要求第二步时才执行：

```powershell
python scripts\export_current_monitor_status.py
```

验收：

1. 中核实际行数等于接口 `count`；SaaS 每批最多 200 个编码且每批成功。
2. `saas_matched + saas_missing = cnnc_total`。
3. `pushable + needs_processing + saas_missing = cnnc_total`。
4. 五个固定 Sheet 存在，全量表保留原始 `newPrice`。
5. 可推送条件严格为 `isSync=1`、`isSyncStandard=1`、`syncPriceStatus!=5`、`newPrice` 为有限正数。
6. `syncPriceStatus=5` 优先归为价格检测校验失败；其他状态继续校验 `newPrice`。
7. SaaS 只读分批明确返回 401 时只刷新并重试一次；第二次失败或任一分批异常时没有生成“全量”输出。

## 6. 第三步验收

权威流程：`docs/runbooks/STEP_3_NO_PUSH_PROCESSING.md`。

### 生产结果

- 只处理指定监控表中 `是否可推送=否`；没有混入“是”。
- 每个否记录有 detail 状态，`>=2` 与 `0/1` 分流可以按记录对账。
- 基础三文件和待确认清单写入同一新批次目录，不覆盖输入或历史文件。
- 招商局先顺序完成全部 add、启用和提优，再以 `--zs-wait-concurrency` 有界并发等待/导出；并发 worker 没有写操作。
- 每商城都有精确 task_name、taskNumber、mall code 和提优证据；断点重跑复用同批次已有任务或有效导出，不重复 add、启用或提优。
- `BATCH_STATE.md` 在 `/add` 前已有 `ADD_INTENT`，并逐次记录 taskId、启用、提优和导出；已有 add 事件但查无任务时 fail-closed。
- 导出使用临时 XLSX 原子替换；复用前表头有效且输入/结果行数一致，重复商品编码不造成误判。
- 招商局结果解析必须保留页面真实 `商品最小品类单元id`、`商品标题/名称`、价格、商城标识和评论；页面 SKU 合法时写为 `CONFIRMED`，不得继续把 `zhpq-*` 占位码当真实 SKU。
- Shared Crawl Cache 命中必须发生在招商局建任务之前；只有价格、标题、真实 SKU 齐全才直接复用。京东/苏宁还必须有评论证据；整数走 `comment_count`，`1万+` 等原文可走 payload `comment_count_raw`，写模板前换算为数字。完整命中的 URL 不得再次进入招商局待爬集合。
- 没有价格的行不填商城标题；京东/苏宁有价格但缺评论数必须显式标记并从可导入 zhImport 的完整结果模板排除，同时进入待确认清单保留已有证据，不得静默当完整结果。
- `--skip-zhaoshang` 模式没有 add、启用、SQL 或脚本日志。
- `--auto-stbchina-fallback` 只处理仍缺价的 `stbchina.cn` URL，且必须有本批次授权。
- 用户明确改走多商城本地脚本后，`apply_step3_local_fallback.py` 只按完整 URL 消费 `采集状态=成功` 且价格为有限正数的结果，另存模板、日志和剩余清单，保持单据 ID、SKUID 为文本。所有输出模板的评论数只能是非负数值或空白；`未识别`、其他非数字、布尔值和非有限数不得写入评论数列。
- `--detail-reference-fallback` 只补同 `documentId + 完整 URL` 且价格、标题同时为空的行，来源标记 `中核detail参考回填`。

## 7. SaaS 受控价格补推与推送失败构造验收
权威流程：`docs/runbooks/SAAS_CONTROLLED_PUSH.md`、`docs/runbooks/SAAS_PUSH_FAILURE_LAB.md`。
- ID 文件只接受 1 至 500 个不重复纯数字文档 ID；预览不得刷新认证或调用推送，并须将每个 ID 唯一映射到关系 `id`。
- 预览锁定 `push_candidate_count` 和包含状态、关系 `id`、人工跳过动作的 `execution_plan_sha256`；执行参数、保存的 manifest 和刷新认证后的复查必须完全一致。
- 已手工发送或结果不确定的关系 `id` 必须标记 `SKIP_MANUAL_ATTEMPT`；每项写请求无自动重试，任一失败停止后续项目；成功项逐条 fsync，已有事件或汇总文件时拒绝整批重跑；只有汇总 `COMPLETED` 且确认数等于候选数才能报告成功。
- 推送失败构造只接受一个文档 ID：预览锁定监控行 `id`、有效链接清单和 SHA-256；解绑数量不一致即零写，推送前必须复查 0 条有效链接；`rspCode!=0000` 记 `PUSH_FAILED`（退出码 0），意外成功退出码 2 并转 `BLOCKED`。
## 8. 常见阻塞

| 症状 | 先检查 | 处理边界 |
|---|---|---|
| `rspCode=3333 / 请重新登录` | `data/auth_state.json` 是否完整、refresh 是否失败、代理是否已清除 | refreshToken 失效则暂停并要求人工登录；不得回退旧 cURL |
| detail 全失败 | cURL 请求体是 `documentId+fourCategoryId` 或受支持的 standard detail 形式 | 更新登录态后重跑；不用列表价冒充 |
| 模型持续失败 | 三个模型变量、固定 Seed、无代理 opener、单 target/并发最多 4、严格六字段契约 | 有界重试或暂停；不降级成同款、非同款或人工复核 |
| `/add` 失败 | 调用前 refresh 证据、payload、模板字段 | 输出完整脱敏错误并暂停；请求发出后绝不自动重试 `/add` |
| 优先级 0 行 | 精确 task_name、taskNumber、mall code、marker 窗口、payload 有效子任务数、全量 `weight_type` 分布 | 轮询数量必须等于 payload 数；预查已全为 -1 则记录幂等；否则 0 行或回读不全为 -1 都暂停，不按 `task_status` 跳过且不放宽 SQL |
| 导出无价格 | 任务完成状态、export 返回、结果表头和 URL/SKUID 映射 | 生成缺价清单；未经授权不跑脚本 |
| Excel `PermissionError` | Excel/WPS 是否占用 | 关闭后重跑或使用新文件；不覆盖旧批次 |
| 403/405/验证码 | 商城登录/风控状态 | 立即停止，不规避 |

## 9. FastAPI 旧服务
仅修改旧诊断或 workflow API 时使用：

```powershell
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
python -m pytest tests\test_diagnose_integration.py tests\test_workflow_api.py -q
```

健康检查：`GET http://127.0.0.1:8000/health`。旧 `/diagnose` 只返回模板，不执行 SQL。

## 10. 生产就绪只读检查

一行命令：`python scripts\production_readiness_check.py --json`（退出码 0=READY、1=NOT READY、2=意外错误）；只读不注册任务/不连库/不刷新认证/不发网络请求，详见 [docs/runbooks/PRODUCTION_READINESS.md](docs/runbooks/PRODUCTION_READINESS.md)，测试 `tests\test_production_readiness.py`。

增量 SaaS 大页验收运行 tests/test_cnnc_saas_snapshot_adapter.py 与 tests/test_snapshot_consistency_drift.py，覆盖 SaaS 和客户侧各 100,000 行的大页请求、默认分页以及漂移保护。

同款模型的预算回归须验证：详情耗时超过本轮可用时间时，已验证详情的行仍能进入模型，积压行保留检查点。招商局开场回收耗时过长时，单轮仍应完成快照发现和至少一项模型校验。

模型并发调整回归覆盖已锁定批次采用 256 并发、仍复用同一业务合约，并拒绝超出 256 的配置。
