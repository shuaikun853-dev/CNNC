# 第一步：增量调度

> 这是 legacy 全量价格审计之外的有限 tick / finalize 运行手册。仓库提供受控的 Windows
> Task Scheduler 脚本，但必须显式传 `-Apply` 才会改系统；legacy 对照和 rollback 仍按
> [STEP_1_PRICE_AUDIT.md](STEP_1_PRICE_AUDIT.md) 执行。

写盘维护、每日 dispatch JSONL、重复快照保留、fallback 临时文件生命周期及 snapshot membership 复用的兼容发布门禁，见 [RUNTIME_WRITE_AMPLIFICATION.md](RUNTIME_WRITE_AMPLIFICATION.md)。

## 当前入口与状态

完整快照拉取后，同款二元策略为模型保留最多 180 秒的执行时间，上限还受本轮可用时间的一半约束。详情证据已验证的行当轮可以进入模型，其余详情和模型工作从生产检查点继续。开场招商局回收最多使用 90 秒，且不超过本轮可用时间的一半。已回收的任务保持去重，剩余任务在模型之后按剩余预算处理。

增量第一步的 SaaS 待审 queryAll 每页上限为 100,000 条。中核客户侧每页上限同为 100,000 条，并继续校验文档 ID 唯一性。独立预爬扫描沿用默认分页。两侧都须核对分页总数。任一页总数变化时继续作废该轮并从第一页重拉，不能将不完整数据写入快照。

从仓库根目录运行。直接脚本与模块形式等价；Windows Task Scheduler 可采用前者：

```powershell
python scripts\incremental_price_audit.py tick --help
python scripts\incremental_price_audit.py finalize --help
python scripts\incremental_price_audit.py status --business-date 2026-08-11
python scripts\incremental_price_audit.py lock-status --business-date 2026-08-11
python scripts\incremental_price_audit.py doctor --business-date 2026-08-11
```

默认 runtime root 是 `runtime/incremental_price_audit`；每个业务日在各自目录保存
`state.sqlite3`、`incremental_price_audit.lock`、`BATCH_STATE.md`、`daily_status.json` 和正式 Excel。
SQLite 是唯一状态权威；`daily_status.json` 只是每次有限命令结束后的原子便利快照。显式传入的 `--runtime-root` 必须保留调用者路径（包括 Windows Junction 别名），不得通过 `resolve()` 静默改写到另一个 worktree。Windows reader 短暂占用 `daily_status.json` 时先有界重试原子替换；重试耗尽只记录 `DAILY_STATUS_PUBLISH_FAILED`，不得反向把已经完成的 PriceAudit 业务命令改成失败。`status` 和
`doctor` 都只读，缺失状态返回 `MISSING`，不会创建目录、数据库、发网络请求或修改 Scheduler。
`lock-status` 只探测该业务日的 OS writer lock；writer 活跃时报告
`production run currently active` 以及能够可靠读取的 PID、命令、启动时间和调用来源，不等待、不写 SQLite。

`status` 固定报告最新快照、发现/新增/变更/已处理数量、Detail/Model 的 pending/running/completed/
terminal、crawl 与远端任务的 pending/running/exported/unknown/manual、freeze/final pending/finalized，
并给出下一条受控动作。`doctor` 只核对本地文件、模型配置键名、SQLite `quick_check` / schema、
过期 lease 和 finalized artifact；不会显示密钥值。默认只把 shadow 所需依赖当硬要求；带 `--enable-remote-writes` 才把招商局依赖
计入健康判定，避免一个系统的认证问题无条件阻塞其他阶段。

SQLite 仅有十张 checkpoint 表：`daily_runs`、`snapshots`、`audit_items`、`snapshot_members`、
`stage_work`、`remote_jobs`、`crawl_work`、`local_fallback_work`、`remote_job_replacements` 和
`remote_job_rebuild_actions`。不要手改数据库、删除 lock，或把不同调度任务指向不同的 runtime root。

## 推荐的 Scheduler 配置

正式启用时只设置一个 Windows Task Scheduler 任务，避免 tick 与 finalize 两个任务在边界处竞争：

| 项目 | 配置 |
|---|---|
| Task name | `CNNC-PriceAudit-Incremental` |
| Program | Windows PowerShell |
| Arguments | `-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File <runner> ...`（隐藏窗口:自动触发不弹窗,用户关闭可见 PowerShell 窗口不再误杀 job object 内的 Python tick;2026-08-28 事故后加固） |
| Runner | `scripts\run_incremental_price_audit_scheduled.ps1` |
| Start in | 仓库根目录 |
| Principal | 注册时的交互用户,`LogonType Interactive` + `RunLevel Limited`(S4U 需先验证网络/cookie/profile,未验证不切换) |
| Trigger | 每周一至周五共四个 trigger：09:00 起每 15 分钟唤醒至 16:45；17:00 起每 3 分钟唤醒至 17:57；18:00 起每 5 分钟唤醒至 20:00；另加 20:35 一次性 Safety Closeout（最后一次自动启动 20:35） |
| Multiple instances | **IgnoreNew** |
| Application budget | tick/harvest-only **720 秒**；closeout **1680 秒** |
| ExecutionTimeLimit | **32 分钟（1920 秒）** |

runner 是一次性有限进程，不含常驻 daemon。09:00-16:00 整点运行 `tick`；09:15-16:45 的白天非整点
15 分钟唤醒运行 `harvest-only`（只回收已存在的招商局 remote jobs：不查 SaaS、不跑 Detail/Model、不
submit、不 finalize；本地无 eligible remote job 时纯本地 NOOP，不请求招商局）。17:00-17:57 每 3 分钟
运行一次完整 `tick`（harvest、reconcile、local fallback eligibility/execution 均在场；单轮超时不并发，靠
IgnoreNew 丢弃重叠 trigger）。不再保留 17:55 harvest-only 特例。18:00-20:00 每 5 分钟提供一次 `closeout` 启动机会，
**20:00 是 5 分钟窗口的最后一次**；20:35 是一次性的 Safety Closeout，也是当天最后一次自动启动：
19:55 的 closeout 运行超过 5 分钟时 20:00 trigger 会被 IgnoreNew 丢弃，若该轮随后以 WAITING_REMOTE
结束，当天仍由 20:35 补一次自动 closeout（20:00 起跑的一轮最晚 20:32 被 32 分钟硬上限终止，20:35
必可启动；当天已 FINALIZED 时按现有幂等语义直接 NOOP，不重写 final.xlsx）。20:36 后不再有任何
自动调度，即使被人工误调用也会快速空操作退出。

### 增量自动本地兜底

该策略只属于日常 incremental scheduler，与完整 STEP_1 的人工 manifest 授权入口相互独立：

- 09:00-16:59：远端任务开始满 60 分钟后的第一个完整 tick，先做最终招商局查询，仍无有效价格才进入本地兜底。
- 17:00-17:59：第一次远端检查只落账 `last_remote_check_at`；至少 3 分钟后的下一次完整 tick 再最终查询，无价格才以 `PEAK_3M` 兜底。
- 18:00 以后：closeout 先最终 harvest，再以 `AFTER_1800` 立即处理受支持的 unresolved URL，然后重新计算 blockers。

远端已确定失败时不再等上述时钟：exact URL 的 `NO_RESULT` / `TERMINAL_FAILED`，以及由 exact SQL 零匹配引起的 `MANUAL_REQUIRED`，在固定 8 站范围内立即进入最终只读安全检查；身份冲突仍保留人工判定。最终检查的结果分别是远端有效结果优先、可本地接管、远端仍在途、提交身份不明、查询失败，不再用“查询成功”误作“允许本地”。`SUBMIT_UNKNOWN` 的 POST 若可能已发出，必须先由既有 exact reconcile 累积 4 次确定性无任务证据，启动脚本前再做一次只读精确核查；FOUND/诊断性失败不接管。`harvest-only` 不新建远端任务，但预算足够时可推进已符合门禁的本地兜底。所有本地 crawler 调用方使用 `runtime/_locks/global-crawler.lock`；抢不到锁则本轮延期，不消耗尝试次数。

自动范围固定为 `nbdeli / guangbo / ofs / lxwlmall / qstbg / ycw / comix / tima`。大江 `b.zdet.net` 不支持招商局，不伪造 sourceId，也不进入依赖 remote job 的增量自动兜底；它只在完整 STEP_1 的人工 multi-site manifest 候选数/SHA-256 二次授权后直接运行固定 revision 的 `zdet` 脚本。每个 exact URL 原子 claim，partial job 只发送仍未取得可信价格的 URL；remote `NO_RESULT` / `TERMINAL_FAILED` 是无有效价格的证据，仍可进入本地兜底。最终远端查询若重新取得有效招商局价格则先用远端价格解决该 exact URL，不启动本地爬虫。本地 SUCCESS 可用 `本地兜底:<site>` 价格覆盖该 exact URL 的 remote 终态；本地失败或崩溃保留原 remote 终态及证据，本地 ledger 最多尝试 2 次且耗尽后不再 claim，同一轮不 tight-loop。验证码、登录墙、风控、外来/重复 URL、manifest 不一致和非法价格均 fail-closed，输入预检与输出解析均按站隔离，不把单站错误扩散到其他站。multi-site child 的 exit 2/3 不抹去其他站已严格校验的成功 XLSX；缺失或损坏的站点单独失败/风控停止。最终远端检查后、逐项 claim 时以及真正启动 child 前都重新检查 live tick 预算；扣除 heavy-work reserve 后不足 60 秒不启动 child，未启动的 claim 退还尝试次数、留待下轮，child timeout 不超过启动时剩余可用预算。招商局迟到结果不得覆盖 local SUCCESS。价格阻塞解除只按明确正向条件：①旧有本地兜底授权，`SUBMITTED`/`SUBMIT_UNKNOWN`/`MANUAL_REQUIRED` 的每条关联 crawl 均为有效精确 `SUCCESS` 且至少一条来源为 `本地兜底:*`；这是价格就绪及旧授权证据，不表示远端已对账或完成；②job-88 安全例外，仅 `MANUAL_REQUIRED` 且同一 job 的每条关联 crawl 均为有效精确 `SUCCESS`、job 持久化 `post_attempted=1` 和非空 `remote_identity`（保持历史 state 不改写）。其他状态（含 `SUBMIT_INTENT`、`PRIORITY_PENDING`、无本地兜底证据的 `SUBMITTED`、`RUNNING`、`EXPORTED`、`COMPLETED`、`SUPERSEDED`、`RECOVERY_EXHAUSTED`、空/未知、缺失 job/孤儿关联）一律继续阻断；不得按状态黑名单或数量相等推断关闭。最终失败链接投影也按 exact `(mall, original_url)` 判定：`SUCCESS`、结果 JSON 可解析、价格语义有效且来源为 `本地兜底:*` 的 URL 不再追加“爬取失败”，同一 remote job 的其他 `NO_RESULT`、terminal 或仍未解决 URL 继续分别输出失败行。
商城爬虫对已锁定 exact URL 明确返回 `NOT_FOUND`（商品不存在/已下架且无认证、风控或网络错误）时，增量与完整 STEP_1 共用同一业务判定：价格记为 0、状态为 `PRICE_IS_ZERO`，来源保留 `NOT_FOUND:原因`，经既有 `SUCCESS` 完成通道落账。该 URL 不再进入缺价/人工处理，也不再因关联远端陈旧状态阻塞收口；其他尚未解决的 URL 仍独立阻塞。`FAILED`/`UNKNOWN`、空输出、超时、登录/验证码或 401/403/405 仍不是业务零价，不得用错误文本中的“下架”冒充确认结果。已 FINALIZED 的历史日期不迁移、不重写。

### 客户参考链接预爬结果字段契约

招商局导出结果进入 `crawl_work.result_json` 和 Shared Crawl Cache 时，不得只保留价格。生产字段契约固定为：`page_price_value`、`page_sku_id`、`page_title`、`channel`、`comment_count`/`comment_count_raw`。其中 `商品最小品类单元id` 是页面真实 SKU 证据；合法值以 `sku_status=CONFIRMED` 写入 `real_sku_id`，只有页面 SKU 缺失时才允许回退到请求侧合法 SKU 并标记 `UPSTREAM_PROVIDED`，`zhpq-*`/`ROW<n>` 等临时码仍保持 `UNRESOLVED`。商品标题写入 cache `title`，整数评论写入 `comment_count`；`1万+` 等不能无损转整数的评论原文只保存在 payload `result.comment_count_raw`，不得伪造整数。

`sync_daily_internet_results` 和 customer-prewarm 招商局收割必须遵守同一字段契约。历史成功任务可使用 `backfill-zhaoshang-history` 从已经存在且通过 provenance 校验的 `result.xlsx` 追加式补全旧缓存的页面 SKU、标题和评论；补全不得重新 create/prioritize/reconcile/crawl，必须保留 append-only 历史并幂等。第三步消费规则见 `STEP_3_NO_PUSH_PROCESSING.md`：京东、苏宁只有评论证据也齐全时才算可直接复用的完整缓存命中。

closeout 在一个进程内持续推进，不为下一个 5 分钟唤醒等待：SaaS 稳定观察最快每 300 秒一次，
招商局 full sweep 最快每 600 秒一次（单批最多 6 个，一轮覆盖全部 eligible remote jobs）。18:00 后只要
最近 authoritative 观测的 `(row_count, ordered_hash, content_hash)` 连续 600 秒一致、双侧观测时间偏移在
`max_cross_side_offset_seconds`（默认 120s）内且 `snapshot_observation_provable=true`，即可 freeze
最新 snapshot（17:45 与 18:00 相同则 18:00 直接 freeze，无需等到 18:10；期间变化则窗口重新计时）。
分页完整性现在同时校验 count 漂移、整页/非相邻重放（digest set）、跨页边界重叠和每页 payload digest；
34 条 `duplicate_ordinal>0` 的合法重复原样保留，禁止唯一键去重。检测到漂移时 closeout 有界重试
（同一签名最多 3 pass，retryable 总预算 8 pass），重试耗尽以 `FAILED`（exit 2）与
`retry_exhausted=true` 明确报告；不得静默 `CLOSEOUT_DEADLINE` 成功。无法证明完整性
（coherent truncation 等上游不提供 total/cursor 的形态）必须在 evidence 标 `unverifiable_total=true`
并禁止 freeze/发布。
`customer_count` 只作为独立观测指标，不参与 freeze equality gate。已 frozen 后不再 discover，
只继续 Detail/Model/Submit/Priority/Harvest/backfill/readiness/materialize；blocker 清零后同一进程立即
materialize final.xlsx。`state=FINALIZED` 后任何 Scheduler 或手工 tick/closeout/finalize 都在发出
SaaS/招商局/remote submit 请求前直接 `ALREADY_FINALIZED` NOOP，并从 durable metrics 复用原始
completeness 状态（不得按实时 readiness 重算成 COMPLETE）。

高频窗口只提高空闲后的响应速度，不改变并发语义：任务级 `IgnoreNew` 保证任意时刻至多一个生产
writer。例如 17:30 的 tick 运行 9 分钟时，17:35 的 trigger 被自动丢弃，17:40 正常启动；18:00 的
closeout 运行 12 分钟时，18:05 与 18:10 被丢弃，18:15 重新进入；closeout 提前结束后最多约 5 分钟
即可获得下一次启动机会，而不再是 15 分钟；19:55 运行 28 分钟时 20:00 被丢弃、20:23 结束后由
20:35 Safety Closeout 补位。

Scheduler 默认仅周一至周五运行。周六、周日中核不产生业务推送，因此不执行自动增量处理。
主限制由 Weekly trigger 的 `Monday` 至 `Friday` 实现，不注册周末 trigger，也不启用
`StartWhenAvailable`；runner 的周末快速退出只是防止人工误调用的第二层保险。本配置不代表中国
法定工作日日历，不处理节假日或调休。

按 `runtime_root + business_date` 建立的非阻塞 OS file lock 是手工 CLI 与 Scheduler 共用的第一层
生产互斥；它在 SQLite、priority、export、download、harvest、backfill、readiness/freeze 和正式物化前取得，
并覆盖整个命令生命周期。`tick`、`closeout`、`finalize`、`drain-only`、`harvest-only` 竞争同一把锁；拿不到时立即输出
`SKIPPED_ALREADY_RUNNING` 并以 0 正常退出，不等待也不进入 lifecycle。**整轮跳过不再是无痕的**：
runtime root 下持久化 `skip_state.json`（连续跳过次数、最近原因、最近 skipped_at、next_action），
`status` 暴露 `scheduler_overlap` 与自上次成功以来的跳过次数；被跳过的工作由下一次调度唤醒继续，
运维可据此判断是否需要人工补跑。Windows Task Scheduler 的
`IgnoreNew` 是额外的 no-overlap 防护，内部 fenced DB lease 继续保留。预算接近末尾
reserve 时不会领取新重工作，下一次调度唤醒继续 backlog（白天最多 15 分钟、17 点高峰与
closeout 窗口最多 5 分钟）。每个 worker 有单任务 deadline、全局 tick deadline 和 join deadline；
超时 worker 的结果被隔离为不可发布（abandoned tombstone），并持久化诊断，绝不静默发布。
Python wall-clock budget 无法强行中断卡在操作系统或第三方库里的单次调用，所以 Scheduler 在 32 分钟作硬兜底。
若硬停止恰逢 POST，已落库的 immutable intent 会在下一 tick 进入精确对账，而不是重发。调度日志按业务日写入
`runtime\incremental_price_audit\scheduler_logs\YYYY-MM-DD.log`。

注册脚本默认只打印计划，下面第一条命令不会修改系统。本阶段验证通过且获得启用确认后，才执行
第二条；默认预览仍保持 shadow，不创建远端任务：

```powershell
powershell -NoProfile -File scripts\register_incremental_price_audit_tasks.ps1
powershell -NoProfile -File scripts\status_incremental_price_audit_tasks.ps1
```

正式生产注册必须在核对预览后显式携带远端写授权：

```powershell
powershell -NoProfile -File scripts\register_incremental_price_audit_tasks.ps1 `
  -EnableRemoteWrites `
  -Apply
```

### 模型吞吐调参(可选,2026-08-28 Review Round 2 收口;Round 3 拆分两世界键名)

增量 STEP_1 有界并发模型批处理(tick 内 MODEL 阶段)支持以下可选调参键:

| 键 | 默认 | 生效位置与优先级 |
|---|---|---|
| `TITLE_MATCH_MODEL_MAX_CONCURRENCY` | 未设置时默认 256（代码硬上限；受 Provider 配额约束） | 进程环境变量 > `data/model.env` > 默认;只作用于增量流水线；配置值 >256/≤0/非整数启动即失败。注意：该值只是启动 seed；生产 `attributes_binary_v1` 路径在 MODEL 阶段前由 `_config_for_policy` 改用批次策略的 `max_concurrency`（`config/same_product_match.json`，当前 256），本键不能单独把 binary tick 降并发。2026-12-13 起 `model_config_effective.effective_concurrency` 直接打印**真实 bound**，该 seed 保留在 `tuning_concurrency`，并在 `concurrency_notes` 标注 `binary_policy_overrides_tuning` / `tuning_below_hard_ceiling_without_provider_quota` |
| `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` | 未设置（不限额） | 进程环境变量 > `data/model.env`（tick/closeout/`audit_saas_excel_file.py` 会读取并导出）；Provider 契约配额，只降不升；有效并发 = `min(配置值, Provider 配额, 256)`。首次显式值成为该 Provider scope 的权威 `provider_quota.json`；其他入口显式值不一致时 fail closed，未显式设置则采用共享值。变更须停入口、无在途槽位后走 `set_provider_quota()` |
| `ZHAOSHANG_BATCH_HARVEST_READ_CONCURRENCY` | 3 | 进程环境变量 > 默认；只允许 1..3；非法值启动即失败；只作用于 batch-bridge harvest 的**只读**段（progress/probe/SQL 结果读取），创建/提交/priority 写保持串行 |
| `TITLE_MATCH_MODEL_INCREMENTAL_BATCH_SIZE` | 未设置（无论取值，实际派发都强制单 target=1） | 进程环境变量 > `data/model.env` > 默认;仅校验正整数、不改变批大小;增量专属键,work_01 不识别 |

要点:

* 这些调参键是 **optional runtime tuning**,不属于"API_KEY/BASE_URL/MODEL_NAME 三键必须齐"的 required 配置门;缺省完全合法。
* 无效值(非数字、0、负数)一律 **fail closed**:tick 构建 `TickConfig` 时直接抛 `RuntimeConfigurationError`,不会静默回退。
* **模型并发硬上限 256（Issue #55）**:代码硬上限是 256（部署中的生产快照 `380ec48` 即 256）；旧文档中的 12 来自 `ca1f8f7` 整改提交自造，没有任何 Provider 配额/RPM 证据，已作废。`config/same_product_match.json` 的 `max_concurrency` 与
  进程环境/`data/model.env` 的并发解析统一经过同一个 gate loader：显式配置超过 256、非整数或 ≤0 时**启动即失败**
  （在创建 run_dir/BATCH_STATE 之前），不得静默降级或 clamp 后继续；可选 Provider 配额
  `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` 只降不升，有效并发 = `min(配置, Provider 配额, 256)`。
  **二进制策略的两段解析**：生产 `attributes_binary_v1` 下，`run_incremental_tick` 在 MODEL 阶段前调用
  `_config_for_policy`，把 `config.model_max_concurrency` 改为 `min(policy.max_concurrency（config 文件 256）,
  256, model_worker_limit 或 256)`。因此 tick 模型阶段实际 bound 由策略契约决定。2026-12-13 起启动日志
  `model_config_effective` 的 `effective_concurrency` 就是该真实 bound；`tuning_concurrency` 才是 seed，
  `policy_max_concurrency`/`concurrency_notes` 用于识别策略覆盖与配置漂移（历史 12 只是 seed，不是生产实际并发）。
  所有模型入口（tick、`recover-model`、文件/人工入口、任何导入 adapter 的 CLI）共用同一并发门禁、429 熔断、
  幂等批次 claim 和审计 JSONL。每轮启动在 stderr 打印一行 `model_config_effective {...}`（stdout 仍只输出单个 JSON 结果），供审计实际生效值。
  该门禁的**进程内** bound 之外还有**跨进程共享槽位**（`<coordination root>/_model_gate/<provider-scope>/`，既有
  `ProcessLock`，槽位数由该 scope 的权威配额文档决定，默认 256）：tick 与人工一次性文件入口、`recover-model`
  等不同进程并发时合计受同一共享上限约束，不同业务日期也共享同一池；进程崩溃/被终止时操作系统自动释放
  槽位/控制锁；多槽位允许真实并行，不是把所有模型请求串行的单一文件锁。协调根优先级为
  `CNNC_MODEL_GATE_ROOT` > `CNNC_MODEL_RUNTIME_ROOT` > run dir 部署根（business date 取父目录）；env 与
  scoped root 冲突时 fail closed。Provider 配额只在**显式值**参与校验：首进程原子创建权威文档，后续显式值
  必须一致，未显式设置则采用共享值；不一致 `ProviderQuotaMismatch`，不会自动扩大。
  审计 JSONL 正常路径仍是 `<audit>.lock` 跨进程串行；**锁超时/不可用时不再写共享 JSONL**，改写入
  `<audit>.spill/spill_<pid>_<token>_<ns>.jsonl`（可解析、含 `audit_spill`/`audit_spill_reason`），锁恢复后由
  下一次成功追加或 `recover_spilled_audit(audit_path)` 合并。
  详见 `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md`；数据库级互斥（同业务日 tick/closeout/recover-model）
  仍由 `incremental_price_audit.lock` 保证，但**不覆盖**人工文件入口。
* **部署调参观测（2026-12-10，非产品硬上限）**:生产运行时 `data/model.env` 观测到
  `TITLE_MATCH_MODEL_MAX_CONCURRENCY=12`。这是**部署调参数据**，不是产品模型硬上限，也不是本文历史
  capacity-lab 的 C=12 实验。在当前代码的 binary policy 路径下它只作为 `tuning_concurrency`/TickConfig
  初始值，随后被批次策略 `max_concurrency`（config 文件 256）覆盖，所以该部署 tick 的模型阶段 bound 实际为
  256（未设置 Provider 配额时），而不是 12。2026-12-13 起启动日志 `effective_concurrency` 直接报告策略
  覆盖后的真实 bound，`tuning_concurrency` 才是 seed，`policy_max_concurrency`/`concurrency_notes`
  标明覆盖与漂移；生产 `data/model.env` 的 seed 也已从 12 对齐为 256（该文件被 gitignore）。
* **招商局只读并发（Issue #55）**:batch-bridge harvest 仅对身份独立的只读 job（progress 查询 / materialization probe /
  精确 SQL 结果读取）最多 3 路扇出；`SUBMIT_UNKNOWN` 对账、`crawlTaskManage/add`、Priority 数据库更新和其他远端写
  保持原有串行与顺序。整次 sweep 共享单一绝对 deadline，未开始时返回 `{"deferred": true}` 并退还 claim。
  durable tick counters `harvest_read_jobs/lanes/peak_inflight/deferred/errors/wall_ms` 可在 BATCH_STATE/日志核对；
  可用 `ZHAOSHANG_BATCH_HARVEST_READ_CONCURRENCY=1` 即时回到旧单路行为（无需改代码）。
* **HTTP 429 持久熔断**:收到 429 后立即停止新增派发，记录 Retry-After，按指数退避（上限 300s）写入
  runtime root 下按 business_date+model 键控的持久熔断文件；已提交请求正常结算，不得重复消费；
  熔断期满先单探针，成功后再渐进放量；下一 tick 不得以旧并发全速重来。
* **预算硬预留**:所有模型路径（含 legacy/恢复路径）在派发前扣除 `pre_model_budget`，单请求授予超时不得吃掉全部剩余预算。
* **迟到成功可恢复**:响应晚于授予 deadline 的结果不发布，记 `TERMINAL_FAILED` 前必须落为可重试
  （`MODEL_LATE_RESPONSE`/`retryable=1`），下一次 punctual 重试可幂等转 SUCCESS，不得永久人工失败。
* **批大小键名两世界隔离(Round 3)**:work_01 旧路径的批大小键是 `TITLE_MATCH_MODEL_BATCH_SIZE`(历史默认 30,当前 work_01 每次 HTTP 仍只判断一对标题),增量流水线**不读该键**——历史 `data/model.env` 里为 work_01 写入的旧值不会在增量代码升级后被静默激活。增量只认 `TITLE_MATCH_MODEL_INCREMENTAL_BATCH_SIZE`,且实际派发固定单 target(见上表)。
* work_01 一次性文件入口不读 `data/model.env`,其线程上限由 `TITLE_MATCH_MODEL_CONCURRENCY` 控制(`TITLE_MODEL_CONCURRENCY_MAX=4`,env 只能下调 1..4,默认 4;旧批量键 `TITLE_MATCH_MODEL_BATCH_CONCURRENCY` 只属于当前不被单 target 路径使用的旧批量分支),与增量 resolver 的 `MAX_CONCURRENCY` 是不同键、互不影响;每个 HTTP 调用仍经过进程级 `ModelExecutionGate`(见 `STEP_1_PRICE_AUDIT.md` 审计入口)。
* scheduler 生产可操作路径:修改 `data/model.env`(或注册任务的 runner 环境)后,下一轮 tick 自动以新值构建 `TickConfig` 初始并发;无需重新注册任务。但在生产 `attributes_binary_v1` 路径下,模型阶段并发会再被批次策略 `config/same_product_match.json` 的 `max_concurrency`（当前 256）覆盖——要真正降低 binary tick 并发,必须改批次策略契约（受审查的 tracked config）或设置 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` 全局配额;仅改 `TITLE_MATCH_MODEL_MAX_CONCURRENCY` 不会降低 binary 运行。任何调参都必须与代码硬上限一致并在启动日志与批次策略处核对；优先修正确性/恢复性，不得只靠提高并发宣称扩容（10,000 条容量结论见 `docs/runbooks/CAPACITY_10K.md`）。

### Deployment gate:注册脚本修改后必须重新 Apply（2026-08-28 Review Round 1）

**已经注册的 Windows Task 不会因为仓库里 `register_incremental_price_audit_tasks.ps1` 的代码更新而自动改变
Action/Principal/Settings。** 任何对注册脚本的修改（含本轮加入的
`-NoProfile -NonInteractive -WindowStyle Hidden` Action 参数）部署到生产目录后，必须重新执行上面的
`Register-ScheduledTask ... -Apply` 流程，否则线上任务仍以旧参数运行。重新 Apply 前先跑预览核对
Arguments,再 `-Apply`,然后用 `status_incremental_price_audit_tasks.ps1` 复核。

生产重新注册后的验收清单（全部通过才算部署完成）：

1. `status_incremental_price_audit_tasks.ps1` 输出的 `Arguments` 含
   `-NoProfile -NonInteractive -WindowStyle Hidden`（三者都在 `-File` 之前）。
2. 自动触发（或手动 Start-ScheduledTask）后,桌面/任务栏**无可见 scheduled PowerShell 窗口**。
3. Python child 正常运行：`scheduler_logs\YYYY-MM-DD.log` 出现该轮 START/END 结构化行与 python 输出。
4. 用户关闭任意无关 PowerShell/CMD 窗口,production task 不受影响（任务树仍在,日志持续追加）。
5. 用户在自己终端里 Ctrl+C 复制/中断操作,不影响 production task（无共享控制台）。
6. `scheduler_logs` 正常:按业务日追加、UTF-8 无 BOM、外部可并发读取。
7. Task Scheduler `LastTaskResult` 正常:成功轮次为 0;超时轮次为 124 且日志含 `TIMEOUT phase=...`;
   退出码 70/74 仅对应启动失败/日志写失败并在日志中有对应诊断行。

脚本固定使用 legacy 招商局 backend、`MultipleInstances=IgnoreNew`、三重复 trigger 加 20:35 一次性
Safety Closeout（白天 15 分钟、17:00-17:57 每 3 分钟、18:00-20:00 每 5 分钟、20:35 一次）和 32 分钟硬上限。
若发现旧的 `-Tick` / `-Finalize` 双任务仍存在，注册会拒绝继续，而不会暗中删除或制造竞争任务。
注册身份沿用当前项目的交互式低权限用户上下文；机器关机或用户未登录时不会强行改用另一套凭证。

自定义 root 或重新执行某日时，显式使用同一个绝对路径：

```powershell
python scripts\incremental_price_audit.py tick `
  --business-date 2026-08-11 `
  --runtime-root 'E:\.A中核运维\cnnc-ops-agent\runtime\incremental_price_audit' `
  --budget-seconds 720 `
  --shadow

python scripts\incremental_price_audit.py drain-only `
  --business-date 2026-08-11 `
  --runtime-root 'E:\.A中核运维\cnnc-ops-agent\runtime\incremental_price_audit' `
  --budget-seconds 3000 `
  --max-iterations 1000 `
  --zhaoshang-backend legacy

python scripts\incremental_price_audit.py lock-status `
  --business-date 2026-08-11 `
  --runtime-root 'E:\.A中核运维\cnnc-ops-agent\runtime\incremental_price_audit'
```

上面的 `drain-only` 是正式手工恢复入口，不是 dry-run，也不再由 Scheduler 自动调用；它与 tick/finalize
使用同一 writer lock。`harvest-only` 是 Scheduler 白天非整点槽位的自动命令，也可手工执行；它只调用与
tick/drain 同一个 `_harvest()` sweep（snapshot-at-start eligible 集合、按 `harvest_attempts,id` 排序、单批
最多 6 个、一轮覆盖全部 eligible、单 job 同轮只查一次），发现 `COMPLETED` 立即走现有 export/ingest 更新
crawl/remote durable state，但绝不 discover/Detail/Model/submit/freeze/materialize；CLI 不暴露任何远程写
开关。锁由文件句柄上的 Windows `msvcrt` 非阻塞字节锁持有，进程正常退出、异常、
Ctrl+C 或被操作系统终止后都会由 `finally` 或 OS 自动释放。旁路 owner JSON 仅用于展示，不能决定
锁是否占用；即使异常后留下 stale metadata，下一 owner 仍以 OS lock 为准并覆盖它。

`drain-only` 在 18:00 前返回未就绪；之后只处理已经由 finalize 通过来源数量 gate 冻结的 snapshot，
不会自行 discover 或冻结任意历史 snapshot。
内部 `harvest_batch_size` 仍为 6，但同一命令会重新读取 SQLite 并连续处理下一批，直到 existing remote
全部完成、整轮无有效状态推进、达到 wall-clock deadline 或 `max-iterations`。priority 从
`PRIORITY_PENDING` 推进到 `SUBMITTED` 后，下一内部 iteration 会在同一命令中继续 export/harvest，
不等待下一次调度。单批 harvest callback 上限仍为 60 秒；手工命令预算保留正式物化时间，外层 hard timeout
watchdog 和 `max-iterations` 是额外保险。已经 `COMPLETED` 的 job 不进入候选集。

命令可重复触发：未 drain 时保持 `FINALIZING`，只有 Detail/Model/crawl/remote pending 时按正常等待退出；terminal、未规划 crawl、
无效价格、remote `MANUAL_REQUIRED`、非法 remote state 或产物冲突才作为可操作阻塞返回非零。关联 frozen
mandatory crawl 的 remote job 通常必须完成自身状态证据（`COMPLETED` 要 POST 身份证据、`SUPERSEDED` 要 replacement lineage、`RECOVERY_EXHAUSTED` 要完整恢复证据）。价格门禁只有两个正向例外（共享谓词 `remote_job_is_closed_by_linked_success`）：仅 `MANUAL_REQUIRED` 且同一 job 每条关联 crawl 均为有效精确 `SUCCESS`，job 持久化 `post_attempted=1` 与非空 `remote_identity` 时，按 job-88 例解除陈旧价格阻塞并保留历史 state；或旧有本地兜底授权，仅 `SUBMITTED` / `SUBMIT_UNKNOWN` / `MANUAL_REQUIRED` 全部关联 crawl 有效成功且至少一条来源为 `本地兜底:*`，该证据只证明价格就绪、不代表远端已对账或完成。缺失 job、孤儿/跨 job 关联、空/未知 state、`SUBMIT_INTENT`、`PRIORITY_PENDING`、无本地兜底证据的 `SUBMITTED`、`RUNNING`、`EXPORTED` 等一律阻断；任一关联 URL 不是有效精确 `SUCCESS` 都不能按 job 级别放行。`_backlog`、状态、正式收口、Dashboard 与远程回收都传真实 job/state 并复用该判据。命令总预算至少还剩 60 秒才开始正式物化，
否则 checkpoint 后交给下一次 `drain-only`。完成后 workbook/manifest 只会复用同一 frozen artifact，
输出路径 intent 在落盘前已唯一登记，冲突不会先写出第二份正式文件。
物化前先以私有 intent 固定本次输入 hash 和最终 metrics（不作为 finalized 指标发布）。workbook/manifest
物化后，正常与强制收口均在同一个 SQLite transaction 中提交 `FINALIZED`、`final_manifest_hash`
和 intent 中的最终投影/强制收口 metrics，并移除 intent；事务失败则保留 `FINALIZING`。
重试会校验并复用同一 workbook/manifest、提交首次物化时固定的指标，晚到采集不得改写原正式表或指标。
若输入变化造成 manifest 冲突，必须停下人工核对，不能静默改写已出版文件。
文件系统物化与 SQLite 提交不是跨系统 ACID transaction。

只有业务方对指定批次明确接受缺价时，已绑定 exact remote identity、任务已 `COMPLETED`、且本地
导出结果证据完整但找不到该 crawl identity 返回行的 `TERMINAL_FAILED`，才可受控转为
`NO_RESULT`。该状态保留原错误和导出证据，正式表显示“无采集结果”且价格留空，绝不能写成 0；
没有建立 crawl work 的 frozen 记录仍是 finalize blocker，不能借此批量放行。

## COMPLETE 完整性状态机（普通 finalize 与 force-finalize 共用）

业务例外清单的生成/校验/普通收口环境变量/强制收口命令与回滚细节见
[MISSING_PRICE_EXCEPTION.md](MISSING_PRICE_EXCEPTION.md)。

两个最终路径必须共用 `app/services/completion_integrity.py::assess_completeness`，禁止一边改门禁另一边绕过：

| 计数（冻结快照） | 默认阈值 | 说明 |
|---|---:|---|
| `remote_incomplete` | 0 | 与冻结行相关、仍 INFLIGHT（SUBMITTED/RUNNING/EXPORTED）的远端任务 |
| `unresolved_remote_tasks` | 0 | intent/SUBMIT_UNKNOWN/priority_pending/manual/invalid 的未决任务 |
| `unaccounted_input_rows` | 0 | 源行→快照→发布对不上的行（含 `input_scope_proven=false`） |
| `missing_price_rows` | 0 | 投影后应爬行无有效页面价（含追加失败链接行） |

- `COMPLETE` 硬条件：四计数全 0。阈值不是“把 COMPLETE 放宽”的工具。
- `COMPLETE_WITH_EXCEPTIONS`：**仅缺价**且逐条例外完整覆盖（`record_id`、`reason`、`approved_by`、`approved_at`、`frozen_snapshot_id`、清单 SHA-256）；代码不得自动批准；remote/unaccounted 永不可例外。
- `BLOCKED`：无合法例外的缺价、远端未完成/未决、输入未入账、证据冲突、`FORCE_FINALIZE_RECOVERY_EVIDENCE_DRIFT`。
- `WAITING_USER` / `ACTIVE`：沿用既有 MANUAL/可重试语义；`COMPLETE_LEGACY_UNVERIFIED`：部署前已 FINALIZED、metrics 无 completeness 的历史批次，仅显示“已出表但完整性未验证”，**不得计入 COMPLETE**。
- `ALREADY_FINALIZED` 与 `recovering_published` 只复用 durable 原始判定：前者不得重算成 COMPLETE；后者发布前校验本次计数与 intent 一致，不一致即 BLOCKED。
- 持久化：metrics `completeness`（绑定 `frozen_snapshot_id`/`counts_snapshot_id`）、manifest schema v2 additive、BATCH_STATE 托管块 `integrity:`/`exception:`、daily_status/dashboard 分色；`FINALIZED` 后 completeness 不可变，旧 manifest v1 仍可读/复用。
- `CNNC_COMPLETE_INTEGRITY_MODE=enforce`（默认）；紧急回退可设 `observe`，但必须大声告警并在报告中标注，不得把 observe 结果当作已完成修复。
- force-finalize CLI/API 的 `--max-*` 默认全 0；缺价 >0 且无 `--missing-price-exception` 时 API 返回 409 `EXCEPTION_REQUIRED`，不允许旧 `--max-incomplete/--accept-unresolved-crawl` 放宽远端检查。
- Dashboard：COMPLETE 绿、CWX amber、BLOCKED 红、legacy 灰+attention；禁止 finalized 一律绿色。历史 2026-12-04/07/08/09 批次不改 DB/workbook，只按 metrics 重算显示为 legacy/CWX 语义。

## 20 点以后的人工 closeout

20:35 Safety Closeout 是当天最后一次自动 closeout。之后仍未 `FINALIZED` 时不再有任何自动 SaaS/招商局请求，
由运维按以下三步人工推进。

### 第一步：status

```powershell
E:\Python314\python.exe `
  "E:\.A中核运维\cnnc-ops-agent\scripts\incremental_price_audit.py" `
  status `
  --business-date 2026-08-18 `
  --runtime-root "E:\.A中核运维\cnnc-ops-agent\runtime\incremental_price_audit"
```

### 第二步：根据状态判断

- `state = FINALIZED`：停止，不做任何操作。之后即使误执行 closeout 也会 NOOP。
- `remote.running > 0` 或 `remote.pending > 0`：主要还在等招商局，可按需手动执行一次 closeout。
- `remote.manual > 0`、`remote.unknown > 0` 或 `crawl.manual > 0`：不要反复执行 closeout，
  先按下面"精确人工恢复"处理具体异常。

### 第三步：手动 closeout（一次性集中推进，不是提高调度频率）

```powershell
E:\Python314\python.exe `
  "E:\.A中核运维\cnnc-ops-agent\scripts\incremental_price_audit.py" `
  closeout `
  --business-date 2026-08-18 `
  --runtime-root "E:\.A中核运维\cnnc-ops-agent\runtime\incremental_price_audit" `
  --budget-seconds 1680 `
  --enable-remote-writes `
  --zhaoshang-backend legacy
```

说明：`--enable-remote-writes` 是生产写授权（不传则 shadow，只读对账不建招商局任务）；
`--budget-seconds 1680` 与 Scheduler closeout 预算一致（CLI 默认 720 秒，可按需调整）；
`--source-stability-seconds` / `--source-observation-interval-seconds` /
`--remote-sweep-interval-seconds` 已默认 600/300/600 秒，无需显式传；`--output` 可选，
默认输出 `runtime\incremental_price_audit\<业务日>\saas_audit_final_<YYYYMMDD>.xlsx`。

## 精确人工恢复

以下命令都会修改指定业务日的 durable SQLite，只能在确认没有运行中实例并获得当次明确授权后执行。
它们不注册、启动或停止 Scheduler，也不隐式执行 tick/finalize。

历史版本把已经耗尽 adapter 内部有限重试、但根因仍为 `TimeoutError` 的 MODEL 工作直接记为
`TERMINAL_FAILED` 时，可使用窄 requeue。命令要求当前业务日全部 terminal MODEL 的数量、durable
attempts 和安全错误摘要完全一致；任一行不匹配就整体拒绝。成功只把精确集合改为
`RETRYABLE_FAILED`，保留 attempts、elapsed 和 error evidence，不调用模型、不规划 crawl、不触发
remote lifecycle。下一次正常 tick 使用剩余的 durable attempt budget：

```powershell
python scripts\incremental_price_audit.py requeue-model-transient `
  --business-date 2026-08-14 `
  --expected-count 54 `
  --expected-attempts 1
```

`recover-model` 必须逐个提供 `TERMINAL_FAILED` 的 MODEL `stage_work` id。命令一次只调用模型批次，
没有 crawl planner、remote intent、submitter、harvester 或 finalizer，成功结果进入
`RECOVERED_PENDING_REVIEW`，不会成为后续 Scheduler 的 crawl 候选；命令 JSON 中的
`recovered_results` 用于人工检查，重复执行同一 id 会 fail closed：

```powershell
python scripts\incremental_price_audit.py recover-model `
  --business-date 2026-08-11 `
  --stage-work-id 42 `
  --stage-work-id 43
```

`attributes_binary_v1` 下，成功的 Detail 证据表明客户侧权威快照本轮缺席，且该行尚未建立 MODEL 工作时，按“模型跳过”处理。调度待办和最终收口不计这类缺失阶段，最终表保留原行，标记“客户侧无此单据，本轮无需处理”。普通 Detail 异常、缺属性和已存在的 MODEL 工作照常按原规则处理。

人工检查这些结果后，只有已明确授权它们在未来正常 tick 中进入 crawl/remote submit，才可使用
`release-model-recovery`。确认参数是必填安全栓；release 本身不调模型、不建任务、不 harvest，但已注册的
remote-write Scheduler 可在下一轮处理被释放为 `SUCCESS` 的结果：

```powershell
python scripts\incremental_price_audit.py release-model-recovery `
  --business-date 2026-08-11 `
  --stage-work-id 42 `
  --stage-work-id 43 `
  --allow-future-remote-submit
```

`recover-remote-harvest` 只接受一个 `MANUAL_REQUIRED` job 及其完整 durable remote identity。它要求
本地 input/result、immutable payload 和 CREATED/ENABLED/EXPORTED path evidence 完整，只调用
`harvest_existing` 做本地校验和回填；不会启动 legacy runner，不会 `/add`。

legacy 结果表必须同时提供执行编号、批次号和商城标识。恢复先按精确 remote task
建立 provenance：批次号必须等于 durable task name，商城标识必须等于 durable mall，
执行编号必须以该 task number 为前缀且在当前批次唯一。同一 execution 出现冲突价格、
execution 缺失或不属于该 task 都 fail closed；其他批次行先过滤。完成来源校验后，
导出的商品编码、SKU、URL 和价格都是 result payload，不再与 submitted 字段做 acceptance gate。
它们只用于在该 immutable remote payload 内定位 durable request group，不反查全局
`crawl_work`；无法唯一落到 durable group 才转 manual。

```powershell
python scripts\incremental_price_audit.py recover-remote-harvest `
  --business-date 2026-08-11 `
  --remote-job-id 5 `
  --remote-identity 'mall|task-id|task-number'
```

整份 legacy 结果表因少量缺行或旧的业务字段一致性校验而无法通过时，只能在
`post_attempted`、受控提优、精确 `EXPORTED` 事件、批次/商城/执行编号 provenance
全部通过后执行本地 Partial Exact Harvest：

```powershell
python scripts\incremental_price_audit.py recover-partial-exact-harvest `
  --business-date 2026-08-14 `
  --remote-job-id 5 `
  --remote-identity 'mall|task-id|task-number'
```

该命令不调用远端接口，不增加 `harvest_attempts`。已定位的 result row 写 `SUCCESS`（保留
`price=0`），remote request 确定缺失时，其全部 local consumers 写带
`EXPORTED_NO_MATCHING_ROW` 的 `NO_RESULT`。一个 planner dedupe group 可合法 fan-out 到多个绑定
`crawl_work`，各自保留 source/vCommodityId；未属于该 group 的相同 SKU 不得被带入。
execution 竞争、durable mapping 缺失/冲突或其他真实 provenance 歧义只把对应 crawl 留在 manual。存在任何
未解决 crawl 时 remote job 继续为 `MANUAL_REQUIRED`，不得据此放行 formal final。

## 人工复核表

冻结快照已完成 Detail/Model、但仍有少量 crawl/remote mandatory blocker 时，可以生成完整的人工复核表：

```powershell
python scripts\incremental_price_audit.py export-review `
  --business-date 2026-08-11 `
  --output-path runtime\incremental_price_audit\2026-08-11\saas_audit_review_20260811.xlsx
```

该命令只物化 frozen snapshot 的全部 occurrence，不调用远端接口，不执行 `/add`，也不改变
crawl/remote 状态。输出文件名不得含 `final`；命令不会设置 `finalized=true`、写 final manifest 或占用
formal output path。`NO_RESULT` 价格留空，真实零价保留为 0，未决项标记 `MANUAL_REVIEW` 且不猜价格。
正式 final 的 blocker 和幂等规则不因此放宽。

## 安全开关和当前限制

- Snapshot discovery 使用独立 180 秒总预算，以保留 adapter 现有单请求 60 秒、每页最多 3 次的有限重试；
  Detail、Model、harvest、planner 和 submit 的单次外部 callback 仍保持 60 秒。

- **CNNC 登录态限制（新门户，2026-12-07 起）**：AT `token` cookie 是 8 小时 TTL、无 refresh_token、
  账号级单会话；所有生产续期入口（`CNNC-CurlRefresh-1800`、tick 的 daily-curl-guard、DETAIL 401 后的
  `ensure_valid(allow_browser_refresh=False)`）都只验证不续期。到期只能由人工重新登录
  （Dashboard「重新登录」的 `--login-and-recover --persistent`，或日常 Chrome 的 token bridge 扩展导入），
  系统不会自动登录/打开浏览器。到期后 DETAIL 首个请求即 fail closed：tick `FAILED`、
  `error_type=CnncAuthError`、`detail_auth_unavailable` 计数 +1、状态 `WAITING_USER`，不产生成功响应、
  不把认证失败当无数据、不消耗 MODEL；**瞬时认证状态**（锁超时/refresh deadline/state 写失败等）同样
  立即停止 DETAIL sweep，但不再被持久化成“需要人工重登”（2026-12-13 修复）。登录态恢复后下一次 tick 自动续跑。

- `--shadow` 是默认模式：runtime 装配 SaaS/中核发现、Detail、模型，以及已记录任务的 legacy
  `wait-export-only` / 精确 unknown-submit 对账，但没有 crawl planner 或 submitter，不能创建招商局任务。
  它不是本地网络 dry-run：已有 remote job 满足上文时间、最终远端查询成功和 exact URL 原子 claim 门禁时，
  仍会执行固定 revision 的 8 站本地自动兜底并持久化结果；不得将生产业务日 shadow tick 当作零网络 canary。零本地请求验证只用 fake dependencies / sandbox / fixture。
- `--enable-remote-writes` 才接通受控 legacy `create-only`；旧名 `--enable-zhaoshang` 暂作兼容别名。
  它先把精确成员、模板和 immutable payload 持久化，
  再发起正式建任务。它是写能力，必须有明确授权；注册预览默认不携带该参数，生产注册必须显式加入。
  submit 后若本轮仍有预算，会复用同一个 `_harvest()` 检查一次本轮新任务；`drain-only` 不接通
  planner/submitter，只跨多个有限 batch 做 `wait-export-only` harvest。每批仍最多 6 个，并按
  `(harvest_attempts ASC, id ASC)` 公平选择。超时、进程中断或非确定结果先进入
`SUBMIT_UNKNOWN`，只按精确 task/mall 对账，绝不盲目重发 `/add`。
exact lookup 返回唯一、task/mall/可用的子任务数证据一致且远端已启用时，才允许接管已有任务；接管会以
原 `ADD_INTENT` 时间补写 durable `CREATED`/`ENABLED` equivalent evidence，再继续 priority/harvest。
零匹配保持 unknown，多匹配、身份冲突、未启用或证据写入失败均 fail closed。`remote_identity` 在同一 daily
run 内由部分唯一索引约束，不同业务日可以合法复用；旧库迁移前若发现 collision，初始化直接拒绝继续。
task name 使用业务日和 immutable 请求集生成同日稳定、跨日不同的 14 位标记，防止次日对账命中前日任务。
重启后的 harvest 只从已持久化的 payload、模板和路径重建同一 legacy job；任一证据不一致即转
`MANUAL_REQUIRED`，不尝试“猜测性恢复”。
- 单个 job/crawl 的 durable `RemoteIntentConflict` 只计入整数计数 `harvest_conflicts`
  （metrics/BATCH_STATE 可见；counters 必须保持整数，收尾会逐项 `int()`），**不中止整轮 tick**。
  开场 harvest 位于 discover 之前，若让该冲突终止整轮，当天将再也不会 discover、`snapshots=0`
  （2026-11-05 事故）；冲突 job 仍保持 pending，freeze/finalize 门禁与“阻塞清零才出表”完全不变。
- 同一 crawl 行在 `SUCCESS` 之后再收割到差异结果（批量 SQL 的价格/评论数等易变字段）时，
  保留首个权威证据，后到结果只计入 `late_remote_ignored`，不得让
  `successful crawl evidence is immutable` 中断整轮 sweep。
- runner 将 Python stdout/stderr 都通过单个共享 UTF-8 文件句柄记录到同一业务日日志；日志读取者
  不能在输出行之间抢占写句柄，stderr 本身也不会让 Windows PowerShell 5.1 提前终止，Scheduler
  成败只由 Python 的真实退出码决定。runner 使用 .NET `Process` 并发 drain 两个流，并把进程放入
  kill-on-close Windows Job Object；内部 deadline 小于注册的 ExecutionTimeLimit（默认 PT32M），
  超时返回 124 并终止 child/grandchild，外层 ExecutionTimeLimit 继续作为第二道外部保险。wrapper 被强制终止时，Job Object 关闭也会清理整个进程树。
- `--zhaoshang-backend legacy|batch` 选择新任务策略，默认 `legacy`。`legacy` 保持全量 legacy；`batch`
  仅对 SQL result allowlist 内商城使用公司 Skill 已证实的 `/batch/autoAddTask` 与
  `queryTaskProgress`，其余商城逐商城回退 legacy。batch 按商城和最多 100 条稳定分片；create 阶段不生成
  临时 Excel、不开每商城子进程，也不依赖 Cookie/cURL。它仍必须显式传 `--enable-remote-writes`。
  当前 Skill 没有 batch 结果 export/download HTTP 契约；runtime 改用已验证的只读 SQL 路径，按
  exact `executeNumber` 查询同商城 price/goods，并要求唯一 source_id/mall/SKU/URL/backend 对应唯一 linked
  `crawl_work`；相同 SKU/URL 的不同 SaaS 来源文档分别生成 executeNumber，不能结果扇出。后到的新 source
  不跟随或复制既有 batch job/result，只为仍 pending 的 source 重建精确分片；旧 durable payload仍按旧 identity
  恢复。progress、物化 probe、结果 SQL 共用同一个 callback 绝对 deadline，每次数据库阻塞操作前重算剩余
  timeout；deadline 前未开始的 job 退还 harvest claim，不消耗 retry budget 或清除旧诊断。`price>0` 必须有
  title；`price=0` 固定写 `PRICE_IS_ZERO + 已下架`；无效价格 fail closed。
  `task_status=02` 且 SQL 零行仍需 spider-log 等终态证据，不能直接 `NO_RESULT`。
- batch create 成功或 `SUBMIT_UNKNOWN` 经 exact `batchNumber` 找回后，job 先进入 durable
  `PRIORITY_PENDING`，不得直接 query progress。priority service 只在
  `central_control_sub` / `central_control_sub_zsz` allowlist 内按本 slice 持久化的 exact
  `executeNumber`（每片最多 100 条）查询；每次 SQL/commit 都重算同一个 callback deadline，
  0/N、partial N/M 和明确 transient DB 错误才有界重试，其他异常立即 fail-closed。
- 只有 exact set 在单一 schema 全部物化后才冻结真实 `task_id` 集；写事务内会对两个 schema
  再做 exact `exec_num FOR UPDATE` 重验，随后 UPDATE 只按这些 PK，且限定
  `is_valid='1' AND weight_type<>'-1'`，不按 `task_status` 过滤。事务内与 commit 后都回读
  exact identity；全部精确有效行都必须为 `-1`，已为 `-1` 视为幂等成功。竞态变成
  `02`（完成）或 `03`（失败）的行也须确认 `-1`，最终状态分别计入
  `already_completed` / `already_failed`，不代表跳过提优。若预查存在非 `-1` 行，
  `affected_rows` 必须等于这些精确主键的数量；少更新、零更新或越界均回滚并暂停，
  不能仅凭后续回读 `-1` 冒认本次更新成功。
  确认后才从 `PRIORITY_PENDING` 进入 `SUBMITTED` 并在后续 sweep 查询 progress。重启只从 SQLite
  immutable payload 恢复 backend 与 `execute_numbers`。CLI backend 只决定新任务的 planner/submitter；
  当前 18 个生产商城均可逐链接走 batch；`mymro / ofs` 只有在提交 URL 能按已证明的严格格式解析 product code 时才标记 `batch-url-v1`，否则该链接自动回退 `legacy-v1`。这两个商城以 exact executeNumber 加 submitted URL product code 作为请求身份，唯一 SQL result 允许后续 SKU/goods_no/result URL code 变化，多条 result 仍 fail closed。新建 `jslink.com`
  及其子域 URL 先规范为 `b2b.nbdeli.com` 并按 `nbdeli` 路由；vendor-only、空 URL、hostless URL
  一律保留 legacy，Batch adapter 只接受绝对 HTTP(S) URL。历史 frozen `jslink` policy 按原 mall/source/URL
  恢复，不改写旧 SQLite。已有 legacy 与 batch job 在同一 SQLite
  内按各自 durable payload 路由到对应 harvester，损坏 payload
  立即转人工。普通 tick 未启用 remote writes 时 batch priority 不 claim、不烧重试次数；显式
  `harvest-only / drain-only` 没有 submit surface，但可继续已有 durable job 必需的 priority confirm。
  已有 SUBMITTED/RUNNING batch 继续只读 SQL harvest，所有 lifecycle-only 路径都绝不重复 POST。
- `PRIORITY_PENDING` 独占 `priority_attempts/priority_elapsed_seconds`；`SUBMIT_UNKNOWN` 仍属于普通
  harvest 对账预算，`SUBMITTED/RUNNING/EXPORTED` 使用 `harvest_attempts/harvest_elapsed_seconds`。
  旧 SQLite 打开时原位补列且默认 0，不得要求清库。batch 的 `SUBMIT_UNKNOWN -> PRIORITY_PENDING`
  和 `PRIORITY_PENDING -> SUBMITTED` 都在一个 SQLite transaction 内同时推进 `remote_jobs` 与 linked
  `crawl_work`；identity 必须由 durable payload 与 JSON remote identity 联合验证 exact contract、
  logical key、payload hash、batch、mall 和无重复 executeNumber 集，任一漂移 fail closed。
- 增量 Tick 的模型请求基线是**每个工作项/每次 HTTP 只判断一对标题**（`_runtime_model_batch_size()` 恒返回 1，
  `TickConfig.model_batch_size = effective_model_config["batch_size"]` = 1）；模型并发先由启动时 resolver
  解析为 `TickConfig.model_max_concurrency = effective_model_config["effective_concurrency"]`，即
  `min(TITLE_MATCH_MODEL_MAX_CONCURRENCY（进程环境 > data/model.env > 默认 256）, Provider 配额, 256)`；
  Provider 配额同样可来自进程环境或 `data/model.env`，并成为该 Provider scope 的权威共享文档；
  随后 `run_incremental_tick` 在 MODEL 阶段前调用 `_config_for_policy`，二进制策略（生产
  `attributes_binary_v1`）把它改写为 `min(policy.max_concurrency（config/same_product_match.json 当前 256）,
  256, model_worker_limit 或 256)`。所以**实际模型阶段 bound 看批次策略 + Provider 配额 + 256**；
  2026-12-13 起 `model_config_effective.effective_concurrency` 已直接报告这个真实 bound，
  `tuning_concurrency` 才是策略覆盖前的 seed，二者不再需要人工比对。`effective_concurrency=1 / effective_batch_size=10`
  只出现在 `drain-only` / `harvest-only` lifecycle-only 分支（只收既有远端任务、从不调用模型），不是生产
  tick 的模型基线，更不是产品硬上限。adapter 的默认上限是 3 attempts / 300 秒，
  但 tick 传入单次 callback 的 external cap 默认 60 秒，故每个批次实际最多 3 次 HTTP，
  总 wall time 不超过 `min(60 秒, stage 剩余, tick 剩余)`。adapter 内部重试耗尽后，只有
  `TimeoutError`、429、5xx、connection reset/timeout 等 transport/infrastructure failure 会进入
  `RETRYABLE_FAILED` 并由下一 tick 使用第二次 durable claim；永久 4xx、业务校验和 parser/contract
  error 直接 terminal。两次 durable claims 或累计 300 秒后仍失败会转 terminal，不会无限重试；
  进程在 `CLAIMED` 后硬中断也共用同一个 durable ceiling。同一业务日的 retryable MODEL 即使已不在
  后续缩小的最新快照中，仍会从 durable backlog 精确领取；既有 SUCCESS 不会重新 claim，重试成功后
  才进入正常 planner，已有 crawl/remote intent 仍按 identity 幂等复用。
- POST 之前持久化 immutable intent；超时或进程中断进入 `SUBMIT_UNKNOWN`，后续只能精确对账，
  不自动重发 `/add`。harvest 到 attempts/elapsed 上限进入人工处理。
- RUNNING 任务有 fail-closed 的停滞自愈：tick 会对创建超过 30 分钟且已 harvest 两次以上的
  RUNNING 任务做只读 progress/export 探测并持久化证据（`remote_jobs.recovery_evidence_json`）。
  只有同时满足 harvest 达 8 次、运行超 90 分钟、连续 4 次以上 progress signature 完全静止跨
  60 分钟、且 export 持续返回 `count=0`「未检索到商品价格信息」，才认定为 stalled；旧库缺证据
  一律视为未证明 stalled，继续正常 harvest。认定 stalled 后（仅 `--enable-remote-writes` 的
  tick）对精确 remote identity 执行一次、且仅一次禁用→启用：phase 先持久化再写远端，任何写
  结果未知都先重新精确查询真实状态，绝不盲重发；15 分钟确认窗内未确认保持等待，超窗或身份
  冲突 fail-closed 转 `MANUAL_REQUIRED`。重启确认后任务回归 RUNNING 交回正常 harvest；重启
  30 分钟后若两次以上探测仍静止且无价格，本地进入终态 `RECOVERY_EXHAUSTED`（不伪造远端
  COMPLETED），linked crawl 以 `REMOTE_STALL_RECOVERY_EXHAUSTED` 证据收口为 `NO_RESULT`
  （价格留空），ordinary final 视为可接受终态收敛，`SUBMIT_UNKNOWN`/`MANUAL_REQUIRED`/
  普通 RUNNING 的 blocker 语义不变。该状态在 `status` 的 `remote.recovery_exhausted` 计数。
- SQLite 始终是状态权威。每次命令另外在该业务日的
  `batch_state_snapshots/BATCH_STATE_<time_ns>_<pid>_<n>.md` 写一份不可变的人类可读状态快照；
  `BATCH_STATE.md` 继续保留给既有招商局事件证据和旧读取方，并做 best-effort 兼容刷新。Windows
  上若外部只读工具长期占用固定文件、导致 `os.replace` 返回 `PermissionError/WinError 5`，
  新快照仍可用且不得把已写入 SQLite/remote checkpoint 的命令反转成失败；查看当前 managed 状态时
  优先读最新快照，核对 ADD/启用/提优等历史证据仍读固定 `BATCH_STATE.md`。重叠实例正常返回 0，
  可恢复 pending/defer 返回 0，`FAILED`、人工项或正式产物阻塞返回非零。
- 不要在此调度中加入审批、驳回、通过、保存、提交、推送、任何 SQL，或内建固定 8 站策略之外的本地 crawler 入口；自动本地兜底只能遵守上文 exact URL、最终远端查询成功、原子 claim 和 fail-closed 门禁。

## 每日核对

```powershell
python scripts\incremental_price_audit.py status --business-date 2026-08-11
python scripts\incremental_price_audit.py doctor --business-date 2026-08-11
python -m pytest tests\test_incremental_audit_runtime.py tests\test_incremental_price_audit.py `
  tests\test_incremental_price_audit_finalize.py tests\test_incremental_audit_materializer.py -q
```

关注 `latest_snapshot`、`counts`、`detail`、`model`、`crawl`、`remote`、`final` 和 `next_actions`。
遇到
`SUBMIT_UNKNOWN`、`MANUAL_REQUIRED`、terminal stage、快照不完整、manifest conflict 或认证限制时
暂停并记录；不得靠新 task name、删除 state 或重发写请求“恢复”。

## 客户参考链接预爬扫描器(Issue #9)

- 每 1 分钟一次的旁路 sidecar(`scripts\customer_prewarm_scan.py`,Phase A-D 有界单轮,预算默认 50 秒);
  重入由 `<runtime_root>\customer_prewarm.lock` 非阻塞防重叠,冲突即打印 `SKIPPED_ALREADY_RUNNING` 退出 0。
- 状态落在独立跨日库 `runtime\incremental_price_audit\customer_prewarm.sqlite3`;共享缓存为
  `runtime\incremental_price_audit\shared_crawl_cache.sqlite3`。STEP1 tick 通过 `prewarm_intake` 旁路入队,
  任何异常只计数,绝不改变 tick 结果、trace、审批或收口。
- 预爬认证暂停分为两类（AUTH-09，2026-12-14 第三轮；分类唯一权威在
  `scripts\cnnc_auth_core.py` 的 `classify_auth_status`，Provider/Dashboard/Closeout/Prewarm 共用）：
  - **需要人工登录**：认证状态为 `SSO_LOGIN_REQUIRED` / `AT_VERIFY_FAILED` / `OC_EXCHANGE_FAILED` /
    `OC_NOT_CAPTURED` / `WAF_CHALLENGE_FAILED` / `LOGIN_RECOVERY_FAILED`，或 detail/customer recovery
    真实返回 401 / `rspCode=3333` 时，武装持久暂停闩锁
    `runtime\incremental_price_audit\customer_prewarm_auth_pause.json`（含 `.armed` 墓碑）并阻断本轮；
    暂停按事件时间/凭证版本/业务日 fenced，旧事件或同瞬刻 `Z`/`+00:00` 不得重新暂停；事件时间
    缺失/损坏时使用当前 UTC 安全回退并 fail-closed（绝不因时间戳或暂停文件异常放行），暂停创建
    失败也阻断当前 pass，下一 Tick 重新尝试。
  - **瞬时认证故障**：`AUTH_RETRY_FAILED` / `AUTH_REFRESH_DEADLINE_EXCEEDED` / `BROWSER_START_FAILED` /
    `BROWSER_CONNECT_FAILED` / `CREDENTIAL_PUBLISH_FAILED` / `CURL_SYNC_FAILED` /
    `CNNC_WAF_CONTEXT_STALE` / `CNNC_AUTH_REFRESH_IN_PROGRESS` 只通过进程内 `defer()` 停止当前 Tick 的
    远程查询，**绝不**武装 durable 暂停；后续 Tick 会重新读取认证状态，恢复后自动继续扫描，无需人工
    `resume()`。认证 provider 的 harvest deadline 也不再直接写 durable 暂停。
  - 认证状态文件缺失、不可读或内容损坏：只阻断当前 Tick（不写 pause 文件/不覆盖原 state），下一次 Tick
    重新读取；修复或初始化后自动继续。预爬自身始终不自动刷新认证、不从旧 cURL 初始化认证状态，也不打开浏览器；
    本地 intake 和缓存刷新继续。`get_access_token(allow_bootstrap=False)` 只表示本次调用禁止 bootstrap，
    不构成人工登录结论；只有持久化状态确认人工登录时才创建 durable 暂停。
- 人工登录失效的持久暂停不会因为 `last_status` 字段被直接改写而自动解除；删除 pause JSON 也不会静默解除（墓碑 fail-closed）。
  暂停闩锁按业务日失效（新业务日不再单凭旧日暂停阻断），但**旧业务日的暂停必须允许被当日新的认证失败重新武装**：
  2026-12-13 前 `pause()` 对已暂停的旧闩锁直接返回 False，导致跨日后既不受旧暂停保护、又无法重新暂停，
  预爬会用失效凭证每轮继续请求 CNNC；该 fail-open 已修复，当前日失败会覆盖旧日闩锁。
  Token 发布/验证成功入口（Dashboard 人工重新登录、人工 cURL 刷新、preflight 从合法 cURL 或新门户
  bootstrap、provider refresh、publish_manual_token 成功发布新 Token）会清除已有人工登录暂停标记；
  下一次自然扫描恢复网络查询。失败或仅 `last_status` 字段变化不清除。不修改中核认证状态文件，也不清理已有浏览器 Profile。
- dry-run 一行用法:`python scripts\customer_prewarm_scan.py --dry-run`(prewarm 状态与缓存写入全部落在
  `--sandbox-root`,默认 `<runtime_root>\prewarm_dry_run`)。dry-run 会先把生产共享缓存以只读快照
  (SQLite `mode=ro` + backup API,零写入生产)复制进 sandbox,当日 daily internet 成功行真实写入 sandbox
  缓存,因此命中/MISS 分布接近部署后真实状态;`--cache-path` 在 dry-run 下指只读快照的**来源**缓存。
- 历史 daily-internet 回填:`--backfill-history N`(N≤90,只读过去 N 天 state 库,幂等可续跑);
  legacy 招商局导出结果的历史导入归 Issue #10 契约,本票不实现。
- 注册脚本 `scripts\register_customer_prewarm_scan_tasks.ps1` 默认只预览;必须显式 `-Apply` 且经用户授权后
  才能注册(1 分钟重复、IgnoreNew、Hidden、Limited)。Issue #9 本身不注册任何计划任务。

### 客户预爬派发生命周期

独立本地 runner `scripts/customer_prewarm_local.py` 先按 lookup URL 查 SharedCrawlCache，仅完整的已确认 SKU、非空标题和有效正价才能吸收为 `CACHE_HIT`；jslink 等原始 URL 与 lookup URL 不同的候选也遵守此规则。`ROUTING_BLOCKED` 仅在能力注册表确认该 host 有预爬脚本时接管；已绑定远端的候选仅在 exact URL 终态无有效结果，或 `SUBMIT_UNKNOWN` 达 4 次确定性缺席且新一轮只读 exact reconcile 仍为 `NOT_FOUND` 时接管。legacy 与 Batch 各用原有的 immutable job 重建及只读对账接口；诊断、不完整证据和身份冲突均 fail-closed。生产派发阶段对这些可本地接管的已死任务不再重排远端。crawler `SUCCESS` 仍须 exact URL/host 合法、价格有限且 `>0`、真实 SKU 与标题非空，并通过 SharedCrawlCache placeholder 校验；缺字段或伪 SKU 不写成功缓存，也不翻转候选。完整证据写入 `CONFIRMED` SKU、标题、价格与固定 crawler provenance；未采评论数保持空值。共用 XLSX 解析器只是增加 SKU/标题字段，不改变 STEP1 的 `PRICE_IS_ZERO` 业务语义。无生产可用脚本记 `SCRIPT_MISSING`；403/429/验证码/登录/WAF 风控停止本轮，不能自动绕过或高频重试。

单链接生产 canary 必须先以 `--candidate-id N --plan-only` 取得只读计划与 `canary_plan_sha256`。执行时同时传入 `--candidate-id`、`--expected-mall`、`--expected-url`、`--expected-current-result-id`、`--expected-plan-sha256` 和 `--max-jobs 1`；缺任一执行锚点、计划漂移或目标候选身份变化均在业务写前拒绝。Scoped pass 不遍历其他候选，也不做全局 stale-claim 恢复；完整远端缓存抢先出现时不启动 crawler。计划哈希只含稳定候选/当前缓存证据、固定 crawler revision 和功能 commit SHA，不含时间或临时目录。此入口仅供经单独授权的单条 canary，不能替代计划任务注册审批。

本地调度 wrapper `scripts/run_customer_prewarm_local_scheduled.ps1` 顺序执行既有 Staples durable runner 和上述本地 runner，前者释放后后者才启动，均持有同一跨进程 crawler 锁；`scripts/register_customer_prewarm_local_task.ps1` 默认及 `-Preview` 均为零 Scheduler 写入的只读预览，只有单独批准的 `-Apply` 才会修改 Windows Task。正式注册通过 `ShouldProcess` 后、写入 Task 前，以当时的本地时刻加 10 秒计算首个启动边界；只注册一个 Daily trigger，每 5 分钟重复 23 小时 59 分钟，覆盖跨午夜的启动机会，不再把当日首轮延到次日固定时刻。`MultipleInstances=IgnoreNew`、`ExecutionTimeLimit=PT5M` 不变；无待办即退出，不放宽夜间风控。固定 crawler 为 `E:\.A中核运维\cnnc-mall-crawler-releases\multisite-prod-20260930`，严格绑定 revision `46d41a3ef8a2e7821cede5a61053c7e704004c8c`；从既有新版只移植 comix/OCR、tima，同时保留生产锁、风控、CLI 与 zdet 契约，不直接运行可变源码目录，不新增苏宁/淘宝。zdet 与 STEP1 继续共用固定生产 Python `E:\PythonEnvs\cnnc-mall-crawler-prod-9e4c1c\Scripts\python.exe`，无依赖安装或环境修改；仅当该固定环境或脚本确实缺失时记 `SCRIPT_MISSING`。源码绑定不代表已部署；真实预爬结果须另行回读。

首个边界只是计划启动机会，不保证当轮数据已采完；实际启动与完成仍受交互用户登录、`IgnoreNew`、共享 crawler 锁、远端精确对账及有界预算约束。`LOCK_BUSY` 不抢锁、不消耗尝试次数，留待下一个 5 分钟机会。仅完整可信结果写入共享缓存后，另行授权的第三步才能只读复用；本地预爬调度不自动执行 STEP3、导入或推送，也不改变 STEP1 状态与收口规则。

Staples 路由与原子 claim、generic 非 canary 选择均优先当前上海业务日的 `prewarm_daily_observations` 候选，同桶维持 FIFO，余量才处理历史；历史 URL 当日重观测也属于当日桶，不使用首次发现日替代。Staples CLI 的 `--business-date` 同时传给路由和 claim；时间、次数、租约与远端安全门不变，排序不使 `SUBMIT_UNKNOWN` 提前获得执行资格。

客户 Staples 预爬复用 `scripts/staples_verified_crawler.py` 与固定源快照 `E:\CodexData\package-cache\crawler-releases\staples-base-8687c322`，固定 manifest SHA-256 校验全部源文件后才能导入；不运行可变源码，不复制登录态。一次正常导航通过原风控门后，才从主详情 `#gdshow > .main` 内真实商品编码行采 SKU，并保留实际返回 URL、取证来源与 revision，原 URL `uid` 独立保留且不升级为 `CONFIRMED`。缺主标题、缺 SKU、模板占位、跳转或冲突均拒绝；历史残缺缓存、待同步证据及新结果都不能变成 `CACHE_HIT/SUCCESS`。只有完整 `CONFIRMED` SKU、标题和有限正价经过写后复检，才计成功并供 STEP3 复用。混合缺字段批次只复用完整成功行；首次 403/405/429、验证码或登录限制立即停止当次批次，整批转 `FAILED` 待人工、不自动重访，风险前成功的原始档保留但本轮不自动入缓存；这不是永久 host 禁用。此适配仅客户预爬启用，不改变既有 STEP3 人工脚本兜底入口。

本地 job 的 `claim_at` 与 `next_retry_at` 是增量迁移列；旧 `CLAIMED` 的 `claim_at` 从原 `updated_at` 补齐。每轮仅回收超过 150 秒 lease 的外轮 claim，崩溃尝试计入最多 3 次；未到 lease 不回收，耗尽置 `FAILED` 且不伪造成功。`NETWORK`/`TIMEOUT`/`TEMPORARY` 错误进入 `RETRY_WAIT`，按 60、120 秒退避，第三次仍失败才终止；`LOCK_BUSY` 与执行前远端/缓存竞态退还本次尝试，403/429/验证码/登录/WAF 为 `RISK_STOP`、不自动重试。计划任务每轮最多取 5 条同类执行器的安全 claim，claim 后重查 cache 与 exact remote 证据，再一次批量启动 crawler；默认整轮 110 秒、child 最长 95 秒并留 10 秒结算，预算不足即不启动或退还 claim。Staples 普通失败记日志并继续 generic，最终返回非零；只有日志写入失败这类全局安全故障停止后续 child。

generic 分为待采收集/执行和未 claim 维护两个阶段，继续按当天优先、同桶 ID 顺序选择。首次 claim 前，完整 cache hit 的同步及缺脚本写盘只排入本轮维护队列，不先消耗采集预算；候选入口及 lookup 后保留原 60 秒执行、10 秒结算余量，ready 后再加原 20 秒选择/预检余量，窗口不足便结束收集，因此全缓存队列也不会无期限遍历。不同执行器/未注册能力在 ready 后先于 lookup 跳过，遇同类缓存维护或能力失效即结束收集，max-jobs 达上限也直接执行。收集及已持有 claim 的执行/结算完成后（无待采时也适用），仅在原 deadline 内处理维护队列；每项只读重检前后、逐文档引用读取前后及 attach 前均检查是否剩余至少 10 秒，不足即停止维护。重新核对 candidate 身份、当前完整 cache 和 capability，旧 hit 失效、身份漂移或能力已恢复则跳过，不回写陈旧证据，也不重置 RISK_STOP/FAILED/CLAIMED job。维护跳过同 document/mall/original URL/current identity 已存在的引用，保留其首次 source；冲突仍走原 attach 校验。完整 cache 已采用而引用尚未全部同步时，后轮可跳过已完成引用继续尝试余项；维护是 best-effort，不保证持续慢 IO 下所有候选都能完成。canary 不参与这个维护队列；已 claim 的缓存抢先胜出、两次 exact 远端预检及结算同步均不延后。没有新增计划任务、预算、并发或尝试次数；余量不是同步 SQLite/OS 操作的硬超时，真实 IO 卡顿仍可能超过单项预计成本，不能伪造采集成功。

- 预爬 CLI 与计划任务 wrapper 都支持 `--zhaoshang-backend legacy|batch` / `-ZhaoshangBackend legacy|batch`，默认仍为 `legacy`；本轮只增加参数能力，不修改现有 Windows Task。选择 `batch` 时，新请求逐 URL 复用价格审计的 `ALLOWED_MALLS` 与 `is_batch_submitted_url_supported` 门禁，合格链接标记 `batch-url-v1`，其余自动保留 `legacy-v1`；同一商城按 backend 分组，Batch 每片最多 100 条。`--plan-only` 只计算这一选择，不构造 adapter/facade、不触发 HTTP/SQL/state 写入。
- 新 Batch 预爬 job 的 immutable payload 显式保存 `purpose=customer-prewarm`、requests/source_ids/execute_numbers/batch_number/task_name。恢复、当日 harvest、跨日 continuation 和 redispatch 都只按该 durable payload 选择 backend；Scheduler 当日参数不能改写或重新解释历史 legacy/Batch job。Dashboard 手工重爬的新请求固定使用 Batch 优先 policy（URL 门禁不通过仍自动 legacy），复用已有 remote job 时继续其原 backend且不重复 POST。手工跨日 Batch reconcile 在远端调用前重检 exact candidate/link，并以同一 link fence 覆盖历史库 commit；确定性 `NOT_FOUND` 与调度生命周期共用 durable `recovery_attempts` 门槛，诊断性缺证不消耗该门槛。
- 客户预爬复用普通 STEP1 `price-audit` Batch 时,按 immutable Batch contract 分派,不得进入 legacy 的 `batch_state`/三段身份重建,也不得将其冒充 `customer-prewarm` 以放宽 purpose 门禁。同日及跨日只读校验 owning date、payload/hash、商城/任务名、exact Batch 身份与该 job 的完整 `priority_status=CONFIRMED` 回读证据;已有确认只作证据复用,正常模式计入 `priority_evidence_reused`,不称为本次提优或增加 `priority_boosted`/本次更新数,canary 原键集不变。缺证据或仍 `PRIORITY_PENDING` 保持未确认并交原 STEP1 生命周期,不新增 dispatcher 远端写。异常进入未确认计数,不得以计数为 0 推断全部已提优;历史库/候选关联与未知提交保护不变。
- `customer-prewarm` 的结果身份是 exact executeNumber + immutable submitted URL：零行沿用未可见/终态无结果语义，唯一行归属于该请求，多行必须 `IDENTITY_CONFLICT`。请求中的 `zhpq-*` 只作 durable provenance，不与 SQL 真实 SKU 比较，也不得写成 confirmed SKU；唯一结果的真实 `page_sku_id`、`page_goods_no`、`returned_url` 与价格/title/comment 证据写入 crawl result，再由共享同步器生成 `CONFIRMED` cache 行。普通 PriceAudit 的 SKU/URL 身份规则不变。
- `scripts\customer_prewarm_dispatch.py` 的正常 live pass 从 `--budget-seconds` 中预留最多 24 秒（且不超过 60%）给后续生命周期；当天 dispatch lock/lease 完全释放后，才依次运行跨日 identity/priority、跨日 historical harvest/cache sync、当天 harvest。**预留窗口从 dispatch 实际返回时重新起算**，而不是继续使用进程启动时的绝对 deadline；因此某个临近 dispatch 截止点的远端调用即使拖长，也不能把跨日 reconcile/harvest 的保底时间吃成 0。若当天 STEP1 日锁导致 dispatch 返回 `LOCK_BUSY`，本轮仍运行两个历史阶段（它们只申请各自 owning-day lock），但明确不尝试当天 harvest；若是 `SKIPPED_ALREADY_RUNNING`，说明已有另一 dispatch 实例，整轮 lifecycle 继续跳过，防止双实例。正常无超时时，dispatch 预算 + lifecycle reserve 仍等于原 `--budget-seconds`；只有 dispatch 单次调用自身越过其 deadline 时，超出的部分会占用 Scheduler 的 hard-timeout grace。预留至少 20 秒时跨日 reconcile 最多分 10 秒，余量由历史和当天 harvest 平分；小预算按预留时间动态划分。严禁持有当天锁时申请历史日锁，也不得在 reconcile 的历史锁内嵌套调用 harvest 原语。
- A3 重排在远端 POST claim 前先于全局预爬库原子记录 candidate→新 daily intent marker；marker 写入失败绝不 POST。预算不足或 max-jobs 限额在 marker 前判断；明确 `NOT_ATTEMPTED` 后清除 marker。若 Batch POST 已可能发生而进程中断、candidate 尚未完成新 job 绑定，次日只在 marker、exact job、exact URL、`purpose=customer-prewarm` 与 `post_attempted=1` 全部吻合时重新绑定，并由所属日锁内的 `SUBMIT_UNKNOWN` reconcile 继续；不重复 POST。legacy 或证据不全仍保留人工核对，不能猜成 `NOT_FOUND`。同日未发送 intent 复用原有 daily job；若原组员已命中缓存，只有在 `post_attempted=0`、无远端身份且所有原始预爬 crawl 行仍为未提交状态并与 immutable payload 精确一致时，才在单个事务中退役旧 intent、解绑原 crawl 行，将退出组员的 crawl 标为 `SUPERSEDED`（不残留 `PENDING` 阻塞 STEP1），并为剩余候选重排。任何证据不符转人工，不发送旧大组。已发送 intent 只按精确 crawl/payload 证据重新绑定，不另建任务。
- discovery 只从 `customer_prewarm.sqlite3` 中仍为 `REMOTE_DISPATCHED`/`REMOTE_REUSED`
  的 durable candidate 出发，并按 `(owning_day, remote_job_id)` 去重。执行前在历史 DB 锁内再次验证：
  job 仍为无 identity 且未到 dead threshold 的 `SUBMIT_UNKNOWN`，或带 exact identity 的
  `PRIORITY_PENDING`，且至少一条 crawl 的 `sku_id LIKE 'zhpq-%'`；普通 STEP1 job fail-closed 跳过。历史 harvest 另以同一最新 linkage 筛选所属日 `SUBMITTED`/`RUNNING`/`EXPORTED`，并对已有 SUCCESS 的 terminal job 重试 cache sync；严格命中 nonretryable `PriorityScopeSafetyError` collapsed MANUAL family 的 job 即使尚无 SUCCESS crawl，也进入同一 exact live-proof + existing-harvest 恢复链。历史 DB 缺失不创建。
- 每个历史 job 使用所属日期自己的 `state.sqlite3`、`ProcessLock` 和 durable lease。
  `LOCK_BUSY` 或历史 DB 缺失只计 deferred，零远程调用、零 attempt 变化；每轮最多 4 job，
  durable fairness cursor 从上一轮最后 attempt 后继续，持续 pending 的前四项不会饿死后续 job；单 job 最多 30 秒，
  跨日阶段使用 dispatch 返回后的独立 reserve deadline；因此 dispatch 超时拖长只会消耗 Scheduler grace，不会把跨日阶段饿死。
- `FOUND` 只恢复历史 DB identity 并沿用既有 priority confirm；若当轮未证明 `weight_type=-1`，job 保持
  `PRIORITY_PENDING`，下一轮只重试 priority confirm，不重复 reconcile、submit 或 create。priority 结果写回前再次验证
  candidate linkage；priority 远程写前还须在 lease 更新后最后检查 linkage。最终 linkage 验证通过 `customer_prewarm.sqlite3` 的短 `BEGIN IMMEDIATE` fence
  一直覆盖到历史 DB commit，失配则丢弃结果；job 与 crawl_work 的 `SUBMITTED` 推进为同一事务。
- priority 更新期间 `task_status` 发生变化只记录为远端执行进度，不再作为 scope safety 失败条件；exact task id 集、
  `is_valid` 和提交后 `weight_type=-1` 回读仍是硬门。只有 durable nonretryable
  `PriorityScopeSafetyError`、exact customer-prewarm producer/link/payload identity、live terminal 六计数严格证明
  `total=finished=request count` 且其余计数全为 0 时，生命周期才可对原任务直接 harvest；该恢复路径不 `/add`、不提优、
  不 disable/enable。任一证据缺失、冲突或失败继续保留 `MANUAL_REQUIRED`，但临时 probe 失败下轮仍可重试；同日正常 `SUBMITTED`/`RUNNING`/`EXPORTED` 队列保留每轮 3 个 slot，并用独立 durable cursor 轮转，MANUAL 恢复使用独立每轮 1 个 slot、durable cursor 和预留时间片，既不抢占正常 harvest，也不会因正常 remote call 耗尽 deadline 而永久饥饿。跨日恢复复用完全相同的 proof primitive 和 harvest core。
  只有无诊断的确切 `NOT_FOUND` 消耗 recovery attempt；诊断为不确定的 NOT_FOUND 保留待重试。`MANUAL`/不完整 FOUND 原子记为带 provenance blocker 的 `MANUAL_REQUIRED`，不进入 A3；无 identity 且已 POST 或已有 harvest attempt 的 MANUAL_REQUIRED 也不得自动重建，但仍进入最终失败链接投影。A3 必须先确认 candidate 当前 job id 与最新 producer linkage 完全一致、owning day 是不晚于本轮的规范日期，避免跨日同号误判；重绑时 candidate 与 linkage 同事务提交，POST 前与客户扫描互斥且再次确认候选未变；POST 后绑定失败只按同一 durable intent 的既有远端身份重接，不重发。确切 NOT_FOUND 到 4 次后仍只由既有 A3 创建。历史 harvest 每轮最多 3 job、单 job 90 秒、独立 durable cursor；复用既有 ProcessLock+lease 原语，SUCCESS 按 exact job 镜像 shared cache，所有 scanner/backfill/harvest 通过同一 prewarm-store 同步锁串行，避免同一事件重复写缓存；下轮 candidate 吸收 CACHE_HIT。MANUAL 和确定性缓存同步失败都显式报阻断。`--plan-only` 用 `mode=ro` 统计两个跨日阶段，保持四库零写、零锁、零 adapter 和零远程 I/O。
- 新产生的 `SUBMIT_UNKNOWN` 在持久化和 phase summary 中保留经脱敏的 submit diagnostic；无新事实的 generic
  harvest 不清空原诊断，FOUND 后才按既有状态迁移清除。每次 exact reconcile 将最近状态、脱敏原因、时间和
  recovery attempts 原子写入 recovery evidence；不确定结果不消耗 attempt，确切无诊断 `NOT_FOUND` 才计数。
  Dashboard drawer 展示错误阶段、分类、具体原因、更新时间、实时远端进度、自动对账次数/最近结果和下一步；
  历史诊断确已丢失时明确显示“原始提交诊断不可恢复”，不得猜测。投影层对 Token/Cookie/Authorization/API Key、
  密码、任意 token/secret/API-key/Authorization 后缀字段（含 camel/snake/hyphen 与常见前缀）、JWT、多值 Cookie/Set-Cookie、非 Bearer Authorization、Windows（含空格或无扩展名）与 `/home`、`/tmp` 绝对路径做脱敏；`SUBMIT_UNKNOWN` 在 durable 写边界即脱敏，不向 SQLite 或浏览器新增原始 secret/path。collapsed MANUAL 只有行内通用诊断而无可供看板验证的 durable priority reason 时，显示“提优确认 / 优先级未确认”，不得猜成 `PriorityScopeSafetyError`。

## 启用与回滚门槛

按顺序推进，不跨级：

1. `doctor` 全部 required check 通过，确认 status 无旧的 unknown/manual。
2. 完整工作日只跑 shadow，核对请求量、缓存命中、backlog 和 18:00 的 final pending。
3. 在明确授权下手工跑一次有限 tick；确认 POST intent、提交后退出和后续 harvest。
4. 手工重复执行 finalize，确认 freeze 与正式 Excel 幂等。
5. 先预览注册脚本；未完成生产 canary 前只允许注册 shadow。
6. 生产 canary 已确认远端 identity、priority 和导出契约后，再经确认使用
   `-EnableRemoteWrites -Apply` 注册正式任务。

回滚只禁用增量 Scheduler，不删除 SQLite、Excel、日志或其他历史：

```powershell
powershell -NoProfile -File scripts\unregister_incremental_price_audit_tasks.ps1
powershell -NoProfile -File scripts\unregister_incremental_price_audit_tasks.ps1 -Apply
```

随后按 `STEP_1_PRICE_AUDIT.md` 运行 legacy 全量流程。未完成的增量远端任务仍保留 durable identity；
恢复增量前先 `status` / `doctor` 并完成精确对账，不能因回滚而盲目创建新任务。
本轮发布的备份、严格版本一致性预检、代码-only 回滚与隔离演练见 [RELEASE_ROLLBACK.md](RELEASE_ROLLBACK.md)。

## 2026-12-18 增量爬虫同 tick 提交（生产默认；替代 2026-12-17 跨 tick 聚合）

- 生产 `run_runtime_command` 仍以 `crawl_submit_aggregation_enabled=True` 组合聚合能力；`TickConfig.crawl_submit_same_tick_only=True`（默认）表示**同 tick 提交**：每个 submit pass 立即把**当前全部就绪**（当前快照 + 全 run 未绑定 `PENDING/RETRYABLE_FAILED`）的 crawl 成员交给既有 planner 按 `(mall_key, mall_source_id, mall_name)` 分组、按 ≤100 切片并在**同一 tick 内**提交，不再为了凑满 100、低流量空闲或等待 max_wait 而跨 tick 保留。1000 行低流量与 10000 行高流量走同一规则，不再依赖 `low_flow_threshold=200` 区分。
- 历史遗留 pending（旧版本 `pending_since` 已过、旧 `max_wait` 尚未到、`pending_since` 为 NULL 或来自旧聚合/budget 中断）在部署后的第一个 submit pass 立即放行，flush reason 记为 `historical_pending` / `age_unknown`；正常同 tick 放行记为 `same_tick`。旧跨 tick 策略仍可由调用方显式 `crawl_submit_same_tick_only=False` 启用（此时 `target/max_wait/cutoff_lead/low_flow` 才生效），仅用于容量实验/对照，不是生产默认。
- **唯一允许的延迟是 tick 预算不足**：`_submit` 在入口/物化/放行任何阶段发现 `budget.can_start_heavy()` 为假时，把未提交成员留为 durable pending 并显式累计 `crawl_submit_deferred_budget_members` / `_passes` / `_intents`、`crawl_submit_defer_reason_budget_insufficient` 与 `crawl_submit_budget_stop_{before_planning,during_materialize,before_dispatch,during_dispatch}`（tick 在 `_submit` 之外因 `runtime_budget_seconds=0` 或 opening harvest 耗尽预算而提前返回时，只要存在 submit capability 也调用同一记录，不会把预算跳过显示为真实 0）；下一个预算充足的 tick 立即以 `historical_pending` 放行，不重复建单、不丢行。不存在预算充足时的“策略等待”；`crawl_submit_deferred_members`（旧策略等待计数）在该模式下为 0。
- 可观测（latest tick 值，随 `update_daily_metrics` 写入 `daily_runs.metrics_json`）：`crawl_submit_flush_reason_<reason>`、`crawl_submit_historical_members`、`crawl_submit_wait_{rows,sum_ms,max_ms}`（`pending_since`→放行判定，覆盖规划/预算延迟）、`crawl_submit_active_aggregation_wait_{rows,sum_ms,max_ms}`（仅旧跨 tick 策略非 0；同 tick 为真实 0）、`crawl_submit_oldest_pending_age_seconds`、`crawl_submit_orphan_pending` / `crawl_submit_orphan_source_row_{missing,synthesized}`。逐行分布可用 `crawl_work.pending_since` → `remote_jobs.created_at` 派生（真实墙钟）。
- 恢复/边界不变：每个 tick 照常 `ensure_crawl_work`（保存 `pending_since`、`source_row_json`；claim 同事务续租），放行前扫描**全部**未绑定 pending，而不只是当前快照计划；行消失或改链后的旧 pending 用 durable `source_row_json`/当前快照匹配/durable 列（旧 `legacy-v1`/`batch-url-v1`）恢复并立即放行，缺源快照的旧孤儿不再直接抛错阻断 tick，而是计数 `crawl_submit_orphan_source_row_*` 后重建；真正无法恢复的身份仍 fail-closed。同商城仍由既有 planner/adapter 切片 ≤100，绝不跨商城合并；`SUBMIT_UNKNOWN`、Priority、claim/recovery、DETAIL 频率/锁、模型 256、远端只读 ≤3 路等保护均不变。回归：`tests/test_crawl_same_tick_submit_20261218.py` 与 `tests/test_crawl_submit_aggregation.py`（后者固定 `crawl_submit_same_tick_only=False` 覆盖可选跨 tick 能力）。

## 2026-12-21 二次独立复审整改（价格阻塞、范围归因、监控生命周期）

- **范围归因**：`final.blocker_attribution` 由冻结必爬行业务行及其 `crawl_work.remote_job_id` 直接建立（jobs 含 `in_scope/affected_rows/blocked_rows/blocking_buckets/role`，manual 汇总含 `blocker_units/remote_job_count/affected_rows/pending_rows_blocked`）。`MANUAL_REQUIRED` 挂在未终态采集行上时，该行主桶是 `crawl_pending`（不是正常等待，更不是 `excluded_out_of_scope`），任务作为 `overlap_row` 显示且只去重一次；`final.pending` 不增加。缺少关联身份/旧状态没有逐任务归因时显示 `run_level_unattributed`/未知，不能按数量相等推断范围外。Dashboard 人工分组读取该权威合同；`scoped_manual_total` 计采集终态行 + 仅远端人工任务 + 与行阻塞重叠的人工任务补计（同一任务只一次），另显式给出人工任务数、影响业务行数、被阻塞 pending 行数、`final.pending`。
- **正式收口与回收共用谓词**：所有调用 `remote_job_is_closed_by_linked_success`/旧名包装器均传实际 `remote_job` 和状态；`_backlog` 增列 `remote_intent/remote_invalid` 并使用 `finalize_remote_job_outcome`，drain/harvest/tick 对未提交 intent 仍归入既有的 `WAITING_REMOTE`（不返回 `DRAINED`，内部积压明确区分 `remote_intent`），对 invalid 给人工，不再返回完成态后仍被收口拦截。`RUNNING/SUBMITTED/EXPORTED` 的全成功价格不关闭远端任务，drain 必须继续 harvest；job-88 `MANUAL_REQUIRED` 仅在完整身份/价格证据下关闭价格门禁且不改历史 state。旧本地兜底例外仅保留原文验证过的三种状态并要求 `本地兜底:*` 成功证据。
- **客户缺席豁免**：`effective_page_price_required()` 是唯一有效必爬范围：仅权威 `CUSTOMER_ABSENT_SKIPPED`（`CUSTOMER_NOT_FOUND`/旧 `LOOKUP_FAILED`、DETAIL SUCCESS 且无价）撤销页面价要求；真正缺价、接口失败、未知证据、正价与缺席矛盾均继续 required。正式 finalize、冻结状态 `crawl_unplanned`、缺价投影/`direct_reasons` 和 force expected 共用它，原始冻结行不重写。
- **latest-tick 指标生命周期**：`_empty_counters()` 表示本轮完整快照。`update_daily_metrics` 收到完整 tick 快照时，在保留其他模块累计/配置/final 证据的前提下，整组清除上一轮缺席的 `crawl_submit_flush_reason_*`、`crawl_submit_budget_stop_*` 及条件写入的模型/读通道/本地兜底/prewarm 等本轮键；新轮无冲刷则 `flush_reason_detail=null`、不继承旧原因，存在字段的真实 0 仍显示 0，旧记录缺字段仍为未知；closeout `_accumulate` 的调用内累计不变。回归：`tests/test_monitoring_timings_20261218.py::test_latest_tick_dynamic_reasons_are_replaced_as_a_round_not_accumulated`。

## 2026-12-22 R3 残余缺陷整改

- **业务行数不是业务项数**：`final.blocker_attribution` 的 job `affected_rows/blocked_rows` 与 manual `affected_rows/blocked_rows/pending_rows_blocked` 按冻结 membership 的 `(membership_snapshot_id,row_ordinal)` 去重计数；同一 `audit_item_id` 的合法重复业务行分别计数，一个远端 job 仍只按 job_id 计一次，Detail/Model/crawl 结果复用与任务创建策略不变。回归：`tests/test_final_blocker_recovery_20261218.py::test_r3_duplicate_frozen_rows_one_manual_job_counts_every_business_row` 及 membership reuse/all-success/terminal-failure/two-jobs edge cases；历史 job86=17 行、job88 的 16 成功关闭、12-17 的 pending/缺价口径继续保留。
- **POST 证据严格类型**：`remote_post_evidence_confirmed()` 是 job-88 `MANUAL_REQUIRED` 价格关闭、`COMPLETED` 收口、`RECOVERY_EXHAUSTED` 证据的共享判据；只接受 SQLite 原生整数 `1` 或 `DailyAuditStore` 历史 API 的 canonical `True`，拒绝 0/False、2/-1、浮点、文本及任意 truthy 外来值。`DailyAuditStore._row` 只把合法 0/1 映为 bool，其余损坏值经读 API 规范为 truthy 非 1 哨兵 `2`（不写回原 DB），原有 truthiness 保护继续保守且无关 `int()` 调用不崩溃；Dashboard 原始投影将非法值规范为未确认并附 `post_attempted_evidence_valid=false`，不写回原字段、不发任务。旧 `SUBMITTED/SUBMIT_UNKNOWN/MANUAL_REQUIRED` + `本地兜底:*` 例外保持独立；不把本地价格成功当远端对账。
- **其它入口**：`_backlog`/drain 仍用同一 `finalize_remote_job_outcome`；非法证据的 `MANUAL_REQUIRED` 归人工、异常 `COMPLETED` 归 remote_invalid，不返回 DRAINED/不产生正式内存产物；`harvest-only`/tick 不回发或改写 job。`tests/test_final_blocker_recovery_20261218.py` 的 R3 POST/真实 build/status/Dashboard/backlog 回归为可执行契约。

## 2026-12-22 R4 最终整改

- **原始 POST 标记与领取原子性**：`classify_post_attempted()` 把读 API 的 canonical bool/raw SQLite int `0/1` 与损坏值分开；`claim_remote_submission` 只允许租约与 run 匹配、state=`SUBMIT_INTENT`、无既有 `remote_identity` 且原始 SQLite `typeof(post_attempted)='integer' AND post_attempted=0` 的记录，同一 `BEGIN IMMEDIATE` 内用同时校验 state/原始类型/0/空身份的原子 UPDATE，并确认恰好命中及回读持久化 integer `1` 后才返回可调用外部 `submit_crawl` 的 claim。重复/竞争领取只有一个赢家，失租或异常不调用外部边界；原始非法值经读 API 仍显 truthy 非 1 哨兵 `2`、不写回数据库。
- **全部关联入口统一阻断**：释放只在 state 未发且无远端身份、原始 integer `1` 的已领取记录上原子退回 `0`，非法/`2`/已发未知不得清零；`supersede_unposted_prewarm_intent` 仅确认 canonical unset；prewarm probe、跨日/当日 redispatch、生命周期检查、人工 rebuild/resume、单笔/批量 reconcile、重启恢复、recovery 的 harvest/no_result/priority/wait_export 及正式收口均只按严格正向证据推进。非法或不确定的 `SUBMIT_INTENT` 作为 unfinished/不可领取保留诊断，不转新任务绕过、不伪造 `SUBMIT_UNKNOWN`/完成、不自动重发；合法 `0` 首次一次提交，合法 `1` 不再提交，`MANUAL_REQUIRED` 与异常 `COMPLETED` 原分类保留。
- **回归契约**：`tests/test_r4_f1_post_attempted_recovery.py` 覆盖真实 Store+`_submit`、原始 `±0.5/2/-1/2.5/空串/bad/空值/布尔/文本` 读回类型、竞争/失租/重启、probe/redispatch/manual/recovery 全入口；`tests/test_r4_main_independent.py` 独立驱动真实 `_submit`、真实 prewarm probe 和 supersede，防只修展示或 helper。`tests/test_daily_audit_store.py`、`test_final_blocker_recovery_20261218.py`、`test_incremental_price_audit.py`、prewarm/recovery 相邻回归保持。
## 2026-12-21 v1.3 十八点交接（隔离开发，未发布）

- 持久文件是每个业务日的 `runtime/incremental_price_audit/<YYYY-MM-DD>/closeout_handoff.json`（`app/services/closeout_handoff.py::CloseoutHandoffStore`），按日隔离；`generation` 递增，状态 `PENDING`、`RUNNING`、`WAITING`、`BLOCKED`、`OUTCOME_UNKNOWN`、`DONE`。状态文件损坏返回 `CORRUPT`、不得宣告已排队/完成；短锁 `.closeout_handoff.lock` 只保护该元数据读改写。生产 writer 仍是原 `ProcessLock(incremental_price_audit.lock)`，任何时刻正式 writer ≤1。
- 仅实际生产调度实例（计划任务传入 `-EnableRemoteWrites`、非 `-Preview`）在宿主调用 `scripts/closeout_handoff.py`；`shadow`、Preview、GET、普通人工 CLI 和普通收口 POST 都不能登记或消费生产意图。`claim_for_closeout` 是唯一生产消费入口，只接受获权调用的当前业务日、到期窗口/合法唤醒。
- **路径一 IgnoreNew 临界跨点**：`run_incremental_price_audit_scheduled.ps1` 在 tick 子进程启动前用本次实参（BudgetSeconds 720、CloseoutBudgetSeconds 1680、HardTimeoutMinutes 32、ProcessExitGraceSeconds 30，不硬编码）重算宿主剩余/距 18:00/退出宽限/落盘余量；不足安全启动时写 `DEFER ... CRITICAL_BUDGET_DEFERRED`，足够才按缩短后的实际预算运行。子进程返回后宿主在退出前重新读取 `Get-Date`；若已跨 18:00 且属同一业务日，则补 `register-due --context post_tick_cross`，持久登记后在本宿主剩余预算内派发正常 closeout 子进程。没有 18:00 新进程也能接续；不能只靠另一个可能被 IgnoreNew 丢弃的进程写标记。
- **路径二 18:00 已启动但撞 writer**：合法调度唤醒先登记/认领意图再启动 closeout 子进程；退出后 `finish_after_child` 读取正式 `FINALIZED` 验证与 OS writer 状态。仅 `exit 0 + OTHER_WRITER_ACTIVE` 可在宿主剩余预算内做至多 3 次有界 `HANDOFF_RETRY_LOCK_ONLY`，其他结果不自动重续业务写。`exit 0`、`SKIPPED_ALREADY_RUNNING`、`ALREADY_REGISTERED` 均不等于完成：只有 `verify_final_delivery` 为 `AVAILABLE` 且 `daily_runs.state=FINALIZED` 才写 `DONE`。人工阻塞/非零退出→`BLOCKED`；未知写结果/崩溃失联无法由 OS 锁或正式状态证明→`OUTCOME_UNKNOWN`，均不自动重试。手工/未知完成后若有权威正式表证据可只读对账为 DONE，不重写工作簿。
- 正常每个 5 分钟合法唤醒（18:00–20:00 的 :00/:05/…/:55）和 20:35 兜底保留；宿主在每次合法唤醒可对持久 `WAITING` 做下一轮认领。20:36 后 `mark_opportunities_exhausted` 在锁内重读最新记录并按状态分支：仅 `PENDING/WAITING` 且无权威成品才转 `BLOCKED/AUTO_OPPORTUNITIES_EXHAUSTED`；已有 `BLOCKED`/`OUTCOME_UNKNOWN` 保留具体原因/最后结果/禁止重试提示，no-op 不重写；有效租约或无法证明锁已释放的 `RUNNING` 保持；仅租约确已过期、确认无 writer 且无权威成品才转 `OUTCOME_UNKNOWN`。不得跨日重放旧意图。机器停机或宿主被终止不能承诺即时接续，只保留后续合法唤醒恢复。
- 与 Dashboard 的接口：`GET /dashboard/api/live` 的 `handoff` 字段只读回传状态/原因/代数/下一动作；详情规则见 Dashboard 手册。生产发布前未启用本交接，不修改已有计划任务注册参数。
- fix01 以合法分钟判断自然唤醒，允许该分钟内存在秒和毫秒。跨点 tick 非零退出只登记待处理意图，保留原退出码。宿主有足够预算且准备启动子进程时才认领。每次重试重新认领，只有当前租约对应的子进程回执能更新结果，拒绝迟到回执。日志不记录租约值。
- fix02 宿主每次调用交接 CLI 都显式携带启动时的业务日；跨午夜返回的子进程只结算原业务日，不创建或消费次日意图。20:35 最后机会的宿主在自身退出前以 `--final-attempt` 标记。fix03 的只读投影对 20:36 后 `PENDING/WAITING` 且无权威成品显示 `BLOCKED/AUTO_OPPORTUNITIES_EXHAUSTED` 与人工收口提示；过期且确认无 writer 的 `RUNNING` 只读派生 `OUTCOME_UNKNOWN/RUNNING_LEASE_EXPIRED_NO_AUTHORITATIVE_FINAL`，有效租约/活跃或不可信锁探测仍保持 `RUNNING`；不回写状态、不跨日重放，仍持有有效租约或 writer 的 RUNNING 保持运行态。
- `DONE` 不是无条件终态展示：看板读取时用现有正式交付校验器重验 `FINALIZED`、冻结 ID、登记、清单摘要与实际工作簿。文件丢失、哈希不符或登记失效时，投影显示 `BLOCKED/DONE_FINAL_VERIFICATION_FAILED`，带 `delivery_reason_code`、原记录态 `DONE` 和禁止自动重做提示；显式 claim/register 同样拒绝并保持磁盘状态不变。修好后只通过人工核对/既有入口处理，不把重新生成当自动修复。
- **fix03 状态与证据一致性**：`read_view`/`claim_for_closeout`/`finish_after_child`/`mark_opportunities_exhausted` 都基于最新 intent 状态；`finish` 仍在锁内校验当前租约，旧租约迟到回执只返回 `STALE_CHILD_RESULT`，不能改新任务/已终结证据。`DONE` 重验失败、`OUTCOME_UNKNOWN`、`BLOCKED` 重复调用均 no-op 且原文件逐字节不变；只有当前权威 `verify_final_delivery(fresh=True)` 可用时才按原协议对账 `DONE`，失败不得提示直接重做。缺失/损坏租约不当过期，OS writer 锁探针异常或不可信阴性一律保守视为仍可能活跃；过期无 writer 且无权威成品转 `OUTCOME_UNKNOWN/RUNNING_LEASE_EXPIRED_NO_AUTHORITATIVE_FINAL`，不伪造 `last_result`、不增加尝试次数。获取快照/交付验证的权威路径强制 fresh，不拿普通看板缓存替代当前证据。
