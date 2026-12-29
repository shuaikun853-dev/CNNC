# fix06 第五版离线候选验收说明（临时提前出表）

> 状态：**fix06 实现完成待独立审计/验收**。本文件只说明离线候选的行为、边界和复现方式；不表示已上线、已发布、已改生产 runtime 或已获最终验收。

## 1. 基线与隔离

- 生产基线：`19b5ceb856843e659ce236bd455be8760c265002`。
- 独立离线工作树：`E:\.A中核运维\cnnc-fix06-v5-20261224`（detached worktree，未 commit、未 push）。
- 未修改 `cnnc-prod-runtime` 的代码、runtime、数据；未复用或覆盖 fix05 的提交、报告、runtime 或证据。
- 全部测试临时文件、pytest basetemp、日志与哈希清单位于 `E:\_zcode_tmp\fix06_20261224\` 或候选内 `_run\`；未写 C 盘。
- 未调用真实认证、外部接口、审批、建任务、生产执行器或生产数据库。

## 2. 临时提前出表的不可改变边界

- 临时提前出表 = 下午 18:00 正式表的**提前实例**：使用同一正式权威计算、同一现有 `write_audit_workbook`、同一 `summary`/`record_results` 工作表、同一中文表头、同一追加列/顺序/列宽/字体/对齐/数字格式/筛选/冻结/颜色规则。
- 工作簿绝不能含 `说明`、`当前结果`、`处理状态`、`未完成原因`、隐藏 `_cnnc_file_identity`、临时种类、writer 版本或 attention。也不添加 `cell.hyperlink`，不改正式 writer 或修 Excel 公式问题。
- 只允许对正式 finalize/正式审批核心做行为不变抽取与参数化；正式 writer 文件、版本、manifest、哈希未改。正式 finalize 默认路径的 readiness、异常、FrozenAuditArtifact、manifest 哈希保持一致。
- 提前表不写正式 manifest、不调用 `materialize()`、不改 `FINALIZED`/租约/冻结/交接/18:00 调度/正式登记/旧文件。
- 提前表自己的 summary 口径不是正式表口径：**总记录数 = A+B+C；除总记录数外只统计 A**。

## 3. 共享投影与 A/B/C

- `app/services/closeout_projection.py`：无写共享模块，抽取逐行 DETAIL/MODEL/CRAWL/fingerprint/合同/客户不存在跳过/`effective_page_price_required` 等正式判定；`classify_early_row_state` 所属分类视图只读输出 A/C，B 由官方失败链接覆盖/追加决定。
- `app/services/read_only_audit_source.py`：独立 `ReadOnlyAuditSource`，用一条 `mode=ro` 主库连接、一个事务读取所选快照（优先正式冻结，否则最新完整可信）、成员、DETAIL、MODEL、crawl、remote 与结果证据，然后关闭连接；不使用 `DailyAuditStore` 写方法或 `LeaseToken`，不调用 `tolerate_pending`。
- A：必要步骤均有效且时点/证据一致；沿用正式输出、建议、结论、颜色与价格指数列。
- B：`_append_failed_customer_link_rows` 官方失败链接的覆盖行与追加行；保留官方失败投影字段、原因、证据、颜色和位置；被覆盖的 A/C 行最终角色为 B，不参加 A 统计。B 官方失败投影不贡献页面价分布。
- C：普通未完成（缺键、PENDING/CLAIMED/RETRYABLE_FAILED/TERMINAL_FAILED、NO_RESULT、无有效价、过期/失配/解析失败等）。writer 私有输入 only `base_headers` 原值 + 已通过正式谓词的净化 `__page_price_*`，`enriched={}`、`record_results[i]=None`；调用 writer 前硬断言 rows/enriched/record_results/roles 等长。随后 `mask_incomplete_rows` 按冻结金样的最终位置将 C 全部追加列置空并清 C 数据区填充，A/B、表头、列宽、字体、对齐、数字格式、筛选、冻结、base 值、原 `=` 行为、超链接均不动。工作簿重开校验结构、C 全空无色、A/B 未变、SHA 复核后才计量。

## 4. C 有效页价参与同文档分布

- 正式 `audit_saas_approval_records` 新增可选 `page_price_samples`；正式 finalize 不传，保持原 A-only 行为。
- 提前表以 A 的正式 records 为审批对象，另显式传由正式 `build_document_price_distributions` 使用的 A＋合格 C 页面价样本。C 不进入审批记录列表，不贡献模型、客户价、建议或其他判断。
- 失败/过期/失配/无效 C 的残留正数在传入 writer 前已净化清空，不能靠状态让 writer 分布函数排除。B 不贡献。不同文档不串。
- A 的最终 action、建议、`price_check`、`price_vs_customer_check`、reason、evidence、颜色从含合格 C 页价的同一次正式计算/同一正式 recompute 产生；写后断言未变成另一结论（`test_shared_projection_distribution_includes_qualified_c_page_prices_once`）。

## 5. 冻结表头金样与独立 summary

- 金样：`config/early_closeout_writer_header_gold.json`，来源 `19b5ceb` 正式 writer；记录 writer 文件 SHA-256、样例 base headers、33 个追加原始列/中文表头、49 列完整样例表头与其 SHA-256；模块固定金样字节 SHA-256。
- 运行时 `RESULT_APPENDED_COLUMNS` 或 writer 实际表头单独/同时变化，金样缺列/多列/换位/同名重复均失败；同名 base/追加显示列按最终位置处理，不按名称查找或差值；mask 清的列必须正是金样追加列。
- mask 后按最终角色/最终写入值重算 summary 并写回原 writer 结构：总数=A+B+C；通过/人工核查/驳回、高于客户价30%、FOUND/SINGLE、客户价缺失、DETAIL_REQUEST_FAILED、`price_check=MISMATCH`、价格指数可推送/直接失败/人工覆盖仅 A。客户价缺失只含 `NOT_PROVIDED`、`DETAIL_REQUEST_SKIPPED`、`NOT_FOUND`、`DETAIL_PARSE_FAILED`；`DETAIL_REQUEST_FAILED` 只计请求失败，不得同时计缺失；B/C 不进入分类。可选列存在时 0 写 0、不删列；禁用保留正式文案；“输出时间”保持 writer 格式。

## 6. 失败链接补充源（跨源非同一事务）

- 主读事务关闭后，才读取招商映射、`CustomerPrewarmStore.open_read_only`、各归属日状态库 `mode=ro`，调用正式 `failed_customer_link_rows`、`build_final_page_price_projection` 与官方 overlay/append。
- 承认补充源不是同一数据库同一时刻；后读变化不反写主快照。`include_failed_customer_links=False` 时不读补充源。全程只读，缺失沿用正式语义不抛不该抛业务错。

## 7. R4 参数化与 `early_closeout_v1`

- `delivery_namespace.py` 是旧 `instant_exports` 与 `early_exports` 共用的唯一参数化 R4 生命周期：每日期 export 锁、带 owner 清单的私有 attempt、不可变 record/commit、发布 gate 内 `os.link` 公开 commit、撤销墓碑、隔离恢复、读取重验 gate/撤销/路径/摘要/提交；不写 CONFIRMED、PREPARED/COMMITTED、watchdog 协议。旧 `instant_audit_export.py` 不再保留并行实现，直接复用这组原语；旧根、v1/v2 登记格式、旧 writer 工作簿下载字节和错误码保持不变。旧 HTTP 页签仍按第 9 节转接新 early，这不改变旧命名空间服务入口的兼容契约。
- 新根 `runtime/<date>/early_exports/`，自有 `.export.lock`、`.delivery-gate.lock`、attempts、commits、revocations、quarantine；旧 `instant_exports`、旧锁/恢复/v1 registry/v2 commit/下载行为保持原路径与原格式（旧隔离区仍是 `quarantine/instant_exports/`）。两域共用生命周期但命名空间、锁/恢复和隔离区互不扫描/清理。
- 新 `key_hash = SHA256("early_closeout_v1\0"+raw key)`；`request_fingerprint = SHA256("early_closeout_v1|date|188605|222|"+key_hash)`。同 raw key 不命中旧 v1/v2，不覆盖旧件。
- 新 record/commit：`delivery_format=early_closeout_v1`、`record_results_layout=record_results`、writer contract/source SHA、冻结金样 SHA、遮罩后 workbook SHA、roles/role_counts/role_digest、来源快照 ID/观察时点/捕获时点等；不写正式 manifest。
- `verify_early_closeout_delivery` 新读链校验 schema/kind/format/日期/租户/attempt 路径、撤销、gate、commit/record 原字节与 SHA、workbook 实际 SHA、读取期间稳定性、正式双表结构与冻结表头金样、C 遮罩；不找 progress_snapshot 标记。旧 `/deliveries/snapshot/{id}` 旧验证链不变；新 `/deliveries/early/{id}` 只读新种类；`latest_early_closeout_delivery` 只扫新根。live 页面最新临时表不再取旧件。

## 8. 审批门禁

- `formal_action_gate.iter_registered_formal_deliveries(runtime_root, diagnostics=...)` 不建陈旧索引：只查受信真实 root 的直接日期目录（严格合法 YYYY-MM-DD）；普通无 `state.sqlite3` 的空日期目录跳过，无关目录忽略。只有 root 本身缺失/不可信/无法解析或枚举这种无法相信整个枚举范围的情况才全局 fail-closed。
- 单条候选目录自身不可信（链接/reparse/越界）、状态库/表坏、manifest/output/frozen 缺失不可读、摘要不符等只向 `diagnostics` 记录候选、日期、阶段、code、reason_code、message 并继续枚举其他日期；不 yield、不转为授权依据，其登记摘要也不能直接用于匹配。只有存在普通状态库、可只读打开且读到本 scope 真实 `FINALIZED` run 才是候选；非 FINALIZED/错 scope/无 run 跳过。每个有效候选 fresh 调 `verify_final_delivery`，只有 `available is True` 且实际字节 SHA-256 与唯一有效登记严格一致才进入匹配。输入摘要只匹配无效候选时仍拒绝；同一摘要命中多条有效登记仍按歧义拒绝。
- `require_registered_formal_action_workbook` 在候选抽取、cURL、认证、网络前执行：同一打开句柄一次读全字节并读前后 fstat 身份/长度，SHA 须恰好命中一条有效登记；随后 `load_workbook(io.BytesIO(同一 bytes))`，不再按路径打开。只以数据库真实 FINALIZED 记录和验证过的 `workbook_sha256` 授权，不靠目录名、文件名、layout、颜色或 `inspect.approval_allowed`。
- 同字节改名/副本可审；编辑或 Excel 重存不可；临时提前表、无登记旧 legacy_final/历史 review、progress snapshot、formal_final_v2 拒绝；有效登记旧 FINALIZED `record_results` 兼容。保留原只读预览、锁候选数/清单 SHA-256、准确文件/数量/SHA/动作二次确认、每步核验，不碰真实接口。

## 9. API 与前端

- 新 `POST /dashboard/api/early-exports` 必须 `early_export_requested:true`；仅 HTTP 200 且结果经新读链验证有效才返回 `ok:true`、`delivery_kind=early_closeout`、新 `/deliveries/early/...` 下载 URL、A/B/C counts、workbook SHA 和 `attention="临时提前出表"`；202/失败不返回成功结果。
- 旧 `POST /dashboard/api/instant-exports` 仅兼容转接，无论 `snapshot_requested` 真假都调用新 early 导出并返回新 URL，不产生旧格式/旧根。旧 `/actions/closeout` 固定 409 刷新提示；新前端不调用。可见 `#closeout-btn` 已删除，保留强制收口及确认。
- 新增保留 HTTP 状态的单次请求 `refreshWithStatus`（旧 `refresh` 调用方行为不变）。前端只有 HTTP 200 + `body.ok===true` + 有效受控 early URL 才提示成功并只下载一次；202 即使带 `ok:true/download_url` 也不成功不下载；缺 URL/`ok:false`/错误失败。
- `updateCloseoutUI` 不依赖已删除节点，独立维护 force-closeout 的 operator-context 不可用/收口中/hydration/就绪四态；文案统一为“临时提前出表”。

## 10. 验证范围与复现

主要隔离测试（均在 E 盘临时目录，不触真实网络/认证/审批/任务/生产库）：

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'; $env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'
$env:TEMP='E:\_zcode_tmp'; $env:TMP='E:\_zcode_tmp'
python -B -m pytest tests\test_fix06_early_closeout.py tests\test_fix06_header_gold.py tests\test_fix06_r4_namespace.py tests\test_fix06_r4_early_equivalents.py tests\test_fix06_legacy_compatibility.py tests\test_fix06_approval_gate.py tests\test_instant_audit_export.py tests\test_instant_export_api.py -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\fix06_repair_20261228\bt-targeted
python -B -m pytest tests\test_incremental_price_audit_finalize.py tests\test_incremental_price_audit_force_finalize.py tests\test_finalize_failed_link_rows.py tests\test_dashboard_live.py tests\test_dashboard_api.py tests\test_dashboard_actions_api.py tests\test_approve_saas_audit_excel.py tests\test_reject_saas_audit_excel.py tests\test_cnnc_file_identity_gate.py tests\test_context_documents.py -q -p no:cacheprovider --basetemp=E:\_zcode_tmp\fix06_repair_20261228\bt-regression
node tests\js\run_dashboard_js_tests.js
```

实际命令、退出码、原始 stdout/stderr、文件哈希与候选指纹以候选 `_run/fix06_repair_20261228/` 下的最终修复证据报告为准；上一版 `_run/fix06_acceptance_20261224/` 原样保留，不覆盖。

## 11. 明确未执行 / 残留风险

- 未 commit、未 push、未建 release、未上线，未重启或改动生产 Dashboard，未写入生产任务/生产库/正式 runtime；仅按本轮要求对现有生产 runtime 根做只读枚举与登记工作簿读取验证，原始结果见新证据目录。
- 未调用真实认证、审批/驳回、外部商城接口、招商局 `/add`、生产执行器或计划任务；坏库/坏 manifest/哈希不符/缺文件混合等故障注入仍只在 E 盘隔离目录中执行。
- 未做真实浏览器 GUI 点击、真实网络下载或真实 Office/WPS 重存现场验证；只做 TestClient、openpyxl 与 Node 纯逻辑/最小 DOM stub 验证。
- 仍未独立审计和验收；任何上线/发布/生产切换须由主流程另行决定。
