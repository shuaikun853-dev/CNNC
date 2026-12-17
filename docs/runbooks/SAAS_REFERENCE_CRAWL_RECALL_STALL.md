# 专项运维手册：普通搜索词已回调但 Search 无记录（参考链接任务阻塞）

适用范围：中核 SaaS，tenant=188605、商品池=222、Demo 爬虫/中控环境。首次验证：2026-12-17（北京时间）。本手册是为人工运维与 DBA 协作准备的专项排查指南，不属于每日第二步的自动执行链，也不改变根 AGENTS.md 对 Agent 执行 SQL、生产写操作的限制。文中 SQL 是人工核查/审批后的操作模板，不允许 Agent 自动连接数据库、执行或重放历史批次。

- [完整事故复盘及结果](../incidents/2026-12-17_REFERENCE_CRAWL_RECALL_STALL.md)
- [已核对的表结构与索引](SAAS_REFERENCE_CRAWL_SCHEMA.md)

## 1. 先给结论：必须区分“搜索词回调完成”和“全部采集任务完成”

一个商品可能生成 18 个普通搜索词任务和额外的参考链接 URL 任务。普通搜索词任务全部回调成功，只能证明这一分支结束，不代表参考链接分支结束，也不意味着已有 Search 记录。商品清单 crawl_status=2 与 Search=0 可以同时存在。

2026-12-17 已验证：异常商品 143 个全部存在 1 个参考链接任务处于 task_status=1；普通搜索词任务 2574 个全部为 2。其中一个样本的中控参考链接任务 status=00、queue_status=00、enqueue_time 为空，调整 weight_type 从 0 到 -1 后，入队至完成仅 7 秒，SaaS 参考链接回调变为 2，Search 记录从 0 增到 235。这支持参考链接任务阻塞召回的判断；SaaS 具体代码条件及正常优先级长期未调度的根因尚未查明，不能据此断言所有后续故障都是同一原因。

### 不要混淆的四种状态

| 层级 | 判断字段 | 含义 |
|---|---|---|
| SaaS 商品采集 | commodity_list_table_188605.crawl_status | 2：按本次业务口径采集阶段完成，不等于已召回 |
| SaaS 子任务 | task_table_188605.task_status | 2：回调成功；3：任务失败；1：进行中；其他值参见结构附录 |
| 中控执行/排队 | s_task_info.task_status / queue_status | 00/00：等待执行、等待入队；00/01：已经入队但尚未执行；02/02：执行成功、已出队 |
| Search 稽核 | search_table_188605.audit_result | 2 同款、3 非同款、4 链接异常；不是爬虫回调状态 |

爬虫 spider_state=1 是采集成功的证据；push_state='0000' 表示日志记录的推送成功（本次手册口径）。爬虫采集失败也可能成功推送失败结果并结束任务。error_msg 中的业务响应码不等同于回调 HTTP/业务响应，必须结合具体字段及 SaaS 子任务状态判断。中控 push_status/pull_status=00 不能单独认定没有实际回调（本次已回调任务也保持 00/00）。

## 2. 快速决策树（正常情况下只需 4 步）

1. 固定看板当前异常商品清单 ID 和监控编码，按商品粒度去重；不要仅按 IS_SYNC_STANDARD=0 代替异常分类。以清单主键及监控编码各查 Search。
2. 使用精确 reference_id 查询所有有效 SaaS 子任务，**不加 table_name='188605'**。如普通搜索仍有未结束任务，先排查它们；如参考链接（reference_crawl- 前缀）为 1，则走第 3 步。
3. 按完整 execution_number 查询 spider_sync_log 和 spider_sync_log_complated；同时在 Demo 中控查 URL 任务。若中控 00/00 且 enqueue_time 为空，定位到等待入队；若已入队、正在执行、执行失败或完成未回调，分别找对应环节开发。未发现爬虫日志不单独证明未下发。
4. 经 DBA 授权，先单条按主键将待入队 URL 任务从优先级 0 改至 -1；回读中控、SaaS 子任务和 Search；只在单条验证有效后，精确处理仍需加急的名单。不能按旧批次或整租户宽泛更新。

若对照商品存在参考链接未完成但已有 Search，不能简单认为参考链接一定是召回前置条件；若全部有效任务已是 2/3 而 Search 仍为 0，请核对 SaaS 触发、实际 ES 请求/响应/空召回处理、落库与补偿，不能直接判为爬虫问题或 ES 故障。

## 3. 人工只读 SQL 模板（先小量样本）

以下 SQL 应替换本次实际 ID，用人工数据库客户端执行；只读查询也要检查 EXPLAIN，尤其大表。禁止创建中间表；禁止把 VARCHAR 编码以无引号数字比较（监控编码超过 BIGINT 范围，reference_id 使用数字比较会造成浮点精度相邻误匹配）；禁止把函数施加于大表索引列来做关联。

### A. 固定商品和 Search 证据

```sql
SELECT cl.id, cl.commodity_id, cl.v_commodity_id,
       cl.crawl_status, cl.status, cl.sync_state, cl.is_sync,
       cl.create_time, cl.update_time,
       (SELECT COUNT(*) FROM saas_compare_price.search_table_188605 s
        FORCE INDEX (idx_listId) WHERE s.commodity_list_id = cl.id)
       AS search_by_list_id,
       (SELECT COUNT(*) FROM saas_compare_price.search_table_188605 s
        FORCE INDEX (idx_vCommodityid) WHERE s.v_commodity_id = cl.commodity_id)
       AS search_by_monitor_code
FROM saas_compare_price.commodity_list_table_188605 cl
WHERE cl.id IN (<bigint清单ID>);
```

cl.id 是 BIGINT 主键；cl.commodity_id 是监控商品编码，cp.MY_COMMODITY_ID 对应它。不能用 cl.v_commodity_id（样本实际为空）代替；Search 无 commodity_id 列，正确列为 commodity_list_id、v_commodity_id。Search 有记录不等于 ES 一定成功返回特定候选（表是落库证据，不是 ES 请求日志）。优先用本租户分表，只有确认有必要时查公共 Search 表。

### B. 查所有子任务（关键步骤）

```sql
SELECT reference_id, task_id, shop_code, task_status, is_crawler,
       is_valid, task_batch_number, table_name, create_time, update_time
FROM saas_compare_price.task_table_188605 FORCE INDEX (idx_reference_id)
WHERE reference_id IN ('<bigint清单ID的字符串>')
  AND is_valid = '1'
ORDER BY reference_id, task_id;
```

聚合时以商品数为分母；COUNT(*) 统计子任务行而不是商品数。参考链接任务的 table_name 可为空，不能使用普通搜索分表标识过滤；用字符串前缀 LEFT(task_id, CHAR_LENGTH('reference_crawl-'))='reference_crawl-' 识别它。不要依赖 is_crawler 空值来推断任务失败。

对照查询：找当前同租户/池已召回的几个样本，同时查看其参考链接状态和 Search 数量。存在参考链接、且其状态为 2 的商品与无有效参考链接的商品均可正常召回；这是对照而非普遍规则的代码证据。

### C. 查对应爬虫执行日志

```sql
SELECT 'current' AS source, pid, execution_number, batch_number, sign,
       spider_type, spider_state, task_state, crawl_state, push_state,
       create_time, crawl_time, push_time, error_msg
FROM shopping_spider.spider_sync_log FORCE INDEX (idx_ex)
WHERE execution_number IN ('<完整参考链接task_id>')
UNION ALL
SELECT 'history', pid, execution_number, batch_number, sign,
       spider_type, spider_state, task_state, crawl_state, push_state,
       create_time, crawl_time, push_time, error_msg
FROM shopping_spider.spider_sync_log_complated FORCE INDEX (idx_ex)
WHERE execution_number IN ('<完整参考链接task_id>');
```

普通搜索词 spider_type=2；参考链接 URL spider_type=3（本次日志实测）。一个 execution_number 可能有多次重试记录，先按 execution_number、spider_type 分组再判断，不能把原始异常日志行数当商品数。归档表约九千万记录（索引统计估算）；精确 execution_number 用 idx_ex，精确 batch_number 用 idx_batch，不使用无前导索引条件的大范围 LIKE/聚合。

### D. Demo中控：找URL任务

正确表是 central_control_sub_demo.s_task_info；central_control_sub_demo 是库名，不是 shopping_spider 下的表。本次任务在主表，而不是 s_task_info_202612 月表，查不到后先核对主表/分表范围。中控没有 exec_num、batch_num 单列索引。

单条已知 SaaS 创建时间时，先用窄时间窗 + mall + 池 + 类型 + 完整 exec_num，时间窗不能证明全局不存在；没有命中应核查实际 start_time 和正确分表。

```sql
EXPLAIN SELECT task_id, center_task_id, exec_num, batch_num, mall,
 task_type, task_status, queue_status, weight_type, retry_count,
 is_valid, is_collect, start_time, enqueue_time, end_time, create_time, update_time
FROM central_control_sub_demo.s_task_info
WHERE start_time >= '<窄窗口开始>' AND start_time < '<窄窗口结束>'
  AND commodity_pool_id = '222' AND mall = '<商城>'
  AND task_type = '3' AND exec_num = '<完整参考链接task_id>';
```

确认计划后再去掉 EXPLAIN。批量时使用由名单计算出的有限 mall IN 与 commodity_pool_id='222'，可利用 idx_query_optimize 前两列，并以完整 exec_num IN 名单精确限制，不能仅用前缀。记录每个有效执行编号唯一对应的中控主键、旧优先级和执行/排队状态；若重复、缺失、任务转归档或状态变化，不强行补到历史名单数量。

中控历史表 s_task_info_log 和 _YYYYMM 的索引 idx_opertype=(oper_type,task_id)。若确需核对已知任务历史，使用 oper_type IN ('00','01') AND task_id IN (<中控主键>)，先 EXPLAIN，不能只按无领先索引的 task_id 条件扫描亿行级历史表。样本主日志存在81条历史记录（18个普通任务），月表未匹配。

## 4. 经 DBA 授权后的人工补偿：优先级 -1

以下不是自动 SQL 权限。必须确认正确 Demo 库，原任务有效且 task_type='3'、status=00/queue=00，准确的中控主键与完整 execution_number 均已核对，旧优先级已经记录。仅提高优先级，不改 task_status、queue_status、SaaS 状态，也不直接向队列插消息。目标是新一轮调度，而非伪造完成。

```sql
-- 人工批准后，仅对本次核对的单条任务操作；不是可直接执行的历史命令。
UPDATE central_control_sub_demo.s_task_info
SET weight_type = '-1'
WHERE task_id = <已核对的中控主键>
  AND exec_num = '<本次完整参考链接执行编号>'
  AND commodity_pool_id = '222'
  AND task_type = '3' AND is_valid = '1'
  AND task_status = '00' AND queue_status = '00'
  AND weight_type = '0';
```

同一连接立即获取 affected rows（应为 1；0 行应回读确认是否并发推进或已加急，不称为本次提优）。按主键回读，观察 enqueue_time、end_time、update_time、task_status、queue_status。再回读 SaaS 子任务和 Search 双键计数。5–10 分钟只是观察窗口，并非调度 SLA；不成功就请中控开发排查，不反复重置。

批量前需精确清单并另行授权：只对唯一匹配且仍有效待入队、原优先级在允许集合的主键进行小批次 UPDATE；每次重新校验状态与旧优先级，保存主键及旧值，不扩大范围。若由 SQL 生成主键更新，应检查影响行数不超过名单；使用前述 mall/pool 索引查询并查 EXPLAIN。直接 UPDATE 的派生表方案需要物化（例如 GROUP BY），按目标主键更新，并由 DBA 确认执行计划、锁范围及 MySQL 兼容性；本次历史批量语句仅生成/交付，未取得执行及收口回执，不当作已经验证的自动修复。

回滚只限本次实际修改、仍待入队且当前优先级仍为 -1 的主键，恢复逐条记录的旧优先级；如任务已入队或完成、或其他人并发提优，不盲目回滚，更不重置状态。

人工 DBA 批量主键更新模板（以下占位符必须来自本次复查；按相同旧优先级分组，已加急/失效/已入队/重复匹配均跳过）：

```sql
-- 先只读确认精确的本次主键列表及原优先级；不是历史142个商品的直接 UPDATE。
-- 经授权的人工写入，不允许在 Agent 日常流程自动执行。
UPDATE central_control_sub_demo.s_task_info
SET weight_type = '-1'
WHERE task_id IN (<本次唯一有效且待入队的中控主键列表>)
  AND commodity_pool_id = '222'
  AND task_type = '3'
  AND LEFT(exec_num, CHAR_LENGTH('reference_crawl-188605-222-')) = 'reference_crawl-188605-222-'
  AND is_valid = '1' AND task_status = '00' AND queue_status = '00'
  AND weight_type = '<该组原优先级>';
-- 在同一连接立即执行 SELECT ROW_COUNT(); 再按主键回读。
```



不使用下列方式：
- UPDATE ... SET task_status='00',queue_status='00' WHERE queue_status='01'：这是重置已入队任务的另一类操作，可能形成重复消息，本问题原任务就是 00/00。
- UPDATE ... SET weight_type='0' WHERE batch_num LIKE '188605%'：普通搜索批次与 reference_crawl-188605-222-... 前缀不同，且样本本来就是 0。
- 仅凭 143 个商品数更新一整租户、整个池或所有 URL 任务；禁止改采集/审批/同款/推送业务结果。

## 5. 验收、报告与长期修复

必须逐商品留证：中控原/现状态、原/现优先级、入队/结束时间、SaaS task_status 及回调时间、Search 数量。有 Search 记录不表示同款审批和最终收口完成；无 Search 也可能是合法零候选，应找实际 ES 请求结果、零候选收口标志与业务规则。若原看板分类未更新，应重新拉取当前快照并检查分类逻辑，不能将历史名单当当前值。

结论分三层：参考链接未完成（本次全143已确认）；至少一个样本中控长期未入队、加急后恢复（实测）；调度为何不入队及 SaaS 是否所有参考链接任务构成严格门禁（代码根因待开发）。批量高优先级有资源挤占风险，只是应急，不是永久修复。

建议中控开发检查 URL 任务独立队列、普通权重 0 的入队扫描/排序、公平性、流控、节点可用性、重试补偿和超时；SaaS 开发核查任务完成聚合、参考链接门禁、零候选结案及漏触发补偿。不能把加急恢复当成根因关闭。
