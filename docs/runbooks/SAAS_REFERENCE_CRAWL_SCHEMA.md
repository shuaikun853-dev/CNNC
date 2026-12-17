# 中核 Demo：SaaS 召回与爬虫中控表结构备忘（2026-12-17）

适用：tenant 188605、pool 222；MySQL 8.0.45（查询时实例版本）。以下是本次用户实查的 DDL、SHOW INDEX、查询结果中已验证的**字段及索引快照**，不是全量数据库 DDL备份，可随版本变化。禁止用本文 CREATE/ALTER/UPDATE 直接替换真实表。未取得的列类型和索引明确标注未知；再次操作时先核对实际分表和索引，不需要每次重复发现已核对字段。

相关：[专项手册](SAAS_REFERENCE_CRAWL_RECALL_STALL.md) · [事故复盘](../incidents/2026-12-17_REFERENCE_CRAWL_RECALL_STALL.md)

## 1. 实际数据库与关联关系

| 库.表 | 用途 | 关联键 |
|---|---|---|
| saas_onecode_price.commodity_pool_188605 | 监控商品池 | MY_COMMODITY_ID 字符串 ↔ cl.commodity_id |
| saas_compare_price.commodity_list_table_188605 | 租户商品清单 | id BIGINT ↔ t.reference_id VARCHAR（转换应在精确输入侧）|
| saas_compare_price.task_table_188605 | 租户采集子任务 | task_id 字符串 ↔ 爬虫 execution_number ↔ 中控 exec_num |
| saas_compare_price.search_table_188605 | 租户召回/候选落库 | commodity_list_id BIGINT ↔ cl.id；v_commodity_id ↔ cl.commodity_id |
| shopping_spider.spider_sync_log | 爬虫当前日志 | execution_number；batch_number |
| shopping_spider.spider_sync_log_complated | 爬虫历史日志（拼写为 complated） | 同上 |
| central_control_sub_demo.s_task_info | 中控 Demo 主任务 | task_id BIGINT 主键；exec_num 等于 SaaS task_id |
| central_control_sub_demo.s_task_info_YYYYMM | 中控月分表 | scope/归档切分，不保证当前月份所有任务都在此表 |
| central_control_sub_demo.s_task_info_log、s_task_info_log_YYYYMM | 中控历史记录 | oper_type + task_id |

其他已发现的库/表：central_control_sub、central_control_sub_iio、central_control_sub_zsz 各为不同环境，不能互相替代。Demo 库另有 s_async_compensation_task、s_task_batch_exec_record、s_pull_command_record 等，本次未查其 DDL/实际参与逻辑，不猜字段。公共 saas_compare_price.search_table 和 onecode_compare_price.search_table 确实存在，异常样本均查到 0；主要仍查租户分表。saas_onecode_price 同样有 task_table_188605，不能推断为此处实际任务来源。es_search_test 未在本次实例发现；不凭名称猜库。central_control_sub_demo 是库名而非 shopping_spider 下的表。

## 2. 商品池与准标清单

### saas_onecode_price.commodity_pool_188605

本次验证使用的列：MY_COMMODITY_ID、COMMODITY_POOL_ID、IS_MONITOR、IS_VALID、IS_SYNC_STANDARD、CREATED_TIME。完整 DDL、列类型和索引未取得。筛选口径：COMMODITY_POOL_ID=222、IS_MONITOR=1、IS_VALID=1、IS_SYNC_STANDARD=0 可用于确定部分候选，不能代替“callback后暂未search”分类。原始宽筛选显示 217 个，按状态分组有 143+67+7；应锁定实际异常商品名单后核验。

### saas_compare_price.commodity_list_table_188605

字段实查（DESCRIBE）：除特别备注外允许 NULL；id 主键自增；datetime 默认 CURRENT_TIMESTAMP，update_time 同时 ON UPDATE CURRENT_TIMESTAMP。

| 字段 | 类型/备注 |
|---|---|
| id | bigint，PRIMARY KEY AUTO_INCREMENT |
| batch_number | varchar(32)，MUL |
| tenant_id / commodity_pool_id | varchar(10) |
| norms / title / title_id / exception_desc | text |
| model_num | varchar(512) |
| shop_name / brand_name / unit / good_name / status / commodity_id / purchasing_units / max_price_difference | varchar(255)；status 默认 '0'，commodity_id MUL |
| crawl_status / commodity_status / prev_commodity_status | varchar(1)；前两者默认 '0'；commodity_status MUL |
| price_indicators | varchar(16) |
| create_time / update_time | datetime |
| v_commodity_id | varchar(64)，本例为空，不当作监控编码 |
| category_name / kinds_type | varchar(32) / varchar(4) |
| mate_commodity_num / max_price_difference_rate / mate_shop_num | int |
| sync_state / is_sync | int；sync_state MUL |

无 IS_SEARCH 列；不要臆造。cl.id 适合精确主键查询；cl.commodity_id 字符串对应监控商品号。索引名称除 PRIMARY 外未在本次完整核实，不硬写其他 FORCE INDEX。

## 3. SaaS子任务 saas_compare_price.task_table_188605

用户提交的 SHOW CREATE TABLE 快照（核心全字段；utf8mb4_0900_ai_ci，InnoDB）。实际结果另见 remark / is_reference_link，但该次 SHOW CREATE 版本未列这两列，故可选，不作通用必备字段。

| 字段 | 类型 | 定义 |
|---|---|---|
| id | int NOT NULL AUTO_INCREMENT | 主键 |
| task_id | varchar(255) | SaaS任务ID、完整执行编号 |
| reference_id | varchar(255) | 关联 cl.id，必须加引号 |
| task_status | varchar(2) | 0未开始、1进行中、2回调成功、3失败、4拉取成功、5任务异常 |
| is_crawler | varchar(2) | 是否采集；本例为空，不用它单独判断成功 |
| query_str | varchar(255) | 搜索词或参考链接 |
| shop_code | varchar(64) | 商城编码 |
| is_valid | varchar(1) | 0否1是 |
| task_batch_number | varchar(128) | 创建任务批次号 |
| is_standard | varchar(1) | 0非标品1标品 |
| table_name | varchar(255) | 分表标识，参考链接可能为空 |
| create_time | timestamp DEFAULT CURRENT_TIMESTAMP | 创建时间 |
| update_time | timestamp NULL ON UPDATE CURRENT_TIMESTAMP | 更新时间 |

索引（BTREE）：PRIMARY(id)，idx_task_id(task_id)，idx_reference_id(reference_id)，idx_task_batch_number(task_batch_number)，idx_table_name(table_name)。

普通任务ID：SAAS-188605_..._随机后缀；批次号如 188605_...。参考链接任务ID：reference_crawl-188605-222-<cl.id>-<后缀>；参考链接批次：reference_crawl-188605-222-<cl.id>。不能将两类批次通用化。普通任务 18 个 + 参考链接 1 个是本次实际配置，不是全局硬编码规则。

## 4. SaaS召回 search_table_188605

实际 SHOW CREATE TABLE：InnoDB、utf8mb4_0900_ai_ci、ROW_FORMAT=DYNAMIC。除说明外列可空。

| 字段 | 类型 / 注释 |
|---|---|
| id | int NOT NULL AUTO_INCREMENT 主键 |
| batch_number | varchar(32) |
| commodity_list_id | bigint，商品表主键 |
| task_id | varchar(255) CHARACTER SET utf32 COLLATE utf32_general_ci，默认空字符串（与 task 表字符集不同，避免盲目 JOIN 转码） |
| query_str / search_result / error_message | text |
| commodity_num | int |
| category_name | varchar(512) |
| sku_name | text |
| sku_id | varchar(255) |
| price | varchar(32) |
| vendor_name / v_commodity_id / v_category_id | varchar(255) |
| v_commodity_spec / commodity_spec | text |
| audit_result | varchar(255)，2同款、3非同款、4链接异常 |
| similarity / sku_code | varchar(255) |
| ext_link | text |
| create_time | datetime DEFAULT CURRENT_TIMESTAMP |
| update_time | datetime NULL ON UPDATE CURRENT_TIMESTAMP |
| is_match | varchar(1) |
| model_result | varchar(2) |
| score_remark | varchar(4096) |
| is_package_spec / annotation_result | varchar(1)，包装规格和标注状态 |
| label_desc | varchar(512) |
| weighting_scheme | varchar(128) |
| sync_state | int DEFAULT 0 |
| is_self | varchar(1) |
| shop_name | varchar(32) |
| supplier_shop_name | varchar(255) |
| crawler_time | timestamp NULL |
| pic_url | text |
| comment_num | varchar(32) |
| comment / is_flag_ship_store / category_code | varchar(255) |
| package_list / description | longtext |
| sales_price | varchar(32) |
| brand_name / screenshot_url | varchar(255) |
| detail_pic_url | text |
| sku_status | varchar(2)，0下架1上架 |
| model_audit_result | varchar(255)，0非同款1同款 |
| reference_error / sales_spec / tenant_spec / brand_id / pic_list / screenshots_url / stock / sub_title / is_flagship | varchar(255) |

索引：PRIMARY(id)、idx_auditResult(audit_result)、idx_listId(commodity_list_id,audit_result,is_match)、idx_vCommodityid(v_commodity_id)、idx_syncState(sync_state,model_audit_result,v_commodity_id)、FULLTEXT full_skuName(sku_name)。

用 idx_listId 首列或 idx_vCommodityid 精确查某商品；无 commodity_id、IS_SEARCH 列。公共 saas_compare_price.search_table 也有 commodity_list_id、v_commodity_id 和对应索引，但列不完全等同租户分表。公共 onecode_compare_price.search_table 同理；本案不需要跨公共表反复搜索。

## 5. shopping_spider 爬虫日志

当前表 spider_sync_log、历史表 spider_sync_log_complated。已核实相关列（完整列类型未在本次全部获取）：pid(PK)、serial_no、goods_no、sign、spider_type、url、req_body、error_msg、spider_state、create_time、push_time、push_state、execution_number、is_delete、data_source、task_state、node_name、crawl_time、crawl_state、batch_number、push_num、task_time、main_execution_number；历史表另实查索引涉及 data_source。不要把 req_body、商品 URL、请求认证内容全量提交到 Git。

- 普通搜索词 type=2；URL type=3（日志实测）。
- spider_state=1 采集成功，样本齐心失败为0；push_state='0000' 表示成功推送状态，不代表采集业务成功。
- 按执行编号去重，区别原始执行/重试行、唯一任务、唯一商品。相同执行编号可有多条失败日志。

历史表 SHOW INDEX 实测索引：

| 索引 | 列（按顺序） |
|---|---|
| PRIMARY | pid |
| create_time | create_time |
| goods_no | goods_no |
| sign | sign |
| sign_2 | sign,spider_type,spider_state |
| idx_ex | execution_number,spider_type,push_state |
| idx_push | push_state |
| idx_batch | batch_number |
| idx_test_1 | spider_type,push_state,create_time,execution_number,batch_number |
| idx_spider_covering | node_name,serial_no,crawl_state |
| idx_data_source_crawl_state | data_source,crawl_state |
| idx_test_2 | execution_number,push_state,create_time,task_state,spider_type,batch_number |
| idx_main_execution_number | main_execution_number |

当前表已确认 idx_ex、idx_batch、idx_push、idx_main_execution_number、PRIMARY，以及 create_time、goods_no、sign、sign_2、idx_spider_covering；其他索引不要假设与历史表全等。历史表索引统计规模约 90,750,368（估算，不是 COUNT(*)）。按执行编号/批次前导列查，绝不对全归档表直接 LIKE error_msg。

## 6. Demo中控任务表

主表：central_control_sub_demo.s_task_info；月表：s_task_info_202612 等。主表索引已实际 SHOW INDEX；字段类型以用户提供同结构相关列的 202612 月表 DDL 为依据，主表的列值已通过查询验证；主表全 DDL 未另行逐字核验。

| 字段 | 类型/定义（按月表 DDL） |
|---|---|
| task_id | bigint NOT NULL AUTO_INCREMENT，主键 |
| center_task_id | bigint |
| node_id | bigint NOT NULL |
| rel_code | bigint |
| commodity_pool_id / exec_num / batch_num | varchar(255) |
| task_num | varchar(32) |
| mall | varchar(64) NOT NULL |
| busi_params | varchar(3000) NOT NULL |
| busi_params_sha | varchar(64) NOT NULL DEFAULT '' |
| other_params | varchar(300) |
| task_type | char(2) NOT NULL DEFAULT '1'；1分类、2搜索词、3URL |
| weight | bigint NOT NULL DEFAULT 1 |
| weight_type | char(2) NOT NULL DEFAULT '0'；-1加急、0紧急、1重要、2一般 |
| start_time | datetime NOT NULL |
| end_time / enqueue_time | datetime |
| task_status | char(2) NOT NULL DEFAULT '00'；00待执行、01执行中、02执行成功、03执行失败 |
| queue_status | char(2) NOT NULL DEFAULT '00'；00等待入队、01已入队、02已出队 |
| push_status | char(2) NOT NULL DEFAULT '00'；00待上报、01上报中、02上报成功、03上报失败 |
| pull_status | char(2) NOT NULL DEFAULT '00'；00待拉取、01拉取中、02拉取成功、03拉取失败 |
| is_notice / is_retry / is_main | char(1) NOT NULL DEFAULT '0' |
| retry_count | int NOT NULL DEFAULT 0 |
| is_valid / is_collect | char(1) NOT NULL DEFAULT '1'；is_collect 默认1不能单独证明执行完成 |
| create_time / update_time | datetime；此处 DDL 未声明更新时间自动更新 |
| remark | varchar(100) |
| reserved_field1 / reserved_field2 | varchar(32) |

主表 SHOW INDEX 2026-12-17（列顺序重要）：

| 索引 | 列 |
|---|---|
| PRIMARY | task_id |
| idx_b_optimized | rel_code, task_status, is_main, start_time |
| idx_weighttype_starttime | queue_status, task_status, is_main, is_valid, weight_type, start_time |
| idx_queue_opt | mall, weight_type, start_time, task_status, queue_status |
| idx_bloom_opt | is_collect, is_valid, start_time |
| idx_shield_opt | is_valid, is_main, queue_status, mall, commodity_pool_id |
| idx_starttime | start_time |
| idx_query_optimize | mall, commodity_pool_id, node_id, is_main, queue_status, task_status, is_valid, weight_type, start_time |
| idx_busi_task_start | busi_params_sha, task_type, start_time |
| idx_is_notice | is_notice |
| idx_opt_distinctmall | mall, task_status, queue_status, is_main, is_valid |

主表索引估算约 2,097,559 行；不同时间实查有约 220 万行；没有 exec_num 或 batch_num 单列索引。精确 task_id 主键最稳；批量查询可用 idx_query_optimize 的前两列 mall/commodity_pool_id，不能跨过 node_id 等前导列宣称 start_time 一定用上复合索引。是否实际使用范围访问需 EXPLAIN。不要把历史任务主键和 SaaS task_table.id 混用。

## 7. Demo中控历史表

central_control_sub_demo.s_task_info_log 与 s_task_info_log_202612 实查 DDL 相关字段完全一致：
- log_id bigint NOT NULL AUTO_INCREMENT PRIMARY KEY；task_id bigint NOT NULL；center_task_id、node_id、rel_code、commodity_pool_id、exec_num、task_num、batch_num、mall、busi_params、busi_params_sha、other_params、task_type、weight、weight_type、start_time、end_time、task_status、queue_status、enqueue_time、push_status、pull_status、is_notice、is_retry、is_main、retry_count、is_valid、is_collect、create_time、remark、reserved_field1、reserved_field2 与任务表相关字段对应（历史 mall 可空）。
- 新增 oper_type char(2) NOT NULL DEFAULT '00'：00新增、01更新；历史表无 update_time 字段。
- 两张表索引：PRIMARY(log_id)、idx_opertype(oper_type,task_id)、idx_crttime(create_time)、idx_starttime_nodeid(node_id,start_time)。
- 历史表 log_id 已达亿级，单用 task_id 不是 idx_opertype 首列。应使用 oper_type IN ('00','01') AND task_id IN (...精确中控主键...)，验证计划再执行。按 log_id 排序可还原状态变迁，不用不存在的 update_time。

## 8. 参考链接采集结果及商城价格/评论取值补充（2026-12-17）

后续现场实查发现：参考链接 URL 任务的结果可通过爬虫执行日志定位到 `shopping_spider` 分商城商品/价格表，而 `data_source='onecode_data_crawl_demo'` 是任务来源而非价格存储库。详见 [数据落库、价格/评论核对及读库风险](SAAS_CRAWLER_REFERENCE_DATA_STORAGE.md) 与 [94 商城表映射](SAAS_CRAWLER_MALL_STORAGE_20261217.csv)。本补充不更改现有 SQL 执行红线或第一步客户链接预爬流程。
