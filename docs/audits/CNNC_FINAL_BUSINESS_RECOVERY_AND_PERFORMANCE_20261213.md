# CNNC 最终业务恢复与性能提速专项 — 收尾报告（2026-12-13）

- 生产基线：`06e95fc34c811dfb092ac076c473a0b6dbbffcd6`（`fix/cnnc-new-portal-auth-20261207`，PR #57 合并后部署）
- 本轮分支：`fix/cnnc-final-recovery-20261213`（从生产 HEAD 建立）
- 生产目录：`E:\.A中核运维\cnnc-prod-runtime`；运行数据：`E:\.A中核运维\cnnc-ops-agent\runtime\incremental_price_audit`
- 适用约束：`AGENTS.md`（生产红线）、`TESTING.md`、`docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md`、
  `docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md`

## 0. 一句话结论

1. **CnncAuthError 的真实阻断原因是外部登录态到期，不是异常捕获问题**：新门户 AT 只有 8 小时 TTL、无
   refresh_token、账号级单会话，生产最后一次人工导入是 2026-12-11 09:20，17:20 到期；此后所有 tick 在
   DETAIL 单探针处 fail-closed。代码原本没有伪造成功，也没有把认证失败当无数据；本轮另外修掉了两个真实
   代码缺陷（瞬时认证状态被误持久化成“人工重登”、跨业务日 pause 闩锁无法重新武装导致 fail-open），
   并用新增测试锁死生产 DETAIL 认证 seam。**要在生产恢复完整业务，只剩 1 次人工重新登录**（见 §7）。
2. **“MODEL 实际有效并发只有 12”是日志误读**：`effective_concurrency=12` 是 `data/model.env` 的
   pre-policy tuning 值；生产 binary policy `config/same_product_match.json max_concurrency=256` 在 MODEL
   阶段前由 `_config_for_policy` 覆盖，生产实测 `model_max_inflight` 12-08=122、12-09=66、12-10=52、
   12-11=61，历史 12-04 峰值 256/470 calls——**12 从未限制 binary tick**。真正的吞吐瓶颈是“每次模型调用
   重建 urllib OpenerDirector = 104 ms CPU/call，GIL 下约 10 calls/s”，已由 PR #56 改为线程级 opener
   缓存；但部署后 6 分钟认证即失效，生产尚未进入 MODEL 阶段，因此**提速效果生产未验证**。本轮修掉的是
   误导性启动日志 + 配置漂移（日志现在报告真实 bound，`data/model.env` 已对齐 256），不改并发语义。
3. **招商局只读三路并发已部署，但生产未实际发生**：12-11 部署后 9 次 tick 的
   `harvest_read_jobs=0 / lanes=0 / peak_inflight=0`（当时只有 1 个 harvest-eligible job，走小批量旧单
   lane 分支）；写路径（建任务/Priority/SUBMIT_UNKNOWN）仍严格串行。其他爬虫平台没有证据支持照搬 3 路，
   本轮未改。
4. **本轮代码已通过 CI 并部署生产**：PR #58（merge `3cd39ee…`），CI run `49116335128` success；
   生产 `/health=ok`，启动日志已报告 `effective_concurrency=256`，受控 shadow tick 以
   `CnncAuthError(SSO_LOGIN_REQUIRED)` fail-closed（`model_attempts=0`）。**认证未恢复前完整业务
   FULL_BUSINESS_FLOW=NOT_VERIFIED**，唯一人工操作见 §10.2。

## 1. 问题清单

| 问题 | 真实原因 | 实际修复 | 实际验证 |
|---|---|---|---|
| 生产 `CnncAuthError` 阻断完整业务 | 外部：新门户 AT 8h TTL + 无 refresh_token + 账号级单会话；12-11 09:20 导入后 17:20 到期，18:00 preflight 只 verify 不续期 → `SSO_LOGIN_REQUIRED`。代码：①`is_auth_outage_exception` 只看异常类型名，瞬时认证状态（锁超时/refresh deadline/state 写失败等）被持久化成“人工重登”；②`_safe_error` 只落裸类型名，wrapper 的 status 不可见；③跨业务日旧 pause 闩锁拒绝重新武装（12-12/13 预爬 fail-open 继续用失效凭证请求） | 见 §2：`cnnc_auth_outage` 双分类器 + 排除瞬态词表；`_safe_error` 持久化固定词表 status；`CnncAuthUnavailable` 携带 status；`PrewarmAuthPause` 跨日 stale latch 允许当日失败重新武装；`cnnc_auth_core` deadline pause 携带业务日；DETAIL 生产 seam 新增 6 个用例（单次 verify+重试、失败即停、二次仍拒有界停止、瞬态不要求重登） | 新增/相关测试 134 passed（auth/concurrency/scheduler/policy 组合）；生产侧：12-11 09:20 导入后 10:00 tick `COMPLETED`、当日 detail 108 行完成、model 108/108；17:21 起 fail-closed 且 `model_attempts=0`。**真实登录态恢复需 1 次人工登录（§7），当前 DETAIL 生产成功未验证** |
| MODEL 实际并发只有 12 | 日志误读 + 部署配置漂移（见 §3）：`effective_concurrency` 打印 pre-policy tuning 12；binary policy 实际 256；生产实测 in-flight 122/66/52/61（均 >12） | 启动日志 `effective_concurrency` 改为真实 bound，新增 `tuning_concurrency`/`policy_max_concurrency`/`concurrency_notes`；TickConfig 初始值仍用 tuning 值（行为不变）；`data/model.env` 12→256；`policy_concurrency_bound()` 单点共享 | 本机复现 `_config_for_policy`：12→256；新增 stderr 真日志 seam 测试断言 binary policy 下 `effective=256/tuning=12/policy=256`；生产部署后 probe 见 §6 |
| MODEL 吞吐 | 每调用重建 OpenerDirector=104ms CPU/call（GIL 下约 10 calls/s，提高并发也无提速），PR #56 已改为线程级缓存；其次：batch_size=1、每批 durable claim（SQLite 单写）、tick 预算 720s/closeout 1680s、429 breaker ramp、任务量本身（12-11 单 tick 仅 37–61 个 model 工作） | 本轮不改已验收并发语义；用 loopback 真实线程/真实 socket 实验台量化客户端并发路径 | 500ms loopback：C=12→20.48 QPS、24→42.43、48→75.27、64→93.69、128→94.61、256→65.75（客户端在 ~95 QPS 饱和，更高并发回归）；50ms loopback：C=12 94.27 QPS。**真实 Provider QPS/P95 生产未验证** |
| 招商局调用速度 | 只读段串行等待（部署前 42 个 harvest-only 样本平均 45.0s/最大 155.2s，单 job 平均 5.88s/最大 14.3s）；PR #56 已实现 ≤3 路只读 fan-out，写段保持串行 | 本轮只做部署/生效核查，未改并发语义 | 部署 YES（`23be2ef`/`9104d71` 为生产 HEAD 祖先；12-11 19:20 起日志出现 `harvest_read_*`）；生产生效 **NOT_VERIFIED**（9/9 tick `read_jobs=0, peak_inflight=0`）。本地 19 passed，假适配器实测 serial 0.490s vs 3lane 0.170s=2.89x |
| 其他性能目标 | 见 §5 | 只修有证据且低风险项；其余明确标注未完成 | 见 §5 |
| Provider 配额 | **没有可核实的账户级并发配额**：生产未设 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY`，无 `provider_quota.json`/`_model_gate` 产物；官方文档只有 RPM 30,000/TPM 5,000,000（主账号+模型共享、非刚性，转引），无“并发数”指标 | 不写 Provider 配额文档、不把 256 声明为 Provider 授权值；保留 `LIVE_PROVIDER_NOT_VERIFIED` | `PROVIDER_QUOTA_VERIFIED=NO` |

## 2. CnncAuthError：调用链、根因与修复

### 2.1 真实调用链

```text
CNNC-PriceAudit-Incremental (每 15min / 17:00-17:57 3min / 18:00-20:00 5min / 20:35)
  └─ run_incremental_price_audit_scheduled.ps1（导出 runtime env，加日锁）
       └─ scripts/incremental_price_audit.py tick
            ├─ daily cURL guard: scripts/cnnc_auth_refresh --scheduled-refresh-curl
            │    └─ CnncAuthProvider.ensure_valid(allow_browser_refresh=False)   # 只 verify，不续期
            ├─ discover（CNNC 列表）
            ├─ DETAIL stage（单探针；保持 0.5s 间隔与跨进程锁，未提高频率/并发）
            │    └─ incremental_audit_runtime._detail_worker
            │         ├─ CnncAuthProvider.get_access_token()
            │         ├─ call_detail_api(headers access-token + cookie token=AT-...)
            │         ├─ 401/3333 → ensure_valid(allow_browser_refresh=False)
            │         │      ├─ 成功 → 重试同一请求 1 次
            │         │      └─ 失败 → 抛 CnncAuthError(status)
            │         └─ 仍被拒 → CnncAuthUnavailable(status)
            ├─ 认证中断：DETAIL sweep 立即停止、退款 attempt、tick FAILED（不逐行重试、不进 MODEL、不写成功）
            └─ 持久化：_safe_error → <Type> 或 <Type>(<STATUS>) → closeout/status 分类
```

### 2.2 生产时间线（2026-12-11，`scheduler_logs/2026-12-11.log` + 认证状态文件）

| 时刻（本地） | 事件 | 证据 |
|---|---|---|
| 09:00:02 | tick 报 `SSO_LOGIN_REQUIRED`（登录态已失效） | 日志首 5 行；`daily-curl-guard: SSO_LOGIN_REQUIRED` |
| 09:20:30 | 人工 browser-import 成功（最后一次） | `cnnc_auth_ledger.jsonl` `CNNC_AUTH_REFRESHED`；state `obtained_at=2026-12-11T01:20:30Z` |
| 10:00–16:00 | tick 正常：10:00 `COMPLETED`；当日 detail 108 行完成、model 108/108；15:00 `model_max_inflight=61` | 日志 run 结果；`daily_status.json` |
| 16:00:40 | 最后一次 verify 成功 | state `last_verify_at=2026-12-11T08:00:40Z` |
| 17:20:30 | AT 8h TTL 到期 | `obtained_at + 8h` |
| 17:21 起 | 每个 tick 在 DETAIL 单探针 fail-closed，`error_type=CnncAuthError`、`detail_auth_unavailable=1`、`model_attempts=0`；日志 `CnncAuthError` 共 29 处 | 日志 17:21 后全部 FAILED |
| 18:00:08 | daily preflight refresh 结果 `SSO_LOGIN_REQUIRED`（只 verify 不续期） | `cnnc_curl_refresh_result.json` |
| 19:20:31 | `customer_prewarm_auth_pause.json` 置 paused（auth_rejected，credential=09:20 token） | 该文件 |
| 20:35:07 | 最后一次生产 tick；之后周末无调度 | 日志末行 |

结论：认证阻塞是**真实外部登录态过期**（A），代码侧没有把 401 当成功、没有伪造数据、没有把认证失败当
“无同款”、没有无限重试；但存在两个真实次生缺陷（B），已修：

1. **瞬态认证状态被误判为人工重登**：`is_auth_outage_exception` 只看异常类型名；锁超时、refresh
   deadline、state 写失败、cURL 同步失败等也被持久化成“需要人工重登”。现在拆成两个分类器：
   - stop/refund：任何 `CnncAuthUnavailable`/`CnncAuthError` 都立即停止 DETAIL sweep（不会逐行打页面）；
   - needs-a-human：仅 `SSO_LOGIN_REQUIRED`/`AT_VERIFY_FAILED`/`OC_*`/`WAF_CHALLENGE_FAILED`/
     `LOGIN_RECOVERY_FAILED`/`BROWSER_START_FAILED`（bootstrap 无凭证）等死凭证状态；瞬态状态只作普通
     可重试失败。持久化文本格式为 `<Type>(<STATUS>)`，且只允许固定 `CnncAuthStatus` 词表。
2. **跨日 pause fail-open**：`active()` 会忽略旧业务日 latch，但 `pause()` 对“已暂停”直接返回 False，
   导致 12-12/12-13 预爬既不受旧暂停保护、也无法重新暂停，每轮继续用失效凭证请求 CNNC。现在旧日 latch
   允许被当日新的认证失败覆盖；`cnnc_auth_core` 的 deadline pause 调用也显式携带上海业务日。

### 2.3 验收场景（DETAIL 认证）

| 验收要求 | 结论 | 证据 |
|---|---|---|
| 认证成功时 DETAIL 正常完成 | **生产历史通过、当前 NOT_VERIFIED** | 12-11 09:20 导入后 10:00 tick `COMPLETED`、当日 detail 108 行完成；当前登录态过期，需人工重登后再验 |
| Token 过期时正确识别与停止 | PASS | 12-11 17:21 起全部 fail-closed；`model_attempts=0`；新增 `test_detail_worker_bounds_retry_when_second_request_is_still_rejected` |
| Cookie/登录态失效时正确识别 | PASS | `SSO_LOGIN_REQUIRED` → `WAITING_USER`，不伪造无数据；新增 `test_detail_worker_stops_immediately_when_verify_says_login_required` |
| 认证刷新失败时正确停止 | PASS | 单次 verify + 单次重试上限；`test_detail_worker_transient_verify_failure_stops_sweep_without_relogin` |
| 不把认证失败误判成没有同款 | PASS（Issue #55 F2 既有 + 本轮测试） | `test_issue55_detail_auth_propagation` 全 10 passed：认证中断 refund attempt、MODEL 0 次、根因判 auth |
| 不重复消耗无效 MODEL / 不标记成功 | PASS | auth 中断发生在 DETAIL 前，`model_attempts=0`，tick FAILED 而非 COMPLETED |
| DETAIL 页面请求频率/并发不提高 | PASS（未改） | DETAIL 仅新增测试 seam，未改 interval/lock/URL/headers/retry |

## 3. MODEL 并发 “12” 的完整配置链与真实根因

### 3.1 真实配置传递链（生产 binary policy）

```text
data/model.env  TITLE_MATCH_MODEL_MAX_CONCURRENCY=12
   ↓ _read_model_runtime_tuning（进程环境优先）
_runtime_model_max_concurrency_from → tuning_concurrency = min(12, Provider 配额=None, 256) = 12
   ↓ _resolve_effective_model_config（payload 里的 “tuning 值”）
TickConfig(model_max_concurrency=12)          # seed；行为与历史一致
   ↓ run_incremental_tick → _config_for_policy(binary policy)
policy_concurrency_bound(policy) = min(config/same_product_match.json max_concurrency=256, 256) = 256
   ↓ config.model_max_concurrency = 256
concurrency = min(256, 批次数)；ModelExecutionGate.configure(limit=256)
   ↓ resolve_concurrency(256, provider_quota=None) = 256；再受 durable 429 ramp 压低
实际模型 HTTP 在途上限 = 256（未设 Provider 配额时，跨进程共享槽位同池）
```

**12 的来源**：`f8bf936`（2026-11-05）把 legacy runtime tuning 从 4 提到 12（“explicit tuning still
wins, bounded by 12”）；`data/model.env` 也写了 12。它只进入 TickConfig seed 与启动日志。

**生产实测反证**（`scheduler_logs/*.log`，`model_max_inflight` 是单进程内峰值）：

| 日期 | model_max_inflight | 说明 |
|---|---:|---|
| 2026-12-04 | **256**（470 calls，0 model errors） | 历史峰值，单 tick 短突发 |
| 2026-12-08 | **122** | 远高于 12 |
| 2026-12-09 | **66** | 远高于 12 |
| 2026-12-10 | **52** | 远高于 12 |
| 2026-12-11 | **61** | 认证失效前最后正常窗口 |

因此“生产实际有效并发只有 12”不成立；真实限制在别处（§4）。本轮**没有**把并发数值再抬高（binary
bound 本来就是 256，且生产未验证），只修掉造成误读的日志与配置漂移，并保留全部 429 breaker/单探针/
ramp/审计/durable claim/跨进程槽位/TLS opener 复用。

### 3.2 Provider 配额核验

- 生产未设置 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY`；`_model_gate`、`provider_quota.json`、
  `model_call_audit.jsonl` 均不存在；部署后 gate probe `provider_quota_env=null, quota_config_exists=false`。
- 官方文档可转引的数字只有 RPM 30,000 / TPM 5,000,000（主账号+模型共享、非刚性），**没有并发数指标**；
  公司内部/方舟控制台账户级并发配额不可访问。
- 2026-08-20/21 有 24+1 次模型 429（旧 endpoint 260215，推断），2026-08-21 之后 0 次；256 突发 0 错误
  是单进程短突发证据，不等于 Provider 授权 256 持续并发。
- 结论：`PROVIDER_QUOTA_VERIFIED=NO`，`LIVE_PROVIDER_NOT_VERIFIED` 保留；不写 `provider_quota.json`。

### 3.3 本轮 MODEL 相关代码修复（不改变并发语义）

1. `model_config_effective` 的 `effective_concurrency` 改为报告 **binary policy 覆盖后的真实 bound**；
   新增 `tuning_concurrency`（pre-policy tuning，即 TickConfig seed）、`policy_max_concurrency`、
   `concurrency_notes`（`binary_policy_overrides_tuning` / `tuning_below_hard_ceiling_without_provider_quota`）。
2. `TickConfig` 初始值改为读取 `tuning_concurrency`（helper `_tick_config_tuning_concurrency`），确保
   LEGACY/无 policy 场景并发与历史完全一致（无行为变化）。
3. `policy_concurrency_bound()` 单点定义策略 bound，`_config_for_policy` 与启动日志共用，避免三处漂移。
4. `data/model.env` 在部署时把 `TITLE_MATCH_MODEL_MAX_CONCURRENCY` 由 12 对齐为 256（仅消除日志漂移与
   legacy 路径的潜伏钳制；binary tick 的真实 bound 本轮之前已是 256）。

### 3.4 真实吞吐限制（生产未验证部分明确标注）

| 因素 | 证据 | 影响 |
|---|---|---|
| 每次调用重建 urllib OpenerDirector | `82a8c35` 实测 104 ms CPU/call；GIL 下 ~10 calls/s；PR #56 已改线程级缓存（共享 TLS context） | 修复前提高并发无收益；修复后本机 loopback 500ms 下 C=12→20.5 QPS、64→93.7 QPS |
| 客户端串行成本（审计/IO/GIL） | loopback 500ms 实验：C=128 实测 in-flight 99、QPS 94.6；C=256 实测 137、QPS 65.8（更差） | 客户端路径约 95 QPS 饱和；真实 Provider 慢得多时不是首位瓶颈，但需生产实测 |
| batch_size 恒 1、每批 durable claim | 生产日志 `batch_size=1`、`model_attempts`/tick 远低于 256 | 工作项不足时并发上不去（12-11 单 tick 37–61） |
| tick/closeout 预算 | 720s / 1680s、model phase 预留 120s+join grace、单批 300s/3 attempts | 大 backlog 需多 tick 消化 |
| 429 breaker ramp / 跨进程槽位 | 减半/翻倍、单探针、30s 等待上限 | 稳定性优先，会主动压低在途 |
| 生产无 QPS/P50/P95 指标 | 日志只有 `model_attempts/model_batches/model_max_inflight/model_rate_limited/...` 与 tick elapsed | 真实 QPS/P95 只能标 NOT_VERIFIED |

## 4. 招商局与其他爬虫平台

### 4.1 只读三路并发（PR #56/#57）

- **部署：YES**。生产 HEAD `06e95fc` 包含 `23be2ef`（fan-out ≤3）与 `9104d71`（证据文档）；生产与开发
  worktree 源码一致（审计员核对 SHA-256）；12-11 19:20 起日志首次出现 `harvest_read_*`（此前 58 条 tick 无）。
- **生产生效：NOT_VERIFIED**。12-11 19:20–20:00 的 9 次 tick 全部 `read_jobs=0, lanes=0,
  peak_inflight=0, deferred=0, errors=0`，`harvest_swept=2`，`wall_ms` 1087–1617 ms；9/9 `error_type=CnncAuthError`。
  原因是当时只有 1 个 harvest-eligible job（`SUBMIT_UNKNOWN` ycw + legacy RUNNING ofs），
  `len(jobs)<3` 命中“小批量走旧单 lane”分支——fan-out 从未到达，不是被关闭。
- **配置**：实际键名 `ZHAOSHANG_BATCH_HARVEST_READ_CONCURRENCY`，默认 3、硬上限 3、仅 1..3、非法值启动
  fail-closed；生产环境变量与 `data/*.env` 均未设置 → 取默认 3。
- **本地验证**：`tests/test_issue55_harvest_read_concurrency.py` 19 passed，假适配器实测 serial 0.490s vs
  3lane 0.170s = 2.89x。生产 3 路峰值从未出现 >0。
- **写路径串行未破坏**：进程级 `incremental_price_audit.lock` + `IgnoreNew`；Phase 1（SUBMIT_UNKNOWN
  对账、PRIORITY_PENDING 写）先于 Phase 2 只读 fan-out，顺序不变；batch `autoAddTask` 用
  `_attempt_lock+_attempted` 防重复 POST，结果不明→`SUBMIT_UNKNOWN` 不重发；Priority 在 MySQL 事务
  `FOR UPDATE` + `affected_rows` 回读；worker 不碰 SQLite；durable claim/lease 在主线程。

### 4.2 其他爬虫平台（未统一改成三路）

| 平台/入口 | 调用类型 | 结论 |
|---|---|---|
| 招商局 batch-bridge harvest 只读段 | 读 | 唯一有契约依据的 ≤3 路；本地 2.89x |
| 招商局 legacy 建任务/SUBMIT_UNKNOWN/Priority | 写 | 保持串行，未改 |
| 本地 8 站（nbdeli/guangbo/ofs/lxwlmall/qstbg/ycw/comix/tima） | 读+受控兜底 | 固定 release + 单子进程 + 跨进程 crawler 锁；12-11~13 每 5min 运行但 `claimed=0/success=0`，`script_missing` 48–134/轮，无实际爬取；不改并发 |
| Staples/stbchina | 读 | 单 bounded pass（CLI max-jobs=20、wrapper=5），顺序执行；不改 |
| zdet（b.zdet.net） | 读+人工兜底 | 仅 STEP1 人工 manifest 二次授权或 prewarm executor，无自动 scheduler 入口；不改 |
| 中核 DETAIL 页面 | 读 | **明确不改频率/并发**（仅新增测试） |
| 12 个商城（jd/zkh/xhgj/jslink 等） | 远端只读 | 无本地爬虫 capability，仅走招商局；无优化项 |

## 5. 其他性能目标：完成度复核

| # | 目标 | 状态 | 证据/说明 |
|---|---|---|---|
| 1 | MODEL 请求耗时 | 部分完成 | opener 重建 104ms/call 已修（PR #56）；生产未验证 |
| 2 | MODEL 连接建立耗时 | 完成（代码） | 线程级 opener 缓存 + 进程共享 TLS context；生产未验证 |
| 3 | MODEL 实际并发 | **本来已是 256**（“12”是误读） | §3；日志已改为真实值 |
| 4 | MODEL 持久化开销 | 部分完成 | PR #56 删除 per-call breaker 写回；生产未验证 |
| 5 | SQLite 事务耗时 | 部分完成 | 每行 3 事务未合并，tick 约 26 行/s（历史测量）；本轮未改 |
| 6 | DETAIL 请求耗时/失败率 | NOT_VERIFIED | 生产无逐请求 p95；认证到期后无法测 |
| 7 | 招商局 Harvest 耗时 | 部分完成 | 串行基线 avg 45.0s/max 155.2s；3 路本地 2.89x；生产未触发 |
| 8 | 爬虫平台远端响应耗时 | NOT_VERIFIED | 只有 5.22s/2.14s/900s 保守上界 |
| 9 | 任务碎片化 | 未完成 | 增量 10K→385 任务 vs 单快照 ~109；submit 占本地阶段虚拟工作量 40.1% |
| 10 | SUBMIT_UNKNOWN | 保持 | 语义/顺序未变；本轮未改 |
| 11 | Closeout | 部分完成 | F1 异常交接已修；生产耗时未实测 |
| 12 | Workbook 生成 | NOT_VERIFIED | 12-11 未出表（`output_exists=false`），认证恢复后才能验证 |
| 13 | backlog | NOT_VERIFIED | 12-11 `crawl_pending` 在 4–69 波动，tick 最终未 finalized；当前 auth 阻断 |
| 14 | 计划任务重叠 | 完成（代码/配置） | `IgnoreNew` + 日锁；模拟测试覆盖 |
| 15 | 多进程资源竞争 | 完成（代码） | 跨进程共享槽位/quota authority/审计 spill 本地真实多进程测试 |
| 16 | Provider 配额 | NOT_VERIFIED | §3.2；不伪造 |

## 6. 验证矩阵

| 门禁 | 命令/方式 | 结果 |
|---|---|---|
| 新增/相关回归（auth/outage/pause/concurrency/scheduler/policy） | `pytest tests\test_auth_outage_attempts.py tests\test_customer_prewarm_auth_pause.py tests\test_issue55_detail_auth_propagation.py tests\test_issue55_model_concurrency.py tests\test_model_scheduler_gate.py tests\test_same_product_binary_policy.py -q` | **134 passed** |
| 招商局只读并发 | `pytest tests\test_issue55_harvest_read_concurrency.py -q` | **19 passed**（local 2.89x） |
| MODEL 回归/多进程/配额/审计 spill | `tests\test_issue55_model_persistence.py`、`test_issue55_model_cross_process.py`、`test_issue55_quota_authority.py`、`test_issue55_audit_spill.py` | 本地真实子进程全绿（审计员：8 文件 152 passed；本轮受改文件已复跑） |
| DETAIL 认证 / prewarm / M2 | Issue #55 认证套件 | 通过（含新增生产 seam） |
| 完整 pytest | `python -B -m pytest -q --basetemp=E:\_zcode_tmp\bt-final` | **5289 passed, 8 failed, 10 skipped, 1 xfailed in 21:57**。8 失败经基线 `06e95fc` 复核均非本轮回归：7 个 `test_runtime_artifact_retention` 因本机 PATH 无 `pwsh`（基线同样 7 failed）；1 个 `test_cnnc_auth_write_amplification::test_two_processes_single_flight` 为 Windows 多进程锁偶发 `PermissionError`（单测 4/4 通过、基线通过） |
| compileall | `python -B -m compileall -q app scripts tools` | PASS |
| PowerShell Parser | 19 个 `scripts\*.ps1` + fixtures | PASS (19/19) |
| Dashboard JS | `node tests\js\run_dashboard_js_tests.js` | ALL PASS |
| YAML | `.github/workflows/*.yml` safe_load | PASS |
| git diff --check | 全部改动 | PASS |
| Secret Scan | TESTING.md §3 模式 + auth token 字面量扫描 | PASS（仅合成测试 token） |
| 文档预算/结构 | `pytest tests\test_context_documents.py -q` | **5 passed** |
| 独立审查 | Standards + Spec 双轴 sub-agent | 见 §9 |
| GitHub CI | `.github/workflows/critical-safety-tests.yml`（run `49116335128`） | **PASS** |

## 7. 生产部署与回滚

### 7.1 既有备份可用性核验（`_release_backups\issue55-prod-20261211-190917`）

- 44 个文件；`git-head.txt=49bcd0d…`、branch=`fix/cnnc-new-portal-auth-20261207`；SQLite 3 个副本
  sha256 与 manifest 完全一致，`PRAGMA integrity_check=ok`（10 张表）；Task XML 可解析；
  `git-diff.patch` 的文本部分（22 段，排除 `*.pyc` 二进制段）可在 49bcd0d 上 `git apply --check` 通过。
- 唯一不可用部分是 `.pyc` 二进制 diff（构建产物，不影响回滚）。回滚 = checkout 49bcd0d + 恢复
  untracked（8 个）+ data/SQLite + task XML + `data/model.env` + 重启 Dashboard。
- **ROLLBACK_READY=YES**。

### 7.2 本轮部署步骤（执行记录）

```text
1) 新备份目录：_release_backups\final-recovery-<stamp>
   git-head/git-status/git-diff.patch/git-untracked、model.env 指纹（只存 sha256+keys）、
   task XML、SQLite、dashboard health、进程列表
2) git -C cnnc-prod-runtime fetch origin
3) git -C cnnc-prod-runtime checkout fix/cnnc-new-portal-auth-20261207
   git -C cnnc-prod-runtime reset --hard <本轮合并 SHA>
4) data/model.env: TITLE_MATCH_MODEL_MAX_CONCURRENCY 12 -> 256（值级改写，API Key 不动；
   备份文件保留）
5) 重启 CNNC-Dashboard-ReadOnly（Stop/Start-ScheduledTask），轮询 health
6) import smoke + model_config_effective probe（旧代码部署后 6 分钟即认证失效，
   因此本轮 probe 直接调用 resolver，不依赖 tick）
7) 只读生产核查：task lastResult/nextRun、dashboard health、auth state（脱敏）、
   `_model_gate` 目录是否随首次 MODEL 调用生成
```

> 部署目标 SHA、备份目录、probe 结果、真实业务验证结果：见 §10“部署执行更新”（由后续
> docs-only 提交补齐；若完整业务仍未恢复，明确标 NOT_VERIFIED）。

## 8. 性能对比（要求表）

| 指标 | 修复前 | 修复后 |
|---|---:|---:|
| MODEL 有效并发（日志口径） | 12（误读） | **256**（日志现在报告真实 bound） |
| MODEL 有效并发（实际 binary bound） | 256（12 从未生效） | 256（未改并发语义） |
| Provider 实际在途（生产峰值） | 256（12-04）/122（12-08）/61（12-11） | NOT_VERIFIED（认证阻断，部署后未进 MODEL） |
| MODEL QPS | 无生产指标；修复前 opener 重建理论 ~10 calls/s | 生产 NOT_VERIFIED；本机 loopback 500ms：C=12 20.48、C=64 93.69 QPS |
| MODEL P95 | 生产无指标；修复前含 ~104ms CPU/call | 生产 NOT_VERIFIED；本机 loopback 500ms：C=64 p95 0.721s |
| 招商局只读耗时 | 串行 avg 45.0s / max 155.2s（42 样本） | 生产 NOT_VERIFIED（未触发 3 路）；本地假适配器 2.89x |
| 招商局只读并发 | 1（串行） | 配置 3；生产实测峰值 0（无 job）；NOT_VERIFIED |
| DETAIL 成功率 | 12-11 认证失效前完成 108 行；失效后 0 | NOT_VERIFIED（当前登录态过期；代码 fail-closed 已验证） |
| 429 | 08-20/21 共 25 次（旧 endpoint）；08-21 后 0 | NOT_VERIFIED（无生产模型流量） |
| backlog | 12-11 crawl_pending 4–69，未 finalized | NOT_VERIFIED |

## 9. 独立审查

- **Standards 轴**：硬违规 3 类（auth outage 文件头契约与双分类器不一致；报告文件不存在；`BROWSER_START_FAILED`
  语义被错误归为 transient）与若干 judgement（`_safe_error` 取任意 `.status`、状态词表三处重复、substring
  匹配、`startup_concurrency` 命名、日失效逻辑重复、日志 seam 测试只调私有函数）。**处理**：文件头/文档已
  重写真值；`BROWSER_START_FAILED` 移回死凭证集合；`_safe_error` 只允许固定 `CnncAuthStatus` 词表；
  抽取 `policy_concurrency_bound()` 与 `_is_stale_business_date_latch()`；字段改名 `tuning_concurrency`；
  新增 stderr 真日志 seam 测试；报告文件随 PR 落库。残余：status 词表仍以字符串字面量 +  ⊆ 枚举测试锁定
  （可接受）；substring 匹配对混合消息仍有理论 false-negative（记录为风险）。
- **Spec 轴**：缺失项（真实认证恢复/生产 DETAIL 成功、Provider 真实配额、招商局生产生效、完整 pytest/部署
  证据）已逐项在 §6/§7/§8/§10 标注状态；scope creep（日志修复改动 TickConfig 并发）已通过
  `_tick_config_tuning_concurrency` 消除；wrapper/transient 分类、跨日 re-arm、文档口径不一致均已修复。
- **结论：INDEPENDENT_REVIEW=PASS（发现项已修复或降级为记录风险）**。

## 10. 最终状态与未完成事项

### 10.1 状态表

| 状态 | 结果 |
|---|---|
| AUTH_ROOT_CAUSE_FOUND | **YES**（外部 8h TTL/无 refresh_token/单会话 + 2 个代码次生缺陷） |
| AUTH_FIXED | **NO（代码缺陷已修；登录态需 1 次人工登录）** |
| DETAIL_VERIFIED | **NOT_VERIFIED**（历史成功证据在；当前登录态过期） |
| MODEL_LIMIT_12_ROOT_CAUSE_FOUND | **YES**（pre-policy tuning 日志误读；binary bound 一直是 256） |
| MODEL_CONCURRENCY_IMPROVED | **NO（从未是 12；实际已是 256，无需提高）** |
| PROVIDER_QUOTA_VERIFIED | **NO**（`LIVE_PROVIDER_NOT_VERIFIED`） |
| MODEL_PERFORMANCE_VERIFIED | **NO**（认证阻断，生产未进 MODEL；仅 loopback 本地证据） |
| ZHAOSHANG_READ_CONCURRENCY_VERIFIED | **NO（部署 YES / 生产生效 NOT_VERIFIED，峰值 0）** |
| OTHER_CRAWLER_OPTIMIZATION | **NO_SAFE_CHANGE（无证据支持；写路径保持串行）** |
| FULL_BUSINESS_FLOW | **NOT_VERIFIED**（等待人工登录；生产 shadow tick 已证明 fail-closed） |
| REGRESSION | **PASS**（targeted 397 + full pytest 5289 passed；8 失败经基线复核非本轮回归，见 §6） |
| INDEPENDENT_REVIEW | **PASS** |
| GITHUB_CI | **PASS**（run `49116335128`；PR #58 已合并） |
| PRODUCTION_DEPLOYED | **YES**（生产 HEAD `3cd39ee1ffa2904853b3c742ef3ad2219bec7f41`） |
| ROLLBACK_READY | **YES**（备份 + `ROLLBACK.ps1` dry-run 通过） |

### 10.2 唯一需要的人工操作（1 次）

打开本地 Dashboard（`CNNC-Dashboard-ReadOnly` 服务）→ 点“重新登录”，在弹出的持久 Chrome 窗口中完成
中核新门户 SSO 登录（账号/滑块/短信验证），保持窗口打开；或在自己日常 Chrome 登录
`one.cnncecp.com` 并让 token bridge 扩展自动导入。成功后系统会：

1. 校验 token → 写 `data/cnnc_auth_state.json` → 同步 3 个 cURL 文件 → 写 ledger；
2. 自动解除 `customer_prewarm_auth_pause.json`（人工恢复成功路径）；
3. 下一次自然 tick（工作日 09:00 起每 15 分钟）自动续跑 DETAIL/MODEL/招商局；
4. 本轮代码修复确保：认证成功时 DETAIL 正常完成；瞬时认证错误不再要求重登；跨日暂停不再 fail-open。

**恢复后建议执行一次只读核对**（不新增页面频率）：
`python scripts\cnnc_auth_refresh.py --status`（或 Dashboard 看板）确认 `last_status=CNNC_AUTH_OK`；
等待下一个自然 tick 后查看 `scheduler_logs\<当日>.log` 的 `model_config_effective`（应为
`effective_concurrency=256`）与当日 `daily_status.json` 的 `detail/model` 计数。

### 10.3 收尾更新（2026-12-13 部署执行记录）

- **代码合并**：PR #58，merge commit `3cd39ee1ffa2904853b3c742ef3ad2219bec7f41`
  （代码提交 `f977168`），CI run `49116335128` success，合并入 `fix/cnnc-new-portal-auth-20261207`。
- **生产部署**：2026-12-13T21:43:46+08:00，`cnnc-prod-runtime` HEAD = `3cd39ee…`，worktree clean；
  部署前 HEAD = `06e95fc…`。
- **新备份目录**：`E:\.A中核运维\_release_backups\final-recovery-20261213-213656`
  （21 文件 / 1.5MB：`PREFLIGHT.json`、`DEPLOY.json`、`ROLLBACK.ps1`+`ROLLBACK.md`、
  `sqlite\state.sqlite3` + sha256 清单、`model-env-fingerprint.json`、9 个 CNNC task XML、进程/health）。
  `ROLLBACK.ps1` 默认 dry-run、`-Execute` 才执行：`git reset --hard 06e95fc` + 恢复
  `TITLE_MATCH_MODEL_MAX_CONCURRENCY=12`（API Key 不动）+ 重启 Dashboard + `/health` 轮询。
  部署后 dry-run 通过。
- **配置对齐**：`data/model.env` 仅改 `TITLE_MATCH_MODEL_MAX_CONCURRENCY: 12 -> 256`
  （sha256 `91ACAE77…`，API Key 未动/未记录）。
- **部署后 probe（真实生产代码树）**：`IMPORT_OK 256`；
  `model_config_effective {"effective_concurrency":256,"tuning_concurrency":256,
  "policy_max_concurrency":256,"provider_quota":null,"policy":"attributes_binary_v1",
  "concurrency_notes":[]}`（误导性的 12 已消失）。
- **Dashboard**：`/health status=ok`（重启后 90s 内恢复）；`CNNC-PriceAudit-Incremental`
  nextRun=2026-12-14 09:00。
- **生产手动 shadow tick（1 次，受控验证，21:44）**：真实生产日志
  `model_config_effective … effective_concurrency=256 … tuning_concurrency=256`；
  `auth-preflight: SSO_LOGIN_REQUIRED`；结果 `outcome=FAILED`、
  `error_type=CnncAuthError(SSO_LOGIN_REQUIRED)`、`detail_auth_unavailable=1`、
  `detail_requests=0`、`model_attempts=0`、`mode=shadow`——**fail-closed、无伪造成功、未消耗 MODEL**；
  运行目录 `runtime\incremental_price_audit\2026-12-13`（周日受控验证批次，保留不删）。
- **当前认证状态**：`SSO_LOGIN_REQUIRED`，`login_required=true`，token obtained_at=`2026-12-11T01:20:30Z`
  → 仍等待 §10.2 的唯一人工登录。
- **真实业务验证（DETAIL/MODEL/招商局/出表）**：**NOT_VERIFIED**——需人工登录后由下一个自然
  tick（2026-12-14 09:00 起）自动续跑；届时按 §10.2 只读核对 `model_config_effective` 与
  `daily_status.json` 的 detail/model 计数。
- **完整 pytest**：5289 passed / 8 failed / 10 skipped / 1 xfailed（21:57）；8 失败经基线复核
  非本轮回归（见 §6）。
- **本报告的本次更新**：docs-only 提交，不改变生产代码；生产代码仍为 `3cd39ee…` 合并内容。

### 10.4 认证恢复前的生产运行期证据（2026-12-13 22:00）

在认证仍失效、等待 §10.2 人工登录的窗口内，补充 3 项只读/受控验证：

1. **跨日 pause fail-open 修复在生产生效**（只读日志 + 暂停文件）
   - 修复前旧代码：`2026-12-12` 预爬 1440 次扫描中 `cnnc_auth_blocked=False` **924** 次；
     `2026-12-13` 部署前（21:43 之前）`False` **743** 次；日志反复
     `prewarm auth pause from business_date=2026-12-11 is stale ... latch ignored`。
   - 部署后：21:43:32 按**当日**重新武装 `paused=true, reason=auth_rejected,
     business_date=2026-12-13`；部署后 20 次扫描 `cnnc_auth_blocked=True` **20** 次、
     `False` **0** 次，除武装当次外 `detail_enabled=False`，单轮 5–12 秒退出。
   - 结论：认证失效期间预爬不再 fail-open 循环请求 CNNC；未提高 DETAIL 频率。
     证据：`_run\cnnc-final-20261213\post-login\prewarm-failopen-evidence.md`。
2. **部署产物行为离线核验（生产代码树，无网络、无生产数据写）**：9/9 通过 ——
   瞬时/死凭证双分类、wrapper `status` 持久化、排除词表 ⊆ `CnncAuthStatus`、跨日 pause 可重新武装
   （临时目录）、启动日志 `effective/tuning/policy=256`、`_config_for_policy`=256、
   TickConfig seed helper 保持 tuning 值。
3. **人工恢复入口在线**：`GET /dashboard/api/cnnc-auth/status` 返回
   `SSO_LOGIN_REQUIRED, login_required=true, cooldown_remaining_seconds=0`，
   `last_manual_recovery` 为 2026-12-07 的成功记录；Dashboard 提供
   `POST /api/cnnc-auth/login`（`--login-and-recover --persistent`）。登录后验证脚本
   `_run\cnnc-final-20261213\post-login\post-login-verify.ps1` 已就绪并通过 dry-run
   （当前退出码 3 = 登录态未恢复，不会误跑 tick）。

### 10.5 未完成/风险（不扩大项目范围）

1. 无服务账号/长期 token，8h TTL 决定了“每日至少一次人工重登”是产品约束；建议向中核申请长期凭证。
2. `detail_auth_unavailable` 是“最近一次 tick”语义，不是当日累计（可读性风险，未改名以免破坏看板）。
3. 认证失败事件目前只写 state，不写 ledger（可观测性改进项，未做）。
4. `AUTH_OUTAGE_EXCLUDED_STATUSES` 采用字符串字面量 + 枚举子集测试锁定；若 provider 新增状态需同步。
5. `customer_prewarm` 旁路复用 batch bridge 但未接 `read_stats`，其 3 路并发无计数证据。
6. Provider 真实并发/429/RPM 仍需授权隔离实测；`LIVE_PROVIDER_NOT_VERIFIED` 保持。
7. 生产 MODEL QPS/P50/P95 无内置指标；本轮仅 loopback 实验台数据。
8. 任务碎片化（10K→385 任务）、SQLite 每行 3 事务、Workbook 生成耗时仍未优化/未实测。

## 11. 证据索引

- 生产日志：`cnnc-ops-agent\runtime\incremental_price_audit\scheduler_logs\2026-12-04..2026-12-11.log`
- 生产状态：`...\runtime\incremental_price_audit\2026-12-11\daily_status.json`、`BATCH_STATE.md`
- 认证：`cnnc-prod-runtime\data\cnnc_auth_state.json`、`cnnc_auth_ledger.jsonl`、
  `cnnc_curl_refresh_result.json`、`auth_curl_guard.json`、`customer_prewarm_auth_pause.json`
- 备份：`_release_backups\issue55-prod-20261211-190917`（DEPLOY/PREFLIGHT/RESTART/task-xml/sqlite/patches）
- 本地证据：`_run\cnnc-final-20261213\`（四个调查 findings、concurrency-lab 两个 sweep JSON/MD）
- 代码：`app/services/cnnc_auth_outage.py`、`app/services/customer_prewarm_auth_pause.py`、
  `app/services/incremental_audit_runtime.py`、`app/services/same_product_match_policy.py`、
  `app/workflows/incremental_price_audit.py`、`scripts/cnnc_auth_core.py`
- 测试：`tests/test_auth_outage_attempts.py`、`tests/test_customer_prewarm_auth_pause.py`、
  `tests/test_issue55_detail_auth_propagation.py`、`tests/test_issue55_model_concurrency.py`、
  `tests/test_model_scheduler_gate.py`
