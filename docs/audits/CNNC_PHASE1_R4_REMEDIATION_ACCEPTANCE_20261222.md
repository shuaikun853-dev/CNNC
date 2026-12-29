# CNNC 第一阶段 R4 最终整改验收报告

日期：2026-12-22（Asia/Shanghai）。对象：候选 `E:\_zcode_tmp\cnnc-phase1-v41-20261221`，`HEAD 2eace6c55afb6e8943f065a0f2c4273c73169e74` + 未提交工作树。性质：本地隔离候选验收；**未 commit、push、合并、部署，未运行真实业务请求/爬虫/模型/迁移任务，未执行真实回滚或修改生产代码、数据库、任务和凭据**。

## 一、最终状态

```text
AGENT_COUNT=4
INDEPENDENT_REVIEW=YES
R2_BASELINE_VERIFIED=YES
R3_FINGERPRINT_VERIFIED=YES
R2_TEN_REGRESSIONS_PASSED=YES
R3_SIX_REGRESSIONS_PASSED=YES
F1_INVALID_POST_SUBMIT_CALLS=0
F2_SENSITIVE_OUTPUT_HITS=0
F3_DEFAULT_AND_EXPLICIT_RETARGET_BLOCKED=YES
F4_MIXED_COMMAND_WRITERS_BLOCKED=YES
ROLLBACK_SIDE_EFFECT_GUARDS_PASSED=YES
HISTORICAL_AND_NORMAL_FLOW_PASSED=YES
FULL_REGRESSION_RESULT=PASS_6119_PASSED_10_SKIPPED_1_XFAILED_0_FAILED
DASHBOARD_JS_RESULT=PASS_329_ASSERTIONS
DATA_INTEGRITY_PASSED=YES
CAPACITY_10K_AND_RESTART_PASSED=PASS_10000_BOTH_MODES
PERFORMANCE_RESULT=NO_STABLE_MATERIAL_REGRESSION
R4_FINGERPRINT=344c92c79214d4fbe006551f86f851f34b570b4f130224ff61c09d0bf34b63e6
FINAL_FINGERPRINT_VERIFIED=YES
REMAINING_CRITICAL=0
REMAINING_IMPORTANT=0
REMAINING_MINOR=3
PRODUCTION_CODE_DATA_TASKS_MODIFIED=NO
REAL_BUSINESS_WRITES=NO
REAL_ROLLBACK_EXECUTED=NO
COMMITTED=NO
PUSHED=NO
MERGED=NO
DEPLOYED=NO
READY_FOR_RELEASE_REVIEW=YES
```

`READY_FOR_RELEASE_REVIEW=YES` 仅表示隔离候选经本轮修复、审计、整改、最终全量回归和指纹复核，达到进入发布评审条件；不是上线批准，也不宣称生产实际不存在损坏记录或绝对零缺陷。没有执行上线动作。

## 二、输入、基线与隔离

- 完整任务文件 `E:\CodexDownloads\CNNC_R4_DeepSeek_V41_Flash_1214.txt` 实算 SHA-256 `6B5CD8D062F3949B5F1780D20E922A15DBBC3D8A08DECB0E9B9CEA0386929C8B`，与给定一致；R3 复审已全文读取。
- 开工先核验 HEAD=`2eace6c55afb6e8943f065a0f2c4273c73169e74`、分支=`fix/cnnc-phase1-v41-remediation-20261221`、暂存区空、无额外漂移。`R4_BASELINE_MANIFEST.json` 逐项保留原工作树 21 项字节；用 `git --no-optional-locks status --porcelain=v1 -z` 重算 R3 指纹 `ba9f7484fe30a13759a03b8a8f7c8b1a1382d0b36dd9cb4f605ce6fe617f1fa2`，一致。R3 报告单独计入，SHA-256 `e6bd045e1dc0ee31777388c07f1c31979dcba3f18c56290f51f98fa2e313cbe6`。
- R2 基线用 `R2_BASELINE_FILES` 逐文件核对 R2 原始清单（19 文件），复算 `73eb6b8e0585fcc551861074d9b6b5905a0ce2547e0a9fd30ad77a9f583d86ce`，一致；R3 的所有源码/测试/文档和报告在修改前已保存到新证据 `R4_BASELINE_FILES/`、`INPUT_R3_*.json/.patch/.md`。未用旧文件覆盖新工作树，未运行重写历史清单的旧脚本。
- 证据目录：`E:\_zcode_tmp\cnnc-phase1-r4-20261222-180222-evidence`。所有临时文件、隔离 Git/SQLite、缓存、日志、pytest basetemp、审计副本均在 E 盘新目录；旧 R3/R2 证据未覆盖。本轮不写 C 盘。证据生成脚本中一度生成了错误的超大 delta，已仅在本轮新证据内修正并重算，最终 `R4_DELTA_FILES.json`=`R4_CANDIDATE_MANIFEST.json` 的 18 修改+3 新增，无删除/重命名。
- 候选树扫描 590 files/46 dirs：重解析点 0、硬链接 0；候选与生产根/runtime/data 对象身份不重叠。生产只读元数据：HEAD=`2eace6c55afb6e8943f065a0f2c4273c73169e74`、分支=`fix/cnnc-new-portal-auth-20261207`、开工 5 个既有 tracked `.pyc` 修改；收尾复核同状态。生产 `runtime` 为 junction→`E:\.A中核运维\cnnc-ops-agent\runtime`；候选 runtime/data 为普通目录。未读取/复制真实凭据、生产业务库或整份 runtime。

## 三、智能体分工、独立性及迭代

- 共 4 个智能体：主智能体（基线、独立反例、共享文档、集成、最终验证、报告）；`f1-fixer`（只拥有 F1 业务模块与新增 F1 测试）；`rollback-fixer`（只拥有 `scripts/manage_release_rollback.py` 与 `tests/test_release_rollback.py`）；`independent-auditor`（未参与实现的只读审计者，只读冻结快照/证据，不改候选）。没有递归派生、没有其他外部 AI；两位修复者没有跑全量，全量仅主智能体在最终冻结上执行一次。
- 先由主智能体独立设计并实跑 F1/F2–F4 反例文件 `tests/test_r4_main_independent.py`、`tests/test_r4_main_rollback_independent.py`，不依赖修复者测试；随后两位修复者分别先跑原代码 RED、再最小修复和转绿。主智能体发现并送回 F1 harvest 腐坏 POST 拖垮整轮风险；独立审计者首次冻结后确认 F4 逻辑 alias writer 漏检 Important；B 修复后主智能体新增独立回归并重新冻结（旧指纹 `70ef5573…`→新指纹 `344c92c7…`），独立审计者按新指纹补审关闭。旧审计报告保留原文，补审另存 `INDEPENDENT_R4_AUDIT_RECHECK.md`。

## 四、四个原始问题：真实复现、根因、修复与红绿证据

| 编号/级别 | 是否真实复现（原代码） | 共同根因与修复 | 最终实测 |
|---|---|---|---|
| F1/P1 非法 `post_attempted` 可重新领取/提交 | 是。真实 Store 原始 0.5/-0.5经 `int()` 截0并调用 `_submit` 外部回调1次；原始1和2为0次；bad/空串抛 ValueError；原反例与扩展入口均在隔离库完成 | 读取层哨兵不等于写入口保护：`claim_remote_submission` 原重读 raw sqlite Row 后 `int()`、无身份条件与原子命中校验。新增三态 strict classifier；claim 只认 raw `type is int and ==0`、state=`SUBMIT_INTENT`、run匹配、无既有 identity，同事务带 `typeof=integer AND 0` 条件 UPDATE、rowcount=1 且回读持久化 integer1 后才返回；release 仅 canonical burned1 条件回0；supersede 仅 UNSET；recover sweep加 `typeof`；全部 reconcile/requeue/manual/rebuild/prewarm/redispatch/recovery 入口 strict；harvest 对坏 POST 在 crawl_results 前隔离，不写 SUCCESS/不成功/不拖垮合法 peer。`_row` 保持合法0/1→bool，非法→truthy非1哨兵2，不写回 DB。 | 修复者最终 F1 红：冻结 R3 基线 `72 failed, 27 passed`；绿 `99 passed`。主独立 F1 红 `12 failed,5 passed`→绿 `17 passed`。原 F1 反例最终外部 submit 次数：合法0为1、合法1为0、0.5/-0.5/2/-1/2.5/空串/bad全部0；原始值、类型、更新时间、状态保持不变。harvest 追加红 `6 failed`＋状态快照（坏crawl已SUCCESS/outcome FAILED）→9条隔离绿、相邻152 passed。 |
| F2/P1 敏感改名后编辑重新进入演练/备份 | 是。R3 rehearsal 返回 ok=True 且 candidate-tree 命中唯一无害标记；`_create_backup` 的 git-diff.patch 与 modified-working-files 也命中；普通正例本来可保留 | 归档阶段识别历史敏感集合仅用于档案，未用于 overlay/backup/patch/config；复制集合只看工作树当前 hash。统一计算历史 rename/copy（连续改名/copy留删源）+当前/HEAD/索引blob+工作树/配置复制集合，按大小写归一覆盖 candidate/rollback archive、dirty overlay、git-diff（`--no-ext-diff --no-textconv --no-renames`）、modified-working-files、config、报告/临时；解析失败在创建输出前拒绝。 | 修复者 F2 21条：原 R3 脚本红20条（clean RED 总计52 failed/17 passed，其中F2 20）→绿21。主独立F2两条红（真实备份/演练产物全扫命中）→绿。实际产物/解包树 marker 命中0；普通中文修改、未暂存/暂存新增正常保留并可从补丁恢复。 |
| F3/P2 默认预检漏检生产根 Junction 换目标 | 是。alias→A 创建备份后 alias→B，默认 `run_precheck` 仍 ok=True；显式旧物理 A/旧 runtime 也漏过，部分路径会实际 reset | 备份默认 runtime 从解析后物理 prod 派生而非原逻辑根；precheck/execute 使用 manifest 物理路径，不再重入原逻辑入口。保存 logical/resolved prod、runtime、state DB、日期目录路径+对象身份；precheck/execute 无论默认或显式旧物理入口都从记录的逻辑根/运行目录/DB 再解析，比备份时 realpath+volume/file id；reset前、首次任务变更（重启）前复核。 | 修复者 F3 9条 R3 红6→绿9；主独立 F3 根 alias 默认/执行前漂移红→绿。初始/预检后漂移拒绝时 reset=0、restart=0、task_stop/start=0、A/B HEAD与DB hash不变、无 ROLLBACK_EXECUTED；稳定 alias、普通目录、合法DB增长正例通过。reset 后漂移不重启，如实 ROLLBACK_INCOMPLETE。 |
| F4/P2 其他仓库绝对路径掩盖相对写命令 | 是。B;A 与 A;B 均返回 writers=[]、真实 precheck 误通过；另独立审计在冻结后发现并转交 alias 绝对路径漏检 Important，B修复后复审关闭 | 动作按段但路径归属整句：移除整句归属；引号感知拆片段，每段独立绑定入口/argv读写语义/路径归属；递归 PowerShell/pwsh `-Command`、cmd `/c|/k`，保留后代追踪；相对/未知cwd/-m保守，其他段/只读名/help/preview/普通文件不得免责。审计补漏：归属同时比较 manifest/显式逻辑根、解析物理根、realpath/大小写变体；修复 sibling-prefix 假阳性。 | 修复者 F4 39条最终含新增4参数+1执行前=44条，原 R3 红26+新增alias红5→全绿44；全套回滚最终225 passed。主独立F4混合矩阵 R3 红→最终全绿（含 alias 精确/大写）。独立审计原冻结30条：29 passed/1 failed（alias）；重冻结后30/30 pass。最终 alias 7 cases及变体 exact/upper/空格/forward mixed 均阻断；外仓写、sibling、alias只读仍放行。 |

## 五、同源排查新发现及本轮去向

在四个已报告问题之外，**按有独立可复现红测确认的不同缺陷行为计 10 项**，本轮全部修复；另对同一错误模式的所有剩余直接读取点做 strict 化，不另虚增“问题数”。

| 新编号 | 同源入口/行为 | 实跑证据与处置 |
|---|---|---|
| S1 | `claim_remote_submission` raw canonical0 但已有 `remote_identity` 仍可领取 | A/main 独立基线红，claim新增空身份Python+SQL条件；已绿。 |
| S2 | `_submit` 单个坏 intent 抛错拖垮同轮合法 peer；部分 counters 缺失在已持久claim后 KeyError | 0.5/-0.5/bad + 合法0同轮：原坏行抢提交/异常，现坏行0调用、合法peer恰好1次；setdefault仅防计数缺失；绿。 |
| S3 | `release_remote_submission_claim` 将非法2/-1/2.5当已领取清零，bad抛错 | 原 R3 真实Store红；现只canonical burned1且无identity原子回0，非法原样不写；绿。 |
| S4 | `supersede_unposted_prewarm_intent` 对raw±0.5当未发并退役旧intent，bad异常 | 原 R3 红（主独立也复现→True）；现仅UNSET，非法返回False，job/crawl字段不变；绿。 |
| S5 | 预热 probe `find_remote_work_for_url` 把非法SUBMIT_INTENT漏报unfinished，真实dispatch再次adapter.submit | 原 raw±.5漏报、bad异常，真实边界submit_calls=1；现non-UNSET（含invalid）unfinished+哨兵2，真实dispatch=0新提交；绿。 |
| S6 | `customer_prewarm_lifecycle._job_is_dead` 把非法POST判死/可替换 | 状态×identity×raw矩阵原红→现invalid一律False，canonical正例保留；绿。 |
| S7 | `submit_reconcile_policy.submit_absence_ready` 把映射哨兵2当durable POST | 原True/坏文本异常→现严格确认False；绿。 |
| S8 | `dashboard_manual_ops._resume_replaced_rebuild` 对替换任务非法POST调用mark_submit_unknown伪造unknown | 原红→现INVALID_REMOTE_STATE拒绝，0 claim/submit，job raw不变；绿。 |
| S9 | `_harvest_batch` 对已SUBMITTED后腐坏POST先写crawl SUCCESS，再抛 RemoteIntentConflict，run_harvest_only/drain直接FAILED、合法peer未完成；tick整批sweep中断 | 主审阅发现后追加真实红：坏crawl SUCCESS、outcome FAILED、合法peer SUBMITTED/PENDING；修复在crawl_results前strict预校验→harvest_conflicts/record_harvest诊断+continue、不写成功；非post冲突（identity mismatch）保持原FAILED；harvest_only/drain/tick 9条绿、相邻152 passed。 |
| S10（独立审计 Important-1） | F4×F3：经生产逻辑 alias 的绝对路径 writer 被按解析物理根误判其他仓库，默认precheck ok=True | 独立冻结 `70ef…` 真实probe+30审计1 failed；主新增回归2 failed；B修为realpath+逻辑/物理根并修sibling；新冻结`344c…`原30审计全绿、alias7绿、原报告补审关闭。 |

另：`customer_prewarm_batch`、跨日reconcile、`recovery/{harvest,no_result,priority,wait_export}` 等同一 `int/post_attempted` 宽松模式的调用点统一 strict 化并纳入相邻回归（未分别单列缺陷数）；`_submit` 计数键 setdefault只解决测试/小调用方在已持久claim后的 KeyError，不改变生产决策。未发现剩余 TODO 或未处理确认项。

## 六、13 个问题逐项答复

1. **四个问题是否全部真实复现？是。** F1 raw±0.5真实进入提交边界、bad异常；F2实际备份/演练产物命中无害测试标记；F3默认precheck漏检根junction换目标并可达reset；F4混合命令两种顺序均漏检。均有原代码红日志（非环境错误）。
2. **四个共同根因是否全部解决？是。** 读取层与写入口统一原始类型/状态/身份/条件更新；历史敏感集合全阶段写前排除；逻辑根全链路身份重解析；片段级入口/参数/路径归属。原反例均转绿并保留正常正例。
3. **同源排查又发现多少个问题？** 有独立复现确认的不同缺陷行为 10 项（上表S1–S10，其中S10为独立审计发现的 Important，导致一次重冻结）；另完成若干同模式关联点的防御性 strict 化，未另计。
4. **新发现是否本轮全部处理？是。** S1–S10均修复，针对性红→绿、相邻/全量及审计补审通过；无未决 TODO。
5. **R2十项及R3六项是否完整保留？是。** R2/R3原指纹先后复核；原回滚文件220条保护、R3既有23条 smoke及新增均并入最终225/全量；业务/历史回归见第七节，最终全量通过；没有用旧代码或覆盖旧报告“过关”。
6. **异常POST是否仍可能触发自动重发？否（覆盖范围内未发现）。** 对确认的非法/不确定/已绑定/非法COMPLETED/MANUAL/预热/redispatch/rebuild/recovery/harvest入口，raw非法与哨兵2均阻断；0正常一次，1零次；不是仅修展示。对不由本工具/B看护的外部任意篡改不宣称数学上不可绕过。
7. **敏感测试标记是否进入任何实际产物？否（唯一无害标记全扫0命中）。** `F2_SENSITIVE_OUTPUT_HITS=0`；仅测试输入fixture内含标记，实际backup/work_dir/output全扫未见；普通中文与staged-added正例保留。无来源的纯内容相似度推断能力边界保留。
8. **默认预检及执行前能否识别Junction漂移？能（本工具逻辑）。** 省略/显式 `--prod-root`、root/上层/runtime/date/DB、同路径对象替换/失效/缺字段均拒绝；首轮precheck后/final precheck后/reset后变化分别阻断reset或restart，初始拒绝零reset/任务/DB写；reset后漂移不restart并报INCOMPLETE。最终检查至实际OS调用的极窄无共同锁TOCTOU属已知残余。
9. **复合命令是否仍存在写进程漏检？覆盖的语法范围内否。** 原A/B混合、包装、模块、引号/空格、管道/换行/顺序/缩写/前缀及逻辑alias绝对路径均阻断；纯读/明确外仓/外仓sibling正常放行。独立审计发现的逻辑alias Important已在旧报告保留并另附补审关闭；未自造完整shell解释器，non-canonical cmd caret/EncodedCommand等未证实边界列残余，不计通过保证。
10. **全量回归、JS、10K和恢复模拟是否通过？** 是。最终冻结候选唯一一次干净全量 exit0：6119 passed, 10 skipped, 1 xfailed, 0 failed, 2 warnings in 2120.52s（35:20；collect-only 6130=6119+10+1；较历史5899多220条新增回归）；JS `329 ok`断言、`ALL PASS`、exit0；10K普通/重启模拟 均通过：两模式 complete=true/FINALIZED/COMPLETE/errors=[]；到达/冻结/发布各10000；DETAIL/MODEL成功各9967、失败0；任务385、重复提交/POST 0、harvest重复证据0、丢失/额外/意外重复0、合法重复34、两模式身份multiset SHA-256一致、SQLite integrity ok；重启恢复1条耐久CLAIM并重放1次DETAIL，生成Excel均可读回。
11. **是否存在性能退化？** 未发现稳定、实质退化。标准状态/投影微基准两轮、正反向共60样本/代码：状态构建中位 baseline→candidate 213.601→201.226 ms（-5.79%），预构建投影46.593→42.636 ms（-8.49%）。回滚预检/敏感历史扫描：预检中位baseline→candidate 741.169→624.973 ms（-15.68%），敏感历史扫描105.078→93.776 ms（-10.76%），30样本/代码。均为同机同输入离线微基准，不是生产SLO或真实端到端压测；有正常顺序/负载噪声。
12. **独立审计是否发现剩余重要问题？初始 Important-1，整改并补审后无。** 原报告 `INDEPENDENT_R4_AUDIT.md` 对冻结`70ef…`：Critical0/Important1/Minor0，F1/F2/F3及原F4反例通过但alias漏检；主新增回归+B修复后重冻结`344c…`，补审 `INDEPENDENT_R4_AUDIT_RECHECK.md`：原30条反例30 passed、alias7 passed，Important-1 closed，无新增Critical/Important/Minor。历史报告不改，补审单列。
13. **是否具备进入发布评审条件？是。** 仅在上述真实测试/审计/最终指纹均通过、剩余重要=0、候选冻结且报告自引用排除规则成立后给 `READY_FOR_RELEASE_REVIEW=YES`；立即停在本地候选，不发布。

## 七、R2 十项与 R3 六项回归保护

- R2 映射（逐项按R2验收报告口径）：B1冻结范围/job86=17行与归因、B2 job88合规关闭与非法状态拦、B3 `_backlog`/drain重试、B4客户缺席effective required、B5 latest-tick动态键隔离；S1任务白名单/完整身份、S2二次verify/reset前全量重检、S3日期/family/lock、S4 writer识别、S5敏感保护。这些合同及后续新增扩展测试均在最终全量中通过；R3/R4没有删除、跳过或放宽原断言。
- R3 六项：运行目录身份绑定、完整Task XML动作验证、Git -z/Unicode历史敏感、合法重复业务行按snapshot+row_ordinal计数、非法POST证据正式收口阻断、复合写者识别。全部保留并在最终全量通过；原R3 5899仅历史参照，未用来冒充R4。
- 历史业务：`job86`仍 MANUAL_REQUIRED 范围17行/1 job，`job88`合规全成功关闭，12-17/12-21隔离历史回放原断言（pending/缺价/manual口径）保持在套件内通过；R4未改写历史库或制造新业务数据。
- 独立审计在冻结快照抽查F1回归99、主独立45、回滚保护62全过；最终再以主全量绑定最终候选。

## 八、最终验证矩阵（主智能体实跑）

- **冻结**：最终输入指纹`344c92c79214d4fbe006551f86f851f34b570b4f130224ff61c09d0bf34b63e6`，35 files；`R4_REAUDIT_FROZEN_INPUT.json`与最终候选一致（报告自引用除外）。独立审计对同一新快照35/35复核一致：`independent-audit\logs\recheck-snapshot-verify.log`、`INDEPENDENT_R4_AUDIT_RECHECK.md`。
- **受影响专项及集成**：最终回滚文件 `tests/test_release_rollback.py` **225 passed**（R2/R3既有与新增74条，无skip/xfail）；F1专项 **99 passed**；主独立F1 **17 passed**；主独立回滚 **30 passed**（含审计新增alias-writer 2参数）；均在同一最终代码/最终冻结边界验证，并并入最终全量。最终冻结候选唯一一次干净全量（cwd=候选；`E:\Python314\python.exe -B -X utf8 -m pytest tests -q -p no:cacheprovider --timeout=600 --basetemp=<证据>\bt-full-r4-final`；TEMP/TMP/TMPDIR/XDG_CACHE均E盘，PATH前置pwsh7）：**6119 passed, 10 skipped, 1 xfailed, 0 failed, 2 warnings in 2120.52s (35:20)，exit0**；`FULL_REGRESSION_R4_FINAL.log/.exit.txt/.meta.json`，runner墙钟2125.259s。collect-only 6130=6119+10+1。较R3历史5899多220条＝F1新增99＋主独立F1 17＋主独立回滚30＋B新增74；全量仍为历史10 skipped/1 xfailed，无新增skip/xfail。全量前约20.5分钟与10K模拟并行有CPU竞争，故墙钟35:20长于历史28:59；绝对时长不用于性能结论。
- **文档契约**：`tests/test_context_documents.py` 5 passed（最终报告落盘后重跑）；TESTING 250行预算保持，runbook三份同步。
- **Dashboard JS**：Node v22.20.0；`tests\js\run_dashboard_js_tests.js`；exit0，`DASHBOARD_JS_R4.log` 330行=329条`ok -`断言+`ALL PASS`，无失败/skip。证据`DASHBOARD_JS_RESULT.json`。
- **数据完整性**：全量中SQLite/WAL/锁/失败注入矩阵；回滚全部临时仓库的真实产物全扫；10K两模式DB `PRAGMA integrity_check`、身份multiset、重复POST/丢失/额外行核对。冻结全量6119 passed覆盖SQLite/WAL/锁、任务XML、迁移、恢复和故障注入；本轮回滚225 passed中隔离备份/演练实际产物唯一标记0命中；10K两模式integrity_check='ok'、合法重复34保留、两模式identity multiset SHA-256一致、duplicate_post/submit=0、lost/extra/unexpected=0，两个生成Excel均openpyxl只读回读成功。
- **10K容量与中断恢复**：`tools.capacity_lab.incremental_day --rows 10000 --mode both --keep-temp --out <R4证据>\capacity-10k`。两模式complete=true/FINALIZED/COMPLETE/errors=[]；到达/冻结/发布各10000；DETAIL/MODEL成功各9967、失败0；distinct crawl identity 9966；任务385；duplicate post/submit=0；harvest重复证据0；lost/extra/unexpected=0；合法重复34；两模式identity multiset SHA-256同为`20cd1164c4b5b659a73e9ac9be3b36359fa1b7cadc9685407957dfacbd4f40ce`；SQLite integrity_check='ok'。普通日real633.204s/CPU630.688s/peakRSS401092608B/DB56262656B，DETAIL boundary680/retry0；重启real594.296s/CPU593.203s/peakRSS621568000B/DB56258560B，DETAIL boundary681/retry1，模拟12:04已到5380行时hard-kill，重启恢复1条耐久STAGE CLAIM、外部世界保持385任务且duplicate attempts0。生成Excel只读回读：两模式均sheets=`summary`(2行×13列)、`record_results`(10001行×53列)，各2,779,579 bytes。证据`CAPACITY_RESULT.json`、`EXCEL_READBACK_RESULT.json`、`capacity-10k/`、`CAPACITY_10K_R4.log`。
- **性能**：同输入R3基线vs R4候选（归档私有库SHA-256 `9c9fc1ec...`，前后不变且无sidecar）：两轮共60样本/代码（10+20迭代，正反顺序），基线→候选状态构建中位213.601→201.226ms（-5.79%），预构建投影46.593→42.636ms（-8.49%）；单轮前向曾+5.86%、反向第二轮-14.62%，顺序/负载差异大，无稳定实质退化。回滚小型隔离fixture（30样本/代码）：预检741.169→624.973ms（-15.68%）、敏感历史扫描105.078→93.776ms（-10.76%）；只反映本机离线微基准，不是生产SLO。证据`bench-r4-candidate*.json`、`bench-r3-baseline*.json`、`PERFORMANCE_RESULT*.json`、`ROLLBACK_OVERHEAD_RESULT.json`；同输入私有DB hash前后均`9C9FC1EC...`且无sidecar。

## 九、独立审计范围、发现、关闭与残余

- 独立审计者未参与实现，在冻结`70ef…`上先设计再执行30条独立反例（F1 16/F2 2/F3 3/F4 9；F1真实Store+`_submit`，F2真实backup/rehearsal，F3临时junction/git，F4仅合成字符串），并抽查F1 99、主独立45、回滚62；结果原报告：29 passed/1 failed=Important-1 alias writer。它先于阅读修复说明完成设计，未访问生产/网络，未改候选。
- 主智能体新增独立alias回归在原冻结脚本上`2 failed`（`RED-main-alias-writer-frozen-v2.log`，首版alias命名与resolved路径文本前缀相同而假阴性PASS的试验日志保留未删；v2非前缀alias为权威RED）。B修复后`225 passed`全回滚、主独立30 passed；重冻结`344c…`，独立补审30/30、alias7/7、空格/大写/forward/mixed大小写与外仓/sibling/只读对照通过；无新增阻断。
- 残余非阻断（延续R2/R3旧Minor 3，不新增为确认问题）：①最终绑定复核到真实reset/restart OS调用的极短无共同锁TOCTOU，仍须发布维护窗授权停写，工具无reset前停任务路径；②完全无Git历史/索引/当前敏感哈希/谱系证据的纯内容相似度推断不在F2保证；③F4有界lexer而非完整shell解释器，极少数非典型cmd caret/编码包装/缩写只读可能保守误判或未证实（不作为保证覆盖）。另审计记录F1非法SUBMIT_INTENT未新增行级error_text（原始值/状态和Dashboard `post_attempted_evidence_valid=false`保留），F4其他junction形态已由realpath边界覆盖；这些不构成已复现阻断。
- 本轮没有遗留Critical/Important；`REMAINING_MINOR=3`沿用旧项。最终建议仅进入发布评审：仍需另行授权、维护窗、真实备份与生产预检；不得把离线10K/微基准当真实生产压测。

## 十、最终差异、指纹、清单与证据索引

- 最终候选指纹（算法=SHA-256 over按path排序的`path\0sha256(file bytes)`以LF连接，无尾换行，UTF-8）：`344c92c79214d4fbe006551f86f851f34b570b4f130224ff61c09d0bf34b63e6`；`R4_CANDIDATE_MANIFEST.json` 35项=18个相对R3修改+3个新增测试+原R3/R2/ERRATA等不变项；无删除/重命名；自引用R4报告不在清单，报告哈希另记`R4_FINAL_VERIFICATION.json`。最终复算脚本`verify_r4_final.py`与结果`R4_FINAL_VERIFICATION.json`、`R4_FINAL_REPORT_SHA256.txt`；`git diff --check`干净，变更Python AST解析通过。
- `R4_DELTA_FROM_R3.patch` + `R4_DELTA_FILES.json`：R3工作树→最终候选21个变化文件（18修改含文档+3新增测试），0删除/0重命名；另保留 `INPUT_R3_ACCEPTANCE_REPORT.md`、`R4_BASELINE_FILES/`、`R4_BASELINE_MANIFEST.json`、`R4_BASELINE_TRACKED.patch`。旧R3证据未覆盖。
- 关键证据：`R4_BASELINE_SUMMARY.json`；`SUBAGENT_A_REPORT.md`/`SUBAGENT_B_REPORT.md`；`RED-f1-final-tests-on-r3-baseline-replay.log`（A 72f/27p）、`A\RED-f1-harvest-isolation-prefix.log`（6f）、`B\RED_r4_newtests_r3code_clean.log`（52f/17p）、`B\RED_f4_alias_newtests.log`（5f）、`RED-main-f1-baseline-v4.log`（12f/5p）、`RED-main-rollback-baseline.log`（21f/7p）、`RED-main-alias-writer-frozen-v2.log`（2f）；绿日志`A\GREEN-f1-regression.log`（99p）、`A\GREEN-existing-harvest-isolation-adjacent.log`（152p）、`B\GREEN_r4_newtests_final.log`（69p）、`B\GREEN_f4_alias_newtests_final.log`（5p）、`B\GREEN_independent_final_v3.log`（30p）、`B\FULL_release_rollback_green3_aliasfix_final.log`（225p）、`GREEN-r4-integrated-r4-selection.log`（213p，修复前过程）、`collect-only-r4-final.log`（6130 collected）；`FULL_REGRESSION_R4_FINAL.log/.exit.txt/.meta.json`；`DASHBOARD_JS_R4.log`；`CAPACITY_10K_R4.log`及`capacity-10k/`；`PERFORMANCE_RESULT_COMBINED.json`、`ROLLBACK_OVERHEAD_RESULT.json`；`INDEPENDENT_R4_AUDIT.md`（原冻结`70ef…`保留）、`INDEPENDENT_R4_AUDIT_RECHECK.md`（新冻结`344c…`关闭Important）、`independent-audit\logs\`；`R4_CANDIDATE_MANIFEST.json`、`R4_FINAL_VERIFICATION.json`。
- 证据目录与候选报告相互绑定：最终报告自身哈希见 `R4_FINAL_VERIFICATION.json`/`R4_FINAL_REPORT_SHA256.txt`；除该自引用报告外清单包含所有候选改动与原有未跟踪审计/ERRATA文件。所有旧验收报告保留原样。

## 十一、发布建议与停止点

本地候选修复、集成、独立双轴审计及整改、最终全量/JS/容量/恢复/性能及指纹验收完成，剩余Critical=0、Important=0，具备进入发布评审条件。**未上线，已停止在本地候选验收阶段。** 上线仍需独立发布授权、维护窗、真实备份及生产预检；不得把本报告当作生产已修复、真实10K压测、生产回滚或恶意root/内核防篡改证明。
