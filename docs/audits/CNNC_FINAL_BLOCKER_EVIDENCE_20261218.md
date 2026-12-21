# 2026-12-17 22 项人工阻塞逐项证据（离线性只读副本）

> 数据源：`prod-2026-12-17-copy.sqlite3`（生产 state.sqlite3 一致性备份，integrity_check=ok）、`customer_prewarm-copy.sqlite3`、生产只读 `status`/`doctor`、`failed_customer_link_rows`。本表不写生产数据。

## A. 13 条 crawl 人工/终态阻塞

| # | crawl_id | 商城 | 文档ID | SKU | 商品标题 | 状态 | 远端任务 | 任务创建 / 落账时间(UTC) | 尝试 | 错误 | 是否重叠 |
|---:|---:|---|---|---|---|---|---|---|---|---|---|
| 1 | 44 | guangbo | 744995463542366208 | goods_3855629 | maxhub 全向麦克风 BM31S 1个/个 销售单位：个 （全向麦克风\BM | MANUAL_REQUIRED | 4 (MANUAL_REQUIRED) | 2026-12-17T02:00:15+00:00 / 2026-12-17T03:00:23+00:00 | LF=1; remote p=1/h=1 | local fallback: UNKNOWN: 页面缺少商品编号节点，无法确认商品状态 | 与remote job 4重叠 |
| 2 | 1331 | zkh | 745734874366103552 | AA3805720 | 易尔拓（YATO） 链条式管钳 YT-22267 1个/个 销售单位：个 （链条 | TERMINAL_FAILED | 108 (COMPLETED) | 2026-12-17T09:01:02+00:00 / 2026-12-17T09:06:40+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 108重叠 |
| 3 | 1338 | zkh | 745722179902394368 | AE6447722 | 世达 (SATA) 标记形水平尺 91644 1把/把 销售单位：把 （标记形水 | TERMINAL_FAILED | 108 (COMPLETED) | 2026-12-17T09:01:02+00:00 / 2026-12-17T09:06:40+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 108重叠 |
| 4 | 1442 | zkh | 745762599835557888 | AG3530626 | 首盾 安全帽 T1 红色 均码 1顶/顶 销售单位：顶 （安全帽\ABS） （计 | TERMINAL_FAILED | 139 (COMPLETED) | 2026-12-17T09:28:05+00:00 / 2026-12-17T09:30:22+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 139重叠 |
| 5 | 1489 | zkh | 745685260896329728 | AA2179750 | 公牛（BULL） PDU电源插排 GNE-108E 1个/个 销售单位：个 （P | TERMINAL_FAILED | 157 (COMPLETED) | 2026-12-17T09:37:03+00:00 / 2026-12-17T09:39:30+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 157重叠 |
| 6 | 1490 | zkh | 745685260896329728 | AA4606657 | 公牛（BULL） PDU电源插排 GNE-108E 1个/个 销售单位：个 （P | TERMINAL_FAILED | 157 (COMPLETED) | 2026-12-17T09:37:03+00:00 / 2026-12-17T09:39:30+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 157重叠 |
| 7 | 1491 | zkh | 745766083687374848 | AA4931457 | 世达 (SATA) 弯嘴针尖镊子 03106 1个/个 销售单位：个 （弯嘴针尖 | TERMINAL_FAILED | 157 (COMPLETED) | 2026-12-17T09:37:03+00:00 / 2026-12-17T09:39:30+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 157重叠 |
| 8 | 1492 | zkh | 745685260896329728 | AE4908599 | 公牛（BULL） PDU电源插排 GNE-108E 1个/个 销售单位：个 （P | TERMINAL_FAILED | 157 (COMPLETED) | 2026-12-17T09:37:03+00:00 / 2026-12-17T09:39:30+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 157重叠 |
| 9 | 1493 | zkh | 745685260896329728 | AE7676213 | 公牛（BULL） PDU电源插排 GNE-108E 1个/个 销售单位：个 （P | TERMINAL_FAILED | 157 (COMPLETED) | 2026-12-17T09:37:03+00:00 / 2026-12-17T09:39:30+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 157重叠 |
| 10 | 1494 | zkh | 745738871886077952 | AG3538463 | 海信 企业智慧屏 86MR5F-PRO 1台/台 销售单位：台 （企业智慧屏\8 | TERMINAL_FAILED | 157 (COMPLETED) | 2026-12-17T09:37:03+00:00 / 2026-12-17T09:39:30+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 157重叠 |
| 11 | 1495 | zkh | 745738871886077952 | AG4267018 | 海信 企业智慧屏 86MR5F-PRO 1台/台 销售单位：台 （企业智慧屏\8 | TERMINAL_FAILED | 157 (COMPLETED) | 2026-12-17T09:37:03+00:00 / 2026-12-17T09:39:30+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 157重叠 |
| 12 | 1496 | zkh | 745685260896329728 | AW6339 | 公牛（BULL） PDU电源插排 GNE-108E 1个/个 销售单位：个 （P | TERMINAL_FAILED | 157 (COMPLETED) | 2026-12-17T09:37:03+00:00 / 2026-12-17T09:39:30+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 157重叠 |
| 13 | 1497 | zkh | 745685260896329728 | QE2626 | 公牛（BULL） PDU电源插排 GNE-108E 1个/个 销售单位：个 （P | TERMINAL_FAILED | 157 (COMPLETED) | 2026-12-17T09:37:03+00:00 / 2026-12-17T09:39:30+00:00 | LF=-; remote p=1/h=1 | crawler task failed before an exact SQL result was found | 与remote job 157重叠 |

### A.1 12 条 zkh 终态失败对应远端任务

- job 108 `2026-12-17-56046c1d74-zkh-001` state=COMPLETED，created 2026-12-17T09:01:02+00:00，updated 2026-12-17T09:06:40+00:00，priority_attempts=1，harvest_attempts=1，result={"affected_rows": 11, "already_completed": 9, "already_failed": 2, "already_highest": 0, "expected_count": 11, "priority_status": "CONFIRMED", "priority_updated": 0, "schema": "central_control_sub_zsz"}；crawl_ids=[1331, 1338]。
- job 139 `2026-12-17-d7deb9e781-zkh-001` state=COMPLETED，created 2026-12-17T09:28:05+00:00，updated 2026-12-17T09:30:22+00:00，priority_attempts=1，harvest_attempts=1，result={"affected_rows": 2, "already_completed": 1, "already_failed": 1, "already_highest": 0, "expected_count": 2, "priority_status": "CONFIRMED", "priority_updated": 0, "schema": "central_control_sub_zsz"}；crawl_ids=[1442]。
- job 157 `2026-12-17-754c1eba0e-zkh-001` state=COMPLETED，created 2026-12-17T09:37:03+00:00，updated 2026-12-17T09:39:30+00:00，priority_attempts=1，harvest_attempts=1，result={"affected_rows": 9, "already_completed": 0, "already_failed": 9, "already_highest": 0, "expected_count": 9, "priority_status": "CONFIRMED", "priority_updated": 0, "schema": "central_control_sub_zsz"}；crawl_ids=[1489, 1490, 1491, 1492, 1493, 1494, 1495, 1496, 1497]。

- 合计 `already_failed`=2+1+9=12，与 12 条 `TERMINAL_FAILED` 精确一致；其余同任务链接已 SUCCESS。失败原因是远端平台子任务失败（task_status=03），不是本地价格解析或编码错误；错误文本未持久化具体子任务码。

### A.2 唯一非 zkh 项：guangbo crawl 44

- crawl 44 / job 4 / 文档 744995463542366208 / SKU goods_3855629 / URL https://btob.guangbo.net/goods_3855629.htm。本地兜底工作 id 39：eligible=DAYTIME_60M，claim 2026-12-17T03:00:15Z，attempt_count=1，state=TERMINAL_FAILED，错误 `local fallback: UNKNOWN: 页面缺少商品编号节点，无法确认商品状态`。输出 xlsx 逐项对账存在该 URL，但商品编号/价格为空、采集状态 UNKNOWN；无有效价格。


## B. 9 个 remote MANUAL_REQUIRED 任务

| # | job | 商城 | purpose | 任务名 | 创建/最后更新(UTC) | priority/harvest attempts | error | linked crawl 状态 | 关联/替换与判定 |
|---:|---:|---|---|---|---|---|---|---|---|
| 1 | 4 | guangbo | price-audit | 2026-12-17-a57d8a9ef6-guangbo-001 | 2026-12-17T02:00:15+00:00 / 2026-12-17T02:15:12+00:00 | 1/1 | NULL | MANUAL_REQUIRED=1, SUCCESS=2 | price-audit；与 crawl 44 同一 guangbo 阻塞，非独立项 |
| 2 | 16 | nbdeli | customer-prewarm | 2026-12-17-af8dfeebaf-nbdeli-001 | 2026-12-17T02:05:16+00:00 / 2026-12-17T02:05:19+00:00 | 1/0 | NULL | SUCCESS=4 | 候选现状态 [('CACHE_HIT', 16, 'MANUAL_REQUIRED')]；旧任务全部 crawl SUCCESS，陈旧状态 |
| 3 | 77 | jd | customer-prewarm | 2026-12-17-d68849303f-jd-001 | 2026-12-17T08:05:17+00:00 / 2026-12-17T08:05:22+00:00 | 1/0 | NULL | PRIORITY_PENDING=6 | 候选现状态 [('CACHE_HIT', 81, 'COMPLETED')]；已有替换任务成功，旧 crawl 未退役 |
| 4 | 80 | colipu | customer-prewarm | 2026-12-17-c0602bf5b7-colipu-001 | 2026-12-17T08:05:30+00:00 / 2026-12-17T08:05:35+00:00 | 1/0 | NULL | PRIORITY_PENDING=2 | 候选现状态 [('CACHE_HIT', 82, 'COMPLETED')]；已有替换任务成功，旧 crawl 未退役 |
| 5 | 83 | jd | customer-prewarm | 2026-12-17-1df428a4ce-jd-001 | 2026-12-17T08:35:15+00:00 / 2026-12-17T08:35:19+00:00 | 1/0 | NULL | PRIORITY_PENDING=7 | 候选现状态 [('CACHE_HIT', 114, 'COMPLETED')]；已有替换任务成功，旧 crawl 未退役 |
| 6 | 88 | comix | price-audit | 2026-12-17-c4777c4d39-comix-001 | 2026-12-17T09:00:27+00:00 / 2026-12-17T09:02:23+00:00 | 1/0 | row is not highest priority | SUCCESS=16 | price-audit frozen 相关；16 条全部 SUCCESS，陈旧状态（local-fallback final check 已取得有效远端结果） |
| 7 | 109 | nbdeli | customer-prewarm | 2026-12-17-c4425ff1c6-nbdeli-001 | 2026-12-17T09:05:15+00:00 / 2026-12-17T09:05:20+00:00 | 1/0 | NULL | SUCCESS=2 | 候选现状态 [('CACHE_HIT', 109, 'MANUAL_REQUIRED'), ('CACHE_HIT', 115, 'MANUAL_REQUIRED')]；旧任务全部 crawl SUCCESS，陈旧状态 |
| 8 | 112 | zjmi | customer-prewarm | 2026-12-17-74a7608740-zjmi-001 | 2026-12-17T09:05:30+00:00 / 2026-12-17T09:05:32+00:00 | 1/0 | NULL | PRIORITY_PENDING=1 | 候选现状态 [('CACHE_HIT', 116, 'COMPLETED')]；已有替换任务成功，旧 crawl 未退役 |
| 9 | 115 | nbdeli | customer-prewarm | 2026-12-17-d91fa6dcf8-nbdeli-001 | 2026-12-17T09:05:54+00:00 / 2026-12-17T09:05:57+00:00 | 1/0 | NULL | SUCCESS=1 | 候选现状态 [('CACHE_HIT', 115, 'MANUAL_REQUIRED')]；旧任务全部 crawl SUCCESS，陈旧状态 |

### B.1 重叠与独立计数

- 22 不是 22 个独立异常商品：它由 13 条 crawl 状态 + 9 个 remote_job 状态相加；其中 guangbo job 4 与 crawl 44 是同一业务链接。
- 以 frozen snapshot 权威 readiness 计：13 条 frozen crawl 缺价（12 zkh + 1 guangbo）与 2 个 frozen 相关 remote_manual（job 4、job 88）中，job 4 与 crawl 44 重叠；修好 stale job 88 后，独立 blocker 身份为 13。
- 另 7 个 remote_manual 是 customer-prewarm-only 作业，不在 frozen snapshot 范围。job 16/109/115 的全部关联 crawl 已 SUCCESS（可由全成功规则关闭）；job 77/80/83/112 的旧 crawl 仍为 PRIORITY_PENDING，但候选已被替换任务 81/82/114/116 成功解决并 `CACHE_HIT`，旧任务不再构成冻结阻塞。job 88（price-audit，16 条全部 SUCCESS）也由全成功规则关闭。
- 单行“首次失败时间”在旧状态中未单独记录；表中给出任务创建时间与状态落账/最后更新时间。zkh 子任务失败时间以远端任务 COMPLETED 落账时间（09:06:40/09:30:22/09:39:30 UTC）为准；guangbo 本地兜底在 03:00:15–03:00:23 UTC 完成并落账 UNKNOWN，之后 12:00:47 UTC 的最终远端复查仍无有效价格。

## C. 26 条缺价与 13 条客户链接失败

- `missing_page_price_rows=26` = 13 条 frozen 缺价（12 zkh + 1 guangbo）+ 13 条 appended failed customer link rows。
- 13 条 `failed_customer_link_rows` 全部不在 frozen snapshot 的 `(documentId, extLink)` 内；是 2026-12-17 观测到的历史 cross-day prewarm 候选，绑定 9-12 月旧任务，原因 12 条终端失败 + 1 条远端无匹配价格行。
- 因此 26 与 22 不是同一集合，也不是简单相加：13 条客户链接失败只贡献 appended 缺价；22 中的 7 个 prewarm remote 与 13 条冻结缺价不构成 22+26 的独立异常。

| # | 商城 | 文档ID | URL | 原因 | 旧 job | job状态 | owning_day | 候选 |
|---:|---|---|---|---|---|---|---|---|
| 1 | jd | 732314416480542720 | https://item.jd.com/100405337498.html | 远端无匹配价格行 | 70 | COMPLETED | 2026-09-15 | 607 |
| 2 | jd | 722181896053084160 | https://item.jd.com/100407414564.html | 终端失败 | 1 | MANUAL_REQUIRED | 2026-09-29 | 4164 |
| 3 | jd | 729375147197616128 | https://item.jd.com/100407414564.html | 终端失败 | 1 | MANUAL_REQUIRED | 2026-09-29 | 4164 |
| 4 | jd | 744592090246701056 | https://item.jd.com/100428368708.html | 终端失败 | 8 | COMPLETED | 2026-12-08 | 14579 |
| 5 | ofs | 732314416480542720 | https://www.officemate.cn/product-6259524.html | 终端失败 | 76 | MANUAL_REQUIRED | 2026-09-15 | 608 |
| 6 | ofs | 735519768105738240 | https://www.officemate.cn/product-6489797.html | 终端失败 | 76 | MANUAL_REQUIRED | 2026-11-06 | 10197 |
| 7 | ycw | 725023278115610624 | https://www.ycw.cn/goods/item/id/500248679.html | 终端失败 | 19 | MANUAL_REQUIRED | 2026-09-29 | 4115 |
| 8 | ycw | 730168376105132032 | https://www.ycw.cn/goods/item/id/500249227.html | 终端失败 | 10 | MANUAL_REQUIRED | 2026-10-27 | 8299 |
| 9 | ycw | 743156056690548736 | https://www.ycw.cn/goods/item/id/500249485.html | 终端失败 | 7 | MANUAL_REQUIRED | 2026-12-07 | 14471 |
| 10 | ycw | 738532132249952256 | https://www.ycw.cn/goods/item/id/500249515.html | 终端失败 | 31 | MANUAL_REQUIRED | 2026-11-26 | 12458 |
| 11 | ycw | 741439361244352512 | https://www.ycw.cn/goods/item/id/500250574.html | 终端失败 | 17 | MANUAL_REQUIRED | 2026-12-02 | 13149 |
| 12 | ycw | 743151948831019008 | https://www.ycw.cn/goods/item/id/500250581.html | 终端失败 | 7 | MANUAL_REQUIRED | 2026-12-07 | 14470 |
| 13 | ycw | 744696567528185856 | https://www.ycw.cn/goods/item/id/500251116.html | 终端失败 | 1 | MANUAL_REQUIRED | 2026-12-15 | 15387 |

## D. 是否可直接出表

- 普通 finalize 的 `FinalizeReadiness` 要求 `missing_page_price_rows=0`、crawl/remote 无 manual/terminal，且 `assess_completeness` 四计数全 0；任何缺价需业务例外，不自动放行。
- 26<30 只说明低于强制收口缺价阈值；`force-finalize` 仍把 `crawl_terminal` 等列为 `NON_TOLERABLE_BLOCKERS`，历史尝试已返回 `NON_TOLERABLE_BLOCKERS: FORCE_FINALIZE_BLOCKED`。且强制收口还要过缺价例外/阈值，未被授权，不能自动执行。
- 因此 12-17 在解决 13 条 frozen 缺价（重新采集/人工接受）前不能合法生成 Excel；不得填 0、删失败、改阈值或伪造 manifest。
