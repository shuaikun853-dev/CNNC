> 本文仅记录 2026-12-21 原始候选版，未涵盖 fix01 后续修复及独立复验。

# CNNC 第一步与 Dashboard v1.3 六项修复：隔离开发自测报告

日期：2026-12-21（Asia/Shanghai）　状态：**已编码、已离线自测；未发布、未部署、未操作生产；部分待人工验收**

## 0. 身份、范围与交付目录

- 本轮客户端可见模型标识只有 `deepseek-flash` 别名；会话未暴露可核实实际后端，不能声称已核实 `DeepSeek-V4.1-Flash-1214`。未修改客户端配置、未切换模型。
- 只读生产参照：`E:\.A中核运维\cnnc-prod-runtime`，核对 HEAD `2eace6c55afb6e8943f065a0f2c4273c73169e74`，除 5 个已跟踪 pyc 外工作树无源码改动。旧开发目录 `cnnc-ops-agent` HEAD 不同且有大量未提交改动，未作为实现基线、未写入。
- 独立副本：`E:\CodexProjects\CNNC_Flash1214_20261221_192833`（无 `.git`、无链接/重解析点；从生产 HEAD 选择性复制 539 个跟踪的文本代码/测试/脱敏文档文件，含调度宿主 `scheduled_process_host.cs`；排除 `data/`、`runtime/`、`.env`、真实业务文件、凭证、日志、缓存、pyc）。基线逐文件 SHA-256、Git blob、大小与复制摘要见交付目录 `baseline_source_manifest.tsv` / `baseline_copy_meta.json`。
- 交付证据目录：`E:\CodexDownloads\CNNC_Flash1214_验收_20261221`。测试临时库、合成工作簿、pytest basetemp、基准库全部在 E 盘；未设置或修改注册表/计划任务，未调用真实认证、门户、模型、爬虫、SQL 或审批入口，未发布/提交/推送。
- 基线差异证据：`baseline_red_replay.txt` 是把最终新增测试在 `E:\CodexData\temp\cnnc-flash1214-baseline-replay`（原始生产 HEAD 的影子副本）上回放得到的真实红测；P0 与 D 在开发前还分别实跑过加载器混装 DID NOT RAISE、增长模块缺失的原始红测。

## 1. 逐包实现与失败证据

### P0　先隔离文件身份（包含 C1 门禁）

- 新增 `app/services/cnnc_file_identity.py`：`inspect_audit_workbook`、`require_legacy_action_workbook`、`bind_workbook_identity`；识别 `legacy_final`、`progress_snapshot`、`formal_final_v2`，检测新布局缺标记、标记冲突、版本/审批策略冲突、混装 `record_results`。
- 改 `scripts/approve_saas_audit_excel.py::load_approve_candidates`、`scripts/reject_saas_audit_excel.py::load_reject_candidates`：加载工作簿后、读取 cURL/构造 `AuthManager` 前调用共享门禁；新快照/新展示表双向拒绝。旧 `record_results` 表继续按精确 `FFFFC7CE` / `FFFFFF00` 临界规则选行，未顺手迁移六位/八位颜色。
- 红证：最终 P0 测试在原始生产影子 `test_legacy_loaders_reject_mixed_legacy_and_v2_layout[approve]` 报 `DID NOT RAISE ValueError`；混装/快照被旧加载器接受并进入 cURL。绿：P0 + 旧审批加载器首轮 33 passed；门禁/金样测试 10 passed。
- 金样：旧表 approve 候选 SHA-256 `36ba99fb…e3cd461d`，reject 候选 SHA-256 `09b2ad18…5227efa`（全值见 `tests/test_cnnc_file_identity_gate.py`）；二次授权错数量/错摘要被拒。六位 `FFC7CE` 回读 `00FFC7CE` 仍是旧 approve 可选、reject 不选，八位 `FFFFC7CE` 才进 reject。
- 风险：无内部标记的纯旧布局仍按历史布局兼容（不要求历史文件补写标记）；启用前须清点真实历史表/登记；已剥离内部标记又改名的伪造文件无法仅凭布局证明来源。新版审批政策未定。

### A　人工重新登录（A1/A2）

- 新增 `app/services/cnnc_login_coordinator.py`：`LoginCoordinator`、`start_or_attach`、`request_foreground`、`restart`、`begin_commit`、`commit_still_eligible`、`mark_state_published`、`record_sync_result`、`reconcile_orphan`、`read_view`；同目录原子状态、短任务锁、lease/进程 create_time/心跳交叉存活证据、attempt/generation/幂等键、9 个状态。
- 新增 `app/services/cnnc_login_launcher.py`、`scripts/cnnc_auth_login_worker.py`；`scripts/cnnc_auth_browser.py` 新增 `--isolated-profile-root`，每次新空 E 盘 Profile，就绪由窗口实际文档状态/标题/文本回执，不复用旧持久窗口；人工填表仍走既有已授权 autofill，不点提交、不绕验证码；成功保留新窗。
- 改 `app/dashboard_api.py`：登录 POST 经协调者，新 `POST /api/cnnc-auth/login/restart`（必须 attempt_id/generation/idempotency_key）、`/login/foreground`，GET 只读展示 `login_task`，保留 operator guard；旧普通登录 60 秒节流不再阻断同任务。`scripts/cnnc_auth_refresh.py` 的 `--login-and-recover` CLI 仅转协调者异步回执，旧阻塞恢复函数仅留作低层/旧单测 seam，不再是 CLI 路径。
- 改 `scripts/cnnc_auth_core.py`：`credential_version`、`current_credential_version`、`publish_manual_token(expected_credential_version, commit_guard, after_state_written)`；provider 锁内 CAS 版本与任务资格；新 `state_version` 只写非秘密元数据。自动/手动刷新、扩展导入/手动发布、迟到失败、cURL 同步、预热恢复均带代际核对/拒绝旧代际；状态已写而同步失败保留 state 并报 CURL_SYNC_FAILED，由 worker 记 PARTIAL。`scripts/dashboard_service_guard.py` 仅 serve 生命周期启动 B 提醒器。
- 锁顺序：维护锁 → provider 状态锁 → 登录任务短锁。等待用户不持维护锁/provider/正式 writer 锁；提交中拒绝重开；旧代际迟到成功/失败均不写回；双击/双页签只一个任务；失联先对账、无权威证据 OUTCOME_UNKNOWN，不自动重发/回滚。
- 红证回放：协调者/API/worker 测试在原始影子因模块不存在 collection error；凭证围栏测试因缺 `current_credential_version` AttributeError。
- 绿测：新增协调者 10、凭证围栏 7、API 4、worker 3 通过（假浏览器仅打印标记与合成 token）；认证既有回归与改动相邻集合实际 368 passed（含新增 7 个围栏测试）。
- 未测/人工：真实 Chrome 窗口、真实人工完成登录、服务重启后原窗口重连/关闭、真实锁屏和 Ctrl+C 资源清理；端口归属/页面未就绪等错误分支有代码路径但未对真实 Chrome 验证。新版真实 worker 的 Chrome 清理若驱动被强杀仍可能留下用户窗口，需人工控窗验收；不把模拟测试当真实登录通过。

### B　Windows 原生提醒

- 新增 `app/services/cnnc_auth_evidence.py::classify_persisted_auth_evidence` 与 `CnncAuthProvider.get_auth_evidence`：只有已持久化的旧凭证 + 终态 `SSO_LOGIN_REQUIRED`/`AT_VERIFY_FAILED` 才 `confirmed_invalid`；有效凭证且 `REFRESHED` 或已验证 `OK` 才 `verified_healthy`；缺凭证、bootstrap、未知、WAF、刷新中、仅同步失败、读损坏均 `indeterminate`，不新增探测。
- 新增 `app/services/cnnc_login_reminder.py`：`LoginReminderCoordinator` 的 episode/claim/SHOWN 回执/有界启动失败 3 次/未知不重弹/稍后/登录入口复核；`LoginReminderService` 仅 `dashboard_service_guard.serve` 启动并持单交互所有者锁。新增 `scripts/cnnc_login_reminder_dialog.ps1` 与 `cnnc_login_reminder_notifier.py`：独立 WPF 窗口，按钮“去重新登录”“稍后处理”，Loaded 后才写 SHOWN；恢复写 dismiss，旧点击令牌失效。`/api/cnnc-auth/status` 只读带 `auth_evidence`/`login_reminder`，前端显示未知/稍后/已发起等，不把未知当失效。
- 红证回放：原始影子缺 evidence/reminder 模块 collection error。绿测：提醒 11 + 生命周期 1 passed；覆盖显示回执丢失重启不重弹、显式创建失败重试、锁屏延后/复核、稍后/关闭同事件不再弹、恢复后再次失效新事件、已有登录任务抑制、去登录复核事件版本再走 A、启动失败留页面不重弹。
- 未测/人工：真实 Windows 桌面上 WPF 窗口的可见性/置顶/焦点、真正锁屏解锁、DWM 回执与用户点击；仅用可注入 notifier/假回执验证。原计划任务/服务注册未改，未实际启动 serve 生命周期。

### C　F 列真实浅黄（C1/C2）

- 新增 `app/services/audit_display_v2.py`：`should_paint_title_not_same`、`validate_f_title_header`、`write_formal_final_v2`、`validate_formal_final_v2_fill`。先由未改的旧 writer 生成业务内容/风险色，再重命名主表为 `record_results_v2`、把所有公式样文本转为显式文本，仅对最终 `NOT_SAME` 的 F 格设固体 `FFFFEB9C`，并嵌 `formal_final_v2` 身份；不产生 `record_results`。
- 改 `app/services/incremental_audit_materializer.py`：`LegacyWorkbookMaterializer` 抽出 `display_version`/`writer_contract_version`/`layout_sheet` 属性（生产默认仍 legacy）；新增 `FormalV2WorkbookMaterializer`、`materializer_for_display_version("formal_final_v2")`，v2 input manifest 摘要、writer 合同、manifest display_version、重开校验、缺清单恢复、缓存复用全部带展示版本；旧缓存不命中，不覆盖旧正式表，篡改会拒绝。普通/强制 finalize 已有 `materializer=` 注入点保持生产默认 legacy，未切生产输出。
- E1 快照写 `当前结果` 时用同一 F 规则：仅 `已完成` 且最终 `NOT_SAME` 涂 `FFFFEB9C`；未完成/中间 NOT_SAME/同款/无结论/技术失败不涂。快照与 v2 双向拒绝旧 approve/reject，旧审批制度未扩权，未定义结构化映射。
- 红证回放：C2 测试在原始影子因 `audit_display_v2` 不存在 collection error；实测调试还发现旧 writer 会把 `=标题` 当公式，v2 转显式文本后重开校验通过。绿测：C2 5 passed，门禁覆盖空标题、超价/风险行 F 黄色、其他风险色/原提示保留、表头漂移拒绝、旧/新输入摘要不同、旧正式字节不变、缺侧车恢复、显示版本/清单不符拒绝、篡改 F 涂色拒绝。
- 未测/需业务决定：真实历史旧表仅做合成金样，未读取生产真实业务表；新版正式表的审批政策（是否永远禁批或另立受控选行规范）无授权，仍待决定；生产默认 writer/审批入口未切换。

### D　客户实际增长观察（独立于旧 LAG）

- 新增 `app/services/customer_growth_watch.py`：`evaluate_customer_growth_watch`、`read_customer_growth_watch`、`read_snapshot_observations`。旧 `saas_flow_diagnostic.evaluate_growth` 未改，旧 LAG/远端统计保持独立。
- 只接受当天上海日、非未来、来源受信、`snapshot_observation_provable is True`、非 partial/failed/drift、客户数非负整数（拒 bool）、带时区 `customer_observed_at`、分页行数/总数/摘要/内容摘要齐全的证据；`unverifiable_total=True` 不否定自洽观察。相同观察去重，同刻不同证据→UNKNOWN，读取损坏/最新采集失败→UNKNOWN。
- 计时：初始基线单列，最近实际增加 `last_increase_at` 只记严格超过此前高水位；确认时长=最新可信观察−计时锚点，满 900 秒 STALLED；最新观察年龄严格大于 600 秒 UNKNOWN（600 秒整仍未过期）；17:00 不清零，18:00 OUTSIDE 撤色；迟到按观察时刻排序重算；旧高水位下降后回到原高位不重置。文案是“截至…已…分钟未观察到客户数新高”，不声称新增客户 ID 为零。
- 红证：开发前模块缺失原始红测；影子回放同样缺模块。绿测：D 10 passed；覆盖 16:50 高→17:05 平=900s、17:12 高→17:24 平+17:27 无新观察仍 720s/有新观察才 900s、600/601 秒边界、下降回原高位、基线 vs 实际增加、17/18 点、bool/负/无时区/来源不明/未来/冲突/迟到/损坏/最新失败/零计数等。
- 未测/风险：真实生产历史快照的 `source_label` 若有不一致或字段漂移会保守 UNKNOWN，启用前需清点；本离线未读真实库。

### E1　立即出表

- 新增 `app/services/instant_audit_export.py::create_instant_snapshot_export` 与 `/api/instant-exports`（独立 operator-guarded POST，同步 200；`snapshot_requested` 必须显式 true；仅上海今天；不接受路径/租户/任意动作字段）；旧普通 `/api/actions/closeout` 409 `CLOSEOUT_UI_UPDATE_REQUIRED`，不触发长任务。新主按钮 `#instant-export-btn`（旧 `#closeout-btn` 仅留隐藏兼容/旧 JS 单测 seam，旧 POST 被拒）；强制收口与远端任务重导出保留。
- 服务先取得导出锁（等待 2 秒，超时 429，不排队无限），检查当日幂等键/请求指纹；sqlite `mode=ro` 只读打开，单读事务内选冻结集合优先、否则最新完整可信快照（不构造 DailyAuditStore、不初始化写库、不冻结）；捕获成员/重复序号/当次行 JSON/阶段指纹/业务键后立即关闭连接/释放读事务，再渲染。空可信快照可生成真实 0 行表；无可信集合 409，不产生假空表。
- 新增 `app/services/audit_deliveries.py` 与 `/api/live`、`/api/deliveries/{formal|snapshot}/{id}`：登记文件 `runtime/<date>/instant_exports/registry/<export_id>.json`（唯一 export_id、幂等键摘要、成员来源 id、capture_sha256、阶段/来源/客户指纹、reason_counts、workbook_sha256 等）；写 `说明` + `当前结果`，文本公式样标题强制 data_type=s，空值留空不补零，状态列“已完成/未完成”+真实原因，行数/列数重开核对；先 tmp、再校验摘要、原子改名为最终文件，再原子登记；超时/磁盘失败/未登记文件不能下载，超时无后台迟发。30 次连续/双页签/模拟 writer 中源提交点行不变、不混版。
- 红证：原始影子 collection error；绿测：E1 7 passed（含零行 vs 无快照、缺失 MODEL 真原因、同提交点跨 writer、磁盘失败/超时不发布登记、幂等重试、快照浅黄只涂完成行、表头漂移校验）+ API 1 passed（受控 POST/令牌/422/200 重放/同字节下载/错 ID 404）。
- 性能（`scripts/benchmark_instant_export.py`，真实结果存交付 `performance_instant_export_600x30.json`）：600 行 × 18 列 × 600 链接、全完成、SQLite+openpyxl 合成数据。冷启动 557.245 ms；连续 30 次 min 626.110 / median 854.435 / P95 1197.128 / max 1202.419 ms、失败 0/30=0%；双页签并发两个不同幂等键均成功，延迟 1694.283 与 804.746 ms；模拟 writer 在渲染中提交 601 行新版本，本成品仍为原 600 行、原 snapshot_id，writer提交成功无混版，耗时 958.307 ms。冷启动均值阶段耗时有 capture/render/reopen+hash/register 明细在 JSON。服务器端实测 P95 约 1.20 秒，低于 5 秒目标；未包含真实浏览器网络/下载落盘/Excel 应用打开耗时，不代表生产 10K 规模。
- 未测/人工：真实 Chrome 点击下载、可见性/焦点恢复、真实 Excel 打开大表、生产实际规模/设备 IO；界面级验收需人工在隔离实例完成，不能用截图替代哈希/锁/登记证据。

### E2　18 点交接

- 新增 `app/services/closeout_handoff.py::CloseoutHandoffStore`（`register_due`、`claim_for_closeout`、`finish_after_child`、`mark_opportunities_exhausted`、`read_view`、`phase_budget_decision`）及 CLI `scripts/closeout_handoff.py`；改 `scripts/run_incremental_price_audit_scheduled.ps1`，仅 `EnableRemoteWrites` 的实际生产（非 Preview/shadow）宿主调用。
- 启动前按实际参数/剩余宿主/距18点/退出宽限/落盘余量缩减 tick，临界不足 `CRITICAL_BUDGET_DEFERRED`。子进程返回后宿主重读实际时间，跨点补登记 PENDING 并在剩余预算追加 closeout；18点已启动撞 writer 时只对 `exit0 + OTHER_WRITER_ACTIVE` 做至多 3 次有界重试；exit0/SKIPPED/已登记不算完成，只有 FINALIZED 校验才 DONE；非零/人工->BLOCKED，未知/崩溃无权威证据->OUTCOME_UNKNOWN，不自动重放；lease 过期还要 OS writer 锁/正式状态交叉核对；20:35 最后机会、20:36 后 BLOCKED/人工，不跨日。
- 红证：原始影子 `test_host_natural...` 在 17:57 tick 实际预算仍 720（`assert True and 720 < 720` 失败），宿主未交接；影子纯模块 collection error。绿测：E2 8 passed + 真实 PowerShell7 宿主/假 CLI 2 passed（自然17:57跨18:02无18点事件入队/跑一次closeout；18:00 writer冲突1+3次有界重试，handoff 保持 WAITING 非 DONE，attempt_count=4）。既有调度频率/操作离线回归 30 passed（最终合并套件中 `test_scheduler_frequency_simulation.py` + `test_incremental_audit_operations.py` 全量通过）。
- 未测/人工：真实 Task Scheduler、真实机器挂起/重启/进程硬杀、真实人工/其他 writer 窗口；本任务从未改注册表/计划任务、未运行真实生产调度/收口。宿主被终止或机器停机只能依赖后续合法唤醒，无法保证即时。

### F1/F2　实时看板与统一前端同步

- 新增 `app/services/dashboard_live.py::build_live_payload`（本地只读、3秒 next_poll、稳定 revision）、`customer_growth_watch` 整合；`/api/live` 严格 date/无未知参数/范围，`no-store`；实时 `customer/saas/growth_watch/writer/closeout/handoff/delivery` 同响应，旧 summary/旧 LAG/SaaS Flow 独立。
- 交付验证 `app/services/audit_deliveries.py`：正式表核对 FINALIZED、冻结 ID、登记摘要、manifest/workbook 实际 SHA-256、范围/日期、行数/模式/完整性警示，侧车/文件缺一/篡改即不可用；快照独立校验登记、身份标记、真实路径与哈希。下载按类型+不透明 ID 校验真实路径并重开同一文件读字节复核哈希，不接受任意路径；同大小替换使缓存失效（测试用字节翻转与 1 次 cache miss）。`revision` 不纳入请求时间或连续跳动秒数，纳入状态/时效边界/新观察/阶段/writer/交接/文件校验变化；实测同状态 17:27→17:28 revision 不变，新观察、17:34:01 过期、18:00 状态边界 revision 变。live 读前后 state哈希不变，writer 仅 OS 锁 inspect。
- 改 `app/static/dashboard/app.js`：`createLiveSyncController` 可见约3秒轮询、隐藏停调度、visible/focus/online/pageshow 合并补取一次、请求进行中只标记一次、跨日/旧代际响应忽略、超时/失败保留最后值并标“已过期、无法判断”、有界退避、304 仅连接时间；新增 `liveFactsView`/`renderLiveFacts`（连接、业务数据观察时刻、文件校验分开，正式/快照入口分开），旧 summary/current 细节仍保底刷新；旧诊断面板独立 DOM/状态不覆盖客户。新增 `updateInstantExportUI`/点击同步出表并在成功200后只导航服务端返回的受控下载 URL，不把202/超时当成功。快照完成正式表存在时页面同时显示正式表优先入口并允许显式另取快照；正式完成不再隐藏新快照按钮。旧 `#closeout-btn`隐藏兼容不绑定可见主操作。
- 红证：原始影子无 live/交付模块、无增长模块；新增 JS 测试在旧前端无 controller 也会失败（回放未执行旧影子 JS，只做 Python 红证）；实现后新增及既有 JS 全部通过。
- 绿测：F1 live 4 passed（含 F2 文件哈希/同大小篡改/独立下载）；新增前端行为在 `tests/js/run_dashboard_js_tests.js`，最终 `node` 344 checks ok / 0 FAIL / ALL PASS，包含旧 304/隐藏恢复/旧 LAG文案/旧审批边界回归 + 新 live facts三态、3秒节奏、双标签合并、跨日旧响应忽略、隐藏暂停、304只更新时间、失败保留值/有界退避、提醒/登录任务视图。
- 未测/人工：真实浏览器可视性/断网/唤醒事件、真实下载落入磁盘/Excel 打开、实际网络端到端 5秒观感；JS 测试为可注入定时器/假响应，无浏览器自动化截图，不把其当真实 UI 验收。

## 2. 最终实测汇总（可复核）

- **Python 最终组合套件**：`final_selected_python.xml`（报告目录）记录 `tests=1277, failures=0, errors=0, skipped=1`，pytest 实际输出 **1276 passed, 1 skipped, 1 warning in 365.37s**。唯一 skip 是既有 `test_same_product_release.py::test_deployment_whitelist_covers_every_release_file`（隔离副本未带可选发布白名单，`pytest.skip` 既有逻辑，不是修复项失败）。Warning 为本机 requests/urllib3 依赖兼容及 Starlette TestClient 弃用提示，非断言失败。
- 该组合包含：本轮 15 个新增 Python 文件（89 passed，其中真实 PowerShell 宿主 2 个）、旧 approve/reject、认证相关 24 文件、C/物化/收口/快照 9 文件、Dashboard/诊断/动作/API/状态 10 文件、旧调度 2 文件、上下文文档预算。命令与文件清单见 `TESTING.md` 第 12 节及报告目录 `final_selected_python.xml`；未把重复运行相加冒充更大总数。
- **JS**：`node tests\js\run_dashboard_js_tests.js` → exit 0，344 个 `ok -`、0 FAIL、`ALL PASS`。证据：`final_js_console.txt`。
- **PowerShell7 解析**：`run_incremental_price_audit_scheduled.ps1` 与 `cnnc_login_reminder_dialog.ps1` 解析无错（PSScriptAnalyzer 未安装，只做真实 parser）。
- **E1 性能**：见上及 `performance_instant_export_600x30.json`；P95 1197.128ms≤5s，max1202.419ms≤10s，连续失败率 0，两个并发均成功，模拟 writer 无混版。
- 最终组合测试后再次清理了测试在隔离副本内临时生成的 `data/`、`runtime/`（仅本轮协调者/预热暂停产物），当前副本无 `.git`、无运行数据/真实业务文件/凭证/缓存。没有发布、提交或推送任何内容。

## 3. 回滚依赖与发布建议

- 本次仅隔离副本，不存在已发布内容可回滚；如果未来单独批准发布，必须按“先兼容读端/文件保护，再写端，再新显示，最后 UI/调度切换”的依赖顺序，不在本任务执行。
- 不能只回滚到旧普通 closeout UI 或旧无门禁审批脚本：新快照/v2 的存在要求读端继续保留 `cnnc_file_identity` 等拒绝门禁；旧普通 closeout POST 已退役，回退前先确认没有旧页客户端可误触长收口且运维保留强制/CLI。
- 在途与持久数据：`cnnc_login_coordinator` 的 attempt/generation/lease 元数据、`closeout_handoff.json` 未消化 PENDING/WAITING 意图、即时快照登记/工作簿和正式收口文件不得删除/回滚到无消费者版本；回滚不得清用户窗口、认证/登录成功窗口、历史文件、锁或审计记录。
- 回退 A 认证发布协议前确认没有旧登录 worker 仍在运行；回退 B 前停止提醒新入口但保留单所有者/旧事件去重，不能重复弹；回退 E2 前先消化或明确人工接收所有未结交接意图，不能回退为无消费者导致丢 18 点机会；回退 E1 前保留已生成快照及身份门禁，正式表仍走原 FINALIZED 单 writer/完整性门禁。
- 所有路径在 E 盘隔离副本与 E 盘证据目录；回滚演练如需执行应另建独立副本/另外授权，不用生产试验。

## 4. 仍需业务决定 / 人工验收 / 未发布

1. **新版审批规则待决定**：新快照与 `formal_final_v2` 目前 approve/reject 双向拒绝；是否永久禁审批，或另立受控选行规范/字段映射/人工处置来源，必须业务明确决定并单独实现、测试、审批后启用。旧正式表历史规则保留，不能把 NOT_SAME 自行解释为驳回。
2. **待人工验收（未测不等于通过）**：真实 Windows 原生 WPF 提醒的显示/焦点/锁屏解锁/回执；真实 Chrome 手工登录、新窗口保留/取消隔离/异常中止清理；真实服务重启/任务宿主机重启/硬杀/并发网络异常；真实浏览器可见性/联网/唤醒/下载落盘；真实 Task Scheduler IgnoreNew/真实 writer 冲突/20:35 兜底；真实生产规模延迟与 IO。都只做了离线模拟/单测，未在真实桌面、真实认证或生产运行。
3. **未发布**：无 commit/push、无注册表/计划任务变更、无服务停启、无生产认证/业务入口调用；生产默认 writer/审批/输出/调度开关未切，隔离副本外未写源码。启用生产需另立发布清单、备份/回滚审批、数据清点（历史文件/登记/`source_label`）与人工验收。
