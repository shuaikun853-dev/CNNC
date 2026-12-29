# 第一步同款二分类策略（attributes_binary_v1）

> 本文件是 `attributes_binary_v1` 短提示词二分类策略的运维手册。它不授权任何生产写入；驳回/通过/补推仍按 `AGENTS.md` 的窄例外单独授权。策略开关与生效日只决定**新创建**的第一步批次是否使用新策略。

## 1. 它是什么

- 程序按原始属性名精确分三组（技术身份/包装与销售配置/技术规格），只精确去重，保留 0/false/缺值/冲突。
- 模型只看到：冻结短提示词 + 一份紧凑 JSON（`中核商品.标题`、`中核商品.属性`、`商城商品.标题`）。单请求一条候选。
- 属性组顺序为 技术身份 → **包装与销售配置** → 技术规格，包装数量与销售单位先呈现；提示词明确要求先核对包装数量与实际计价口径（盒/片冲突、数量缺失判非；同包装同口径不因单位别称判否）。该版本为 `attributes_binary_v1+packaging-unit-priority-v2`，提示词 hash 变化即契约变化。
- 返回只接受 `{"是否同款":"是同款|不是同款","原因":"非空"}`；程序映射 `SAME`/`NOT_SAME`。
- 非法/缺字段/空原因/`无法确认`/其他标签 = **技术错误**（`ModelResponseContractError`），进入既有有界技术失败路径，绝不按“不是同款”处理，也不产生 `MANUAL_REVIEW` 第三业务标签。
- 不套用旧长提示词、`_apply_substitute_risk_guard` 人工复核降级、硬规则二次改判。

## 2. 开关、生效日与契约钉选

配置：`config/same_product_match.json`（非密钥，纳入发布包 SHA）。

| 字段 | 含义 | 边界 |
|---|---|---|
| `enabled` | 功能开关 | 布尔 |
| `policy_version` | 只接受 `attributes_binary_v1` | 其他值=配置错误 |
| `effective_business_date` | 生效业务日（`YYYY-MM-DD`） | 启用时必须填；缺失/非法=配置错误 |
| `request_timeout_seconds` | 单请求上限 | ≤180 |
| `max_concurrency` | 模型并发 | **≤256（代码硬上限，唯一权威）**；有效并发 = `min(配置, Provider 配额, 256)`；策略/部署配置超过 256 或非法值 → 启动即失败；Provider 配额 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY` 只降不升；canary/首批上线仍建议从低并发开始 |
| `batch_size` | 必须 1（一条候选一请求） | 非 1=配置错误 |
| `max_attempts` | 每唯一输入总 HTTP 次数 | ≤3 |
| `max_elapsed_seconds` | 每唯一输入累计主动等待 | ≤300 |
| `highlight_not_same` / `not_same_fill_color` / `highlight_scope` | 终表非同款标黄 | 颜色不得为 `FFC7CE`/`FFFF00` |

选择顺序（固定，见 `app/services/same_product_match_policy.py`）：

1. 该业务日已有钉选契约 → **直接沿用**（同日续跑、进程重启都继续同一批次，不要求本次调用创建该批次）；契约漂移 → 暂停（`SameProductContractDriftError`）。
2. 已有 run 但未钉选 → 固定 `legacy`（不会被部署“热切”）。
3. 本次调用新建的 run 且业务日 ≥ 生效日 → 新策略。
4. 其他 → `legacy`。

钉选写入使用既有 `DailyAuditStore.update_daily_metrics`（`matching_contract`），不新增 SQL。契约包含策略版本、模型标识、提示词 hash、响应协议版本、属性规则版本；并发/超时等运行参数**不**进入契约。

## 3. 等待与重试

- 新策略模型阶段：`model_timeout_seconds=180`，实际等待 = `min(180s, tick 剩余, 本输入剩余)`。\n- **每次调度尝试只发 1 次 HTTP**；同一输入总次数（≤3）与累计等待（≤300s）由持久化调度统一限制，适配器内不再嵌套重试。一次性文件入口同样只有一层重试。\n- 模型返回后按单调时钟重新核对截止时间；超时返回记技术失败，不能记 SUCCESS。\n- 遇到 429 立即停止本 tick 继续派发新批次（在途批次照常结算），并写入**跨 tick 持久熔断**（记录 Retry-After、按 60→300s 退避、期满单探针、成功后渐进放量）；下一 tick 不得以旧并发全速重来。所有模型入口（tick / recover-model / 文件入口 / CLI）共用同一门禁与熔断。
- Detail / 招商局仍用各自既有超时（`external_timeout_seconds` 默认 60s），不被放大。
- 每唯一输入最多 3 次 HTTP、累计主动等待 ≤300s，跨 tick 持久化；HTTP worker 内不再嵌套 3 次重试。
- 并发收尾使用**一个共享 deadline**（`effective_model_timeout_seconds + 5`）；仍存活 worker 的批次不接纳迟到成功、不越过租约写状态，并以**可重试技术失败**（`MODEL_LATE_RESPONSE` / settle deadline exceeded，`retryable=1`）落库，由下一次 punctual 重试幂等恢复，不永久人工失败。
- 403/405/验证码/429/登录限制：停止新请求并保留状态；不换代理、不绕限制。

## 4. 缓存与证据

- 持久阶段键包含 `model_prompt_version=BINARY_PROMPT_VERSION`（提示词+协议+属性规则 hash）与实属性；legacy 的历史成功不可能被新策略复用。
- 成功结果写入编排器本地生成的 `_customer_attributes_key`、`_matching_contract_hash`、`_model_input_fingerprint`（不信任模型回传）。
- finalizer 在出表前重算并核对：属性键、契约 hash、真实输入指纹；任何不匹配 → `FinalizeBlocked`，不得把旧 SAME 绑到新输入。
- 新策略把 `matching_contract` 加入 `frozen_snapshot_evidence`；legacy 的 manifest/Excel 哈希语义不变。
- 新策略行必须等 Detail 成功后才进模型；列表属性为空不能绕过 Detail 失败。

## 5. 终表标黄（非同款）

- 仅新策略、且 `highlight_not_same=true` 的批次：`title_match_result=NOT_SAME` 的行在正式终表把**同款结论列和原因列**标浅黄 `FFEB9C`；`highlight_scope` 只接受 `cell`（行级会改到 F 列，已禁止）。\n- **F 列（互联网标题）与正式表其它列保持原色和原布局**；标黄不参与任何通过/驳回筛选，不改变候选集。
- 优先级：价格指数拦截色 > 超高 30% 整行红 > 非同款浅黄 > 既有结果列高亮。
- **绝不使用** `FFC7CE`/`FFFF00`：这两个颜色是 `reject_saas_audit_excel.py` 与 `approve_saas_audit_excel.py` 判定的 F 列（互联网标题）审批边界；复用它们会改变可驳回/可通过集合。加载配置与渲染时都会拒绝。
- 旧批次不因部署自动重跑、改判或重写 Excel。

## 6. 技术失败与业务失败

| 情况 | 结果 |
|---|---|
| 缺模型配置（`TITLE_MATCH_MODEL_API_KEY/BASE_URL`） | `ModelConfigurationError` → 技术失败，不是 `MODEL_UNAVAILABLE` 业务标签 |\n| 详情缺失/结构异常/文档或类目不属于目标 | `AttributeEvidenceError` / `AttributeEvidenceRequired` → Detail 技术失败，模型不运行 |\n| 实际配置模型与批次契约模型不一致 | `ModelConfigurationError` → 技术失败，不把旧标记贴到另一个模型的响应 |
| 超时 / 401/403/429 / JSON 错 / 缺字段 / 空原因 / `无法确认` | 技术失败（有界重试→durable 终态），不是“不是同款” |
| 空互联网标题 | 业务 `NOT_SAME`，原因须含缺少互联网标题及关键证据 |
| 关键型号/容量/尺寸/功率/量程/包装数量缺失或冲突 | 业务 `NOT_SAME` |
| 普通辅助参数未写 | 不单独判非 |

## 7. 回退

1. `-Apply` 之前：发布包 `release_manifest.json` 的 `prod_original_sha256` 是回退基准；白名单原文件在部署时备份到 `<ReleaseDir>\backup_<ts>\`。
2. 切换中/尚无新策略状态：`scripts/rollback_same_product_policy.ps1 -Apply` 按备份逐文件原子还原，并删除本次新建文件。
3. **新策略批次已写入状态后，不要把老程序指向它继续跑**（旧 finalizer 不认识新标记）。此时保持已钉选契约或用兼容版本修复；不得删库、删字段、把新 SUCCESS 改回旧状态，也不得把未完成同款转成非同款。
4. 功能开关回退只影响**尚未建立**的新批次；已钉选批次不热切。

## 7.1 一次性文件入口（scripts/audit_saas_excel_file.py）

- 使用 `--use-model --same-product-policy attributes_binary_v1 --business-date YYYY-MM-DD` 并提供详情 cURL。新策略断点按新协议核验实际请求哈希与原始回包；没有详情属性证据的行保留技术状态，不计为待恢复的模型回复。相同商品的详情可共享，列表属性只来自各自的行。

- `--same-product-policy legacy|auto|attributes_binary_v1`（默认 legacy）与 `--business-date`：`auto` 按 `config/same_product_match.json` 与该业务日判断；显式选择新策略但未启用/未生效时直接报错，不静默退回标题判断。
- 选中新策略时，即使已有客户价也查询详情并核验属性；原客户价按行保留（同一 documentId 多行共享详情响应，但每行价格不串写）。
- 属性核验与增量入口共用 `verify_detail_attribute_evidence`：先单独核验详情归属与容器，再与列表属性精确去重；列表 `specs` 不能代替详情证据。
- 详情失败/未核验的行保持技术状态（`attributeStatus=UNVERIFIED`，`title_match_result=MODEL_UNAVAILABLE`），模型调用 0 次。
- 关闭新策略（默认 legacy）时，原入口行为与缓存语义不变。

## 8. 验收与证据

- `tests/test_same_product_binary_policy.py`：短协议、非法响应、开关/生效日、契约钉选与漂移、单请求批处理、180s 上限、标记。
- `tests/test_same_product_release.py`：发布配置边界、终表标黄、保留色拒绝、审批边界一致性。
- 366 行离线回放：`replay/replay_report.json`（239/127、逐行原因、127 行标黄、314 唯一请求、0 提示词漂移）。
- 只读 canary：`canary/canary_report.json`（1 并发、≤10 样本、技术失败单列）。
- 上线前必须再核对生产原哈希；发布包绝对路径、manifest SHA、生效业务日、将短暂停止/恢复的任务名以交付摘要为准。
