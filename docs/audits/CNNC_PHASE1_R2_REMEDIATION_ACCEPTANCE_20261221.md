# CNNC 第一阶段 V4.1-Flash-1214 二次独立整改验收报告

日期：2026-12-21（Asia/Shanghai）。性质：独立隔离整改、回归与发布前评审材料。**未部署、未真实回滚、未操作生产任务/业务数据。**

## 一、最终状态

```text
BASELINE_VERIFIED=YES
PRODUCTION_HEAD=2eace6c55afb6e8943f065a0f2c4273c73169e74
CANDIDATE_VERSION=2eace6c55afb6e8943f065a0f2c4273c73169e74 + working-tree-73eb6b8e0585fcc551861074d9b6b5905a0ce2547e0a9fd30ad77a9f583d86ce
ISSUES_REVIEWED=10
ISSUES_CONFIRMED=10
ISSUES_FIXED=10
ISSUES_NOT_REPRODUCED=0
P1_FIXED=7
P2_FIXED=3

FROZEN_SCOPE_CLASSIFICATION_FIXED=YES
JOB86_CLASSIFICATION_FIXED=YES
REMOTE_STATE_SAFETY_VERIFIED=YES
DRAIN_FINALIZE_CONSISTENT=YES
CUSTOMER_ABSENT_PROJECTION_FIXED=YES
TICK_METRICS_ISOLATED=YES

ROLLBACK_TASK_WHITELIST_VERIFIED=YES
ROLLBACK_REVALIDATION_VERIFIED=YES
ROLLBACK_RUNTIME_BINDING_VERIFIED=YES
WRITER_DETECTION_VERIFIED=YES
SENSITIVE_FILE_PROTECTION_VERIFIED=YES

HISTORICAL_1217_REGRESSION_PASSED=YES
HISTORICAL_1221_REGRESSION_PASSED=YES
NORMAL_EXCEL_FLOW_TEST_PASSED=YES
DATA_INTEGRITY_PASSED=YES
CAPACITY_10K_SIMULATION_PASSED=YES
RESTART_RECOVERY_PASSED=YES
PERFORMANCE_REGRESSION_FOUND=NO

TARGETED_TESTS_PASSED=YES
FULL_REGRESSION_PASSED=YES
DASHBOARD_JS_PASSED=YES

INDEPENDENT_AUDIT_COMPLETED=YES
AUDIT_ROUNDS=4
REMAINING_CRITICAL=0
REMAINING_IMPORTANT=0
REMAINING_MINOR=3

PRODUCTION_DATA_MODIFIED=NO
PRODUCTION_CODE_MODIFIED=NO
DEPLOYED=NO
READY_FOR_RELEASE_REVIEW=YES
```

说明：`READY_FOR_RELEASE_REVIEW=YES` 只表示候选版本与证据达到进入发布评审的条件；本轮无部署/生产回滚授权，不代表生产已修复或历史缺价已补回。真实回滚、真实任务启停/重启、生产 SQL/业务接口调用均未执行。

## 二、真实基线与隔离

- 生产仓库 `E:\.A中核运维\cnnc-prod-runtime` 开工与收尾复核：分支 `fix/cnnc-new-portal-auth-20261207`，HEAD `2eace6c55afb6e8943f065a0f2c4273c73169e74`，仅 5 个既有 tracked `.pyc` 状态改动，无任何生产源码修改；未部署、未提交、未 push、未创建 PR。
- 上一轮前序 `066c40d833ccb13a0ee23465f9f912710d6a5f17` 与生产最终提交已用 Git 对象复核；独立复审 `E:\CodexDownloads\CNNC_独立复审_20261221_2eace6c.md` 的 7 P1 + 3 P2 全部逐项复核，十项均成立并修复。
- 候选：`E:\_zcode_tmp\cnnc-phase1-v41-20261221`，分支 `fix/cnnc-phase1-v41-remediation-20261221`，基线 HEAD `2eace6c...`，未 commit（按授权）。工作树指纹 `73eb6b8e0585fcc551861074d9b6b5905a0ce2547e0a9fd30ad77a9f583d86ce`；`CANDIDATE_MANIFEST.json` 列出 19 个整改文件（不含本报告）SHA-256。最终代码/测试/文档与此清单一致。
- 生产 runtime 是 junction → `E:\.A中核运维\cnnc-ops-agent\runtime`，未以目录名判断隔离。本轮所有写入、测试、缓存、日志和证据在 E 盘；Python 全程 `-B`、pytest `-p no:cacheprovider` 且 basetemp 在 E；未写 C、未改生产认证/数据库/任务/代理。
- RED 基线用 detached E 工作树 `E:\_zcode_tmp\cnnc-v41-baseline-2eace6c` 重放新增测试：业务测试 22 failed/5 个对照 passed；回滚代表测试 9 failed。

## 三、10 个问题逐项整改对照

|编号|级别/复核|真实根因与触发|修复前后测试证据|修复位置|
|---|---|---|---|---|
|B1|P1，确认成立|冻结范围权威状态把挂在未终态采集行的 MANUAL 任务归入 `crawl_pending` 主桶并按行去重；性能层却只从中断/终态 crawl 猜 overlap，再用去重总数与候选数相等反推范围，job86（17 行 pending、0 成功）因此被判 `excluded_out_of_scope`、`scoped_manual_total=0`。计数相等还可交换范围内外任务身份。|修复前 job86 类用例红；修复后 job86=任务1/影响17/待采集阻塞17、`final.pending=17`、`scoped_manual_total=1`、`needs manual` 直接原因+主瓶颈，`excluded_out_of_scope=0`。多 pending、部分 SUCCESS、全部 SUCCESS、范围混合、多分类、仅范围外、无关联、已替换、缺 `__crawl_required`/坏 row_json、不完整身份元组均有断言。|`incremental_audit_status.py::_frozen_final_scope/_direct_reasons`、`performance_monitor.py::_manual_blockers_section/_bottleneck_text`、`app.js`、`page_price_semantics.py::crawl_identity_complete`、finalize 身份匹配|
|B2|P1，确认成立|关闭谓词用状态黑名单且可漏传：`SUBMIT_INTENT`/`SUBMIT_UNKNOWN`/`PRIORITY_PENDING` 在 batch_sql 全有效成功时也被排除正式远端检查，空/未知/缺失 job 也可关闭；未要求 job 持久身份证据。|修复前三种状态的 build 均 `ready=true/artifact缺`；修复后三者分别保留 `remote_intent`/`remote_submit_unknown`/`remote_priority_pending`，status/ dashboard 不显示“采集结果已齐全”，artifact 为空。MANUAL_REQUIRED+全有效成功+POST/身份仍就绪且原 state 不改。|`page_price_semantics.py::remote_job_is_closed_by_linked_success`；finalize/status/dashboard/performance/backlog 全调用点传真实 job/state|
|B3|P1，确认成立|`_backlog` 是唯一生产调用点未传远端状态，导致 RUNNING/SUBMITTED/EXPORTED 等全成功时被 `local_closed` 移除、回收0次却 `DRAINED`，正式收口仍 remote_pending；intent/invalid/孤儿缺失同一量纲。|修复前5类状态 backlog红、RUNNING 回调0次；修复后 RUNNING/SUBMITTED/EXPORTED/PRIORITY 待回收、UNKNOWN/intent/invalid/孤儿保留阻塞，drain 对 RUNNING 至少 harvest 1次再 DRAINED，job88 仍关闭；公开 outcome 兼容既有 `WAITING_REMOTE`/`BUDGET_EXHAUSTED`。|`incremental_price_audit.py::_backlog/_remote_drain_progress/run_existing_remote_drain/run_incremental_tick/run_harvest_only`|
|B4|P2，确认成立|客户缺席已使正式 required=false，但状态 `_page_price_rows` 和 raw `crawl_unplanned` 仍用原始 `__crawl_required=True`，把授权豁免计成缺价并形成错误 `MISSING_PAGE_PRICE_ROWS`，force expected 随之冲突。|修复前缺席+extLink 状态缺价1/直接原因误报；修复后 `CUSTOMER_NOT_FOUND`/旧 `LOOKUP_FAILED` 的 readiness/page required/missing/frozen_missing/direct reasons一致为0，finalize required/missing0 且产物可构建；SKIPPED/NOT_PROVIDED/请求失败/矛盾正价仍 blocking、missing1。|`customer_price_semantics.py::effective_page_price_required`；status `_page_price_rows/_frozen_final_scope/raw crawl_unplanned`；finalize required 判定|
|B5|P2，确认成立|`metrics_json` 只 merge 不删；`crawl_submit_flush_reason_*` 按实际发生动态写，下一轮缺席时旧值永久残留；同类条件写入本轮 key 也会粘住，前端直接展示旧 low_flow/near_cutoff。|修复前第二轮旧原因仍在；修复后五轮（旧策略→同 tick→空闲→预算不足→恢复）每轮 reason/label 与原始计数器/API/Dashboard 同轮；真实0保留、缺字段未知；`recovery_*`、嵌套 `local_fallback` 清理；累计契约/final untouched。|`daily_audit_store.py::update_daily_metrics`与 `_LATEST_TICK_OPTIONAL_KEYS/PREFIXES`；`incremental_price_audit.py` harvest-only 持久本轮 local_fallback；JS |
|S1|P1，确认成立|restart 参数未限定已审只读 Dashboard、任务名直接拼 PowerShell，reset 失败/DB/文件保留失败后仍可能停启任务；身份验证和副作用边界不清。|修复前写任务名/注入/失败 reset 可引重启；修复后仅精确 `CNNC-Dashboard-ReadOnly`、解释器真实路径+严格7-token argv+repo/log-root+工作目录 XML 验证，静态名在预检前、reset前身份验证、重启前重验；reset失败/HEAD/DB family/local保留/备份/前置失败 stop/start均0，仅全成功重启1次。|`manage_release_rollback.py::_validate_dashboard_restart_name/_validate_dashboard_task_identity/_restart_task_and_probe/execute_rollback`|
|S2|P1，确认成立|第二次 verify 的 `ok` 被忽略，两次结果未绑定；reset 前只重读 HEAD；可重封清单换 target/checksum，或预检后启动写者。|修复前二次 verify=False 仍 reset；修复后二次失败/备份追加/重封SHA/重封换更早祖先/分支变化/写者出现/备份缺失均 `executed=false`、reset/任务0；reset前完整重跑同 manifest SHA+family SHA precheck。|`verify_backup` 单次读 manifest；`execute_rollback` 二次校验与最终全量重检|
|S3|P1，确认成立|runtime_root 可由参数指向空目录；指定日 DB 缺失静默换最新日；锁权限错误被当 inactive，探测失败继续；只 hash 主库，WAL-only 变更不检出；`None==None` 可判未变。|修复前 decoy过预检、锁权限非活跃、WAL主文件不变误PASS；修复后 decoy/错日期拒绝且探真实绑定 runtime；权限/重解析锁 unknown阻塞；主库+WAL/journal family检出仅WAL提交；空/缺库/不可读/非SQLite头均不宣称未变；重封改日期被拒。|`manage_release_rollback.py::_probe_lock_file/_lock_candidates/_sqlite_family_snapshot/run_precheck/verify_backup/execute`|
|S4|P1，确认成立|写者识别只枚举部分文件名且通常要求命令含生产绝对路径；漏 approve/reject `--execute`、相对脚本、模块、包装/子进程；只读诊断未细分。|修复前 approve/reject甚至带 --execute 均0检出；修复后人工通过/驳回 `--execute` 含引号/`--exec/--exe`、相对/绝对/-m、PowerShell、认证、补推、调度、预爬、本地兜底、子进程均命中；纯读 status/lock-status/doctor、审批预览、auth --status/--selftest/--scheduled-refresh-curl --preview 和普通 pytest 不误报；复合写入口保守命中。|`manage_release_rollback.py::_writer_invocation_single/_writer_invocation/writer_process_candidates`|
|S5|P2，确认成立|rehearsal archive/overlay 完全未用敏感路径策略，配置/修改文件复制也用名称 denylist 且跟链接；`auth_storage_state`/大小写/尾点/ADS/重命名/副本忽略源可绕。|修复前无害标记 `.curl`/auth_state 等进 candidate-tree/rollback-tree 且日志泄漏；修复后归档成员/overlay/备份 modified/config 均只留哈希或排除，覆盖 tracked/dirty/untracked/ignored 源、普通名同内容副本、未暂存/已提交 rename/copy、CRLF、链接/重解析；正常 staged 新代码文件仍备份并可演练。|`_is_secret_path/_config_candidates/_collect_config/_extract_git_archive/_sensitive_copy_destinations/_current_sensitive_blob_hashes/_overlay_candidate_dirty`|

## 四、关键设计与兼容性保留

- 共享语义: `remote_job_is_closed_by_linked_success` 正向允许集；`crawl_identity_complete` 所有匹配点 fail-closed；`effective_page_price_required` 唯一页面价必爬范围；`final.blocker_attribution` 是范围/状态/业务行/去重唯一事实源。
- job-88 行为保留：MANUAL_REQUIRED、16关联成功精确价、post_attempted=1、非空 remote_identity，backlog/formal不阻塞、历史state不改写。旧本地兜底授权只保留既有测试钉住的三状态+`本地兜底:*`证据，不能绕过 COMPLETED/SUPERSEDED/RECOVERY证据；其他状态、空未知、缺失/孤儿/跨job关联全阻断。
- 未改业务写入入口、生产配置或正式Excel格式；未取消检查/降低完整性/吞异常/伪造成功。正常同 tick 聚合、≤100/商城身份分组、预算不足可恢复、历史pending/孤儿、Detail频率/并发、模型256、三套认证、SQLite WAL与索引优化均仅由共享谓词/读取投影消费，不改性能模式。
- 正常Excel路径与正式产物不可变由既有 finalize/force/completion/回归 tests 覆盖并在最终全量中通过；job86/历史业务事实未被统计修复改写，也未自动重试。

## 五、历史场景复验

- **2026-12-17**：最终 `test_final_blocker_recovery_20261218.py` 历史副本用例通过（历史原证据先复制到私有 tmp，未改原副本/WAL/SHM）。冻结22，Detail/Model各1386，冻结内缺价13/7文档（zkh12+guangbo1）、追加13、总缺价26、final.pending13、run_level_pending18、overlap1；job88 的16成功不重计人工，终态失败仍阻止正式出表。`E:\_zcode_tmp\cnnc-final-fix-20261218\prod-2026-12-17-copy.sqlite3` 未被本轮写入。
- **2026-12-21**：用上一轮 release backup 的 sqlite 只读复制到 `...evidence\historical-20261221-runtime`，最终候选回放写 `current-code-status.json`：final.pending17、readiness crawl_pending_blocked17、remote_manual1、overlap1；`blocker_attribution.manual={blocker_units:1,remote_job_count:1,affected_rows:17,blocked_rows:17,pending_rows_blocked:17}`；performance `scoped_manual_total=1`、job86 `deduplicated_overlap`/受影响17、job75 stale closed、job97 范围外；直接原因“17 条受1个MANUAL_REQUIRED…需要人工处理，不是正常等待；不得自动重发”，bottleneck `manual_review`。DB复制前后SHA相同（9c9fc…），job86 state未变。该回放只带主状态库，不含追加失败链接所需业务侧车，故未用其改写历史缺价总数。
- **正常/异常业务**：历史/正常出表、缺价/终态、远端不确定/运行/替换/身份缺失/重复链接/多商城/预算/中断恢复/锁冲突/缺字段/客户缺席分支均在新增或既有回归中覆盖，最终全量与专项结果见下。

## 六、验证结果与性能/完整性的分层证据

- 新增业务测试：RED基线22 failed/5 control passed；最终历史+投影+监控+blocker文件 `business-r1fixed-suite.log` 130 passed（含历史12-17副本）；B3/job88/drain/intent/孤儿等定向均通过。完整最终收口/force/completion/runtime/recovery等包含在最终全量。
- 回滚:S1-S5新增故障注入与原用例全量在最终 pytest；专项 S5 8项、S4 writer classification、S3/S2/S1修复定向日志均在 evidence；原始回滚全文件66/40等中间记录仅作开发过程，不作为最终数。最终**带所需pwsh环境的全量单次运行** `full-regression-final-r2-with-pwsh.log` 为 **5787 passed, 10 skipped, 1 xfailed, 2 warnings in 1680.59s（28:00）**，`full-regression-final-r2-with-pwsh.exit.txt` 退出码0。首次全量（默认PATH）`full-regression-final-r2.log` 为5780 passed/7 failed（exit1），7项全部因 `shutil.which("pwsh.exe")` 为None的调度器环境前置失败；随后把E盘内置 `pwsh7` 加入PATH，受影响的7项重跑7 passed（`full-regression-env-recheck.log`），再以该环境从头干净全量运行得到上述5787 passed。无候选代码修改；跳过的10与xfailed1与历史基线一致，未把失败/未验证当通过。
- 性能同一环境/输入：最终候选与基线 `2eace6c` 对同一归档状态输入、同一 read-only DB copy、auth_data_dir 不存在、10次 GC 后计时，`build_performance_snapshot` 基线 median 52.586ms/mean51.675/max59.955，候选 median37.924ms/mean38.271/max40.239；median约降27.88%，未发现退化（`bench-baseline.json`、`bench-candidate.json`）。这是离线读取投影微基准，不是生产压力/端到端时延。
- 10K隔离容量/中断恢复（`tools.capacity_lab.incremental_day --rows 10000 --mode both --keep-temp`，最终业务代码，E盘 simulated time，非生产压测）：两种模式 `complete=true/FINALIZED/COMPLETE/errors=0`，到达/冻结/发布均 10000 行，DETAIL/MODEL 均 9967 个业务项成功、0 失败；distinct crawl identity 9966，385 个任务，post/submit attempts 385、重复 POST/submit 0、harvest duplicate0、跨任务错配0；身份 multiset SHA-256 两模式一致 `20cd1164...`，顺序/往返身份一致，合法重复34、丢失/额外/非预期重复均0，缺价/远端未完成/未归因行均0，DB integrity ok。普通日 real_seconds 587.334s、CPU584.016、peak RSS 397,922,304 bytes、最终库56,262,656 bytes；在虚拟12:04（已到5380行）模拟 hard-kill 重启后 real_seconds561.271s、CPU560.312、peak RSS623,144,960、最终库56,258,560 bytes，恢复1条耐久CLAIMED并重放其未持久化DETAIL边界读取（+1请求，retried1），模型/任务POST数不变、最终10,000权威行集合与普通日相同。**限制**：这是离线 fake-boundary 单进程虚拟时间模拟，模型按256聚合吞吐投影、实际测量并发1；不是服务商/网络/数据库实机压测，不注入429/认证/漂移，不测OS文件损坏/多进程锁冲突（另由故障注入测试覆盖）。`incremental_day_baseline.json`/`incremental_day_restart.json`/`incremental_day_summary.md`/`incremental_day_measurement.json`；退出码0，两模式合计墙钟约19分钟（real_seconds分别约9.8/9.4分钟）。
- 提交策略 F：最终 `test_crawl_same_tick_submit_20261218.py` + `test_crawl_submit_aggregation.py` 33 passed（298.94s），覆盖100/200/201/500/1000/6000/10000相关规模、同tick、历史/孤儿、预算不足、旧跨tick可选对照；同tick只证明无凑批跨轮，不等于HTTP发送0延迟。
- 数据完整性：SQLite family WAL-only故障注入保存前后主库同SHA但WAL/family变化被拒；缺库/权限/重解析/孤儿均不误放；无数据丢失/重复/额外行/重复提交断言由全量测试支持；备份验证器对上一轮备份的只读复算一致。收尾只读观察生产 live SQLite SHA-256 为 `C0ECF06AE541DB6028DB8699D564D7C05071CFFA086553689CF8C7AF1B3D8434`（生产可能自然写入，本记录只证明末次只读观察值，不宣称与开工前相同，更不表示该数据库是历史备份副本）；本轮对生产只执行 HEAD/status/只读hash观察，无写操作。
- Dashboard JS：最终 `dashboard-js-final.log` ALL PASS（329条 ok 断言），含 job86 需人工重叠/17影响行，不出现范围外，idle 不继承 flush reason、同 tick 最新原因。
- 文档：最终 `docs-context-tests-final.log` 5 passed；TESTING行数预算满足；runbook 已同步。

## 七、回滚工具异常路径与证据等级

- S1–S5 的故障注入表见上；任务启停全部测试替身/spy，**未调用真实 Stop/Start-ScheduledTask 或真实服务**；`task_stop_count=task_start_count=0` 在所有拒绝路径，只有全验证成功且任务XML重验一致才为1/1（测试替身）。
- 对历史生产备份用新验证器只读重算 `verify_backup`：ok=true，27 checks全部通过，无警告，manifest sha `e3b9ba3aa510fdd4e72ace522812590e2200de33f87580de61896186980fadc9`。新验证器未写备份。
- 版本匹配：manifest deployed=`2eace6c...`，target=`066c40d...`，tree/ancestor/HEAD核验通过；生产当前HEAD仍为2eace6c。备份完整性≠真实回滚；隔离兼容性演练的历史结论仅限上一轮记录，本轮故障注入=临时仓库/假任务；**真实生产回滚=NOT_RUN**，本轮未重新演练真实生产备份，也未部署。
- 残余运维边界（审计接受、非代码阻断）：Windows 进程/任务与文件探测无法与所有无共同锁的外围写脚本构成原子临界区；工具已做到 reset 前紧邻 full precheck+fresh manifest/family SHA、任务重启前重验，但开停/写入瞬间的调度竞争须以授权停写窗口控制。敏感源先被移走且无任何保留源、历史/哈希线索时，普通名新文件内容不可仅凭内容识别为凭据，仍是数据防泄漏的根本边界；不据此宣称绝对 DLP。另 `--help` 等极短只读参数可能保守误报为写者（只会多拒绝不会漏放）。审计最终计数见下。

## 八、独立双轴审计轮次与处置

- 初始两轴（Standards A/ Spec B）独立只读初查：确认规范轴 S1–S5、业务轴 B1–B5；无 Critical。第一轮发现集中在S5忽略源/副本/改名、任务身份/重启前重验、manifest日期/锁重解析、fingerprint-only链接、B1证据完整、B5 recovery_*/local_fallback、orphan/intent、S4 argv/缩写/复合/只读误报、staged新增内容保全。
- 第一轮全部确定性 Important 修复后第二轮：Spec 指B1完整身份在状态投影/finalize分叉、S4复合只读；Standards指S5副本/未暂存改名与固有TOCTOU窗口。继续修复并补测试。
- 第三轮及最终增量复验：Spec 发现 blanket 排除所有 staged-added 导致普通新文件备份不完整（真实回归），立即改为仅敏感路径/hash排除并加普通 staged 文件保全测试；Standards/Spec最终均独立只读确认 **Critical 0 / Important 0**。最终代码/测试版本与本次审计/验证指纹一致：`2eace6c + 73eb6b8e...`。
- 残余 Minor（不阻断发布评审）：① 无共同写门下的极窄调度TOCTOU窗口；② 凭据源消失且无保留/历史/hash线索时纯内容不可辨边界；③ 极少数瞬时只读 `--help`/缩写可能被保守判写者，只导致回滚预检多拒绝。未用主工程师总结替代审计；两轴各自读最终代码/测试。

## 九、上一轮验收口径更正

见并采用 [CNNC_FINAL_ACCEPTANCE_20261221_ERRATA.md](CNNC_FINAL_ACCEPTANCE_20261221_ERRATA.md)：等待三口径分开、不得称HTTP延迟0；数据库哈希原库/副本归位；回滚五层证据分别标注（完整性通过/版本匹配/历史隔离演练/本轮异常注入/真实回滚NOT_RUN）；代码修复≠历史缺价恢复，部署未做≠业务流程通过。原证据文件未改。

## 十、未决事项、外部限制与发布建议

- 未决业务（不属于本轮代码修复）：2026-12-17 缺价 13（加追加13=26）及终态阻塞仍需业务处理/授权；2026-12-21 job86 仍需人工处置，不能自动重试；这两项未被“统计修复”改变。
- 未获授权：任何 commit/push/PR/生产部署/重启/任务启停/生产回滚/业务写接口/生产SQL。只读生产HEAD/状态与备份校验完成；未执行实际HTTP提交冷却/并发压力或服务商配额测量，模型服务端配额仍只能保守配置256/未知；本轮10K为隔离虚拟业务时间模拟，非生产容量验收。
- 建议：**满足进入发布评审的条件**。请评审候选差异与上述残余边界，在授权发布窗内按回滚runbook先停写/验证再部署；未经业务授权不要处理真实job86/历史缺价，不得把本报告当上线或业务恢复证明。

## 十一、关键证据与报告绝对路径

- 本报告：`E:\_zcode_tmp\cnnc-phase1-v41-20261221\docs\audits\CNNC_PHASE1_R2_REMEDIATION_ACCEPTANCE_20261221.md`（证据副本同名于 evidence 目录）
- 更正：`E:\_zcode_tmp\cnnc-phase1-v41-20261221\docs\audits\CNNC_FINAL_ACCEPTANCE_20261221_ERRATA.md`
- 候选清单：`E:\_zcode_tmp\cnnc-phase1-v41-20261221-evidence\CANDIDATE_MANIFEST.json`
- RED：`...\business-new-tests-red-baseline.log`、`...\rollback-new-tests-red-baseline.log`
- 最终成功全量：`...\full-regression-final-r2-with-pwsh.log`、`...\full-regression-final-r2-with-pwsh.exit.txt`（5787 passed / 10 skipped / 1 xfailed，exit0）。首次默认 PATH 的失败记录原样保留为 `...\full-regression-final-r2.log`、`...\full-regression-final-r2.exit.txt`（退出码1，仅7项缺pwsh环境）；R3 报告另有引用更正说明。
- 关键专项：`...\business-r1fixed-suite.log`、`...\b5-final-rerun.log`、`...\s5-all-final2.log`、`...\s5-staged-final.log`、`...\writer-detection-r2.log`、`...\dashboard-js-final.log`、`...\docs-context-tests-final.log`
- 历史/性能/容量：`...\current-code-status.json`、`...\bench-baseline.json`、`...\bench-candidate.json`、`...\capacity-10k-run.log`、`...\capacity-10k\`（结果文件以实际产出为准）
- 状态/任务记录：`...\PROGRESS.md`、`...\make_candidate_manifest.py`、`...\check_counter_keys.py`
