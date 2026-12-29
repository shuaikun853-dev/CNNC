# CNNC 生产剩余问题最终修复及业务闭环综合验收报告（2026-12-21 最终版）

> 代码发布：PR #64（head `9ef8c291991f478a966b9c022621dbc834fb1d23`，继承先前候选 `9966702` 的两轮正式审计通过源码）合并为 `b76e51fbcdfadbad6b0d76fc4aedd8160e19e4b1`。生产基线：`066c40d`。全部开发、测试、备份和证据均位于 E 盘；生产数据只经合规只读入口核实，历史业务未做伪造、清库、改状态或强制出表。文档跟进提交后会重新生成最终 HEAD 的备份/回滚预检，生产当前 HEAD 和最终清单路径见本轮交付记录。

## 0. 最终状态

```text
ROOT_CAUSE_22_IDENTIFIED=YES
RECOVERABLE_BLOCKERS_FIXED=8
REMAINING_MANUAL_BLOCKERS=13
REMAINING_MISSING_PRICE_ROWS=26
HISTORICAL_BUSINESS_RECOVERED=NO
EXCEL_GENERATED=NO
CRAWL_DELAY_FIXED=YES
UNNECESSARY_CROSS_TICK_WAIT_SECONDS=0
PERFORMANCE_MONITORING_COMPLETED=YES
MODEL_METRICS_CONSISTENT=YES
ROLLBACK_MATCHES_FINAL_HEAD=YES
ROLLBACK_VERIFIED=YES
DATA_INTEGRITY_PASSED=YES
CAPACITY_10K_SIMULATION_PASSED=YES
FULL_REGRESSION_PASSED=YES
AUDIT_ROUNDS=2
AUDIT_PASSED=YES
GITHUB_CI_PASSED=YES
MERGED=YES
DEPLOYED=YES
PRODUCTION_SMOKE_TEST=PASS
FULL_BUSINESS_FLOW_VERIFIED=NO
REMAINING_CRITICAL=0
REMAINING_IMPORTANT=0
REMAINING_EXTERNAL_LIMITATIONS=Provider服务端真实并发/配额未确认；中核Token 8h TTL/手工登录；2026-12-17冻结内13条缺价（7文档、guangbo1条+zkh12条）和13条历史追加失败客户链接需人工/业务决策（未授权重爬或例外，未强制收口）；历史日仍FINALIZING未生成Excel；当前2026-12-21自然业务尚在收口窗口，不宣称已出表
```

## 1. 先核实的事实

2026-12-18 上午重新执行生产只读 `status` / `doctor` / `lock-status`：生产 HEAD 与 GitHub 同名分支均为 `066c40d`；2026-12-17 仍为 `FINALIZING`、`frozen_snapshot_id=22`、`finalized=false`、`output_exists=false`；2026-12-18 当时还没有状态库/后续恢复。22 项阻塞未自行恢复。

旧状态 `final.computed_pending=22` 的口径是**运行级**：13 条 crawl（12 `TERMINAL_FAILED` + 1 `MANUAL_REQUIRED`）加 9 个 remote `MANUAL_REQUIRED`；13 条客户链接失败、26 条缺价另算，不能把 22/26/13 相加。离线一致性副本（`integrity_check=ok`，sha256 `05a91eef…`）+ 9 个历史日状态库 + prewarm 库的全量只读核对表明：

- 9 个 remote 中仅 job 4（guangbo）与 job 88（comix）属于冻结快照相关；其中 job 4 与 crawl 44 是同一个 guangbo 阻塞，不重复计。
- 其余 7 个 remote 是 customer-prewarm 旧任务：16/109/115 的所有链接已经成功；77/80/83/112 的候选已由替换任务 81/82/114/116 成功解决并 `CACHE_HIT`。它们不在冻结快照范围，却把 `final.pending` 从 13 虚增至 22。
- job 88 是真实程序 Bug：09:02:23 因“row is not highest priority”置 `MANUAL_REQUIRED`；09:02:52 本地兜底 final remote check 排队；09:03:04 该任务 16 条链接全部以有效远端价格 `SUCCESS`。旧关闭逻辑只认 `本地兜底:` 来源，故仍被 `remote_job_is_closed_by_local_fallback` 当成人工阻塞。
- 26 条缺价 = 13 条冻结快照内真实缺价 + 13 条 `failed_customer_link_rows` 追加；这 13 条是 2026-12-17 观测到的跨日历史 prewarm 失败（绑定 9–12 月旧任务），全部不在冻结快照 `(documentId, extLink)` 内，不属于 22 项。
- 13 条冻结缺价：12 条 zkh（jobs 108/139/157 均已 COMPLETED，`already_failed=2/1/9=12`；子任务失败且无精确 SQL 结果）+ 1 条 guangbo（crawl 44；本地兜底输出 UNKNOWN：页面缺少商品编号节点，无有效价格）。共 7 个文档、13 条链接。

## 2. 昨天 1386 条为什么没有正常出表？

1386 条 Detail/Model 均完成，冻结快照完整；但最终收口被**真实缺价和不可豁免的终态采集失败**正确拦住：

1. 普通 finalize 要求冻结行无缺价、无待处理/终态采集、无未解决远端任务。当时冻结内 13 条无有效价格。
2. 另有 13 条历史失败客户链接被追加进最终表，使 `missing_page_price_rows=26`、`page_price_required_rows=1377`。
3. 即使 `26 < force_closeout_limit=30` 也不能强制出表：30 只是缺价阈值的一部分；`crawl_terminal=13` 属于 `NON_TOLERABLE_BLOCKERS`，历史强制收口已被 `NON_TOLERABLE_BLOCKERS: FORCE_FINALIZE_BLOCKED` 拒绝；且强制收口还需要合规的缺价例外/授权，本轮没有也不得擅自执行。
4. 旧状态把 7 个预爬旧任务与 1 个重叠身份计入 22，Dashboard 因此错误地说“22 项人工阻塞”。修复后权威口径为：`final.pending=13`（去重后 13 条采集终态/人工）、`run_level_pending=18`、`overlap=1`、`missing=26`。

**结论：13 条冻结缺价是真实业务/外部失败，不是程序 Bug；系统没有出表是正确的 fail-closed。修代码不会把真实缺价变成成功。**

## 3. 22 项逐项归因

逐项证据表见 [CNNC_FINAL_BLOCKER_EVIDENCE_20261218.md](CNNC_FINAL_BLOCKER_EVIDENCE_20261218.md)。归类如下：

| 类别 | 数量 | 实际原因 | 性质 | 本轮处置 |
|---|---:|---|---|---|
| zkh 冻结 crawl 终态失败 | 12 条 / 6 文档 | 远端任务 COMPLETED，但对应子任务失败（`already_failed` 2+1+9=12），无精确价格行；zkh 不在固定 8 站本地兜底范围 | B/C：真实缺价，需重新采集或业务接受，不能自动伪装成功 | 保留阻塞；人工复核后授权重新采集/接受，不使用 C 盘或生产 SQL |
| guangbo 冻结 crawl 人工 | 1 条 / 1 文档 | 本地兜底输出 UNKNOWN（页面缺商品编号节点），无有效价格 | C：需人工核实页面/重新采集 | 保留阻塞；与 job 4 重叠去重 |
| comix price-audit job 88 | 1 个 remote 任务（16 条链接已全 SUCCESS） | 旧提优错误置人工；本地兜底 final remote check 已取得全部有效远端价格，但旧关闭谓词只认“本地兜底”来源 | **程序 Bug** | 已修复：全部关联 crawl SUCCESS 且价格有效（状态安全）即关闭陈旧远端；16 条不被误当人工 |
| customer-prewarm 旧任务（16/109/115） | 3 个 remote | 所有链接已 SUCCESS，任务状态陈旧 | **程序/统计 Bug**（状态残留） | 随统一全成功关闭规则不再阻塞；不在冻结范围 |
| customer-prewarm 旧任务（77/80/83/112） | 4 个 remote | 首次提优失败置人工，随后替换任务 81/82/114/116 已 COMPLETED、候选已 CACHE_HIT；旧任务/旧 crawl 未退役，且 error_text=NULL | **程序/统计 Bug**（旧任务陈旧、诊断缺失；冻结范围外） | 权威 `final.pending` 仅按冻结范围计数，4 个不再虚增；旧记录保留不作生产写 |
| guangbo job 4 | 1 个 remote | 与 crawl 44 同一业务链接 | 与第 2 行同一身份，重复计数 | `overlap=1` 去重；仍由 crawl 44 阻塞 |
| 历史追加失败客户链接 | 13 条（不在 22 内） | 跨日旧任务终端失败/远端无匹配价格；候选在 12-17 被再次观测 | 历史业务欠账/外部失败 | 计入 26 条缺价的 13 条；不在 22 项、不支持伪造清除 |

- **程序 Bug 直接造成的冻结独立阻塞：1 个**（job 88；涉及 16 条已取得有效价格的链接）。另修复了**统计虚高 9 项**（7 个 prewarm 范围外旧任务 + 1 个重叠 job 4 去重 + job 88 同步关闭；若按“不再阻塞的记录数”则为 8 个陈旧 remote + 1 个去重）。
- **可自动恢复且已由代码修复：8 个陈旧 remote 状态**（job 88 + 3 个 prewarm 全成功 + 4 个 prewarm 已被替换成功），无需新抓取、无重复业务写入；其中真正影响冻结范围的是 job 88。
- **仍需人工/业务处理：13 条冻结缺价（7 个文档）**，加上 13 条历史追加失败链接，共 26 条缺价；本轮未获重新采集/强制收口/缺价例外授权，故 **HISTORICAL_BUSINESS_RECOVERED=NO、EXCEL_GENERATED=NO**。
- 以后是否复发：陈旧全成功远端误阻塞和 22 虚高不会复发；12 zkh 类平台子任务失败、guangbo 页面解析 UNKNOWN、历史数据库旧失败仍需人工处理，不能保证永不发生。未新增远程任务、未提高 DETAIL 频率、未修改 UNKNOWN/Priority/模型 256/认证与 QUOTA 逻辑。

## 4. 招商局 75 分钟等待的根因与修复

### 4.1 根因（2026-12-17 聚合版本 B，10K 离线同环境）
- `TickConfig` 生产启用聚合：target=100、max_wait=3600、cutoff_lead=3600、low_flow_threshold=200。10K 到达速率 500 条@09:00 + 80 条/3 分钟，09:15 起 pending=900 > 200，低流量快路径关闭；单商城不足 100 时只能等凑批或 max_wait。10K 中 5250 个成员被跨 tick 保留，4716 个同 pass；flush 原因 9700 条 batch_target、266 条 max_wait。
- 首见→提交 570.2s 平均 / 900 P95 / 4500 max 的拆解：物化/规划平均 42.2s（最大 48s；`pending_since` 在 submit 阶段记录，含快照与开场 harvest）+ **主动跨 tick 等待平均 548.1s / P95 894 / 最大 4454s** + 调度间隔最大 854s。策略等待本身平均 525.3s / P95 894 / max 3600s。
- **为什么 4500 > 3600**：`pending_since`=15:00:48，3600s 到期=16:00:48；16:00 tick 实际评估≈16:00:20（<3600）继续 defer；下一次 tick 是 16:15，已超过 3600 且多出 854s 调度间隔，于是 46+3600+854≈4500s。
- **1000 条为什么立即**：到达 50+8/3 分钟，pending 每 tick ≤57 ≤ low_flow 200，始终走立即放行，295 任务/0s 等待；10000 条不是模型慢——提交在 DETAIL/MODEL 之前完成，`__crawl_required` 在发现阶段确定，模型未进入 crawl 等待链，提交服务耗时 11.35s/任务另计。
- 新增聚合影响临近收口：cutoff lead 为 3600s，但未到收口窗口前仍可因凑批等待；新策略不再等待，收口与预算规则保持。

### 4.2 修复
- `TickConfig.crawl_submit_same_tick_only=True` 为默认（生产显式启用）：每个 submit pass 把**当前就绪**成员交给既有 planner 按商城身份分组、≤100 切片并在**同一 tick**提交；不同商城不合并。
- 不再按 low_flow/凑满100/cutoff 跨 tick 保留；历史/orphan pending（旧 `pending_since`、空锚点、source row 消失或改链）在首个 submit pass 立即放行，可用 durable source_row/当前快照/durable 列恢复；无法恢复身份仍 fail-closed。
- 唯一合法延迟是 tick 预算不足：外层 tick 的零预算、harvest 后耗尽、submit 入口/物化/放行各阶段均显式写 `crawl_submit_defer_reason_budget_insufficient`、`crawl_submit_deferred_budget_{members,passes,intents}`、`crawl_submit_budget_stop_*`；下个预算充足 tick 立即 `historical_pending` 放行，不重复建单。
- 旧跨 tick 能力保留为显式 `crawl_submit_same_tick_only=False`（仅实验/对照，非生产默认）；旧单测固定该开关。

### 4.3 A/B/C 对照（离线假边界模拟，非生产流量）
同一 `tools/capacity_lab/incremental_day.py`、同一到达模型/虚拟时钟/保守延迟/调度日历；A=即时基线，B=上一版跨 tick 聚合，C=本轮同 tick。

| 行数 | A 任务/等待 avg·P95·max | B 任务/等待 avg·P95·max | C 任务/等待 avg·P95·max | C 结果 |
|---:|---|---|---|---|
| 100 | — | — | 52 / 0·0·0 | FINALIZED，lost/extra=0，dup=0 |
| 200 | — | — | 94 / 0·0·0 | 同上 |
| 201 | — | — | 94 / 0·0·0 | 同上 |
| 500 | — | — | 200 / 0·0·0 | 同上 |
| 1000 | 295 / 0·0·0 | 295 / 0·0·0（low_flow） | 295 / 0·0·0 | 同上；中断重启 295/FINALIZED/0 丢失重复 |
| 6000 | — | — | 381 / 0·0·0 | FINALIZED，lost/extra=0，dup=0 |
| 10000 | 385 / 0·0·0 | 242 / 570.2·900·4500 | **385 / 0·0·0** | FINALIZED；0 丢失/额外/重复；虚拟完成 18:05 与 A/B 一致 |
| 10000 重启 | — | 242 / 533.4·900·4500 | — | A/B 既有证据；C 1000 重启已覆盖恢复 |

- C 10K：25 个 submit pass 全部 `same_tick`；9966/9966 crawl 在首次观测 pass 提交；主动聚合等待最大 0ms；预算延迟=0；历史遗留=0；提交耗时虚拟 4369.75s 与 A 完全一致（385 个任务，平均 25.886 条/任务）；frozen 身份多重集 sha256 与 A/B 完全一致 `20cd1164…`；1K 与 B 相同 `2f939abb…`。
- 为时效放弃任务数节省：任务 242→385（回到 A 的 385 左右），P95/最大等待 900/4500→0/0，符合“商品时效优先”。C 真实墙钟 652.7s 受同机并发实验影响，不与 A 529s 作比较；虚拟业务完成时间均为 18:05，全部 END FINALIZED。
- 10K 结果仅隔离假边界模拟，不是生产容量实测；未在生产注入 10000 条或做压力测试。本地全量/定向回归、中断恢复、历史 pending、源行消失/改链、预算不足、跨商城、UNKNOWN/Priority 等测试见 `TESTING.md` 与 `p1-lab/REPORT.md`。

## 5. 性能监控补齐与 256/165 口径

16 项已用既有 Dashboard/performance_monitor 补齐，无新监控系统；历史缺字段显示“暂无数据”（None），真实 0 仍为 0；读取路径只读、无新增逐行 DB 写。耗时证据：
- 单次 closeout：`closeout_timings.json` 每次命令一条 + 原子写；当日累计从持久化记录重建/累加，含 `count_source`、trim/history 语义，修复了旧聚合缺失时丢失历史的 Bug。
- 已覆盖用户列出的 16 项：closeout single/daily、`excel_generate_ms`、`excel_save_publish_ms`、`manifest_generate_validate_ms`、active aggregation wait、eligible→submit wait (`pending_since` 到放行)、oldest pending、delay reason（预算不足/旧策略/无）、model slot wait、auth auto/manual/unknown、blockers grouped、bottleneck、`excel_output.direct_reasons`。
- 真实 closeout 集成测试（隔离库，虚拟时钟）：total 438.901ms；Excel 生成 353.792ms；保存+发布 53.85ms；manifest 生成+校验 30.119ms；未归因 0.843ms。**2026-12-17 历史无 sidecar，closeout/Excel 耗时保持未知（None）**，不填 0；生产新运行后自然写入。
- 2026-12-17 监控读取实测：性能快照构建中位数约 140ms（10-DB 全量状态约 0.89s，一次性）；相比 192ms 基线无显著退化；无生产写入。
- **256 vs 165**：256 是**配置/策略上限**（`model_effective_config` hard_ceiling/effective_concurrency=256，不是实际并发）；`model_max_inflight` 是本地最近 tick 已派发未结算模型批次峰值（12-17 为 51，包含本地排队/gate 等待，不是 HTTP 同时发出数）；165 是用 `model_call_audit.jsonl` 完成日志 `ts - duration_ms` 回推区间的**客户端日志估算 HTTP 区间重叠峰值**（ts 在释放槽位后写入且通常只有秒精度，不是独立起止计时器实测）；活跃时段估算平均重叠 26.9492、全窗口 0.1745；活跃窗口已准入调用日志结束速率 6.9747/s、全窗口 0.0452/s。Provider 服务端真实并发/配额**不可从客户端观测**，保持 `null/unobservable`。Dashboard 中文和 JSON note 已使用“日志估算/回推”，未修改 256 上限。
- 认证恢复**来源分类**来自成功令牌发布事件 `CNNC_AUTH_REFRESHED.exchange`：自动刷新=`browser/http`，人工登录/导入=`manual-portal/browser-import`，缺失/未识别计入 unknown。12-17 ledger 两个事件均为 `manual-portal` → auto 0 / manual 2 / unknown 0（真实 0，非缺字段）；历史无法归属的事件记 unknown 而不是 0。该计数是“按来源的成功令牌发布”，不等同于独立证明每次都有故障→恢复状态转移；没有字段的历史数据保持未知。

## 6. 回滚方案（最终 HEAD 一致）

- 上次不一致原因：旧 `ROLLBACK.py` 把 `deployed_sha` 硬编码为 `2ada5e2`，而生产已 `066c40d`；旧备份目标 `e31894c` 早已过期。本轮保留严格 `current == deployed_sha` 校验，绝不删除 HEAD 检查；目标固定为 **本轮上线前 `066c40d`**，部署 HEAD 为最终合并提交，文档合并后的最终 HEAD 再次纳入回滚清单与预检（见部署记录）。
- 新工具 `scripts/manage_release_rollback.py`：`backup`（严格 HEAD/target、分支、E 盘；Git 快照、状态 DB 一致性在线备份+integrity+sha256、修改文件、任务 XML/进程/配置指纹；**model.env/curl/auth 等只记指纹永不复制明文；进程命令行凭据整行省略/深度脱敏**）、`precheck`（只读，严格 SHA、备份防篡改/DB 完整性/锁与 writer/任务状态）、`rollback --execute`（仅代码 `git reset --keep target`；重叠本地修改先拒绝、不重叠的 tracked 修改由 git 原样保留并前后 SHA-256 指纹核验；立即复核 HEAD；**绝不覆盖 SQLite、不重放远端**；执行前后 DB sha256 必须一致）、`rehearsal`（E 盘隔离复制候选代码快照+DB，旧 066c40d 只读打开新库并校验无网络/无可写 SQLite）。
- 验证：最终回滚套件 40 项（含本轮新增 reset --keep 本地修改保留/重叠拒绝回归）+ 文档/监控回归通过；此前隔离演练 16/16 PASS（旧 066c40d `status` 读取候选 12-17 DB 成功，run_id=1 FINALIZING/frozen=22，DB sha256 前后一致，网络/可写 SQLite 尝试均 0）；操作手册 `docs/runbooks/RELEASE_ROLLBACK.md`。
- 生产只读预检与最终 HEAD 备份见下方部署记录；除非上线出现明确回归，本轮不执行生产真实回滚。

## 7. 部署、GitHub CI 与上线验证

- 2026-12-21 19:02:24（本地）安全暂停 7 个 CNNC 写任务，确认无 writer Python 进程；GitHub PR #64 以 `--match-head-commit 9ef8c29` 合并为 `b76e51fbcdfadbad6b0d76fc4aedd8160e19e4b1`。
- 生产 `fix/cnnc-new-portal-auth-20261207` 快进到 `b76e51f`；生产原有 5 个被修改 tracked `.pyc` 前后 SHA-256 全部一致，未被覆盖。
- 官方发布备份：`E:\.A中核运维\_release_backups\cnnc-final-remediation-20261221-20261221-190257`；deployed SHA `b76e51f`、rollback target `066c40d`；SQLite 在线一致性备份 `integrity_check=ok`，32 artifacts、10 task XML，manifest `310eeda3…`，`backup_self_check=PASS`。
- 只读 `precheck`：**43 passed, 0 failed, 0 warnings**；严格校验 live HEAD==manifest deployed SHA==expected，target 为祖先且不同，writer 无活跃。
- 只读 Dashboard 任务重启：PID 32136→19460；`/health` HTTP 200 `status=ok, readonly_mode=true`。随后恢复 7 个写任务为 Ready，未改任务 XML/凭据/数据库配置。
- 新代码首次自然调度 closeout：19:05:01 启动、19:05:35 结束（exit 2 = 当天仍有真实 pending 阻塞，诚实不发布）；scheduler counters 出现 `crawl_submit_active_aggregation_wait_max_ms=0` 等新字段。真实落盘 `closeout_timings.json`：单次 admitted closeout 19.335s、当日累计 19.335s、1 次、`count_source=stored_totals`；Dashboard summary 成功返回 `closeout.single.available=true`，model `configured_cap=256`、本地派发峰值 10、客户端日志估算重叠峰值 112、Provider 服务端并发 null；新 wait 计数 available=true 且主动聚合等待 0。
- 生产 smoke 是代码/只读面板/计时写入/调度恢复检查；当天 2026-12-21 自然业务尚未到最终截止，仍在 20:35 前自动收口窗口，**不宣称今天或 2026-12-17 已生成 Excel**。回滚只做预检，未执行真实生产回滚。
- 文档跟进：本报告合并后为新的最终 HEAD（M2）；该 docs-only 提交后再次生成最终官方备份并只读 precheck，结果以 E 盘最终 `RELEASE_MANIFEST.json`、`precheck-final.json` 和交付记录为准，不在本文件自引用其自身提交 SHA。


## 8. 前后对照

| 指标 | 之前（2026-12-17 生产/模拟） | 本轮后 | 口径 |
|---|---|---|---|
| 10K 爬虫任务数量 | 242（聚合 B；原始 A=385） | 385（C） | 离线同环境模拟 |
| 主动聚合等待 平均/P95/最大 | 570.2 / 900 / 4500s | **0 / 0 / 0s** | 模拟；主动跨 tick 等待平均 548.1→0 |
| 实际提交等待（首见→提交） | 570.2 / 900 / 4500s | 0 / 0 / 0s | 模拟；仅预算不足可显式延迟 |
| 最终业务完成时间 | 虚拟 18:05（B/A） | 虚拟 18:05，FINALIZED | 离线模拟；C 真实墙钟 652.7s 受并发影响不作对比 |
| SQLite 吞吐 | 上一轮优化后 61.68 行/s（基线 47.92） | 未改动该路径 | 上轮基准，沿用；本轮无性能回退改动 |
| MODEL 吞吐/并发 | 服务端未知；客户端峰值 165、活跃均值 26.95、QPS 6.97 | 同上；上限 256 未改 | 12-17 审计，客户端口径 |
| Excel 生成/保存+manifest | 无准确计时 | 集成测试 353.8ms / 53.9ms / 30.1ms（总 438.9ms） | 隔离集成；历史 12-17 历史值为未知；新运行入库 |
| 异常自动恢复数量 | 旧逻辑 0 | 8 个陈旧 remote 不再阻塞（4 全成功关闭 +4 预爬旧任务范围外；冻结内关键 1 个 job 88） | 只读副本 + 新 status |
| 仍需人工处理数量 | 22 项（含 7 虚增 +1 重叠） | **13 条冻结缺价（7 文档）**；另 13 条历史追加失败链接，共 26 条缺价 | 权威 readiness |
| 重复提交数量 | 模拟 0 | 0（10K/6K/1K 重启/全量） | 模拟/测试 |
| 数据遗漏数量 | 0 | 0（lost/extra=0；稳定身份哈希一致） | 模拟/测试 |

## 9. 证据索引

- 生产只读：`runtime/incremental_price_audit/2026-12-17/{daily_status.json,BATCH_STATE.md}`；只读快照 `E:\_zcode_tmp\cnnc-final-fix-20261218\{status-2026-12-17.json,doctor-2026-12-17.json,new-status-prod-1217.json}`。
- 离线一致性副本与逐项表：`E:\_zcode_tmp\cnnc-final-fix-20261218\{prod-2026-12-17-copy.sqlite3,p0-22-evidence.json,22-item-evidence.md,p0-recovery-report-20261218.md}`。
- P1：`E:\_zcode_tmp\cnnc-final-fix-20261218\p1-lab\REPORT.md`、`evidence\abc-matrix.{md,csv,json}`、`evidence\c-*`。
- P2：`E:\_zcode_tmp\cnnc-final-fix-20261218\{p2-final-evidence-2026-12-17.json,p2-integration-timing\}`。
- 回滚/备份：`E:\.A中核运维\_release_backups\cnnc-final-fix-20261218-pre-20261218-084132\`；最终发布备份与预检见部署记录；`rollback-rehearsal-20261218\rehearsal-report.json`。
- 全量回归（本轮最终冻结候选）：`E:\.A中核运维\_run\cnnc-final-remediation-20261221\full-regression-final.log`，**5716 passed, 10 skipped, 1 xfailed, 0 failed**（1409.40s；PowerShell 7.4.6 在 PATH）。GitHub Actions：PR #64 head `9ef8c29` 的 push run `50782365717` success；merge commit `b76e51f` 的 push run `50786160811` success（见 `ci-result.json` / `ci-postmerge-*.json`）。
- 审计：2026-12-18 正式审计 Round 1 Critical 1/Important 6 → 集中修复后 Round 2 PASS（两轴独立，Critical 0 / Important 0）。2026-12-21 审计后增量仅做定点复核（`DELTA_REVIEW_20261221.md`）：发现并修复 3 个 Important，复核 PASS，无剩余 Critical/Important；未启动第三轮正式审计。

## 10. 未决与需要人工处理

- **2026-12-17 历史业务**：要合法出表，必须先解决 13 条冻结缺价（12 zkh 重新采集/人工核实、1 guangbo 页面人工核实），并处理 13 条快照外历史失败客户链接；或由业务方按原规则明确授权缺价例外/重新采集。代码上线不等于历史业务完成，本轮没有伪造 Excel/manifest。新 Dashboard/只读 status 已按冻结范围去重为 13 条阻塞（7 个 documentId），并明确显示 `direct_reasons`；22→13 是统计口径修正，不表示 13 条真实失败已经修复。
- **外部限制**：Provider 服务端真实并发/配额仍未知；中核 Token 8h/手工登录机制未改；zkh 服务端子任务失败需人工确认；历史旧任务 error_text=NULL 的原始分支无法从现有证据反推（新代码在 record_harvest 公共 seam 保留已有 MANUAL 诊断，达到上限无原因时写稳定标签，并新增回归测试）；预爬旧任务未物理删除/退役（既有测试要求旧记录不可变），仅从冻结权威阻塞口径中剔除并保留为运行级透明信息。
- **未做**：生产真实 10K 压力、生产 SQL、强制收口、重新创建招商局任务、修改认证/数据库配置、人工审批/推送、删除历史数据。
