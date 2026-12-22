# CNNC Phase 1 R5 单智能体复审追加整改验收报告（2026-12-23）

**结论：复审新增的 1 项 P1、2 项 P2 均已确认、分别建立红测并修复，最终隔离回归通过；此前 d83a 的“READY_FOR_RELEASE_REVIEW=YES”结论已被本报告取代。** 本文件记录本地修复/测试验收；随后经用户明确授权执行的生产提交、合并、备份、上线与健康核验另见最终证据目录的部署记录，本报告不自我引用合并提交 SHA。

- 候选：`E:\_zcode_tmp\cnnc-phase1-v41-20261221`；基线 HEAD `2eace6c55afb6e8943f065a0f2c4273c73169e74`。
- 被复审基线：R5 `d83a426b2ccd73b9084c5b36d3eb9a1dc64392ef4df8106c03e25a6ad220e451`；输入复审文件 `E:\CodexDownloads\CNNC_R5_single_review_d83a426b.md`，SHA-256 `985c3c38335312bc0eaa7bc001a1475deb615e60558217b359ce85fd2d1fc95f`。
- 本轮证据目录：`E:\_zcode_tmp\cnnc-phase1-r5-followup-20261223-063300-evidence`。
- 本轮生产代码唯一修改：`scripts/manage_release_rollback.py`；新增 `tests/test_r5_followup_review.py`；同步 `docs/runbooks/RELEASE_ROLLBACK.md`（§12）、`TESTING.md`（R5 复审追加行）及本报告。旧 R5 报告仅加“已被取代”提示，旧证据目录中的历史副本保留原字节；无业务模块、数据库、任务、依赖、历史证据或生产数据修改。
- 本报告结论是隔离测试与代码审查结论，不是“真实业务已完成/真实回滚成功”的声明。全部新增测试只使用 E 盘临时 Git/SQLite、无害标记、模拟进程及 Windows Junction，未执行真实业务写入或生产回滚。

## 一、三项确认与修复

| 复审项 | 确认与根因 | 修复 | 红测→绿测 |
|---|---|---|---|
| **P1 · G1 补丁删除行带出敏感内容** | 确认。`_r4_sensitive_output_policy` 仅比对候选工作树和索引，`git diff HEAD` 的旧侧 HEAD blob 未参与；被忽略的敏感同名源与普通跟踪文件 HEAD blob 同哈希时，普通路径未进入排除表，删除行可带出已知敏感字节。 | 新增 `_head_blob_hashes_by_key`，在敏感闭包每轮同时比对 HEAD blob、索引 blob、工作树当前字节和敏感源/历史 blob；命中普通路径按现有关系边传播，`git diff --binary --no-renames HEAD` 生成前整条排除端点。 | 8 个 P1 参数化反例在 d83a 全红：改写后暂存、暂存删除、高相似度改名且新侧安全、二进制补丁 × 敏感源被 ignored/未 ignored；修复后 8 个通过。普通安全控制文件补丁仍可 `git apply --binary` 克隆还原，已实测。 |
| **P2 · G2 reset 结果不明无记录** | 确认。`reset_attempted` 和结果只在 `_git` 正常返回后写；调用抛 `TimeoutExpired`（即使临时仓库已实际 reset）会进入通用异常路径，缺少 `ROLLBACK_EXECUTED.json` 与可判定的执行状态。 | reset 前写 `reset_attempted`/开始时间；单次调用捕获异常并记录类型/消息、`reset_result_received=false`，绝不重试。身份仍安全时只读复核物理/逻辑 HEAD、DB family、本地修改保留；明确 `execution_state=NOT_EXECUTED/EXECUTED/UNKNOWN` 及三态 `executed=false/true/null`，经 `ROLLBACK_INCOMPLETE` 或 `REFUSED` 持久化记录，CLI 非零。 | 3 个 G2 新反例在 d83a 全红：调用前超时（无变更）、真实 reset 返回后模拟结果丢失（HEAD 已到目标）、结果丢失且身份不可读；修复后分别确认 `NOT_EXECUTED`/`EXECUTED`/`UNKNOWN`。均只调用 reset 0 或 1 次且不重试、不重启任务、DB/本地文件保留，结果文件与内存记录一致。 |
| **P2 · G3 日期子目录共享状态库漏检写者** | 确认。`--runtime-root` 声明的独立外仓根不属生产，但其 `<root>/<business-date>` Junction 指向生产同日时，`runtime_paths` 的有效 `state.sqlite3`、日期锁等在实际生产；原判定只看声明 root，错误放行。 | 按 `runtime_paths` 同一布局，把业务日期目录、`state.sqlite3`、`incremental_price_audit.lock`、最终输出及 root 级 `detail.lock` 纳入声明 root 的派生写目标并做逻辑+物理变体归属。解析显式/默认（Asia/Shanghai）业务日期、`--state-runtime-root`、不同日期和不可解析值；dispatch 与受控 scheduled wrapper 同步处理。初始预检和 reset 前最终复查使用同一判定。 | 3 个 G3 新反例在 d83a 红：显式日期 Junction 的错误通过、默认日期的错误通过、初始预检误放行，以及最终复查未触发；修复后全部阻断。3 个不可解析 root 对照在基线已阻断（保持 3 passed）。不同日期、纯外仓、只读组合继续放行；初始/最终复查拒绝时 reset=0、任务变更=0、HEAD/DB 不变且无 `ROLLBACK_EXECUTED.json`。 |

### 实施边界与同源处理

1. **P1**：命中依据仍是敏感名称、历史/索引/工作树关系或精确 blob/内容哈希；没有引入任意内容相似度猜测。普通安全文件（含控制文件）继续进入副本与可还原补丁。完全无来源证据的任意改写仍属历史非阻断 Minor，不在本轮宣称解决。
2. **G2**：`NOT_EXECUTED` 需两处 HEAD 仍等于原部署 SHA、身份可读、DB family 与本地修改均保留；`EXECUTED` 由已收到 `rc=0` 或事后安全读回目标 HEAD 确认；其余无法读身份/读 HEAD 或状态矛盾为 `UNKNOWN`，`executed=null`，一律 `ok=false`、`ROLLBACK_INCOMPLETE`、CLI 非零。异常结果即使事后确认已执行也不报告成功，更不二次 reset/重启。该修复不改变此前正常 reset rc=0 后绑定/HEAD/DB/本地校验与可选 Dashboard 重启逻辑。
3. **G3**：派生目标包含 `runtime_paths` 的实际业务日期结构而非只比对日期字符串或目录名；root 本身仍保留用于预暖 store/cache 等根级写目标。不同业务日期仅在它是声明命令实际写入日期时才构成阻断；无证据的其他目录不扩张。纯外仓写者与只读组合继续放行。现有锁探测/进程身份规则未放宽。
4. **范围**：只改回滚脚本、一个新增测试文件、回滚手册、测试说明与本报告/旧报告提示；未改 G4、业务逻辑、依赖或生产数据。复审确认 G4 两种顺序通过，本轮未重开 G4。

## 二、回归证据

- **新增复审测试文件**：`tests/test_r5_followup_review.py`，共 20 例，覆盖 P1 8、G2 3、G3 9（含显式/默认日期、消费者、不可解析、不同日期对照及初始/最终复查）。修复前在 d83a 上首轮 17 例核心红测：**14 failed, 3 passed**，日志 `RED-followup.log`、退出码 `RED-followup.exit.txt`；随后新增的 3 个 dispatch/wrapper 同源消费者在修复后补充并转绿（未计入初始红测数）。修复后：
  - `GREEN_R5_FOLLOWUP_SPECIALIZED.log`：新增复审测试 + R5 同源对照 + R5 G1/G2 + R5 G3/G4 预检专项 **189 passed in 508.90s**（exit 0）。
  - `GREEN_ROLLBACK_FOLLOWUP.log`：`tests/test_release_rollback.py` + `tests/test_r4_main_rollback_independent.py`，**255 passed in 730.53s (0:12:10)**（exit 0）。
- **最终全量 Python 回归（冻结最终候选，主智能体统一实跑）**：`E:\Python314\python.exe -B -m pytest tests -q -p no:cacheprovider`（cwd=候选根，`PATH` 前置 `E:\_zcode_tmp\pwsh7`，E 盘 basetemp，禁用缓存写入），**6308 passed, 10 skipped, 1 xfailed, 0 failed, 2 warnings in 2472.58s (0:41:12)**，退出码 0；日志 `FULL_PYTHON_FINAL.log`、退出码 `FULL_PYTHON_FINAL.exit.txt`。未复用 d83a 的历史通过数。
- **最终冻结与范围**：`R6_FINAL_FROZEN_INPUT.json` 记录本轮最终候选相对固定 HEAD 的逐文件字节/哈希与指纹；`R6_CANDIDATE_MANIFEST.json` 核对 R4/R5 历史文件、本轮允许差异、`git diff --check` 和范围外文件为空；`R6_FINAL_VERIFICATION.json` 记录最终指纹、清单和本报告 SHA-256。指纹/哈希以最终 JSON 实测为准。
- **生产动作边界**：以上测试全部在隔离 E 盘临时产物上；真实生产部署与健康核验在随后单独记录，不把测试结果当作真实生产业务验证。

## 三、最终判定

- 本轮复审新增确认：**3 项（1 P1、2 P2）**；关闭：**3 项**；新增遗留：**0**。历史 3 项非阻断 Minor 不回退、不重定级，仍只作为已知边界。
- 本轮修复后专项、回滚/历史保护、最终全量回归由主智能体实跑通过后，方可进入用户授权的发布步骤；最终状态、指纹与部署结果以最终证据目录的 `R6_FINAL_VERIFICATION.json` 和部署记录为准。
