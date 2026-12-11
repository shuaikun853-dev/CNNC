# Issue #55 / PR #56 最终稳定性收口报告（2026-12-11）

- 仓库：`shuaikun853-dev/CNNC`
- 工作树：`E:\.A中核运维\cnnc-throughput-stability-20261210`
- 分支：`fix/cnnc-throughput-stability-20261210`
- 修复前 HEAD：`b3976e2ff9ca93eb049f410c54b43ae709932bd5`
- PR #56：**OPEN / DRAFT**；Issue #55：已关闭
- 本轮授权：**无 commit / push / PR 修改 / 合并 / 部署**
- 工作区状态：保留上一轮未提交修改 + 本轮新增修改，全部留在本地等待验收
- 证据目录：`_run/issue55-final-20261211/`（未跟踪）
- 本轮性质：只收口三个稳定性边界，不重新治理 CNNC，不改已验收业务逻辑

## 0. 结论摘要

| 边界 | 修复前 | 修复后 |
|---|---|---|
| Provider 配额 | 每个进程按自己的 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` 扫描槽位；A=2、B=4 时合计可达 4 | 每个 Provider scope 只有一个权威 `provider_quota.json`；显式值不一致 fail closed，未显式设置则采用共享值；不会自动扩大 |
| 生产入口槽位池 | 不同 runtime root / 自定义 run dir 可能各自建池；不同日期无独立池但 Provider 未分作用域 | 权威协调根 + Provider 作用域目录；业务日期不分裂；env 与 scoped root 冲突 fail closed；不同 Provider 独立；Windows 大小写/`..`/junction/symlink 归一化 |
| 审计锁超时 | 等待 10 s 后降级为**无锁写共享 JSONL**，跨进程丢行风险回归 | 超时/锁不可用时**不再写共享 JSONL**，写进程唯一 spill 文件；锁恢复后合并；记录可解析、可识别、可恢复、进程被杀不丢 |
| 审查修复 | — | quota/config 失败不再 terminal 行；spill 读失败不删记录；首次初始化使用两阶段 marker；槽位泄漏防御；错误 URL 不落秘密 |

本轮代码修复 **通过** 真实子进程测试、目标回归与全量回归（见 §4）。生产 gate 尚未部署，真实 Provider / 真实招商局 / 生产库仍未验证；`LIVE_PROVIDER_NOT_VERIFIED` 保持不变。

## 1. 修复内容

### 1.1 P1：Provider 配额不一致（最高优先级）

**修复前的问题**

`ModelExecutionGate._global_limit` 在进程启动时按本进程的
`TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` 解析，`_acquire_global_slot` 只扫描
`0..本地配额-1` 的槽位。A 配 2、B 配 4 时，A 占 0/1、B 占 2/3，Provider 合计在途 = 4，
超过约定上限 2。不同进程的环境变量无法被强制一致。

**为什么会发生**

- 槽位目录是共享的，但“槽位数/扫描上界”是进程本地状态；
- 没有跨进程的权威配额文档；
- 首次初始化没有跨进程原子性，后续进程也不核对；
- 旧实现只在配额目录不可写时退回进程内 bound，等于允许超发。

**修改了哪些代码**

`app/services/model_execution_gate.py`：

- 新增 `ProviderQuotaMismatch / ProviderQuotaUpdateBusy / ProviderQuotaUnavailable /
  ProviderQuotaStateError / ModelGateConfigurationError`；
- `provider_scope_identity()`：规范化 base URL（去 userinfo/query/fragment，默认端口归一）
  + model + 可选非秘密 `CNNC_MODEL_PROVIDER_ACCOUNT_LABEL`；URL 不可解析时只存
  `unparsed-<sha256 前缀>`，不落原始字符串；
- 每个 scope 的 `<coordination root>/_model_gate/<scope-slug>/provider_quota.json`，
  字段 `schema_version/provider_scope/quota/generation/created_at/updated_at/updated_by_pid/source`，
  原子写（临时文件 + `os.replace` + 一次 fsync），**不含 API Key/Cookie/Token**；
- 首次初始化：`provider_quota.lock` 控制锁内读/建/写；低于 256 的显式配额先探测在途槽位，
  再用两阶段 `provider_quota.updating.json` marker 二次探测，全部空闲才写文档；
- 后续进程：本地显式值必须等于文档；未显式设置则采用文档；不等立即
  `ProviderQuotaMismatch` fail closed，绝不自动扩大；
- 正常 admission 只读文档 + 取槽位，再复核 `generation/quota`/marker；变化则释放重试，
  不把每次 admission 串行化；
- `set_provider_quota()`：明确的更新规则——停止该 scope 的模型入口、无在途槽位、控制锁内
  写 marker、二次探测、`generation + 1` 原子替换；崩溃遗留 marker 由下一个控制锁持有者清理；
- 控制锁/槽位锁都由 `ProcessLock`（Windows `msvcrt` / POSIX `fcntl`）承载，进程退出/被杀由 OS 释放。

`app/services/incremental_audit_runtime.py`：

- `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` 纳入 `data/model.env` 的 tuning 读取；
- `_resolve_effective_model_config` 把非秘密配额导出到进程环境，`model_config_effective` 增加
  `provider_quota` / `provider_quota_source`；
- `recover-model` 也调用 `_export_provider_quota_environment()`，与 tick 作出同样的显式声明；
- 非法配额按 `RuntimeConfigurationError` 启动失败，不静默 clamp。

`scripts/audit_saas_excel_file.py`：`_load_env_file` 接受该非秘密配额键。

**修复后如何工作**

1. 首个显式配额进程在控制锁内原子创建文档；
2. 后续进程读文档核对：相等通过；未声明采用；不等 fail closed；
3. 未声明配额的进程和显式进程共用同一个文档决定的槽位数；
4. 变更走 `set_provider_quota()`，在途槽位存在时拒绝；旧值进程下一次 admission fail closed，
   重启后使用新值；
5. 崩溃不会永久锁死：OS 释放锁，stale marker 可清理。

**是否改变原有业务行为**

- 一致配置下行为不变（并发上限仍是 `min(本地 bound, 权威配额, 256)`，429/熔断/ramp 不变）；
- 不一致配置从“静默超发”改为“显式失败”，这是任务要求的安全行为变化；
- 协调目录不可写从“退回进程内 bound”改为 fail closed（见 §6 风险）；
- 未设置任何显式配额时仍是 256 硬上限，生产当前状态不变。

### 1.2 P2：所有生产入口共用同一个并发名额池

**修复前的问题**

- 槽位目录由 `default_runtime_root()` 或 run dir 父目录决定；scope 的 run dir 在部署 root
  之外时会使用另一个 `_model_gate`；
- 所有 Provider 共用一个大池，两个不同 Provider 会错误互相占槽；
- env runtime root 与 CLI `--runtime-root` 不一致时没有 fail-closed；
- 业务日期虽未进入旧路径，但不同启动方式/checkout 仍可能分裂。

**为什么会发生**

旧实现把“测试隔离”与“生产协调根”混在同一个 run-dir 推断里，且没有 Provider 作用域；
没有显式跨部署协调根；没有路径归一化与冲突检测。

**修改了哪些代码**

`app/services/model_execution_gate.py`：

- `_model_gate_root()` 优先级：`CNNC_MODEL_GATE_ROOT` > `CNNC_MODEL_RUNTIME_ROOT` >
  scope run dir 的部署根（business date 目录取父目录）> 项目 runtime；
- env root 与 scoped root 不一致 → `ModelGateConfigurationError` fail closed，不静默建第二个池；
- `_model_gate_slot_dir()` 路径为 `<coordination root>/_model_gate/<provider-scope>/`，
  业务日期不进入路径；不同 Provider 完全隔离；
- `_normalised_path()`/`_path_key()`：`os.path.realpath` + 剥离 Windows `\\?\` + `normcase`，
  覆盖大小写、`..`、junction、symlink 别名。

`scripts/scheduler_e_environment.ps1`：导出 `CNNC_MODEL_RUNTIME_ROOT=$RuntimeRoot`，覆盖 scheduler
子进程的 scoped/unscoped 模型入口。CLI 不在进程内永久改写 env（`main()` 也会被测试/嵌入式调用，
永久写 env 会跨调用泄漏）；自定义 `--runtime-root` 的人工命令必须显式设置同一 env 或
`CNNC_MODEL_GATE_ROOT`。

**修复后如何工作**

- 同一部署根下的 tick、closeout、recover-model、work_01 文件入口、JSON API、Dashboard
  使用同一个协调根与同一个 Provider scope 槽位目录；
- D1/D2 业务日期共享同一池；
- 两个 Provider 各自独立池/独立配额文档；
- 两个显式部署根可用 `CNNC_MODEL_GATE_ROOT` 统一；未统一时属于不同部署，见 §6 风险；
- 协调根不可写/不可锁时 fail closed，不再用进程内 bound 超发。

**是否改变原有业务行为**

一致部署下并发上限不变；不同 Provider 不再错误互相占槽；root 冲突/协调目录故障从静默
降级改为显式失败。生产 scheduler/Dashboard/默认入口已核对为同一 root（见 §2）。

### 1.3 P3：审计日志锁超时

**修复前的问题**

`_append_audit` 等待 `<audit>.lock` 最多 10 s；超时后打印
`model_gate_audit_lock_timeout` 并**无锁写共享 JSONL**。两个进程仍可能同时写同一文件，
Windows `O_APPEND` 跨 handle 非原子，上一轮修掉的跨进程丢行/截断风险重新出现。

**为什么会发生**

旧实现把“审计不能失败业务”误解为“锁失败也要写共享文件”，没有备用持久化路径；
10 s 等待只限制了时间，没有阻止无锁写。

**修改了哪些代码**

`app/services/model_execution_gate.py`：

- `_acquire_audit_process_lock()` 超时/不可用时抛 `_AuditLockUnavailable(reason)`，不再返回
  `None` 让调用方无锁写；
- 新增 `<audit>.spill/` 目录与进程唯一
  `spill_<pid>_<process-token>_<ns>.jsonl`；每行完整 JSON，附加
  `audit_spill=true`、`audit_spill_reason`、`audit_spill_file`；
- stderr 打印 `model_gate_audit_spill path=... reason=... spill=...`，降级事件可识别；
- 同一进程超时后进入 `AUDIT_LOCK_DEGRADED_COOLDOWN_SECONDS` 冷却，后续记录直接 spill，
  不会每个线程重复等 10 s；
- 正常追加成功时先合并本进程 spill；`recover_spilled_audit(audit_path)` 在共享锁内合并
  崩溃/其他进程遗留 spill；活跃 writer 的 owner lock 仍被持有时跳过；
- 读失败保留 `.jsonl` 并计入 `read_failed_files`；追加失败改名为 `.failed.<ns>`；
  已合并但删除失败改名为 `.recovered.<ns>`；不可解析尾行改名为 `.corrupt.<ns>`；
  这些文件不再被自动扫描，避免重复追加；
- spill 每条只 `flush`，无 per-record `fsync`；正常路径/JSONL 字段不变；无新日志框架。

**修复后如何工作**

- 正常：共享 JSONL + `<audit>.lock`，与旧格式一致；
- 超时：业务调用继续完成，共享 JSONL **零写入**，记录进 spill；
- 锁释放：下一次成功追加或显式 recovery 合并；
- 进程被杀：spill 文件保留，owner lock 由 OS 释放，recovery 可合并；
- 审计任何异常都不向模型业务抛出。

**是否改变原有业务行为**

模型成功/失败语义不变；审计正常格式不变；异常锁场景从“可能丢行”改为“有界延迟 + 可恢复
spill”。首次锁超时在本轮初版仍等待 10 s；同日生产收口复核后已下调为 **0.5 s**（见 §1.3.1）。

### 1.3.1 生产收口轮调整：审计锁等待 10 s → 0.5 s

实测 10 s 锁等待会让一次模型调用端到端耗时 10.14 s（§3.4），而单次 JSONL 追加只持锁数毫秒；
任务要求“日志锁等待不能让模型业务请求无意义地阻塞十几秒”。因此：

- `AUDIT_APPEND_LOCK_TIMEOUT_SECONDS` 从 `10.0` 下调为 `0.5`；
- 超时后行为不变：**不写共享 JSONL**，写进程唯一 spill，下一成功追加或
  `recover_spilled_audit()` 合并；degraded cooldown 仍避免每个线程重复等待；
- `recover_spilled_audit()` 的运维默认等锁时间保持 10 s，不与模型热路径共用 0.5 s；
- tick/closeout/recover-model 的 `model_scope` 退出时做一次 0.5 s 有界 best-effort recovery，
  正常结束的运行不会把可恢复 spill 留到人工处理；失败只打印计数，不影响业务；
- 独立 Standards 复核补充：`ProviderQuotaUpdateBusy` 纳入 tick 行级 retryable；
  `set_provider_quota()` 在无法解析 Provider scope 时 fail closed（不写空 scope 假文档）；
  跨进程测试同时清理 `CNNC_MODEL_GATE_ROOT`/account label；spill owner lock 在读写失败时
  保留并显式释放，避免误删活跃证明；
- 测试改为 `test_model_call_does_not_wait_ten_seconds_for_a_wedged_audit_lock`，断言业务成功、
  端到端 < 2 s、主 JSONL 0 行、spill 1 行且可恢复。RED 实测 10.148 s，GREEN 后整套 spill
  测试 8 passed（7.18 s），加新增 scope-exit recovery 用例后 9 passed。

### 1.4 独立审查后的补充修复

- **quota/config 失败不再 terminal**：`app/workflows/incremental_price_audit.py`
  `_is_retryable_model_failure` 纳入 `ModelGateConfigurationError / ProviderQuotaMismatch /
  ProviderQuotaStateError / ProviderQuotaUnavailable`，避免 10K tick 已 claim 行被永久
  terminal fail；运维修正配置/重启后继续。
- **spill 读失败不静默删除**：`_read_spill_lines` 读失败改为抛 `OSError`，drain/recovery
  保留文件并打印 `model_gate_audit_spill_read_failed`；新增真实 recovery 读失败测试。
- **首次初始化两阶段 marker**：`_ensure_shared_quota` 低于 256 的首次创建也写
  `provider_quota.updating.json`、二次探测后才落文档，关闭“quota-less 进程在首次 probe 后
  拿槽位”的过发窗口；新增 marker 存在性测试。
- **槽位泄漏防御**：post-acquire 校验异常时显式释放槽位。
- **错误 URL 不落秘密**：不可解析 URL 只存 `unparsed-<sha256 前缀>`，新增测试断言原始秘密
  不出现在 `provider_quota.json`。
- **测试健壮性**：子进程结果读取加超时 watchdog；quota 2+2 测试改为 barrier + 每进程 1 槽
  + 第三进程超时，消除竞态 flake；补真实 junction/symlink/大小写/`..` 与生产入口 root 一致性测试。

## 2. 生产入口调查表（代码 + 部署配置证据）

生产 Provider scope（`cnnc-prod-runtime\data\model.env` 的非秘密 base URL/model）：
`https://ark.cn-beijing.volces.com/api/v3/chat/completions` +
`doubao-seed-2-0-mini-260428`；scope slug `f128858de9a31b1b`；account label 未设置。
生产 `data/model.env` **没有** Provider 配额键，因此共享文档尚未创建，当前上限 256。

| 入口 | 启动方式 | Python 进程 | runtime root | Provider 作用域 | 槽位目录 |
|---|---|---|---|---|---|
| 增量 Tick / closeout | Task Scheduler `CNNC-PriceAudit-Incremental`（`IgnoreNew`、`PT32M`）→ PowerShell wrapper → `python scripts\incremental_price_audit.py tick/closeout` | 每轮独立 | `E:\.A中核运维\cnnc-prod-runtime\runtime\incremental_price_audit` | 生产 scope（tick 从 `data\model.env` 加载/导出） | `...\runtime\incremental_price_audit\_model_gate\f128858de9a31b1b` |
| work_01 文件入口 | 人工 `python scripts\audit_saas_excel_file.py --use-model`（从 prod repo） | 独立 | 同一默认 root | 生产 scope（脚本加载 `data\model.env`） | 同上 |
| recover-model | 人工 `python scripts\incremental_price_audit.py recover-model`（从 prod repo） | 独立 | 同一 root（CLI 默认 + env 对齐） | 生产 scope | 同上 |
| Dashboard API | Task Scheduler `CNNC-Dashboard-ReadOnly` → `pythonw scripts\dashboard_service_guard.py serve --repo-root cnnc-prod-runtime` | 常驻 uvicorn | 同一默认 root（`__file__` 定位） | **UNKNOWN**：服务环境无法只读核对；与 model.env 一致则同 scope，未配置则 adapter 在 gate 前 fail closed | scope 一致则同上；否则独立 scope（不会与 tick 错配超发） |
| JSON API 文件入口 | 人工 `python scripts\audit_saas_json_file.py`（固定 `use_model=True`） | 独立 | 从 prod repo 启动为同一默认 root；其他 checkout 不同 | **UNKNOWN**：来自 shell；未加载 model.env 时未声明 → 采用共享文档 | scope/root 一致则同上；否则独立池（§6 风险 1） |
| 不同业务日期 | 同上，`run_dir=<root>/<date>` | 独立 | 同一 root | 同上 | 同上（日期不进入路径） |
| 其他 in-tree 模型入口 | 仅 `adapter` 调用者；`finalize` 用预计算结果 0 次 HTTP；容量实验离线 | 独立/离线 | 见代码 | 见代码 | 见代码 |

**调度证据**：`CNNC-PriceAudit-Incremental` action 指向 `cnnc-prod-runtime`，
`-RuntimeRoot ...\runtime\incremental_price_audit`；`CNNC-Dashboard-ReadOnly` 从同一 prod repo
启动；其余 `CNNC-*` 任务不被调度为模型入口。计划任务自身 `IgnoreNew` 只互斥同一任务，
不能替代跨入口槽位。生产部署树 HEAD `49bcd0d` 早于本 PR 的 gate，运行目录没有
`_model_gate`/`model_call_audit.jsonl` 产物，**部署后证据尚未产生**。

## 3. 多进程证据（真实子进程，非线程模拟）

证据文件：`_run/issue55-final-20261211/MULTIPROCESS_EVIDENCE.json`
（运行脚本 `_run/issue55-final-20261211/evidence_multiprocess.py`）。

### 3.1 同一 scope、配额 2 + 2，真实模型调用

- 子进程数：2；PIDs `6072`、`33544`；每个进程显式配额 2；
- runtime root：`_run/issue55-final-20261211/evidence-4004/quota2-runtime`；
- Provider scope：loopback `http://127.0.0.1:11509/v1/chat/completions` +
  `cross-process-fake-model`（合成 key，非真实 Provider）；
- 槽位目录：`...\quota2-runtime\_model_gate\314e1bf5c5d1a61f`；
- 每进程 3 次并发模型调用，共 6 次；
- Provider 实测峰值：**2**（不是 4，也不是 1）；6 次结果均 `SAME`；
- 配额文档：`quota=2`、`generation=1`、`source=process-start`、无秘密字段。

### 3.2 A=2 权威，B=4 不一致

- A 先建文档并持有 1 槽；B 试图 `begin_call`：`held=0`，
  `error=ProviderQuotaMismatch`，消息明确“configured for 4 but authoritative shared quota is 2”；
- 反向 A=4/B=2 同样是 `ProviderQuotaMismatch`（测试覆盖，见 §3.5）。

### 3.3 进程占槽后被 kill

- victim 持 2/2 槽，被 kill；reclaimer 立即重新取得 `held=2`，无永久锁死。

### 3.4 审计锁持有 > 10 s（调整前基线测量）

- 持锁子进程占住 `<audit>.lock`；父进程模型调用结果 `SAME`；
- 端到端耗时 **10.14 s**（有界 10 s 锁等待，非无限阻塞）；
- recovery 前共享 JSONL：**0 行**（证明没有无锁写）；
- spill：1 个文件、1 行、`reason=lock_timeout`、可独立 JSON 解析；
- 释放锁后 `recover_spilled_audit`：`recovered_records=1`、`remaining_files=0`；
- recovery 后主 JSONL：1 行，source=`evidence-wedged-audit`。

### 3.5 测试矩阵（真实子进程）

| 测试 | 断言 |
|---|---|
| `test_two_processes_with_quota_two_share_exactly_two_slots` | barrier 两进程各 1 槽；第三进程 `ModelSlotTimeout`；总数 ≤2 |
| `test_higher_local_quota_is_rejected_when_shared_quota_is_lower` | A=2/B=4 → `ProviderQuotaMismatch`，held=0 |
| `test_lower_local_quota_is_rejected_when_shared_quota_is_higher` | A=4/B=2 → `ProviderQuotaMismatch`，held=0 |
| `test_simultaneous_start_creates_one_quota_document` | 两进程同时初始化 → 一个文档、quota=2、gen=1 |
| `test_simultaneous_different_quotas_have_exactly_one_winner` | 2/4 同时 → 恰好 1 winner + 1 mismatch |
| `test_crashed_slot_holder_does_not_leak_a_slot` | kill 后立即可复用 |
| `test_crashed_control_lock_holder_does_not_lock_the_pool` | 控制锁持有者 kill 后可初始化 |
| `test_stale_quota_marker_does_not_lock_the_pool` | stale marker 被清理 |
| `test_different_providers_do_not_share_the_same_pool` | 两 Provider 两文档、互不占槽 |
| `test_business_dates_share_one_pool` | 3 日期共享 2 槽 |
| `test_conflicting_runtime_root_and_scope_root_fail_closed` | root 冲突 fail closed |
| `test_explicit_gate_root_unifies_independent_runtime_roots` | `CNNC_MODEL_GATE_ROOT` 统一两 root，总数 2 |
| `test_production_entry_roots_are_identical` | tick/文件/API 默认入口同一 root |
| `test_junction_alias_resolves_to_same_slot_directory` | junction/大小写/symlink/`..` 同一目录 |
| `test_quota_update_requires_quiescence_and_bumps_generation` | 在途拒绝；更新 gen+1 |
| `test_stale_local_quota_after_update_fails_closed` | 旧值 fail closed |
| `test_first_init_uses_two_phase_marker` | 首次初始化写 marker |
| `test_quota_gate_failures_are_retryable_not_terminal` | 行级错误 retryable |
| `test_malformed_provider_url_never_persists_raw_secret` | 原始 URL 秘密不落文档 |
| `test_lock_timeout_spills_and_never_touches_shared_jsonl` | 主 JSONL 0 行 + spill 1 行 |
| `test_model_call_does_not_wait_ten_seconds_for_a_wedged_audit_lock` | 业务成功 + 0.5 s 有界 + 可恢复（原 10 s 版本已作废） |
| `test_killed_process_spill_survives_and_is_recoverable` | kill 后 spill 3 行可恢复 |
| `test_two_processes_use_distinct_spill_files_and_all_lines_survive` | 2 文件/4 行不覆盖 |
| `test_recovery_skips_a_live_spill_writer` | 活跃 writer 跳过，kill 后恢复 |
| `test_recovery_preserves_spill_when_read_fails` | 读失败保留文件 + 计数 |
| `test_degraded_cooldown_prevents_repeated_lock_stalls` | 第二次不再重复等锁 |
| `test_normal_appends_keep_path_format_and_never_spill` | 正常路径/格式不变 |

## 4. 回归结果（本轮实测，不引用上一轮数字）

环境：Windows PowerShell 5.1（本机未安装 PowerShell 7.4.6），Python 3.14.5，UTF-8，
`TEMP/TMP` 指向 E 盘；未调用真实 Provider/招商局/生产库。

| 检查 | 命令（摘要） | 结果 |
|---|---|---|
| 新多进程测试 | `pytest tests/test_issue55_quota_authority.py tests/test_issue55_audit_spill.py tests/test_issue55_model_cross_process.py -q` | **34 passed in 43.61s**（quota 21 + audit 8 + cross 5） |
| MODEL 并发/持久化/调度门禁 | `pytest tests/test_issue55_model_concurrency.py tests/test_issue55_model_persistence.py tests/test_model_scheduler_gate.py -q` | 通过（含于下方 615 passed） |
| 容量契约/相关工作流 | `pytest tests/capacity tests/test_incremental_price_audit.py tests/test_work_01_saas_approval_json_audit.py -q` | 通过（含于下方 615 passed） |
| 最终目标回归 | `pytest`（11 个文件/目录，见 `FINAL_TARGETED2.log`） | **615 passed in 262.58s** |
| 全量 pytest | `python -B -m pytest -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-issue55-final3 --timeout=900 --timeout-method=thread` | **7 failed（全部为缺失 PowerShell 7 的既有环境失败，干净基线复现）、5268 passed、10 skipped、1 xfailed，1637.48s**（见 `FULL_SUITE_FINAL2.log`） |
| compileall | `python -B -m compileall -q <changed .py>` | exit 0 |
| PowerShell Parser | `Parser::ParseFile(scripts\scheduler_e_environment.ps1)` | `PS1_PARSE_OK` |
| Dashboard JS | `node tests\js\run_dashboard_js_tests.js` | `ALL PASS` |
| YAML | `yaml.safe_load(.github/workflows/critical-safety-tests.yml)` | `YAML_OK` |
| diff 空白 | `git diff --check` | exit 0 |
| Secret Scan | 见 §4.2 | 20 files / 0 hits |
| Windows 多进程 | 本报告 §3 + `pytest` 真实子进程 | 通过 |

### 4.1 失败分类（第一次全量 + 干净基线）

第一次全量：`12 failed, 5263 passed, 10 skipped, 1 xfailed`。逐条分类：

- **5 个新增失败**：`test_issue55_audit_spill.py::test_model_call_completes_when_lock_is_wedged_for_ten_seconds`、
  `test_issue55_model_persistence.py` 2 个、`test_model_scheduler_gate.py` 2 个。根因是本轮把
  `scripts/incremental_price_audit.py main()` 里的 `os.environ["CNNC_MODEL_RUNTIME_ROOT"]` 写成永久
  进程 env，测试进程复用后泄漏到后续 `model_scope(run_dir=...)`，触发
  `ModelGateConfigurationError`；另有一个子进程因此未发出 HTTP。已移除该进程内永久写入
  （scheduler wrapper 仍导出 env；scoped 调用自带 run_dir），5 个用精确 node id 重跑
  `5 passed in 15.98s`。
- **7 个既有环境失败**：`tests/test_runtime_artifact_retention.py` 的 3 个
  `test_scheduler_preview_has_no_files_or_environment_setup[...]` + 4 个
  `test_scheduler_summary_recovers_missing_partial_and_deduplicates[...]`。根因是本机未安装
  PowerShell 7（`shutil.which("pwsh") is None` / `subprocess` 收到 `None` 可执行文件），不是代码缺陷。
  已在干净基线 worktree（`git worktree add --detach b3976e2`，只读运行后删除）复现：
  `7 failed, 14 deselected in 14.33s`，失败原因完全相同（日志
  `_run/issue55-final-20261211/BASELINE_PWSH_FAILURES.log`）。未删除、未跳过任何失败测试。

最终全量重跑：`7 failed, 5268 passed, 10 skipped, 1 xfailed in 1637.48s`；7 个失败全部是上述
`pwsh` 缺失用例，5 个新增失败已消失。全量结果见 `FULL_SUITE_FINAL2.log`。

### 4.2 Secret Scan / 工作区保护

- 新增/修改文件扫描 20 个文本文件，`sk-`/`Bearer `/`AKIA`/`api_key=`/`token=`/`cookie`/
  长 hex 等模式 **0 hits**（日志 `SECRET_SCAN.log`）；仅测试合成串
  （`quota-authority-test-secret-never-persist`、`audit-spill-test-key-not-real`），无真实凭据；
- `provider_quota.json` 只含规范化 endpoint/model/account label/配额/时间/PID；
- 测试断言共享文档不含 API key/cookie/token；
- 未修改生产数据库、真实 Provider 配置、计划任务、DETAIL 行为；
- 未执行 `git reset --hard`、`git clean`、`git checkout` 覆盖用户修改、`git stash`；
- 未 commit / push / 合并 / 部署。

## 5. 独立审计（mattpocock/skills：Standards + Spec）

两个独立子代理基于 `b3976e2` + working tree 做只读审查；发现 Critical/Important 后已修复并
补充测试，随后要求同一独立 reviewer 复核修复项。

### 5.1 Standards Review

| 级别 | 发现 | 处理 |
|---|---|---|
| Important | 新 quota/config 失败被 `_is_retryable_model_failure` 归为 terminal | 已加入 retryable 列表 + 测试 |
| Minor | post-acquire 校验异常可能泄漏槽位 | 已 try/except 释放 |
| Minor | `recover_spilled_audit(timeout_seconds)` 未生效 | 已传入锁等待 |
| Minor | spill unlink 失败可能导致重复合并 | 已改为 `.recovered` 隔离 |
| Minor | 不可解析 URL 可能落原始秘密 | 已 hash fallback + 测试 |
| Minor | recovery 无操作入口 | 已在架构文档给出 `python -c` 一行 |
| Minor | 测试读子进程无超时 watchdog | 已加 `queue` + 超时 kill |
| Minor | 部分重复/quota 裸 int 校验 | 记录为 judgement call，未做无关重构 |

### 5.2 Spec Review

| 级别 | 发现 | 处理 |
|---|---|---|
| Critical | quota 2+2 测试竞态 flake | 已改 barrier + 每进程 1 槽 + 第三进程超时（复跑 5 次绿） |
| Critical | spill 读失败被当空并删除 | 已改为抛错、保留文件、计数、打印 |
| Important | 首次初始化无两阶段 marker | 已补 marker + 二次探测 + 测试 |
| Important | 生产入口表缺 runtime root/scope/slot 列 | 已补 §2 表（本报告 + 架构文档 §3.1） |
| Important | 大小写/junction/symlink 未实测 | 已补真实 junction/symlink/大小写测试 |
| Important | 生产入口共享仅文档、无执行断言 | 已补 `test_production_entry_roots_are_identical`；生产部署仍标记 NOT_VERIFIED |
| Minor | 同时初始化不能检测双写 | 已断言单文档/gen=1；双写检测受两阶段锁保护 |
| Minor | ambient provider quota 泄漏 | 已 delenv |
| Minor | pyc 二进制/容量文档 scope creep | pyc 已恢复；容量文档属上一轮未提交修改，未回滚 |
| Minor | `set_provider_quota` 无操作入口 | 架构文档给出 one-liner |

### 5.3 复核结论

- **Standards reviewer**：修复后复核 **PASS WITH MINOR**；无 Critical/Important 剩余。唯一残留是
  5 个 tracked `.pyc` 在测试/编译期间被重新生成，验收前已恢复（不进入最终 diff）。
- **Spec reviewer**：修复后复核 **PASS WITH MINOR**；6 项 Critical/Important 全部关闭，
  flaky 2+2 测试复跑 6/6 绿，spill 读失败/首次 marker/证据表/alias/生产入口 root 均有执行断言。
  残留 Minor：同时同值初始化的“双写”无法仅凭最终文档区分（控制锁 + 两阶段 marker 已从协议上
  排除）；`test_issue55_model_concurrency.py` 的 ambient quota 清理已加，但 reviewer 复核时
  尚未看到最后一处 autouse 级隔离（非阻塞）。
- 结论：**INDEPENDENT_REVIEW_PASSED = YES**（两个独立轴均无 Critical/Important 剩余）。

## 6. 风险清单

### 已解决

- 同一 Provider scope 的显式配额不一致导致合计超发；
- 不同 Provider 错误共用槽位/配额；
- 业务日期/不同启动方式导致独立池（同一部署根内）；
- env root 与 scoped root 冲突静默分裂；
- 审计锁超时无锁写共享 JSONL；
- 审计记录因锁超时丢失；
- 崩溃进程永久占槽/永久锁池；
- 崩溃 updater 的 marker 永久阻塞 admission；
- quota/config 失败把 10K tick 行永久 terminal；
- spill 读失败被当空删除；
- 首次初始化在 probe 后写入的过发窗口。

### 已验证（本地真实多进程/目标回归）

- 2 进程 × quota 2，Provider 峰值 = 2；
- A=2/B=4 与 A=4/B=2 均 fail closed；
- 同时初始化只有一个 quota 文档；
- kill 后槽位/控制锁可复用；
- 不同 Provider/不同日期/root 冲突/显式 gate root；
- Windows 大小写/`..`/junction/symlink；
- 10 s 锁超时：业务成功、主 JSONL 0 行、spill 可恢复；
- 全部 JSONL 行可独立解析；
- 256 硬上限、429 熔断、单探针、ramp、F2/F3/F4、招商局并发等既有测试通过；
- compileall / PS Parser / JS / YAML / diff check / secret scan。

### 尚未验证

- 真实 Provider 的配额、RPM、并发承载与 429 行为（`LIVE_PROVIDER_NOT_VERIFIED`）；
- 生产部署后的 gate 跨入口 PID/source 证据：生产树 `49bcd0d` 早于本 PR，`_model_gate` 尚未产生；
- Dashboard/JSON API 进程的实际模型环境（只读无法核对服务环境，表中标记 UNKNOWN）；
- 不同 checkout/不同 runtime root 且未设置 `CNNC_MODEL_GATE_ROOT` 的机器级统一；
- 网络文件系统/同步盘上的 `ProcessLock` 语义（生产假设本地 NTFS E:）；
- 真实生产负载下 quota 文档/槽位锁的额外文件 I/O 成本；
- 真实生产审计 spill 的日常恢复操作演练。

### 需要生产环境确认

1. 部署 PR #56 后，scheduler 子进程实际继承 `CNNC_MODEL_RUNTIME_ROOT`，且
   `<prod runtime>\_model_gate\<scope>\` 被创建；
2. 生产 `data/model.env` 是否设置/设置多少 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY`；
   设置后首个显式入口创建文档，其他入口显式值必须一致；
3. Dashboard 服务环境与 `audit_saas_json_file.py` shell 的模型变量/配额是否与 tick 一致；
4. 人工入口是否从 prod repo 启动，或显式设置同一 `CNNC_MODEL_RUNTIME_ROOT`/`CNNC_MODEL_GATE_ROOT`；
5. 审计 spill 恢复 runbook 在生产值班中演练一次；
6. 真实 Provider 峰值与 429/ramp 观测。

## 7. 最终状态

| 状态 | 结果 |
|---|---|
| CODE_FIXED | **YES** |
| TARGETED_TESTS_PASSED | **YES**（615 passed in 262.58s） |
| FULL_SUITE | **7 failed / 5268 passed / 10 skipped / 1 xfailed**；7 failed 全部为缺失 PowerShell 7 的既有环境失败，已在干净 `b3976e2` 基线复现，非本轮新增 |
| MULTIPROCESS_SAFE | **YES**（本地真实子进程；生产部署后未验证 → 见 §6） |
| PROVIDER_QUOTA_CONSISTENT | **YES**（代码/测试；生产实际 quota 未设置，共享上限 256） |
| AUDIT_LOG_SAFE | **YES**（代码/测试；生产值班 recovery 未演练） |
| INDEPENDENT_REVIEW_PASSED | **YES**（Standards + Spec 均 PASS WITH MINOR，无 Critical/Important） |
| CI_PASSED | **NOT_VERIFIED**（未 push，未触发 CI） |
| READY_FOR_PRODUCTION_INTEGRATION | **NO**（需先部署验证 + 确认生产 quota/Dashboard/人工入口；真实 Provider 未验证） |
| COMMITTED | **NO** |
| PUSHED | **NO** |
| MERGED | **NO** |
| DEPLOYED | **NO** |

## 8. 证据与文件清单

代码：

- `app/services/model_execution_gate.py`
- `app/services/incremental_audit_runtime.py`
- `app/workflows/incremental_price_audit.py`
- `scripts/incremental_price_audit.py`
- `scripts/audit_saas_excel_file.py`
- `scripts/scheduler_e_environment.ps1`

测试：

- `tests/test_issue55_quota_authority.py`（21）
- `tests/test_issue55_audit_spill.py`（8）
- `tests/test_issue55_model_cross_process.py`（5，root 契约更新）
- `tests/test_issue55_model_concurrency.py`（env 隔离）

文档/CI：

- `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md`
- `TESTING.md`
- `docs/runbooks/CAPACITY_10K.md`
- `docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md`
- `docs/runbooks/STEP_1_PRICE_AUDIT.md`
- `.github/workflows/critical-safety-tests.yml`（新增 2 个测试文件）
- `docs/audits/ISSUE55_FINAL_ACCEPTANCE_20261211.md`（历史说明）

证据（未跟踪）：

- `_run/issue55-final-20261211/MULTIPROCESS_EVIDENCE.json`
- `_run/issue55-final-20261211/MULTIPROCESS_EVIDENCE.log`
- `_run/issue55-final-20261211/FINAL_TARGETED2.log`
- `_run/issue55-final-20261211/FINAL_NEW_MULTIPROCESS.log`
- `_run/issue55-final-20261211/FULL_SUITE_FINAL2.log`
- `_run/issue55-final-20261211/BASELINE_PWSH_FAILURES.log`
- `_run/issue55-final-20261211/SECRET_SCAN.log`
- `_run/issue55-final-20261211/RED_*.log` / `GREEN*.log`（TDD 红绿轨迹）
- `_run/issue55-final-20261211/REVIEW_SPEC.md`
- 独立审查报告（本报告 §5 汇总；子代理只读，未改仓库）

## 9. 停止条件

本轮只完成上述三个稳定性边界与必要审查修复；**不再扩大治理范围**，等待用户验收。
未 commit/push/合并/部署，所有修改保留在本地 working tree。
