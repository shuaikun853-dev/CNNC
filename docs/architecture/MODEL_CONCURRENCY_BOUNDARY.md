# MODEL 并发边界（进程级 / 跨进程 / Provider 配额 / 审计）

- 日期：2026-12-13（Asia/Shanghai；2026-12-11 版之后的最终业务恢复轮更新）
- 适用代码：`fix/cnnc-final-recovery-20261213`（基于生产 `06e95fc`，PR #56/#57 之后）
- 基线：`06e95fc34c811dfb092ac076c473a0b6dbbffcd6`；上一轮报告见
  `docs/audits/ISSUE55_FINAL_STABILITY_CLOSEOUT_20261211.md`，本轮见
  `docs/audits/CNNC_FINAL_BUSINESS_RECOVERY_AND_PERFORMANCE_20261213.md`
- 相关实现：`app/services/model_execution_gate.py`、`app/services/title_match_model_adapter.py`、
  `app/services/incremental_audit_runtime.py`、`app/workflows/work_01_saas_approval_json_audit.py`

## 1. 结论（先给边界）

| 边界 | 事实 |
|---|---|
| 产品策略硬上限 | `same_product_match_policy.MAX_CONCURRENCY = 256`，`SameProductPolicy` 构造期只接受 `1..256`；任何策略/部署配置超过 256 启动即失败 |
| 单进程有效并发 | 增量 tick 是**两段解析**：①启动时 `min(TITLE_MATCH_MODEL_MAX_CONCURRENCY（env/`data/model.env`/默认 256）, Provider 配额, 256)` 得到 pre-policy tuning；②`run_incremental_tick` 在 MODEL 阶段前用 `_config_for_policy` 把二进制策略（生产 `attributes_binary_v1`）的 `config.model_max_concurrency` 改写为 `min(policy.max_concurrency（config/same_product_match.json，当前 256）, 256, model_worker_limit 或 256)`；③`ModelExecutionGate` 用同一个 `resolve_concurrency` 再 clamp 到 `min(值, Provider 配额, 256)`，实际在途再受 durable 429 breaker 的 `ramp_limit` 限制。**binary policy 的生产 tick 实际 bound 由批次策略契约决定（当前 256）；`TITLE_MATCH_MODEL_MAX_CONCURRENCY` 只是启动初始值，不能单独把 binary tick 降到 12。** 2026-12-13 起启动日志 `model_config_effective.effective_concurrency` 直接报告这个真实 bound（不再打印 pre-policy tuning），pre-policy tuning 保留在 `tuning_concurrency` 并带 `concurrency_notes` 说明差异 |
| 跨进程共享硬上限 | 所有模型入口的 admission 在**一个权威协调根**下的 `<coordination root>/_model_gate/<provider-scope>/` 申请 OS 字节锁槽位；槽位数由该 Provider scope 的**权威配额文档**决定（默认 256）。**256 是多个入口合计的共享硬上限，不是每个进程各 256，也不能把各入口的 bound 相加** |
| Provider 配额作用域 | 作用域 = 规范化 Provider base URL + model + 可选非秘密 `CNNC_MODEL_PROVIDER_ACCOUNT_LABEL`。不同 Provider 使用不同槽位目录与不同配额文档，绝不共用；同一 endpoint/model 的两个账号在未设置 account label 时保守共用一个小池（只会少用，不会超用） |
| Provider 配额权威 | 每个作用域只有一个 `provider_quota.json`。第一个带**显式**配额的进程在控制锁内原子创建；后续进程必须匹配，或（自己的环境未显式设置时）采用共享值。显式不一致一律 fail closed（`ProviderQuotaMismatch`），不会自动扩大槽位。未显式设置时共享值为 256 代码硬上限，不写文档 |
| 独立入口线程上限 | 一次性文件入口（work_01 路径）的 `TITLE_MODEL_CONCURRENCY_MAX = 4` 只是该入口自己的线程数上限，不是产品并发合同；它仍受上述共享槽位约束 |

**不要这样理解**：tick 的策略 bound（当前 256）+ 文件入口的 4 + recover-model 的 1 ≠ 可加总的“总额度”。
每个进程的实际在途由自己的 bound 决定，而所有进程同时在途的合计又被共享槽位限制在
`min(Provider 配额, 256)`；把不同入口的 bound 相加没有合同意义，也不能据此宣称 260。

### 1.1 当前生产入口的实际上限（2026-12-13 代码与部署配置核对）

- **计划任务 tick/closeout**：binary policy（`config/same_product_match.json`，`max_concurrency=256`）在
  MODEL 阶段前覆盖 `config.model_max_concurrency=256`；gate resolver 再按权威 Provider 配额/256 clamp。
  生产 `data/model.env` 在 2026-12-13 部署中由 `TITLE_MATCH_MODEL_MAX_CONCURRENCY=12` 对齐为 `256`
  （仅消除 pre-policy tuning 与真实 bound 的日志漂移；binary tick 的真实 bound 在本轮之前就已经由策略
  覆盖为 256）；生产仍未设置 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` → 权威配额未显式设置，
  共享上限即 256；`LIVE_PROVIDER_NOT_VERIFIED` 仍然成立。
- **“生产一直只有 12”是日志误读**：2026-12-11 生产 `model_config_effective` 打印的
  `effective_concurrency=12` 是 pre-policy tuning；同一天 `model_max_inflight` 实测 61，2026-12-08/09/10
  生产实测峰值分别为 122 / 66 / 52，均远高于 12。历史上 2026-11-05 `f8bf936` 确实把
  **legacy runtime tuning** 从 4 提到 12（“explicit tuning still wins, bounded by 12”），但 binary
  policy 的 `_config_for_policy` 覆盖使该 12 从未成为 `attributes_binary_v1` tick 的最终 bound。
- **一次性文件入口**（`audit_saas_excel_file.py --use-model`、`audit_saas_json_file.py`、
  Dashboard `audit-saas-json` 接口）：work_01 线程上限 4，且每次 HTTP 仍过 gate；未显式设置配额时
  采用共享文档。
- **recover-model**：串行 batch，单次最多 1 个在途 HTTP（再受 gate/breaker）。
- **finalize（预计算 model 结果）**：0 次模型 HTTP；缺预计算结果是 fail closed。
- **不同业务日期**：所有 tick/closeout/recover-model 的 run dir 都是 `<runtime root>/<business date>`；
  槽位目录只取 business date 的父目录，因此 D1/D2 共享同一个 Provider 池，不会按日期分裂。
- 因此最坏不受控组合是 tick（≤256）+ 文件入口（≤4）+ API（≤4）+ 另一业务日期 tick（≤256）+ …，
  每个进程各自 bound，进程数无上限；跨进程槽位把合计限制在权威配额（默认 256）。

## 2. 唯一 HTTP chokepoint

所有模型 HTTP 都经过 `title_match_model_adapter._post_model_payload`：

```text
entry process
  └─ call_title_match_model / call_title_match_model_batch
       └─ _post_model_payload
            ├─ get_gate().begin_call(timeout)      # 429 breaker + 进程内槽位 + 跨进程槽位
            ├─ HTTP POST（urllib，显式无代理 + 进程级共享 SSLContext）
            └─ get_gate().end_call(ticket, ...)    # 释放槽位 + breaker 记账 + 审计 JSONL
```

`get_gate()` 是**每个 Python 进程一个** `ModelExecutionGate` 单例；它的 `threading.Condition` /
`_active` 只在本进程内生效。因此只靠 gate 本身不能约束“tick 进程 + 人工文件入口进程”同时调用
Provider —— 这正是跨进程槽位存在的原因。

## 3. 模型入口清单与互斥关系

| 入口 | 进程形态 | 自己的线程/并发上限 | 与其它入口的互斥 |
|---|---|---|---|
| 增量 tick（计划任务 `CNNC-PriceAudit-Incremental`） | 每轮一个独立 Python 进程 | binary policy 下 `_config_for_policy` 采用策略 `max_concurrency`（config 文件 256），再经 gate resolver（权威 Provider 配额/256）与 429 ramp；batch_size 恒 1。`TITLE_MATCH_MODEL_MAX_CONCURRENCY` 的解析值只出现在启动日志/初始 TickConfig，不决定 binary tick 最终并发 | 与同业务日的 closeout / recover-model / 其它 runtime command 通过 `runtime/incremental_price_audit/<date>/incremental_price_audit.lock`（`ProcessLock`）互斥；**不覆盖**人工文件入口 |
| closeout / finalize（同一计划任务按时间路由） | 每轮一个独立进程 | finalize 调 `audit_saas_approval_records(use_model=True, precomputed_title_model_results=...)`，不补发 HTTP；缺结果 fail closed | 同上（同一把日锁） |
| `recover-model`（`scripts/incremental_price_audit.py recover-model`） | 人工/恢复命令进程 | 串行 batch（单次一个在途 HTTP）；`gate.configure(limit=256)` 后由 resolver（权威 Provider 配额/256）与 429 ramp 压低 | 同上（同一把日锁，冲突时返回 `ALREADY_RUNNING` 并记录 skip） |
| 一次性文件入口 `scripts/audit_saas_excel_file.py --use-model` | 人工独立进程 | work_01 `TITLE_MODEL_CONCURRENCY_MAX = 4`（env 只能调低）；`data/model.env` 会加载模型变量与 Provider 配额 | **不获取增量日锁**；可与 tick/closeout 同时运行 → 依赖跨进程槽位 |
| `scripts/audit_saas_json_file.py`（work_01 路径，固定 `use_model=True`） | 人工独立进程 | 同上（≤4） | 同上；不读 `data/model.env`，模型环境变量来自 shell；Provider 配额未设置时采用共享文档 |
| 本地 Dashboard 服务的 `/workflows/same-product-approval/audit-saas-json`（`app/main.py`） | 常驻 uvicorn（`CNNC-Dashboard-ReadOnly`） | 请求级字段 `use_model`；work_01 线程 ≤4 | 仅本机 + `X-Local-Workflow-Token` 门禁；不获取增量日锁 → 依赖跨进程槽位；模型变量/配额来自服务环境，未配置时 adapter 在 gate 前 fail closed |
| 容量实验工具（`tools/capacity_lab/real_concurrency.py`、`persistence_profile.py`） | 离线实验进程 | 显式 sweep 档位 | 离线、不接生产；不属于生产入口 |
| `tools/capacity_lab/lab.py` / `incremental_day.py` 虚拟引擎 | 离线 | 单 worker + `model_worker_limit=1` | 离线；不调用真实 Provider |

### 3.1 生产入口的权威根 / Provider 作用域 / 槽位目录（2026-12-11 核对）

生产 Provider scope（来自 `cnnc-prod-runtime\data\model.env` 的非秘密 base URL + model；
account label 未设置）：

- base URL：`https://ark.cn-beijing.volces.com/api/v3/chat/completions`
- model：`doubao-seed-2-0-mini-260428`
- scope slug：`f128858de9a31b1b`

| 入口 | 启动方式（实际） | Python 进程 | runtime root | Provider 作用域 | 槽位目录 |
|---|---|---|---|---|---|
| 增量 Tick / closeout | Task Scheduler `CNNC-PriceAudit-Incremental` → PowerShell wrapper → `python scripts\incremental_price_audit.py tick/closeout` | 每轮独立 | `E:\.A中核运维\cnnc-prod-runtime\runtime\incremental_price_audit`（`-RuntimeRoot`；本轮 wrapper 另导出同名 env） | 上述 prod scope | `...\runtime\incremental_price_audit\_model_gate\f128858de9a31b1b` |
| work_01 Excel 文件入口 | 人工 `python scripts\audit_saas_excel_file.py --use-model`（从 prod repo 启动） | 独立 | 同一默认 root（`<project root>/runtime/incremental_price_audit`） | 上述 prod scope（脚本加载 `data\model.env`） | 同上 |
| recover-model | 人工 `python scripts\incremental_price_audit.py recover-model`（从 prod repo 启动） | 独立 | 同上（CLI `--runtime-root` 默认；scheduler 子进程由 wrapper 导出 env；自定义 root 的人工命令须自行设置同一 env） | 上述 prod scope（`_export_provider_quota_environment` 只读非秘密配置） | 同上 |
| Dashboard `/workflows/.../audit-saas-json` | Task Scheduler `CNNC-Dashboard-ReadOnly` → `pythonw scripts\dashboard_service_guard.py serve --repo-root cnnc-prod-runtime` | 常驻 uvicorn | 同一默认 root（`__file__` 定位，不依赖 cwd） | 服务环境未设置 `TITLE_MATCH_MODEL_*`（任务 XML 与环境已只读核对）→ adapter 在 gate 前 fail closed，不产生模型 HTTP；若将来配置，必须与 `data\model.env` 同 base URL/model，否则是独立 scope | 当前不产生调用；配置一致时同上 |
| 人工 JSON API `scripts\audit_saas_json_file.py` | 人工 Python，固定 `use_model=True` | 独立 | 从 prod repo 启动时为同一默认 root；从其他 checkout 启动则不同（需显式 `CNNC_MODEL_RUNTIME_ROOT`/`CNNC_MODEL_GATE_ROOT`） | **UNKNOWN**：来自 shell；未加载 `data\model.env` 时本地未设置 → 采用共享文档 | 若 runtime root/scope 一致则同上；否则独立池（见 §7 风险 1） |
| 不同业务日期 tick / recover-model | 同上，`run_dir=<root>/<date>` | 独立 | 同一 root | 同上 | 同上（日期不进入路径） |
| 容量实验工具 | 离线 loopback/内存 | 独立 | `_run`/临时目录 | 独立（不接生产） | 独立（不接生产） |

Provider 配额文档（若显式设置）位于 `...\_model_gate\f128858de9a31b1b\provider_quota.json`。
当前生产 `data\model.env` 没有 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY`，因此该文档尚未创建，
共享上限为 256；这不等于 Provider 授权了 256 并发（`LIVE_PROVIDER_NOT_VERIFIED` 不变）。

**Provider 配额证据（2026-12-11 只读核查，未修改生产配置）**：

- 官方文档（火山方舟模型列表/限流说明）：`doubao-seed-2-0-mini-260428` 的公开上限为
  **RPM 30,000 / TPM 5,000,000**，按“主账号 + 模型”共享，平台标注为非刚性保障；
  官方没有公开“每账号并发数”这一指标。参考：
  <https://docs.volcengine.com/docs/ark/model-list>、
  <https://ai.volcengine.com/docs/ark-aihub/2647704>、
  <https://docs.volcengine.com/docs/ark/activation-management>。
- 生产 scheduler 日志：2026-08-21 之后**没有**模型侧 429（此前 2026-08-20/21 的 24+1 次 429
  属于旧 endpoint `260215`，不能用于当前模型）；`TPM`/`RPM`/`quota` 字样 0 命中。
- 生产 tick 汇总：2026-12-04 单进程 `model_max_inflight=256`、470 次调用、0 模型错误；
  2026-12-08 为 122、12-09 为 66、12-10 为 52、12-11 为 61，均为进程内峰值。
- 结论：**没有可核实的账户级并发配额数字**，因此不写 `provider_quota.json`、不把 256 声明为
  Provider 授权值；保留 256 产品硬上限（跨进程共享后只会更严）并以官方 RPM/TPM 余量、
  生产 256 突发 0 错误和 durable 429 breaker 作为运行边界。`LIVE_PROVIDER_NOT_VERIFIED` 保留。

**调度层证据**（2026-12-11 只读核对，未修改任何计划任务）：

- 生产任务 `CNNC-PriceAudit-Incremental` 的 action 指向 `cnnc-prod-runtime`，`-RuntimeRoot` 为
  `cnnc-prod-runtime\runtime\incremental_price_audit`，Settings 为 `MultipleInstances=IgnoreNew`、
  `ExecutionTimeLimit=PT32M`；注册脚本只注册一个任务、四个 trigger 共用同一 action。
- 其余 `CNNC-*` 任务（Dashboard、CustomerPrewarm、CurlRefresh 等）不被调度为模型入口；Dashboard
  服务也从同一 `cnnc-prod-runtime` 启动。
- 生产 scheduler 日志证据：单个 tick 进程在 2026-12-04 达到 `model_max_inflight=256`（470 次调用），
  2026-12-08 为 122、12-09 为 66、12-10 为 52——证明 256 单进程上限可达，但都是**进程内**峰值。
- 生产部署树 `cnnc-prod-runtime`（HEAD `49bcd0d`，2026-12-07）早于本 PR 的 WP2 gate：运行目录中
  没有 `model_call_audit.jsonl` / breaker / batch claim / `_model_gate` 产物，**gate 尚未在生产运行**，
  因此没有部署后跨入口并发的 PID/source 审计证据（数据缺口，不是否定结论）。
- 结论：**计划任务自身严格互斥，但生产并非只有计划任务这一个模型入口**（人工文件入口/
  `audit_saas_json_file.py`/Dashboard 分析接口都是独立进程且不获取增量日锁；不同业务日期的
  tick/recover-model 使用不同日锁）→ **整体属于多入口并发，必须共享跨进程槽位**。不能把
  “scheduler IgnoreNew” 当作全局 Provider 并发安全证明。

**同一部署根目录的证明**：scheduler action 的 `-RuntimeRoot`、生产仓库默认
`<project root>/runtime/incremental_price_audit`、Dashboard 的默认 root、一次性文件入口的默认 root
都指向 `cnnc-prod-runtime\runtime\incremental_price_audit`。本轮在**仅模型入口**的
`scripts/run_incremental_price_audit_scheduled.ps1` 导出 `CNNC_MODEL_RUNTIME_ROOT`，覆盖 scheduler
子进程的 scoped/unscoped 入口；`scheduler_e_environment.ps1` 被 curl-refresh/prewarm 等非模型
wrapper 共用，因此不在那里导出模型根，避免它们将来误用不同 root。CLI 不在进程内永久改写 env
（该函数也会被测试/嵌入式调用），自定义 `--runtime-root` 的人工命令必须显式设置同一
`CNNC_MODEL_RUNTIME_ROOT`（或用 `CNNC_MODEL_GATE_ROOT` 统一），否则 scoped 入口按自己的 run dir
建池，属于 §7 风险 1。

## 4. 跨进程准入实现（最小复用）

实现位置：`app/services/model_execution_gate.py`。

1. **协调根（coordination root）**：优先级为
   `CNNC_MODEL_GATE_ROOT` > `CNNC_MODEL_RUNTIME_ROOT` > scope run dir 的部署根（business date 目录取
   父目录）> `<project root>/runtime/incremental_price_audit`。业务日期不进入槽位路径；D1/D2 共享
   同一个池。若 env runtime root 与 scoped run dir 的部署根**不一致**，抛
   `ModelGateConfigurationError` fail closed，而不是静默建第二个池。路径统一经
   `os.path.realpath` + Windows `\\?\` 前缀剥离 + `normcase` 比较，覆盖大小写、`..`、junction、
   symlink 别名。`CNNC_MODEL_GATE_ROOT` 用于同一主机上确实存在多个部署根/checkout 时显式统一。
2. **Provider 作用域**：`<coordination root>/_model_gate/<sha256(base_url|model|account_label)[:16]>/`。
   base URL 只保留 scheme/host/port/path（丢弃 userinfo/query/fragment），文档不含 API Key、Cookie、
   Token。不同 Provider 的槽位、控制锁、配额文档完全隔离。
3. **权威配额文档**：`provider_quota.json`，字段
   `schema_version/provider_scope/quota/generation/created_at/updated_at/updated_by_pid/source`，
   原子写（临时文件 + `os.replace`）。第一个显式配额的进程在 `provider_quota.lock` 控制锁内创建；
   低于 256 的初始创建要求当前无在途槽位（先证静默），否则 `ProviderQuotaUpdateBusy` fail closed。
   后续进程：本地显式值等于文档 → 通过；未显式设置 → 采用文档；不等 → `ProviderQuotaMismatch`
   fail closed。绝不自动扩大。
4. **申请顺序**（`begin_call`）：429 breaker evaluate → 进程内 `_acquire_slot` → 跨进程
   `_acquire_global_slot` → 返回 ticket；HTTP 完成后 `end_call` 的 `finally` **先释放跨进程槽位、再释放
   进程内槽位**。正常 admission 只做两次短文件读 + 槽位锁，不持有控制锁；取得槽位后再读一次文档/
   更新 marker 做 generation 复核，发现变化立即释放重试。因此不会把所有 admission 串行化。
5. **锁原语**：复用 `app/services/daily_audit_store.ProcessLock`（Windows `msvcrt` 单字节非阻塞锁 /
   非 Windows `fcntl` 兼容），不新增进程间信号量或分布式调度组件。
6. **配额变更（明确更新规则）**：
   - 停止该 Provider scope 的所有模型入口（至少保证空闲）；
   - 先在同一 shell 导出与生产一致的 `TITLE_MATCH_MODEL_BASE_URL`、`TITLE_MATCH_MODEL_NAME`（可从
     `data/model.env` 读取，**不要**导出/打印 API Key），再运行
     `E:\Python314\python.exe -B -c "from app.services.model_execution_gate import set_provider_quota; print(set_provider_quota(2))"`；
     未解析出 Provider scope 时函数 fail closed（`ModelGateConfigurationError`），不会写到空 scope
     的假文档；
   - 函数在控制锁内先探测现有槽位，仍有在途 → `ProviderQuotaUpdateBusy` 拒绝；写入
     `provider_quota.updating.json` marker，再探测一次，全部空闲才写新文档并把 `generation + 1`，
     最后删除 marker；
   - marker 存在期间新 admission 等待控制锁并重读；崩溃留下的 marker 由下一个控制锁持有者清理，
     不会永久锁死；
   - 仍在用旧值的入口下一次 admission 会 `ProviderQuotaMismatch` fail closed；必须用新值重启。
     这是有意的 fail-closed，不是自动 hot reload。
7. **崩溃恢复**：槽位与控制锁都是 OS 文件锁；持有进程正常退出、异常退出或被终止时由操作系统释放，
   不会永久占用名额。锁文件本身不承载“租约到期”语义，已提交的模型请求不会因“租约过期”被误判结束。
8. **等待语义**：某个槽位被占用时扫描其余槽位；扫描间隔从 10 ms 退避到 250 ms。单段等待上限
   `min(timeout, 30 s)`；两段（进程内→跨进程）顺序执行且各自 cap，故没有 scope deadline 的入口最坏
   可等约 2×30 s。任何等待都不越过 scope 的模型 deadline（越过抛 `ModelBudgetExhausted`；纯槽位
   超时抛 `ModelSlotTimeout`）。正常 429/熔断逻辑不变。
9. **可用性策略**：协调目录不可创建/不可锁定时**fail closed**（`ProviderQuotaUnavailable`）。允许
   调用会退回进程内 bound，直接违反共享上限；本轮选择显式失败而不是静默超发。部署时 runtime root
   必须对调度账户可写。
10. **不是全局互斥**：槽位是多槽信号量（未设配额时最多 256 个并发），不会把一个 Provider 的所有
    请求串行化。

### 4.1 配额配置来源与生产一致性

- `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` 现在同时支持**进程环境变量**和 `data/model.env`
  （`_read_model_runtime_tuning` + `_resolve_effective_model_config` 导出到进程环境）；启动日志
  `model_config_effective` 增加 `provider_quota` / `provider_quota_source`。
- tick/closeout 从 `data/model.env` 读取并导出；`audit_saas_excel_file.py` 的 `_load_env_file` 也接受
  该非秘密键；`audit_saas_json_file.py`/Dashboard 未加载 model.env 时自己的显式配额为“未设置”，
  会采用共享文档（256 或首个显式值），不会扩大。
- 若某个入口显式设置了与共享文档不同的值，它会在 `begin_call` fail closed；这是配置错误，必须
  统一下调/重启或走 §4 第 6 条的更新流程。tick 的行级错误分类
  （`_is_retryable_model_failure`）把 quota/config gate 失败归为 **retryable**，不会把 10K tick
  已 claim 的行永久 terminal；运维修正配置并重启后即可继续。
- 未设置任何显式配额时（当前生产状态），所有入口一致使用 256 硬上限，不创建配额文档；此时
  `LIVE_PROVIDER_NOT_VERIFIED` 仍然成立，不能宣称 Provider 实际配额已满足。

### 4.2 429 熔断与 ramp 的关系

- durable breaker（按 business_date + model 的 JSON 文件、`ProcessLock` 保护）本来就是**跨进程**的：
  熔断打开、单探针 lease、渐进 ramp 状态都落盘，多个入口读到同一状态；探针 lease 保证跨进程最多一个探针。
- 本轮没有改变 breaker 语义，也没有把 `ramp_limit` 变成新的跨进程信号量；每个入口仍按自己读到的
  ramp 放行，但所有入口同时在途的合计受共享槽位数约束（≤ 权威配额，默认 256）。
- 已经提交的请求正常结算（gate 只在 `end_call` 记账），不会因为新增槽位而被错误地视为结束。

## 5. MODEL 审计 JSONL 的跨进程追加与锁超时

- 文件路径契约不变：`<scope 解析出的 run dir>/model_call_audit.jsonl`；正常 JSONL 字段不变，
  每条记录仍只 `flush`，没有 per-record `fsync`，也没有引入 SQLite 审计库或日志框架。
- 线程级 `_AUDIT_APPEND_LOCKS` 保留；每次追加短暂持有 `<audit>.lock`（`ProcessLock`）：
  - 正常锁竞争**等待**（上限 **0.5 s**，轮询 2 ms），不会静默丢行；无竞争路径只付一次锁周期。
    0.5 s 是 2026-12-11 生产收口轮按“日志锁不得拖住模型业务”的要求从 10 s 下调的：实测
    10 s 锁等待会让一次模型调用端到端多花 10.14 s，而单次追加只持锁数毫秒，0.5 s 已远高于
    正常竞争；
  - 持有进程崩溃/被终止 → OS 释放锁，后续追加无需人工清理；
  - **锁超时或锁文件不可用 → 不再写共享 JSONL**。记录写入
    `<audit>.spill/spill_<pid>_<process-token>_<ns>.jsonl`：每行完整 JSON，带
    `audit_spill=true`、`audit_spill_reason`、`audit_spill_file`；stderr 打印
    `model_gate_audit_spill`（含 path/reason/spill），降级事件可识别；
  - 同一进程后续追加在 `AUDIT_LOCK_DEGRADED_COOLDOWN_SECONDS` 内直接 spill，避免每个线程重复等待；
  - 锁恢复后，下一次成功追加会先合并本进程 spill；跨进程/崩溃遗留的 spill 用
    `recover_spilled_audit(audit_path)` 在共享锁内合并（活跃 writer 的 owner lock 仍被持有时跳过；
    运维 recovery 自身默认等锁 10 s，不与模型热路径共用 0.5 s 上限）；
  - tick/closeout/recover-model 的 `model_scope` 退出时会做一次**有界（0.5 s）best-effort
    recovery**：合并本次运行遗留/crash 遗留的 spill，失败只打印
    `model_gate_audit_scope_recovery`/跳过，不向业务抛错；未使用 `model_scope` 的一次性入口仍由
    下一次成功追加或人工 recovery 收口；
    运维可在 prod repo 运行：
    `E:\Python314\python.exe -B -c "from pathlib import Path; from app.services.model_execution_gate import recover_spilled_audit; print(recover_spilled_audit(Path(r'<audit 文件绝对路径>')))"`
  - 读失败/追加失败不会删除 spill：读失败保留 `.jsonl` 并计入 `read_failed_files`；追加失败改名为
    `.failed.<ns>` 并计入 `failed_files`；已合并但删除失败改名为 `.recovered.<ns>`，避免重复追加；
    不可解析的尾行改名为 `.corrupt.<ns>`；这些文件都不会被自动再次扫描，需人工检查；
  - 进程退出/被杀后 spill 文件保留（owner lock 由 OS 释放），不会消失；
  - spill 写失败才打印 `model_gate_audit_record_lost`；审计路径任何异常都不向业务抛出。
- 成本量级：正常追加仍是约 3–5 ms（一次 OS 锁周期 + 一次短写）；只有异常锁超时才付一次
  **0.5 s** 的有界等待，且只付一次（cooldown）。该成本不改变模型并发/hard ceiling，也不偿还
  Issue #55 的持久化优化（该优化是删掉 per-call breaker 写回，与审计锁无关）。

## 6. 验证

- `tests/test_issue55_quota_authority.py`（本轮新增，真实子进程）：同配额 2+2 合计 ≤2；2 vs 4 与
  4 vs 2 均 fail closed；同时初始化同/异配额只有一个文档；不同 Provider 独立；业务日期共享；
  runtime root 冲突 fail closed；`CNNC_MODEL_GATE_ROOT` 统一独立根；kill 后槽位/控制锁可复用；
  更新要求静默、generation 递增、旧值 fail closed；配置文档不含秘密。
- `tests/test_issue55_audit_spill.py`（本轮新增，真实子进程）：正常路径格式不变；锁被卡死时业务
  模型调用仍在 **0.5 s 量级**完成、共享 JSONL 零写入、spill 可解析；kill 后 spill 保留并可恢复；
  两进程 spill 文件不互相覆盖；recovery 跳过活跃 writer；degraded cooldown 不重复等待；
  `model_scope` 退出自动恢复 crash-left spill。
- `tests/test_issue55_model_cross_process.py`（上一轮新增，本轮更新 root 契约）：2 进程审计完整性、
  跨进程并发上限、崩溃释放。
- 既有回归：`tests/test_issue55_model_persistence.py`、`tests/test_issue55_model_concurrency.py`、
  `tests/test_model_scheduler_gate.py`、`tests/test_incremental_audit_runtime.py`、
  `tests/test_work_01_saas_approval_json_audit.py`、`tests/capacity/` 等；本轮实际数字见最终报告
  `docs/audits/CNNC_FINAL_BUSINESS_RECOVERY_AND_PERFORMANCE_20261213.md`。
- 2026-12-13 新增（`tests/test_issue55_model_concurrency.py` Part 3）：binary policy 下
  `model_config_effective.effective_concurrency` 必须报告策略 bound 而非 pre-policy tuning；
  `tuning_concurrency`/`policy_max_concurrency`/`concurrency_notes` 覆盖策略覆盖与
  “seed 低于硬上限且无 Provider 配额”两种漂移；legacy policy 保持原 bound。
- 未验证：真实 Provider / 真实招商局 / 生产库；`LIVE_PROVIDER_NOT_VERIFIED` 保持不变。

## 7. 剩余风险（未关闭项）

1. **跨部署根/checkout**：同一主机上如果从不同 checkout 或不同 `--runtime-root` 启动模型入口，
   且没有设置同一个 `CNNC_MODEL_GATE_ROOT`/`CNNC_MODEL_RUNTIME_ROOT`，它们仍会各自建池。生产
   scheduler/Dashboard/默认入口已核对为同一 `cnnc-prod-runtime\runtime\incremental_price_audit`；
   从开发 worktree 手工运行的一次性入口属于此类，操作上必须显式设置同一 root。无法从单进程代码
   自动发现机器上所有部署根。
2. **Provider 账号识别**：作用域只能看到 endpoint/model；同 endpoint/model 的不同账号在未设置
   `CNNC_MODEL_PROVIDER_ACCOUNT_LABEL` 时保守共用一个池（只会少用，不会超用）。真实账号配额仍需
   运维核对。
3. **外部调用者**：不经过 `title_match_model_adapter` 的仓库外进程无法被约束；repo 内不存在这样的
   生产入口，但无法从代码层证明机器上不存在。
4. **计划任务补跑**：`CNNC-PriceAudit-Incremental-Makeup-*` 是历史一次性任务；若人工再次运行，仍受
   同一日锁 + 共享槽位约束，但操作上不应与当日 tick 并行。
5. **容量实验**：`L/C` 仍是投影，不是真实 Provider 吞吐测量；`CNNC_10K_CAPACITY_VERDICT` 不因本轮
   改动变化。
6. **启动日志与 binary bound 的口径差异（2026-12-13 已关闭）**：`model_config_effective` 过去把
   `_config_for_policy` 覆盖前的 pre-policy tuning 打印成 `effective_concurrency`，生产因此被误读为
   “有效并发 12”。2026-12-13 起：`effective_concurrency` = tick 真实 bound（binary policy 与
   Provider 配额 clamp 之后），`tuning_concurrency` = pre-policy tuning，`policy_max_concurrency` =
   策略上限；当 binary policy 覆盖 seed 或 seed 低于硬上限且无 Provider 配额时
   `concurrency_notes` 显式标注。生产 `data/model.env` 同时从 12 对齐为 256。
7. **生产 gate 尚无运行证据**：部署后的生产 tick 因 CNNC 登录态过期（8h TTL、无 refresh token）
   在 DETAIL 阶段即 `CnncAuthError`，从未进入 MODEL 阶段；运行目录没有 `_model_gate` /
   `model_call_audit.jsonl` / breaker 产物。跨进程槽位、配额文档、审计 spill 只在本地真实多进程
   测试与代码审查中验证，未在部署后的生产 tick 中观察。
8. **文件锁前提**：`ProcessLock` 是 advisory byte lock，生产假设 runtime root 在本地 NTFS（E:）；网络
   文件系统/同步盘的锁语义不同，未验证。
9. **审计 spill 的恢复**：同进程下一次成功追加会自动合并自己的 spill；tick/closeout/recover-model
   的 `model_scope` 退出时再做一次 0.5 s 有界 best-effort recovery，正常结束的运行不会把可恢复
   spill 留给人工。未使用 `model_scope` 的一次性入口、或 recovery 时锁仍被占用/读失败的 spill，
   仍需运维在确认锁恢复后运行 `recover_spilled_audit` 并检查
   `recovered_records` / `skipped_live_files`；未恢复的 spill 不会丢，但不会自动进入主 JSONL。
10. **Demo/历史资料**中的旧 work_01 “batch 30 / 并发 12”属历史资料；当前 work_01 路径强制单 target、
    线程上限 4，不应再当作运行配置。

## 8. 2026-12-17 QUOTA-RACE-01 与观测补充

- **Windows 瞬时共享冲突有界重试**：`provider_quota.json` 的读取遇到瞬态 `PermissionError`
  （Errno 13 / WinError 5/32/33）时，以 2 ms 起、50 ms 封顶的指数退避在 2 s 预算（最多 128 次）
  内重试；耗尽后仍抛 `ProviderQuotaStateError`，绝不回退 256。写入侧的 `os.replace` 对同类冲突
  在相同预算内重试，耗尽抛 `ProviderQuotaUnavailable`；临时文件只在同目录原子替换，清理异常不会
  遮盖原始错误。损坏 JSON / 非法 UTF-8 / 错误 quota、generation、provider_scope 立即 fail closed，
  不重试也不当作未初始化。`provider_quota_io_stats()` 暴露 `read_retries`、`read_failures`、
  `write_retries`、`write_failures`、`cleanup_failures` 五个计数；tick 摘要可带出
  `provider_quota_read_*` / `provider_quota_write_*` 的最近进程快照。
- **槽位等待观测**：`ModelCallTicket.slot_wait_ms` 记录 `begin_call` 进入 gate 到取得本地+共享槽位
  的等待；`model_call_audit.jsonl` 增加加性字段 `slot_wait_ms`、`error_type`（旧消费者忽略）。
  它只是观测，不参与调度决定。
- **Dashboard 性能投影**：`app/services/performance_monitor.py` 只读派生 `model_call_audit.jsonl`、
  当日 SQLite、auth ledger/state 与 `sqlite_metrics.json`（`DailyAuditStore.update_daily_metrics`
  每 tick 写一次的小 sidecar）。`build_dashboard_summary()["performance"]` 严格区分 day 累计、
  latest_tick、configured；缺数据为 `None`→前端“暂无数据”。`performance` 不含每次变化的
  `generated_at`，因此不破坏 summary ETag。
- **SQLite 指标范围**：`sqlite_metrics.json` 的 tx_count/commit/lock_wait/busy 是最近一次命令的
  `DailyAuditStore` 实例进程内累计（`sqlite_metrics_snapshot()`），不是当天跨进程累计；它只在
  `update_daily_metrics` 时落盘，不在每条业务记录上同步写。
- **Provider 配额仍未知**：产品 256 与 251 个已存在槽位文件不是 Provider 授权。2026-12-17 官方
  模型列表仍标注当前模型最大 RPM 30000 / TPM 5000000（非刚性，受平台负载影响），未提供可核实的
  账户并发连接数；无授权控制台凭证，`provider_quota.json` 不存在，`PROVIDER_QUOTA_VERIFIED=NO`。
