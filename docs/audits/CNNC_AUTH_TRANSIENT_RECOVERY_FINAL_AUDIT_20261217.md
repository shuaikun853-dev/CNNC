# CNNC 认证异常恢复机制 — 最终独立审计报告（2026-12-17）

## 0. 审计结论

- 审计工作树：`E:\.A中核运维\cnnc-auth-transient-recovery-20261214`
- 分支：`fix/cnnc-auth-transient-recovery-20261214`
- 基线 / HEAD：`f18645d70c3c20f5dad16db9242e7dc5ae82fc37`（全部修复仍未提交、未推送）
- 生产工作树：`E:\.A中核运维\cnnc-prod-runtime`
  - 分支：`fix/cnnc-new-portal-auth-20261207`
  - HEAD：`f18645d70c3c20f5dad16db9242e7dc5ae82fc37`
  - `git status --short`：空（全程未修改）

针对全仓库审计中曾出现的唯一失败节点，已在干净基线和当前修复工作树分别复现并确认属于
独立既有缺陷；该缺陷单独登记在
`docs/audits/CNNC_QUOTA_AUTHORITY_RACE_EXISTING_20261217.md`，未隐瞒、未擅自修改。
最终全仓库执行本身未再触发该失败（见 §5）。

## 1. 审计范围与方法

本次为第四轮交付后的最终独立审计与收口，不直接采信第四轮开发报告。实际执行：

- 独立读取并审查 `f18645d` 以来全部 tracked diff、全部 untracked 文件和相关生产调用链；
- 按 Matt Pocock `code-review`（Standards / Spec 双轴，并行独立子代理）与 `tdd` 方法执行；
- 加载本地 `improve-codebase-architecture`（架构/深度/删除测试）作为架构审查视角；
  另加载 `windows-shell-verified`、`verification-before-completion` 约束 Windows 命令与完成声明；
- 逐项复核 AUTH-01～AUTH-11、AUD-01～AUD-08 的真实实现，不采信报告结论；
- 对补充风险先写探针复现（RED），确认真实缺陷后才做最小修复，并记录 RED→GREEN；
- 使用 PowerShell 7.4.6 环境运行测试（`E:\_zcode_tmp\pwsh7\pwsh.exe`，PATH 前置）；
- 全仓库测试顺序执行，未与其他重负载测试并行；
- 未执行 commit、push、merge、tag、release 或任何生产部署；未修改生产工作树。

## 2. AUTH-01～11 / AUD-01～08 独立复核

| 项 | 复核结论 | 关键实现/证据 |
|---|---|---|
| AUTH-01 浏览器 Harvest 退出码 | 已关闭 | exit 2/4 人工登录，1/5/其他非零瞬时；新增 exit 6 读取失败也瞬时；`tests/test_cnnc_auth_harvest_exit_recovery.py` |
| AUTH-02 state 读取不覆盖 Token | 已关闭 | `STATE_*` 分类、读取/解析失败不写 state；`tests/test_cnnc_auth_state_integrity.py` |
| AUTH-03 认证链路 OSError→退款 | 已关闭 | 锁/状态写 I/O 转 `CnncAuthError`，DETAIL 停止+退款；`test_cnnc_auth_detail_refund.py`、`test_cnnc_auth_exception_boundary.py` |
| AUTH-04 冷却内失败不刷新 | 已关闭 | `_failure_mutator` 保留原失败时间/状态；`test_cnnc_auth_cooldown_recovery.py` |
| AUTH-05 时钟回拨/未来时间戳冷却 | 已关闭 | 任意输入冷却 ∈ [0,900]；时钟回拨有安全诊断；多进程冷却；`test_cnnc_auth_cooldown_recovery.py` |
| AUTH-06 preflight 状态保护 | 已关闭 | 已知 `CnncAuthError` 原状态保留、SSO 不被瞬时异常清除；`test_cnnc_auth_preflight_status.py` |
| AUTH-07 状态分类单一权威 | 已关闭 | Provider/Dashboard/Closeout/Prewarm/runtime 复用 `classify_auth_status`；`test_cnnc_auth_status_consistency.py` |
| AUTH-08 Token 形态/缓存 | 已关闭 | `is_access_token` 统一校验；本轮补齐合法认证字段提取与未来验证时间戳缓存；`test_cnnc_auth_at_format_validation.py`、`test_cnnc_auth_persisted_format_guard.py` |
| AUTH-09 Prewarm 瞬时失败不建 durable pause | 已关闭 | 仅确认人工登录才建；瞬时只 defer；成功发布/验证自动解除；`test_customer_prewarm_auth_recovery.py`、`autoresume` |
| AUTH-10 安全诊断与 sink 隔离 | 已关闭 | 类型/位置/安全代码；无原始异常消息落盘；本轮补齐历史 `last_error` 展示脱敏；`test_cnnc_auth_diagnostics.py`、`test_cnnc_auth_exception_boundary.py` |
| AUTH-11 文档与交付记录 | 已关闭 | `TESTING.md` 集合关系、runbook、报告；`tests/test_context_documents.py` 通过 |
| AUD-01 并发旧失败不覆盖新 Token | 已关闭（含本轮补漏） | 原验证失败路径已有代际检查；本轮补齐 refresh/get_access_token/ensure_valid 未知异常包装、request_json_cnnc、登录失败写状态和直接 401 暂停围栏；RED→GREEN |
| AUD-02 Prewarm 不误建 durable pause | 已关闭 | 只有持久化人工状态/真实 401 建 durable；成功发布/验证解除；完整 Tick 测试 |
| AUD-03 人工登录状态跨入口一致 | 已关闭 | get_status/preflight/get_access_token/DETAIL/Closeout 一致；测试通过 |
| AUD-04 损坏 Token 不健康/不命中缓存 | 已关闭（含本轮补漏） | 统一 `is_access_token`；本轮补齐 cURL 字段来源限制与未来 `last_verify_at` 缓存失效；RED→GREEN |
| AUD-05 损坏时间戳 fail-closed | 已关闭 | 缺失/损坏/未来回退安全时间，暂停创建失败当 pass 阻断；`test_customer_prewarm_auth_fail_closed.py` |
| AUD-06 未知异常/深层 JSON 退款恢复 | 已关闭 | 20,000 层 JSON、安全诊断、完整 Tick 退款/恢复；测试通过 |
| AUD-07 测试集合口径 | 已关闭 | TESTING 文件清单与集合关系；实际执行并分别记录 |
| AUD-08 verify 模板读取/解析错误分类 | 已关闭 | 不存在/空模板 fallback，读取/解析错误抛瞬时；`test_cnnc_auth_verify_template_errors.py` |

## 3. 最终独立审计新增发现与修复（均先 RED 后 GREEN）

| 编号 | 缺陷 | 实际修复 | RED → GREEN 证据 |
|---|---|---|---|
| F1 | cURL Token 提取扫描全文，会误取无关请求头/URL/请求体中的 `AT-…` | `_extract_valid_access_token` 改为结构化解析 cURL，只接受 `access-token` 请求头与 Cookie `token=` 字段 | `red-curl-fields.log`（2 failed）→ `green-curl-fields.log`（2 passed） |
| F2 | 合法 Token + 未来 `last_verify_at` 可让 6 小时验证缓存无限有效（时钟回拨/损坏） | 未来验证时间戳超过 30s 容忍即视为缓存失效并重新验证 | `red-future-cache.log`（1 failed）→ `green-future-cache.log`（1 passed） |
| F3 | 历史 `state.last_error` 中的凭证会在 Provider/CLI/Dashboard 原样输出 | 展示前统一脱敏，并覆盖多对 Cookie、Basic/Bearer Authorization、JWT 与 `token=` 字段；新失败写盘也做防御性脱敏 | `red-historical-error.log`（2 failed）→ `green-historical-error.log`；增强多对 Cookie/Basic 后 `red-redaction-multipair.log`（2 failed）→ `green-redaction-multipair.log`（2 passed） |
| F4 | `storage_state` 存在但读取失败被当作 exit 2 SSO 人工登录，不能自动重试 | 浏览器对登录态文件读取/解码失败返回明确瞬时退出码 6；解析/结构损坏仍逐级安全处理 | `red-storage-read.log`（1 failed）→ `green-storage-read.log`（3 passed） |
| F5 | refresh/get_access_token/ensure_valid 的未知异常外层未绑定观察代际，并发成功发布新 Token 后旧失败会覆盖成功状态；已取代时仍抛旧异常 | 三个入口共享观察签名；取代时重新读取并返回/确认当前有效 Token；拒绝写旧失败 | `red-race-wrappers.log`（4 failed，含 F6）→ `green-race-wrappers.log`（4 passed） |
| F6 | `request_json_cnnc` 401/认证失败无并发代际保护；另存在“取 Token 后、读签名前”窗口 | 失败落盘绑定请求实际使用的 Token 代际；只读请求在确认被并发更新取代时用新凭据重试一次；写请求不自动重试 | `red-race-wrappers.log`（request 401 race failed）→ `green-race-wrappers.log`；窗口测试 `red-spec-review-followups.log` → `green-spec-review-followups.log` |
| F7 | 人工登录失败写状态无并发保护会覆盖并发成功 Token；损坏 state 时仅 catch OSError 导致登录失败 CLI 逃逸 | 登录失败 mutator 增加凭证代际围栏；`mutate_state` 的 `CnncAuthError` 也按 best-effort 处理，返回码与结果工件不变 | `red-login-race.log`（1 failed）→ `green-login-race.log`；损坏 state `red-spec-review-followups.log` → `green-spec-review-followups.log` |
| F8 | 直接 401 建 durable pause 使用 state 旧失败时间作为恢复围栏；成功 verify 不直接解除已有 pause（未来失败时间戳下无法自动恢复） | 直接 401 使用本次拒绝时刻作围栏；`_mark_verify_ok` 成功验证后立即解除已有 durable pause | `red-spec-review-followups.log`（1 failed）→ `green-spec-review-followups.log`（3 passed） |

全部新增测试均加入现有认证测试文件，未删除测试、未弱化断言、未新增被 `.gitignore`
忽略的文件。

## 4. 全仓库唯一失败项：独立既有缺陷（不修）

失败节点：`tests/test_issue55_quota_authority.py::test_explicit_gate_root_unifies_independent_runtime_roots`

- 该测试及共享 quota 实现与基线 `f18645d` **完全一致**，本轮认证 diff 未改
  `app/services/model_execution_gate.py` 和 `tests/test_issue55_quota_authority.py`；
- 隔离运行时该节点在基线和当前修复工作树均 60/60 通过；
- 但受控并发替换 `provider_quota.json` 时，**基线和当前修复工作树均在首次/第二次尝试内复现**
  `ProviderQuotaStateError: cannot read the shared Provider quota document ...: Permission denied`，
  与第四轮全仓库日志形态一致；
- 根因是普通 admission 读取 quota 文档未持 control lock、未对 Windows 瞬时共享冲突重试，
  而更新侧使用 `os.replace`，两者在 Windows 上可互相导致 `Errno 13` / `WinError 5`；
- 结论：**既有并发缺陷**，不是本轮回归，也不是单纯环境问题；按任务书要求单独登记、不扩大本轮修改范围。
- 最终全仓库完整执行未触发此节点（5576 passed / exit 0），但受控并发复现已证明缺陷仍在基线
  和修复工作树中存在；每次全量运行的通过不改变该独立缺陷的登记状态。

详细证据与复现命令见 `docs/audits/CNNC_QUOTA_AUTHORITY_RACE_EXISTING_20261217.md`。

## 5. 实际测试命令与结果（2026-12-17）

环境：`E:\Python314\python.exe -B`（Python 3.14.5）、pytest 9.1.0、PowerShell 7.4.6
（`E:\_zcode_tmp\pwsh7` 前置 PATH）、TEMP/TMP=`E:\_zcode_tmp`、`PYTHONDONTWRITEBYTECODE=1`、
`PYTHONIOENCODING=utf-8`、`PYTHONUTF8=1`。

| 集合 / 命令 | 文件数 | 结果 | 失败数 | 退出码 | 耗时 | 日志 |
|---|---:|---|---:|---:|---:|---|
| 认证全量 `run-sets.ps1 -SetName auth29`（`@($o8+$x4+$r2+$r3+$r4)`） | 29 | **462 passed** | 0 | 0 | pytest 36.17s（脚本 39.49s） | `final-auth29.log` |
| 受影响集成 `run-sets.ps1 -SetName i5` | 5 | **242 passed**（1 warning） | 0 | 0 | pytest 24.92s（脚本 28.15s） | `final-i5.log` |
| 真实并发/跨进程竞态文件 `pytest tests/test_cnnc_auth_concurrent_recovery.py -q` | 1 | **13 passed** | 0 | 0 | 1.54s | `final-concurrency.log` |
| 文档一致性 `run-sets.ps1 -SetName docs` | 1 | **5 passed** | 0 | 0 | 0.33s | `final-docs.log`（报告落盘后复跑） |
| 全仓库完整 `run-pytest.ps1 ... tests`（PowerShell 7 PATH 前置，顺序执行） | 全部 | **5576 passed, 10 skipped, 1 xfailed**（总计 5587） | 0 | 0 | pytest 957.94s（15:57）；脚本 962.13s | `final-full-repo.log` |

说明：

- `auth29` 为 22 文件认证集合与 R4 7 文件的并集；`i5` 与认证集合仅交于
  `test_customer_prewarm_step1_isolation.py`；两组分别执行、分别记录，未相加充数；
- 测试中的 `RequestsDependencyWarning` 与 `StarletteDeprecationWarning` 为环境依赖提示，不是失败；
- 全仓库 2 个 warning 分别为上述 Starlette 提示与 `PytestRemovedIn10Warning`（既有 fixture 写法）；
  10 skipped、1 xfailed 为既有跳过/预期失败，不是本次新增；
- 所有 RED/GREEN、探针、quota 复现日志均位于 `E:\_zcode_tmp\cnnc-auth-final-audit-20261217\`。

## 6. 安全、状态与自动恢复收口证据

- **跨线程/跨进程竞态**：`test_cnnc_auth_concurrent_recovery.py` 使用 Event 确定性控制 + 真实
  state 文件/刷新锁；跨进程 `test_cross_process_old_verify_failure_preserves_new_token` 覆盖
  preflight/ensure 两模式；本轮补漏后，未知异常、request_json_cnnc 401、登录失败写状态、
  直接 401 pause 均不会把旧失败写回并发成功状态。
- **自动恢复**：浏览器启动失败/登录态读取失败、网络异常、OC 交换瞬时失败、Token 损坏、
  state 读写异常、DETAIL 认证中断均落瞬时可重试状态；DETAIL attempt 退款与下一 Tick 重新领取有
  真实 Store/Tick 测试；Prewarm 瞬时失败只 defer、人工登录才建 durable pause，成功发布/验证后解除。
- **时间/缓存**：900s 冷却有界；未来时间戳/时钟回拨有安全诊断；验证缓存对未来验证时间戳失效；
  Prewarm 自动解除依赖可靠的本次成功验证或更晚验证时间。
- **凭证范围**：cURL Token 只来自 `access-token` 头与 `token=` cookie；历史 `last_error` 的
  多对 Cookie/Basic/Bearer/JWT/Token 字段在 status/CLI/Dashboard 展示前脱敏；
  新失败 diagnostic 不写原始异常消息、不写凭证。
- **生产隔离**：生产工作树 HEAD 与基线一致、工作树干净；未执行生产登录、远端任务、部署或数据写入。
- **生产历史文件只读扫描**：`production-credential-residue-scan.log` 显示生产
  `cnnc_auth_state.json` 的 `last_error` 长度为 0、`last_status=CNNC_AUTH_OK`；
  `cnnc_auth_ledger.jsonl` 共 6097 行，对 raw AT Token / Bearer / Basic Authorization /
  Cookie 多对值 / JWT / token 字段的扫描命中数均为 0（只输出计数，未读取或打印真实凭证）。

## 7. 门禁

```text
CODE_FIXED: YES
INDEPENDENT_AUDIT_PASSED: YES
FULL_SUITE_PASSED: YES
AUTH_AUTO_RECOVERY_VERIFIED: YES
PRODUCTION_REGRESSION_VERIFIED: YES
REMAINING_ISSUES:
  1. QUOTA-RACE-01（独立既有缺陷，不属于本轮认证修改；证据与根因见独立登记文档）
     — 最终全仓库执行未触发该失败，但受控并发复现已在基线与修复工作树证明其存在；
       未擅自扩大本轮修改范围。
READY_FOR_PRODUCTION_DEPLOYMENT: YES
```

最终结论：**AUDIT_PASSED — READY_FOR_DEPLOYMENT_APPROVAL**

说明：上述门禁结论仅针对本轮 CNNC 认证恢复整改及该分支的独立部署审批；不包含任何生产部署授权，
也不表示 QUOTA-RACE-01 已修复。QUOTA-RACE-01 保持独立登记与单独整改。

## 8. 证据路径

```text
E:\_zcode_tmp\cnnc-auth-final-audit-20261217\
  probe_candidates.py / probe-candidates.log
  probe_races.py / probe-races.log
  probe_quota_race.py / quota-race-baseline.log / quota-race-fix.log
  reproduce_quota_test.py / quota-exact-baseline/failure-2.log
                          / quota-exact-fix/failure-1.log
  stress_quota_test.py / quota-stress-baseline-summary.log
                      / quota-stress-fix-summary.log
  red-curl-fields.log / green-curl-fields.log
  red-future-cache.log / green-future-cache.log
  red-historical-error.log / green-historical-error.log
  red-redaction-multipair.log / green-redaction-multipair.log
  red-storage-read.log / green-storage-read.log
  red-race-wrappers.log / green-race-wrappers.log
  red-login-race.log / green-login-race.log
  red-spec-review-followups.log / green-spec-review-followups.log
  final-auth29.log / final-i5.log / final-concurrency.log
  final-docs.log / final-full-repo.log
  production-credential-residue-scan.log
```
