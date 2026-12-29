# 第一步:实时看板与本机受控操作台(STEP_1 Dashboard)

> 这是 CNNC STEP_1 看板的运行手册。看板通过 FastAPI 提供 `http://127.0.0.1:8765/dashboard/`
> 单页视图,展示当日审计总状态、阶段进展、招商局任务表(含远端实时子任务进度)、近 14 天日历
> 与计划任务状态;并提供**仅本机、带严格门禁、可审计**的人工操作(立即收口/强制收口/重新导出/重建任务)。
> 仓库提供登录自启的注册/卸载脚本,但两者默认预览,必须显式传 `-Apply` 才会改系统;
> 自启任务只新增/删除 `CNNC-Dashboard-ReadOnly`,不读取、不修改现有审计计划任务。

## 用途与读写红线(2026-08-28 操作台升级后)

- 用途:在生产运行之外,随时用浏览器查看 STEP_1 当日状态,不需要登录任何业务系统;
  出现"任务卡住 0/18、爬虫修好后需要重新导出"等情况时,直接在页面完成受控人工操作。
- **读红线(不变)**:
  - 主 Dashboard 状态投影只读取 `runtime/incremental_price_audit/<业务日>/` 下的
    `daily_status.json` 与 `state.sqlite3`;SaaS Flow Diagnostic 使用指定只读数据库账号
    执行后端预定义、参数化、固定 scope 的 SELECT。
  - 招商局实时子任务进度(queryTaskProgress)是只读远端观测:服务器按 durable
    task_name(=批次号)查询,带缓存/限流/single-flight/超时;查询结果**不写回**
    SQLite 业务状态,单任务查询失败只降级该行显示,绝不拖垮 `/api/summary`。
  - Batch 进度按 durable contract、payload hash 与 exact remote identity 校验后,只用既有
    `query_progress()` 对精确 batchNumber 做有界 GET,不进入 legacy adapter、不刷新认证、不执行
    SQL/提交/提优/导出。六计数完整且与 immutable 请求数一致才展示;缺身份、冲突或缺证据保持不可用。
    “待执行”不等于“执行中”;完成计数与待入库计数沿用现有看板字段。旧 legacy 查询契约保持兼容。
  - `refresh-progress` 可读取已验证 Batch 进度,但不扩大 `re-export`/`rebuild` 的 legacy-only 门禁。
    前端按独立动作能力启用刷新,不得因 Batch 身份非空就开放业务按钮。缺身份的 `SUBMIT_UNKNOWN`
    不从 intent 伪造远端身份、不自动重发;缓存身份或 payload 变化后不能显示旧任务的进度。
  - 不触碰现有审计计划任务:自启注册/卸载脚本只操作 `CNNC-Dashboard-ReadOnly` 一个任务名;
    页面 Scheduler 区对现有审计计划任务也只做 PowerShell Get-ScheduledTask/Get-ScheduledTaskInfo 只读查询(10 秒超时、30 秒缓存),查询失败即降级显示"不可用"。
  - 只绑定 `127.0.0.1:8765`,不监听其他网卡,不提供远程访问。
- **写边界(新增,仅本机受控 operator actions)**:
  - Dashboard 主状态读取仍为只读;**仅**以下明确 operator actions 允许本机受控写:
    manual closeout(立即收口)、force-closeout(强制收口；完整性门禁 + 业务缺价例外)、exact re-export(重新导出)、explicit rebuild(重建任务)。
  - **页面轮询本身不会产生任何业务写**;所有业务写都要求用户在页面上明确点击按钮。
  - POST 路由全部要求:Host/Origin 本机校验 + `X-Dashboard-Action-Token`(进程启动时
    生成,页面经 `/dashboard/api/operator-context` 获取)+ 严格 JSON schema
    (不接受客户端提交任何 taskName/batchNumber/路径/远端身份;服务器一律从 durable
    state 重新取权威值)。
  - 写操作经现有 CLI 子进程执行(`closeout` / `force-finalize` /
    `reexport-existing-remote` / `rebuild-remote-task`),完全复用既有 ProcessLock、durable lease、exact identity、
    immutable payload、fail-closed 语义;每次操作落审计文件
    `<业务日>/dashboard_actions.jsonl`。
  - 重新导出绝不创建新招商局任务;重建必须先安全停用旧任务(确认不会双跑)并生成
    新的 taskName==batchNumber(≠旧值),eligible 采集行原子迁移,旧任务转 SUPERSEDED
    保留全部证据、不再阻塞 finalize。

## “数据准备”卡的数量口径(2026-11-05 修正)

- 数量固定为 `模型校验完成数 / 当日快照条数`；**没有快照时显示 `—` 且状态为 `○ 等待发现`**，
  不再因为 `pending=0` 就显示 `✓ 完成`（旧逻辑会把“当天从未成功 discover”伪装成已完成）。
- 判“完成”必须同时满足：已有权威快照（发现成功但 0 行的空快照也算）、Detail 与模型每行都到过
  completed/terminal、无 pending、无终态失败/客户价阻塞；快照已落地但阶段工作尚未入队时显示 `● 进行中`。
- 当天从未成功 discover 时：hero 显示“正在准备数据”，“需要关注”出现黄色
  “今日尚未取得 SaaS 快照”，不会再宣称“正在等待招商局”（那等于说数据准备已完成）。

## 手动启动

在仓库根目录运行:

```powershell
cd E:\.A中核运维\cnnc-dashboard-dev
E:\Python314\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```

然后浏览器访问 `http://127.0.0.1:8765/dashboard/`。停止服务用 `Ctrl+C`。

## 登录自启注册(先预览,后 -Apply)

```powershell
cd E:\.A中核运维\cnnc-dashboard-dev
# 第一步:预览(默认,不做任何更改,打印 JSON 与"预览模式"提示)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\register_dashboard_autostart.ps1
# 第二步:确认预览内容无误后,显式 -Apply 才真正注册
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\register_dashboard_autostart.ps1 -Apply
```

- 任务名固定 `CNNC-Dashboard-ReadOnly`;触发器为登录时(当前用户)。
- 动作:隐藏窗口,在仓库根目录以 `E:\Python314\python.exe -m uvicorn app.main:app
  --host 127.0.0.1 --port 8765` 启动只读服务。
- 可选参数:`-RepoRoot`(默认脚本上级目录)、`-PythonExe`(默认 `E:\Python314\python.exe`)、
  `-Port`(默认 `8765`)。
- 注册经 `Register-ScheduledTask` 显式设置长期可用性(2026-08-27 Reliability Fix;同日
  Final Quote Fix 简化 Action 载荷并显式当前用户 Interactive Principal):
  无执行时限(ExecutionTimeLimit=PT0S,覆盖默认 72 小时)、电池供电允许启动且不中断
  (AllowStartIfOnBatteries/DontStopIfGoingOnBatteries)、多实例 IgnoreNew、
  当 Task Scheduler 将该任务判定为失败时最多自动重启 3 次、每次间隔 1 分钟。
- 注册后可用 `Export-ScheduledTask -TaskName CNNC-Dashboard-ReadOnly`(或
  `schtasks /query /tn CNNC-Dashboard-ReadOnly /xml`)核对动作与 settings;该注册不影响现有审计计划任务。

## 卸载(先预览,后 -Apply)

```powershell
cd E:\.A中核运维\cnnc-dashboard-dev
# 预览:打印将执行的两条命令,不做任何更改
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\unregister_dashboard_autostart.ps1
# 确认后显式 -Apply:先 schtasks /End(任务未在运行时失败属预期,不阻塞),后 schtasks /Delete /F
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\unregister_dashboard_autostart.ps1 -Apply
```

`/Delete` 失败(例如任务本就不存在)时脚本以非零退出码报错。卸载同样不影响现有审计计划任务。

## 可用性边界(V1.3,2026-08-27 Reliability Fix 后)

- 登录自启 + 受限自愈:注册时显式设置无执行时限、电池可启、当 Task Scheduler 将该任务
  判定为失败时最多自动重启 3 次(间隔 1 分钟)——服务崩溃通常可自动恢复。
- 仍**不是无限 watchdog**:自动重启额度(3 次)用尽、服务停止后不再被 Task Scheduler
  判定为失败、或长时间无人登录时,页面服务不会自行恢复,需重新登录或按"手动启动"重启
  (页面打不开只表示看板服务不在,不代表审计本身异常)。
- 演进记录:V1 原为"登录自启一次、无任何自愈"(spec §8.2 ACCEPTED_RISK,2026-08-27
  Review Fix Round 1 裁定);Reliability Fix 以 `Register-ScheduledTask` 显式 settings
  收窄该风险(见"登录自启注册"节),仍保留预览 → 显式 `-Apply` 门控。

## 数据来源与绑定

### E 盘日志与定时自愈

已有看板任务可通过 `scripts/register_dashboard_recovery.ps1` 做独立加固。默认仅预览；
用户明确授权后，传 `-Apply` 才修改 `CNNC-Dashboard-ReadOnly` 的启动动作、
新增/更新 `CNNC-Dashboard-HealthCheck` 并重载看板。原服务的登录触发器、身份和运行设置保留；
其他 `CNNC-*` 任务配置安装前后做 SHA-256 校验，不启动、不停止、不修改业务任务。

```powershell
powershell.exe -NoProfile -File scripts\register_dashboard_recovery.ps1 -RepoRoot E:\.A中核运维\cnnc-prod-runtime
# 确认预览并获得授权后执行；不是第一步业务运行入口。
powershell.exe -NoProfile -File scripts\register_dashboard_recovery.ps1 -RepoRoot E:\.A中核运维\cnnc-prod-runtime -Apply
```

- 服务和健康检查使用 `E:\Python314\pythonw.exe -B`，没有周期性控制台弹窗；TEMP/TMP 固定 E 盘。
- 默认日志目录 `E:\.A中核运维\cnnc-prod-runtime\runtime\dashboard_service\`：
  `service.log` 保存启动、退出、标准输出和异常堆栈；`watchdog.log` 保存健康状态变化、失败和恢复结果；
  `watchdog_state.json` 保存最近检查和恢复时间。日志 UTF-8、按日轮转、保留历史，不自动清理；凭据字段脱敏。
- 每 2 分钟检查一次，登录时也检查；仅 GET 本机 `/health` 与 `/dashboard/`，绕过代理、拒绝重定向。
  不请求 summary、SaaS Flow、远端进度或任何业务接口；业务“需人工处理”不判为服务故障。
- 两次失败才考虑恢复；启动宽限 90 秒，恢复冷却 5 分钟，文件锁和 IgnoreNew 防止重复执行。
  必须先确认服务任务是同一 E 盘 runner、同一运行目录和日志目录，才能停止/启动这个固定任务；
  身份改变、任务被禁用或不存在、状态文件损坏、停止后端口仍被占用时只记录错误，不杀其他进程。
- 人工停用看板前，先禁用并停止 `CNNC-Dashboard-HealthCheck`；否则健康检查会按授权恢复看板。
  该加固不调用审计、收口、爬取、审批、推送入口，不修改业务状态库或认证配置。

| 项目 | 说明 |
|---|---|
| 监听地址 | 仅 `127.0.0.1:8765`(本机回环) |
| 状态来源 | 主看板:`runtime/incremental_price_audit/<业务日>/daily_status.json`、`state.sqlite3`(只读);SaaS Flow 面板:生产 DB 只读诊断(见"SaaS 首次采集链路"节) |

`attributes_binary_v1` 下，若 Detail 已确认客户侧本轮缺席，且该行未建立 MODEL 工作，数据准备卡从模型分母扣除该行并显示“模型跳过”。已存在的 MODEL 工作照常显示其真实状态。
| Scheduler 区 | 对现有审计计划任务做 PowerShell Get-ScheduledTask/Get-ScheduledTaskInfo 只读查询(10 秒超时、30 秒缓存) |
| 刷新方式 | 前端按指纹条件轮询(ETag/304);页面不可见时暂停轮询 |

## SaaS 首次采集链路(生产 DB 只读诊断)

- **这是什么**:一级可见的折叠面板(`SaaS 首次采集链路`,默认收起、展开才显示阶段树),回答"18:00 前客户侧持续新增、但 SaaS 页面数量不涨时,新增数据主要停在哪个阶段"。页面顶部"客户/SaaS"计数只来自权威增长观察;SQL 商品池计数单独标注,不冒充权威客户数。
- **口径(2026-10-22 修正)**:阶段树的分母是**全部在途未收口**(`IS_SYNC_STANDARD=0`,不限池记录创建日),头部写作"未最终收口(全部在途):N",与两个父节点(爬虫链路未完成 / 爬虫已回调)同源同口径。当日新进只作并列参考数字:"当日新进池记录:N(已收口 M / 未标注 K)",其中"未标注"是 `IS_SYNC_STANDARD` 既非 0/1/2(含 NULL)的取值,显式暴露以保证当日记账闭合。**旧口径按 `CREATED_TIME = 业务日` 切片,会让前一天沉淀、次日仍在推进的存量在第二天整批消失(2026-10-21 那批 415 条在 10-22 仍有 395 条未收口,面板却整面板显示 0),不得退回该口径。** 三处池范围(路由语句 + `crawl1_commodity_rows` + `crawl2_search_flags`)必须逐字一致,否则 detail 行数与 route total 失配会误判 drift。
- **只读范围**:仅通过指定只读数据库账号(`CNNC_DIAG_DB_*`)执行后端预定义、参数化 SELECT(`app/services/saas_flow_diagnostic.py` 的 SQL registry);scope 永久固定 `tenant_id=188605`、`commodity_pool_id=222`,不接受浏览器/API 提交的任何 SQL、tenant、pool、schema、表名;无任何写操作、无 priority 调整、无审批/驳回/重试/建任务入口。诊断链以 `IS_SYNC_STANDARD=0` → `crawl_status`(0/1=爬虫链路未完成,继续按 task→推送→callback 的真实证据逐项分类;2=已回调走 search/model/审批链)为准;2026-10-23 修复了原始状态 0 被归入 other 且所有子阶段显示 0 的漏计,`crawl_status_1` 前端兼容字段现代表 0+1 父节点总量,同时额外返回 `crawl_status_0` 保留原始状态0的数量,字段语义来自 `docs/sql_ops` KB。
- **18:00 前增长分叉**:增长判断只复用当日 `state.sqlite3` 中已持久化的权威观察序列(`snapshots.observed_at` + `evidence_json` 的 customer/saas 计数),不额外调用客户/SaaS 业务 API;上海时间 18:00 后不再评估。同一业务日连续一个区间"客户增、SaaS 不增"为 `增长落后观察`,连续两个及以上为 `持续增长落后`;触发时面板并列展示各阶段分布,不会仅凭计数差异断言"SaaS 丢数据"。
- **缓存与限流**:后端 ≥60 秒缓存(CNNC_DIAG_CACHE_SECONDS,下限 60);"刷新 SaaS 链路"按钮触发受限强制读取,间隔 <30 秒(CNNC_DIAG_FRESH_MIN_INTERVAL_SECONDS,下限 30,env 配更低被钳制)按限流返回缓存;强制刷新另有服务端 single-flight,并发刷新只触发一次生产查询。前端 SaaS Flow 有独立 ~60 秒轮询周期(visible 轮询/hidden 停止/回前台补刷),不依赖 summary 的 200/304 生命周期,也绝不形成 5 秒级生产 DB 轮询。查询均带 connect/read 超时、有界结果集,日窗口只绑定给"当日新进"那条参考语句(未收口口径不按创建日切片);核心查询失败时相关计数显示"不可用",不冒充业务 0。跨语句的 `pool_vs_routing` 漂移校验已随口径修正移除(routing 语句自身就是全部在途未收口的权威基数),时点漂移由 detail-vs-route 两处校验承担。
- **降级**:`CNNC_DIAG_DB_*` 未配置时面板显示"数据库诊断未配置"(增长判断仍可用);连接失败/超时/查询失败只降级本面板(整体 unavailable 或部分查询 partial),`/dashboard/api/summary` 与页面其余区域完全不受影响。DB 凭据只从进程环境变量或 ignored 的 `data/CNNC_DIAG_DB.env` 读取,不进 Git、日志或 API 响应。

- **客户待处理来源对账(2026-10-23 新增)**:独立只读接口 `/dashboard/api/customer-saas-coverage` 以当下中核 `sassCheckStatuss=["0"]` 的完整分页为分母,用 `documentId == commodityId` 精确查 SaaS 监控;展示客户待处理、已有参考链接、监控已匹配、监控未返回、监控已匹配的采集状态。必须满足 `matched+missing=customer_total` 且 `collecting+collected+other=matched`;认证、分页或数据错误显示不可用,绝不归零;5 分钟有界缓存,历史日期不使用当前数据。**这批客户队列与原 `IS_SYNC_STANDARD=0` 的 SQL 未收口存量并非同一群体,不得混算或把监控缺失冒充“未生成task”。** 查询仅访问现有固定租户/池的只读列表和监控接口,不发起采集任务、不审批、不更新业务库;不强制刷新认证凭据。

## 本机人工操作台(2026-08-28)

招商局任务 Drawer 与最终收口卡提供五个受控操作。所有操作只在用户点击后发生;
按钮按任务状态启用;每次操作的启动/结果都写入 `<业务日>/dashboard_actions.jsonl`。

| 操作 | 入口 | 语义 | 关键规则 |
|---|---|---|---|
| 刷新任务进度 | 任务 Drawer | 对该任务 exact batchNumber 执行一次受限 queryTaskProgress | 只读;同任务 10 秒限流;结果不写业务状态 |
| 重新导出 | 任务 Drawer | 对当前已有任务再次执行 wait/export/harvest | 绝不创建新任务;执行前强制 progress 预检(TERMINAL 立即导出/ACTIVE 有界探测并如实提示/UNKNOWN 拒绝并返回 `REMOTE_PROGRESS_UNKNOWN`);此前导出 0 条不阻止再次执行。普通 `MANUAL_REQUIRED` 仍 fail closed;历史版本若因 `PriorityScopeSafetyError` 产生非重试型 `PRIORITY_UNCONFIRMED`，并被压成 `MANUAL_REQUIRED + error_text=highest priority was not confirmed + result_json NULL/空`，只有 durable CREATED/ENABLED/PRIORITY_UNCONFIRMED 三者精确同一 remote identity、该 unconfirmed 事件 `reason=PriorityScopeSafetyError` 且 `retryable` 字段存在并严格为 JSON boolean `false`，同时 live probe 六计数严格满足 `REMOTE_TERMINAL + total=finished=immutable request count + pending=running=failed=waiting_db=0` 时，才允许对原任务执行一次 wait-export-only 收割;计数缺失/规模不一致/任一远端失败都 fail closed;若且仅若该 collapsed MANUAL 任务还被 customer prewarm 库以同业务日、同 remote_job_id、`producer=customer-prewarm-zhaoshang` 的完整当前 candidate 组 1:1 证明（mall+lookup URL 集合与 immutable requests 完全一致，且每个 candidate 最新 linkage 同源），人工 re-export 才改用既有 `prewarm_payload` provenance；缺 link/错 producer/多余或缺失 candidate/普通 prewarm 任务仍走 STEP1 latest/frozen 并 fail closed。该例外不证明 priority 成功、不允许 ACTIVE、不调用 create/prioritize/stop |
| 重建任务 | 任务 Drawer(二次确认) | 停用旧任务→迁移未完成采集→创建 replacement | 新 taskName==新 batchNumber(自动生成,≠旧值,`cnnc_current_opt_<商城>_<14位数字>` 形态);旧任务 ACTIVE 时必须先 disable 并确认(否则 `OLD_TASK_STILL_ACTIVE`/`OLD_TASK_STOP_UNCONFIRMED`);SUCCESS/终态采集行绝不迁移;旧任务转 SUPERSEDED 不再阻塞 finalize,证据全部保留;同一动作幂等,绝不双发 create |
| 立即收口 | 最终收口卡 | 正常生产 closeout(非 force-finalize) | 完全复用 `run_runtime_command("closeout", invocation="manual")`:ProcessLock 冲突→`ALREADY_RUNNING`,已出表→`ALREADY_FINALIZED`,阻塞未清→`BLOCKED`(绝不绕过 blocker);页面显示"收口中…"并轮询结果,不阻塞 HTTP |
| 强制收口 | 最终收口卡(二次确认) | 按冻结快照生成正式最终表;取消旧的 30 条缺价硬编码上限，改由完整性状态机判定:四计数(`remote_incomplete`/`unresolved_remote_tasks`/`unaccounted_input_rows`/`missing_price_rows`)阈值默认全 0,远端/未入账类永不可例外;缺价 >0 时必须由操作员提供业务批准的缺价例外清单(`exception_path`)并锁定预览 SHA-256 与条数,否则 API 返回 409 `EXCEPTION_REQUIRED`/`EXCEPTION_SHA_REQUIRED`;普通 finalize 与 force-finalize 共用同一评估逻辑 | 页面与执行前都按同一 final projection 重算 `missing_page_price_rows`:冻结业务行与当日 customer-prewarm 失败行先按 `documentId+互联网链接` 投影/去重,已有 frozen identity 原位标记失败,只有缺席 identity 才追加;价格为 0 不算缺价,NO_RESULT/未完成/人工采集行算缺价。请求携带用户确认时看到的精确数量,数量变化即 409 `STALE_MISSING_PRICE_COUNT` 拒绝。只放宽采集/远端未决状态,Detail、模型、客户价和无效价格证据仍阻塞;不新建、不重试、不修改招商局任务,原 durable 状态完整保留 |

最终收口卡的“未爬到价格”是**同一状态生成最终表后**无有效页面价格的业务行数,由
`frozen_missing_page_price_rows` 与 day-scoped failed-link projection 统一生成;已 finalized 日优先读取
finalize 时持久化的 immutable metrics,旧批次仅在 workbook/manifest 哈希一致时从最终表回读,绝不随 mutable prewarm 状态漂移。
新批次的 `FINALIZED`、manifest hash 与最终缺价分项及 force metrics 同一 SQLite transaction 提交；
物化前私有 intent 固定最终指标；提交前 workbook/manifest 已落盘但 DB 未 finalized 时，
校验后按首次物化的指标重试（即使晚到采集改变当前计数）。输入变化导致 manifest 冲突时停下人工核对，
不覆盖正式表。文件与 DB 不具备跨系统 ACID 原子性。
“底层采集工作项”来自 `crawl_work` 状态,可能因历史轮次或重复采集显著大于业务缺价行数,两者不得混用。查看历史批次时用页头业务日期选择器;页面以 `?date=YYYY-MM-DD` 将 summary、操作记录和 POST 目标锁到同一业务日。

结果语义(重新导出):`REEXPORT_COMPLETED`(取得有效结果,N 条)/`REEXPORT_COMPLETED_NO_RESULT`
(任务已结束但导出 0 条,可稍后再点)/`REEXPORT_STILL_RUNNING`(任务仍在执行,本次未取得最终导出)/
`REMOTE_PROGRESS_UNKNOWN` 等错误码(未执行导出,页面给出明确类别)。

常见错误码:`TASK_BATCH_CONFLICT`(任务名称/批次号在当日存在重复,无法安全确定远端任务)、
`IDENTITY_MISMATCH`/`INVALID_REMOTE_STATE`(durable 身份与请求不符或证据不完整)、
`STALE_ACTION`(任务状态在打开页面后已变化,刷新后重试)、`ACTION_IN_FLIGHT`(同类操作进行中)、
`LOCK_CONFLICT`(生产 writer 锁被占)、`REBUILD_CONFIRM_REQUIRED`(重建必须二次确认)。

CLI 等价命令(与页面按钮走同一实现,供脚本/应急):
`python scripts/incremental_price_audit.py reexport-existing-remote --remote-job-id N --remote-identity "mall|id|number"`
`python scripts/incremental_price_audit.py rebuild-remote-task --remote-job-id N --remote-identity "mall|id|number"`
`python scripts/incremental_price_audit.py force-finalize --max-incomplete 20 --accept-unresolved-crawl --expected-missing-page-price-rows N`

## 客户预热面板(Issue #13,2026-09-14)

- 历史远端 job 仍保留原 `MANUAL_REQUIRED`/`SUBMIT_UNKNOWN`，但关联 exact URL 全部已有有效价格且至少一条由本地脚本解决时，主状态显示“本地兜底已完成”，原远端状态/错误只放诊断详情。未解决的 unknown-submit 显示“招商局任务提交状态不明 · 自动对账中”及已 POST、身份、对账次数/阈值和下一动作。明确远端无结果且 exact URL 全部不在 STEP1 本地能力范围时，job 主状态显示“缺少本地爬虫支持”，诊断列出商城、host、链接数及开发 adapter 的下一动作；身份冲突不归为脚本缺失。预爬 `STAPLES_PENDING` 只表示等待；仅 sidecar job 真正 RUNNING 才显示运行中。无生产可用脚本显示 `SCRIPT_MISSING`，不伪装为人工可操作事项。

- 页面:`/dashboard/prewarm`,独立的只读投影页(主看板之外)。按业务日期取数
  (`?date=YYYY-MM-DD`,默认上海业务日),支持商城/SKU 状态等过滤;三库
  (customer_prewarm、共享爬取缓存、当日 `state.sqlite3`)一律 `mode=ro` 只读。
- `customer-prewarm-local` 是独立来源类，页面显示“本地脚本预爬”并可按来源筛选；其完整缓存命中计入 `prewarm_new_success_count`，不计入每日互联网或手动重爬 KPI，也不归入“其他”或招商局预爬。
- **GET 零业务写契约**:summary/links/detail 等 GET 绝不修改三个库的内容与哈希;
  WAL 库的只读连接可能物化瞬态 `-shm/-wal` 读辅助文件(SQLite 读端产物,
  同 `customer_prewarm_discovery` 记录的现象),不是业务写、不是内容变化。
- 受控 operator action(单 URL 手动重爬):`POST /dashboard/api/prewarm/links/{id}/recrawl`,
  门禁同主操作台(本机 Host/Origin + 操作令牌),只接受精确候选 id 与期望
  URL/状态(防陈旧)。按 URL 路由:史泰博 → 本机直接爬取;招商 → 派发单个
  招商任务并提优 priority -1。返回 `202 + action_id`,以
  `GET /dashboard/api/prewarm/recrawl-actions/{action_id}` 轮询生命周期:
  `WAITING_REMOTE`(远端在途)/`PRIORITY_PENDING`(提优未证实,需人工重试)/
  `SUCCEEDED`/`FAILED`。`SUCCEEDED` 仅当共享缓存出现 succeeded_at 晚于动作
  开始、且 payload 的 (business_date, remote_job_id) 与本动作派发任务精确
  一致的新 current 行(producer 仅诊断展示,跨日 REUSED 的 auto-pass producer
  行同样算);远端任务终态 FAILED → 诚实 `FAILED`;派发本身绝不是成功。
  同一 URL 非终态期间二次发起 → 409(`ACTION_IN_FLIGHT`)。跨日 REUSED
  (复用更早业务日的未完成任务)时,动作 worker 即该任务的有界 lifecycle
  owner——有界循环执行 prewarm 专属的既有生命周期收割原语
  `harvest_existing_customer_prewarm_job`(共享 harvest core,溯源取自
  durable prewarm payload 的 mapping source;零二次 POST,只写原业务日
  state DB;普通 STEP1 手动重导出对这类任务保持 fail-closed——
  `NO_SNAPSHOT_SCOPE`)+ 幂等镜像进共享缓存;预算耗尽保持
  `WAITING_REMOTE` 并释放同 URL 锁,操作员再次点击即重新探测并重启该循环。

## 排障

| 症状 | 含义 | 处理 |
|---|---|---|
| `HTTP 503`(提示"状态读取失败") | 只读投影读取当日状态抛异常 | 稍后重试;确认 `runtime/incremental_price_audit/<业务日>/` 存在且可读;持续失败看服务端日志 |
| 页面顶部出现断线横幅 | 轮询请求连续失败(服务停止或网络断开) | 前端会自动重试,恢复后横幅自动消失;必要时按"手动启动"重启服务 |
| Scheduler 区显示"不可用" | 对现有审计计划任务的 `schtasks` 只读查询失败或超时,已降级 | 不影响页面其余区域;可手动 `schtasks /query` 核对计划任务本身 |
| `HTTP 400`(日期参数) | `?date=` 不是 `YYYY-MM-DD` | 使用 `YYYY-MM-DD` 格式或省略参数(默认上海业务日) |
| 浏览器打不开页面 | 服务未启动或未注册自启 | 按"手动启动"启动,或按"登录自启注册"先预览再 `-Apply`;核对 `http://127.0.0.1:8765/dashboard/` 地址 |
| 子任务列显示"远端进度暂不可用"/"含 N 条采集" | 招商局实时进度查询失败(登录过期/超时/工具缺失)或从未成功过 | 只影响该行显示;点【刷新任务进度】重试;持续失败核对招商局登录与外部工具;本地"含 N 条采集"是绑定数,不是远端完成数 |
| 操作按钮全部禁用并提示"操作台不可用" | `/dashboard/api/operator-context` 获取令牌失败 | 刷新页面;确认服务来自本仓库(令牌随服务进程生成) |
| 操作返回 403(INVALID_ACTION_TOKEN) | 页面令牌与服务进程不一致(服务重启过) | 刷新页面重新获取令牌 |
| 操作返回 409(STALE_ACTION) | 打开页面期间任务状态已被调度器推进 | 刷新页面后重新点击 |

## v1.3（2026-12-21）本地离线开发版：先看这一节

- **fix05 历史（新建入口和审批授权已被 fix06 替代，以下保留原文）**：`app/services/cnnc_file_identity.py` 统一识别 `legacy_final`（仅 `record_results`）、`progress_snapshot`（仅 `当前结果` + `_cnnc_file_identity`）和 `formal_final_v2`（仅 `record_results_v2` + 标记）。后两者永不附带 `record_results`，审批/驳回加载器在读取 cURL/认证前拒绝；旧表行为与颜色精确规则未变。新版正式表审批制度未授权，双向拒绝，不由开发补定选行规则。
- **立即出表**：普通 `POST /dashboard/api/actions/closeout` 已退役，只返回 409 `CLOSEOUT_UI_UPDATE_REQUIRED`，绝不静默拉起长收口。页面新主按钮 `#instant-export-btn` 调独立受控 `POST /dashboard/api/instant-exports`（必须带 `snapshot_requested:true`、当天业务日、幂等键），同步 200 返回受控下载 URL；202 不算成功。服务 `app/services/instant_audit_export.py` 只读 SQLite 同一提交点，优先冻结集合，否则最新完整可信快照；捕获后释放连接再渲染。文件先 tmp、重开校验、摘要；在跨进程发布闸门内创建 `PREPARED` 事务 → 无覆盖链接工作簿与登记 → `COMMITTED` 暂记 → 每次复核同一单调截止时间 → 启动 stdlib-only `app/services/instant_publish_watchdog.py` 并等其持有 `.delivery-watch.lock` → 最后原子 `CONFIRMED` → 再复核 → 向 watchdog 发 `OK` 并等其退出；只有 `CONFIRMED`（或无标记旧快照）可读。超时/失败/父进程在发 OK 前崩溃时，写 `ABORTED`、仅撤本次新建且可核归属的 inode（watchdog 持锁下写 ABORTED 并隔离 staging，父进程存活时只撤本次 inode）。未确认/已 `ABORTED` 候选对发现、同键复用、最新快照及下载均不可见，不后台迟发。后续 writer 持有 export 锁时把崩溃 provisional/aborted 事务的公开登记、工作簿、staging .tmp 移入 `runtime/<date>/quarantine/instant_exports/`，不删不覆盖；GET 不清理不写。快照不可审批；只有“已完成且最终 NOT_SAME”的完成行 F 格实填 `FFFFEB9C`。
- **交付下载**：`GET /dashboard/api/deliveries/formal/<opaque-id>?date=YYYY-MM-DD` 或 `/snapshot/<export_id>?date=...`。正式表必须同时满足 `daily_runs.state=FINALIZED`、冻结 ID、`final_manifest_hash` 重算一致、侧车 `workbook_sha256` 与实际文件一致；快照按自身登记校验身份标记与文件哈希。下载重新打开真实路径读字节并复核哈希，不接受任意路径；同大小文件替换会使缓存失效。
- **实时事实与客户增长**：`GET /dashboard/api/live?date=YYYY-MM-DD` 纯本地、`no-store`、无外部探测。扩展导入/旧 LAG/远端进度保持独立。客户增长看 `growth_watch`（上海 17:00–18:00），只接受当天、已证明完整、客户时区明确且非未来的可信观察；同刻冲突→未知，重复同证据去重，迟到按客户观察时刻重排。计时锚点是严格新高的客户观察时刻，确认时长=最新可信观察−锚点，满 900 秒 STALLED；最新观察年龄严格大于 600 秒 UNKNOWN；17:00 不清零，18:00 撤色 OUTSIDE。文案只写“未观察到客户数新高”，不得写成“新增客户 ID 零”。前端 `createLiveSyncController` 可见约 3 秒轮询，隐藏暂停，恢复可见/获焦/联网/唤醒合并补取一次；旧日期/乱序响应不覆盖，失败保留最后值并标“已过期、无法判断”。`revision` 排除请求时间与持续跳动的秒数，涵盖业务日、状态/时效边界、writer、交接与文件校验变化。
- **人工重登录**：`POST /dashboard/api/cnnc-auth/login` 新开/前置/重开由 `app/services/cnnc_login_coordinator.py` 管理，按会话与认证域隔离；元数据只有随机 attempt_id、generation、租约、控制序号和结果类别，不含凭证。双击/双页签返回同一任务；WAITING_USER 重复点击只请求前置同一窗口；明确 `POST .../login/restart` 必须带当前 attempt_id、generation、幂等键，提交中拒绝。专用 worker `scripts/cnnc_auth_login_worker.py` 使用本任务新空 Profile 窗口，成功保留窗口；旧代际心跳/发布/失败回写被拒绝。状态：STARTING、WAITING_USER、VERIFYING、COMMITTING、SUCCEEDED、FAILED、CANCELLED、PARTIAL、OUTCOME_UNKNOWN。状态已写但 cURL 同步失败为 PARTIAL，不自动重试/回滚；崩溃先只读对账，无权威证据为 OUTCOME_UNKNOWN。旧 `--login-and-recover` CLI 只转协调者异步回执，不再阻塞等人工。
- **锁顺序**：维护锁（`AUTH_MAINTENANCE_LOCK_PATH`，仅实际提交/互斥维护短暂持有）→ provider 状态锁（`CnncAuthProvider._locked()`）→ 登录任务元数据锁（`LoginCoordinator` 短锁）。等待用户期间不持维护锁、provider 锁或 writer 锁。provider 锁内再次核对凭证版本/任务代际；迟到失败/旧任务不能写入。cURL 同步和预热恢复均带代际核对。
- **Windows 提醒**：`LoginReminderCoordinator` 只在 `dashboard_service_guard.serve` 生命周期启动单一交互所有者。`cnnc_auth_evidence.py` 仅把“已持久化旧凭证 + 终态认证拒绝”判为 confirmed_invalid、有效凭证且已验证才 verified_healthy；缺凭证、bootstrap、未知、单次 401、网络、WAF、刷新中、仅同步失败均为 indeterminate。先持久 claim，再由 `scripts/cnnc_login_reminder_dialog.ps1` 的独立窗口写 SHOWN 回执；未展示且启动失败最多 3 次，显示结果不明/回执丢失保守标 UNKNOWN 不重弹。稍后/关闭同一事件不再弹；只有后续 verified_healthy 结束事件，恢复后再失效才是新事件。按钮“去重新登录”先复核事件版本与解锁状态，再走 A 同一 `start_or_attach`；已有登录任务抑制提醒，失败留在页面。
- **仍待人工验收**：真实原生对话框在真实 Windows 桌面的显示/焦点/锁屏行为、真实 Chrome 手工登录与控窗、真实发布切换均未在本离线任务中运行或发布。
- fix01 复用登录窗口时以窗口回执判断前置是否成功。手工登录请求可核对已失联任务，只有当前发布版本与全部配置的 cURL 同步证据一致才返回已核实。未能确定写入结果时保留人工核对状态。快速点击的提醒动作本身可以证明已展示，单纯校验失败不触发登录弹窗。
- 增长观察窗口外仍显示最近客户数，较新采样不完整时不判停滞。SaaS Flow 按服务端剩余缓存时间安排刷新，其他面板不依赖其成功。
- fix02 的同步成功必须逐文件核对本次实际同步后的内容摘要，而不只是“文件里有新 AT”；缺文件、非凭据内容变化、摘要缺失或凭证版本在发布后变化均不得报 `SUCCEEDED`，状态已写则进入可核对的部分/提交态。失联任务的显式 POST 对账与孤儿收尾都复查活跃 worker 锁，活跃时只读等待，核实成功直接返回已成功任务且不再次启动浏览器，未知结果保持人工核对。GET 状态/实时接口不调用对账或启动逻辑。
- 18 点交接在上述完成态失效或末次机会结束场景下只读展示人工处理提示；不把 `DONE` 缓存当作永久有效证明。客户增长证据的分页编号也必须连续唯一，缺页/重复页不进入“可信观察”；较新失败/部分/过期显示未知，窗外保留最近可信数和时间。SaaS Flow 返回的 `next_refresh_ms` 按缓存剩余寿命消费，例如年龄 57 秒、TTL 60 秒时约 3 秒后刷新；live 三秒轮询对断网重连、隐藏恢复、跨日和不同页签保持隔离。
- **fix03 交付缓存与权威复核**：`verify_final_delivery` 的 15 秒缓存只保存已核验的文件字节事实（工作簿/清单签名、NTFS ChangeTime、摘要）；每次调用都重读当前登记并复核租户/池作用域、业务日、FINALIZED、冻结编号、`metrics.frozen_snapshot_id`、展示用 attention/mode、可信路径及清单绑定。普通 Dashboard 可复用未变文件事实；closeout 认领/完成判定和下载必须 `fresh=True` 重新读文件，快照下载同样强制重读。登记或文件失效时热/冷结论一致、不可下载；正确登记恢复即自愈，不得用旧缓存宣告 DONE 或触发自动重做。
- **fix03 快照发布可见性**：`instant_exports/delivery_tx/<export_id>.json` 是隐藏的提交状态（`PREPARED/COMMITTED/CONFIRMED/ABORTED`），`instant_exports/.delivery-gate.lock` 与 `.delivery-watch.lock` 是跨进程闸门/watchdog 锁；登记读取、同键复用、最新快照、看板与下载都先校验两锁与状态并兼容无标记旧快照。`PREPARED`/暂记 `COMMITTED`/`ABORTED` 均不可下载；父进程在最终 `CONFIRMED` 写入后、后置复核/发 OK 前崩溃，watchdog 见 stdin EOF 会在仍持 watch 锁时写 `ABORTED` 并隔离，因此不能被新进程接受。失败记录不遮挡此前合法版本，后续 writer 会把残留移入隔离区；GET 不清理不写。超时返回 504 `EXPORT_TIMEOUT`，不得声称能强制中断已经提交到内核的磁盘 I/O。
- **fix03 认证同步期望证据**：cURL 同步在替换前从已校验、实际准备写出的字节预计算每个目标摘要；无须替换的合法模板在计划阶段固定原始字节并校验目标凭据字段，不再在替换后重读充作期望。权威证据随 state 保存为 `<state_path>.curl_sync_evidence.json`（只含版本/token 摘要、任务、目标集合与各目标 SHA-256，不含 token 正文），失联手工 POST 只认真实发布版本、任务代际和完整目标集合均匹配的本次证据；旧 `.bak_*`、最新文件时间或“文件含新 token”均不能证明成功。发布/回滚均改为“原子移走当前目标→读移走 inode 核实仍为预期字节→备份/准备恢复字节→用 `os.link` 原子无覆盖发布或还原”；目标已被外部新建时不再覆盖，外部更新字节保留，失败侧隔离保留供人工核对。证据缺失/损坏/过期或准备期发现外部写入时保持 PARTIAL/人工待核，不自动重放或新开浏览器；GET 零写入。

## fix06（第五版，2026-12-24）临时提前出表与本机审批门禁

- **提前表不是正式收口**：下午按钮改为“临时提前出表”，只读公开 `POST /dashboard/api/early-exports`（必须 `early_export_requested:true`）。旧 `POST /dashboard/api/instant-exports` 只是旧页签转接，无论 `snapshot_requested` 真假都调用新 early 导出并返回新 URL，不产生旧格式或旧 `instant_exports` 根。旧 `/actions/closeout` 仍固定 409 刷新提示，新前端不调用；可见 `#closeout-btn` 已彻底删除，强制收口及二次确认保留。
- **同一正式计算、同一 writer**：提前表先由共享 `closeout_projection` 在一条 `mode=ro` 主库连接、一个事务中读取所选快照（优先正式冻结，否则最新完整可信）、成员、DETAIL/MODEL、crawl、remote 和结果证据；分类复用正式 DETAIL/MODEL/CRAWL/fingerprint/合同/客户不存在跳过/`effective_page_price_required` 谓词，新增 `classify_early_row_state` 只做只读 A/B/C 视图。A=必要步骤有效且时点/证据一致；C=普通未完成（缺键、pending、claimed、retryable/terminal failed、NO_RESULT、无有效价、过期/失配/解析失败等）；B=`_append_failed_customer_link_rows` 官方失败链接的覆盖行与追加行，被覆盖行最终角色为 B。主事务关闭后才读取招商映射、`CustomerPrewarmStore.open_read_only` 和各归属日 `mode=ro` 状态库；承认不是同一数据库同一时刻，后读变化不回写主快照。
- **C 留空无色，A/B 保留正式结果**：提前表内部用正式 `write_audit_workbook` 原样生成私有 attempt；C 的 writer 输入 rows 只保留 `base_headers` 原值＋通过正式谓词的 `__page_price_*`，`enriched={}`、`record_results[i]=None`；写前硬断言 rows/enriched/record_results/roles 四序列等长。随后只用 `mask_incomplete_rows` 对提前副本按冻结金样的最终列位置清空 C 全部追加列并清 C 数据区填充，不动表头、列宽、字体、对齐、数字格式、筛选、冻结、base 值、writer 原 `=` 公式行为或超链接，也不回写 A/B。工作簿只能有 `summary`、`record_results`，没有 `说明`/`当前结果`/`处理状态`/`未完成原因`/隐藏身份/temp类型/attention；不允许给提前表加 `cell.hyperlink`。
- **同文档价格分布**：正式审批计算核心 `audit_saas_approval_records` 新增可选 `page_price_samples`；正式 finalize 不传，原行为不变。提前表把 A 的正式 records 作为审批对象，另显式传由正式 `build_document_price_distributions` 使用的 A＋合格 C 页面价样本，使 A 的 action、建议、price_check、price_vs_customer_check、reason、evidence、颜色从第一次正式计算起就含合格 C 页价，不能先算 A-only 再由 writer 补格子。B 不贡献；失败/过期/失配/无效 C 的残留正数先清空，不能靠状态让 writer 分布排除。
- **独立 summary**：mask 后按最终角色/最终写入值重算并写回原 writer `summary` 结构。总记录数=A+B+C；通过/人工核查/驳回、高于客户价30%、FOUND/SINGLE、客户价缺失、DETAIL_REQUEST_FAILED、price_check=MISMATCH、价格指数可推送/直接失败/人工覆盖都只统计 A。客户价缺失只含 NOT_PROVIDED、DETAIL_REQUEST_SKIPPED、NOT_FOUND、DETAIL_PARSE_FAILED；DETAIL_REQUEST_FAILED 只计请求失败，不得与缺失重复统计；B/C 不进入任何客户价分类。可选列存在时 0 写 0、不删列；价格指数未启用保留正式文案，输出时间保留 writer 格式。不得复用旧 summary 或 A 以外 enriched/decisions。
- **冻结表头金样**：`config/early_closeout_writer_header_gold.json` 是 `19b5ceb` 正式 writer 的独立表头快照（记录 writer 源 SHA-256 与样例表头 SHA-256）；运行时列常量变化、writer 实际表头变化、两者一起变化、金样缺列/多列/换位/同名重复都 fail-closed。同名 base/追加列必须按最终位置处理，不能按名称查找或差值；mask 清掉的列必须正是金样追加列。
- **R4 `early_closeout_v1` 独立命名空间**：`delivery_namespace.py` 的同一可参数化 R4 生命周期由旧 `instant_audit_export.py` 与 early 共用（旧模块直接调用、无并行实现；旧根、旧提交/登记格式、旧下载字节与错误码不变），包含每日期 export 锁、带 owner 清单的私有 attempt、不可变 record/commit、公开 gate 内 `os.link`、撤销墓碑、隔离恢复、读取重验；新根 `runtime/<date>/early_exports/` 用自己的锁/gate/attempts/commits/revocations/quarantine；旧 `instant_exports`、旧锁/隔离区/v1/v2/恢复/下载按原路径原格式保留（旧隔离区仍 `quarantine/instant_exports/`）；两域共用生命周期但互不扫描/清理。新 key_hash=SHA256(`"early_closeout_v1\0"+raw key`)；request_fingerprint=SHA256(`"early_closeout_v1|date|188605|222|"+key_hash`)；同 raw key 不命中/覆盖旧件。新 record/commit 记 `delivery_format=early_closeout_v1`、`record_results` 布局、原 writer 版本引用、遮罩后 workbook SHA、A/B/C 角色摘要与来源时点；不写正式 manifest、FINALIZED、租约、冻结或 18:00 调度。
- **新下载链与审批门禁**：`GET /dashboard/api/deliveries/early/{id}?date=...` 只读新种类，`verify_early_closeout_delivery` 按新提交校验 schema/kind/format/日期/租户/attempt 路径/撤销/gate/record+commit 原字节/SHA/实际工作簿 SHA/稳定读取，并用冻结表头金样验正式结构与 C 遮罩，不找 progress_snapshot 标记；旧 `/deliveries/snapshot/{id}` 不变。新 `latest_early_closeout_delivery` 只扫新根，页面最新临时表不再取旧件；live payload 保留 `delivery.snapshot` 兼容键但指向新 early，并附 `delivery.early`。
- **审批授权只认真实 FINALIZED 登记**：`formal_action_gate.iter_registered_formal_deliveries(runtime_root, diagnostics=...)` 不建索引，只查受信真实 root 的直接日期目录（严格 YYYY-MM-DD）；普通空日期目录无 `state.sqlite3` 跳过、无关目录忽略。只有 root 本身缺失/不可信/无法解析或枚举才全局 fail-closed；单个候选目录链接/reparse/越界、状态库/表坏、manifest/output/frozen 缺失不可读、摘要不符等只记录诊断并继续，不 yield、不作授权依据、其登记摘要不得直接匹配。只有存在普通状态库、可只读打开且读到本 scope 真实 FINALIZED run 才候选；非 FINALIZED/错 scope/无 run 跳过。对每个有效候选 fresh 调 `verify_final_delivery`，只有 `available is True` 且实际字节 SHA-256 与唯一有效登记严格一致才可匹配；仅无效候选命中仍拒绝，多条有效同摘要仍按歧义拒绝。`require_registered_formal_action_workbook` 在候选抽取、cURL、认证、网络前，用同一打开句柄一次读全字节并前后 fstat 校验长度/身份，SHA 须恰好命中一条有效登记，随后 `load_workbook(io.BytesIO(同一 bytes))` 不再按路径打开，防摘要后换盘。审批/驳回只以数据库真实 FINALIZED 记录和验证过的 workbook_sha256 授权，不靠目录名、文件名、layout、颜色或 `inspect.approval_allowed`。同字节改名/副本可审、编辑或 Excel 重存不可审；临时提前表、无登记旧 legacy_final/历史 review、progress snapshot、formal_final_v2 拒绝；有效登记旧 FINALIZED `record_results` 兼容。仍保留原 F 列颜色规则、只读预览、候选数和清单 SHA-256、准确文件/数量/SHA/动作二次确认、每步写前核验，不触真实接口。
- **API 成功门与前端**：`POST /dashboard/api/early-exports` 只有 HTTP 200 且导出结果经重新验证有效时返回 `ok:true`、`delivery_kind`、`download_url`、`counts`、`workbook_sha256` 和 `attention:"临时提前出表"`；202/失败不得携带成功结果。前端新增保留 HTTP 状态的单次请求 `refreshWithStatus`（旧 `refresh` 调用方不变）；`instantExportClick` 只有 HTTP 200、`body.ok===true` 且受控 early `download_url` 有效才提示成功并只下载一次，202 即使带 `ok:true/download_url` 也不成功、不下载；缺 URL/`ok:false`/错误均不成功。`updateCloseoutUI` 不依赖已删除的 `#closeout-btn`，独立维护强制收口按钮的 operator-context 不可用/运行中/hydration/就绪四态，保留强制收口确认。
