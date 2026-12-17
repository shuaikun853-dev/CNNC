# CAPACITY_10K — 10,000-row capacity model, offline lab and verdict

- 日期：2026-12-10（Asia/Shanghai）
- 产品树：历史实验分支 `fix/phase1-capacity-evidence-20261210`（基线 `ca1f8f7`；生产快照 `380ec48`）；
  当前代码口径工作树 `fix/cnnc-throughput-stability-20261210`（见 §3）
- 容量判定：**`CNNC_10K_CAPACITY_VERDICT=NOT_READY`**
- 配套离线实验台：`tools/capacity_lab/`（离线、无网络、无生产库）
- 证据与结果（历史实验）：`E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\capacity\20261210T-c12-candidate\`
- 独立事实底稿：`_run\cnnc-phase1-fixes-20261210\recon\R6_capacity.md`
- 爬虫任务模型重算：同目录 `production-model\`

> **2026-12-11 Issue #55 口径更新**：当前产品代码（工作树
> `fix/cnnc-throughput-stability-20261210`）的模型并发硬上限是 **256**，有效并发由单点 resolver
> 解析（见 §3）。本文 §4/§5/§10/§11 中的 C=12 数字来自旧实验分支
> `20261210T-c12-candidate`，仅为**历史实验数据**，不是当前产品合同，也不代表当前候选配置。

> 本文件是**容量模型 + 离线实验台说明**。所有“实测”数字均标注来源；
> 所有外部边界延迟（模型/上游/DETAIL/招商局）在没有授权隔离 Provider 实测前
> 一律为 `NOT_VERIFIED`，不得当作真实容量通过。

---

## 1. 结论（先给判定）

**`CNNC_10K_CAPACITY_VERDICT=NOT_READY`**

1. **模型硬上限已恢复为 C=256（Issue #55）**。部署中的生产代码 `380ec48`
   就是 `MAX_CONCURRENCY = 256`、`config/same_product_match.json` 也是 256；
   把上限改成 12 的是 `ca1f8f7`（"one-shot audit remediation"）本身，
   且没有任何 Provider 配额 / RPM / 429 证据支持 12。因此本文件此前
   "C=12 是产品硬上限"的前提作废：12 是该提交自造的钳制，不是业务约束。
2. **C=12 的离线结果只代表"被钳到 12"这一个假设**，仅作历史对照保留：
   1K 可在 40 min 内全部完成；6K 40 min 仅出表 143 行、全完成 6,663 s；
   10K 40 min 仅出表 69 行、全完成 11,050.6 s；12K 全完成 13,026.1 s。
   这些数字是 `L/C` 投影（单 worker + 每次只记 `L/C`），不是并行实测。
3. **真实并发实测（Issue #55）**：`tools/capacity_lab/real_concurrency.py`
   用真实线程 + 本地假 Provider 测量 Provider 侧观测到的在途并发。
   第一轮：在 1.0 s Provider 延迟下 4→4、12→12、32→32、64→64、128→128 全部
   到达配置值且零错误；256 档 512 次调用中出现 20 次错误（旧版本）。
   **第二轮（2026-12-10 续修）已定位并修复**：该错误全部是每 worker 线程重建
   默认 TLS context（~107 ms CPU/线程）造成的连接阶段 `ECONNREFUSED`，与持久化
   无关；共享进程级 `ssl.SSLContext` 后 256 档 **0/512 错误、Provider 观测在途 256、
   140.5 QPS**（本地 loopback 假 Provider）。生产 tick 主线程的真实剩余瓶颈是
   每行 3 个 SQLite 事务（实测 49.90 → 38.22 ms/行，≈26 行/s），本轮未合并事务，
   不宣称生产 tick 达到 50 行/s。详见 §15 与
   `docs/audits/ISSUE55_MODEL_PERSISTENCE_20261210.md`。
4. **即使按旧敏感性 C=256 投影**（历史口径，§10），10K 全完成仍需 ~94 min，因为 DETAIL 串行
   3,550 s（59 min）和 submit 1,146 s（19 min）才是那时的主墙；
   “提高并发就能 40min”不成立。
5. **爬虫任务数量旧外推 470 错误**：318 是 38 个快照的累计任务数；
   单快照 6,671 个 crawl-required 行按生产 3-key、100 URL/片只需 **74** 个任务；
   10K 正确外推 **109–111** 个，不是 470。
6. **没有授权隔离 Provider 实测**：模型 p50/p95/p99、QPS 配额、429、
   DETAIL 并发、招商局 create→export 分布均为 `NOT_VERIFIED`。

---

## 2. 口径（必须先把数字分开）

| 口径 | 2026-12-04 实测 | 比率 |
|---|---:|---:|
| SaaS 快照行（`audit_items`） | **6,761** | 1.00 |
| 客户文档（最后快照 `customer_count`） | **694** | 0.103 |
| 发生 join 的 `documentId` 数 | **460** | 0.068 |
| DETAIL 行数（不同指纹 460） | **6,761**（**460 次请求**） | 1.00 |
| 爬虫任务行 `crawl_work` | **7,456** | 1.10 |
| 模型候选/调用 `stage_work MODEL` | **6,759**（全部 attempts=1） | 1.00 |
| 最终有效输出 | 6,688 必需 / **48 缺失**（强制收口） | 0.99 |

换算：**9.74 SaaS 行/客户文档**；**14.70 SaaS 行/documentId（最多 122）**。

- **口径 A = 10,000 SaaS 行**（本容量模型采用）：约 680 个 `documentId`、
  约 1,027 个客户文档、DETAIL 请求约 680、模型调用 9,967。
- **口径 B = 10,000 客户文档**：约 97,400 SaaS 行、约 87 MB 单页、
  ≥17 页 @6,000 行、DETAIL 请求约 10,000；40 min 在任何 deadline 下都不成立。
  业务方尚未书面确认 A/B。

---

## 3. 并发模型口径（2026-12-11 按当前代码重写）

> 本节原稿来自旧分支 `ca1f8f7`/`a4eb8c7`，曾把 `MAX_CONCURRENCY` 写成 12 并称"产品硬上限，
> 构造期强制"。Issue #55 已确认 12 是该整改提交自造的钳制：部署中的生产快照 `380ec48` 为
> `MAX_CONCURRENCY = 256`，且从未有 Provider 配额/RPM/429 证据支持 12。旧正文作废；
> §4/§5/§10/§11 的 C=12 数字只作为**历史实验数据**保留（旧分支
> `20261210T-c12-candidate`），不是当前产品合同。当前口径以本工作树
> `fix/cnnc-throughput-stability-20261210` 代码为准，分五个不得混写的层面。

### 3.1 五个必须分开的并发口径

| 口径 | 当前值 / 代码事实 | 说明 |
|---|---|---|
| (a) 产品策略硬上限 | `same_product_match_policy.MAX_CONCURRENCY = 256`；`SameProductPolicy.__post_init__` 只接受 `1..256`；`config/same_product_match.json` 的 `max_concurrency = 256`；`model_execution_gate.HARD_MODEL_MAX_CONCURRENCY = MAX_CONCURRENCY` | 代码常量，任何策略/部署配置都不能超过；**256 是上限，不是"Provider 已承诺可承受 256"** |
| (b) Provider 配额 | `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY`（进程环境或 `data/model.env`；未设置=未知/不额外限制）；`provider_concurrency_quota()` 只降不升，非法/非正值启动即失败。首个显式值原子创建该 Provider scope 的权威 `provider_quota.json`，后续显式值不一致 fail closed，未显式设置则采用共享值 | 未经授权隔离实测前保持 `LIVE_PROVIDER_NOT_VERIFIED` |
| (c) 单点 resolver 的有效并发 | `model_execution_gate.resolve_concurrency(configured, provider_quota)` = `max(1, min(configured, quota 或 256))`。增量 tick 是**两段解析**：①启动时 `_runtime_model_max_concurrency_from()` 用 `TITLE_MATCH_MODEL_MAX_CONCURRENCY`（进程环境 > `data/model.env` > 默认 256；显式 >256/≤0/非整数**启动即失败**）解析出 `tuning_concurrency`（TickConfig seed），并按下述二进制策略计算 `effective_concurrency` 真实 bound 后打印 `model_config_effective`；②`run_incremental_tick` 在 MODEL 阶段前调用 `_config_for_policy`（`app/workflows/incremental_price_audit.py:2844`），二进制策略下把 `config.model_max_concurrency` 改写为 `min(policy.max_concurrency, 256, model_worker_limit 或 256)`，其中 `policy.max_concurrency` 来自批次契约 `config/same_product_match.json`（当前 256）。③`ModelExecutionGate._configured_limit` 由同一 resolver 解析，实际在途 = `min(configured_limit, durable 429 ramp_limit)` | 有效值 = `min(configured, Provider 配额, 256)`；**权威生效值 = 启动 stderr 的 `model_config_effective {...}` 行（`effective_concurrency`）**。生产默认 `attributes_binary_v1` 路径下，`TITLE_MATCH_MODEL_MAX_CONCURRENCY` 只是 `tuning_concurrency` seed，会在 MODEL 阶段前被策略契约的 `max_concurrency`（config 文件 256）覆盖——因此**不能用它把 binary tick 降到 12**。进程级 bound 之外还有跨进程共享槽位（由 Provider scope 的权威配额文档决定，默认 256，见 §3.1 末注与 `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md`）；256 是多个入口合计的共享硬上限，不是每个进程各 256 |
| (d) 实际 Python worker 数 | 增量 tick：`app/workflows/incremental_price_audit.py::_stage_model_batches` 的并发 = `min(config.model_max_concurrency, 批次数, 256)`，用显式 `threading.Thread` 起 worker；`config.model_max_concurrency` 最终由 (c) 第②步的二进制策略值写入（生产 = 256），`config.model_batch_size` 恒为 1（`incremental_audit_runtime._runtime_model_batch_size()` 只校验历史键并固定返回 1） | 生产 tick 的 HTTP worker 数 = min(策略 max_concurrency, 256)（再被 429 ramp 压低）；每次 HTTP 只判断一对标题。`drain-only`/`harvest-only` 的 `effective_concurrency=1 / effective_batch_size=10` 仅存在于 lifecycle-only 分支，该分支从不调用模型 |
| (e) 容量实验台虚拟吞吐假设 | `LatencyProfile.model_concurrency` 当前默认 **256**；`run_capacity.py` 的 `conservative` / `optimistic` / `ceiling-256` 三个 profile 全是 **C=256**；`model_timing_mode = aggregate_throughput_projection`；每次虚拟调用记 `L/256`；`lab._tick_config` 设 `model_max_concurrency=1`、`model_worker_limit=1` | 这是**单 worker + L/C 的聚合吞吐投影**，不是真实并行测量；C=12 只是 §4/§5/§10 的历史运行，不是当前候选 |

2026-12-10 生产部署的运行时 `data/model.env` 观测到 `TITLE_MATCH_MODEL_MAX_CONCURRENCY=12`：
这是**部署调参数据**，不是产品硬上限。注意在当前代码的二进制策略路径下，该值只是启动日志 /
`TickConfig` 初始值：MODEL 阶段前会被 `_config_for_policy` 用批次策略 `max_concurrency`
（`config/same_product_match.json` 当前 256）覆盖，所以该部署 tick 的实际模型阶段 bound 是
**256**（未设置 Provider 配额时），不是 12；历史实验 C=12 与该值无关。2026-12-13 起启动日志
`effective_concurrency` 直接报告这个真实 bound，`tuning_concurrency` 保留 seed 值，
`policy_max_concurrency`/`concurrency_notes` 标明覆盖与漂移；生产 `data/model.env` 也已同步把
seed 从 12 对齐为 256（`data/model.env` 被 gitignore，本工作树不包含该文件）。

**跨进程补充（2026-12-11 最终收口轮）**：上述 resolver 只决定**单个进程**的有效并发；生产可同时运行
计划任务 tick 与人工一次性文件入口等不同进程，因此 `ModelExecutionGate` 的 admission 还在权威协调根
`<coordination root>/_model_gate/<provider-scope>/` 通过既有 `ProcessLock` 申请跨进程共享槽位，进程异常
退出由操作系统释放。共享槽位数由该 Provider scope 的权威 `provider_quota.json` 决定（默认 256）；
未显式设置 Provider 配额时共享上限即 256 代码硬上限。不同业务日期共享同一池；不同 Provider 使用不同
槽位目录，不会错误共用配额。每个进程仍只按自己的 bound 放行（生产 binary tick 可到 256，文件入口 ≤4，
`recover-model` 串行），tick 与文件入口合计受同一上限约束；它们不是可相加的独立额度（不是 256+4=260）。
Provider 配额可来自进程环境或 `data/model.env`；首个显式值成为 scope 权威，后续显式值不一致一律
fail closed，未显式设置则采用共享值；变更须在无在途槽位时走 `set_provider_quota()`，旧值进程重启前
下一次 admission 会 fail closed。详见 `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md`。

### 3.2 `model_worker_limit = 1` 是什么（不是产品硬上限）

- `TickConfig.model_worker_limit` 是**容量实验台的执行上限**：lab 用单 worker 推进虚拟时钟，每次调用只
  记 `L/C`；若再放 C 个真实 worker，会把同一份并发收益计算两次。因此
  `tools/capacity_lab/lab.py::_tick_config` 显式设 `model_worker_limit=1`。**它不是产品模型硬上限**，
  生产 tick 不设置它（`None`）。
- `TickConfig` 的 dataclass 默认 `model_max_concurrency=1` / `model_batch_size=10` 只服务直接构造或旧
  调用；`run_runtime_command` 会用 (c)/(d) 覆盖为
  `model_batch_size=effective_model_config["batch_size"]`（=1）和
  `model_max_concurrency=effective_model_config["effective_concurrency"]`。
- `SameProductPolicy` 只约束 `max_concurrency` ≤ 256；`build_binary_policy()` 不再吞构造错误；
  lab 用 `min(profile.model_concurrency, 256)` 构造 policy。

### 3.3 当前容量实验台是 C=256 聚合投影，不是 C=12

- 当前 `lab.py` 三个 profile 的 `profile.model_concurrency` 都是 256，因此当前候选是 **C=256 聚合投影**：
  `policy.max_concurrency = min(256, 256) = 256`，每次虚拟调用 `L/256`，`is_real_parallel_measurement=false`。
- 旧分支 `20261210T-c12-candidate` 的 C=12 数字（§4/§5/§10 表格）只作**历史实验对照**保留；
  不要把 C=12 当作当前候选、产品合同或生产有效并发。
- 真实并发证据只看 `tools/capacity_lab/real_concurrency.py`（真实线程 + loopback 假 Provider；256 档
  0/512 错误、Provider 观测在途 256、140.5 QPS，见 §15）；真实 Provider/招商局仍未验证。

### 3.4 仓库范围并发提及分类（grep 覆盖 `MAX_CONCURRENCY = 12`、`max_concurrency = 12`、`model_concurrency = 12`、`C=12`、`并发为1`、`concurrency=1`、`concurrency=4`）

| 命中 | 分类 | 结论 |
|---|---|---|
| 旧 §3（本节已替换）：`policy.max_concurrency = 12   # 产品硬上限` | **retired product limit** | `ca1f8f7` 自造、已被 Issue #55 推翻；当前代码中不存在 |
| 旧 §3（本节已替换）：`profile.model_concurrency = 12` / 每次 `L/12` | **historical experiment assumption** | 旧实验台被钳到 12 的聚合投影；当前 lab 默认/候选为 C=256 |
| 本文 §4/§5/§10/§11 的 C=12 表（本次保留） | **historical experiment data** | 来自旧分支 `20261210T-c12-candidate`；已逐节标注"历史实验"；不构成当前合同 |
| `TESTING.md:92` "旧文档中的 C=12 ... 已作废" | **historical reference** | 明确标注作废，与当前口径一致 |
| `app/workflows/incremental_price_audit.py::TickConfig.model_worker_limit` 旧注释"aggregate C=12 throughput projection / 12 real workers" | **stale current-code comment（已修正为无行为变更的 C=256 表述）** | 旧注释与 §3.3 当前实验台 C=256 矛盾；本轮只改注释，不改容量实验行为 |
| `docs/audits/ISSUE55_THROUGHPUT_STABILITY_20261210.md:23` `MAX_CONCURRENCY = 12` | **historical evidence** | 审查记录中该值被判 DROP；不是当前配置（该文件不在本轮编辑范围） |
| `STEP_1_INCREMENTAL_SCHEDULER.md` 旧句 "模型批次基线是 10、并发为 1" | **stale mixed claim（已修正）** | 批大小恒 1（单 target）；并发由 (c) 决定；1/10 只属于 lifecycle-only 分支 |
| `tools/capacity_lab/lab.py::_tick_config` `model_max_concurrency=1`、`model_worker_limit=1` | **capacity-lab executor limit** | 单 worker 虚拟时钟，避免 L/C 与真实 worker 双计；不是产品上限 |
| `tools/capacity_lab/doubles.py::build_binary_policy(max_concurrency: int = 12)` 默认值（仅 fault scenario 一处无参调用） | **capacity-lab stale default** | 主 lab 路径显式传 256；该默认值只影响旧 fault scenario 构造，不改变当前候选口径。`LatencyProfile` 旧 docstring 中"产品硬上限 (12)"的错误描述已在本轮按当前代码更正（仅注释，无行为变更） |
| `tools/capacity_lab/run_capacity.py --day-cap-seconds` 旧 help "C=12 10K/12K need ~3-3.6h" | **stale capacity-lab help（已修正）** | 帮助文本只描述默认 9h 上限；删除 C=12 历史假设，默认值不变 |
| `app/workflows/incremental_price_audit.py::TickConfig` 默认 `model_max_concurrency=1` / `model_batch_size=10` | **direct-call default（非生产生效值）** | 生产由 `run_runtime_command` 以 (c)/(d) 覆盖 |
| `tests/test_same_product_binary_policy.py` 用 `TickConfig(model_max_concurrency=12, model_batch_size=10)` 作 fixture 断言 policy 上限覆盖 | **test fixture（不是产品配置）** | 用于证明 policy 的 `max_concurrency`（测试内为 4）优先于任意 TickConfig 请求值；产品代码无 12 |
| `app/services/incremental_audit_runtime.py` `_runtime_model_batch_size()` 恒返回 1 | **current effective config** | 每次 HTTP 单 target；历史 tuning 键只校验不生效 |
| `app/services/incremental_audit_runtime.py` `_runtime_model_max_concurrency_from()` = `min(配置, Provider 配额, 256)` | **TickConfig seed（`tuning_concurrency`）** | 配置超 256 启动失败；二进制策略在 MODEL 阶段前由 `_config_for_policy` 改写为策略值（见下一行）。`model_config_effective.effective_concurrency` 报告改写后的真实 bound，`concurrency_notes` 标明 seed 是否被覆盖 |
| `app/workflows/incremental_price_audit.py::_config_for_policy` 对二进制策略采用 `min(policy.max_concurrency, 256, model_worker_limit 或 256)` | **current effective config（binary policy 生产生效）** | 生产 `attributes_binary_v1` tick 的模型阶段 bound 由此决定；`policy.max_concurrency` 来自 `config/same_product_match.json`（256）；该覆盖使 `TITLE_MATCH_MODEL_MAX_CONCURRENCY` 不能单独降低 binary tick 并发（既有行为，记录为剩余风险） |
| 生产部署 `data/model.env` 的 `TITLE_MATCH_MODEL_MAX_CONCURRENCY=12`（2026-12-10 观测；2026-12-13 部署已对齐为 256） | **deployment tuning / pre-policy tuning（binary policy 下不生效）** | 只进入 `tuning_concurrency`/TickConfig 初始值，随后被策略契约 256 覆盖；不是产品硬上限，也不是本文历史实验 C=12 |
| `app/services/model_execution_gate.py::resolve_concurrency()` = `min(requested, quota, 256)` | **current effective config** | tick/文件入口/CLI 共用同一 resolver；429 ramp 可再降低在途 |
| `STEP_1_PRICE_AUDIT.md` 审计入口 `TITLE_MATCH_MODEL_CONCURRENCY='4'` | **independent entry thread limit** | work_01 一次性文件入口线程上限 4（`TITLE_MODEL_CONCURRENCY_MAX=4`，env 只降不升）；不是产品硬上限，每次 HTTP 仍过进程级 gate |
| `app/workflows/work_01_saas_approval_json_audit.py::_title_model_concurrency()` 硬上限 4 | **independent entry thread limit** | 默认 4；env 1..4，>4 钳到 4 |
| 历史 work_01 "分批 30 条 → 并发 12 批"（`docs/cnnc_price_data_fetch_guide.md`、`docs/CNNC_PRICE_AUDIT_DATA_GUIDE.md`、`docs/handoff/CURRENT_STATE.md` 等历史资料） | **retired independent-entry batch config** | 当前 work_01 强制单 target、文件入口线程 ≤4；这些是历史资料而非当前契约 |
| `ISSUE55_HARVEST_CONCURRENCY_*.md` / `ISSUE55_THROUGHPUT_STABILITY_*.md` 的 `read_concurrency=1` | **unrelated** | 招商局 batch-harvest 只读 lane（1..3，默认 3）的串行对照，不是模型并发 |
| `tests/**/*.py` 中 `concurrency=1/4` 形式的测试关键字参数（如并行 batch 测试 fixture） | **test fixture（不是生产配置）** | 只用于构造测试场景；生产模型并发由 resolver/批次策略/共享槽位决定，与此无关 |
| 本文 §1/§15 `real_concurrency.py` 的 4→4、12→12、…、128→128、256→256 档位 | **historical/current real measurement evidence** | 真实线程实测的档位与观测在途值，不是配置、上限或产品合同 |
| §10 "旧实验台 12 worker + L/256" | **historical experiment setup** | 旧实验台的 worker 数，不是当前 lab（当前 lab 用 1 个虚拟 worker + L/256）也不是产品 worker |
| 其他 1/4/12：`--crawler-concurrency 3`、`--zhaoshang-concurrency 6`、`--zs-wait-concurrency 6`、DETAIL 4/8 并发测试、2–4 个 submit POST worker、`12支/盒` 包装示例、`12:00`/`2026-12-10` 日期 | **unrelated** | 多站爬虫/招商等待线程/DETAIL 方案/提交 worker/包装数量/时间，不是模型并发 |

> 旧 §3 的 TDD 记录（`tests/capacity/test_capacity_evidence_contract.py`、
> `tests/capacity/test_capacity_crawl_grouping.py`）仍对应当前实验台契约，测试本身未删除。
>
> grep 说明（复核范围：`docs/**/*.md`、`app/**/*.py`、`scripts/**/*.py`、`tools/**/*.py`；关键字
> `MAX_CONCURRENCY = 12`、`max_concurrency = 12`、`model_concurrency = 12`、`C=12`、`并发为1`、
> `concurrency=1`、`concurrency=4`）：`concurrency=4` 在 *.md 中没有命中，等价配置是
> `TITLE_MATCH_MODEL_CONCURRENCY='4'`（独立文件入口线程上限，见上表）；`并发为1` 在修正后
> 只出现在本节分类表内；`C=12` 的其余命中全部已归类：本文历史实验/已作废说明、已标注的历史资料，
> 或本轮已更正的两条 current-code 注释/help 文本。不存在未解释的 C=12 当前产品合同描述。

---

## 4. C=12 历史实验正式离线结果（历史实验，非当前候选）

> 本节数字来自旧分支 `ca1f8f7`（证据目录 `20261210T-c12-candidate`）的 C=12 聚合投影，
> 仅作为历史对照保留。当前工作树的 `--profile conservative` 是 C=256 聚合投影（§3.3）；
> 这里的 C=12 不是当前候选、不是产品合同，也不是生产有效并发。

历史复现记录（旧分支）：

```powershell
python tools\capacity_lab\run_capacity.py `
  --rows 1000 6000 10000 12000 --profile conservative `
  --out E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\capacity\20261210T-c12-candidate
```

| rows | 全部完成 | 40 min 出表 | 全完成虚拟墙钟 s | 模型调用 | DETAIL 请求 | submit 任务 | DB MB | RSS MB | 调度 pass |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 是 | **1,000** | 1,234.4 | 967 | 68 | 20 | 4.1 | 89.9 | 3 |
| 6,000 | 是 | **143** | 6,663.2 | 5,967 | 408 | 68 | 24.8 | 190.3 | 11 |
| **10,000** | 是 | **69** | **11,050.6** | 9,967 | 680 | 109 | 41.4 | 279.1 | 17 |
| 12,000 | 是 | **57** | **13,026.1** | 11,967 | 816 | 127 | 49.7 | 323.6 | 20 |

阶段虚拟耗时（s）：

| rows | snapshot | detail | submit | model | harvest |
|---:|---:|---:|---:|---:|---:|
| 1,000 | 12.0 | 355.0 | 227.0 | 400.1 | 98.4 |
| 6,000 | 12.0 | 2,129.8 | 771.8 | 2,468.8 | 325.3 |
| 10,000 | 12.0 | 3,549.6 | 1,237.2 | 4,123.8 | 436.6 |
| 12,000 | 12.0 | 4,259.5 | 1,441.5 | 4,951.3 | 498.6 |

40 min 时的四口径（必须分开）：

| rows | DETAIL SUCCESS | MODEL SUCCESS | 已出表 | 远端未完成 |
|---:|---:|---:|---:|---:|
| 1,000 | 967 | 967 | 1,000 | 0 |
| 6,000 | 2,795 | 278 | 143 | 38 |
| 10,000 | 1,472 | 276 | 69 | 79 |
| 12,000 | 887 | 275 | 57 | 97 |

- artifact 逐行身份/顺序等价：四个尺寸均 `True`。
- 重复建任务尝试：0。
- 正常路径无 429/超时/自动重试；故障路径由 §9 的 18 项注入覆盖。
- SQLite：实验台 `journal_mode=OFF`（SQLite 读回 `delete`）、`synchronous=OFF`、WAL=0，
  这是真实耗时加速；生产仍 WAL+FULL。
- `store_ops`：10K 312,149 次；SQLite lock errors：0。
- 主机 CPU：10K 1,202.7 s；RSS 峰值 279.1 MB。

---

## 5. 历史实验：C=12 假设下的模型吞吐与 40 min 可行性

> 历史实验口径（C=12，`20261210T-c12-candidate`）。当前 lab 候选是 C=256 聚合投影（§3.3），
> 生产有效并发由单点 resolver 决定（§3.1(c)）。以下结论只适用于 C=12 历史假设。

```text
T_model = N_calls × L / C
C_req(T) = N_calls × L / T
QPS_req  = N_calls / T
```

| rows | calls | C=12, L=4.965 | 40 min 所需 C | 40 min 所需 QPS |
|---:|---:|---:|---:|---:|
| 1,000 | 967 | 400.1 s | 2.0 | 0.40/s |
| 6,000 | 5,967 | 2,468.8 s | 12.4 | 2.48/s |
| **10,000** | **9,967** | **4,123.8 s** | **20.6** | **4.15/s** |
| 12,000 | 11,967 | 4,951.3 s | 24.8 | 4.99/s |

若模型窗口只有 1,800 s，10K 需要 **C≥27.5、QPS≥5.54/s**；
6K 需要 **C≥16.5**。

结论：

- C=12 下 10K 模型阶段单独 68.7 min，已超过整个 40 min 预算。
- 6K 模型阶段 41.1 min，同样单独超过 40 min；1K 可行。
- 要把 10K 压进 40 min，只有三条路：
  1. Provider 书面授权 C≥28（L≈5 s）且 QPS≥5.6/s；
  2. 改变模型契约（batch_size=1 → 有等价性证明的批量），需业务/架构批准；
  3. 接受跨窗口/多日续跑，不再宣称“40 min 完整”。
- 缓存/去重只能省 34/10,000 行（0.34%），不改变数量级。

> 以上均为 C=12 历史假设下的结论。当前 lab 的 C=256 聚合投影下模型阶段不再是主墙
> （§10 旧敏感性表：C=256 模型 193.3 s，但 DETAIL 59 min + submit 19 min，40 min 仍不成立）；
> 历史 C=12 结论不能再用来描述当前候选。

---

## 6. 爬虫任务数量模型纠正

旧报告：

```text
318 remote_jobs / 6,761 rows × 10,000 = 470 tasks
```

错误：318 是 38 个快照的累计任务数，不是单快照比例。

只读重算（2026-12-04 生产库副本，原件 SHA 前后一致）：

- 冻结快照 38：6,759 行，其中 **6,671 行 crawl-required 且有 extLink**。
- 按 `(mall_key, mall_source_id, mall_name)` 分组、100 URL/片：
  **16 个组、74 个任务**。
- 318 个任务 state：COMPLETED 300 / MANUAL_REQUIRED 10 / RUNNING 3 /
  SUBMITTED 4 / SUBMIT_UNKNOWN 1；312 个 `-001`、3 个 `-002`、1 个 `-003`、
  2 个 legacy 名称。
- 318 个 payload 合计 7,453 成员、5,005 distinct URL；`crawl_work` 有
  7,456 distinct fingerprint。证明 318 是跨快照增量。
- 10K 正确外推：**109–111** 个任务（生成器实测 109）。
- 旧容量实验 101 个任务来自错误的 18 商城分布；修复后 `shape.py`
  使用实测 16 商城，10K 为 109。

修复：

- `shape.py` 18 → 16 实测商城，携带真实 `source_id`/`shop_name`；
  不再填充 `shopName`（否则每行一个 task），改填充 `vendorName`。
- `doubles.plan_crawl()` 按 3-key 分组、100 URL/片；身份元组包含
  `mall_source_id`，避免跨 source 误去重。
- 新增测试覆盖：同 mall 不同 source 拆任务、每组 ≤100、
  6,671 行/16 组 = 74 任务、shape 16 商城。

---

## 7. DETAIL 优化方案（研究，不在本轮改产品）

现状：

- 每行一次 `_stage`：`ensure_stage_work` + `claim_stage_work` +
  `complete_stage_work`，每行独立事务。
- `_detail_worker` 用全局 `detail.lock` 串行化；每请求后 0.5 s interval。
- 10K 只有 680 个 documentId 请求，但每行仍走一次 stage 状态机；
  DETAIL 虚拟阶段 3,549.6 s ≈ 59 min。

可安全优化：

| 优化 | 预期 | 前置 |
|---|---|---|
| DETAIL 按 documentId 批量 ensure/claim | 10K 事务降到 680 | 保持行级结果映射/幂等 |
| 4–8 有界 worker + 全局 token bucket | 680×5.22/8 ≈ 444 s | 上游 429/401 实测与授权 |
| 保留 0.5 s interval 的全局令牌桶 | 不放大 QPS | Provider/DETAIL 配额 |
| 跨日 DETAIL 缓存 | 省重复请求 | 价格/属性 TTL，业务确认 |

不接受：无界并发、直接去掉 0.5 s interval、假设存在批量 DETAIL 接口。

建议顺序：先批量 stage 事务（低风险），再有界 HTTP 池（需实测），
最后评估跨日缓存（需业务确认）。本轮不改产品 DETAIL 路径。

---

## 8. 爬虫提交/回收优化方案

提交：

- 10K 约 109–111 任务；11.35 s/任务上界 ⇒ **1,237–1,260 s（20.6–21.2 min）**，
  不是旧报告的 89 min。
- 可做 2–4 个有界 POST worker：durable `SUBMIT_INTENT`/`post_attempted` 不变；
  同一 task 只 POST 一次；响应丢失进 `SUBMIT_UNKNOWN`，不自动重试；
  任务名/逻辑键幂等；建任务与优先级更新分离。
- 预期 4 worker ≈ 310 s；招商局并发配额未验证，不能默认开启。
- 跨 tick 增量复用：318 累计 vs 单快照 74，稳态增量远小于全量 109。

回收：

| 口径 | 字段 | 不得混写 |
|---|---|---|
| 已处理 | `detail_success` / `model_success` | 本地阶段成功 |
| 已出表 | `published_rows` | 冻结快照可发布行 |
| 远端已完成 | `remote_completed_jobs` | 远端 COMPLETED |
| 远端未完成 | `remote_open` | 非终态 job |

生产尾部：9.1 h 后仍有 10 个未决远端任务，3 个 4 天后仍 RUNNING；
最快批次 ≤15 min。因此“40 min 完整”在远端语义上不成立；
只能定义“40 min 处理完本地阶段、远端异步完成”，或用
`COMPLETE_WITH_EXCEPTIONS` / 多窗口。禁止把远端未完成伪装成完整完成。

---

## 9. 18 项故障注入

最新运行：**18 PASS / 0 FAIL / 0 NA**（`scenarios.json/.md`）。

覆盖：快照漂移/整页重放/跨页重叠/coherent truncation 诚实标记/双侧超时/
DETAIL 超时/提交超时/响应丢失/长任务/丢失回调/重复任务与结果/模型 429/
迟到成功/worker 挂起/SQLite 锁/进程中断/发布中断/预算耗尽/并发竞争与调度重叠。

> 若某项 FAIL，必须保留 FAIL，不得放宽断言；本轮结果以
> `scenarios.json` 为准，报告只引用实际状态。

---

## 10. 历史敏感性对照（旧实验台，历史；不是当前候选）

> 本节全部数字来自旧实验台的历史运行：C=12 为 `20261210T-c12-candidate`，C=256 为修复前
> `20261210T-final-frozen`（旧实验台 12 worker + L/256）。它们只回答"旧假设下 40 min 是否成立"，
> 不是当前候选配置，也不是生产合同。当前容量实验台候选假设是 C=256 聚合投影（§3.3），
> 但 `LIVE_PROVIDER_NOT_VERIFIED` 不变。

| 配置（历史） | 10K 40min 出表 | 10K 全完成 | 模型阶段 | DETAIL | submit | 判定 |
|---|---:|---:|---:|---:|---:|---|
| C=12 旧候选（历史实验） | 69 | 11,050.6 s | 4,123.8 s | 3,549.6 s | 1,237.2 s | NOT_READY（历史判定） |
| C=256 旧敏感性（历史实验） | 662 | 5,651.8 s | 193.3 s | 3,549.6 s | 1,146.4 s | NOT_VERIFIED_SENSITIVITY |

- 旧 C=256 灵敏度下模型只需 3.2 min，但 DETAIL 59 min + submit 19 min，40 min 仍不成立；
  旧 662 行不是"模型解决"证据。
- C=256 的 Provider 配额、429、持续并发仍未验证（`LIVE_PROVIDER_NOT_VERIFIED`）：256 是当前代码
  硬上限/默认假设，不能据此宣称生产已可承受 256；但也不能再把 256 说成"不得配置"的产品限制。
- 若按修复后的 109 任务重算 submit，约 +91 s，全完成约 5,743 s；
  未重跑，标记 `RECOMPUTED_FROM_OLD_EVIDENCE`（历史重算）。

---

## 11. OFFLINE_VERIFIED vs NOT_VERIFIED

### 11.1 可离线证明

- 精确调用/任务计数：模型调用=有效行数；DETAIL=documentId 数；
  submit=分片任务数；harvest=任务轮询数。
- 冻结快照与输入逐行身份/顺序等价（四个尺寸均 True）。
- 预算/deadline/幂等/恢复/重复任务/发布中断/并发竞争。
- 18 项故障注入的可执行不变量。
- SQLite 大小/WAL/page/integrity；CPU/RSS/线程峰值。
- C=12 历史实验的数学吞吐与 40 min 可行性（历史实验，非当前候选）；当前代码的 C=256
  聚合投影见 §3/§10（仍非真实并行测量）。

### 11.2 必须授权隔离实测

- 模型 Provider：p50/p95/p99、QPS、持续 C≥28 的 429/Retry-After。
- SaaS/客户快照：页上限、截断语义、8.4 MB 生成时间。
- DETAIL：4/8 并发的 429/401 率、p95 延迟。
- 招商局：POST 并发配额、create→export 分布、远端尾部。
- 端到端真实 wall/CPU/RSS、锁等待 p95。

---

## 12. 生产真实容量验证计划

1. 业务书面确认口径 A；确认“处理完成 vs 远端完成”语义。
2. Provider 隔离租户实测 L 分布、QPS、429；不碰生产租户/库。
3. DETAIL 固定 100 documentId，4/8 并发测 429/401。
4. 用实测值替换 `LatencyProfile`，离线回放 1K/6K/10K/12K；
   这一步通过才谈生产窗口。
5. 生产单批次、可回滚、只读证据：1K → 6K → 10K；
   每步报告 `published_rows` 与 `remote_open` 双口径。
6. 只有 10K/40min、四计数 0、artifact 等价、无重复 POST 才升级 READY。

通过判据：`published_rows=10,000`、`remote_open=0`、`crawl_manual=0`、
`COMPLETE` 四计数 0、artifact 逐行等价、无 identity 漂移。
失败判据：任何远端未完成、429 熔断、非预期 TERMINAL_FAILED、
`COMPLETE` 但计数非 0、identity 漂移。

---

## 13. 复现命令

```powershell
$env:TEMP='E:\_zcode_tmp'; $env:TMP='E:\_zcode_tmp'
$env:PYTHONDONTWRITEBYTECODE='1'; $env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'
$env:PYTHONPATH='E:\.A中核运维\cnnc-phase1-fixes-20261210'
Set-Location 'E:\.A中核运维\cnnc-phase1-fixes-20261210'

E:\Python314\python.exe -B tools\capacity_lab\run_capacity.py `
  --rows 1000 6000 10000 12000 --profile conservative `
  --out 'E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\capacity\20261210T-c12-candidate'

E:\Python314\python.exe -B -m pytest tests\capacity -q
E:\Python314\python.exe -B -m pytest tests\test_model_scheduler_gate.py -q
```

> 以上是旧分支 C=12 历史复现记录。在当前工作树 `fix/cnnc-throughput-stability-20261210`
> 直接执行同一 `--profile conservative` 得到的是 **C=256 聚合投影**（§3.3），不是 C=12；
> 复现当前口径时请把 `PYTHONPATH`/`Set-Location` 指向当前工作树并使用新的输出目录。

---

## 14. 回滚

- 实验台主要为新增文件/测试；本轮另有 `SameProductPolicy` 构造期边界与
  `TickConfig.model_worker_limit` 两个加性改动。仅删除实验台不影响产品；
  回退产品改动需整体 revert 本轮提交。
- 产品策略边界与 `model_worker_limit` 是加性改动；回退需整体 revert 本轮提交。
- `config/same_product_match.json` 的 `max_concurrency` 当前为 256（Issue #55 恢复生产值）；
  `12` 是 `ca1f8f7` 自造的历史值，**不是**产品合同，不得再改回 12。
- 生产库无 schema 迁移；本轮只读复制，原件 SHA 未变。

---

## 15. Issue #55 第二轮更新（2026-12-10，续修）

分支 `fix/cnnc-throughput-stability-20261210`（BASE `a4eb8c7`）第二轮完成内容：

1. **MODEL 持久化开销逐项测量**（`tools/capacity_lab/persistence_profile.py`，可重复运行）：
   breaker 稳态成功写回 14.83 → 0.49 ms；batch claim 生命周期 29.00 → 2.82 ms；
   主线程 `claim+renew+complete` 49.90 → 38.22 ms/行（≈20.0 → 26.2 行/s）；
   gate+adapter 真实线程吞吐（32 并发/0.25 s）37.4 → 104.6 calls/s。
2. **256 档 20/512 错误分类与修复**：优化前 32/512~57/512 失败全部为连接阶段
   `ECONNREFUSED`、假 Provider 收到 0 请求；受控 A/B 证明与每线程重建默认 TLS
   context 强相关。共享进程级 `SSLContext` 后 256 档 0/512 错误、Provider 观测
   在途 256、140.5 QPS。`LIVE_PROVIDER_NOT_VERIFIED`。
3. **招商局 batch-bridge harvest 只读段 ≤3 路并发**：fake adapter 6 job × 80 ms 时
   串行 0.49–0.50 s → 3 lane 0.17 s（2.84–2.90x）；建任务、`crawlTaskManage/add`、
   Priority 写及其他远端写仍严格串行；单一绝对 deadline、`deferred` 哨兵、
   `results` 合并锁、逐 job 身份校验、故障隔离均有 RED→GREEN 测试。
   配置 `ZHAOSHANG_BATCH_HARVEST_READ_CONCURRENCY`（默认 3，允许 1..3，fail-closed），
   观测 counters `harvest_read_*`。
4. **F2/F3/F4 修复**：DETAIL 认证中断传播到 `FAILED`/`WAITING_USER`（DETAIL 请求行为未改）；
   `FinalizeReadiness.ready` 纳入 `detail_terminal`；`normalize_counts` 缺失/未知计数 fail-closed。
5. **全天增量 10K 模拟（已完成）**：见 `docs/audits/ISSUE55_INCREMENTAL_10K_20261210.md`。
   在生产证据节奏（500 初始 + 80 行/180s）下，真实 tick/closeout/materialize 引擎把
   10,000 行处理到 `FINALIZED`/`COMPLETE`（四计数全 0、出表 10,000、0 丢行/重复 POST、
   34 条合法重复保留、日终 backlog 0）；12:00 硬杀重启后最终 artifact identity multiset
   与 baseline 完全相同（SHA256 一致，仅幂等重放导致 DETAIL 请求 680→681）。
   增量到达把爬虫建任务碎片化为 385 个（单快照口径约 109 个），submit 成为最大聚合
   本地阶段（40.1%）——这是增量调度形态的优化重点，不是缺陷。10K/40min 不是验收指标。
6. 详细证据：`docs/audits/ISSUE55_MODEL_PERSISTENCE_20261210.md`、
   `docs/audits/ISSUE55_HARVEST_CONCURRENCY_20261210.md`、
   `docs/audits/ISSUE55_THROUGHPUT_STABILITY_20261210.md` §7-§15。
7. 仍未验证：真实 Provider / 真实招商局 / 生产库均未发压或写入；
   `LIVE_PROVIDER_NOT_VERIFIED` / `LIVE_REMOTE_NOT_VERIFIED` 保持不变。
   本文 §4-§10 的 C=12 结果保留为历史对照，不再代表当前产品合同；当前并发口径
   （256 上限 + 单点 resolver + 部署调参）见 §3。
