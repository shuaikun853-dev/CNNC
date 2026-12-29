# 发布备份与仅代码回滚（RELEASE ROLLBACK）

适用范围：CNNC 2026-12-18 final-fix 发布及后续继承同一清单格式的发布。
工具：`scripts/manage_release_rollback.py`（`backup` / `precheck` / `rollback` / `rehearsal`），
测试：`tests/test_release_rollback.py`。上一版 `ROLLBACK.py` 要求 `current==2ada5e2`
而生产已是 `066c40d`，导致合法回滚被错误拒绝；本流程不再使用该脚本。

## 1. 授权与执行边界

- 本文是**操作员（lead）执行手册**：备份、`precheck`、`rollback --execute`、重启只读 Dashboard 任务
  都属于生产动作，必须由 lead 在获得本次发布授权后执行；其他 agent 只读/离线演练。
- 严禁提交、推送、强推、amend 或清理生产工作区未跟踪文件。`rollback --execute` 使用
  `git reset --keep <rollback_target_sha>`：git 仅更新部署版本到目标版本之间有差异的路径，
  对未提交的 tracked 修改（生产现有 5 个 `.pyc`）原样保留；若本地修改正好重叠回滚会改的路径，
  则在移动 HEAD 前拒绝并记录 `LOCAL_MODIFICATION_IN_ROLLBACK_SCOPE`。执行前后逐文件 SHA-256
  指纹必须一致；不执行 `git clean`，不触碰 `runtime/` 数据。拒绝/校验失败绝不宣称为成功。
- 任何 HEAD 变化（最终 merge 更新、文档提交、重新发布）后，必须重新生成备份/清单并重跑
  `precheck`；旧清单只对生成时记录的 `deployed_sha`/tree 有效，**不得**用旧清单对新 HEAD 回滚。
- 输出目录必须在 E:；不得预创建备份目录；不得把 stdout 重定向进即将生成的备份目录
  （PowerShell 会先建目录，导致 `backup` 以 `BACKUP_DIR_EXISTS` 拒绝）。

## 2. 硬性安全不变量

1. **严格 HEAD、备份与完整前置条件校验（无绕过参数）**：`precheck` 与 `rollback --execute` 要求当前生产 HEAD
   等于清单 `deployed_sha`（最终 merge commit），且 `--expected-head` 与之相等；不等于
   `rollback_target_sha`。当前 HEAD 即使等于回滚目标也一律 REFUSED。`--execute` 首次预检 PASS 后还会对同一备份做第二次 verify 并核对 manifest SHA、重置前再执行一次**完整** precheck（HEAD/分支/tree/expected 参数/工作树/锁/进程/任务/数据库 family）；任一变化在 `git reset` 前拒绝（`BACKUP_CHANGED_BEFORE_RESET` / `PRECONDITION_CHANGED_BEFORE_RESET`）。不唯一只重读 HEAD。
2. **仅代码回滚（code-only）**：目标为发布前生产 HEAD `066c40d833ccb13a0ee23465f9f912710d6a5f17`
   （不是旧备份的 `e31894c`）。SQLite 备份只是证据，**永不恢复/覆盖**当前数据库；数据库新增数据
   在回滚后必须保留（schema 为 additive，旧 066c40d 代码可读，见 `rehearsal`）。
3. **不重放远端写**：回滚不调用任何中核/SaaS/招商局写接口，不重放推送/建任务/审批；仅执行本地
   git reset（可选：显式重启只读 Dashboard 任务并探测 `/health`）。
4. **备份不可变且两阶段绑定同一对象**：生成后 `RELEASE_MANIFEST.json` 及其 `RELEASE_MANIFEST.sha256`、`sqlite/`、
   `task-xml/` 等不得修改；清单逐一绑定部署/目标 SHA、目标 tree、branch、时间、SQLite sha256/
   integrity/latest_run、任务 XML、配置指纹、artifact 哈希。`verify_backup` 单次读取 manifest 字节同时计算 SHA 与解析 JSON，不接受二次重封/换目标/分支/目录；`precheck` 校验清单 checksum、全部
   artifact 哈希（拒绝备份内重解析点）、SQLite 完整性、必需文件与额外文件，并再次验证目标 commit 存在、tree 匹配、是 deployed 的祖先且不等于 deployed。手工改写并重算 `RELEASE_MANIFEST.sha256` 不能切换已预检对象。
5. **不持久化密钥（备份和演练同一政策）**：`data/model.env`、`.env`、`data/*.env`、`data/*.curl`、`data/auth_state.json`、
   auth state/ledger、含 token/secret/cookie 的路径（大小写/尾点空格/ADS 归一化）只做 SHA-256/大小指纹，**不复制**（`config-fingerprints.json`
   只有哈希）；被修改的敏感跟踪文件也只记指纹且不进入 `git-diff.patch`。`git archive` 流式筛选，不把敏感 blob 写到演练目录；`--allow-dirty-candidate` 的跟踪/未跟踪叠加统一调用同一 `_is_secret_path` 排除并记录 `excluded_sensitive`。归档/叠加/配置复制拒绝跟随 symlink、junction 或其他 reparse 点；链接条目 fail-closed。进程命令含
   `Authorization`/`Cookie`/`Set-Cookie`/Bearer/Basic/token 查询参数等凭据时整条命令省略
   （仅留 `credential_bearing=true` 与 sha256），其他命令也经完整脱敏后才写入 `processes.json`。
6. **只读 precheck 与真实运行目录绑定**：不写生产仓库、运行时、备份目录或计划任务；stdout 为 JSON、stderr 为人类摘要。
   预检失败即停止，不得用 `--force`（不存在）、改清单或换 SHA 的方式继续。备份时把逻辑 prod/runtime/state DB、当时的 canonical 实路径，以及 prod/runtime/date 目录和 state DB 的 Windows 文件系统对象身份（volume serial + file id）写入 `runtime_binding`。precheck 和 execute reset 前都对照这份**备份时**记录；逻辑 junction 改指、相同内容/同名日/同结构拷贝到另一目录、同路径目录或 DB 对象被替换、身份不可读或旧清单没有绑定都拒绝，必须重新生成可信备份。合法稳定生产 junction 通过；同一 DB 文件在备份后正常增长仍可回滚（不冻结主库哈希）。旧清单仍可用 `verify_backup` 做离线完整性验证，但没有真实目录绑定，不得进入执行阶段。传入空目录/异目录/换日 DB 一律拒绝，不按目录名或最新字典序猜测，不静默回退其他日期。备份时拒绝 runtime canonical 根以下的嵌套 date/state 链接；数据库保护以主库 + 非空 WAL/journal 的只读 family 指纹为准（`None == None` 不安全；缺库、不可读、探测失败都 `ok=false`），仅主库 SHA 相同不能宣称数据库未变化。锁探测覆盖 runtime 下递归 `*.lock`（含 `_locks/global-crawler.lock`、model gate/provider、日期锁、detail 锁）及 `data/.cnnc_login_recovery.lock`/`*.refresh.lock`；打开/权限/探测异常为 `unknown` 并阻塞，不能算 inactive/free。

## 3. 前置条件（执行前）

- 等待所有写任务结束：`CNNC-PriceAudit-Incremental`、`CNNC-CustomerPrewarm-*`、
  `CNNC-CurlRefresh-1800` 等应为 `Ready`/`Disabled`；只有 `CNNC-Dashboard-ReadOnly`、
  `CNNC-Dashboard-HealthCheck`、`CNNC-KeepProxyBypass` 可以 `Running`。writer 任务/进程/锁任一
  活跃、锁不可确认或进程探测失败时 precheck 会 REFUSED。写进程识别覆盖 approve/reject 的 `--execute`（预览不算）、
  价格补推、增量调度、客户预爬、认证刷新/浏览器、本地兜底入口；支持绝对/相对脚本、`-m` 模块、PowerShell 包装，
  并将已识别写者的子进程纳入；只读 `incremental_price_audit.py status|lock-status`、审批预览和无写入测试调用不误报。
- 生产分支为 `fix/cnnc-new-portal-auth-20261207`，HEAD 为最终 merge 提交；`precheck` 还会检查
  工作区无“备份未记录的已修改跟踪源文件”（备份时已记录的修改须保持字节一致；`.pyc` 等易变噪声容忍）。
- 只读 Dashboard 若需在回滚后加载旧代码，用 `--restart-dashboard-task CNNC-Dashboard-ReadOnly` 显式重启；**仅此精确名称**允许，且必须在变更前验证任务位于 `\`、唯一顶层 Actions 下全部直接动作恰为一个 Exec、该 Exec 恰有非空 Command/Arguments/WorkingDirectory（工作目录指向 bound prod），且执行身份为 bound 仓库的 `dashboard_service_guard.py serve --repo-root <bound prod> --log-root <bound runtime/dashboard_service>`。额外/未知动作、ComHandler、重复/缺失字段、错误参数或 namespace、同名不同路径、非法/注入字符串一律拒绝，reset/任务启停次数均为 0。重启前再次验证完整规范 XML 身份摘要（包括 Actions 之外的任务定义）；失败时禁止启停，若代码已 reset 则明确为 `ROLLBACK_INCOMPLETE`。reset、HEAD、数据库 family、本地文件保留、备份或任何执行前置条件失败时也不停止或启动任何任务；只有全部校验成功才允许重启。任务名仅通过环境变量/固定白名单传入 PowerShell，不拼接入命令文本。
- 若当天新 `runtime/incremental_price_audit/<YYYY-MM-DD>/state.sqlite3` 已创建，备份自动选**最新
  且实际存在 state.sqlite3** 的日期目录（当前 2026-12-18 目录只有锁文件，故会选 2026-12-17）；
  需要固定日期时传 `--business-date`。

## 4. 操作命令（PowerShell，lead 执行）

```powershell
$py = 'E:\Python314\python.exe'
$prod = 'E:\.A中核运维\cnnc-prod-runtime'
$script = 'E:\.A中核运维\cnnc-final-fix-20261218\scripts\manage_release_rollback.py'  # 或 merge 后生产副本
$final = '<FINAL_MERGE_SHA>'                    # merge 后最终部署 HEAD（40 hex）
$target = '066c40d833ccb13a0ee23465f9f912710d6a5f17'
$branch = 'fix/cnnc-new-portal-auth-20261207'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backup = "E:\.A中核运维\_release_backups\cnnc-final-fix-20261218-$stamp"
$ev = "E:\_zcode_tmp\cnnc-final-fix-20261218\rollback-deploy-$stamp"
New-Item -ItemType Directory -Force $ev | Out-Null
```

1) 生成备份（当前 HEAD 必须等于 `$final`；否则拒绝且不建目录）：
```powershell
& $py -B $script backup --prod-root $prod --expected-head $final --rollback-target $target --branch $branch --backup-dir $backup *> "$ev\backup-summary.txt"
# 期望 exit 0；JSON mode=backup, ok=true, verdict=CREATED, backup_self_check=PASS
# 关键文件：$backup\RELEASE_MANIFEST.json、RELEASE_MANIFEST.sha256、sqlite\state.sqlite3、task-xml\、processes.json
```
2) 只读预检（**必须先 PASS**；输出写到 `$ev`，不要写进 `$backup`）：
```powershell
& $py -B $script precheck --backup-dir $backup --prod-root $prod --expected-head $final --expected-target $target --branch $branch > "$ev\precheck.json" 2> "$ev\precheck.stderr.txt"
# exit 0 / ok=true / verdict=PASS；exit 2 = REFUSED，按 failures 处理，禁止继续
```
3) 回滚（默认 dry-run；只有显式 `--execute` 才改生产代码，且会重新 precheck + 立即复核 HEAD）：
```powershell
# dry-run，不改任何东西：
& $py -B $script rollback --backup-dir $backup --prod-root $prod --expected-head $final --expected-target $target --branch $branch
# 实际回滚（仅在需要且已授权时）：
& $py -B $script rollback --backup-dir $backup --prod-root $prod --expected-head $final --expected-target $target --branch $branch --execute --restart-dashboard-task CNNC-Dashboard-ReadOnly --health-url http://127.0.0.1:8765/health > "$ev\rollback-executed.json" 2> "$ev\rollback-executed.err.txt"
# 期望 exit 0 / ok=true / verdict=ROLLED_BACK / head_after=$target；记录写入 $backup\ROLLBACK_EXECUTED.json
# 不需要重启只读 Dashboard 时，去掉 --restart-dashboard-task/--health-url。
```
4) 发布前/回滚前隔离演练（仅写 E: temp；merge 后建议用真实备份再跑一次）：
```powershell
& $py -B $script rehearsal --candidate-root $prod --backup-dir $backup --work-dir "E:\_zcode_tmp\cnnc-final-fix-20261218\rollback-rehearsal-final-$stamp"
# 默认取清单 deployed_sha/rollback_target_sha/sqlite 备份与 business_date；要求工作区 HEAD=$final 且干净
```
merge 前演练（当前候选工作区有未提交改动时）：加 `--candidate-root <工作区> --candidate-sha 066c40d... --allow-dirty-candidate --rollback-sha 066c40d... --db <离线12-17副本> --business-date 2026-12-17`。

## 5. 结果判定与常见 REFUSED

- 退出码：`0` 成功/ PASS；`2` 条件不满足（REFUSED，未改动生产）；`1` 工具/环境异常。
- `precheck` JSON 关注：`ok`、`verdict`、`failures[]`（name + detail）、`counts`、`observations`。常见失败：
  - `head_matches_deployed` / `expected_head_arg_matches_manifest`：HEAD 不是最终部署 SHA → 核对 merge、
    重新生成清单；**绝不**放宽校验。
  - `rollback_target_not_ancestor` / `rollback_target_tree_matches_manifest`：目标不是部署提交祖先或
    对象被改写 → 停止，核对 `066c40d` 与清单。
  - `no_active_writer_lock` / `no_writer_process` / `no_running_writer_task`：写任务/进程/锁仍活跃 →
    等待其结束（或按发布流程停任务）后重跑 precheck。
  - `working_tree_no_unexpected_modified` / `working_tree_recorded_modifications_unchanged`：源文件
    相对备份发生未记录修改/漂移 → 人工确认并重新备份，不要直接 reset。
  - `manifest_checksum` / `artifact_hashes` / `backup_sqlite_*` / `task_snapshot_consistent`：备份被改、
    缺件或 SQLite 校验失败 → 废弃该备份，重新生成。
  - `untracked_files_expected`：仅 `--strict-untracked` 才失败；默认未跟踪新文件是 warning。
- 回滚执行后 `precheck` 必然因 `head_matches_deployed` 失败（HEAD 已是 target），这是预期；不要据此回滚回去，
  如需再次发布须按新 HEAD 重新生成备份/清单并 precheck。

## 6. 回滚后验证

1. `ROLLBACK_EXECUTED.json`：`ok=true`、`head_after==066c40d...`、`head_after_matches_target=true`、
   `database_untouched=true`、`database_restore="NEVER"`、`remote_writes="NEVER"`。
2. `git -C $prod rev-parse HEAD` 等于 `$target`；`git status --short` 符合预期（无未跟踪文件被清理）。
   `ROLLBACK_EXECUTED.json` 的 `local_modifications_preserved=true`，
   `preserved_local_modifications[]` 列出每个保留文件及 SHA-256，须与回滚前逐字节一致。
3. 对比执行记录中的 `live_state_db_family_before/after`（主库+WAL/journal 的 `family_sha256` 必须相同；旧的 `live_state_db_sha256_before/after` 仅展示主库 SHA，不足以单独证明）；抽查回滚后写入的业务数据仍在库中（数据库未被备份覆盖）。备份内 `sqlite/state.sqlite3` 仅作证据。
4. 若重启了只读 Dashboard：`dashboard_restart.restarted=true` 且 `health_ok=true`；否则运行中的 Dashboard
   可能仍持有旧代码，按操作需要手工重启只读任务。
5. 隔离读取演练（若尚未做）：在 `E:` temp 用旧 066c40d 代码对**数据库副本**执行 `status`/`lock-status`
   或运行 `rehearsal`；禁止用旧代码对生产库执行写命令，禁止把备份 DB 覆盖生产库。
6. 记录 evidence 路径（`$ev`、`$backup\ROLLBACK_EXECUTED.json`、`rehearsal-report.json`）并交接。

## 7. 限制与备注

- `rehearsal` 只用 `status` / `lock-status` 和候选 `DailyAuditStore` 初始化（additive migration）验证旧代码
  可读；不执行 `doctor`（它依赖被忽略的本地凭据模板），不执行任何写子命令；旧代码经 sitecustomize 守卫，
  任何网络连接或可写 SQLite 连接都会被拒绝并记为失败。演练目录只是离线证据，不连接生产；敏感文件排除/链接安全与备份工具同源，所有敏感标记只允许出现在无害测试夹具中，真实凭据从未用于演练。
- 备份的 `processes.json`/`scheduled-tasks.json` 仅用于运行态 awareness；含凭据的命令行整条省略。
- 本工具不做数据库恢复、不做远端写重放、不管理任务启停（可选 `--restart-dashboard-task` 仅重启只读
  Dashboard 并探测 `/health`）；其余任务启停/授权由发布流程负责。
- 任何最终文档/HEAD 变化都会使旧清单的 `deployed_sha` 不再等于当前 HEAD：必须重新 `backup` + `precheck`。

## 8. 2026-12-21 二次复审补充约束

- Dashboard 重启仅接受 `CNNC-Dashboard-ReadOnly` 的完整规范 argv：与当前受审 Python 解释器同一真实路径的 `python/pythonw -B <bound repo>/scripts/dashboard_service_guard.py serve --repo-root <bound prod> --log-root <bound prod>/runtime/dashboard_service`；拒绝 `-c` 包装、其他解释器、缺参、额外参数、错误路径/同名任务。reset 后、停止任务前再次读取并比对任务 XML/argv 身份，变化则跳过任务启停并报 `DASHBOARD_TASK_CHANGED_BEFORE_RESTART`。
- 备份日期必须同时满足 `manifest.business_date == sqlite.business_date == latest_run.business_date`，并与冻结状态库实际 latest_run 一致；仅按 manifest 日期切库不被接受。runtime 下任一 symlink/junction/reparse 目录可能隐藏锁时该路径记为 `unknown` 并阻塞，不能跳过；`_config_candidates` 的指纹-only 路径同样跳过链接，不读取外部目标。
- 写进程按实际 argv 判定：审批/驳回的 `--execute`、带引号或 argparse 唯一缩写（如 `--exec/--exe`）都算写；复合命令含多个写入口也保守算写；`incremental_price_audit.py` 的 `status/lock-status/doctor`、`cnnc_auth_refresh.py --status/--selftest/--scheduled-refresh-curl --preview` 为只读诊断。敏感排除覆盖 `auth_storage_state/storage_state` 等归一化名称及重命名前后路径/历史 rename/copy 谱系；**普通安全的 staged-added 新文件正常复制到 `modified-working-files` 并进入 `git-diff.patch`**；只有敏感路径或与敏感源内容哈希命中的 staged-added 才只留指纹、不复制明文。`git archive` 与 dirty overlay/rollback archive 采用同一 policy；这些均为隔离测试验证，不代表执行过真实生产回滚。

## 9. 2026-12-22 R3 残余缺陷复审补充

- **运行目录身份**：`create_backup` 必须成功捕获 `runtime_binding` 才创建备份；precheck 对缺少/不完整绑定（含旧格式清单）报 `runtime_identity_recorded=false`，对当前逻辑路径解析、prod/runtime/date/DB 真实路径与文件系统对象身份逐项核验。所有拒绝在执行入口仍保持 `git reset=0`、任务 stop/start=0、生产 DB/内存文件不改；`RUNTIME_BINDING_CHANGED_BEFORE_RESET` 表示首次预检后改指，不得继续。允许正常增长不等于允许把备份 hash 永久冻结为 live hash。
- **任务完整动作**：只接受 root Task（允许无 namespace 或 Windows Task 官方 namespace）中唯一顶层 Actions、唯一直接 Exec、恰三个纯文本字段 Command/Arguments/WorkingDirectory；拒绝额外动作、重复/缺失/空字段、Exec/子字段未知元素、namespace 混用或额外执行参数。返回含完整规范 XML 的 `definition_sha256`；reset 后比较完整身份，变化时报告已 reset/任务未重启/`ROLLBACK_INCOMPLETE`，绝不擅自恢复代码或数据库。
- **Unicode Git 路径**：`name-status`/`log` 使用 `-z` 原始字节记录（状态、旧路径、新路径，NUL 分隔），UTF-8 `surrogateescape` 解码，不读取/不依赖 `core.quotepath` 的展示转义，也不修改全局/本地配置。中文及空格路径的已提交改名、连续改名、复制、未暂存移动和 dirty overlay 均与英文同一敏感策略；解析失败/未知状态/截断记录直接 RollbackError，不静默跳过。普通中文文件和普通 staged 新文件继续保留。
- **业务行身份**：冻结范围归因按 `(membership_snapshot_id,row_ordinal)`（即实际 membership source 的冻结成员）计数；`audit_item_id` 仅用于复用 Detail/Model 结果，remote job 仍按 id 去重。合法重复业务行、共享一个 job、一个重复行关联多个 job、终态/成功组合均分行计；历史 job86 仍 17 行、job88 的 16 成功不重计人工。
- **POST 证据**：共享 `remote_post_evidence_confirmed` 只接受 canonical SQLite 原始整数 `1` 或 DailyAuditStore 历史契约的 `True`（0/False 拒绝；2/-1/float/字符串/任意外来 truthy 拒绝）。`finalize_remote_job_outcome(COMPLETED)`、`RECOVERY_EXHAUSTED` 证明与 MANUAL job-88 闭合同用此判据；DailyAuditStore `_row` 只把合法 0/1 映成 bool，其余损坏值经读 API 规范为 truthy 非 1 哨兵 `2`（不写回原 DB），使严格判据拒绝且原有 truthiness 保护仍保守、无关 `int()` 调用不崩溃。Dashboard 投影对原始非法值显示 0 并附 `post_attempted_evidence_valid=false`，不修改数据库原始字段，不自动重发。旧本地兜底例外仍仅按其原三状态与 `本地兜底:*` 证据独立判定。
- **复合写者**：取消对整条命令按 dashboard guard/rollback 名称直接豁免；仅 `_writer_invocation` 对实际 argv/分段的写入口给出判定。任何已识别生产写片段（含审批执行、模块、带引号/缩写）优先，纯只读组合才排除；已识别包装写者的子进程即使 argv 无害也归入 writer。全部为合成进程记录，未运行真实写入。

## 10. 2026-12-22 R4 最终整改补充

- **F2 敏感历史来源统一排除**：`create_backup` 与 `run_rehearsal` 先计算 Git 历史 rename/copy 目的地（含连续改名、copy 后保留/删除源），并与当前敏感名、HEAD/索引 blob 证据、工作树和配置副本的复制集合合并；在写入前统一排除于候选归档、回滚归档、dirty overlay、暂存/未暂存补丁、`modified-working-files` 副本、配置备份及临时/报告内容。敏感源改成普通中文名后再编辑、staged copy 再编辑或原路径消失都不解除保护；普通中文 committed/修改/staged-added 文件仍正常保留且补丁可还原。解析失败在创建受影响目录前明确拒绝；完全无 Git/索引/哈希/谱系证据的纯内容相似度推断不在保证范围。
- **F3 逻辑根入口绑定**：备份默认 runtime 从原始逻辑 `logical_prod_root` 派生，并记录逻辑/物理 prod、runtime、业务日期目录与 state DB 路径及对象身份。`run_precheck`/`execute_rollback` 无论省略还是显式指定 `--prod-root`，都必须重新从备份记录的逻辑入口解析当前对象，同时比对备份时物理路径和目标身份；显式传入旧物理 A 不能绕过逻辑别名校验。稳定联接、普通目录及同对象正常 DB 增长通过；根/上层/runtime/日期/DB 换目标、对象替换、失效、缺字段或身份不可读均拒绝。reset 前和首次任务变更前再次复核。本工具在 reset 前没有“停任务”路径；唯一任务变更是 reset 后的可选 Dashboard 重启。reset 后漂移不得重启，必须保留已 reset 事实并报告 `ROLLBACK_INCOMPLETE`。缺 `runtime_binding` 等证据的旧清单仅可离线 `verify_backup`，`precheck`/执行安全拒绝，须用当前工具重新生成备份，不自动信任当前路径。复核至实际 reset/restart 调用之间仍是极短无共同写锁窗口，须由发布维护窗授权停写，不宣称消除全部竞态。
- **F4 调用片段绑定归属**：引号感知的解析器把入口、参数读写语义和路径归属绑定在同一调用片段，再汇总任一片段；递归解释 PowerShell/pwsh `-Command` 与 cmd `/c|/k` 包装，保留已识别写者的后代追踪。相对写入口、未知工作目录或 `-m` 模块保守阻断；其他片段的绝对其他仓库路径、只读名称、`--help`/`--preview` 或普通文件参数不能为相对写入口免责。纯只读组合、可明确证明属于其他仓库的写命令及正常审批预览仍放行；无法可靠判定且有写迹象时保守阻止。全部为合成进程字符串，未执行该等命令。
- **回归**：`tests/test_release_rollback.py` 的 R2/R3/R4 用例全部保留（含本文件单独 `220 passed` 的集成目标）；主智能体另有只读独立的 `tests/test_r4_main_rollback_independent.py` 覆盖真实产物唯一标记扫描、省略 prod-root 的根联接改指、首次预检后漂移、reset trap 与 24 组命令片段拼接。全量结果以最终候选的统一回归为准。

## 11. 2026-12-22 R5 最终专项整改补充

- **G1 统一敏感来源闭包**：备份与演练在创建任何输出前，一次汇总敏感名称（含被 `.gitignore` 忽略、位于 root/data/config 之外的全工作树文件，仅取哈希且不跟随 reparse）、`HEAD` 历史与当前 diff/status/index/worktree 的 R/C 关系（显式 `--find-renames/copies=40% --find-copies-harder`，不假定 status 会给出 C）、当前敏感内容及 Git blob/工作树哈希证据，按规范化 Windows 路径键（大小写、正反斜杠、尾点空格/ADS）和敏感 blob 双向迭代到稳定；只有存在关系或哈希证据才传播，不把任意相似内容猜成敏感。敏感标记（含编辑后哈希变化）在 `git-diff.patch`、二进制/删除行、`modified-working-files`、配置副本、两棵归档树、dirty overlay、evidence/tmp 和失败残留写盘前即排除；解析失败直接拒绝。普通文件、普通中文、普通改名和 staged-added 继续保留；普通 staged rename 的补丁同时带旧/新两个端点、overlay 移除旧路径，可克隆还原。完全无 Git 关系/哈希/敏感名证据的任意改写不在保证范围。
- **G2 reset 后统一后置验证**：`git reset --keep` 后不再先读未知目录；立即重进备份记录的原始逻辑 prod/runtime/date/DB，验证逻辑与物理路径、对象身份、HEAD、目标 SHA、本地修改保留及数据库 family 完整性，且独立于可选 Dashboard 重启。仅物理 prod 根身份仍匹配时才可安全读物理 Git；全绑定通过后才读逻辑入口 HEAD。身份漂移/不可读/同一 HEAD 不同对象/HEAD 不符/DB 或本地变化一律保持已执行事实（reset 命令 rc=0 时 `executed=true`）、`ok=false`、`ROLLBACK_INCOMPLETE`、CLI 非零，不二次 reset、不恢复旧 DB、不继续不安全任务重启；Dashboard 重启子进程超时/OSError 被捕获为 `dashboard_restart.restarted=false`/`DASHBOARD_RESTART_FAILED`，同样落入 `ROLLBACK_INCOMPLETE` 并写 `ROLLBACK_EXECUTED.json`；重启成功后也再次复核。默认/显式稳定联接、正常 DB 增长及公开的 Dashboard 重启路径仍成功。reset 到复核/任务变更间仍无共同写锁，须由维护窗停写，不宣称消除该竞态。
- **G3/G4 逐调用写目标与只读隔离**：每条实际调用独立绑定入口、真实 argparse 语义（只读子命令/预览/`--plan-only`）、脚本归属、全部写目标（含 `--runtime-root`、`--output`/`--output-dir`/`--output-xlsx`/`--work-dir`/`--json-output` 等实际写参数及受控 `run_*_scheduled.ps1` 的 `-RuntimeRoot/-RepoRoot`）、`--opt VALUE/=VALUE`、按实际子解析器/入口消歧的唯一缩写（如 `finalize --out` 对应 `--output`、`export-review --outp` 对应 `--output-path`）、重复参数 last-wins、相对路径/未知 cwd/环境变量/UNC 的保守阻断、大小写/junction/逻辑与物理对象身份和前缀组件边界；任一调用可能写生产即汇总阻断。其他只读片段、注释、只读输入参数不污染独立外仓写；`git show`/`Get-Content` 等仅提到写脚本文件名的只读命令不当作写者（只读首命令白名单不吞掉管道/脚本块内的真实写入调用）；PowerShell/cmd 包装递归解包且不再把外层 payload 误当脚本，PowerShell `-EncodedCommand`/`-e`/`-ec`及唯一前缀安全解码 UTF-16LE 后递归分析、解码失败按不透明写迹象保守阻断，与同片段 `-Command` 同时出现时两者都分析而不是只信一个；`python -m MODULE` 与 `-mMODULE` 均识别为相对模块入口；`_process_references_prod` 仅用于展示，不参与写者归属。只读核对覆盖 `incremental_price_audit.py`、`customer_prewarm_*`、`staples_prewarm_run.py`、审批评审/补推/兜底/失败构造/审计/第三步等实际写目标入口；代表性组合矩阵见 R5 独立测试，不把有限词法解析声称为完整 shell 解释器。

## 12. 2026-12-23 R5 单智能体复审追加整改

- **G1 补丁旧侧删除行**：敏感来源比对同时读取实际补丁旧侧 `HEAD:path` blob、索引 blob 与工作树当前字节；命中后按整条状态记录排除两端，而不是只看替换后的工作树/索引。普通文件改写后暂存、暂存删除、改名（旧侧含敏感字节而新侧已安全）与二进制补丁均在生成 `git-diff.patch` 前排除；普通安全文件仍保留且补丁可克隆还原。完全无敏感名、关系或哈希证据的任意改写仍不在保证范围。
- **G2 reset 结果不明**：`reset_attempted` 在调用前记录；一次 `_git reset --keep` 抛 `TimeoutExpired`/其他异常时不再落入通用 `ERROR`。身份仍可安全读取时只读复核物理/逻辑 HEAD、DB family 与本地修改保留，写入 `execution_state=NOT_EXECUTED|EXECUTED|UNKNOWN`、`reset_result_received=false`、异常类型并持久化 `ROLLBACK_EXECUTED.json`；`NOT_EXECUTED` 仅在两处 HEAD 仍等于原部署 SHA 且 DB/本地文件未变时确认，HEAD 已达目标才确认 `EXECUTED`，身份/结果不可读则 `executed=null`、`UNKNOWN`。异常后绝不自动重试或重启任务，CLI 非零；结果丢失但事后确认已执行仍是 `ok=false`/`ROLLBACK_INCOMPLETE`，确认未执行才是 `REFUSED`。
- **G3 日期子目录共享状态库**：独立外仓 `--runtime-root` 之外，按 `runtime_paths(business_date, root)` 同一布局展开有效业务日期目录、`state.sqlite3`、`incremental_price_audit.lock`、最终输出与 root 的 `detail.lock` 为写目标，与声明的 root 一起比对逻辑/物理归属。显式 `--business-date`、省略时按 Asia/Shanghai 默认日期、不同日期、`--state-runtime-root`、`--runtime-root`（含受控 scheduled wrapper 的当前业务日）分别解析；无效 `--business-date` 或不可解析 root 保守阻断。纯外仓/真正不同日期与只读组合仍放行；初始预检与 reset 前完整复查使用同一判定。
- **回归**：`tests/test_r5_followup_review.py` 覆盖 20 例（P1 8 个包含 ignored/未 ignored 来源的改写、删除、改名、二进制与普通补丁还原；G2 三类 reset 超时/身份不可读结果持久化与 CLI 非零；G3 显式/默认/不同日期、纯外仓/不可解析、dispatch/包装同源及初始/最终复查零副作用）。修复前冻结候选 d83a 上的初始 17 例核心红测实跑为 14 failed / 3 passed（红）；另有 3 例 dispatch/包装同源消费者在修复后补充并转绿，不列入初始红测计数。修复后最终计数以 R6 验收证据为准。全部为 E 盘隔离临时 Git/SQLite/junction/模拟进程，未执行真实回滚。
