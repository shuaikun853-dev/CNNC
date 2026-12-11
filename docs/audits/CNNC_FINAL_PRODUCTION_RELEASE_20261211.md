# CNNC Issue #55 最终生产发布报告（2026-12-11）

- 仓库：`shuaikun853-dev/CNNC`
- Issue：#55（已关闭，不再新建）
- 开发 PR：#56 → `baseline/step1-candidate-20261210`
- 生产 PR：https://github.com/shuaikun853-dev/CNNC/pull/57（已合并，merge commit `06e95fc`）
- 开发分支：`fix/cnnc-throughput-stability-20261210`
- 生产分支（实际部署 checkout）：`fix/cnnc-new-portal-auth-20261207`
- 生产部署目录：`E:\.A中核运维\cnnc-prod-runtime`
- 生产 runtime（junction）：`E:\.A中核运维\cnnc-prod-runtime\runtime` → `E:\.A中核运维\cnnc-ops-agent\runtime`
- 发布性质：Issue #55 最终收口 + 生产集成 + 部署 + 上线验证

## 0. 最终状态

| 项目 | 状态 |
|---|---|
| CODE_FIXED | **YES** |
| TARGETED_TESTS | **81 passed in 47.19s**（新增+MODEL 关键集）；部署后 smoke **31 passed in 24.33s** |
| FULL_SUITE | **7 failed / 5270 passed / 10 skipped / 1 xfailed in 1274.14s**；7 failed 为 pwsh 缺失，干净基线逐 node id 复现 |
| PROVIDER_QUOTA_VERIFIED | **NO**（无官方账户级并发数字；保留 256 产品硬上限，生产 256 突发 0 错误证据见 §3） |
| ALL_ENTRYPOINTS_VERIFIED | **YES**（代码 + 生产 probe；§4/§16） |
| GLOBAL_GATE_VERIFIED | **YES**（部署后 `_model_gate/f128858de9a31b1b` 解析一致；0.5 s/256 生效） |
| AUDIT_LOG_VERIFIED | **YES**（真实子进程 spill/recovery；部署后 gate 导入与 slot dir probe） |
| INDEPENDENT_REVIEW | **PASS**（Standards/Spec 均无 Critical/Important 剩余） |
| GITHUB_CI | **PASS**（run 48769357184） |
| PRODUCTION_INTEGRATION | **PASS**（PR #57，基线 49bcd0d → 06e95fc） |
| MERGED | **YES**（PR #56 → baseline；PR #57 → 生产分支） |
| DEPLOYED | **YES**（06e95fc，2026-12-11 19:13–19:20 Asia/Shanghai） |
| PRODUCTION_SMOKE_TEST | **PASS（受限）**：部署后 Dashboard/任务/新日志正常；1 次受控真实 Provider 调用经 gate 成功并落审计；完整业务仍被既有 `CnncAuthError` 阻断（§16） |
| ROLLBACK_READY | **YES**（380ec48 + 备份 + 已验证脚本） |

## 1. 初始工作区状态

- HEAD：`b3976e2ff9ca93eb049f410c54b43ae709932bd5`，分支
  `fix/cnnc-throughput-stability-20261210`，与 `origin` 一致。
- 工作区：14 个已跟踪文件修改（`model_execution_gate`、`incremental_audit_runtime`、
  `incremental_price_audit`、脚本、runbook、CI、capacity lab 等），8 个未跟踪文件
  （3 个新测试、3 份报告/架构文档、接受的证据目录）。
- 上一轮报告：`docs/audits/ISSUE55_FINAL_STABILITY_CLOSEOUT_20261211.md`；本轮在其基础上完成
  审计锁等待时间修复、独立复核遗留项修复、生产集成与部署。
- 生产 `cnnc-prod-runtime` 初始 HEAD：`49bcd0d36f23b6e73223cf78a5d525baf2f1b660`，
  工作区有 22 个已跟踪源码修改 + 8 个未跟踪同款策略文件；已逐文件核对，其内容与
  `380ec48f5319ab35dda3fb7e6a2882b74c5e02a8`（“capture the deployed production hotfixes”）
  完全一致（tracked diff 只显示 index 差异，8 个未跟踪文件的 blob 与 380ec48 相同）。
- 保护：未执行 `git reset --hard`、`git clean`、`git stash`；未删除任何未跟踪证据；
  部署前完整备份见 §15。

## 2. 核查结果（代码/配置/运行环境/GitHub）

### 2.1 Git 与分支

| 项 | 值 |
|---|---|
| 开发 HEAD（发布前） | `b3976e2` |
| 本轮提交 | `c262139` docs、`062559e` fix、`4304bef` ci、`658a201` ci（最终） |
| 生产 HEAD（部署前） | `49bcd0d` |
| 生产内容基线 | `380ec48`（与生产工作区逐文件一致） |
| 生产分支与 origin | `fix/cnnc-new-portal-auth-20261207` = `origin` = 49bcd0d |
| 开发与生产关系 | `49bcd0d` 是开发分支祖先，`merge-base` = 49bcd0d；生产没有开发分支之外的提交 |

### 2.2 生产部署与运行环境（只读核对）

| 项 | 事实 |
|---|---|
| 生产源码入口 | `E:\.A中核运维\cnnc-prod-runtime` |
| Python | `E:\Python314\python.exe`（3.14.5） |
| 计划任务 | `CNNC-PriceAudit-Incremental`（IgnoreNew，PT32M）、`CNNC-Dashboard-ReadOnly`、`CNNC-Dashboard-HealthCheck`、`CNNC-CustomerPrewarm-Dispatch/Local/Scan`、`CNNC-CurlRefresh-1800` |
| 增量入口 | Task Scheduler → `scripts\run_incremental_price_audit_scheduled.ps1 tick/closeout` → `scripts\incremental_price_audit.py` |
| Dashboard 入口 | `pythonw scripts\dashboard_service_guard.py serve --repo-root cnnc-prod-runtime`，监听 `127.0.0.1:8765` |
| JSON API 入口 | 人工 `scripts\audit_saas_json_file.py`（固定 `use_model=True`） |
| work_01 文件入口 | 人工 `scripts\audit_saas_excel_file.py --use-model` |
| recover-model | 人工 `scripts\incremental_price_audit.py recover-model` |
| 部署方式 | E: 盘生产 checkout（git 工作树）+ Windows 计划任务；无独立部署脚本，回滚以 commit/备份为准 |
| 数据库 | 本地 SQLite runtime state（`runtime\incremental_price_audit\<date>\state.sqlite3`）；本轮无破坏性 migration，仅 `ALTER TABLE ... ADD COLUMN` |
| 生产当前业务状态 | `BATCH_STATE=BLOCKED`，blocker `CnncAuthError`（部署前既有，与本轮改动无关）；当日 model attempts 108/108 完成、0 terminal |

## 3. Provider 配额证据

生产 scope（来自 `cnnc-prod-runtime\data\model.env` 的非秘密值）：

- base URL：`https://ark.cn-beijing.volces.com/api/v3/chat/completions`
- model：`doubao-seed-2-0-mini-260428`
- scope slug：`f128858de9a31b1b`
- `TITLE_MATCH_MODEL_MAX_CONCURRENCY=12`（会被 binary 策略 256 覆盖）；
  **没有** `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY`。

证据：

| 来源 | 结论 | 可信度 |
|---|---|---|
| 火山方舟官方模型列表 <https://docs.volcengine.com/docs/ark/model-list> | 该模型公开上限 RPM 30,000 / TPM 5,000,000，按主账号+模型共享，官方标注非刚性保障 | 高 |
| 火山方舟限流说明 <https://ai.volcengine.com/docs/ark-aihub/2647704> | 限流由方舟设定、不可手动调整；“同主账号、同模型”共享 | 高 |
| 生产 88 天 scheduler 日志 | 2026-08-21 之后 **0 次模型 429**；`TPM`/`RPM`/`quota` 0 命中；2026-08-20/21 的 25 次 429 属旧 endpoint 260215 | 高 |
| 生产 tick 汇总 | 2026-12-04 单进程 `model_max_inflight=256`、470 次调用、0 模型错误；12-08=122、12-09=66、12-10=52、12-11=61 | 高 |
| 生产 `_model_gate` | 部署前不存在；`provider_quota.json` 从未创建；实际 cap=256 代码硬上限 | 高 |

结论：

- **没有可核实的“账户级并发配额数字”**，`LIVE_PROVIDER_NOT_VERIFIED` 保持。
- 但存在生产已验证的运行边界：官方 RPM/TPM 远高于 256 并发对应的请求量；生产曾在 12-04
  以 256 在途跑过 470 次调用且 0 错误；2026-08-21 之后无模型 429。
- 因此**不写入 `provider_quota.json`、不把 256 声明为 Provider 授权值**；保留产品硬上限 256，
  跨进程共享后总在途不再按进程数放大（相对现状是收紧），429 breaker/probe/ramp 不变。
  本项最终判定为 `NO`（无官方账户级配额证据），但不构成阻断：没有把猜测值当授权值上线。

## 4. 所有生产入口调查表

单一模型 HTTP chokepoint：`app/services/title_match_model_adapter.py::_post_model_payload` →
`get_gate().begin_call()`；仓库内没有第二个模型 HTTP 调用点。

| 入口 | 模型 HTTP | 过 Gate | 共享槽位（生产 scope） | 证据 |
|---|---|---|---|---|
| 增量 Tick | 是 | 是 | 是 | `incremental_price_audit.py` `model_scope(run_dir=<root>/<date>)` |
| closeout / finalize | 是（tick 传预计算结果，finalize 0 HTTP） | 是 | 是 | `incremental_audit_closeout.py`、`incremental_price_audit_finalize.py` |
| recover-model | 是 | 是 | 是 | `incremental_audit_runtime.run_model_recovery_command`（run_dir=root/date） |
| work_01 Excel | 是 | 是（unscoped→默认 root） | 是 | 从 prod repo 启动时 `<repo>/runtime/incremental_price_audit` |
| JSON API 文件入口 | 条件（无模型环境时 adapter gate 前 fail closed） | 是 | 是 | 未加载 model.env，shell 未设置模型变量时不发 HTTP |
| Dashboard `/workflows/.../audit-saas-json` | 条件（服务环境未设置模型变量→gate 前 fail closed） | 是 | 当前不产生调用 | 任务 XML 无 env；机器/用户 env 无 `TITLE_MATCH_MODEL_*` |
| Dashboard closeout POST | 是（spawn CLI，加载 model.env） | 是 | 是 | `dashboard_actions` 以 `--runtime-root DEFAULT_RUNTIME_ROOT` 启动 |
| 不同业务日期 tick/recover-model | 是 | 是 | 是（日期不进路径） | `_scope_runtime_root` 去掉日期目录 |
| CustomerPrewarm ×3 | 否 | n/a | n/a | 不导入 adapter/work_01 |
| CurlRefresh / Dashboard HealthCheck | 否 | n/a | n/a | 仅认证/watchdog |
| 容量实验工具 | 是（仅 loopback） | 是 | 离线独立 root | 拒绝非 loopback |

- `CNNC_MODEL_GATE_ROOT` 在生产未设置；`CNNC_MODEL_RUNTIME_ROOT` 仅由
  `run_incremental_price_audit_scheduled.ps1` 导出（只限模型 wrapper），其他 wrapper 不再继承模型 root。
- 无 in-tree bypass。外部进程无法从代码层约束（§17 风险 3）。

## 5. runtime root 共享证据

- scheduler action：`-RuntimeRoot E:\.A中核运维\cnnc-prod-runtime\runtime\incremental_price_audit`；
  wrapper 导出同名 env；子进程 CLI 再收到同一 root。
- `cnnc-prod-runtime\runtime` 是 Junction → `cnnc-ops-agent\runtime`；
  `os.path.realpath` 后 tick/文件入口/Dashboard 默认 root 都是
  `E:\.A中核运维\cnnc-ops-agent\runtime\incremental_price_audit`。
- 槽位目录：`<root>\_model_gate\f128858de9a31b1b\slot_NNN.lock`，业务日期不进入路径。
- 部署后用 `probe_gate.py` 实测（见 §16）：tick 与 unscoped 入口解析出同一 slot dir。

## 6. 配额统一实现

`app/services/model_execution_gate.py`：

- 每个 Provider scope 一个权威 `provider_quota.json`（`schema_version/provider_scope/quota/generation/
  created_at/updated_at/updated_by_pid/source`），原子写、无秘密字段。
- 首次显式配额：控制锁内两阶段 marker（`provider_quota.updating.json`）+ 两次静默探测；低于 256
  才走 marker，等于 256 直接原子创建。
- 后续进程：显式值必须等于文档；未显式设置则采用文档；不一致 `ProviderQuotaMismatch` fail closed。
- `set_provider_quota()`：要求可解析 Provider scope（否则 `ModelGateConfigurationError`），
  更新须无在途槽位，`generation+1`；崩溃 marker 由下一个控制锁持有者清理。
- 正常 admission 只读文档 + 抢槽，再复核 generation/quota/marker；不串行化全部调用。
- 产品硬上限 256 未修改；`provider_concurrency_quota` 对 >256 只降到 256，不扩大。

## 7. 审计日志 spill 验证

- 共享 JSONL 始终在 `<audit>.lock` 下写；锁等待上限 **0.5 s**（从 10 s 下调，理由见 §8）。
- 超时/不可用：不写共享 JSONL；写进程唯一
  `<audit>.spill/spill_<pid>_<token>_<ns>.jsonl`，每行完整 JSON，带
  `audit_spill/audit_spill_reason/audit_spill_file`，stderr 打印 `model_gate_audit_spill`。
- 恢复：下一次成功追加合并本进程 spill；`model_scope` 退出做 0.5 s 有界 best-effort recovery；
  运维 `recover_spilled_audit()`（默认等锁 10 s）合并 crash 遗留；活跃 writer 跳过；
  读失败/写失败保留文件并计数；owner lock 只在记录被消费后删除。
- 实测：锁被卡死时端到端 **10.148 s → 0.5 s 量级**，主 JSONL 0 行、spill 可解析、可恢复；
  kill 后 spill 保留；两进程 spill 不互相覆盖。

## 8. 全部代码修复（本轮）

| 文件 | 修复 |
|---|---|
| `app/services/model_execution_gate.py` | Provider 配额权威、跨进程槽位、审计 spill/recovery、0.5 s 锁等待、set_provider_quota scope 校验、spill 线程锁/owner 处理、scope 退出恢复 |
| `app/services/incremental_audit_runtime.py` | model.env Provider 配额加载/导出、recover-model 声明配额、非法配额启动失败 |
| `app/workflows/incremental_price_audit.py` | quota/config gate 失败归为 retryable；`ProviderQuotaUpdateBusy` 纳入 |
| `scripts/audit_saas_excel_file.py` | `_load_env_file` 接受非秘密 Provider 配额 |
| `scripts/incremental_price_audit.py` | 移除进程内永久 `CNNC_MODEL_RUNTIME_ROOT` 写入；注释说明 |
| `scripts/run_incremental_price_audit_scheduled.ps1` | 仅模型 wrapper 导出 `CNNC_MODEL_RUNTIME_ROOT` |
| `scripts/cnnc_auth_paths.py` | （CI 尝试后回退，最终未改） |
| `tests/test_issue55_quota_authority.py` | 新增真实子进程配额/槽位/迁移测试；entry-level slot dir 断言；gen=1 |
| `tests/test_issue55_audit_spill.py` | 新增真实子进程 spill/recovery 测试；0.5 s 断言；scope 退出恢复 |
| `tests/test_issue55_model_cross_process.py` | 真实子进程审计完整性/并发/崩溃；env 清理加严 |
| `tests/test_issue55_model_concurrency.py` | 移除硬编码路径，隔离 ambient env |
| `.github/workflows/critical-safety-tests.yml` | 新测试入 CI；真实 E: 卷；basetemp/TEMP/auth/PYTHONPATH |
| `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md` | 新增：配额/槽位/审计边界、入口表、风险 |
| `docs/audits/ISSUE55_FINAL_STABILITY_CLOSEOUT_20261211.md` | 上一轮收口报告 + 0.5 s 修订 |
| `docs/audits/ISSUE55_FINAL_ACCEPTANCE_20261211.md` | 历史验收说明 |
| `docs/runbooks/CAPACITY_10K.md` 等 | 10K/并发/调度口径同步 |
| `tools/capacity_lab/*` | C=256 容量档位契约对齐 |

## 9. 完整测试结果

环境：Windows 10 19045，Windows PowerShell 5.1（本机无 PowerShell 7），Python 3.14.5，UTF-8，
`TEMP/TMP=E:\_zcode_tmp\temp`；未调用真实 Provider/招商局/生产库。

| 检查 | 命令 | 结果 |
|---|---|---|
| 本轮新增/关键 MODEL 测试 | `pytest tests/test_issue55_quota_authority.py tests/test_issue55_audit_spill.py tests/test_issue55_model_cross_process.py tests/test_issue55_model_persistence.py tests/test_model_scheduler_gate.py tests/test_issue55_model_concurrency.py -q` | **81 passed in 47.19s** |
| 目标回归（本轮修复前） | 13 个文件/目录 | **620 passed in 207.99s** |
| 全量 pytest | `python -B -m pytest -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-full2 --timeout=900 --timeout-method=thread` | **7 failed / 5270 passed / 10 skipped / 1 xfailed in 1274.14s**（21:14） |
| 7 个失败基线复现 | 干净 `b3976e2` worktree，同一文件 | **7 failed, 14 passed in 7.70s**，7 个 node id 完全相同；根因 `shutil.which("pwsh") is None` |
| compileall | 变更 `.py` | exit 0 |
| PowerShell Parser | 变更 `.ps1` + CI prepare 块 | `PowerShell parse OK` |
| Dashboard JS | `node tests/js/run_dashboard_js_tests.js` | `ALL PASS` |
| YAML | `yaml.safe_load(critical-safety-tests.yml)` | `YAML_OK` |
| `git diff --check` | 全程 | exit 0 |
| Secret Scan | 变更/新增文件 | 0 hits |

全量 7 个失败全部为 `tests/test_runtime_artifact_retention.py` 的 pwsh 依赖用例；未删除、未跳过、
未修改原测试。全量结果对应 `062559e`；其后仅 CI/测试环境改动，最终代码另跑上述 81 passed。

## 10. GitHub Actions 结果

- run `48764175340`（`062559e`）：失败，2 个 collection error，根因 GitHub runner 只有 D:，
  `CNNC_AUTH_DATA_DIR` 守卫拒绝 D:。
- run `48764787587`（`4304bef`）：失败，43 failed / 2576 passed；37 个为“必须在 E: 盘”的真实路径
  守卫（subst E: 被 `Path.resolve()` 还原为 D:），2 个为仓库外 `cnnc_same_product_import` 缺失，
  其余为 TEMP/PYTHONPATH 环境差异。
- run `48768056990`（`658a201`）：失败，1 failed / 2616 passed / 2 skipped；唯一失败是
  force-finalize CLI 在缺少生产价格指数表时先打印降级警告，测试却把整段 stdout 当 JSON。
- run `48769357184`（`abd400a`）：**SUCCESS**，2616 passed / 2 skipped / 1 deselected in 3:33；
  这是本 workflow 首次通过。
- CI 修复（`658a201`）：VHD 挂载真实 E: 卷；`--basetemp=E:\pytest-tmp`、`TEMP/TMP=E:\temp`、
  `CNNC_AUTH_DATA_DIR=E:\cnnc-ci-data`、`PYTHONPATH=repo root`；两个依赖仓库外包的
  `--help` 测试仅在包不存在时 skip（本地仍执行，CI 输出 skip 原因）。
- `abd400a`：force-finalize 测试改为解析最后一行 JSON（降级日志可在 JSON 前）。

## 11. Standards / Spec 最终审查

由两个未参与实现的独立子代理完成（只读，基于 working tree 与生产只读核查）。

### Standards

- Critical：无。锁顺序（控制锁→槽位锁；审计线程锁→进程锁→spill owner 锁）无反转；槽位/quota
  在所有失败路径释放。
- Important 已修复：
  1. `ProviderQuotaUpdateBusy` 未纳入 tick retryable → 已纳入 + 测试；
  2. `set_provider_quota()` 空 scope 会写死文档 → 已 fail closed + 测试；
  3. 跨进程测试未清理 `CNNC_MODEL_GATE_ROOT`/account label → 已加；
  4. 生产入口从不合并 spill → `model_scope` 退出 0.5 s best-effort recovery + 测试；
  5. spill 异常路径线程安全 → writer 线程锁；
  6. 读失败 owner lock 泄漏/误删 → 显式释放、保留 marker。
- Minor 保留：原子写三处重复、hot path 微基准缺失、`_AUDIT_APPEND_LOCKS` 未按 path 归一化、
  symlink 在无权限环境 skip、`_run/` 证据目录（已加入 .gitignore）。均不阻断。

### Spec

- Critical：无。
- 逐条：Provider 配额权威 PASS；审计不无锁写 PASS；0.5 s 延迟 PASS；429 保留 PASS；
  真实子进程 PASS；无 bypass PASS；生产入口共享为 PARTIAL（代码/测试证明同一 root 与 slot dir，
  生产部署后由 probe 验证）。
- Important 已修复/收口：最终树/测试数字同步到本报告；entry-level slot dir 断言；quota >256
  文档口径；gen=1 断言；symlink 表述；scope 自动恢复。
- 结论：**PASS WITH MINOR**，无未处理 Critical/Important。

## 12. 生产集成分支差异

- 集成分支：`integration/issue55-prod-49bcd0d-20261211`，从生产 `49bcd0d` 创建，快进到
  `abd400a`（无冲突）。
- 生产集成 PR：#57（base = `fix/cnnc-new-portal-auth-20261207`），merge commit
  `06e95fc34c811dfb092ac076c473a0b6dbbffcd6`；合并后 tree 与 `abd400a` 完全相同
  （`3cd14f1693d8e9bfc455a187fb6e6b88a885f33f`）。
- 目标 SHA：`abd400abaf13507cdd525cccd619a0681dbba614`。
- 总差异：122 files，+39,482/−1,034（`49bcd0d..目标`）。
- 生产可执行代码/配置差异（相对内容基线 `380ec48`）：33 files，+10,169/−570：
  `app/` 27 个（新增 `model_execution_gate.py`、`completion_integrity.py`、`price_review.py`、
  `cnnc_auth_outage.py`；修改 incremental/finalize/work_01/dashboard/auth 等）、`scripts/` 6 个、
  `.github/` 1 个。
- 依赖提交：20 个，全部属 Issue #55/M2 收口线；不含其他产品线改动。
- 没有把 PR #56 的 base 改成生产来掩盖历史；PR #56 保留原 base。

## 13. 生产部署 SHA

| 项 | 值 |
|---|---|
| 部署前生产 SHA | `49bcd0d36f23b6e73223cf78a5d525baf2f1b660` |
| 部署前内容基线 | `380ec48f5319ab35dda3fb7e6a2882b74c5e02a8` |
| 部署目标 SHA | `06e95fc34c811dfb092ac076c473a0b6dbbffcd6`（PR #57 merge commit；tree = abd400a） |
| 部署分支 | `fix/cnnc-new-portal-auth-20261207` |
| 部署时间 | 2026-12-11 19:13（checkout/verify 完成），19:15–19:20 重启服务（Asia/Shanghai） |
| 部署方式 | 停任务 → 等进程退出 → 备份 → git checkout 目标 → 导入/测试 probe → 启动 Dashboard 与任务 |

## 14. 部署前后对比

| 项 | 部署前 | 部署后 |
|---|---|---|
| 生产 HEAD | 49bcd0d | **06e95fc34c811dfb092ac076c473a0b6dbbffcd6** |
| `app/services/model_execution_gate.py` | 不存在 | 存在（导入 probe：`GATE_OK 256 0.5`） |
| `_model_gate` 槽位目录（生产 root） | 不存在 | 解析为 `...\incremental_price_audit\_model_gate\f128858de9a31b1b`；因 tick 未进入 MODEL 阶段，生产 root 下尚未创建文件 |
| 临时 root 的受控真实调用 | — | slot dir 实际创建、1 条 `ok` 审计、0 spill、1.301 s、`SAME` |
| `provider_quota.json` | 不存在 | 不创建（策略：无官方配额） |
| Dashboard | 127.0.0.1:8765 healthy | healthy（`status=ok`、readonly、db_connected=false） |
| 计划任务 | 7 个（部署时全部 Disabled） | 7 个全部 Ready/Running（Dashboard Running） |
| 业务状态 | BLOCKED/CnncAuthError | BLOCKED/CnncAuthError（既有，未修复；新代码正常执行到同一 blocker） |
| 新启动日志 | 无 `model_config_effective` | `configured=12, effective_concurrency=12, hard_ceiling=256, provider_quota=null, provider_quota_source=unset, policy=attributes_binary_v1` |
| 429 / spill | — | 部署后日志 0 次模型 429、0 次 spill |

## 15. 回滚方案

- 备份目录：`E:\.A中核运维\_release_backups\issue55-prod-20261211-190917`（部署前自动生成）
  - `git-head.txt`、`git-branch.txt`、`git-status.txt`、`git-diff.patch`、`git-untracked.txt`
  - `untracked/` 8 个生产未跟踪源码/config 文件
  - `sqlite/` state.sqlite3 + WAL/SHM + manifest
  - `task-xml/` 7 个计划任务 XML
  - `model-env-fingerprint.json`（仅 key 名与 SHA256，无秘密）
  - `dashboard-health.json`、`processes.json`、`PREFLIGHT.json`
- 回滚目标：`380ec48f5319ab35dda3fb7e6a2882b74c5e02a8`（与部署前生产内容逐文件一致）。
- 命令：`99_rollback.ps1`（停任务/等进程/checkout 380ec48/启动 Dashboard/健康检查/启用任务）。
- 数据库：本轮只有 additive `ALTER TABLE ADD COLUMN`；旧代码忽略新列，回滚无需降级 schema。
- 已验证：脚本通过 PowerShell parser；回滚目标提交在本地与 origin 均存在。

## 16. 生产验证结果

部署后（2026-12-11 19:13–19:22 Asia/Shanghai）：

1. **代码/导入**：`git rev-parse HEAD = 06e95fc`；`git status` 干净（部署前 22 个已跟踪修改 +
   8 个未跟踪文件已核对并备份）；`python -B -c "import app.services.model_execution_gate"` →
   `GATE_OK 256 0.5`。
2. **部署树 smoke（合成 loopback，无真实调用）**：
   `pytest tests/test_issue55_quota_authority.py tests/test_issue55_audit_spill.py` →
   **31 passed in 24.33s**（生产 checkout 内执行；临时 basetemp；无生产 runtime 写入）。
3. **Dashboard**：`GET http://127.0.0.1:8765/health` → 200，
   `{"status":"ok","service":"cnnc-ops-agent","readonly_mode":true,"db_connected":false,...}`；
   任务 `CNNC-Dashboard-ReadOnly=Running`。
4. **计划任务**：7 个 `CNNC-*` 全部恢复 Ready/Running；`CNNC-PriceAudit-Incremental` 手动触发一次
   并正常结束（LastTaskResult=2，与部署前一致，为既有 auth blocker），19:25 计划触发再次正常结束；
   新代码打印 `model_config_effective`（provider_quota=null、effective_concurrency=12、
   hard_ceiling=256）。
5. **受控真实 Provider 调用（恰好 1 次，无重试）**：从部署树加载生产 `data/model.env`（不打印 key），
   临时 runtime root，`attributes_binary_v1` 单请求：
   - 结果 `SAME`，端到端 1.301 s；
   - gate 实际创建 `_model_gate\f128858de9a31b1b`，effective limit 256；
   - 审计 `model_call_audit.jsonl` 1 行、`outcome=ok`、`source=release-probe`、0 spill；
   - 证明部署后的真实“准入 → HTTP → 审计 → 释放”链路可用。
6. **429 / spill**：部署后生产日志 0 次模型 429、0 次 spill/recovery 告警。
7. **业务完整性**：生产 `BATCH_STATE=BLOCKED`、blocker `CnncAuthError` 为部署前既有阻断；
   tick 在新代码下正常启动、执行到同一 blocker 并以相同结果退出，没有新增异常/崩溃。
   因此本轮**不能**宣称 10K 全流程或 DETAIL/招商局完整业务已在生产跑通；这是既有外部阻断，
   不是本次代码回归。
8. **未在生产做压力测试、未批量建招商局任务、未写生产数据库**。

证据：`E:\.A中核运维\_release_backups\issue55-prod-20261211-190917\`
（`DEPLOY.json`、`post-deploy-import.txt`、`post-deploy-smoke-tests.log`、`RESTART.json`、
`post-deploy-gate-probe.json`）。

## 17. 剩余风险

1. **Provider 账户级并发配额未核实**：官方只给 RPM/TPM（30k/5M）且非刚性；生产 2026-12-04 曾以
   256 在途 0 错误、2026-08-21 后无 429。保留 256 硬上限与 429 breaker；未把 256 写成 Provider
   授权值。后续应从方舟控制台读取账户配额并用 `set_provider_quota()` 固化。
2. **跨部署根/checkout**：从开发 worktree 或自定义 `--runtime-root` 手工运行且不设置
   `CNNC_MODEL_GATE_ROOT` 时仍会独立建池；生产 scheduler/Dashboard/默认入口已核对同一 root。
3. **仓库外进程**：不经过 adapter 的进程无法约束；仓库内未发现这样的生产入口。
4. **审计恢复**：tick/closeout/recover-model 自动收口；其他一次性入口在异常锁场景仍需运维执行
   `recover_spilled_audit`。
5. **Windows 文件锁前提**：生产假设本地 NTFS E:；网络盘/同步盘语义未验证。
6. **真实 Provider 压测未做**：按授权未在生产做压力测试；容量结论仍是离线投影。
7. **生产既有 auth blocker**：部署前 `CnncAuthError` 仍存在，属既有业务阻断，本轮未修复；
   部署验证只能证明新代码在同一 blocker 下正常启动/退出，不能证明完整 10K 业务跑通。
8. **CI 覆盖面**：CI 是 critical-safety 子集（约 2600 用例），不是全量 5270；全量在本地执行。

## 18. 证据文件

- `_run/final-release-20261211/`：
  - `FULL_SUITE_FINAL.log`、`BASELINE_PWSH_FAILURES_20261211.log`
  - `FINAL_TARGETED_20261211.log`
  - `deploy/01_preflight.ps1`、`02_deploy.ps1`、`03_restart.ps1`、`99_rollback.ps1`、`probe_gate.py`
  - 部署备份目录 `E:\.A中核运维\_release_backups\issue55-prod-*`
- `_run/issue55-final-20261211/MULTIPROCESS_EVIDENCE.json`（上一轮真实子进程证据）
- CI：`https://github.com/shuaikun853-dev/CNNC/actions/runs/48768056990`
