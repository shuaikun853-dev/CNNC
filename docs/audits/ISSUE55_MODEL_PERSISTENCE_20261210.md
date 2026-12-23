# Issue #55 P2 — MODEL 每次调用持久化开销：测量、错误分类与安全优化（2026-12-10）

本报告只记录**可复核的事实**，并明确区分「实测」「受控实验」「机制假设」「未验证」。
所有数字都来自本仓库 `tools/capacity_lab/persistence_profile.py`（可重复运行），
Provider 一律是本机 loopback 假 Provider，**没有对真实 Provider 发压**。

## 1. 结论摘要

| 结论 | 证据 |
|---|---|
| 上一轮「单次调用约 45–50 ms 客户端固定开销」**主因不是持久化**，而是**每个 worker 线程各建一次默认 TLS context**（本机 ~100–140 ms CPU/线程，256 线程 ≈ 27 s GIL 串行 CPU）。共用一个进程级 `ssl.SSLContext` 后，256 档 512 次调用从 **32~57 次错误 / 33.7 s / 14.2 QPS** 变为 **0 次错误 / 3.6 s / 140.5 QPS**。 | §6 受控 A/B：只改「共享/不共享 context」一项，28 错误/17.6 QPS → 0 错误/137.6 QPS；`tools/capacity_lab/real_concurrency.py` 1.0 s 延迟 256 档：0/512 错误、provider 观测在途 256 |
| 但**生产 tick 的主线程仍是真实的持久化瓶颈**：模型 batch size=1，每行 3 个 SQLite 事务（claim、renew_lease、complete）在主线程串行。本机实测组合序列 **49.9 ms/行（≈20.0 行/s）**，与上一轮「~20–22 calls/s」吻合。 | §5 SQLite 表 + 组合序列 |
| 已做 5 项**证据支持**的安全优化：WAL pragma 每库每进程只执行一次；429 breaker 决策无变化时不再 fsync 重写；`release_batch` 对自己刚创建的 claim 不再回读；进程级共享 TLS context（per-thread opener 仍保留）；**审计 JSONL 追加在进程内串行化**（修复本轮复现出的并发丢行缺陷）。 | §7（每项含优化前 RED 测试） |
| 优化后：breaker 稳态成功 **14.83 → 0.49 ms/次**；batch claim 生命周期 **29.00 → 2.82 ms/批**；tick 主线程组合序列 **49.9 → 38.2 ms/行**；gate+adapter 真实线程吞吐（32 并/320 次/0.25 s 延迟）**37.4 → 104.6 calls/s**；256 档 1.0 s 延迟 **0/512 错误**。 | §5、§6、§8 |
| **50 calls/s 只是实验参考，不是业务 SLO**。客户端（gate+adapter）路径在 32 并发/0.25 s 延迟已达 104.6 calls/s、256 并发/1.0 s 延迟 137.6–145.0 calls/s；但**生产 tick 主线程**仍受「每行 3 事务」限制约 26 行/s，该 3 事务调用点位于 `app/workflows/incremental_price_audit.py`（本轮另一任务所有，**未改**），因此不宣称生产 tick 已达 50 行/s。 | §9 |
| 256 档的 20/512（本轮复测 32/512、57/512）错误**全部**是连接阶段 `ECONNREFUSED`，Provider 一次都没收到请求（0/57），与持久化无关；受控 A/B 证明与「每线程重建 TLS context」强相关。 | §6 |
| 未改：并发上限 256、prompt、模型参数、解析、判定、contract hash、DETAIL/招商局行为、429 数学（open/ramp/probe/close）、SQLite 事务原子性、审计完整性。 | §10 |

## 2. 基线身份与环境

| 名称 | 值 |
|---|---|
| 工作树 | `E:\.A中核运维\cnnc-throughput-stability-20261210`（github.com/shuaikun853-dev/CNNC） |
| 分支 | `fix/cnnc-throughput-stability-20261210` |
| 轮次起点 HEAD | `82a8c352e980356952b4cb83906137359d9bea50` |
| `BASE_SHA` | `a4eb8c7ca32ab4d25c9e643e1a75d8a147962786` |
| Python | `E:\Python314\python.exe`（3.14.5，Windows） |
| 环境 | 临时文件/缓存全部重定向到 E 盘（`E:\_zcode_tmp`），不写 C 盘 |
| Provider | 本机 `127.0.0.1` loopback 假 Provider（真实线程、真实 socket）；`LIVE_PROVIDER_NOT_VERIFIED` |

本机 E 盘 I/O 很慢且抖动大（100 B fsync 中位 ~2.1 ms，p95 可达 3× 中位），
所以本文所有微基准都取 **median + p95**，并给出样本数与 warmup。

## 3. 测量方法

工具：`tools/capacity_lab/persistence_profile.py`（本轮新增，可重复运行）。

```powershell
Set-Location 'E:\.A中核运维\cnnc-throughput-stability-20261210'
$env:TEMP='E:\_zcode_tmp\temp'; $env:TMP='E:\_zcode_tmp\temp'; $env:PYTHONUTF8='1'
# 全量（微基准 + client e2e + cProfile + 256 档错误分类）
& E:\Python314\python.exe -B -m tools.capacity_lab.persistence_profile --mode all --label after
# 只跑其中一类
& E:\Python314\python.exe -B -m tools.capacity_lab.persistence_profile --mode micro --label micro
```

| 模块 | 测什么 | 方法 |
|---|---|---|
| `file_primitives` | ProcessLock 加解锁、原子 JSON+fsync+replace、JSONL append | 每项 warmup=3、samples=25，单次 `perf_counter`，取 median/p95 |
| `breaker` | `evaluate`（只读）、稳态 `record_success`（RMW）、`record_rate_limited`（开闸写）、probe close 周期；并统计 5 次调用内 `_atomic_write_json` 的实际次数 | 同上；另用计数 spy 证明「是否真的写盘」 |
| `audit` | 每次调用一行 call audit、每 batch 一行 batch audit | 同上 |
| `batch_claim` | 每 batch 的 `O_EXCL` claim 文件创建 + release 回读/删除 | 同上 |
| `sqlite` | 真实临时 SQLite 库上：connect/close、读写事务、renew_lease（已覆盖 / 强制延长）、per-row claim/complete/ensure、batch(8) claim/complete/ensure | 每项 warmup=3、samples=25；组合序列 = 三个中位数之和（生产模型 batch size=1） |
| `client_e2e` | 真实线程 + 生产 `ModelExecutionGate` + `title_match_model_adapter`：固定并发 32、320 次调用、Provider 延迟 0.25 s；按调用归因到 breaker/audit/claim/slot/HTTP/残差 | 每调用一份 `_CallStats`，用 contextvar 收集；`urllib.request.OpenerDirector.open` 计时归入 `http` |
| `cprofile` | 顺序 60 次调用的 `cProfile`，找 gate/adapter 边界之外的同步阻塞 | `pstats` 按 cumulative 排序 |
| `errors_256` | 256 并发、512 次调用、Provider 延迟 1.0 s；按异常类型/失败阶段/耗时/Provider 是否收到请求分类 | 假 Provider 记录收到的 `query-N` 索引；异常包装链（`ModelCallRetryExhaustedError.last_cause`、`URLError.reason`）逐层归类 |

说明：假 Provider 的 `HTTP/1.0` 单次交换、`request_queue_size=4096` 与
`tools/capacity_lab/real_concurrency.py` 一致；非 loopback base URL 会被拒绝。

## 4. 优化前（HEAD 82a8c35 + 本轮修改前的代码）测量

### 4.1 每项持久化开销（median / p95，ms/次）

| 项 | 优化前 median | p95 | 说明 |
|---|---:|---:|---|
| ProcessLock acquire/release | 2.40 | 4.95 | 429 breaker 写路径的进程锁 |
| 原子 JSON 写（fsync+replace） | 4.62 | 8.32 | breaker/claim 状态文件 |
| JSONL append（open+flush） | 1.60 | 5.22 | audit 行 |
| breaker `evaluate`（只读） | 0.74 | 10.45 | 每次调用必做一次 |
| breaker 稳态 `record_success`（RMW） | **14.83** | 36.60 | 每次健康调用都 fsync 重写（5/5 次） |
| breaker `record_rate_limited`（开闸） | 23.47 | 44.99 | 429 罕见路径 |
| breaker probe-close 周期 | 42.05 | 72.15 | 429 恢复路径 |
| call audit 行 | 1.98 | 3.31 | 每次调用一行 |
| batch audit 行 | 1.94 | 7.28 | 每 batch 一行 |
| batch claim 创建+release 周期 | **29.00** | 53.55 | 生产模型 batch=1 ⇒ 每行一次 |
| SQLite connect/close | 7.94 | 15.46 | 每事务一个新连接 |
| SQLite 读事务 | 7.75 | 19.21 | — |
| SQLite 写事务 | 8.80 | 19.84 | — |
| `renew_lease`（已覆盖） | 8.16 | 21.02 | 每行一次 |
| `renew_lease`（强制延长） | 9.13 | 15.50 | — |
| per-row `claim` | 20.87 | 30.52 | 主线程每行一次 |
| per-row `complete` | 20.87 | 36.24 | 主线程每行一次 |
| batch(8) `claim` | 22.54 | 42.63 | 已摊销 |
| batch(8) `complete` | 19.04 | 43.08 | 已摊销 |
| batch(8) `ensure` | 17.21 | 46.42 | 已摊销 |

**组合结论（tick 主线程，模型 batch size=1）**：
`claim + renew_lease + complete` = **49.90 ms/行 ⇒ 上限 ≈ 20.0 行/s**。
这与上一轮「稳态 ~20–22 calls/s、L=4.965 s 时可持在途 ~100–110」一致，
证明主线程 3 事务序列确实是生产 tick 的模型吞吐上限，而不是投影。

### 4.2 真实线程客户端路径 where-time-goes（32 并发 / 320 调用 / 0.25 s Provider 延迟）

| 指标 | 优化前 |
|---|---:|
| wall | 8.549 s |
| provider QPS | 37.43 |
| 错误 | 0 |
| provider 观测最大在途 | 32 |
| 每次调用平均总耗时 | 663.3 ms |

| 归因项 | 平均 ms/调用 | 占比 |
|---|---:|---:|
| `http`（含等 Provider 响应） | 481.84 | 72.6% |
| 残差（Python/解析/线程调度） | 47.43 | 7.2% |
| `breaker_record_success` | 45.21 | 6.8% |
| `batch_claim` | 32.01 | 4.8% |
| `batch_release` | 24.95 | 3.8% |
| `audit_append` | 17.44 | 2.6% |
| `breaker_evaluate` | 14.45 | 2.2% |
| `slot_wait` | 0.01 | 0.0% |

32 并发下持久化项被慢盘争用放大（微基准 14.8 ms 的 breaker 写在这里是 45.2 ms/调用）。
另外 `http` 里含每个线程首次调用建默认 TLS context 的 ~107 ms 一次性 CPU。

### 4.3 cProfile：gate/adapter 边界真实阻塞

顺序 60 次调用，`cProfile` cumulative 前 5：

| 函数 | calls | cumulative ms/call |
|---|---:|---:|
| `urllib/request.py:build_opener` | 1 | 107.50 |
| `urllib/request.py:__init__` | 1 | 106.13 |
| `http/client.py:_create_https_context` | 1 | 106.12 |
| `ssl.py:create_default_context` | 1 | 106.03 |
| `ssl.py:load_default_certs` | 1 | 104.41 |

单个线程首次调用就要 **~107 ms CPU（加载 Windows 证书库）**；
模型 phase 每轮新建 ~256 个 worker 线程 ⇒ ~27 s GIL 串行 CPU，
是上一轮「20–22 calls/s」在客户端路径上的真正来源（§6 有受控 A/B）。

## 5. 256 档错误分类（优化前）

两次独立优化前测量：`concurrency=256, calls=512, latency=1.0 s`。

| 现象 | run A | run B（改进异常链分类后） |
|---|---:|---:|
| 成功 | 480/512 | 455/512 |
| 失败 | 32 | 57 |
| wall | 33.70 s | 36.71 s |
| provider QPS | 14.24 | 12.39 |
| provider 观测最大在途 | 228 | 240 |
| provider 收到请求数 | 480 | 455 |

分类表（run B，异常链已展开）：

| error class | count | 失败阶段 | 耗时 p50/p95 | Provider 是否收到请求 | 根因 |
|---|---:|---|---:|---:|---|
| `transport_connect` | 57/512（11.1%） | `http`（connect） | 3150 / 4367 ms | **0/57** | `URLError.reason:ConnectionRefusedError` `[WinError 10061] 目标计算机积极拒绝` |
| 其他类别 | 0 | — | — | — | — |

- **没有** timeout、没有连接重置、没有 Provider HTTP 错误、没有 contract/parse 错误、
  没有客户端排队/调度错误。
- `ModelCallRetryExhaustedError` 只是外层包装；展开 `last_cause` 后全部是
  connect 阶段 `ECONNREFUSED`，且 Provider 从未收到该请求。
- 失败调用的 elapsed 2.5–4.3 s 主要花在**连接前的线程内 TLS context 构建**上
  （256 线程同时构建时被 GIL 串行放大），连接本身立即被拒。

### 5.1 受控 A/B（只改一个变量）

同一份修复后代码，只把 `_shared_ssl_context()` 替换成「每次 opener 都新建默认
context」（模拟优化前行为），跑同样的 256/512/1.0 s：

| 变体 | 错误 | wall | provider QPS | provider 最大在途 | 分类 |
|---|---:|---:|---:|---:|---|
| 每 opener 新建 TLS context（模拟旧） | 28/512 | 27.5 s | 17.6 | 256 | 全部 `transport_connect`、Provider 0 收到 |
| 进程级共享 TLS context（现状） | **0/512** | **3.72 s** | **137.6** | 256 | — |

结论：上一轮 20/512 错误与「每次调用持久化开销」**无关**，是**每线程重建默认
TLS context 的 CPU 风暴**导致客户端在连接阶段被本机 loopback listener 拒绝。
`ECONNREFUSED` 的内核级机制（CPU 饱和下 listener 拒绝的确切原因）**未证明**，
这里只证明「可复现的强相关 + 单独改这一项即可消除」。

## 6. 已做的 4 项安全优化（先 RED 测试，后最小改动）

全部 RED/回归测试在 `tests/test_issue55_model_persistence.py`（新增，16 项）。

### 6.1 WAL 激活每库每进程只做一次（`app/services/daily_audit_store.py`）

- **成本证据**：store 每次操作新开一个连接（既有不变量
  `test_each_store_operation_opens_its_own_connection`），每次连接都执行
  `PRAGMA journal_mode = WAL` 在本机约 5–8 ms；模型每行 3 个事务 ⇒ 每行多付
  ~15–24 ms。WAL 是**数据库文件的持久属性**，不需要每连接重设。
- **RED 测试**：`test_wal_pragma_is_executed_once_per_database_path`
  （trace 每个连接实际执行的 SQL，优化前第二个连接仍执行 WAL → 失败）。
- **改动**：模块级 `_WAL_DATABASES` + 锁记录本进程已设成 WAL 的库文件
  （`:memory:` 跳过）；首个连接执行一次，后续跳过，失败不缓存。
- **效果**：`connect/close` **7.94 → 0.95 ms**（-88%）；`write_transaction`
  8.80 → 6.83 ms（-22%）；per-row claim 20.87 → 14.49 ms（-31%）。
- **不变量**：仍是每操作独立连接（既有测试通过）；WAL 在数据库文件里持久，
  多进程共享；事务仍逐条 BEGIN/COMMIT，原子性不变。

### 6.2 429 breaker 决策无变化时不重写持久状态（`app/services/model_execution_gate.py`）

- **成本证据**：健康调用每个都 `record_success`，当前实现每次都
  ProcessLock+read+fsync+replace 重写 JSON（微基准 14.83 ms，5/5 次真写盘）。
  而稳态下它算出的 payload 与磁盘上只差诊断时间戳 `updated_at`/`last_success_at`
  （无任何控制流消费者）。
- **RED 测试**：`test_steady_breaker_success_does_not_rewrite_the_durable_state`
  （5 次健康成功 = 5 次原子写 → 失败）。
- **改动**：先无锁读当前 payload，纯函数算出候选，比较「决策字段指纹」
  （state/consecutive_429/ramp_limit/open_until/next_probe_at/probe_lease_until/
  last_rate_limited_at/last_retry_after_seconds）。相同则直接返回、不拿锁不写盘；
  不同则走原有 `_mutate`（锁内重读后写）。
- **效果**：稳态成功 **14.83 → 0.49 ms/次**（-96.7%），5 次调用 0 次写盘。
- **不变量**（`test_breaker_transitions_and_ramp_arithmetic_still_persist` +
  既有 `test_gate_breaker_persists_and_probes_and_ramps`、
  `test_429_breaker_persists_across_ticks_and_admits_one_probe`）：
  开闸写盘、非 probe 成功**永不**关闸、backoff、单探针、探针关闸、
  ramp 减半/翻倍（低于上限时仍写盘）、跨进程可见，全部保持。
  唯一变化：`last_success_at` 诊断时间戳在健康调用上不再更新（无消费者）。

### 6.3 `release_batch` 不再回读自己刚创建的 claim（`app/services/model_execution_gate.py`）

- **成本证据**：生产模型 batch=1 ⇒ 每行一次 claim 生命周期。claim 文件创建
  1.0–2.0 ms 必做（跨进程唯一性），但 release 的 `_read_json` 在
  **写后立刻读**时本机要 12–16 ms（write-back cache 惩罚），使生命周期达 29 ms。
- **RED 测试**：`test_release_batch_does_not_re_read_its_own_fresh_claim`
  （spy `_read_json`，优化前 release 调用一次 → 失败）。
- **改动**：`_batch_claims` 里记录 `(source, claimed_at)`；release 时若本 gate
  仍持有该 claim 且年龄 < 900 s（stale 阈值），说明合法替换只能走
  「>900 s 抢占」分支，故直接 unlink、不回读。**外部/过期 claim 仍走回读校验**。
- **同时加固**：half-written claim（写者被 kill 在 `O_EXCL` 与 write 之间）以前因
  `claimed_monotonic` 缺失被当作「无限旧」瞬间抢占，存在**同 batch 双跑**风险；
  现在回退到文件 mtime，60 s 内 fail-closed（抛 `DuplicateModelBatch`），
  之后按「已放弃」回收。RED 测试：`test_half_written_claim_file_is_not_stolen_while_fresh`。
- **效果**：claim 生命周期 **29.00 → 2.82 ms/批**（-90.3%）。
- **不变量**：跨进程唯一性（`test_duplicate_batch_claim_is_refused_across_processes`、
  `test_concurrent_duplicate_claims_have_exactly_one_winner`）；不删他人 claim
  （`test_release_batch_never_deletes_a_foreign_claim`）；kill 后恢复
  （见 6.5）。

### 6.4 进程级共享默认 TLS context（`app/services/title_match_model_adapter.py`）

- **成本证据**：`cProfile` 显示每线程首次调用 `build_opener` 花 ~107 ms 建默认
  SSL context（加载 Windows 证书库），即使 base URL 是 http。模型 phase 每轮
  256 个新线程 ⇒ ~27 s GIL 串行 CPU，直接造成 256 档 connect 错误与低吞吐。
- **RED 测试**：`test_tls_default_context_is_created_once_for_many_worker_threads`
  （4 个新线程各调 `_model_http_opener()`，优化前 4 次
  `ssl._create_default_https_context` → 失败）。
- **改动**：模块级 `_shared_ssl_context()`（锁 + 惰性一次），
  `build_opener(ProxyHandler({}), HTTPSHandler(context=共享 context))`；
  **per-thread opener 缓存保留**（`OpenerDirector` 非线程安全，且保留
  build_opener 被替换时自动失效的测试语义）；`ProxyHandler({})` 无代理红线不变。
- **效果**：`client_e2e` 单调用残差 47.4 → 2.6 ms；256 档 0 错误（§5.1）；
  cProfile 前 5 不再出现 `build_opener`。
- **不变量**：https 语义不变（同一默认 context 设置，仅复用）；测试替身
  `build_opener` 仍生效（既有 3 个 opener 替换测试通过）。

### 6.5 审计 JSONL 追加在进程内串行化（`app/services/model_execution_gate.py`，缺陷修复）

- **缺陷证据（本轮新发现）**：每行 audit 由模型 worker 线程各自
  `open(..., "a") + write + flush` 追加。Windows 上「O_APPEND 文本写」在不同
  句柄之间**不是原子**的：两个线程可能都定位到同一个 EOF，后写覆盖先写。
  用 32 线程并发 30 次试验复现：**16/30 次丢失 1–2 行**，且不抛异常
  （`_append_audit` 的 `except OSError` 捕获不到，因为它根本没有报错），
  丢行后的剩余行仍是合法 JSON —— 即「每次调用一行 audit」的完整性并不成立。
  这与持久化优化无关，是既有代码的并发缺陷。
- **RED 测试**：`test_concurrent_audit_appends_are_complete_json_lines`
  （32 线程各写 1 行，优化前约 20% 概率 < 32 行 → 失败）。
- **改动**：模块级「按解析后 audit 文件路径的进程内锁」包住
  open+write+flush；行内容先序列化再进锁，锁内只做追加。
- **效果**：同一 30 次试验 **0/30 失行**；pytest 单测连跑 15 次全部通过；
  append 单次成本几乎不变（微基准 call audit 1.98 → 1.90 ms，属噪声）。
- **不变量**：audit 仍是 observability-only、绝不抛错、不参与控制流；
  每行内容/格式不变；只串行化同一文件的本进程追加。
- **残余风险**：跨进程同时追加同一 audit 文件仍可能在 Windows 上丢行；
  生产模型调用由唯一 tick 进程发出（tick 本身有运行目录互斥），
  该路径本轮未观察到多进程并发调用。

## 7. 优化后测量（同一工具、同一方法）

| 项 | 优化前 median | 优化后 median | 变化 |
|---|---:|---:|---:|
| breaker `evaluate`（只读） | 0.74 | 0.47 | -36% |
| breaker 稳态 `record_success` | 14.83 | **0.49** | **-97%** |
| breaker 开闸（429） | 23.47 | 20.21 | -14%（罕见路径） |
| breaker probe-close | 42.05 | 32.38 | -23% |
| call audit 行 | 1.98 | 1.90 | -4%（未优化，见 §9） |
| batch audit 行 | 1.94 | 1.78 | -9%（未优化） |
| batch claim 生命周期 | 29.00 | **2.82** | **-90%** |
| SQLite connect/close | 7.94 | 0.95 | -88% |
| SQLite 读事务 | 7.75 | 6.82 | -12% |
| SQLite 写事务 | 8.80 | 6.83 | -22% |
| `renew_lease`（已覆盖） | 8.16 | 7.96 | -2% |
| per-row `claim` | 20.87 | 14.49 | -31% |
| per-row `complete` | 20.87 | 15.77 | -25% |
| **主线程组合序列** | **49.90 ms/行（20.0 行/s）** | **38.22 ms/行（26.2 行/s）** | **-23%** |

### 7.1 客户端 e2e（32 并发 / 320 调用 / 0.25 s）

| 指标 | 优化前 | 优化后 |
|---|---:|---:|
| wall | 8.549 s | **3.059 s** |
| provider QPS | 37.43 | **104.61** |
| 错误 | 0 | 0 |
| 平均单调用总耗时 | 663.3 ms | 278.5 ms |
| `http` 归因 | 481.8 ms | 263.0 ms |
| `batch_claim` | 32.0 ms | 6.0 ms |
| `batch_release` | 25.0 ms | 1.2 ms |
| `audit_append` | 17.4 ms | 4.0 ms |
| `breaker_record_success` | 45.2 ms | 0.76 ms |
| `breaker_evaluate` | 14.5 ms | 0.91 ms |
| 残差 | 47.4 ms | 2.6 ms |

### 7.2 独立交叉验证：`tools/capacity_lab/real_concurrency.py`（真实线程/真实 socket）

1.0 s Provider 延迟，每档 512 次：

| 档位 | 优化前（上一轮报告） | 优化后（本轮实测） |
|---:|---|---|
| 64 | — | 在途 64，0 错误，QPS 57.7 |
| 128 | — | 在途 128，0 错误，QPS 102.5 |
| 256 | 在途 256，**20/512 错误** | 在途 **256，0/512 错误**，QPS **145.0** |

0.05 s Provider 延迟（对比上一轮报告「64/128/256 档固定开销压到 41/38/37 在途」）：

| 档位 | 优化后在途 | 错误 | QPS |
|---:|---:|---:|---:|
| 32 | 30 | 0 | 180.5 |
| 64 | 39 | 0 | 206.5 |
| 128 | 45 | 0 | 195.5 |
| 256 | 45 | 0 | 211.3 |

low-latency 档的 QPS 上限 ~200–211 calls/s 是本机客户端 CPU/GIL 与慢盘 I/O 的
合计下限（每调用 ~4.7–5 ms 串行），与真实 Provider 延迟无关。

## 8. 50 calls/s 参考值的诚实结论

- 客户端（gate+adapter）路径：**已超过**（32 并发/0.25 s：104.6 calls/s；
  256 并发/1.0 s：137.6–145.0 calls/s）。
- **生产 tick 路径**：主线程组合序列优化后仍 **38.2 ms/行 ≈ 26 行/s**，
  即 L=4.965 s 时它能维持的模型在途约 130（而非 256）。差距来自
  **每行 3 个 SQLite 事务**这一调用模式，调用点在
  `app/workflows/incremental_price_audit.py`（本轮由另一任务所有，**按要求未改**）。
  在存储层把单事务从 8.8 ms 降到 6.8 ms 之后，剩余收益需要调用方把
  `renew_lease` 合并进 claim/settle 事务（每行 3→2 次 fsync 事务）；
  这是**下一步、且必须由该文件 owner 完成并单独评审**的事项，本文只报告不实施。
- 50 calls/s **不是**业务 SLO，本报告不以它为目标，也没有为了它削弱任何持久化语义。

## 9. 明确未改 / 已评估后拒绝的项

| 项 | 结论 | 理由 |
|---|---|---|
| 每行 3 个 SQLite 事务（claim/renew/complete） | **未改** | 调用点 `incremental_price_audit.py` 属另一任务写作用域；按指令 STOP 并报告（§8） |
| 把 `renew_lease` 改成「已覆盖则只读跳过」 | **拒绝（不material）** | 优化后写事务 6.8 ms、只读事务 6.8 ms（本机 WAL 短连接生命周期成本），省不到 1 ms/行；不值得增加分支与测试面 |
| 连接复用 / 常驻 keeper 连接 | **拒绝** | 与既有「每操作独立连接、连接不缓存」设计不变量冲突；本机实测写事务 6.0→3.8 ms 但组合序列收益落在 I/O 抖动内；并有 Windows 文件句柄生命周期风险 |
| `PRAGMA synchronous=NORMAL` | **拒绝** | 用断电/OS 崩溃持久性换速度，违反「不得削弱持久化」 |
| audit JSONL 常驻文件句柄 / 批量写 | **拒绝** | 收益 ~1–2 ms/行，但引入跨线程共享句柄与运行目录删除期句柄生命周期风险，且可能牺牲 kill 时的审计完整性。只做了**进程内追加串行化**（6.5，修复丢行缺陷），不缓存句柄、不批量延迟写 |
| breaker `evaluate` 读取加 stat 缓存 | **拒绝（不material）** | 只读 0.47 ms/次，收益小于复杂度 |
| 批量合并/取消持久化 | **拒绝** | 任务明确禁止；claim 唯一性/审计完整性/崩溃恢复都依赖这些写 |
| 并发上限 | **保持 256** | 任务要求；`HARD_MODEL_MAX_CONCURRENCY` 未动 |
| prompt / 模型参数 / 解析 / 判定 / contract hash / DETAIL / 招商局 | **未动** | 任务要求；本轮未触碰相关文件 |

## 10. 测试与验证

### 10.1 新增测试（先 RED 后 GREEN）

```powershell
Set-Location 'E:\.A中核运维\cnnc-throughput-stability-20261210'
$env:TEMP='E:\_zcode_tmp\temp'; $env:TMP='E:\_zcode_tmp\temp'; $env:PYTHONUTF8='1'
& E:\Python314\python.exe -B -m pytest tests/test_issue55_model_persistence.py -q -p no:cacheprovider
```

- 优化前基线：**8 failed, 8 passed**（4 个成本 RED + 4 个依赖新常量的 RED；
  其余为不变量/故障恢复用例本来应通过）。另有一个**并发缺陷 RED** 不总是触发：
  32 线程 audit 追加在优化前 30 次独立试验中 **16 次丢行**（见 6.5），
  在 pytest 里约 20% 概率失败。
- 优化后：**16 passed**（Windows 真实子进程/真实 socket）；
  audit 并发用例单测连跑 15 次全过。

| 不变量 | 由哪些测试证明 |
|---|---|
| 崩溃恢复（进程 kill） | `test_process_killed_mid_call_recovers_without_duplicate_request`（子进程在 HTTP 中被打死：claim 持久、audit 行可解析、Provider 恰好 1 次请求、重启被拒、stale 后恰好回收一次）、`test_killed_process_leaves_durable_stage_claim_recoverable`（CLAIMED 行 attempts=1 保留 → recover → 重新 claim attempts=2 → SUCCESS） |
| 多进程锁 / 租约 | `test_daily_lease_is_exclusive_across_processes`（同一 DB 两个子进程只能一个拿到 lease；释放后下一代可获取） |
| batch claim 跨进程唯一 | `test_duplicate_batch_claim_is_refused_across_processes`、`test_concurrent_duplicate_claims_have_exactly_one_winner` |
| stage work 跨进程 claim | `test_stage_work_claim_is_unique_across_processes`（子进程 CLAIMED 后，第二个进程返回 NONE；recover 后 RETRYABLE_FAILED） |
| half-written 状态文件恢复 | `test_half_written_claim_file_is_not_stolen_while_fresh`（60 s 内 fail-closed、之后可回收）、`test_corrupt_breaker_file_does_not_block_model_calls`（截断 JSON → advisory fail-open → 下一次开闸写回合法 JSON） |
| 429 backoff / 单探针跨进程 | `test_429_backoff_and_single_probe_across_processes`（子进程开闸 → backoff 内拒绝 → backoff 后恰好 1 个探针 → 竞争进程被拒）、`test_breaker_transitions_and_ramp_arithmetic_still_persist` |
| 审计完整性 | `test_concurrent_audit_appends_are_complete_json_lines`（32 线程并发追加；**修复前 16/30 次试验丢 1–2 行，修复后 0/30**、32 行全部完整 JSON）、kill 测试中 audit 行逐行可解析 |
| 单进程并发 | 上述 claim 竞争 + 并发审计测试 |
| WAL 持久/不重复设置 | `test_wal_pragma_is_executed_once_per_database_path`（首连接执行 1 次；后续连接 0 次；另一条裸连接读到 `wal`） |

### 10.2 既有回归

```powershell
# 216 passed
pytest tests/test_model_scheduler_gate.py tests/test_issue55_model_concurrency.py `
  tests/test_daily_audit_store.py tests/capacity tests/test_model_transient_recovery.py `
  tests/test_model_parallel_batches.py tests/test_crawl_model_decoupling.py `
  tests/test_title_match_calibrated_adapter.py tests/test_same_product_binary_policy.py `
  -q -p no:cacheprovider
```

本轮结论：**216 passed**（0 failed）。补充的存储/恢复/closeout/recovery 定向套件见
§10.3 的命令与结果。

### 10.3 定向套件（存储/恢复/closeout/recovery/model）

```powershell
pytest tests/test_daily_audit_store.py tests/test_store_migration_upgrade.py `
  tests/test_persistence_write_amplification.py tests/test_incremental_audit_runtime.py `
  tests/test_incremental_audit_recovery.py tests/test_incremental_audit_resilience.py `
  tests/test_incremental_price_audit.py tests/test_incremental_price_audit_finalize.py `
  tests/test_closeout_before_1830.py tests/test_closeout_transient_recovery.py `
  tests/test_completion_state_machine.py tests/test_rebuild_crash_recovery.py `
  tests/test_recovery_fanout_gate.py tests/test_canary_scope_gate.py `
  tests/test_issue55_model_persistence.py tests/test_issue55_model_concurrency.py `
  tests/test_model_scheduler_gate.py tests/test_model_parallel_batches.py `
  tests/test_model_transient_recovery.py tests/capacity -q -p no:cacheprovider
```

结果：**607 passed, 0 failed（453.96 s）**。该套件覆盖 SQLite 事务原子性、
租约/claim/恢复、closeout/recovery、capacity 契约与模型 gate；执行时同一 worktree
上另有任务在改 `incremental_audit_runtime.py` / `incremental_price_audit.py`，
本轮 commit 只包含本任务写作用域文件。

## 11. 复现与证据文件

- 工具：`tools/capacity_lab/persistence_profile.py`（`--mode all|micro|client|cprofile|errors`，
  证据 JSON+Markdown 写到 `--out`，默认 `_run/model_persistence_profile/`，拒绝写 C 盘）。
- 本轮证据（未提交，工作树 `_run/` 下）：
  `_run/model_persistence_profile/persistence_profile_before.json|.md`、
  `..._after.json|.md`；受控 A/B 与 real_concurrency 原始输出在 E 盘临时目录。
- 独立交叉验证：`python -m tools.capacity_lab.real_concurrency --latency 1.0 --tiers 64,128,256 --calls 512`。

## 12. 剩余风险 / 未验证

- **真实 Provider 未验证**：没有授权隔离配额，所有 Provider 数字是本机 loopback
  假 Provider 的客户端路径测量，标记 `LIVE_PROVIDER_NOT_VERIFIED`。真实 429/限流
  行为、p50/p95 延迟、真实可达并发都未验证。
- **生产 tick 仍未达 50 行/s**：主线程每行 3 事务（调用方文件，未改）；
  claim/renew 合并是下一步；本文不宣称生产 tick 提升到 50 行/s。
- **ECONNREFUSED 的内核级机制未证明**：只证明了「每线程重建 TLS context ↔ 256 档
  连接错误」的受控强相关，以及共享 context 后错误消失。
- **诊断字段变化**：健康调用不再刷新 breaker 文件里的 `last_success_at`/`updated_at`
  （无控制流消费者；开闸/探针/关闸/ramp 仍实时持久化）。
- **WAL 缓存边界**：同一进程内同一路径的数据库文件被删除重建时会退回 SQLite
  默认 journal mode（仍然正确，只是变慢）；生产运行目录按规则只追加、不删除。
- **claim 加固的恢复时延**：half-written claim 在 60 s grace 内 fail-closed
  （宁可暂时拒绝，也不重复跑 batch）；grace 后自动回收。
- **本机 I/O 抖动大**：p95 可达中位数 3 倍；本文用 median 报告，绝对数字换机器会变，
  但 before/after 是同一台机器、同一工具、同一方法。
- **并发写工作树**：本轮期间同一 worktree 有另一任务在改
  `app/services/incremental_audit_runtime.py`、`app/workflows/incremental_price_audit.py`
  及其测试；本文的 commit 只包含本任务写作用域文件，回归结果按 commit 前工作树记录。
