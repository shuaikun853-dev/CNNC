# SaaS 参考链接与商城采集结果：数据存储与取值发现（2026-12-17）

范围：中核 SaaS 租户 188605、商品池 222、Demo 爬虫环境；MySQL 8.0.45（此前实例核查）。本记录整理用户现场只读查询、字段元数据及样本输出，**不是生产接口契约，不是改造审批**。不含完整客户链接、商品标题、认证信息、连接串、原始客户数据或真实任务清单。根 AGENTS.md 禁止 Agent 执行 SQL（仅保留既有招商局窄例外），本记录的查询仅供人工/DBA 在授权下进行。不要据此新增自动数据库访问或修改业务流程。

关联：[召回异常专项手册](SAAS_REFERENCE_CRAWL_RECALL_STALL.md) · [原表结构](SAAS_REFERENCE_CRAWL_SCHEMA.md) · [94 商城取值库映射（CSV）](SAAS_CRAWLER_MALL_STORAGE_20261217.csv) · [第一步现行手册](STEP_1_PRICE_AUDIT.md)。

## 1. 本次证据支持的链路

1. SaaS 商品清单产生普通搜索词任务和可能存在的参考链接 URL 任务。参考链接任务 ID 前缀为 reference_crawl-，task_table_188605.query_str 可保存链接，shop_code 是商城编码，reference_id 关联商品清单 id；不能过滤掉 table_name 为空的 URL 任务。
2. 中控 Demo 主表 central_control_sub_demo.s_task_info 的 exec_num 对应 SaaS task_id，task_type='3' 是 URL；该任务执行后 shopping_spider.spider_sync_log 或其历史表 spider_sync_log_complated 中能按完整 execution_number 精确查到。同一个任务可能有多条重试记录。
3. 已采集参考链接样本在日志出现 sign（商城）、url、goods_no、spider_type=3、spider_state=1、crawl_time、push_time、push_state='0000'。其中 data_source='onecode_data_crawl_demo' 是本次任务来源标识，**不是实际商品价格所在数据库的证明**。
4. 本次实查商品价格实际位于 shopping_spider 的分商城 *_price 与 *_goods 表；SaaS 候选落库位于 saas_compare_price.search_table_188605。SaaS Search 的 task_id 在已验证参考链接样本为空，因此不可依靠它与 URL task_id 唯一关联；要按 commodity_list_id、商城、SKU、链接/规格与时间交叉校验。
5. onecode_data_crawl_demo 中还发现 dc_main_task_info、dc_task_execution_info(_completed)、按商城分表的 dc_subtask_info / dc_crawl_options_info 及对应日志；当前仅确认目录存在，未确认其完整 DDL、数据路径或是否需要访问。saas_onecode_price.jd_goods / jd_goods_details 也存在，不能把它们与 shopping_spider 同名表混用。

**未证实**：所有客户链接都必定会生成 URL 任务、所有商城均支持 URL 采集、URL 任务的回调成功必定表示有有效商品或价格、SaaS 一定以某个字段直接复制得到价格、所有参考链接都会成为同款。SaaS 同款稽核结果和客户提供的参考链接价格是不同概念；不能直接用召回同款或任意商城的最便宜价格替代客户链接。

## 2. 表目录、共同字段和索引口径

现场 1465 行字段元数据（TABLE_SCHEMA、TABLE_NAME、COLUMN_NAME、COLUMN_TYPE、COLUMN_KEY）及商城表目录生成附表 CSV。本次在 shopping_spider 找到 94 个 *_goods 表，其中 88 个商城有同名 *_price 表。目录另见 91 个对应 *_goods_details 表（详情表目录存在，不代表列结构已核对）。CSV 只记录表结构与取值候选，不含客户商品记录。

| 表型/字段 | 本次核查 |
|---|---|
| *_goods.goods_no / sku_id | 94 个均存在；93 个 goods_no 标为 MUL，94 个 sku_id 标为 MUL |
| *_goods.url | 94 个存在 |
| *_goods.title / price / cost_price / sub_title / brand_name / sku_state | 各 93 个存在；every_goods 未发现这些字段 |
| *_price.goods_no / sku_id / price_type / price_value / change_time / prev_price_value / prev_change_time | 88 个均存在；实际各字段类型见 CSV/现场元数据；历史价格、价格类型须区分 |
| *_price.goods_no / sku_id | 88 个 goods_no 标为 MUL，50 个 sku_id 标为 MUL，其他无此标识 |
| 无同名独立 *_price 表 | 1688、ec、every、jdgc、oppo、taobao；不能猜替代表；every_goods 连 price 字段也未发现 |
| 无同名 *_goods_details 表（目录） | every、gds、oppo |

COLUMN_KEY=MUL 不等同于确认单列前导索引、索引名称、唯一性或实际查询计划。真实接入前必须核实目标商城 SHOW INDEX、列类型/字符集、价格类型和 EXPLAIN。不要用任意商城编码拼接 SQL 标识符，只有明确审核过的固定白名单映射可考虑接入。以 CSV 为探索清单，不是自动启用清单。

京东/苏宁额外实查：goods.execution_number varchar(255) MUL、goods.BATCH_NUMBER varchar(255)、goods_details.execution_number varchar(255) MUL、price.exe_number varchar(255) MUL。这里只确认字段存在及 MUL 标识，不保证其一定保存本轮任务 ID，也不保证其他商城同列。

## 3. 已验证价格样本（2026-12-17 前后）

六个参考链接 URL 任务：jd、colipu、comix、nbdeli、zjmi、qstbg。六个样本均命中 *_price.price_type='sales'，且该记录 change_time 与对应 URL 任务日志 crawl_time 一致；五个按 goods_no 关联商品表，商品表 price 与 price_value 相同。qstbg 出现内部编码不一致，见下节。此次样本支持 URL 采集价格可以从该库取到，但不证明全商城或所有 price_type 都有相同语义。

| 商城 | 样本价格（元） | 验证说明 |
|---|---:|---|
| jd | 478.57 | raw goods.price=price.price_value；SaaS Search price=4785700；同一 SaaS 行 sales_price=5025000，不能误当 478.57 的来源 |
| colipu | 388.00 | goods.price=price.price_value |
| comix | 193000.00 | 同上；这不意味着齐心普通搜索失败已经修复 |
| nbdeli | 8000.00 | 同上 |
| zjmi | 14366.00 | 同上 |
| qstbg | 118.80 | price.goods_no 与 goods.goods_no 不同；SKU、链接和价格核对后匹配 |
| suning | 62.90 | 另一个普通 Search 候选样本，raw price_value=goods.price，SaaS price=629000，时间与 SaaS crawler_time 相同；非 URL 任务端到端证据 |

数据单位：上述京东和苏宁样本支持 shopping_spider 原始 DECIMAL 金额以元计、SaaS Search.price 以 1/10000 元计，该规则仍需对实际步骤一输入/输出及其余商城核对。金额使用 Decimal 等精确表示，禁止浮点随意四舍五入，避免二次 /10000。价格表 sales 与 SaaS sales_price 的名称类似但样本值不同。

时间：6 个 URL 样本同时间，是有效关联证据；不能推广为 change_time 永远等于采集时间。京东参考链接的 Search.crawler_time 早于本次日志 crawl_time（12-15 vs 12-17），说明仅凭 Search.crawler_time 不能证明本轮最新。需要判定采集发生时间、价格记录时间、任务完成/推送时间和读取时间各自语义；过期、未来时间、时间漂移、同时间多条冲突均不可直接算命中。

## 4. 关联规则与 qstbg 反例

- 监控商品编码（商品池 MY_COMMODITY_ID / 商品清单 commodity_id）、商品清单 BIGINT id、商城 SKU、爬虫内部 goods_no 和完整 task_id 是不同标识。不得互代或转浮点。
- 对已知 URL 任务：SaaS reference_id -> task_id -> 当前/历史日志 execution_number -> sign、url、goods_no、crawl_time。价格记录优先按明确商城 + 精确 goods_no 查询；还要校验 sku_id、price_type、时点、链接、销售单位/规格/变体与有效性。
- qstbg 实测价格表 goods_no 为爬虫生成编码、商品主表 goods_no 为商城自身商品编码，二者不能相等连接；两表 sku_id 一致，且链接和商品名称核验后 118.80 元相符。不能全商城硬编码 goods_no 等值 join，也不能降级成仅 SKU 相等即命中；该特殊商城仍需独立验证 SKU 索引、唯一性和 URL/身份。
- 历史重复记录：苏宁同一 SKU 关联可产生多条不同历史时点的 price 行；不能按任意第一条、MAX(price)、MAX(comment)，或把多条评论数相加。历史审计只能选目标时点允许的已验证记录，不能使用之后出现的价格。若没有可靠排序/唯一记录，标记冲突，交给现行预爬流程。
- 京东、苏宁商品表/价格表记录可能是全商城共享，不证明其一定来自本租户本轮任务；若采用跨任务复用，需要明确身份、时效和业务授权，不可按 SKU 把其他客户的价格、账户报价、会员折扣、配送区域或数量阶梯价当作当前参考价。

## 5. 京东和苏宁评论总数

| 数据位置 | 京东 | 苏宁 |
|---|---|---|
| 商品表评论 | jd_goods.comment varchar(255) | suning_goods.comment varchar(255) |
| 商品详情表评论 | jd_goods_details.comment varchar(1000)，评价概述 | suning_goods_details.comment varchar(500)，商品评价 |
| 价格表评论 | jd_price.comment varchar(50) | suning_price.comment varchar(50) |
| SaaS 评论总数 | search_table_188605.comment_num varchar(32)，注释评论总数 | 同左 |
| SaaS 评论详情 | search_table_188605.comment varchar(255)，注释评论详情 | 同左 |

苏宁：最初 3 个 SKU 对应 137 条关联输出，商品表、价格表、SaaS 评论总数均为 0，详情表评论及 SaaS 详情为空。其后非零 SKU 的同时间记录（2026-12-16 12:14:14）价格 62.90 元、三个评论数字段均为 2，另有多条历史价格记录。**已验证一个非零样本及同时间一致性**，可将 suning_price.comment 作为同一价格记录的优先候选，仍不证明所有数据都是准确累计数或直接复制关系。

京东：同一 URL 样本三个评论数字段均为 0，详情表为空；后续有限 Search 范围、URL 任务样本没有查到非零。对 jd_price 限定 goods_no 时间段抽取最多 1000 个原始记录、优先排序非零的查询返回的前 20 条全部为 0，因此本次有限样本未见非零。**字段位置核实、非零语义待验证**。不能断言全部京东商品真实零评论，可能是采集接口没有返回或默认填零，需开发核对采集代码/响应。不要把 jd_goods_comment 或其分片的评论明细行数当评论总数。

建议保留原始 comment 字符串与质量标签（缺失、零值未证实、非零数、展示近似值如万+、解析失败）；不把 NULL/空/无法解析强制变 0；不把近似展示值变成精确数。是否达到步骤一有效数据要求取决于业务规则，不能以非必要评论字段阻塞已验证的价格，也不能绕过必须的评论数校验。

## 6. DBA 人工只读查询模板

先小范围验证实际 schema 和索引。下列占位符必须由人工替换为本次实际锚点；不要直接运行历史 ID；不创建表、不修改状态、无临时 SQL 自动执行授权。字符串保留引号、同库同字符集比较，不对索引列施加 CAST 或函数做匹配；必要转换在小输入侧完成。

```sql
-- A: 当前及历史日志分别按已知完整 URL 执行编号查询，归档表大，勿按 error_msg 全表搜索。
SELECT pid, execution_number, sign, goods_no, url,
       spider_type, spider_state, crawl_state, push_state, crawl_time, push_time
FROM shopping_spider.spider_sync_log_complated FORCE INDEX (idx_ex)
WHERE execution_number = '<本次精确执行编号>' AND spider_type = 3;
-- 当前表同字段，索引 idx_ex；按已知执行编号查询，合并后按尝试记录区分。

-- B: 已知京东 goods_no，先看有限的价格历史（先 EXPLAIN；不要把最新一行未经验证就定义为本轮）。
SELECT goods_no, sku_id, price_type, price_value, comment,
       change_time, prev_price_value, prev_change_time
FROM shopping_spider.jd_price
WHERE goods_no = '<精确goods_no>' AND price_type = 'sales'
ORDER BY change_time DESC
LIMIT 20;

-- C: 商品身份与 URL；qstbg 等 goods_no 不一致的商城另用已验证索引的精确 SKU 查询。
SELECT goods_no, sku_id, title, price, comment, url, sku_state
FROM shopping_spider.jd_goods
WHERE goods_no = '<精确goods_no>';

-- D: 按商品清单 ID / 商城 / SKU 查询 SaaS 候选，task_id 不一定有值。
SELECT id, commodity_list_id, task_id, vendor_name, sku_id, sku_name,
       ext_link, price, sales_price, comment_num, comment, crawler_time, audit_result
FROM saas_compare_price.search_table_188605 FORCE INDEX (idx_listId)
WHERE commodity_list_id = <清单BIGINT主键>
  AND vendor_name = '<已知商城>' AND sku_id = '<已知SKU>';
```

其他商城字段必须以附表/现场 DDL 为准，不盲目照抄京东查询。价格历史按已知 goods_no（或验证过的 SKU/执行编号索引）进行小批次查询；避免对亿级日志/历史价格表执行无索引跨表 JOIN、宽 LIKE、全表聚合或全表 COUNT；LIMIT 不是执行成本保证。缺索引、字符集不匹配、估算行数高或超时须停并请 DBA。

## 7. 下一步：仅探索 CNNC 第一步客户链接预爬复用

提议（未获实施授权）：在原有客户链接预爬的输入、输出与授权不变的情况下，先验证数据库/受控只读数据源可提供的同一客户链接数据；命中且满足身份、SKU、单位、金额、时效、数据质量、租户和业务价格条件的链接可避免重复抓取；未命中/不确定/过期/不支持的链接仍进入原有预爬及其既有授权门禁。必须先调查真实生产调用路径、价格来源、仓库 SQL 红线、连接与授权、回退风暴和现有测试，形成设计并经独立审查后才可开发。

当前不更新 STEP_1 的行为、不改 AGENTS.md 规则、不引入数据库客户端、不修改生产配置、不做自动补爬或任何生产写入。实际命中率、数据库读压、性能改善、JD 非零评论语义、全部商城支持情况尚未验证。