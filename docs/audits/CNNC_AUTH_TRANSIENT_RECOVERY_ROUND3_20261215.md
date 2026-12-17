# CNNC 认证异常恢复机制 — 第三轮全量定向修复交付报告（2026-12-15）

- 修复工作树：`E:\.A中核运维\cnnc-auth-transient-recovery-20261214`
- 分支：`fix/cnnc-auth-transient-recovery-20261214`
- 修复前 HEAD：`f18645d70c3c20f5dad16db9242e7dc5ae82fc37`
- 修复后 HEAD：`f18645d70c3c20f5dad16db9242e7dc5ae82fc37`（**未提交、未推送**；全部为工作区修改 + 9 个新增测试 + 本报告）
- 生产工作树：`E:\.A中核运维\cnnc-prod-runtime`（`fix/cnnc-new-portal-auth-20261207`，HEAD 同上，**全程未修改/未触碰**）
- 结论：**AUTH-01 至 AUTH-11 全部关闭；READY_FOR_INDEPENDENT_AUDIT**（详见 §5；不自行宣布审计通过）

## 1. 缺陷关闭表

| 编号 | 级别 | 修复结果 | 新增测试 | 回归结果 |
|---|---|---|---|---|
| AUTH-01 | P1 | 已修复（退出码 1/5/未知→瞬时；2/4 保持人工登录；900s 冷却后重启） | `test_cnnc_auth_harvest_exit_recovery.py`（7） | 7 passed + `autorenew` 25 passed |
| AUTH-02 | P1 | 已修复（STATE_MISSING/READ_ERROR/INVALID 分类；读取失败原文件 SHA 不变、Token 不丢；不误判登录） | `test_cnnc_auth_state_integrity.py`（13） | 13 passed |
| AUTH-03 | P1 | 已修复（认证链路 OSError→CnncAuthError 瞬时状态；DETAIL 停止+try 退款+下轮恢复） | `test_cnnc_auth_detail_refund.py`（2）+ state 写测试 | 2 passed + DETAIL 集成 |
| AUTH-04 | P2 | 已修复（冷却期内保留原失败时间/状态；cURL 新 Token 正常更新；恢复后清理失败证据） | `test_cnnc_auth_cooldown_recovery.py`（AUTH-04 段） | 见 AUTH-05 |
| AUTH-05 | P2 | 已修复（任意时间戳 0..900；未来回拨安全诊断+过期；多进程冷却） | `test_cnnc_auth_cooldown_recovery.py`（38） | 38 passed |
| AUTH-06 | P2 | 已修复（已知 CnncAuthError 保留 status；WAF 412 保留；已确认 SSO 不被网络异常清除；未知异常瞬时） | `test_cnnc_auth_preflight_status.py`（9） | 9 passed |
| AUTH-07 | P2 | 已修复（State 分类单一权威；Provider/Dashboard/Closeout/Prewarm/runtime 一致；OC 交换按根因拆分） | `test_cnnc_auth_status_consistency.py`（28） | 28 passed |
| AUTH-08 | P2 | 已修复（严格 `is_access_token` 提取；损坏 Token 不发布；verify 失败落 AT_VERIFY_FAILED；有效 Token 不被坏 cURL 覆盖） | `test_cnnc_auth_at_format_validation.py`（18） | 18 passed |
| AUTH-09 | P2 | 已修复（瞬时认证故障只停当前 pass；durable pause 仅人工状态；后续 Tick 自动重查恢复） | `test_customer_prewarm_auth_recovery.py`（47） | 47 passed；scan_cli/auth_pause/auth_outage 关联回归通过 |
| AUTH-10 | P3 | 已修复（preflight/refresh 统一安全诊断；未知异常定位+异常链；state/ledger/日志不泄密；sink 故障不掩盖原异常；锁安全写诊断） | `test_cnnc_auth_diagnostics.py`（17） | 17 passed |
| AUTH-11 | P3 | 已修复（TESTING.md 命令/计数/新文件；runbook 同步；本交付报告；计数互斥不重复） | `tests/test_context_documents.py` | 5 passed；`git diff --check` 干净 |

**原有测试未删除/未弱化**：6 个被改写的 `test_*` 均为审计明确要求修正的错误契约（exit 5 人工登录、verify 失败仍健康、OC_EXCHANGE_FAILED Dashboard/Closeout 冲突、deadline durable pause 等），新断言均更强；其余原有测试保持原样通过。
第三轮新测试对冻结基线（HEAD+round-2）为 **RED**：Lead 冻结副本 P1 三文件 15 failed/4 passed；auth-repro 冻结副本全部第三轮新文件 57 failed/35 passed/2 collection errors（新符号）；AUTH-04/05/06/07/08/10 基线缺陷均独立 REPRODUCED（`E:\_zcode_tmp\auth-repro\ROUND3_BASELINE_REPORT.md`）。

## 2. 逐项修复详情

### AUTH-01 浏览器 Harvest 退出码（P1）
- 根因：`_default_harvest` 仅特殊处理 exit 2/4，其余（含 1=Chrome/CDP 启动失败、5=HARVEST_TIMEOUT、未知非零、exit 0 无 OC）落入 `OC_NOT_CAPTURED`；`get_status/login_required` 与 Outage 分类把 `OC_NOT_CAPTURED` 当死凭证 → 瞬时故障被持久化成人工登录。
- 文件：`scripts/cnnc_auth_core.py:512`（`_default_harvest`）、`:933`（失败状态保护）、`app/services/cnnc_auth_outage.py:53`。
- 修复前：exit 1/5/7 → `OC_NOT_CAPTURED`，`login_required=True`，冷却后仍需人工处理。
- 修复后：exit 1 → `BROWSER_START_FAILED`；exit 5/未知/exit0 无 OC → `AUTH_RETRY_FAILED`（安全诊断含 `exit=N`，不回显 stderr）；exit 2/4 → `SSO_LOGIN_REQUIRED`（不重试）；失败落 `last_failure_at` 进入 900s 冷却，冷却后浏览器可重新启动并发布；`OC_NOT_CAPTURED` 仅保留旧 state/历史兼容的人工语义。
- 测试：`tests/test_cnnc_auth_harvest_exit_recovery.py`（exit1/5/7/0/2/4、冷却重启、stderr 秘密不落盘）；更新 `tests/test_cnnc_auth_provider_autorenew.py` case20（exit5 不再断言人工登录）与 case22。
- 证据：RED 4 failed/2 passed → GREEN 7 passed；基线独立复现 exit 1/2/3/4/5/7/130 全 `login_required=True`。

### AUTH-02 state 读取失败不得覆盖 Token（P1）
- 根因：`_read_state()` 把文件不存在/PermissionError/OSError/UnicodeDecodeError/JSON 损坏/非对象全折叠为 `None`；`_mutate_state_locked` 用 `{}` 写失败状态，覆盖有效 Token。
- 文件：`scripts/cnnc_auth_core.py:806-931`（`_read_state`/`_state_read`/`_StateRead`/`_require_readable_state`/`_atomic_write_state`/`_write_state_checked`）、`:933`（失败 mutator）、`:1372`（preflight）、`:1670`（get_status）、`:1466`、`:1131`。
- 修复前：读取 PermissionError（写可用）时 preflight 将 433B 有效 state 重写为 356B 无 token 失败 state；JSON 损坏/UTF-8 非法/非对象同样被覆盖；`get_status` 显示 SSO_LOGIN_REQUIRED。
- 修复后：显式区分 `STATE_OK / STATE_MISSING / STATE_READ_ERROR / STATE_INVALID`；READ_ERROR/INVALID 时 `_require_readable_state` 记录安全诊断（日志+ledger）并抛瞬时 `CnncAuthError(AUTH_RETRY_FAILED)`，**绝不写 state**；`get_status` 返回 `AUTH_RETRY_FAILED/login_required=False`，`last_error` 含 STATE_READ_ERROR/STATE_INVALID；MISSING 保持首次初始化；写入走临时文件+fsync+原子替换，失败清理 tmp、保留旧文件，并转 `CREDENTIAL_PUBLISH_FAILED`（保留 cause）。
- 测试：`tests/test_cnnc_auth_state_integrity.py`（真实文件+Windows share=0 独占句柄实现真实 PermissionError；定向 `Path.read_text` 读拒绝而写可用；JSON 损坏、UTF-8 非法、非对象、坏 state+可用 cURL 不静默修复；MISSING 初始化；tmp open 失败、os.replace 失败、SHA/字节不变、无半成品、恢复后可继续）。
- 证据：RED 9 failed/2 passed（+增强 3 项）→ GREEN 13 passed；基线独立复现 Token 被抹除（433B→356B/257B）。

### AUTH-03 认证链路 OSError 绕过 DETAIL 退款（P1）
- 根因：`get_access_token()` 引导写 state、`_mark_verify_ok` 写 state、刷新锁 I/O 可抛裸 OSError；`_detail_worker` 只捕获 `CnncAuthError`，原始 OSError 被 workflow 当普通行失败消费 attempt，连续 3 Tick → TERMINAL_FAILED。
- 文件：`scripts/cnnc_auth_core.py:262`（`_process_lock` I/O→CnncAuthError）、`:886-931`、`:1618`（ensure_valid）、`:1466`、`app/services/incremental_audit_runtime.py:1675`（`_detail_worker` 传播链检查）、`app/workflows/incremental_price_audit.py`（未改；走既有 auth outage 退款）。
- 修复前：2 行 DETAIL + cURL Token + state 写失败 → t1 PENDING_RETRY attempts=1、MODEL 跑 2 行；t2 attempts=2；t3 TERMINAL_FAILED。
- 修复后：state 写/锁 I/O → `CnncAuthError(CREDENTIAL_PUBLISH_FAILED/AUTH_RETRY_FAILED)` 且保留 `__cause__`；`_detail_worker` 包装为 `CnncAuthUnavailable(status)` → workflow 停止 sweep、refund attempt、tick FAILED；不把写入失败当成功（不返回 token）。
- 测试：`tests/test_cnnc_auth_detail_refund.py`（完整 2 商品 Tick：首轮只尝试 1 行、0 次 DETAIL 请求、attempts=0、elapsed=0、无 tmp；恢复后下一 Tick 两商品 SUCCESS、attempts=1、无重复领取/退款）+ 锁目录真实 PermissionError 转 CnncAuthError；`state_integrity` 写失败测试。
- 证据：基线独立复现 3 Tick 终态（`auth-repro`）；当前 2 passed；Phase A 门禁 381 passed。

### AUTH-04 冷却依据被 preflight 重复失败刷新（P2）
- 根因：`_failure_mutator` 每次失败都把 `last_failure_at=now`，冷却期内重复 preflight 失败把约 800s 剩余重置为 900s；瞬时失败还会覆盖已持久化 SSO。
- 文件：`scripts/cnnc_auth_core.py:933`（`_failure_mutator` 保护规则）、`:995`/`:1026`（effective 状态）、`:1372`（preflight）、`:1131`（refresh 异常上抛 effective）、`:1884`（verify 成功清理失败元数据）。
- 修复前：100s 前失败，重复 preflight 后 last_failure_at 每次刷新、cooldown 899.99s；SSO 被 cURL PermissionError 瞬时失败覆盖为 AUTH_RETRY_FAILED。
- 修复后：冷却期内保留原 `last_failure_at/last_status/failure_type`，仅追加 `last_error/last_attempt_at/failure_count`；瞬时冷却期内确认人工失效则升级状态但保留原起算点；已确认人工状态不被瞬时异常降级；冷却过期后新失败才重建起算点；成功发布/刷新/verify 清理失败字段；cURL 新 Token 引导在冷却检查之前，正常更新不被阻断。
- 测试：`tests/test_cnnc_auth_cooldown_recovery.py`（AUTH-04 段：100s 前失败重复 preflight 保持 800s；瞬时失败不清 SSO；过期后刷新；升级不延长；新 cURL 恢复；verify 成功清理元数据）。
- 证据：RED 3 failed/33 passed（另有清理项 RED 1）→ GREEN 37/38 passed；基线独立复现 cooldown 899.99 与 SSO 覆盖。

### AUTH-05 系统时钟回拨/未来时间戳冷却超 900s（P2）
- 根因：`max(0, 900 - (now-epoch))` 在未来时间戳时 >900（未来 1h≈4500s，未来 100000s≈100899s）。
- 文件：`scripts/cnnc_auth_core.py:84`（`COOLDOWN_CLOCK_SKEW_TOLERANCE_SECONDS=30`）、`:1334`（`_sso_cooldown_remaining_seconds`）。
- 修复前：未来 1h → 4499.997s。
- 修复后：未来偏差 ≤30s 按 elapsed=0 封顶 900s；>30s 视为时钟异常，安全告警并视为冷却过期（0），确保 900s 内可靠结束；任意输入结果 ∈[0,900]；时间戳损坏=0；`SSO_RETRY_COOLDOWN_SECONDS=900` 未改；多进程失败共享 state 冷却生效。
- 测试：`tests/test_cnnc_auth_cooldown_recovery.py`（正常/刚失败/即将结束/已结束/多组偏移/未来 1h+诊断/回拨/小偏差/损坏时间戳/非冷却状态/多进程 subprocess 冷却）。
- 证据：RED 12 failed/19 passed（4500/905）→ GREEN 38 passed。

### AUTH-06 preflight 外层捕获丢失已知认证状态（P2）
- 根因：preflight 外层 `except Exception` 把已知 `CnncAuthError` 一律改写成 `AUTH_RETRY_FAILED`；WAF 412 与已持久化 SSO 被降级/清除。
- 文件：`scripts/cnnc_auth_core.py:1372-1465`（preflight 分支）、`:1026`（effective 异常）。
- 修复前：WAF 412 → return AUTH_RETRY_FAILED、state AUTH_RETRY_FAILED；SSO + 网络异常 → AUTH_RETRY_FAILED/login_required=False。
- 修复后：CnncAuthError 保留原 status（WAF 412 独立、deadline 等保留）；已确认人工状态被保护规则保留且 preflight/refresh/ensure_valid 抛出 effective 状态，Dashboard/Closeout 同结论；未知程序异常仍 AUTH_RETRY_FAILED（不误判人工登录）；6h 缓存内零额外网络请求。
- 测试：`tests/test_cnnc_auth_preflight_status.py`（WAF、冷却后 WAF、业务 412 冷却、SSO+网络/URLError、已知 transient、TypeError+秘密、未知不清 SSO、缓存零请求）；`status_consistency` 新增 refresh/ensure_valid effective 状态测试。
- 证据：RED 失败（基线独立复现 WAF/SSO 降级）→ GREEN 9 passed + consistency 28 passed。

### AUTH-07 状态分类单一权威与 OC_EXCHANGE_FAILED 冲突（P2）
- 根因：`get_status.login_required` 手写集合漏 OC_EXCHANGE_FAILED/WAF_CHALLENGE_FAILED；Closeout 用另一套死凭证集合 → Dashboard 无需登录、Closeout auth/WAITING_USER；`OC_EXCHANGE_FAILED` 混装网络/5xx/非 JSON/业务失败。
- 文件：`scripts/cnnc_auth_core.py:195-296`（`AuthStatusClass`/`HEALTHY|MANUAL|TRANSIENT|COOLDOWN` 集合/`classify_auth_status`/`requires_manual_login`）、`:1670`（get_status）、`:613`（`_default_exchange` 根因拆分）；`app/services/cnnc_auth_outage.py:53,84-112`（委托共享分类）；`app/services/incremental_audit_runtime.py:184,1572`（preflight 决策复用分类）；`scripts/customer_prewarm_scan.py:287-346`；`app/dashboard_api.py:804,825`。
- 修复前：OC_EXCHANGE_FAILED login_required=False vs Closeout auth/WAITING_USER；WAF_CHALLENGE_FAILED 同样冲突；网络/5xx/非 JSON 全部 OC_EXCHANGE_FAILED；短 AT 被交换接受。
- 修复后：唯一权威四维分类（manual/transient/pauses_business/auto_recover）；Provider/Dashboard/Closeout/Runtime/Prewarm/Dashboard 导入端点全部复用；OC_EXCHANGE_FAILED 保留旧业务含义（非重试 4xx、success!=true、无有效 AT → 人工重登），瞬时根因（5xx/408/429、网络、非 JSON、响应结构非对象）→ AUTH_RETRY_FAILED；短 AT 拒绝。
- 测试：`tests/test_cnnc_auth_status_consistency.py`（16 状态矩阵驱动 Provider/Closeout/Runtime wrapper、OC_EXCHANGE 全调用方、交换根因拆分、Prewarm gate 全分类矩阵、refresh/ensure_valid effective 状态）+ `tests/test_auth_outage_attempts.py`（词表）、`autorenew` case22。
- 证据：RED 基线一致复现（login_required=False vs auth/WAITING_USER）→ GREEN 28 passed + outage/autorenew 61 passed。

### AUTH-08 损坏/不完整 Token 被标记正常登录（P2）
- 根因：cURL 引导与 `_bootstrap_available` 用 `AT_RE.search` 接受短/截断 Token；verify 失败只返回状态不落盘，state 仍 CNNC_AUTH_OK；`browser_at` 只按旧正则放行。
- 文件：`scripts/cnnc_auth_core.py:114`（`_extract_valid_access_token`）、`:1466`（get_access_token）、`:1860`（_bootstrap_available）、`:1174`（browser_at 严格校验）、`:1372`（verify 失败落 AT_VERIFY_FAILED）、`:613`（交换严格校验）。
- 修复前：AT-{WEB}:trunc / AT-abc / AT-1234567890 被发布且 CNNC_AUTH_OK；verify False 后 state 仍 CNNC_AUTH_OK；无效 browser_at 直接发布。
- 修复后：所有提取点严格 `is_access_token`（前缀/长度 20..200/无空白引号分号）；损坏片段不写 state、不标 OK、按瞬时 `AUTH_RETRY_FAILED`（非人工登录）处理；`_bootstrap_available` 与 get_access_token 同规则（合法=True / 损坏或读错=None / 无 AT=False）；已有有效 Token 不被坏 cURL 覆盖；verify False 持久化 AT_VERIFY_FAILED 并返回，Dashboard 不再健康；正常新门户 Token 流程保持。
- 测试：`tests/test_cnnc_auth_at_format_validation.py`（不完整前缀/长度/空白/分号/空/截断/合法/坏 cURL+旧 Token/verify 失败/browser_at 回退/`_bootstrap_available` 一致性）；更新 `autorenew` case21。
- 证据：RED 12 failed/6 passed（基线独立复现发布+OK）→ GREEN 18 passed。

### AUTH-09 Prewarm 瞬时认证异常触发持久暂停（P2）
- 根因：`customer_prewarm_scan` 捕获任意 `CnncAuthError` 就 `_arm_pause_from_auth_state()`；`_cnnc_auth_read_gate` 对 deadline/缺失/损坏也 durable pause；`cnnc_auth_core._record_failure_event` 在 deadline 时写 durable pause → 同业务日后续 Tick 永不再检查认证。
- 文件：`scripts/customer_prewarm_scan.py:87-163`（detail fetcher 分类）、`:166-215`（recovery 分类）、`:287-346`（gate）、`:719-725`（summary 双字段）；`app/services/customer_prewarm_auth_pause.py:97-115`（`active`/`durable_active`/`_latch_active`）；`scripts/cnnc_auth_core.py:1079-1109`（移除 deadline→durable hook）。
- 修复前：瞬时 AUTH_RETRY_FAILED/DEADLINE/缺失/损坏均 arm durable；后续 Tick 被 `active()` 直接 blocked，不重查；gate 对持久化 SSO fail-open。
- 修复后：仅 manual（6 状态 + 401/3333）arm durable；瞬时只 `defer()` 当前 pass、不写 pause/墓碑，下一 Tick 重查并自动恢复；状态缺失/不可读/损坏只阻断当前 pass、不写 pause/不覆盖 state；gate 复用共享分类，manual/未知非空 fail-safe arm，transient/healthy 允许；summary 区分 `cnnc_auth_blocked` 与 `cnnc_auth_pause_armed`。
- 测试：`tests/test_customer_prewarm_auth_recovery.py`（47：当前 Tick 停止/无 durable/后续重查/恢复/真正 SSO 持久暂停/401/矩阵/不可读/缺失/detail+recovery 分类）；更新 `test_customer_prewarm_scan_cli.py` 错误契约、`test_customer_prewarm_auth_pause.py` durable_active、`test_auth_outage_attempts.py` deadline 不再 durable。
- 证据：RED 40 failed/93 passed → GREEN 133 passed（Lead 独立复跑 133 passed）；AUTH-07 一致性 gate 矩阵 28 passed。

### AUTH-10 未知异常安全诊断与诊断通道故障隔离（P3）
- 根因：安全诊断只覆盖 preflight；refresh 的 TypeError/AttributeError 原样传播且不记录；`_record_failure_event` 把 `str(exc)` 原样写 state/ledger。
- 文件：`scripts/cnnc_auth_core.py:114`（helper chain/tb）、`:313-345`（`_safe_exception_diagnostics`）、`:1030-1090`（failure ledger/state 安全）、`:1131-1172`（refresh 统一边界，锁安全）、`:1372`（preflight 同机制）、`:1715`（publish 安全日志）。
- 修复前：refresh 未知异常裸传播、state/ledger 无记录；已知异常消息原样含 secret 进 state/ledger。
- 修复后：preflight/refresh 统一安全诊断（类型链+cause 类型+最近 4 帧，绝不用 `str(exc)`/异常参数）；refresh 未知异常归 AUTH_RETRY_FAILED（不误判人工登录）、保留 `__cause__`、落 state+ledger+日志（锁外走取锁入口，避免无锁 RMW）；state/ledger/日志/异常文本均不含敏感测试串；ledger/logger 失败只告警不掩盖原异常；`failure_count` 有界计数与诊断长度上限；publish 路径日志/ledger 故障不掩盖成功。
- 测试：`tests/test_cnnc_auth_diagnostics.py`（17：TypeError/AttributeError/RuntimeError × harvest/verify/preflight、state 读未知异常、已知异常秘密、ledger 目录真实 I/O 失败、ledger+logger 双失败、curl 同步安全日志、publish ledger 失败、重复有界计数、锁安全诊断）。
- 证据：RED 9 failed/6 passed（基线独立复现裸异常+秘密落盘）→ GREEN 17 passed。

### AUTH-11 文档与交付记录（P3）
- `TESTING.md`：新增第三轮认证回归命令（22 文件：原 12 + 第 2 轮 1 + 第 3 轮 9）、受影响集成命令（5 文件）、带日期且互斥的计数表、新增文件清单与命名提醒（`*token*` 被 .gitignore 忽略）。
- Runbook：`docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md`（AUTH-09 两类暂停/缺失自动恢复/手动解除边界）、`docs/runbooks/STEP_1_PRICE_AUDIT.md`（瞬时认证异常停止+退款但不要求人工登录）。
- 交付记录：本文件；`AGENTS.md` 无跨步骤总规则变化，未改。
- 验证：`tests/test_context_documents.py` 5 passed；`git diff --check` 干净；无新增真实密钥/Token/Cookie。

## 3. 测试结果（全部为实际执行，2026-12-15）

环境：`E:\Python314\python.exe -B`；`PYTHONDONTWRITEBYTECODE=1; PYTHONIOENCODING=utf-8; PYTHONUTF8=1; TEMP=TMP=E:\_zcode_tmp`；pytest 9.1.0；所有 basetemp 位于 `E:\_zcode_tmp\`。

| 项目 | 数量 | 结果 |
|---|---:|---|
| 全仓库收集（`python -m pytest --collect-only -q`） | **5520** | 基线 5333 → 5520 |
| 认证回归（TESTING.md 22 文件命令） | **396** | **396 passed**, pytest exit 0（`E:\_zcode_tmp\round3-auth-final.log`） |
| 受影响集成（TESTING.md 5 文件命令） | **241** | **241 passed**, pytest exit 0 |
| 其中：原有 12 认证文件当前数量 | 192 | 全通过（基线 13 文件 212 项） |
| 其中：第 2 轮 `test_cnnc_auth_transient_recovery.py` | 25 | 全通过 |
| 其中：第 3 轮新增 9 文件 | 179 | 新测试（RED→GREEN，见 §1） |
| Prewarm 专项（7 文件：新+scan_cli+auth_pause+auth_outage_attempts+customer_recovery+step1_isolation+context_docs） | 133 | **133 passed** |
| `tests/test_context_documents.py` | 5 | 5 passed |
| 全仓库完整套件（`python -m pytest tests -q`） | 5520 | 运行结果见下方“全仓库执行” |

**计数口径（不重复累加）**：原 12 文件当前 192 + 第 2 轮 25 + 第 3 轮新 9 文件 179 = 当前认证回归 396；全仓库 5520 已包含 396；第三轮修复前 13 旧文件 212 → 当前 217（净增既有文件内 5 项）。原始基线数量：13 文件 212 项；全仓库 5333 项。

**完整执行命令**：
```powershell
# 认证回归（396 passed，exit 0）
E:\Python314\python.exe -B -m pytest `
  tests\test_auth_manager.py tests\test_auth_outage_attempts.py tests\test_cnnc_auth_browser_harvest.py `
  tests\test_cnnc_auth_browser_login_autofill.py tests\test_cnnc_auth_browser_tmp_root.py `
  tests\test_cnnc_auth_provider_autorenew.py tests\test_cnnc_auth_recover.py `
  tests\test_cnnc_auth_write_amplification.py tests\test_cnnc_new_portal_auth.py `
  tests\test_customer_prewarm_auth_pause.py tests\test_customer_prewarm_scan_cli.py `
  tests\test_issue55_detail_auth_propagation.py tests\test_cnnc_auth_transient_recovery.py `
  tests\test_cnnc_auth_harvest_exit_recovery.py tests\test_cnnc_auth_state_integrity.py `
  tests\test_cnnc_auth_detail_refund.py tests\test_cnnc_auth_cooldown_recovery.py `
  tests\test_cnnc_auth_preflight_status.py tests\test_cnnc_auth_status_consistency.py `
  tests\test_cnnc_auth_at_format_validation.py tests\test_cnnc_auth_diagnostics.py `
  tests\test_customer_prewarm_auth_recovery.py -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-auth-final
# 受影响集成（241 passed，exit 0）
E:\Python314\python.exe -B -m pytest tests\test_closeout_transient_recovery.py tests\test_incremental_audit_runtime.py `
  tests\test_customer_prewarm_customer_recovery.py tests\test_customer_prewarm_step1_isolation.py `
  tests\test_dashboard_api.py -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-integration-final
# 全仓库收集（5520 collected）
E:\Python314\python.exe -B -m pytest --collect-only -q -p no:cacheprovider
```

**全仓库执行**：`E:\Python314\python.exe -B -m pytest tests -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-full-repo-final`。结果：**见 §3.1（执行结束时更新）**；若未执行完将明确列出未执行范围，不把未执行描述成通过。

**已知/预期提示**：`requests/urllib3` 版本提示、`StarletteDeprecationWarning` 为环境警告，不是测试失败；`test_saas_flow_diagnostic.py` 2 个用例在装有生产只读配置的机器上按 TESTING.md 为已知失败。

### 3.1 全仓库完整套件执行结果

1. **首轮完整执行（未预置 PowerShell 7 PATH）**：
   - 命令：`E:\Python314\python.exe -B -m pytest tests -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-full-repo-final`
   - 结果：**7 failed, 5502 passed, 10 skipped, 1 xfailed in 902.54s (15:02)**，pytest exit 1；总计 5520 = 5502+7+10+1。
   - 7 个失败全部位于 `tests/test_runtime_artifact_retention.py`：测试内 `subprocess.Popen` 找不到 `pwsh`（`filename=None` → `TypeError`）；本轮未修改该测试/脚本/运行时保留逻辑。
   - 环境确认：按 TESTING.md 将 `E:\_zcode_tmp\pwsh7` 前置 `PATH` 后重跑 `tests/test_runtime_artifact_retention.py` → **21 passed in 10.83s**（exit 0），证明 7 个失败是纯环境（PowerShell 7 不在 PATH）问题，与本轮修改无关。10 skipped 为既有 fixture 缺失类跳过；1 xfailed 为既有预期失败标记。
2. **带文档环境（PATH 前置 pwsh7）的全仓库重跑**：
   - 命令：`E:\Python314\python.exe -B -m pytest tests -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\bt-full-repo-final2`，`PATH='E:\_zcode_tmp\pwsh7;'+PATH`。
   - 结果：**1 failed, 5508 passed, 10 skipped, 1 xfailed in 894.42s (14:54)**，pytest exit 1；总计 5520 = 5508+1+10+1。
   - 唯一失败：`tests/test_issue55_model_cross_process.py::test_global_slot_is_shared_across_processes_and_released_on_kill`（第 537 行跨进程槽位断言 `HELD` 时序失败；本次重跑与独立验证队友的 396+241 测试同时并发执行，属负载/时序敏感）。该测试在首轮全仓库中通过；单独重跑 `tests/test_issue55_model_cross_process.py` → **5 passed in 6.45s**（exit 0）。本轮未修改 model gate/跨进程槽位/该测试。
   - 汇总：两轮全仓库共 5520 项；失败全部为环境（pwsh7 PATH，7 项，已目标重跑 21/21 通过）与并发负载时序（1 项，首轮通过、隔离重跑 5/5 通过）；**无任何认证/DETAIL/Prewarm/文档范围内失败**；10 skipped 为既有 fixture 缺失类跳过；1 xfailed 为既有预期失败标记。未执行任何被跳过的测试并声称通过。

## 4. Git 交付

- 当前分支：`fix/cnnc-auth-transient-recovery-20261214`
- 修复前 HEAD：`f18645d70c3c20f5dad16db9242e7dc5ae82fc37`
- 修复后 HEAD：`f18645d70c3c20f5dad16db9242e7dc5ae82fc37`（**未提交、未推送**）
- 修改文件：`TESTING.md`、`app/dashboard_api.py`、`app/services/cnnc_auth_outage.py`、`app/services/customer_prewarm_auth_pause.py`、`app/services/incremental_audit_runtime.py`、`docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md`、`docs/runbooks/STEP_1_PRICE_AUDIT.md`、`scripts/cnnc_auth_core.py`、`scripts/customer_prewarm_scan.py`、`tests/test_auth_outage_attempts.py`、`tests/test_cnnc_auth_provider_autorenew.py`、`tests/test_customer_prewarm_auth_pause.py`、`tests/test_customer_prewarm_scan_cli.py`、`tests/test_dashboard_api.py`
- 新增文件：`docs/audits/CNNC_AUTH_TRANSIENT_RECOVERY_ROUND3_20261215.md`、`tests/test_cnnc_auth_at_format_validation.py`、`tests/test_cnnc_auth_cooldown_recovery.py`、`tests/test_cnnc_auth_detail_refund.py`、`tests/test_cnnc_auth_diagnostics.py`、`tests/test_cnnc_auth_harvest_exit_recovery.py`、`tests/test_cnnc_auth_preflight_status.py`、`tests/test_cnnc_auth_state_integrity.py`、`tests/test_cnnc_auth_status_consistency.py`、`tests/test_customer_prewarm_auth_recovery.py`（另有第 2 轮遗留未跟踪 `tests/test_cnnc_auth_transient_recovery.py`）
- 新增测试命名：为避免 `.gitignore` 的 `*token*`/`*credential*` 忽略，AUTH-08 回归文件命名为 `test_cnnc_auth_at_format_validation.py`（已用 `git check-ignore` 验证所有新文件不被忽略）。
- `git diff --stat` / `git diff --check` / `git status --short`：见 §7 最终快照（无空白错误；生产树干净）。

## 5. 最终状态

- AUTH-01..AUTH-11：**全部关闭（CLOSED）**，无 P1/P2 遗留。
- `CODE_FIXED`: **YES**
- `REGRESSION_TESTED`: **YES**（认证 396 passed；集成 241 passed；Prewarm 133 passed；全仓库 5520 项执行：首轮 5502 passed/7 环境失败，文档环境重跑 5508 passed/1 并发时序失败；全部失败项目标重跑通过，见 §3.1）
- `DATA_INTEGRITY_VERIFIED`: **YES**（真实文件 SHA/字节不变；无半成品；Token 不被空状态/坏 cURL 覆盖；无重复退款/领取）
- `SECURITY_DIAGNOSTICS_VERIFIED`: **YES**（state/ledger/日志/异常文本无敏感串；sink 故障不掩盖原异常；未知异常类型+调用位置+异常链）
- `DETAIL_INTEGRATION_VERIFIED`: **YES**（完整 Tick 停止+退款+恢复；241 集成通过）
- `PREWARM_RECOVERY_VERIFIED`: **YES**（瞬时无 durable、下一 Tick 自动恢复；manual 仍 durable）
- `COOLDOWN_RECOVERY_VERIFIED`: **YES**（0..900、时钟回拨、失败时间保留、cURL 更新不被阻断、多进程冷却、冷却后重启）
- `REMAINING_ISSUES`: 见 §6 残余风险（非本轮缺陷阻塞项）；`test_saas_flow_diagnostic` 环境相关已知失败（若全量运行出现）与本次修改无关。
- **最终结论：READY_FOR_INDEPENDENT_AUDIT**（所有 P1/P2 已关闭；不自行宣布审计通过；等待第三轮独立审计）

## 6. 独立代码审查（code-review 技能）与残余风险

按 `code-review` skill 从固定点 `f18645d` 做 Standards / Spec 双轴并行审查，发现并已修复：
1. **Standards 硬违规**：`tests/test_cnnc_auth_token_validation.py` 被 `.gitignore:*token*` 忽略 → 重命名 `tests/test_cnnc_auth_at_format_validation.py`（并同步 TESTING.md/计数/文件清单）。
2. **Standards 硬违规**：TESTING.md 计数/文件名过期 → 以最终实测重算（396/5520/179）；新增带日期计数快照说明并更新第 25 行规则；交付报告从 gitignored `_run/` 移到 `docs/audits/`。
3. **Standards 硬违规**：Dashboard 导入端点手写瞬时状态集合 → 改用 `classify_auth_status(exc.status).transient`（并补 WAF 412 用例）。
4. **Standards 判断项**：提取 `_require_readable_state` / `_record_preflight_failure` / `_append_failure_ledger` 消除 9×/5× 重复；删除无调用 `is_transient_auth_status`；新测试复用共享 `TRANSIENT_AUTH_STATUSES`（`auth_outage_attempts` 独立词表保留为词表锁）。
5. **Spec 严重**：refresh 未知异常包装器在 `_locked()` 外直接调用要求持锁的 `_record_failure_event`（无锁 state RMW）→ 改走取锁 `_record_failure` + 独立安全 ledger，并新增“锁被其他线程持有期间不得无锁改写 state”回归。
6. **Spec 严重**：持久化人工登录态被保护时 refresh/ensure_valid 仍抛新瞬时状态，导致 Dashboard/Closeout 结论相反 → 新增 `_effective_auth_failure`，已覆盖 refresh harvest/publish 与 ensure_valid verify-false；补两条跨路径回归。
7. **Spec 建议**：runtime `snapshot_discoverer` 手写 preflight 状态集合 → 改用 `classify_auth_status(...).pauses_business`。

残余风险/说明（均非本轮缺陷未关闭）：
- `OC_NOT_CAPTURED` 仍保留旧 state/历史人工登录语义；新 harvest 不再产生它。
- `AT_VERIFY_FAILED` 仍属人工登录状态（旧契约）；verify 失败现在会写入 state 并触发 AT_VERIFY_FAILED 冷却。
- Prewarm 瞬时 defer 仍会让 pending 文档在当前 pass 记录退避（无远程请求、无终态；既有行为）。
- 修复前历史轮次改动（round-2）仍一起保留在工作区（未提交）；本轮未改动/回滚它们。
- 已知 `CnncAuthError` 的安全规则保证 state/ledger/日志不写原始消息；但异常对象本身仍可能携带调用方注入的原始消息（provider 自产消息均为固定安全文案）；若外部调用方自行 `print(str(exc))` 需自行脱敏（本轮测试仅验证本系统路径）。
- 全仓库套件在并发负载下存在既有环境/时序敏感用例（PowerShell 7 PATH、跨进程槽位时序）；本轮已分别按 TESTING.md 环境与隔离重跑验证通过，不属于本次认证改动。
- 独立验证队友（auth-repro）在冻结后的工作树复跑：22 文件认证 **396 passed**、集成 5 文件 **241 passed**、10 个行为探针 **117/117 checks PASS**、prod worktree clean、无提交；结论 READY_FOR_INDEPENDENT_AUDIT（报告：`E:\_zcode_tmp\auth-repro\LIVE_VERIFICATION_REPORT.md`）。

## 7. 最终 Git 快照

- 分支：`fix/cnnc-auth-transient-recovery-20261214`；HEAD：`f18645d70c3c20f5dad16db9242e7dc5ae82fc37`（未提交/未推送；`git log f18645d..HEAD` 为空）。
- `git diff --stat`：14 files changed, 1240 insertions(+), 300 deletions(-)（tracked 修改；另有 10 个新增 untracked 文件：1 报告 + 9 测试；第 2 轮遗留 `test_cnnc_auth_transient_recovery.py` 仍为 untracked）。
- `git diff --check`：无输出（干净）。
- `git status --short`：见上（M 14 项 + ?? 11 项；所有新测试/报告均可见，无文件被 `.gitignore` 隐藏）。
- 生产工作树：`fix/cnnc-new-portal-auth-20261207`，HEAD 同上，`git status --short --branch` 仅分支行（干净）。

## 8. 证据路径

- 独立基线复现（AUTH-01/02/03）：`E:\_zcode_tmp\auth-repro\REPORT.md`
- 独立基线复现（AUTH-04..10）与第 3 轮测试基线 RED：`E:\_zcode_tmp\auth-repro\ROUND3_BASELINE_REPORT.md`
- Prewarm 分析/RED/GREEN：`E:\_zcode_tmp\prewarm-analysis\AUTH09_ANALYSIS_REPORT.md`、`auth09-red.txt`、`auth09-green.txt`
- 本轮证据日志：`_run\cnnc-auth-round3-20261214\EVIDENCE_LOG.md`（gitignored；含各阶段 RED/GREEN 细节）
- 最终命令日志：`E:\_zcode_tmp\round3-auth-final.log`、`E:\_zcode_tmp\round3-full-repo-final.log`
