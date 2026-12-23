# Issue #55 / PR #56 最终验收轮修复报告（2026-12-11）

> **历史说明（2026-12-11 最终收口轮）**：本文件记录上一轮验收修复。其 §4 P2/P3 的
> “锁超时降级 best-effort 追加”和“Provider 配额只靠各进程环境变量一致”已被本轮
> `docs/audits/ISSUE55_FINAL_STABILITY_CLOSEOUT_20261211.md` 取代：现在锁超时改为
> 进程级 spill（不再无锁写共享 JSONL），Provider 配额由 scope 权威 `provider_quota.json`
> 统一并 fail closed。其余内容保留为上一轮历史证据。

- 仓库：`shuaikun853-dev/CNNC`
- 分支：`fix/cnnc-throughput-stability-20261210`
- 修复前 HEAD / 工作区：`b3976e2ff9ca93eb049f410c54b43ae709932bd5`，工作区干净
- BASE：`a4eb8c7`；PR #56：**OPEN / DRAFT**，base `baseline/step1-candidate-20261210`，远端 head 与 `b3976e2` 一致
- 本轮状态：**工作区修复已完成，未 commit / 未 push**（任务未授权）；PR 未合并、未部署
- 证据目录（本机、未提交）：`E:\.A中核运维\cnnc-throughput-stability-20261210\_run\issue55-acceptance-20261211\`

> 本轮只修独立验收发现的问题：文档 C=12 残留、MODEL 多进程并发边界、MODEL 审计 JSONL
> 跨进程追加、过期文档、CI 覆盖。不重改已验收业务逻辑；未调用真实 Provider / 招商局，
> 未写生产数据库，未修改计划任务。

---

## 1. 问题与根因

| # | 验收问题 | 根因 |
|---|---|---|
| P1 | `CAPACITY_10K.md` §3 仍把 C=12 写成"产品硬上限，构造期强制" | §3 残留 `ca1f8f7` 旧分支的容量实验口径，与 §1（硬上限已恢复 256）自相矛盾；`model_worker_limit=1` 被误读成产品限制 |
| P2 | `ModelExecutionGate` 只约束本进程 | `threading.Condition + _active + _configured_limit` 是进程内状态；`get_gate()` 每进程单例。计划任务 `IgnoreNew` 只互斥同一计划任务自身，人工文件入口 / `audit_saas_json_file.py` / Dashboard 分析接口 / 不同业务日期 tick 都可成为并发模型进程 → Provider 侧总在途 = 各进程 bound 之和，无全局上限 |
| P3 | `model_call_audit.jsonl` 跨进程追加有丢行/截断风险 | `_append_audit` 只有进程内 `threading.Lock`；`_infer_scope` 未显式设 scope 时回退同一 `default_runtime_root()/business_date`，两进程可同时写同一 JSONL。Windows `O_APPEND` 文本写在独立 handle 间非原子 |
| P4 | 其他过期口径 | `STEP_1_INCREMENTAL_SCHEDULER.md` 的"批次基线 10、并发为 1"已被当前代码（batch 恒 1；并发由 resolver + 批次策略决定）淘汰；`STEP_1_PRICE_AUDIT.md` 的 `TITLE_MATCH_MODEL_CONCURRENCY='4'` 需要明确是独立入口线程上限 |
| P5 | Issue #55 模型测试未进 CI | `tests/test_issue55_*`、`tests/test_model_scheduler_gate.py`、`tests/capacity/test_persistence_profile_contract.py` 不在 `.github/workflows/critical-safety-tests.yml` 测试清单 |

调查中还证实一处**既有行为差异**（不是本轮引入，也不在本轮改动范围）：
生产 `attributes_binary_v1` 路径在 MODEL 阶段前由 `_config_for_policy` 采用批次策略
`max_concurrency`（`config/same_product_match.json` = 256），因此启动日志
`model_config_effective.effective_concurrency`（受 `TITLE_MATCH_MODEL_MAX_CONCURRENCY` 影响）不是
binary tick 的最终并发；仅改该 env 值不能把 binary tick 降到 12。已写入文档并列为剩余风险，
未修改该已验收逻辑（详见 `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md` §7）。

---

## 2. 修复内容（实际修改文件清单）

| 文件 | 类型 | 内容 |
|---|---|---|
| `app/services/model_execution_gate.py` | 代码 | ① `ModelExecutionGate` 增加跨进程槽位 admission（`<runtime root>/_model_gate/slot_NNN.lock`，复用 `ProcessLock`；槽位数 = `min(Provider 配额, 256)`；`begin_call` 进程内槽位后申请、`end_call` finally 释放；崩溃由 OS 释放；目录不可写降级为历史进程内 bound；饱和扫描 10→250ms 退避）；② `model_call_audit.jsonl` 追加在保留线程锁之外增加 `<audit>.lock` 跨进程 `ProcessLock`（有界等待 10 s、无竞争路径仅一次锁周期/懒探测、崩溃释放、不可用降级 best-effort + stderr 告警，无新增 per-record fsync）；③ scope run dir 落在部署 root 之外时使用隔离槽位注册表（测试/离线实验不污染部署注册表）；④ 模块 docstring 明确"进程内 bound + 跨进程共享槽位" |
| `tests/test_issue55_model_cross_process.py` | 新增测试 | 5 个真实多进程测试：2 进程 × 400 条审计 JSONL 完整性；审计锁持有者未释放时写者等待；审计锁持有进程被 kill 后不阻塞；2 进程共享 Provider 并发上限（barrier 同步 + loopback 假 Provider，峰值必须 ≤2 且 ≥2）；2 进程持槽时第三方 `begin_call` 必须 `ModelSlotTimeout`、kill 后槽位重用 |
| `tests/test_issue55_model_concurrency.py` | 测试卫生（无断言语义变更） | 去掉硬编码 `E:\...` worktree 路径（改为按 `__file__` 解析）；无 scope 的 gate 并发测试显式设置 `CNNC_MODEL_RUNTIME_ROOT=tmp_path` 以隔离运行产物 |
| `docs/runbooks/CAPACITY_10K.md` | 文档 | §3 按当前代码重写（五个口径分开、256 硬上限、resolver 两段解析、`model_worker_limit=1`=容量实验执行器限制）；§1/§4/§5/§10/§11/§15 的 C=12 全部标为历史实验；§3.4 全仓并发提及分类表（含两条已更正的 current-code 注释/help）；生产 `data/model.env` 观测值说明；跨进程补充 |
| `docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md` | 文档 | 删除/改写"批次基线 10、并发为 1"；写明 batch 恒 1、并发由 resolver + binary policy 决定；调参表口径修正；部署观测（12）的准确含义；跨进程共享槽位与审计锁说明；日锁不覆盖人工文件入口 |
| `docs/runbooks/STEP_1_PRICE_AUDIT.md` | 文档 | 保留 `TITLE_MATCH_MODEL_CONCURRENCY='4'` 并解释它是 work_01 文件入口线程上限（不是产品硬上限、不与增量键相加）；跨进程共享槽位说明 |
| `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md` | 新增文档 | 模型并发边界架构说明：入口清单/互斥关系、Task Scheduler `IgnoreNew` 证据、跨进程槽位设计与崩溃恢复、Provider 配额一致性前提、429 breaker 关系、审计锁设计与成本、验证与剩余风险 |
| `TESTING.md` | 文档 | 补充模型并发两段解析口径、跨进程测试命令、跨进程槽位/审计锁要求 |
| `tools/capacity_lab/doubles.py` | 注释（无行为变更） | 更正 `LatencyProfile` 旧 docstring 中"产品硬上限 (12)"与"above 256 inexpressible"的不准确描述（`unverified_sensitivity` 例外） |
| `app/workflows/incremental_price_audit.py` | 注释（无行为变更） | 更正 `TickConfig.model_worker_limit` 旧注释的 C=12 聚合投影描述为 C=256 |
| `tools/capacity_lab/run_capacity.py` | help 文本（无行为变更） | 删除 `--day-cap-seconds` help 中过期的 C=12 时长断言 |
| `.github/workflows/critical-safety-tests.yml` | CI | 现有单一 workflow 的 pytest 清单追加 5 个 Issue #55 模型/容量测试文件；注释如实描述 loopback/临时目录边界；未新增第二套 workflow |

未改动：已验收业务逻辑、`MAX_CONCURRENCY`（保持 256）、招商局并发表、SUBMIT_UNKNOWN、
TLS context 复用、breaker 稳态优化、F2/F3/F4、全天 10K 流程、SQLite 持久化、计划任务注册。

---

## 3. Task 1：C=12 文档冲突核查结果

- `docs/runbooks/CAPACITY_10K.md` §3 已重写为"五个口径"（产品策略硬上限 / Provider 配额 /
  resolver 有效并发 / 实际 worker 数 / 容量实验虚拟吞吐），明确 **当前产品模型硬上限 = 256**；
  `model_worker_limit=1` 明确为**容量实验台执行器限制**，不是产品硬上限；C=12 表格全部标为历史实验。
- 全仓 grep `MAX_CONCURRENCY = 12` / `max_concurrency = 12` / `model_concurrency = 12` / `C=12` /
  `并发为1` / `concurrency=1` / `concurrency=4`：命中逐项分类（完整表见 CAPACITY_10K §3.4），
  结论为 current effective config / historical experiment / independent entry thread limit /
  capacity-lab executor limit / retired product limit / unrelated 六类；**不存在把 C=12 描述为当前
  产品合同的残留**。
- `STEP_1_INCREMENTAL_SCHEDULER.md`：旧句"批次基线 10、并发为 1"已按代码修正（每次 HTTP 单 target；
  并发由 resolver + 批次策略决定；`effective_concurrency=1 / batch=10` 只属于不调用模型的
  lifecycle-only 分支）。
- `STEP_1_PRICE_AUDIT.md`：`TITLE_MATCH_MODEL_CONCURRENCY='4'` 核实为有效独立文件入口配置
  （`TITLE_MODEL_CONCURRENCY_MAX=4`，env 只能下调；每次 HTTP 仍过 gate），保留并解释。
- 同一产品配置不再在不同 runbook 中矛盾：文档统一指向 `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md`。

---

## 4. Task 2：MODEL 多进程并发核查与修复

### 4.1 入口与互斥（只读证据）

完整证据见 `_run/issue55-acceptance-20261211/MODEL_ENTRY_EVIDENCE.md`（工作区 HEAD `b3976e2` 快照）：

| 入口 | 独立进程 | 自身并发上限 | 与其它入口互斥 |
|---|---|---|---|
| 计划任务 tick/closeout（`CNNC-PriceAudit-Incremental`） | 是 | binary policy 采用策略 256，再受 Provider 配额/429 ramp | 同业务日 runtime command 共用 `incremental_price_audit.lock` |
| 手工 tick/finalize/closeout（同日） | 是 | 同上（同一 tick engine） | 同上（日锁） |
| `recover-model` | 是 | 串行 batch（单次 1 个在途 HTTP） | 同上（日锁冲突返回 `ALREADY_RUNNING`） |
| `scripts/audit_saas_excel_file.py --use-model` | 是 | work_01 线程 ≤4 | **不获取日锁** |
| `scripts/audit_saas_json_file.py`（固定 use_model） | 是 | ≤4 | **不获取日锁** |
| Dashboard `/workflows/same-product-approval/audit-saas-json` | 常驻 uvicorn | ≤4 | **不获取日锁**（本机 token 门禁；服务未加载 model.env 时无凭据 fail closed） |
| finalize（预计算 model 结果） | 是 | 0 次 HTTP | 同业务日 runtime 日锁 |
| 外部脚本导入 adapter | 任意 | gate 默认 256 | 无 |

补充证据：不同业务日期的 tick / recover-model 使用**不同**日期目录锁，因此 D1 与 D2 可并发；生产
scheduler 日志（`_run/.../MODEL_ENTRY_EVIDENCE.md` §9）显示单个 tick 进程在 2026-12-04 达到
`model_max_inflight=256`（470 次调用），证明 256 单进程上限可达，但生产未部署 gate（`cnnc-prod-runtime`
HEAD `49bcd0d` 早于 WP2），所以**没有跨入口并发调用/审计 PID 证据**——这是数据缺口，不是否定结论；
跨进程并发可能性由代码路径与调度关系证明。

Windows Task Scheduler 只读核对（2026-12-11）：生产任务 `MultipleInstances=IgnoreNew`、`ExecutionTimeLimit=PT32M`，
注册脚本只注册一个任务（四个 trigger 共用 action），现有测试 `tests/test_incremental_audit_operations.py:1170`
断言 `MultipleInstances == "IgnoreNew"`。**结论：计划任务自身互斥成立，但生产模型入口不只有计划任务；
整体属于情况 B（多个独立进程可同时调用同一 Provider），不能把 scheduler IgnoreNew 当作全局并发安全证明。**

### 4.2 修复决策与实现

按任务"情况 B"要求实现最小跨进程并发控制，复用现有 `ProcessLock`：

- 槽位目录 `<runtime root>/_model_gate/`，锁文件由 OS 字节锁持有；槽位数 = `min(Provider 配额, 256)`。
- `begin_call`：429 breaker → 进程内槽位 → 跨进程槽位；`end_call` 的 `finally` 先释放跨进程槽位再释放进程内槽位。
- 进程异常退出/被 kill → OS 自动释放，不会永久占用；槽位不承载租约到期语义，不会把已提交请求误判为结束。
- 正常竞争时扫描间隔从 10 ms 退避到 250 ms；进程内、跨进程两段等待各自 `min(timeout, 30 s)` 且顺序执行，
  并受 scope 模型 deadline 约束；超时抛 `ModelSlotTimeout` / `ModelBudgetExhausted`，与既有进程内语义一致；
  429 熔断/渐进放量逻辑未改。
- 多槽位共享信号量，**不是**把所有模型请求串行的单一文件锁。
- Provider 配额要成为全局上限须在所有入口进程环境一致设置（`data/model.env` 不喂该键）；否则共享上限为 256 硬上限。

### 4.3 总并发计算（不是 260）

不受控最坏情况 = 各独立进程 bound 之和。按"每种入口各一个进程"的可同时组合计算（证据报告 §10）：
计划任务 tick 256 + 另一业务日期手工 tick 256 + 另一日期 `recover-model` 1 + 文件入口 4 + JSON 入口 4 +
Dashboard API 4 = **525**；每多一个手工文件入口 +4、每多一个其它日期 tick +256，理论上限
= 256 × 并发进程数（进程数无代码上限）。**因此不能把 256 与 4 相加成 260 当作模型**。
本轮修复后：所有入口合计在途 ≤ `min(Provider 配额, 256)`，且每个进程仍受自己的 resolver/policy bound
与 429 ramp 约束；"tick 的策略 bound + 文件入口 4" 只是在共享上限内的并行使用，不是可加总的独立配额。

---

## 5. Task 3：MODEL 审计 JSONL 跨进程追加

- 保留线程级 `_AUDIT_APPEND_LOCKS`；新增 `<audit>.lock`（`ProcessLock`）包住单次写：
  - 正常锁竞争等待（≤10 s，2 ms 轮询）→ 不丢行；
  - 持有者崩溃/被终止 → OS 释放，后续追加无需人工清理；
  - 锁不可用/异常卡死 → 打印 `model_gate_audit_lock_timeout` 并降级为历史 best-effort 追加（审计失败绝不使模型请求失败）。
- 路径与 JSONL 字段契约不变；仍只 `flush`，未新增 per-record `fsync`；未引入 SQLite 审计库/新日志框架。

---

## 6. TDD / 真实多进程验证证据

| 步骤 | 命令/结果 | 证据 |
|---|---|---|
| 基线（修复前，既有测试） | `pytest tests/test_issue55_model_persistence.py tests/test_issue55_model_concurrency.py tests/capacity/test_persistence_profile_contract.py -q` → **26 passed in 16.79 s** | `baseline-target-tests.log` |
| RED（新增跨进程测试，修复前） | 同一文件 → **5 failed in 8.34 s**：2 进程审计丢行（pre-fix 独立探针 5/5 次丢 4–76 行）、跨进程 Provider 峰值 4 > 2、`begin_call` 不超时、审计锁/槽位 API 不存在 | `RED_cross_process_pre_fix.log` |
| GREEN（新增测试，修复后） | `tests/test_issue55_model_cross_process.py` → **5 passed**；与 concurrency 合并回归 **13 passed in 12.30 s**（review 修复后最终代码）；2×400 行审计总行数精确、每行 JSON 可解析、PID/source/序号完整；Provider 在途峰值 = 2 且非串行；kill 后槽位立即复用 | `GREEN_cross_process_after_review_fixes.log` |
| GREEN（既有模型回归） | persistence + concurrency + scheduler_gate + capacity contract → **46 passed in 27.28 s**（review 修复后最终扩展回归并入下一行 124 passed） | `GREEN_existing_model_tests.log` |
| GREEN（模型相关扩展回归，最终代码） | 上述 + cross_process + capacity + title retry + transient recovery → **124 passed in 34.77 s** | `FINAL_model_suite.log` |
| 文档一致性 | `tests/test_context_documents.py` → **5 passed** | 本地输出 |
| 全量回归 | `pytest tests -q` → **8 failed / 5238 passed / 10 skipped / 1 xfailed in 28:00**；8 个失败均为环境/负载因素（7 个本机缺 pwsh、1 个负载敏感 flaky），已在基线树复现/复跑证明与改动无关（见 §8） | `FULL_TEST_SUITE_FINAL.log` |

多进程测试是真实 `subprocess.Popen([sys.executable, ...])` 子进程，不是线程伪装；只用 `tmp_path` 与
loopback 假 Provider，无真实认证文件/生产路径/外部网络。

---

## 7. CI（Task 4）

- 只修改现有 `.github/workflows/critical-safety-tests.yml` 的 pytest 清单，追加：
  `tests/test_issue55_model_persistence.py`、`tests/test_model_scheduler_gate.py`、
  `tests/test_issue55_model_concurrency.py`、`tests/capacity/test_persistence_profile_contract.py`、
  `tests/test_issue55_model_cross_process.py`；未新增第二套 workflow，未删除既有条目，
  `--deselect` / `-q -l --timeout=600 --timeout-method=thread` 原样保留。
- 本地证据（Windows Python 3.14.5，pytest 9.1.0，`TEMP/TMP=E:\_zcode_tmp`）：
  - 5 个新增文件单独运行 **51 passed**，隔离墙钟合计 77.23 s；干净 checkout 模拟 5 文件合并
    **51 passed in 45.93 s（wall 53.67 s）**；
  - 修改后 YAML 清单 `--collect-only -q`：**2589 collected / 0 errors**（HEAD 基线 2538，delta +51）；
  - YAML 重新解析通过（5 steps、`timeout-minutes: 30` 保留、无 `#` 折叠进 `run: >`）。
  - 全部只用 loopback `127.0.0.1:0` 假 Provider + `tmp_path` + 合成 key；不读生产路径/真实认证/生产库。
- **GitHub Actions 未实际运行**（本轮未授权 push）：`CI_PASSED = NOT_VERIFIED`（仅本地等价测试通过）。
- 证据：`_run/issue55-acceptance-20261211/CI_COVERAGE_AUDIT.md`（ci-guard 产出，含候选表/diff/collection/风险）。
- CI 审计发现的环境耦合（非失败）已按 Standards 审查修正：scope run dir 落在部署 root 之外时使用
  隔离槽位注册表，无 scope 的 gate 测试显式设 `CNNC_MODEL_RUNTIME_ROOT=tmp_path`，CI 注释不再声称
  "仅 tmp_path"。最终套件运行期间 worktree 部署 registry 无新增写入（证据见 §8）。

---

## 8. 全量回归与门禁检查

任务要求的三条回归命令（最终代码、TEMP/TMP 指向 E: 临时目录）：

| 命令 | 结果 |
|---|---|
| `pytest tests/test_issue55_model_persistence.py -q` | **17 passed in 7.31 s** |
| `pytest tests/test_issue55_model_concurrency.py -q` | **8 passed in 3.45 s** |
| `pytest tests/capacity/test_persistence_profile_contract.py -q` | **1 passed in 1.14 s** |
| 扩展模型回归（cross-process + persistence + concurrency + scheduler_gate + tests/capacity + title retry + transient recovery） | **124 passed in 34.77 s** |

完整 pytest（`pytest tests -q -p no:cacheprovider --timeout=600 --timeout-method=thread`）：

```
8 failed, 5238 passed, 10 skipped, 1 xfailed, 2 warnings in 1680.69s (0:28:00)
```

8 个失败已逐项定性，**全部与本轮改动无关**：

1. `tests/test_runtime_artifact_retention.py` 7 个失败：测试要求 `shutil.which("pwsh")`，本机未安装
   PowerShell 7（仅 `powershell.exe` 5.1），断言在任何 app 代码导入/执行前失败。用 `git archive HEAD`
   解出的**基线 b3976e2 干净树**复跑同样 7 个用例 → **7 failed in 4.88 s（同样原因）**，证明是环境缺失，
   不是回归；该文件也不在 CI 清单中。
2. `tests/test_incremental_audit_operations.py::test_scheduled_runner_timeout_kills_child_and_grandchild`
   在整套高负载下未在 8 s 内等到子进程 PID（时间敏感）；单独重跑 **passed**，基线树归档复跑也 passed
   （15 passed with 7 env failures），属负载敏感 flaky，与本轮代码无关。

其余门禁：

| 检查 | 结果 |
|---|---|
| `python -m compileall -q app scripts tools` | exit 0 |
| PowerShell Parser（`scripts/*.ps1` 19 个 + `tests/fixtures/*.ps1` 4 个） | 0 parse errors |
| Dashboard JS：`node --check` 5 个 tracked JS | 0 failures；`node tests/js/run_dashboard_js_tests.js` → ALL PASS |
| `git diff --check` | exit 0 |
| Secret scan（AGENTS/CURRENT_STATE/TESTING/README/runbooks/architecture/acceptance 文档/新代码 + `git diff`） | 无命中 |
| YAML 解析 + CI 清单 collect | 5 steps / 2589 collected（delta +51）/ 0 errors |
| 文献一致性 `pytest tests/test_context_documents.py` | 5 passed |
| 测试隔离实测 | 最终套件运行期间（07:07 起）`<worktree>/runtime/incremental_price_audit/_model_gate` 最后写入时间仍为 07:01（修复前），无新增部署 registry 写入 |
| 生产侧动作 | 无：未调用真实 Provider/招商局、未写生产库、未改计划任务、未部署 |

---

## 9. 双轴独立审查（Standards / Spec）

两轴由两个**独立上下文**的 review sub-agent 执行（各自 fresh context，只读；输入为本轮 working tree
diff `b3976e2..worktree` + 新增文件 + 仓库规范/本次 spec）。初轮发现与处理：

| 轴 | 初轮结果 | 处理 | 复审结果 |
|---|---|---|---|
| Standards | Critical 0；Important 3：① 饱和 256 槽扫描是隐藏 busy-wait 且注释/doc 低估；② 审计追加增加 ~5ms/行，可能偿还 Issue #55 持久化收益；③ 测试未隔离 runtime 目录、CI 注释"仅 tmp_path"不准确。Minor 5（重复 loop、未用 index/魔数、等待上限 doc 错、dead scope、docstring 失准） | ① 扫描 10→250ms 退避 + 如实记录 ~0.5s 饱和扫描成本；② 审计锁改懒探测（无竞争仅一次锁周期）+ 如实记录 ~3–5ms/行与为何不是模型路径瓶颈；③ scope run dir 在部署 root 外时使用隔离注册表 + 无 scope 测试显式设 `CNNC_MODEL_RUNTIME_ROOT` + CI 注释修正；Minor 全部处理 | **无残留 Critical/Important**；剩余 Minor：acceptance doc 旧文案、`退避可避免空转`措辞、审计锁卡死尾风险 → 已在本报告 §4.2/§10 与架构文档 §4.6/§5 更正并记录 |
| Spec | Critical 0；Important 1：§3.4 声称全仓 C=12 分类完整，但 `incremental_price_audit.py` 旧注释与 `run_capacity.py` help 仍有 C=12 当前口径，且 TESTING 行号错。Minor 4（两段等待上限、test 5 未用 scope 导致写部署 runtime、CI 内硬编码 E: 路径、未提交 pyc） | 两条 current-code 注释/help 按当前代码更正（无行为变更）、§3.4 补行并修正行号、明确 grep 范围；两段 cap 写入架构文档；test 5 改为 `model_scope(...)` 内调用并 reset；`WT` 改为 `__file__` 解析；20 个 tracked pyc 恢复 HEAD | **无残留 Critical/Important**；剩余 Minor：tests 目录 `concurrency=` kwargs 未入表（已补 test-fixture 行）、TESTING 槽位路径未提隔离注册表（已补）、测量未入库（证据在本机 `_run`）、部署 root 分支仅单进程测试（设计使然）、runtime-root 误配会静默隔离（既有 env 语义，记入 §10）、全量回归已在 §8 补齐 |

结论：**两轴均无未处理 Critical/Important**。审查输入为 working tree（未提交），复审确认了本轮代码、
测试、文档、CI 的实际内容；不宣称独立审查覆盖已验收的 Issue #55 前几轮业务逻辑。

---

## 10. 剩余风险（未关闭）

1. Provider 配额未在所有模型入口一致设置时，只能保证 256 硬上限的全局约束，不能保证更低配额。
2. 不同 runtime root / 不同代码 checkout 的进程不共享槽位目录（默认语义为同一部署根目录共享）。
3. 不经过 `title_match_model_adapter` 的仓库外进程无法被约束（repo 内无此类生产入口，无法从代码层证明机器上不存在）。
4. `TITLE_MATCH_MODEL_MAX_CONCURRENCY` 对生产 binary policy tick 的最终并发不生效（既有行为）：
   仅启动日志/初始 TickConfig，随后被批次策略 `max_concurrency`（config 当前 256）覆盖；已记录，
   本轮未改，建议后续单独立项（对齐 env 下调语义或让日志打印最终 adopted bound）。
5. 当前部署树 `cnnc-prod-runtime`（`49bcd0d`）早于本 PR 的 gate，生产运行目录没有 gate 审计/breaker
   产物：跨进程槽位与审计锁仅由本地真实多进程测试 + 代码审查验证，未在部署后生产 tick 中观察。
6. 真实 Provider / 真实招商局 / 生产库压力仍未验证：`LIVE_PROVIDER_NOT_VERIFIED` /
   `LIVE_REMOTE_NOT_VERIFIED` 保持不变；容量实验 `L/C` 仍是投影。
7. CI 结果未在 GitHub Actions 实际执行（未授权 push），只做了本地等价验证。
8. 测试隔离（已按 Standards 审查修正）：未显式设置 `CNNC_MODEL_RUNTIME_ROOT` 的既有 gate 测试
   曾经会在 `<checkout>/runtime/incremental_price_audit/` 留下槽位锁；本轮改为"scope 的 run dir
   落在部署 root 之外时使用 run dir 父目录的隔离 `_model_gate` 注册表"，并给无 scope 的 gate 测试
   显式设置 `CNNC_MODEL_RUNTIME_ROOT=tmp_path`。跨进程测试统一使用共享 run dir + 临时 env。
   剩余仅：未显式设置 env 且无 scope 的外部 CLI 会写部署 root（生产语义正确，测试不再触发）。
9. 本轮新增的跨进程槽位/审计锁在每次模型调用上增加少量文件 I/O（本机热路径约数 ms/调用；正常模型
   调用为秒级，tick 观测约 26 行/s，审计串行吞吐约 1/(3–5 ms) ≈ 200–330 行/s，远高于需求，不构成
   生产瓶颈）。本机实测受并发跑测试干扰，仅作量级参考；没有新增 per-record fsync，未改变审计
   JSONL 字段/路径。极端情况：若审计锁被真正卡死的写者占用，每个追加 worker 最多等 10 s 且进程内
   线程锁会串行化这些等待（内部审计线程可能被拖慢数分钟）——锁被 kill 时由 OS 立即释放，正常竞争
   远低于该上限，记录为已知尾风险。

---

## 11. 状态

| 状态 | 值 | 说明 |
|---|---|---|
| CODE_FIXED | **YES** | 工作区已修复，未 commit/push（未授权；预期基线 SHA 前后均为 `b3976e2`，变更全部在 working tree） |
| TESTS_PASSED | **YES（本地）** | 任务要求 3 条命令 17/8/1 passed；扩展 124 passed；完整 5238 passed / 8 failed（7 个本机缺 pwsh 的既有环境失败 + 1 个负载敏感 flaky，均已在基线树复现/复跑证明与改动无关） |
| CI_PASSED | **NO / NOT_VERIFIED** | workflow 已更新且本地等价验证通过，但未 push，GitHub Actions 未执行 |
| INDEPENDENT_REVIEW_PASSED | **YES** | Standards/Spec 两轴独立审查初轮发现已全部处理；复审均 "no residual Critical/Important" |
| READY_FOR_PRODUCTION_INTEGRATION | **YES（仅指可进入生产集成审查）** | 代码/测试/文档/CI 变更就绪、双轴审查通过；未 CI 实跑、未 push、未合并、未部署，剩余风险见 §10 |
| MERGED | **NO** | 未合并、未 push |
| DEPLOYED | **NO** | 未部署 |
