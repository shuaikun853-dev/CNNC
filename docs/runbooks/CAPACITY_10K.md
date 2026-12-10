# CAPACITY_10K — 10,000-row capacity model, offline lab and verdict

- 日期：2026-12-10（Asia/Shanghai）
- 适用产品树：B1 生产快照 `380ec48`（`fix/phase1-audit-findings-20261210`）
- 容量判定：**`CNNC_10K_CAPACITY_VERDICT=NOT_READY`**
- 配套离线实验台：`tools/capacity_lab/`（新增，离线、无网络、无生产库）
- 证据与结果：`E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\capacity\<timestamp>\`
  （`capacity_results.json/.md`、`scenarios.json/.md`、`run.log`）
- 独立事实底稿：`_run\cnnc-phase1-fixes-20261210\recon\R6_capacity.md`

> 本文件是**容量模型 + 离线实验台说明**。所有“实测”数字均标注来源；
> 所有外部边界延迟（模型/上游/DETAIL/招商局）在没有授权隔离 Provider 实测前
> 一律为 `NOT_VERIFIED`，不得当作真实容量通过。

---

## 1. 结论（先给判定）

**`CNNC_10K_CAPACITY_VERDICT=NOT_READY`**

理由（每条均有证据，详见 §3/§6/§8）：

1. **没有任何真实端到端 10,000 行测量**：生产 2026-12-04 实测批次是 6,761 行 SaaS
   快照行、460 个 DETAIL 指纹、6,759 次模型调用；10K 从未跑过。
2. **40 分钟预算（720 s tick + 1,680 s closeout）与全部流水线不相容**：按 12/04
   实测上界（DETAIL 5.22 s/请求、submit 11.35 s/任务、模型每调用 ≤4.97 s、
   remote 轮询 2.14 s/job），10K 的本地流水线估算为 **2.8–3.9 h**（乐观未验证假设下
   ≈53 min–2 h）；且 crawler 远端等待尾部是无界的（生产当天 9.1 h 后仍有 10 个
   未决远端任务、3 个 4 天后仍在 RUNNING）。
3. **模型不是唯一/首要瓶颈（对既有文档 B1 的修正）**：09:00 生产 tick 实测 462 次
   模型调用 @并发 4、耗时 573.475 s，给出**单次平均延迟 ≤4.965 s** 的算术上界；
   文档“150–290 s/次、10K 需 ≥2 h”的推断被该数据否定。0.88 call/s 是 tick 级
   争用速率，不是模型阶段上限。
4. **恢复性/完整性缺口未闭合前不能宣称 10K 通过**：持久 429 熔断、worker 硬超时、
   强制收口不得静默接受不完整行、`COMPLETE` 完整性门禁均需要修复并回归。
5. **没有授权隔离 Provider 实测**：模型 Provider 的真实延迟分布/QPS 配额/256 并发
   下 429 行为、上游 SaaS 页上限与 8.4 MB 响应生成时间、DETAIL 延迟、招商局
   create→export 完成时间均为 NOT_VERIFIED。
6. **离线全链路实验台已给出可复现的 40 分钟窗口容量**（口径 A、保守延迟画像）：
   1,000 行在 40 min 内全部完成；6,000 行窗口内完成 **1,971 行**；10,000 行仅
   **662 行**；12,000 行仅 **151 行**。10K/12K 全部完成分别需 **≈1.57 h / ≈1.96 h**
   模拟 wall clock（详见 §4.3）。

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

- **口径 A = 10,000 SaaS 行**（本容量模型采用）：≈680 个 `documentId`、≈1,027 个
  客户文档、单页响应体 **8.4 MB**、DETAIL 请求 ≈ **680**、爬虫任务 ≈ **470**
  （按生产 318/6,761 外推）。
- **口径 B = 10,000 客户文档**：≈**97,400** SaaS 行、≈**87 MB** 单页、≥17 页
  @6,000 行、DETAIL 请求 ≈**10,000**；40 分钟在任何 deadline 下都不成立。
  业务方尚未书面确认 A/B（`CNNC_STEP1_10K_TEST_REPORT_20261209.md:40`）。

---

## 3. 容量数学（公式 + 假设）

### 3.1 模型阶段（binary 策略强制 batch_size=1）

```
calls_model = rows                       # 1 row = 1 HTTP call
T_model(C,L) = rows * L / C
C_req(T)    = rows * L / T_model_window
QPS_req     = rows / T_model_window
```
- 并发现状（修复后）：代码硬上限 **12**，部署配置 `config/same_product_match.json` 已改为 12；
  任何策略/部署值超过 12 在启动时**直接失败**（不再静默 clamp 或 256 绕过）。单请求超时 180 s。
  下文 C=256 列仅用于复盘事故时段的吞吐与配额假设，**不是可再配置的运行档位**。
- 生产实测算术上界：`L ≤ 4 × 573.475 / 462 = 4.965 s`（`2026-12-04.log:5`；
  462 calls、`model_max_inflight=4`、tick 573.475 s）。
- tick 级速率：`462/573.475 = 0.806 call/s`（@4）与 `470/528.012 = 0.890 call/s`
  （@256）——并发提高 64× 只换来 1.1× tick 速率，说明该速率被其他阶段/争用限制。

| rows | C=12, L=4.965 s | C=12, L=180 s | C=256, L=4.965 s | C=256, L=180 s |
|---:|---:|---:|---:|---:|
| 1,000 | 414 s (6.9 min) | 15,000 s (4.2 h) | 19.4 s | 703 s (11.7 min) |
| 6,000 | 2,483 s (41.4 min) | 90,000 s (25.0 h) | 116 s (1.9 min) | 4,219 s (70.3 min) |
| **10,000** | **4,138 s (69.0 min)** | **150,000 s (41.7 h)** | **194 s (3.2 min)** | **7,031 s (117.2 min)** |
| 12,000 | 4,965 s (82.8 min) | 180,000 s (50.0 h) | 233 s (3.9 min) | 8,438 s (140.6 min) |

**10K 在 40 min 内的模型必需并发**：`C_req = 10,000×L/T_model`。
T=2,400 s：L=4.965→20.7；L=180→750。T=1,800 s：27.6 / 1,000。
C=12 只能容纳 `L ≤ 2.16 s`（T=1,800）或 `≤2.88 s`（T=2,400）；C=256 可容纳
`L ≤ 46.1 s`（T=1,800）。**即：ceiling 12 本身是 10K 墙；256 是否可用取决于
Provider 书面配额（NOT_VERIFIED）。**

### 3.2 完整本地流水线（按 12/04 实测上界）

```
detail : (460 req / 6,761 rows) × (≤5.22 s/req)     ≤ 0.355 s/row
submit : (318 jobs / 6,761 rows) × (≤11.35 s/job)   ≤ 0.534 s/row
harvest: (318 jobs / 6,761 rows) × 2.14 s/job      = 0.100 s/row
model  : L / C                                     = 0.414 (C=12) | 0.019 (C=256) s/row
fixed  : snapshot ~30 s + ingest ~10 s + finalize ~50 s ≈ 90 s
```
| rows | C=12 保守 | C=256 保守 | C=256 乐观（detail 1.5 s、submit 3 s、harvest 1 s） |
|---:|---:|---:|---:|
| 1,000 | 1,494 s (24.9 min) | 1,099 s (18.3 min) | 400 s (6.7 min) |
| 6,000 | 8,511 s (2.36 h) | 6,144 s (1.71 h) | 1,948 s (32.5 min) |
| **10,000** | **14,125 s (3.92 h)** | **10,090 s (2.80 h)** | **3,186 s (53.1 min)** |
| 12,000 | 16,932 s (4.70 h) | 12,198 s (3.39 h) | 3,805 s (63.4 min) |

### 3.3 预算代数

```
nominal = 720 s（tick 进程）+ 1,680 s（closeout 进程）= 2,400 s（40 min）
heavy   = (720−120) + (1,680−120) = 2,040 s        # 2 个 120 s reserve
hard    = 单进程 1,920 s（32 min）硬杀 → 单进程不可能跑满 2,400 s
closeout 发布前还需 ≥60 s；callback_timeout 不扣 reserve（历史缺陷）
```
- **40 min 内可用的“阶段工作”上限约 2,040 s**（远小于 2,400 s）。
- 若 T_model 只分到 1,800 s，则 `C_req = 27.6`（L=5 s）或 1,000（L=180 s）。

---

## 4. 离线容量实验台（`tools/capacity_lab/`）

### 4.1 架构

- **真实引擎**：`run_incremental_tick` + 真实 `DailyAuditStore`（SQLite、预算、
  租约、幂等、恢复全部走产品代码）。
- **六个外部边界替身**（`tools/capacity_lab/doubles.py`）：
  1. SaaS 快照（页大小/页上限/计数漂移/整页重放/跨页重复/截断/延迟）
  2. 客户快照（documentId/重复/延迟）
  3. DETAIL（真实 18 属性形状、延迟、429/401/NOT_FOUND）
  4. 爬虫建任务（batch 100 URL/片、超时、响应丢失、长任务）
  5. 远端回收（SUBMITTED→RUNNING→COMPLETED 时间状态机、丢失结果、未知对账）
  6. 模型 Provider（延迟分布/QPS/429/挂起/迟到成功/重复结果）
- **虚拟调度器**：按生产文档复现 720 s tick + 1,680 s closeout + 3 分钟触发布点 +
  IgnoreNew + closeout 300 s 观察节拍/120 s 发布预留；第一个 closeout pass 冻结
  权威快照（`finalize=True`）。
- **生产形状生成器**（`shape.py`）：25 字段/889 B 行、14.70 行/documentId、
  9.74 行/客户文档、34 条合法重复行、18 商城（lxwl/nbdeli/comix/zjmi/xhgj 头部）。
- **指标**（`metrics.py`）：阶段虚拟耗时、调用计数、SQLite 连接/操作数/库大小/
  WAL/page_count/busy_timeout、真实 CPU/RSS/线程峰值、完成度、artifact 等价
  （冻结快照身份与顺序逐行相等）、重复任务计数。
- 离线加速（仅实验台，产品语义不变）：连接池复用、`journal_mode=OFF`、
  `synchronous=OFF`、`locking_mode=EXCLUSIVE`；**产品/生产保持 WAL+FULL**。
  SQLite 操作数照常记录，可据此投影生产 durability 成本。
- 模型并发在**延迟记账**中建模：每次调用计 `L / C` 虚拟时间，N 次调用合计
  `ceil(N/C)×L`，与实际并发吞吐等价；引擎并发分支本身由仓库测试覆盖。

### 4.2 一键运行（root agent 在代码冻结后使用）

```powershell
$env:PYTHONPATH="E:\.A中核运维\cnnc-phase1-fixes-20261210"
$env:TEMP="E:\_zcode_tmp"; $env:TMP="E:\_zcode_tmp"
$env:PYTHONDONTWRITEBYTECODE="1"; $env:PYTHONIOENCODING="utf-8"
E:\Python314\python.exe -B tools/capacity_lab/run_capacity.py `
  --rows 1000 6000 10000 12000
```
输出：`_run\cnnc-phase1-fixes-20261210\capacity\<timestamp>\`
（`capacity_results.json/.md`、`scenarios.json/.md`、`run.log`）。
可单独跑 `--profile optimistic`、`--no-scenarios`、`--rows 10000`。
实验台 bootstrap/冒烟：`E:\Python314\python.exe -B -m pytest tests/capacity -q`。

### 4.3 离线结果（2026-12-10 `20261210T-final-frozen`，代码冻结后复跑，保守延迟画像）

| rows | 全部完成 | 40 min 内完成行数 | 全完成 wall clock | 阶段虚拟秒（detail/submit/model/harvest） | 真实耗时 | DB | RSS 峰值 | artifact 逐行等价 |
|---:|---|---:|---:|---|---:|---:|---:|---|
| 1,000 | 是 | **1,000** | 1,194 s | 355 / 261 / 19 / 220 | 11.1 s | 4.1 MB | 91 MB | 是 |
| 6,000 | 是 | **1,971** | 3,616 s（60 min） | 2,130 / 783 / 116 / 327 | 157.7 s | 24.8 MB | 189 MB | 是 |
| **10,000** | 是 | **662** | **5,652 s（94 min）** | 3,550 / 1,146 / 193 / 454 | 383.0 s | 41.4 MB | 273 MB | 是 |
| 12,000 | 是 | **151** | 7,058 s（118 min） | 4,260 / 1,487 / 232 / 608 | 521.0 s | 49.7 MB | 316 MB | 是 |

- 整轮 1k/6k/10k/12k + 18 故障注入真实总耗时 **523.5 s（≈8.7 min）**，满足“一次命令、
  <15 min”的运行约束；四个尺寸并行执行（每尺寸独立进程/独立 SQLite）。
- 调用计数（10K）：模型 9,967 次、DETAIL 680 次、爬虫建任务 101 个、远端任务 101；
  重复任务尝试 **0**；SQLite 操作 198,255 次（生产 durability 成本可据此投影：
  `198,255 × 生产单事务成本`）。
- 故障注入：**18 PASS / 0 FAIL / 0 NA**（证据 `scenarios.json/.md`）。

  > 修正说明：`20261210T0920-final` 曾报 14 PASS / 4 FAIL。复核后确认 4 个 FAIL 是**实验台
  > 输入/断言缺陷**，不是产品缺陷；实验台已修正并复跑：
  > 1. `02_whole_page_replay`/`03_cross_page_duplicate` 原先用 `page_size=2`（低于文档化的
  >    `REPLAY_CHECK_MIN_PAGE_SIZE=50` 门限）和“单行重叠”（文档明确不可与合法重复区分的形态）
  >    构造，导致守卫按设计不触发；改为真实页大小（50）与 2 行连续边界重叠后，生产适配器
  >    正确抛出 `SnapshotConsistencyDrift`。
  > 2. `04_coherent_truncation` 原先把 `unverifiable_total` 标记找在 adapter 的 page evidence 上；
  >    该标记由 runtime discoverer 写入 `DiscoveredState.evidence`。改为驱动真实
  >    `snapshot_discoverer` 后验证 `unverifiable_total=true`、
  >    `consistency_basis=count+page_payload_digest+boundary_overlap`；同时保留“coherent
  >    truncation 本质上不可检测”的诚实边界（不伪造检测成功）。
  > 3. `10_lost_callback_result` 原先要求“harvest 自动恢复丢失的 per-crawl 结果”；没有精确
  >    同 job 兄弟行时该期望不可能成立。改为验证 WP3 真实契约：终态 job（COMPLETED）下遗留行
  >    不得停在 attempt 状态，必须被 tick sweep 解析为 `MANUAL_REQUIRED` 并带诊断证据。

完整机器可读结果：`capacity_results.json`、`scenarios.json`；人类可读：
`capacity_results.md`、`scenarios.md`、`run.log`。证据目录：
`E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\capacity\20261210T-final-frozen\`。

---

## 5. 瓶颈排序（10K，口径 A，完整运行）

| # | 瓶颈 | 证据 | 量级 |
|---:|---|---|---|
| 1 | **远端爬虫往返 wall clock** | 生产尾部：9.1 h 后 10 个未决任务、3 个 4 天后仍 RUNNING；最快批次 ≤15 min | 无界；单凭此条即令“40 min 完整 10K”不成立 |
| 2 | **爬虫建任务串行节拍** | 串行 `_submit`；470 任务按 11.35 s/任务 ≈ 89 min（超过整个 40 min 预算 2.2×） | 需要 2–3× 并行/批量 |
| 3 | **DETAIL 串行 + 0.5 s 间隔 + 全局锁** | 680 请求；≤0.355 s/row 上界；5.22 s/req 上界下 ≈59 min；若给 600 s 窗口需 ≤0.9 s/req（L_d≤0.38 s）或并行 | 需要延迟实测 + 并行化 |
| 4 | **模型并发/配额** | C=12 ⇒ 69 min（L=4.965）；C=256 ⇒ 3.2 min，但配额未验证 | 需要 Provider 实测 |
| 5 | 快照单页内存/体积 | 8.4 MB body / 34.9 MB parse / 100–200 MB 瞬时 | 10–60 s + 内存风险 |
| 6 | SQLite 单写者/写放大 | 80.6 MB DB/6.7K 行 ⇒ ~120 MB@10K；busy_timeout 5 s | 锁等待未测 |
| 7 | 预算/调度信封 | 720/1,680/32 min；19 次 skipped；median tick 85 s、model-heavy 322–616 s | 有效窗口 ≈4–13 个进程槽 |
| 8 | finalize/materialize | 6,689 行 ≈35 s | 10K ≈50 s，非主要墙 |

**修正既有文档 B1**：模型阶段不是 #1；B2（256 绕过 12 上限）、B3（429 不持久）、
B4（worker 卡死）、B7（强制收口静默接受不完整）依旧有效。

---

## 6. 40 分钟信封可达到的容量（模型 + 离线实测）

- **离线实测（保守延迟画像，§4.3）**：40 min 窗口内
  - 1,000 行：**1,000 行全部完成**；
  - 6,000 行：**1,971 行**；
  - 10,000 行：**662 行**；
  - 12,000 行：**151 行**。
  即当前架构的 40 min 有效容量约 **1.5–2.0 K 行**（与小批量时更多、大批量时因
  排队/远端等待只剩数百行）。
- **按实测上界（解析式）**：10K 本地流水线 **2.80 h（C=256）/3.92 h（C=12）**；
  40 min 本地容量约 **1.5–2.0 K 行**（模型口径与解析口径一致）。
- **乐观未验证假设**：10K 仍需 **53.1 min**（C=256）；40 min 容量 ≈6.6 K 行。
- **远端完成语义**：即使本地吞吐达标，10K 需 ≈100–470 个远端任务；生产尾部表明
  “40 min 内完整”不成立，只能定义为“40 min 内处理完本地阶段、远端异步完成”。
- 因此可达容量表述（可辩护）：
  - `1,000 行`：**CONDITIONAL**（40 min 窗口内可全部完成，仍需真实 Provider/上游实测确认）；
  - `6,000 行`：40 min 内完整 **NOT_READY**（离线实测窗口内仅 1,971 行）；
  - `10,000 行`：40 min 内完整 **NOT_READY**（离线实测窗口内仅 662 行）；
  - `12,000 行`：**NOT_READY**（离线实测窗口内仅 151 行）。

---

## 7. 达到 10K/40min 所需资源（若业务强行要求）

| 资源 | 要求 |
|---|---|
| 模型 Provider | 实测并书面确认 `C_req ≥27.6`（L≈5 s）或 ≥750（L=180 s）；QPS ≥5.56/s；256 并发下 429 行为与退避策略 |
| DETAIL | 实测延迟；将 680 请求压进 ≤600 s（≤0.9 s/req，含 0.5 s interval）或按文档并行化 |
| 爬虫建任务 | 470 任务压进 ≤900 s（≥0.52 job/s，约为当前观测的 5–6×） |
| 远端任务 | 预提交/滚动多窗口，或明确“处理 vs 完整”语义；`COMPLETE_WITH_EXCEPTIONS` 门禁 |
| SQLite | ~120 MB DB + WAL 余量；锁等待 p95 实测；保留批量写 |
| 主机 | 256 线程 + 100–200 MB 快照峰值 + Python RSS；实测 CPU/RSS |
| 预算/调度 | 消除 out-of-tree 命令抢锁（12/04 丢 45 min）与 skipped tick；多窗口方案 |
| 前置修复 | 持久 429 熔断、worker 硬超时、强制收口标记不完整行、`COMPLETE` 完整性门禁 |

---

## 8. OFFLINE_VERIFIED vs NOT_VERIFIED

### 8.1 可离线证明（本实验台 + 组件级）
- 精确调用/任务计数：模型调用=行数；DETAIL=documentId 数；submit=分片任务数；
  harvest=任务轮询数；冻结快照与输入逐行身份/顺序等价。
- 预算代数与 deadline 行为（600 s tick 重活窗口、1,560 s closeout、32 min 硬杀、
  120 s/60 s 预留、软模型预留、`callback_timeout` 语义）。
- 阶段顺序/幂等/恢复：crash、同批重启、重复任务、重复结果、丢失回调、SQLite 锁/
  租约、发布中断（持久化 intent 恢复）、预算耗尽、并发竞争、调度重叠。
- 快照成本：10K=8.4 MB body/0.457 s parse/34.9 MB tracemalloc 峰值（真实行形状）；
  12K 数值；100–200 MB 瞬时估算可继续用 RSS 采样校准。
- SQLite 行为：DB/WAL 增长、成员复用、写放大、注入锁下的失败语义、单写者吞吐。
- 调度槽模型：40 分钟内 3 分钟触发/IgnoreNew 能保留多少进程槽。
- 18 项故障注入的可执行不变量：最新全量运行（`20261210T-final-frozen`）
  **18 PASS / 0 FAIL / 0 NA**。早先 `20261210T0920-final` 的 4 个 FAIL 已复核为实验台
  输入/断言缺陷（页大小低于文档门限、单行重叠属文档化不可检测形态、标记查错层、
  “无精确兄弟行时自动恢复”本身不可成立），修正后复跑全部 PASS；详见 §4.3 修正说明。

### 8.2 必须授权隔离 Provider 实测（否则 NOT_VERIFIED）
- 模型 Provider：真实 per-call 延迟分布（p50/p95/p99）、QPS 配额、**持续 256 并发**
  行为、429 映射、请求/响应体量。
- SaaS/客户快照：真实页上限/截断语义、8.4 MB 响应生成时间、负载下超时率。
- DETAIL：真实延迟分布、429/401 率、负载下载荷大小。
- 招商局：POST 延迟、create→progress→export 完成时间分布（远端等待）、导出/SQL 延迟。
- 端到端 1k/6k/10k/12k 真实 wall clock、CPU/RSS 峰值、锁等待。
- 10K 生产形状数据量验证（生产单批仅 6,761 行）。

**本仓库当前没有任何授权隔离 Provider 实测记录**；离线实验台的延迟参数是
“规划输入”（来自 12/04 生产证据的上界），不是实测分布。

---

## 9. 升级为 CONDITIONAL 的条件（全部满足）

1. 业务书面确认口径 A；若为 B 则按 ≈97,400 行重做容量模型。
2. 授权隔离 Provider 实测模型 L/QPS/429 与持续 256 并发。
3. 实测 DETAIL/submit/Zhaoshang 往返分布，并用实测值重跑 §3.2/§6。
4. DETAIL 并行化或 interval 调整 + submit 并行/批量（代码 + 测试）。
5. 远端等待策略与“处理 vs 完整”语义落地（`COMPLETE_WITH_EXCEPTIONS`）。
6. 恢复性/完整性修复上线：持久 429 熔断、worker 硬超时、强制收口不得 `COMPLETE`。
7. 离线实验台 1k/6k/10k/12k + 18 故障注入全部 PASS（**当前 18/18 PASS**）；
   仍未满足的是真实 Provider/上游吞吐与 40 min 预算的数学不兼容。
8. 生产部署路径（B1→部署）可回滚。

---

## 10. 回滚/风险

- 实验台为新文件（`tools/capacity_lab/`、`tests/capacity/`、本 runbook），不改产品代码；
  删除即可回滚，不影响生产。
- 实验台 SQLite 加速只用于离线测量，不代表生产 durability；生产为 WAL+FULL。
- 生产代码当前仍运行未提交工作树；容量结论不构成上线批准。
