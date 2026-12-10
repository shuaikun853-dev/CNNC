# Issue #55 — MODEL 并发 / 稳定性修复证据报告（2026-12-10）

本报告只记录**可复核的事实**，并明确区分「实测」「投影」「未验证」。

## 1. 基线身份（已证明）

| 名称 | SHA | 含义 |
|---|---|---|
| `PROD_AUTHORITY` | `f8bf93672af3edd5f58129757d7ba7d6cb270c8e` | GitHub `prod/closeout-20260818` |
| `PROD_RUNTIME` | `380ec48f5319ab35dda3fb7e6a2882b74c5e02a8` | **生产实际运行代码**（快照提交） |
| `BASE_SHA` | `a4eb8c7ca32ab4d25c9e643e1a75d8a147962786` | 本次开发基线（生产快照的唯一线性后代） |

生产身份证明方法：把 `380ec48` 的 490 个 blob 逐一与
`E:\.A中核运维\cnnc-prod-runtime` 工作树字节比对（文本按 `core.autocrlf=true`
先做 CRLF→LF 归一）。结果 `missing=0`、`text content differs=0`，仅 21 个
`.pyc` 不同（该提交自身声明排除）。生产入口为计划任务
`\CNNC-PriceAudit-Incremental`，指向该目录与 `E:\Python314\python.exe`。

## 2. 分类结论（KEEP / FIX / DROP / NEEDS_EVIDENCE）

| id | 项 | 结论 | 依据 |
|---|---|---|---|
| A1 | `MAX_CONCURRENCY = 12` | **DROP** | `git show 380ec48:app/services/same_product_match_policy.py` = `256`；`ca1f8f7` 把它改成 12。12 是整改提交自造，无 Provider 证据 |
| A2 | `config/same_product_match.json` = 12 | **DROP** | 生产快照该文件为 256 |
| A3 | "生产日志证明 12 在途" | **DROP（失实）** | 该数字来自容量实验自身的 JSON；真实生产日志为 `model_max_inflight=256` |
| A4 | 边界在 dataclass 构造期强制 | **KEEP 机制 / FIX 常量** | 构造期 fail-closed 正确；但常量把 12 变成不可超越，已改为 256 |
| A5 | `HARD_MODEL_MAX_CONCURRENCY` 单一权威 | **KEEP** | 所有入口共用 gate；新增 Provider 配额只在同一处收敛 |
| B1 | 容量实验 `L/C` 聚合投影 | **DROP（作为并发证据）** | 单 worker + 每次只记 `L/C`，任何 C 都能"证明"，无法被证伪 |
| B2 | 容量实验故障注入 18 场景 | **KEEP** | 驱动真实生产类，行为级证据 |
| C1 | `10K/40min` 硬指标 | **DROP（已由用户作废）** | 内部预算，非业务 SLO |
| E1 | 快照身份 / 重放 / drift 链 | **KEEP（不改）** | `cnnc_saas_snapshot_adapter` 分页摘要链 |
| E2 | SUBMIT_UNKNOWN 幂等、不盲目重发 | **KEEP（不改）** | durable intent + `post_attempted` |
| E3 | COMPLETE 完整度状态机 | **KEEP（不改）** | 四计数 + 例外覆盖校验 |
| F1 | **收盘丢失缺价例外交接** | **FIX（Critical，已修）** | 见 §4 |
| F2 | DETAIL 认证中断被逐行吞掉 | **NEEDS_EVIDENCE → 未在本轮修** | 已有复现脚本；改动涉及 tick 主循环，需独立评审 |
| F3 | `FinalizeReadiness.ready` 忽略 `detail_terminal` | **未在本轮修** | observe 模式下方可发布，属防御缺口 |
| F4 | `normalize_counts` 缺失计数按 0 | **未在本轮修** | 现有生产调用方都传四计数，属潜在 fail-open |

## 3. MODEL 提速：测量 → 定位 → 修复

### 3.1 定位（先测量，后优化）

用真实线程 + 本地假 Provider 测生产路径（gate + adapter）：

| 观察 | 数值 | 说明 |
|---|---|---|
| `build_opener` 每次调用 CPU | **~104 ms** | `http.client` 新建连接仅 0.253 s（含 0.25 s 服务端延迟），`urllib` 新建 opener 为 0.357 s，复用 opener 为 0.253 s |
| 修复前吞吐 | **~10 calls/s** 且与并发无关 | 10 QPS × 104 ms ≈ 1.0 core，**GIL 单核饱和** |
| 4 / 12 / 32 档在途 | 4 / 5 / 6 | 提高并发完全不转化为在途请求 |

结论：真正的瓶颈不是 12 这个数字，而是**每次调用重建 opener 把客户端 CPU 打满**。
只把上限改大不会有任何提速。

### 3.2 修复

1. `MAX_CONCURRENCY` 12 → **256**（恢复生产值），`config` 同步 256。
2. 新增可选 Provider 配额 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY`，
   有效并发 = `min(配置, Provider 配额, 256)`，由 `resolve_concurrency` 单点收敛。
3. `_post_model_payload` 改为**线程内复用 opener**（保留 `ProxyHandler({})` 无代理红线），
   并在工厂函数被替换时自动失效，避免缓存把测试替身或故障恢复挡掉。

### 3.3 修复后实测（`tools/capacity_lab/real_concurrency.py`）

Provider 侧观测的**真实在途并发**（真实线程、真实 socket）：

| 档位 | 修复前（配额=12） | 修复后（上限 256） |
|---:|---:|---:|
| 4 | 4 | 4 |
| 12 | 12 | 12 |
| 32 | 12 | **32** |
| 64 | 12 | 41（0.05 s 延迟，受固定开销限制） |
| 128 | 8 | 38 |
| 256 | 9 | 37 |

把 Provider 延迟调到现实的 1.0 s 后（固定开销被摊薄）：

| 档位 | 观测在途 | 错误 |
|---:|---:|---:|
| 64 | **64** | 0 |
| 128 | **128** | 0 |
| 256 | **256** | 20 / 512 |

即：**配置并发确实到达了 Provider**，256 可达但尚未稳定。

### 3.4 仍存在的瓶颈（下一轮）

单次调用仍有约 45–50 ms 的**持久化固定开销**（durable batch claim 文件、
429 breaker 的进程级文件锁读改写、每次调用一行 audit JSONL，以及主线程
每行 3 次 SQLite 事务）。它把稳态吞吐压在 ~20–22 calls/s，因此在
`L=4.965 s` 的 Provider 上可持续在途约 100–110，而不是 256。
这解释了为什么"只放开并发"不足以跑满 256，也是下一轮该做的事。

## 4. F1：收盘丢失缺价例外交接（Critical，已修）

- 缺陷：`incremental_audit_closeout.run_closeout` 调用
  `materialize(store, lock, day, path)` 时**没有**传
  `_integrity_materialize_kwargs()`，而一次性入口 `incremental_audit_runtime`
  传了。结果：计划任务收盘时 `CNNC_MISSING_PRICE_EXCEPTION_FILE` /
  `CNNC_EXPECTED_*` / `CNNC_MAX_*` 被静默忽略，缺价例外永远无法收口，
  只能人工 force-finalize。
- 修复：`run_closeout(..., materialize_kwargs=...)`，由 runtime 传入
  `_integrity_materialize_kwargs()`，两条入口走同一份交接。
- 测试：`tests/test_closeout_integrity_handoff.py`（3 项）——交接内容、
  无交接时仍可裸调用、runtime 确实传了真实映射。

## 5. 测试与验证

| 命令 | 结果 |
|---|---|
| `pytest tests\capacity tests\test_config_validation.py tests\test_same_product_release.py tests\test_m2_step1_cross_contract.py tests\test_title_match_calibrated_adapter.py tests\test_same_product_binary_policy.py tests\test_closeout_integrity_handoff.py tests\test_issue55_model_concurrency.py -q` | 137 passed, 1 skipped |
| `pytest tests\test_model_scheduler_gate.py tests\test_incremental_audit_runtime.py -q` | 160 passed |
| `python -m tools.capacity_lab.real_concurrency` | 见 §3.3 |

## 6. 未验证 / 剩余风险

- **真实 Provider 持续负载未验证**：没有授权的隔离配额，未对真实 Provider
  发压。所有 Provider 数字都是本地假 Provider 的客户端路径测量，标记
  `LIVE_PROVIDER_NOT_VERIFIED`。
- **256 未稳定**：1.0 s 延迟下 512 次调用有 20 次错误（客户端固定开销压力）。
- DETAIL 行为**完全未改**：并发、锁、0.5 s 间隔、URL/Cookie/重试均未触碰。
- 招商局建任务与 Priority 写入**保持串行**（本轮未改）。
- F2 / F3 / F4 未修：需要独立评审与回归，已列入后续。
