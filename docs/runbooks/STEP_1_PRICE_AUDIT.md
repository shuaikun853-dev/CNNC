# 第一步运行手册：价格审计全流程

> 增量 tick / 18:00 finalize 的调度、状态、freeze 和安全开关见
> [STEP_1_INCREMENTAL_SCHEDULER.md](STEP_1_INCREMENTAL_SCHEDULER.md)。本手册的 legacy 全量流程仍是对照和 rollback 入口。

> 只适用于中核 `tenant_id=188605`、`commodity_pool_id=222`。本会话不得自动进入第二步或第三步。

## 目标

拉取截至当前的完整 SaaS 待审批数据和中核客户数据，补客户最高价，调用标题同款模型，优先通过招商局采集页面价格，重新计算价格规则，并输出本轮最终 Excel。

“跑当前数据”“跑全流程”都表示完整执行本手册，不是只跑模型、只取首页、只建任务或只生成半成品。
审计全流程的默认终点仍是生成建议表，不自动驳回或通过；驳回、通过都是生成最终表后的独立二次授权动作。

## 必需输入

| 输入 | 路径 | 用途 |
|---|---|---|
| SaaS 待审批 cURL | `data/latest_saas_sameAudit_queryAll.curl` | 完整分页接口模板及首次 Token 初始化来源 |
| SaaS 审计后驳回 cURL | `data/sass-bohui.curl` | 受控驳回请求模板；由 reject 请求安全派生只读 queryAll |
| SaaS 审计后通过 cURL | `data/sass-tongguo.curl` | 受控通过请求模板；由 approve 请求安全派生只读 queryAll |
| 中核列表 cURL | `data/latest_cnnc_query.curl` | 完整分页拉取客户记录 |
| 中核 detail cURL | `data/detail_request.curl` | 按 `documentId + fourCategoryId` 取参考价 |
| 招商局 add cURL | `data/latest_zhaoshang_add.curl` | 正式建任务请求模板及首次 Token 初始化来源 |
| 招商局 export cURL | `data/latest_zhaoshang_exportTask.curl` | 导出请求模板 |
| 运行时认证状态 | `data/auth_state.json` | SaaS/招商局分开保存的当前 Token；存在后是唯一认证来源 |
| 模型配置 | `data/model.env` | 标题同款模型 |
| 招商局 DB 配置 | `data/ZHAOSHANG_DB.env` | 通过既有受控加载器注入当前进程的 `ZHAOSHANG_DB_*`，仅供调整本轮当前任务优先级 |
| 商城映射 | `商城sourceId映射表/` | mall/sourceId/域名映射 |
| multi-site 兜底 | `E:\.A中核运维\cnnc-mall-crawler-prod` | 本批次明确授权后处理 9 个受支持商城缺价 |

缺少、无法解析或范围不符时暂停。只检查文件存在、必要键存在和 cURL 可解析；不要显示敏感值。

## 授权范围

用户明确要求跑第一步，即授权本批次的只读查询、模型调用、招商局正式建任务、任务启用、受控优先级调整、等待和导出。

这不授权 multi-site 兜底、史泰博专用脚本或其他本地爬虫。任何本地脚本兜底都要先给出缺价清单，再取得本批次明确确认。`--enable-crawler` 仅是历史 `multi_mall_crawler` 开关，不是新 multi-site 授权门；未经授权不得传它、`--auto-stbchina-fallback` 或 multi-site 续跑参数。

驳回和通过都不在上述默认授权中。用户必须在最终 Excel 生成后，再次指定准确路径、F 列颜色范围和对应动作；一次授权只对该动作、该文件和预览锁定的候选清单有效。

## 固定顺序

1. **建立批次**：使用新时间戳创建 `runtime/price_audit_<时间戳>/`，并立即在其中创建状态为 `ACTIVE / STEP_1` 的 `BATCH_STATE.md`。记录授权范围和目标输出，不写认证值；其他步骤或同一步其他批次的状态不得阻塞本批次。
2. **本地预检**：用 `scripts/curl_utils.py` 解析全部 cURL；由 `scripts/auth_manager.py` 在状态不存在时一次性初始化两组 Token，之后仅从状态刷新并原子保存；确认租户和商品池；确认模型配置键；使用 `scripts.monitor_stb_fallback.load_zhaoshang_db_env` 从 `data/ZHAOSHANG_DB.env` 加载并确认四个 `ZHAOSHANG_DB_*` 键齐全，不显示值。禁止用 `/add` 做健康检查。
3. **拉完整快照**：SaaS 与中核 query 都按接口 `count` 分页到结束，使用无代理请求。分别验证 `实际行数 == count`；任何一侧不等立即停止。快照 evidence 必须记录双侧观测时间、每页 payload digest 与内容哈希；检测到 count 漂移、整页/非相邻重放、跨页边界重叠或无法证明完整性（`snapshot_observation_provable=false`）时禁止 freeze 与发布，漂移在 closeout 预算内有界重试，重试耗尽必须以明确 `FAILED`（exit 2）报告并保留诊断 reason，不得静默 `CLOSEOUT_DEADLINE` 成功。34 条 `duplicate_ordinal>0` 的合法重复必须原样保留，不得用唯一键去重。
4. **保存快照**：只写本批次目录中的 `saas_json.json`、`customer_json.json`、`fetch_summary.json` 和脱敏日志，不覆盖 `data/` 输入。
5. **关联记录**：按现有主脚本规则匹配 SaaS 与中核记录，保留全部原字段；不得放宽租户、类目或商品边界来提高命中率。
6. **补客户最高价**：每条使用自身 `documentId + fourCategoryId`。同一键只请求一次并复用缓存；有效参考价取最大值。接口失败、单参考价、无参考价分别保留状态，不用列表价或 0 冒充。
7. **模型标题校验**：先去重，每次 HTTP 只判断一对标题；代码硬上限 **256**，有效并发 = `min(配置, Provider 配额, 256)`（策略/部署配置超过 256 或非法值在启动时直接失败，并在 stderr 打印一行 `model_config_effective` 生效值；Provider 配额只降不升；历史批大小变量不放大单请求）。固定使用现有 `doubao-seed-2-0-mini-260428`（原 `260215` 接入点已被服务端关闭，2026-10-26 切换）。仅输出“同款 / 非同款”，不产生人工复核；共同身份不足时模型须说明缺失身份，明确冲突须引用双方标题原文。HTTP、超时、解析失败、第三标签或模型身份不符属于技术失败，限次重试或暂停，不伪造业务结论。新路径不使用旧 R1/R2/替代词正则否决模型结果。**包装规格是必须核验的身份维度**：客户侧记录多件包装（如 12支/盒、销售单位=盒）而商城标题未表达时，模型 SAME 必须被 `evaluate_binary_contract_guard` 确定性否决；单件/基本单位（1片/片、换算 1:1）不构成包装要求。收到 HTTP 429 后立即停止新增派发、按 Retry-After 退避并写入跨 tick 持久熔断，恢复时单探针渐进放量；已提交请求正常结算，不得以旧并发全速重来。
   校准案例来自用户确认表，先排除目标规范化 query 或 SKU 相同的案例再检索；不向模型提供目标颜色、行号、历史预测或答案。包装/计价差异保留 `quantity_note`，不增加第三答案；价格、链接等独立审计门不变。prompt、schema、案例和检索策略共同决定缓存版本；旧缓存不作为新策略结果复用。发布前持维护锁归档既有 MODEL stage 证据，旧输出不改；未终结批次的下一次自然 tick 按现有 fingerprint 机制使旧 stage 失效并重判，不等于人工重跑历史 final。增量生产默认走新策略；人工 Excel 入口须带 `--use-model`。显式 no-model 调试、历史已冻结结果及其旧标签不属于新校准验收，不擅自转换旧标签。
   人工 Excel 入口在模型阶段开始前独占创建本轮 checkpoint，每个去重结果完成后立即落盘并 `flush/fsync`，不等待招商局或最终 Excel。证据绑定完整输入、实际请求和当前 policy/schema，并保留可验证的原始响应；写盘失败必须报错。严格读回拒绝截断、重复、输入或版本漂移及缺失结果，不提供自动 resume 或历史结果复用。后续采集失败只影响采集与最终表门禁，不删除已完成的模型证据；没有真实 checkpoint 的历史占位表不能重建模型结论。
8. **生成招商局模板**：按商城/sourceId 拆分，有 URL 时优先按域名确定商城，仅 URL 空时才使用供应商关键词；商品编码必填，URL 可空，仅 URL 而无商品编码的行禁止建任务。按商城内商品编码+URL 去重，模板写到 `爬取模板/<日期>/`，不得覆盖原输入。
9. **招商局 Batch 全链路**：`--zhaoshang-task` 把模板行标准化为 `CrawlRequest`，默认经共享 `run_batch_zhaoshang_requests` 执行 `autoAddTask -> exact executeNumber materialization -> priority -> queryTaskProgress -> exact SQL result`。共享状态库存于批次目录的 `manual_zhaoshang_batch.sqlite3`，必须先持久化 intent 再 POST；响应未知时只允许按 durable identity reconcile，禁止盲目重复 POST。`purpose=legacy-step1-manual` 仅用于审计和恢复，不改变任务 identity。商城 allowlist 与严格 URL gate 只来自共享 Batch adapter；无法通过 gate 的单条 URL 才写入独立 fallback 模板并保持原 legacy 创建/导出流程，同商城其他合格 URL 仍走 Batch。大江 `b.zdet.net` 不支持招商局：不创建任务、不添加伪 sourceId，只在完整 STEP_1 的 multi-site manifest 候选数、SHA-256 和文件二次授权后走 `zdet` crawler。
10. **受控提优与结果**：Batch 只按 exact executeNumber 定位本批子任务并按 exact PK 提优，priority 与正常 harvest 使用独立预算；不按 `task_status` 过滤，完成或失败的精确有效子任务也必须回读确认为 `weight_type=-1`。结果由 `BatchSqlResultAdapter` 读取并转成现有 `zhaoshang_results` 结构，不伪造 legacy 导出 Excel。`price > 0`、`price == 0`、非法价格、无结果和 identity conflict 均沿用共享 Batch 结果契约。legacy fallback 仍遵守旧 taskName/taskNumber/mall/主键范围和回读门禁：taskNumber 不是唯一任务标识，先用商城、任务名、marker 时间窗和有效子任务数锁定精确主键，再仅按主键当前读和更新；`task_status` 不参与 priority 判断。只有 `affected_rows>0` 可称本次已提优，精确范围预查已全为 `-1` 时只能记录幂等确认；不得因混合商城而掩盖任一 Batch 失败。
    人工 Batch 的 `priority_confirmed` 只认可持久化的 `priority_status=CONFIRMED`，未知提交仍阻断；不得用后续采集 `MANUAL_REQUIRED` 抹掉已确认的提优，也不得用成功采集状态冒充缺失提优证据。部分链接身份校验失败仍保留失败、缺价和原有授权门，不伪造采集成功。
11. **回填并复算**：所有首次或后补结果都走同一回填逻辑，重新计算 `page_vs_customer_check`、`price_changed`、`over_30pct`、`final_decision`。数值 0 标记“价格为0”并整行高亮；商城爬虫明确确认商品不存在/已下架的 `NOT_FOUND`（无认证、风控或网络错误）也记为 0 和 `PRICE_IS_ZERO`，来源保留 `NOT_FOUND:原因`，按有效价格完成，不阻塞收口。超时、登录限制、401/403/405、`FAILED`/`UNKNOWN` 不得借下架文字转为 0。SaaS JSON 价与本次页面价不同必须标记价格变动。
12. **缺价门与 multi-site 兜底**：汇总招商局未覆盖、采集等待失败、导出无价格和未回填 URL；大江 URL 因不支持招商局而直接进入这个候选阶段。脚本先生成不得当作 formal final 的 review Excel 和 `multi_site_fallback/manifest.xlsx`，锁定候选数、清单 SHA-256、manifest/review SHA-256、规范化的批次目录和唯一预定 final 路径；计划生成时验证已审查爬虫提交 `1d9c91c50815af9fbd305339d88ae277e387409a` 且其工作区干净，把 `BATCH_STATE.md` 设为 `WAITING_USER` 后暂停，零本地爬取。用户对该批次准确数量、SHA-256 和 manifest 二次授权后，只能用 `--resume-multi-site-manifest` + `--resume-review-xlsx` + `--expected-fallback-count` + `--expected-fallback-sha256` 独立续跑；该入口不重跑快照、模型或招商局 add/启用/提优。候选计划准备若失败，只能对已有 review 使用 `--recover-multi-site-plan-from-review`，不得重跑原第一步命令，也不得更改原预定 final。兜底只处理 `nbdeli / guangbo / ofs / lxwlmall / qstbg / ycw / comix / tima / zdet` 的严格 host allowlist；续跑再次验证 manifest/review/hash、固定 crawler revision、干净工作区、站点/链接、final 路径和批次状态。全部预检通过后以独占创建 `execution.claim.json` 取得一次性执行权，并从已验证的内存计划和 review 字节生成只供本次 worker/backfill 使用的执行快照；claim 一经创建即视为可能已发送请求，崩溃或 worker 启动失败也不得自动删除或重跑。子进程只继承 Windows/Playwright 运行所需白名单环境变量，不继承认证、模型或数据库密钥。输出必须与锁定输入逐项一致；`SUCCESS` 价格必须是有限且非负 Decimal，0 为 `PRICE_IS_ZERO`。exit 2、全局风控 exit 3、部分/外来/重复输出均停止并保留证据，不生成 formal final，也不自动重跑。回填后必须从整张 final 的 `record_results` 检查未决状态，`PENDING_CRAWL`、`FAILED`、`CRAWLER_PROCESS_FAILED` 等不能标记批次 `COMPLETE`；既有 `NO_RESULT` 仍按原终态语义保留。完整 STEP_1 的 `WAITING_USER + count + SHA-256` 人工授权门不因增量自动兜底而改变。
13. **最终验收**：最终 Excel 行数必须等于本轮 SaaS 总数，文件可打开，所有阶段均有状态证据。`BATCH_STATE.md` 与 manifest 必须记录冻结快照上的四个完整性计数（`remote_incomplete`、`unresolved_remote_tasks`、`unaccounted_input_rows`、`missing_price_rows`，默认阈值全 0）：
    - 四计数全 0 → `COMPLETE`；
    - 仅缺价且逐条业务例外（`record_id + approved_by/at + frozen_snapshot_id + 清单 SHA-256`）完整覆盖 → `COMPLETE_WITH_EXCEPTIONS`；
    - 远端未完成/未决、输入未入账、无例外缺价 → `BLOCKED`；不得由代码自动批准例外，也不得用实时 readiness 替代冻结计数。
    普通 finalize 与 force-finalize 共用同一 `assess_completeness` 判定；`ALREADY_FINALIZED` 必须保留原降级状态，历史无 completeness 的批次显示 `COMPLETE_LEGACY_UNVERIFIED`（不得显示绿色 COMPLETE）；发布后完整性数据不可变。完成后把本批次 `BATCH_STATE.md` 改为真实状态；不得修改其他批次状态。

## Batch SQL 结果契约

`app/services/batch_sql_result_adapter.py` 只覆盖已经用生产只读证据验证的 allowlist。CNNC 当前 18 个生产商城均可逐链接走 batch；`mymro / ofs` 只有在提交 URL 可按严格已证明格式解析 product code 时才走 batch，否则该链接自动回退 legacy。adapter 按实际商城分组，以最多 100 个 exact `executeNumber` 查询 `<mall>_price.exe_number`，再按 `sku_id` 关联 `<mall>_goods`。`mymro / ofs` 以 exact executeNumber 加 submitted URL product code 作为请求身份：恰好一条 SQL result 即归属该请求，允许 result SKU、goods_no 和 URL code 变化；多条仍为 identity conflict。其他商城继续同时校验 durable expected SKU 与 URL，`qstbg / lxwlmall` 只接受已由历史样本证明的严格 URL 变体。新建 `jslink.com` URL 统一规范到 `nbdeli`；不运行 26 商城 `UNION ALL`，也不依赖不存在的 HTTP export API。商城或 executeNumber 不能精确验证时必须 fail closed。

结果为零不能直接记为 `NO_RESULT`：`task_status=00/01` 是 `NOT_YET_VISIBLE`，`03` 是 `CRAWLER_FAILED`；`02` 只有存在独立 spider-log 等终态无结果证据时才是 `TERMINAL_NO_RESULT`，否则保持 `EVIDENCE_INCOMPLETE`。该 adapter 已接入增量运行时和人工 STEP1/STEP3；正常新业务均 Batch-first，无法通过严格 URL gate 的链接逐条 legacy fallback，已有任务始终按 durable payload 恢复。

## 审计入口

先取得本轮快照，再运行。首次运行不要带任何本地脚本参数：

```powershell
$env:PYTHONIOENCODING='utf-8'
$env:TITLE_MATCH_MODEL_BATCH_SIZE='1'
$env:TITLE_MATCH_MODEL_CONCURRENCY='4'
$env:TITLE_MATCH_MODEL_TIMEOUT='180'
$env:TITLE_MATCH_MODEL_RETRY_SLEEP='5'

python scripts\audit_saas_excel_file.py `
  --input-saas-json "runtime\price_audit_<时间戳>\saas_json.json" `
  --input-customer-json "runtime\price_audit_<时间戳>\customer_json.json" `
  --curl-file "data\detail_request.curl" `
  --output-xlsx "runtime\price_audit_<时间戳>\saas_audit_final_<时间戳>.xlsx" `
  --use-model `
  --request-interval 0.5 `
  --zhaoshang-task `
  --zhaoshang-concurrency 6 `
  --zhaoshang-wait-timeout 1800 `
  --zhaoshang-progress-interval 30
```

以上模型变量在当前代码中的含义（2026-12-11 按代码核对；属于独立文件入口/进程级 adapter 配置，不是增量流水线的并发键）：

- `TITLE_MATCH_MODEL_CONCURRENCY='4'`：一次性文件入口（`scripts\audit_saas_excel_file.py --use-model` →
  `app/workflows/work_01_saas_approval_json_audit.py::_precompute_title_model_results`）自己的**线程上限**，
  不是产品模型硬上限。代码硬上限 `TITLE_MODEL_CONCURRENCY_MAX = 4`，env 只能把它往下调（1..4），默认 4；
  实际并发 = `min(该值, 待判标题对数)`。
- `TITLE_MATCH_MODEL_BATCH_SIZE='1'`：历史 work_01 批大小键；当前路径不再读取该键：`_title_model_batch_size()`
  恒返回 1，每次 HTTP 只判断一对标题，保留 `1` 与现行契约一致。
- `TITLE_MATCH_MODEL_TIMEOUT='180'` / `TITLE_MATCH_MODEL_RETRY_SLEEP='5'`：仍是有效配置（单次调用超时秒数、
  可重试失败含 429 的退避间隔秒数），保持原值。
- 每个 HTTP 调用仍经过 `ModelExecutionGate`：进程内门禁上限由 `resolve_concurrency()` =
  `min(请求, Provider 配额, 256)` 解析，429 持久熔断/ramp 后实际在途可能更低；跨进程还有
  `<coordination root>/_model_gate/<provider-scope>/` 共享槽位（槽位数由该 scope 的权威配额文档决定，
  默认 256），与计划任务 tick/`recover-model` 并发时合计受同一上限约束；不同业务日期也共享同一池。
  Provider 配额可来自进程环境或 `data/model.env`（本入口会加载并导出），首个显式值成为权威
  `provider_quota.json`，其他入口显式值不一致时 fail closed，未显式设置则采用共享值。因此“文件入口
  4 线程”只是独立入口的线程上限，不等于产品模型硬上限，也不与增量的
  `TITLE_MATCH_MODEL_MAX_CONCURRENCY` 共享键；它和 tick 的并发是**共享同一硬上限**的关系，不能相加成
  “4+12”。详见 `docs/architecture/MODEL_CONCURRENCY_BOUNDARY.md`。

当前仓库没有“拉快照 + 审计”的单一总入口，不能假装审计脚本会自动拉取最新数据。拉取阶段必须使用现有 cURL 解析/无代理工具并留下 `fetch_summary.json`；不要为每个批次新增永久临时脚本。

## 价格指数管控标记

最终表 `record_results` 出表时自动追加 `是否价格指数管控`（是/否）和 `管控说明` 两列：命中“否”的行整行标红（默认 `FF9999`），`summary` 页同时给出可推送数量与直接推送失败数量。映射用 `四级类目ID` 前 6 位对公告表 `小类代码`；公告表标记“是”才可推送，空白视为“否”，小类不在表内或四级类目ID为空同样落“否”，但无类目ID的行不标红（不把“没数据”当成“不可推送”）。

原表和人工覆盖都在 `config/category_control.json` 配置，改完下次出表生效，不需要改代码：

| 键 | 作用 |
|---|---|
| `catalog_xlsx` | 公告《通用物资价格指数管控品类表》路径，可随时替换；环境变量 `CNNC_CATEGORY_CONTROL_CATALOG` 可临时覆盖 |
| `overrides` | 按 6 位小类代码或 8 位四级类目ID 覆盖为 `"是"` / `"否"`；例 `{"241799": "是", "150599": "否"}` 即把前者改成可推送、后者改成不可推送 |
| `include_sheet2` | 主表缺失的品类是否回退 `Sheet2` 取名称与标记 |
| `mark_scope` | `row` 整行标红（默认）/ `cell` 只标这两列 |
| `fail_fill_color` | “否”的底色，6 位十六进制 |
| `enabled` | `false` 恢复历史行为（两列留空、不标红） |

配置写错或品类表读不到时只降级为未启用并在 `summary` 注明原因，不阻断出表。改配置后可用 `python -m pytest tests\test_category_control.py -q` 自查。

## 审计后受控驳回

只有二次授权成立时才可使用 `scripts/reject_saas_audit_excel.py`。认证固定使用 `data/sass-bohui.curl`。脚本默认取 `record_results` 中 F 列固定填充色 `FFFFC7CE` 和 `FFFFFF00` 的行；用户只授权黄色时必须传 `--fill-colors yellow-only`，要求 U 列“客户价”非空时还必须传 `--require-customer-price`。脚本按表头“客户价”定位，空值或空白字符串不得进入清单，数值 0 视为非空。全部模式都锁定 `tenantId=188605` 和 `commodityPoolId=222`，执行时必须提供预览得到的候选数与清单 SHA-256。

写入前必须完整分页查询当前待审集，候选任一不在待审集就暂停；若用户后续授权排除已处理行，必须重新锁定排除数、剩余数和新清单 SHA-256，写前数量再变化就再次暂停。每批只有 `rspCode=0000` 才记录成功，任一异常就停止后续批次。全部返回成功后再查待审集，候选仍有遗留时不得报告全部完成。日志只写新 `runtime/saas_reject_<时间戳>/`，不记录 Cookie 或 Token，不覆盖审计表。

## 审计后受控通过

只有用户对指定最终 Excel 二次明确授权“通过”后，才可使用 `scripts/approve_saas_audit_excel.py`。认证固定使用 `data/sass-tongguo.curl`，不得改用其他 cURL；脚本通过 `scripts/curl_utils.py` 解析其 approve 请求并安全派生无筛选的只读 queryAll。脚本只取 `record_results` 中 F 列不是固定红色 `FFFFC7CE`、也不是固定黄色 `FFFFFF00` 且完整分页查询后当前仍待审的行；用户要求 U 列“客户价”非空时必须传 `--require-customer-price`，脚本按表头定位，空值或空白字符串排除，数值 0 视为非空。全部模式都锁定 `tenantId=188605` 和 `commodityPoolId=222`；红/黄色行无论当前状态如何都不得进入通过清单。

先运行不带 `--execute` 的只读预览，由脚本通过 `scripts/curl_utils.py` 解析本地 cURL、绕过代理并分页取得当前待审集，输出候选数和清单 SHA-256。同一 `vCommodityId + skuId` 在 Excel 出现多行时，清单保留全部来源单元格，写入 payload 只提交一个业务键。执行时必须同时提供预览的候选数与 SHA-256；任一变化立即暂停。每批调用 `sameAudit/approve` 后只有 `rspCode=0000` 才记录成功，任一异常停止后续批次。全部成功后重新完整分页，目标候选遗留数必须为 0。证据只写新 `runtime/saas_approve_<时间戳>/` 的 `approve_manifest.json`、`approve_events.jsonl` 和 `approve_summary.json`，不记录 Cookie 或 Token，不覆盖审计表。

## 必须暂停

- SaaS 或中核实际分页行数与 `count` 不一致；快照无法证明完整性或被标记不可证明。
- 中核 query/detail 认证、代理或请求头大小写异常；认证中断（`CnncAuthUnavailable`）按 auth-paused/`WAITING_USER` 处理，不重试到终态、不烧 DETAIL attempt。瞬时认证异常（`AUTH_RETRY_FAILED` / `BROWSER_START_FAILED` / `AUTH_REFRESH_DEADLINE_EXCEEDED` 等）同样停止当前 Tick 并退还已领取 attempt，但不要求人工登录，下一 Tick 自动重试；已确认失效的登录态（`SSO_LOGIN_REQUIRED` 等）才进入人工登录条件。
- 模型配置存在但持续失败；并发/超时参数无效或超过硬上限（启动即失败）。
- 收到 HTTP 429 且持久熔断未恢复；不得自行放量绕过。
- 招商局 `/add` 认证失败、payload/模板错误、任务创建或启用失败。
- 优先级复合身份或主键范围异常、存在待更新行但实际更新 `affected_rows=0`、回读未全部为 `-1`、需要放宽 SQL 才能继续。
- 招商局未覆盖、导出无价格或仍有未回填链接，且用户尚未授权脚本兜底。
- 价格异常待复核（比值 >50×、同文档分布异常、单位口径不一致）未经人工确认；不得自动驳回或放宽。
- multi-site manifest/输入错误、worker 异常，或任一站触发全局风控停止。
- 最终 Excel 行数、价格回填数或决策统计无法对账。
- 完整性评估为 `BLOCKED` 或 `COMPLETE_WITH_EXCEPTIONS` 例外不完整/SHA 不一致/快照不一致。

## 完成汇报

至少给出：SaaS 总数、中核总数、客户价状态分布、模型结论分布、招商局成功/失败商城、priority 更新/幂等确认任务数、招商局回填数、multi-site 兜底站点/exit code/回填数、0 价格数（含有证据的下架/不存在业务零价）、明确 `NO_RESULT` 数、价格变动数、最终决策分布、缺价数、输出和日志路径。`NO_RESULT` 表示没有采集结果且未确认商品下架/不存在，保留原缺失证据、价格留空；不得与已确认 `NOT_FOUND` 的业务零价合并。

## v1.3（2026-12-21）文件身份、新版展示与审批边界

- 旧正式表 `record_results` 及原来精确 F 列颜色候选规则保持不变：`FFFFC7CE` / `FFFFFF00` 才是原审批边界，六位 `FFC7CE`/`FFFF00` 等回读色不擅自提升。旧表金样业务键、候选数、清单 SHA-256、二次授权都要回归核对；不迁移、不重写已生成旧正式表。
- 新即时结果快照由 `app/services/instant_audit_export.py::create_instant_snapshot_export` 生成：仅 `当前结果` + `说明` + 隐藏 `_cnnc_file_identity`，不附带 `record_results`；独立 `export_id`/幂等键，只读同提交点，tmp 写入、重开校验、SHA-256、同卷无覆盖发布、原子登记。不可审批、不能用审批脚本选行；超时/失败无登记、无迟到文件。详见 Dashboard 手册。
- 隔离可选的新版正式展示由 `app/services/audit_display_v2.py::write_formal_final_v2` 与 `FormalV2WorkbookMaterializer` 产生，主表只能是 `record_results_v2`，同样不得附带 `record_results`。写入前由未改的旧 writer 生成业务内容与风险色；随后在 F 表头必须为 `互联网标题`（唯一且在第 6 列）时，仅对最终 `title_match_result == NOT_SAME` 的行把对应 F 格设为固体填充 `FFFFEB9C`；空互联网标题、旧策略、超价/受控风险行仍覆盖 F，其他风险填色、值、原提示/链接、格式保留，不依赖条件格式或旧结论列开关。同款、无结论、技术失败、未完成行不涂；快照只涂已完成且有最终非同款结论的行，中间结论/失效阶段不涂。
- 业务口径、业务键/输入摘要、writer 合同版本（`legacy-workbook-v1` vs `formal-workbook-v2`）、展示版本（`legacy` vs `formal_final_v2`）、清单 SHA-256 与工作簿哈希分开保存/校验。同一业务输入已有旧版无黄色工作簿时，新版使用不同输入摘要/展示合同，不能命中旧缓存或覆盖旧文件；缺侧车恢复须重验 v2 身份并重建 v2 清单，篡改/表头漂移/标记丢失会拒绝。
- **fix05 历史（审批已被 fix06 替代，以下保留原文）**：审批政策未获授权，仍待决定；新快照和新版正式表对 approve/reject 两个旧颜色规则入口双向拒绝（先于 cURL/认证），不定义任何新格式的“结构化通过/驳回映射”。旧 `record_results` 合法 final 保留原受控行为；当前生产默认 writer/输出/审批文件未切换。新版正式表将来是否禁审批或另立受控选行规范，必须由业务明确决定并单独验收，本开发不自行扩权。
- 隔离测试入口：`test_cnnc_file_identity_gate.py`、`test_cnnc_legacy_loader_identity_p0.py`、`test_audit_display_v2_c2.py`、`test_instant_audit_export.py`、`test_instant_export_api.py`；只生成临时合成文件，不触碰真实业务表。
- 校验正式表时同时比对原始模型值和中文展示值。旧复核表与正式表共用结果页，按说明、复核专用列组或汇总标记判别，改名不改变身份。带复核标记的文件在读取认证前阻断旧版驳回；旧版通过入口继续遵循参照版本原有规则（只选 F 列非红非黄且当前仍待审的行），不新增资格。新快照和 `formal_final_v2` 对通过、驳回均先于认证拒绝。
- 快照保留源列与状态、原因，末尾依次附客户价、采集页面价和标题匹配结果。按业务日和当日锁定策略核验详情与模型指纹。二分类还需要已核验的属性和模型输入证据。采集以商品、SKU、完整链接及采集指纹定位，含多义或无效价格时留空并标明原因。按首个未完成原因互斥计数。逐行回读核对值、公式类型和 F 列填充，登记前超时不发布下载入口。同键重取先验原文件。发布目录须支持同卷硬链接。
- fix02 对二分类属性证据继续核对所属文档、类目、容器计数、合并条目和属性内容摘要；采集必须同时带当日已锁定的商城与后端版本，缺策略字段不再退化为任意匹配。键为商品、SKU、完整 URL、商城及后端版本，另核对采集指纹。
- 回读同时验证安全超链接、文本类型、逐行状态、未完成主原因分类与总数，以及 `说明` 页的导出 ID/完成时间；登记写盘超时、同名冲突或磁盘失败时仅移除本次刚创建且未登记的硬链接，既有文件不动。请求时间、捕获时间、说明页整理完成时间与登记记录的成品时间分别记录，不再把渲染前时刻写作成品完成时间。

## fix06（第五版，2026-12-24）临时提前出表

- 已批准：下午可生成**临时提前出表**，由正式 `write_audit_workbook` 生成同一 `summary`/`record_results` 结构，但独立 `early_exports` 命名空间、独立 summary、A/B/C 分类且 C 追加列留空/无填充；不是正式 final，不写正式 manifest/FINALIZED/租约/冻结/18:00 调度。旧 `instant_audit_export.py` 与 early 共用 `delivery_namespace.py` 同一参数化 R4 生命周期，旧根、旧提交/登记格式、下载字节与错误码不变。A/B/C、C 有效页价参与同文档分布、冻结表头金样、真实 R4 命名空间、新 API 与旧页签转接详见 `STEP_1_DASHBOARD.md` 末节及 `docs/acceptance/FIX06_EARLY_CLOSEOUT_V5_20261224.md`。
- 审批变化：approve/reject 仅对实时正式登记门禁确认的真实 FINALIZED 正式 `record_results` 表（同一打开句柄全字节 SHA-256 恰好命中一条有效登记）开放；单条坏历史候选只记诊断并跳过，不阻断无关有效条目，也不得作为授权依据；只有根不可信或无法枚举才全局 fail-closed，多条有效同摘要仍按歧义拒绝。临时提前表、progress snapshot、`formal_final_v2`、无登记旧 legacy_final/历史 review 一律拒绝。保留原 F 列颜色精确边界、只读预览、候选数/清单 SHA-256 和准确文件/数量/SHA/动作二次授权；细节以 `AGENTS.md` 为唯一权威。
