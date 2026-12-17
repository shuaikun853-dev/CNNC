# 运行时备份验证与 ACL 策略（BACKUP VERIFICATION）

适用范围：`D:\CNNC_PROD_BACKUP\cnnc-prod-runtime\<stamp>\` 形式的生产 runtime 一致性备份
（payload + manifest_sha256.tsv + backup_meta/）。工具：`tools/backup_verify/verify_backup.py`
（WP8 内置；替代 2026-12-09 一次性脚本 `_run/cnnc-phase1-exec-20261209/scripts/restore_verify.py`）。

## 1. 为什么替换旧验证器（历史 false-PASS 清单）

2026-12-10 独立复核确认旧验证器**作为门禁 FAIL**（数据本身当时未证明损坏，但验证器可对
损坏备份报 PASS，且端到端编排实际以 FAIL 结束）：

| # | 旧行为 | 后果 |
|---|---|---|
| 1 | `restore_verify.py:203` `file_ok` 不含 `extra_files_count` | 恢复树多出文件仍 PASS |
| 2 | `restore_verify.py:204` 不检查 `db_summary.failed`/`non_sqlite`，且 `ok=false` 记录被 `continue` 跳过 | `failed=1, ok=107` 仍 PASS |
| 3 | `backup_engine.py:240-246` 哈希遇 `OSError` 仅 warn 并跳过该文件，仍 exit 0 | 权限不足/被占用文件从 manifest 静默消失 |
| 4 | manifest 解析成 dict、重复行覆盖、空 manifest 无最小行数/期望行数校验 | 空/残缺 manifest 可 PASS |
| 5 | `BACKUP_INFO` 缺失/计数不一致、`SHA256SUMS.txt` 不校验、无 stamp/B1 SHA 绑定 | 无法证明 manifest 属于该备份 |
| 6 | meta 命令对 `missing_count>0`/robocopy 错误恒返回 0；编排脚本硬编码 `--robocopy-exit 9` | 缺失文件/命令失败不阻断 |
| 7 | 编排出 REAL FAIL 后，`backup_final_status.json`（21:13:09）手工写成 `verdict=PASS`/`metadata.exit=0`；`phase1_final_checks.py` 只读 `restore_verification.json` | **未记录的成功 meta 重跑 + 手工汇总** 被当作 PASS |

因此 WP8 规则：**verdict 单调 fail-closed**——任何一项失败即整体 FAIL，无 allow-list、
无 print-only 降级、无覆盖。证据目录中任何编排 run record 的非零 exit（robocopy 0-7 视为成功）
或 console `STATUS=FAIL` 都判 FAIL。

## 2. 用法

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'; $env:PYTHONIOENCODING='utf-8'
cd E:\.A中核运维\cnnc-phase1-fixes-20261210
python -B tools\backup_verify\verify_backup.py `
  --backup-root D:\CNNC_PROD_BACKUP\cnnc-prod-runtime\20261209T125323Z `
  --restore-root E:\_zcode_tmp\cnnc-phase1-20261209\restore_verify_20261209T125323Z\payload `
  --evidence-dir E:\.A中核运维\_run\cnnc-phase1-exec-20261209\evidence `
  --report E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\evidence\backup_verify_report.json `
  --emit-run-record E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\evidence\backup_verify_run_record.json
```

- 退出码：`0` = PASS，`1` = FAIL（读取失败/缺证据/任一检查失败），`2` = 用法错误。
- 数据库校验使用 `mode=ro&immutable=1` URI，**不会**在备份目录创建 `-wal/-shm`；
  逐库 `PRAGMA integrity_check` + schema 指纹 + 表数 + 记录中的 `backup_sha256/bytes`。
- 恢复副本校验：逐文件 sha256/大小 + 缺失/额外/reparse 扫描（证明"真的读了副本"）。
- 证据模式（`--evidence-dir`）：要求至少一个编排 run record；任一 run 的 `meta/restore_verify`
  等非 robocopy exit 非 0、或 robocopy exit ≥8、或同目录 console 出现 `STATUS=FAIL` → FAIL。
  **不允许**用后来手工补齐的 `backup_final_status.json` 覆盖这些记录。
- 无 `--evidence-dir` 时只做数据完整性判定；发布门禁必须带证据模式（`--require-evidence`）。

## 3. 判定语义

1. `PASS` 只表示"本次校验的全部检查通过"，不表示"应用级恢复已完成"。
2. cross-file atomicity 仍为 NOT_ATOMIC（备份期间生产在跑）；恢复后必须做 DB `integrity_check`
   + `BATCH_STATE` 交叉核对，禁止直接据此回滚运行中的当日批次。
3. 备份与生产同机（D: 独立物理盘但非异地/离线）；BitLocker/离线副本状态需另证。
4. 任何命令/脚本/权限失败都不得"继续并最终 PASS"；必须显式 FAIL 并保留失败明细。

## 4. 恢复演练（隔离副本）

1. 将 `payload/` 复制到隔离目录（E: 或独立介质），**不得**恢复到生产 junction 目标。
2. 运行本验证器 `--restore-root <隔离副本>` → 必须 PASS（缺失/多出/哈希不符即 FAIL）。
3. 108 个在线备份 DB 直接打开做 `PRAGMA integrity_check`（验证器已做）；应用级健康检查
   （启动只读 Dashboard/状态投影）为人工步骤，当前 `NOT_VERIFIED`。
4. 100 个 junction 不重建；`backup_meta/junctions.tsv` 仅元数据；11 个 `browser_tmp`
   访问拒绝目录未备份（`exclusions.json` 已记录）。
5. 恢复演练后按需删除隔离副本（含凭证形状字节），不得留在临时目录长期存放。

## 5. ACL 策略（最小权限）

对象：`D:\CNNC_PROD_BACKUP\cnnc-prod-runtime\20261209T125323Z` 及其 `payload/`、`backup_meta/`；
父目录 `D:\CNNC_PROD_BACKUP\cnnc-prod-runtime`；以及 E: 隔离恢复副本。

目标 DACL（**protected**，继承关闭）：仅 3 个主体，均 FullControl：

| 主体 | 权限 | 传播 |
|---|---|---|
| `DESKTOP-U5GCI7T\13013`（当前用户/备份 owner） | FullControl | 本目录 + 子目录 + 文件 |
| `NT AUTHORITY\SYSTEM` | FullControl | 同上 |
| `BUILTIN\Administrators` | FullControl | 同上 |

移除：`NT AUTHORITY\Authenticated Users`（原 Modify）、`BUILTIN\Users`（原 ReadAndExecute）、
`Everyone`（原不存在，仍显式禁止）、所有继承 ACE。

变更前记录（已执行，见 `_run/cnnc-phase1-fixes-20261210/evidence/acl_before.json`）：
`Get-Acl` 的 owner/group/SDDL/protected/逐条 ACE；建议同时 `icacls /save` 到 E: 以便回滚。
变更后记录：`acl_apply_result.json` + `acl_after.json`（验证：SDDL 含 `P`、仅 3 个 SID、
无 AU/BU；对 payload 深层文件 `Get-Acl` 复核；`Get-ChildItem` 计数不变；读取非凭证文件
`manifest_sha256.tsv` 成功）。

安全前置：确认目标是物理目录、非 reparse point；无备份进程在写；先记录 manifest SHA-256；
以 owner（当前用户）身份执行；不得删除/覆盖 payload 文件。BitLocker 状态：**NOT_VERIFIED**
（非管理员无法查询；需管理员 `Get-BitLockerVolume -MountPoint D:` 或 `manage-bde -status D:`）。

回滚：`icacls <path> /restore <saved.acl>`（或按 `acl_before.json` 的 SDDL `Set-Acl`），
回滚后复查可读性与 owner。

## 6. 当前状态（2026-12-10，本仓修复轮）

- 固定验证器已内置 `tools/backup_verify/verify_backup.py`；负向测试
  `tests/test_backup_verifier.py` 覆盖 18 个场景（额外文件/缺文件/哈希不符/不可读/空 manifest/
  计数不符/DB failed/伪 SQLite/stamp 缺失/meta 篡改/恢复副本不符/编排 FAIL/console FAIL/
  robocopy 7 vs 8）。
- 对 `20261209T125323Z` 的只读复验结果见
  `_run/cnnc-phase1-fixes-20261210/evidence/backup_verify_data_only.json`（数据模式）与
  `backup_verify_evidence_strict.json`（证据模式，预期 FAIL：历史编排 run 有非零 exit 且
  console 含 `STATUS=FAIL`，即 recon 发现的"手工 PASS"问题被固定验证器如实拒绝）。
- ACL 已按 §5 收敛；BitLocker/异地副本仍为 NOT_VERIFIED。
