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

1. **严格 HEAD 校验（无绕过参数）**：`precheck` 与 `rollback --execute` 要求当前生产 HEAD
   等于清单 `deployed_sha`（最终 merge commit），且 `--expected-head` 与之相等；不等于
   `rollback_target_sha`。当前 HEAD 即使等于回滚目标也一律 REFUSED。执行前会再次读取 HEAD，
   不一致即 `HEAD_CHANGED_BEFORE_RESET`，不执行 reset。
2. **仅代码回滚（code-only）**：目标为发布前生产 HEAD `066c40d833ccb13a0ee23465f9f912710d6a5f17`
   （不是旧备份的 `e31894c`）。SQLite 备份只是证据，**永不恢复/覆盖**当前数据库；数据库新增数据
   在回滚后必须保留（schema 为 additive，旧 066c40d 代码可读，见 `rehearsal`）。
3. **不重放远端写**：回滚不调用任何中核/SaaS/招商局写接口，不重放推送/建任务/审批；仅执行本地
   git reset（可选：显式重启只读 Dashboard 任务并探测 `/health`）。
4. **备份不可变**：生成后 `RELEASE_MANIFEST.json` 及其 `RELEASE_MANIFEST.sha256`、`sqlite/`、
   `task-xml/` 等不得修改；清单逐一绑定部署/目标 SHA、目标 tree、branch、时间、SQLite sha256/
   integrity/latest_run、任务 XML、配置指纹、artifact 哈希。`precheck` 校验清单 checksum、全部
   artifact 哈希、SQLite 完整性、必需文件与额外文件，并再次验证目标 commit 存在、tree 匹配、
   是 deployed 的祖先且不等于 deployed。
5. **不持久化密钥**：`data/model.env`、`.env`、`data/*.env`、`data/*.curl`、`data/auth_state.json`、
   auth state/ledger、含 token/secret/cookie 的路径只做 SHA-256/大小指纹，**不复制**（`config-fingerprints.json`
   只有哈希）；被修改的敏感跟踪文件也只记指纹且不进入 `git-diff.patch`。进程命令含
   `Authorization`/`Cookie`/`Set-Cookie`/Bearer/Basic/token 查询参数等凭据时整条命令省略
   （仅留 `credential_bearing=true` 与 sha256），其他命令也经完整脱敏后才写入 `processes.json`。
6. **只读 precheck**：不写生产仓库、运行时、备份目录或计划任务；stdout 为 JSON、stderr 为人类摘要。
   预检失败即停止，不得用 `--force`（不存在）、改清单或换 SHA 的方式继续。

## 3. 前置条件（执行前）

- 等待所有写任务结束：`CNNC-PriceAudit-Incremental`、`CNNC-CustomerPrewarm-*`、
  `CNNC-CurlRefresh-1800` 等应为 `Ready`/`Disabled`；只有 `CNNC-Dashboard-ReadOnly`、
  `CNNC-Dashboard-HealthCheck`、`CNNC-KeepProxyBypass` 可以 `Running`。writer 任务/进程/锁任一
  活跃时 precheck 会 REFUSED。
- 生产分支为 `fix/cnnc-new-portal-auth-20261207`，HEAD 为最终 merge 提交；`precheck` 还会检查
  工作区无“备份未记录的已修改跟踪源文件”（备份时已记录的修改须保持字节一致；`.pyc` 等易变噪声容忍）。
- 只读 Dashboard 若需在回滚后加载旧代码，用 `--restart-dashboard-task` 显式重启；否则由操作员自行安排。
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
3. 对比执行记录中的 `live_state_db_sha256_before/after`：必须相同；抽查回滚后写入的业务数据仍在库中
   （数据库未被备份覆盖）。备份内 `sqlite/state.sqlite3` 仅作证据。
4. 若重启了只读 Dashboard：`dashboard_restart.restarted=true` 且 `health_ok=true`；否则运行中的 Dashboard
   可能仍持有旧代码，按操作需要手工重启只读任务。
5. 隔离读取演练（若尚未做）：在 `E:` temp 用旧 066c40d 代码对**数据库副本**执行 `status`/`lock-status`
   或运行 `rehearsal`；禁止用旧代码对生产库执行写命令，禁止把备份 DB 覆盖生产库。
6. 记录 evidence 路径（`$ev`、`$backup\ROLLBACK_EXECUTED.json`、`rehearsal-report.json`）并交接。

## 7. 限制与备注

- `rehearsal` 只用 `status` / `lock-status` 和候选 `DailyAuditStore` 初始化（additive migration）验证旧代码
  可读；不执行 `doctor`（它依赖被忽略的本地凭据模板），不执行任何写子命令；旧代码经 sitecustomize 守卫，
  任何网络连接或可写 SQLite 连接都会被拒绝并记为失败。
- 备份的 `processes.json`/`scheduled-tasks.json` 仅用于运行态 awareness；含凭据的命令行整条省略。
- 本工具不做数据库恢复、不做远端写重放、不管理任务启停（可选 `--restart-dashboard-task` 仅重启只读
  Dashboard 并探测 `/health`）；其余任务启停/授权由发布流程负责。
- 任何最终文档/HEAD 变化都会使旧清单的 `deployed_sha` 不再等于当前 HEAD：必须重新 `backup` + `precheck`。
