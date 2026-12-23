# CNNC Phase 1 R5 回滚工具专项整改验收报告（2026-12-22）

> **已被后续复审取代（2026-12-23）：** 本文件保留为 d83a 候选的历史冻结结论。其后单智能体复审确认 G1 补丁旧侧删除行、G2 reset 结果不明未持久化、G3 日期子目录共享状态库写者漏检共 3 项，不能作为最终发布依据；整改与最终证据见 `CNNC_PHASE1_R5_FOLLOWUP_ACCEPTANCE_20261223.md`。

**结论：四项原始问题 G1–G4 全部关闭，同源及独立审计发现全部整改关闭；当前冻结候选通过专项、回滚/历史保护回归和主流程全量 Python 回归，无剩余 Critical/Important，可进入发布评审（`READY_FOR_RELEASE_REVIEW=YES`）。** 本轮只做本地离线验收，未提交、未推送、未合并、未部署，未改生产代码/数据/任务，未执行真实业务写入、真实生产备份或真实回滚。所有重置仅发生在自建 E 盘隔离临时 Git 仓库；所有模拟命令只是进程字符串。

- 候选目录：`E:\_zcode_tmp\cnnc-phase1-v41-20261221`，固定 HEAD：`2eace6c55afb6e8943f065a0f2c4273c73169e74`。
- R5 证据目录：`E:\_zcode_tmp\cnnc-phase1-r5-20261222-211236-evidence`。
- 唯一核心脚本修改：`scripts/manage_release_rollback.py`；新增专项测试 `tests/test_r5_rollback_g1_g2.py`、`tests/test_r5_precheck_g3_g4.py`、`tests/test_r5_same_origin_controls.py`；同步 `docs/runbooks/RELEASE_ROLLBACK.md`（§11）、`TESTING.md`（R5 行）；新增本报告。无其他范围外改动。
- 独立参与：主智能体 + G1/G2 红测设计 A + G3/G4 红测设计 B + Spec 审计者 + Standards 审计者，共 5 个智能体；审计者未参与实现，先设计反例后读实现，并复用做整改后增量复审。

## 一、R4 基线、范围与指纹

1. **R4 基线实核通过**：固定 HEAD 未变；`git --no-optional-locks status --porcelain=v1 -z --untracked-files=all` 得到 36 条（R4 清单 35 条 + 被自引用排除的 R4 报告），逐条 path/status/orig_path/exists/bytes/SHA256 与 R4 清单一致，重算指纹 `344c92c79214d4fbe006551f86f851f34b570b4f130224ff61c09d0bf34b63e6`；R4 报告 SHA256 `d5827f0548167a67a373b1650ad4de94eb83f622c50010519958ca658b9f4e66`，R4 清单 SHA256 `f4ca55c0caa13612510f3272a52dec0fe4a9defc0554c298ed293c267e9e874b`。未从裸 HEAD 重建，保留全部 R2/R3/R4 未提交成果；仅在 E 盘证据目录保存 35 个文件的改前只读快照。证据：`R5_R4_BASELINE_VERIFY.json`、`R5_R4_BASELINE_VERIFY.log`、`R5_R4_BASELINE_VERIFY.exit.txt`。
2. **R2/R3 历史保护实核**：R2 从 `R2_BASELINE_FILES` + 历史清单重算 `73eb6b8e0585fcc551861074d9b6b5905a0ce2547e0a9fd30ad77a9f583d86ce`；R3 从 R4 证据保存的 21 文件基线镜像 + 历史清单重算 `ba9f7484fe30a13759a03b8a8f7c8b1a1382d0b36dd9cb4f605ce6fe617f1fa2`；R3 报告 SHA256 `e6bd045e1dc0ee31777388c07f1c31979dcba3f18c56290f51f98fa2e313cbe6` 保持一致；R2 基线 19 文件重算通过。未覆盖旧版本或修改历史证据。
3. **候选无生产联接/共享硬链接**：候选 35→39 条范围文件与生产根/runtime/data 的 Windows 对象身份无重叠；候选树扫描无 symlink/junction 重解析点、无硬链接；所有临时仓库/数据库/证据位于 E 盘。R5 证据不是生产数据拷贝。
4. **R4→R5 范围**：R4 清单 35 文件 + R4 报告 = 36 个基线文件；R5 最终新增 3 个专项测试、修改 3 个既有文件（脚本、回滚手册、TESTING），共 39 个纳入清单的文件，R4 报告原样纳入；仅排除自引用 R5 报告（其 SHA256 记在 `R5_FINAL_VERIFICATION.json`）。R2/R3/R4 报告及所有 R4 保护文件逐字节不变，`out_of_scope_changed_files=[]`。最终清单与指纹见第六节。

## 二、三份共同机制检查清单（执行版）

- **清单 A（敏感来源→历史/当前→所有输出）**：名称规则（含 Windows 大小写/斜杠/尾点空格/ADS）、全工作树敏感名文件（含 `.gitignore` 忽略、root/data/config 之外，防 reparse、不跟随、失败关闭）、历史 `log R/C`、当前 status/index/worktree 的 R/C（显式 `git diff --find-renames/copies=40% --find-copies-harder`，不假定 status 给 C）、HEAD/索引/工作树 blob 哈希、既有来源内容哈希，统一固定点闭包；写入前决定排除，供 backup 的 patch/modified copies/config/失败残留及 rehearsal 的两棵 archive/overlay/evidence/tmp 共用；普通文件、普通中文、普通改名、staged-added 保留；普通 staged rename 补丁含两端、overlay 删旧源。证据：主脚本 `_r4_sensitive_output_policy` 等及 R5 G1 红绿测试、独立审计 SE-1/SE-2、SPEC-R5-G1-01。
- **清单 B（备份身份→预检→reset→后置→重启→成功）**：备份捕获逻辑/物理 prod/runtime/date/DB 路径与对象身份；执行前全量预检、二次 verify、最终 precheck、boundary 复核；唯一 `git reset --keep`；reset 后统一后置（移出可选重启分支），先核对对象身份，再只在已确认安全时读物理/逻辑 Git HEAD，并核验目标 SHA、DB family、本地修改保留；健康/重启成功后再次复核；reset 超时/异常/重启调用异常均结构化，保留已执行事实、`ok=false`、`ROLLBACK_INCOMPLETE`、CLI 非零、写持久记录，不二次 reset/不恢复 DB/不继续不安全重启。证据：`execute_rollback`、`_verify_post_reset_state`、`_restart_task_and_probe` 及 G2 红绿矩阵、SPEC-G2、R5-RC-F1 复审。
- **清单 C（采集→片段→参数语义→写目标→身份→汇总→全门禁）**：每片段独立解析入口；只读子命令/预览/`--plan-only`/help 精确语义；全部受控写入口及其实际写目标参数（`--runtime-root`、`--output`/`--output-path`/`--output-dir`/`--output-xlsx`/`--work-dir`/`--json-output`、wrapper `-RuntimeRoot/-RepoRoot` 等）；`--opt VALUE/=VALUE`、按子解析器消歧的唯一缩写、重复参数 last-wins；`-m MODULE`/`-mMODULE`；PowerShell/cmd 递归解包；PowerShell `-EncodedCommand/-e/-ec` 及唯一前缀 UTF-16LE 解码、坏编码不透明阻断、与同片段 `-Command` 并存时两者都分析；相对/未知 cwd/环境变量/UNC 保守阻断；目标路径经规范化、大小写/junction/realpath、逻辑/物理对象身份与组件边界比较；只读片段/注释/只读输入/仅提到写脚本名的 `git show`/`Get-Content` 不污染；`git` 只读子命令白名单排除 `-c/--config-env/--exec-path` 风险；脚本入口或任一写目标落生产即阻断；`_process_references_prod` 仅展示，不参与归属；预检/最终复查/快照共用同一判定。证据：G3/G4 全部红绿矩阵、同源控制及独立审计各轮发现。

## 三、四个原始问题：红→绿与正常对照

| ID | R4 原始复现 | 统一修复与最终实际结果 | 直接证据 |
|---|---|---|---|
| G1/P1 | 历史敏感文件再改普通名并编辑暂存；演练 candidate-tree / 备份 patch+modified 副本命中无害标记 | 单次统一敏感策略求固定点闭包，所有输出写前使用同一排除集合与敏感哈希；最终演练全 work_dir 与备份全目录唯一标记命中 **0**，普通文件/中文/普通改名/staged-added 保留并可还原 | `A/R5_A_G1_G2_RED_FULL.log`（R4 红 32 failed/9 passed 中 G1 部分含原 A/B）、`final_validation/R5_SPECIALIZED_FINAL.log` 169 passed、`G1_SENSITIVE_OUTPUT_HITS=0` |
| G2/P2 | reset 后 alias 由 A 切 B、省略重启仍 `ok=True/ROLLED_BACK` | 后置验证统一用于所有路径，逻辑/物理绑定、对象身份、双 HEAD、目标 SHA、DB、本地修改，任一失败 `executed=True/ok=False/ROLLBACK_INCOMPLETE`，CLI 非零，单次 reset、无恢复 DB/无任务重启；默认不重启正常联接仍成功 | `final_validation/R5_SPECIALIZED_FINAL.log`、独立 SPEC-G2 与 R5-RC-F1 复审证据、`G2_NO_RESTART_DRIFT_VERDICT=ROLLBACK_INCOMPLETE` |
| G3/P2 | 外仓脚本 `--runtime-root` 指生产物理 runtime 会阻断、指同对象 Junction 漏检 | 逐调用绑定脚本归属、实际写目标与逻辑/物理/联接/对象身份；D/J 均阻断，外仓目标正常放行；同时覆盖显式 output 参数、编码/包装/别名/缩写与其它受控入口 | `B/R5_G3_G4_RED.log`（R4 红 58 failed/52 passed）、`final_validation/R5_SPECIALIZED_FINAL.log` 169 passed、Standards 35/35 最终反例、`G3_ALIAS_RUNTIME_WRITER_BLOCKED=YES` |
| G4/P3 | 生产只读 `status` 片段与外仓独立 `tick` 用 `;` 两序被误拦 | 删除整句路径兜底；每个片段独立汇总，纯只读/外仓写任意顺序与三片段组合放行，任一片段真实写生产即阻断；注释/输入/只读命令名不污染 | 同上 B 红绿及 `R5_SPECIALIZED_FINAL.log`、Standards/Spec 最终复跑、`G4_READONLY_EXTERNAL_BOTH_ORDERS_ALLOWED=YES` |

原始失败均为真实断言/产物命中，不是环境错误；最终同一断言均转绿且正常对照保留。

## 四、同源缺陷与独立审计发现（全部关闭）

本轮确认并修复 **15 项非原始问题/后续审计发现**（含 R5 整改过程自身回归），`ORIGINAL_ISSUES_CONFIRMED=4`、`ORIGINAL_ISSUES_FIXED=4`、`RELATED_ISSUES_FOUND=15`、`RELATED_ISSUES_FIXED=15`、`RELATED_ISSUES_REMAINING=0`。逐项：

| # | 发现（来源/等级） | 实际证据与修复 |
|---|---|---|
| 1 | 普通 staged rename 的备份 patch 只加新路径不删旧源、overlay 留旧文件（A 正常对照暴露，相关功能） | R4 红日志 `RED-ordinary-staged-rename.log`；补丁 pathspec 同时含旧/新端点（仅两端均非敏感），overlay 对 rename 删旧路径；`test_r5_related_ordinary_staged_rename_is_reversible_and_overlay_consistent` 绿 |
| 2 | 仅解析 `--runtime-root`，其它显式写目标参数（approve/reject `--output-dir`、incremental `--output`/`--output-path`、wrapper `-RuntimeRoot/-RepoRoot` 等）未绑定（主/静态确认） | `RED-same-origin.log` 7 failed；统一写目标表与目标根判定；`test_r5_related_external_approve_output_dir_alias_to_runtime_blocks`、wrapper/incremental 参数化及 Spec/Standards 复审绿 |
| 3 | `customer_prewarm_scan --dry-run --cache-path <生产>` 是只读输入却误阻断外仓写（G4 同根） | `RED-same-origin.log`；按真实语义仅忽略 dry-run cache 输入；`test_r5_related_scan_dry_run_prod_cache_input_does_not_taint_external_write` 绿 |
| 4 | `git status -z` 截断 R/C 记录缺 orig_path 被静默接受（解析 fail-open） | `RED-same-origin.log`；`_parse_status_z` 缺失/空 orig_path 抛 `RollbackError`；`test_r5_related_truncated_status_rename_record_fails_closed_before_backup` 绿 |
| 5 | cmd/PowerShell 外层引号 payload 被当相对脚本 token，误拦合法外仓包装（B 发现） | B 复审 3 failed→绿；`_r4_writer_details` 先解包再判断入口；`allow_cmd_c_W_external`/`allow_cmd_k_P_W`/注释用例通过 |
| 6 | **R5-STD-F1 Important**：`--out/--outp` 等真实 argparse 唯一缩写被跨子命令并集当歧义忽略，写生产漏检且可 reset（Standards 独立发现） | 按 `incremental_price_audit` 实际子解析器选项：finalize/closeout/force-finalize `--output`、export-review `--output-path`；Standards 101 项缩写矩阵与 API/CLI 拒绝均通过 |
| 7 | 集成全量回归发现 `tick -H "Authorization"` 被新增 help casefold 误当 `-h`，写者漏报（主流程，R5 回归） | `ROLLBACK_FULL_PREAUDIT.log` 1 failed/254 passed 定位；help 改大小写敏感；原 `test_backup_process_snapshot_omits_credential_bearing_command_lines` 与新增 `tick -H` 测试绿，最终回滚 255 passed |
| 8 | O-1 既有 `python -mMODULE` 紧连模块入口漏检（Standards 审计既有同源） | 识别 `-mMODULE` 并保留 `-m MODULE`；相对/未知 cwd 阻断，`-mjson.tool --help` 对照放行 |
| 9 | **SPEC-R5-G1-01 Important**：root/data/config 之外被 ignored 的敏感名（如 runtime/refresh_token_notes.txt）未入来源哈希，复制到普通名进入真实备份/演练 | 全工作树安全遍历敏感名普通文件（不跟随 reparse、失败关闭、只取哈希）；原 12 审计用例复跑 12 passed；新增 backup/rehearsal 永久回归绿 |
| 10 | **SPEC-R5-G2-01 Important**：reset 后重启子进程 `TimeoutExpired`/异常逃逸，CLI `ERROR`、无 executed/持久记录 | `_restart_task_and_probe` 与 execute 捕获，记录 `error_type/error/restarted=false`，`DASHBOARD_RESTART_FAILED`，仍 `ok=false`/`ROLLBACK_INCOMPLETE`/写 `ROLLBACK_EXECUTED.json`；新增 CLI 超时回归及 Spec 审计用例绿 |
| 11 | **SPEC-R5-G3-01 Important**：PowerShell `-EncodedCommand` 包装写者完全漏检，预检 PASS 且隔离 reset 成功 | UTF-16LE base64 解码递归分析，非法编码不透明阻断；全拼/`-enc`/`-e`/`-ec` 均阻断，只读/外仓 encoded 对照放行；原 12 审计复跑及最终定向绿 |
| 12 | **SPEC-R5-G4-01 Minor**：`git show HEAD:...incremental_price_audit.py`、`Get-Content ...script` 只读命令被误判 writer | 入口位置约束 + 明确只读首命令白名单；原 12 审计复跑绿 |
| 13 | **RECHECK-G3-01 Important**：`-ec` 是 PowerShell 有效 EncodedCommand 别名却漏检（Spec 增量复审） | 显式 `-e/-ec` 别名 + 前缀处理；最终审计 `-ec` writer 命中、precheck false、execute `REFUSED/executed=false`、HEAD 不变 |
| 14 | **RECHECK-G4-01 Minor**：新只读首命令跳过使 `Where-Object { python writer ... }` 脚本块嵌套写者漏检（Spec 复审，整改引入） | 从白名单移除可执行脚本块/表达式 cmdlet；git 只读限明确子命令且拒绝 `-c/--config-env/--exec-path`；Where-Object 现阻断，git show/Get-Content/--no-pager/log 只读仍放行 |
| 15 | **R5-RC-F1 Important**：`-Command "<writer> #" -EncodedCommand <benign>` 因 encoded 分支先 continue 漏检（Standards 复审，整改引入） | 不因 encoded 忽略 `-Command`；两分支均解析取并集（任一写者阻断，双只读放行）；API `REFUSED/executed=false`、CLI 2、HEAD/任务无副作用；永久组合回归绿 |

**历史三 Minor 逐项处置（非新增阻断）**：
1. reset/任务边界到真实 OS 调用之间仍无共同写锁的极短 TOCTOU 窗口：**本轮复验仍为运维边界**，文档与报告继续声明；要求维护窗授权停写，不宣称消除，未作为代码回归。
2. 凭据源消失且无任何保留源、历史/索引/工作树/哈希线索的纯内容相似度不可保证识别：**仍为能力边界**；本轮全工作树敏感名、当前/历史 R/C、blob/哈希证据闭包已覆盖有证据场景，不声称任意改写均可识别。
3. 极短只读/包装边界可能保守误判写者（只多拒绝）：**仍存在且本轮继续收敛**；已精确 help/仅提到脚本的 git show/Get-Content/Where-Object 修复；收窄白名单后 `Write-Output/Format-Table/Compare-Object` 仅回显脚本路径、`git -c ...` 等仍可能保守误拦，作为非阻断可用性观察保留；未见其造成写者漏报。另保留有界词法解析（非完整 shell、深度有限）、Git alias/间接编码与无共同锁竞态等残余边界。
因此 `REMAINING_MINOR=3`（沿用历史三类非阻断边界，含本轮观察更新），`REMAINING_CRITICAL=0`、`REMAINING_IMPORTANT=0`。

## 五、验证实跑、独立审计与证据

- **R4 红测证据**：A 在不可变 R4 快照（脚本 SHA256 `43f4da1c…858447a`，6111 行）运行 41 tests → **32 failed / 9 passed**（原始 G1-A/B、G2 API/CLI、no-restart 矩阵、G1 extra/failure residue 等），日志 `A/R5_A_G1_G2_RED_FULL.log`；B 在 R4 模块导入进程运行 110 tests → **58 failed / 52 passed**，日志 `B/R5_G3_G4_RED.log`（最终 UTF-8）与 `R5_G3_G4_RED_SUMMARY.json`；主同源最初 7 项加普通 rename 单独红，`same-origin/RED-*.log`；整改后新回归在首轮冻结上 8 failed，`audit-remediation/RED-audit-remediation.log`；RC-F1/-ec/Where-Object 阶段红日志 `RED-rc-f1.log`、`RED-spec-recheck2.log`。均为真实隔离断言失败，无环境错误/skip/xfail。
- **最终专项绿测（主流程统一）**：`tests/test_release_rollback.py` + `tests/test_r4_main_rollback_independent.py` → **255 passed in 833.02s (13:53)**（`final_validation/ROLLBACK_FULL_FINAL.log`，exit 0；旧 R2/R3/R4 保护全部含在其中）；三个 R5 专项测试 → **169 passed in 606.76s (10:06)**（`final_validation/R5_SPECIALIZED_FINAL.log`，exit 0；其中同源控制文件 18 passed）；`tests/test_context_documents.py` → **5 passed**（exit 0）。独立审计者复跑其原 12 用例 **12 passed**、最终定向 **3 passed**、同一最终文件同源控制 **18 passed**，Standards 最终 35/35 显式反例与 101 项 parser 缩写矩阵通过。
- **独立 Spec + Standards 双轴**：首轮冻结 `18711ff5…` 两轴均不通过并给出 4 项 Spec + 1 项 Standards Important 及集成 `-H` 回归、O-1；一轮整改冻结 `7a77f4e0…` 原 F1/`-H`/O-1 关闭，但复审新确认 2 项（`-ec`、Where-Object）与 R5-RC-F1；二轮整改冻结 `d83a426b…` 最终两轴 **通过**：`INDEPENDENT_R5_SPEC_RECHECK_FINAL.md`（Spec PASS）、`INDEPENDENT_R5_STANDARDS_RECHECK_FINAL.md`（Standards PASS）。最终冻结审计前后逐文件指纹一致，无新增 Critical/Important；仅列非阻断残余观察，未被计为通过缺陷。
- **最终全量 Python 回归（主智能体统一，最终冻结版本）**：`E:\Python314\python.exe -B -m pytest tests -q -p no:cacheprovider --basetemp=...`（cwd=候选根，`PATH` 前置 `E:\_zcode_tmp\pwsh7`，TEMP/TMP/PYCACHE 全 E 盘，禁用缓存写入），结果 **6288 passed, 10 skipped, 1 xfailed, 2 warnings in 2481.83s (0:41:21)**，退出码 0；日志 `final_validation/FULL_PYTHON_FINAL.log`、退出码 `final_validation/FULL_PYTHON_FINAL.exit.txt`。该次为冻结最终版本实跑，未复用旧 R4 通过数。此前两次全量尝试为已知环境无效运行：一次工作目录不是候选根导致子进程 `ModuleNotFoundError: app`（归档 `FULL_PYTHON_INVALID_CWD_ATTEMPT.log`，正确 cwd 下受影响 auth 测试隔离运行通过）；一次 PATH 未含项目要求的 `E:\_zcode_tmp\pwsh7` 导致 7 个 PowerShell 调度用例找不到 `pwsh` 及 1 个既有 Dashboard 指纹用例受环境时序影响（归档 `FULL_PYTHON_ENV_MISSING_PWSH_ATTEMPT.log`，失败 8/6280 passed；按 TESTING.md 环境修正后相关 22 个测试隔离 22 passed，Dashboard 单测另经 10 次重复通过，最终全量已全部通过）。两次尝试均未改代码、未计入最终通过结果。Dashboard JS 与业务 10K 不重复运行（本轮未改相关业务代码，历史 R4 6119/329/两 10K 仅作历史参考，不当作 R5 实跑成绩）。
- **未执行/范围**：真实生产备份、真实回滚、真实任务启停、真实业务写入、生产 SQL、真实凭据读取、生产代码修改均为 **NO/NOT_RUN**；所有写入 E 盘。无 commit/push/PR/merge/deploy。

## 六、最终指纹与文件

- 最终冻结候选输入：`R5_FINAL_FROZEN_INPUT.json`，39 文件，fingerprint `d83a426b2ccd73b9084c5b36d3eb9a1dc64392ef4df8106c03e25a6ad220e451`；从上一审计冻结仅 4 文件变化：`scripts/manage_release_rollback.py`、`docs/runbooks/RELEASE_ROLLBACK.md`、`TESTING.md`、`tests/test_r5_same_origin_controls.py`；`R5_SECOND_RECHECK_DELTA.patch` SHA256 `be79d18bb9baf36204452445e7ea1b40f1bdeaa8a3a8de78889063483b612a1b`。审计者独立复算一致。
- 最终 R5 候选清单：`R5_CANDIDATE_MANIFEST.json` 按原算法（按相对路径排序 `path + NUL + sha256(file bytes)` 以 LF 连接后 SHA256）纳入 39 文件，仅排除本自引用报告；`R5_FINAL_VERIFICATION.json` 记录清单 SHA256、本报告 SHA256（实际值以该 JSON 为准）、HEAD/branch、`git diff --check` 0、out-of-scope 空。最终候选指纹 **`d83a426b2ccd73b9084c5b36d3eb9a1dc64392ef4df8106c03e25a6ad220e451`**；报告自引用排除不改变该指纹；`FINAL_FINGERPRINT_VERIFIED=YES`。
- 最终证据索引：`R5_EVIDENCE_INDEX.md`；同源/审计整改汇总：`R5_RELATED_ISSUES.md`；主流程红绿/修改范围/范围外一致/审计/复测日志都在 `final_validation/`、`audit-remediation/`、`audit-spec/`、`audit-standards/`、`same-origin/`、`A/`、`B/`。E 盘原始长日志均保留，不在本报告重复粘贴。

## 七、最终验收字段（与本报告、冻结输入、清单一致）

```text
AGENT_COUNT=5
INDEPENDENT_REVIEW=YES
R4_BASELINE_VERIFIED=YES
R2_R3_R4_PROTECTIONS_PRESERVED=YES

OUT_OF_SCOPE_CHANGED_FILES=0

G1_SENSITIVE_OUTPUT_HITS=0
G2_NO_RESTART_DRIFT_VERDICT=ROLLBACK_INCOMPLETE
G3_ALIAS_RUNTIME_WRITER_BLOCKED=YES
G4_READONLY_EXTERNAL_BOTH_ORDERS_ALLOWED=YES

ORIGINAL_ISSUES_CONFIRMED=4
ORIGINAL_ISSUES_FIXED=4
RELATED_ISSUES_FOUND=15
RELATED_ISSUES_FIXED=15
RELATED_ISSUES_REMAINING=0
RELATED_ISSUES_FOUND_FIXED_OPEN=15/15/0

ROLLBACK_SIDE_EFFECT_GUARDS_PASSED=YES
ROLLBACK_REGRESSION_RESULT=255 passed
FULL_REGRESSION_RESULT=6288 passed, 10 skipped, 1 xfailed, 0 failed, 2 warnings (2481.83s)

R5_FINGERPRINT=d83a426b2ccd73b9084c5b36d3eb9a1dc64392ef4df8106c03e25a6ad220e451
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
