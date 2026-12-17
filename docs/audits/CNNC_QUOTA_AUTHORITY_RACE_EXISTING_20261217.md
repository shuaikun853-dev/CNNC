# 独立既有缺陷登记：Provider quota 文档并发读写竞态（2026-12-17）

- 登记性质：最终独立审计发现的**既有、独立**缺陷；不属于 CNNC 认证恢复整改范围。
- 修复工作树：`E:\.A中核运维\cnnc-auth-transient-recovery-20261214`
- 基线 / HEAD：`f18645d70c3c20f5dad16db9242e7dc5ae82fc37`
- 生产工作树：`E:\.A中核运维\cnnc-prod-runtime`（未修改）
- 涉及文件（相对基线 `f18645d` 无任何改动）：
  - `app/services/model_execution_gate.py`
  - `tests/test_issue55_quota_authority.py`
- 全仓库审计中唯一失败的测试节点：
  `tests/test_issue55_quota_authority.py::test_explicit_gate_root_unifies_independent_runtime_roots`

## 1. 结论

这是共享 `provider_quota.json` 的跨进程并发读写竞态，属于既有缺陷，不是本轮认证修改引入的回归，也不是单纯环境偶发：

- 干净基线 `f18645d` 与当前修复工作树具有**完全相同的** quota 读写实现和测试文件；
- 在隔离稳定条件下，该测试在基线和工作树上均连续 60/60 通过（说明低概率、时序相关）；
- 叠加真实的并发原子替换后，**干净基线和当前修复工作树都在 10 秒内复现了与第四轮全仓库日志完全一致**的
  `ProviderQuotaStateError: cannot read the shared Provider quota document ...: Permission denied`；
- 受控读/写压力测试显示：读进程可收到 `[Errno 13] Permission denied`，写进程可收到
  `[WinError 5] 拒绝访问`（临时文件 `os.replace` 失败）。

因此不按环境问题处理，也不擅自扩大本轮 auth 修改范围。

## 2. 根因

1. 普通 admission 读取 `provider_quota.json` 时直接 `Path.read_text()`（`_read_provider_quota_state`），
   没有持有 quota control lock，也没有针对 Windows 瞬态共享冲突重试。
2. 初始化/更新文档时使用临时文件 + `os.replace`（`_write_provider_quota_state`）。在 Windows 上，
   并发读取句柄与原子替换会互相造成 `PermissionError` / `Errno 13` / `WinError 5`。
3. 上述 `OSError` 直接转换为 `ProviderQuotaStateError` / `ProviderQuotaUnavailable`，admission/初始化
   循环没有回退重试；`test_explicit_gate_root_unifies_independent_runtime_roots` 因而在子进程结果中
   看到 `ProviderQuotaStateError` 并使断言失败。

## 3. 复现证据

证据根目录：`E:\_zcode_tmp\cnnc-auth-final-audit-20261217\`

| 项目 | 干净基线 `f18645d` | 当前修复工作树 |
|---|---|---|
| 测试节点单次隔离运行 | `quota-baseline-single.log`：1 passed | `quota-fix-single.log`：1 passed |
| 60 次并行隔离重复 | `quota-stress-baseline-summary.log`：60 passed / 0 failed | `quota-stress-fix-summary.log`：60 passed / 0 failed |
| 并发替换下精确测试复现 | `quota-exact-baseline/failure-2.log`：failed，同 round4 失败形态 | `quota-exact-fix/failure-1.log`：failed，同 round4 失败形态 |
| 受控 quota 读写压力 | `quota-race-baseline.log`：读 52–63 次错误、写 1639 次错误 | `quota-race-fix.log`：读 52–59 次错误、写 1665 次错误 |

精确复现日志中的失败形态（两棵树一致）：

```text
ProviderQuotaStateError: cannot read the shared Provider quota document ...\provider_quota.json
```

复现工具（审计临时文件，不在仓库内）：

- `reproduce_quota_test.py`：运行真实 pytest 节点，同时在 `provider_quota.json` 出现后并发原子替换
- `stress_quota_test.py`：只重复真实 pytest 节点（不加干预）
- `probe_quota_race.py`：独立进程反复读/写 quota 文档

## 4. 影响与处置

- 影响：Provider quota 初始化/admission 在并发替换文档时可能瞬时 fail-closed；模型调用可能被错误中断，
  但当前工作流把 `ProviderQuotaStateError` / `ProviderQuotaUnavailable` 分类为可重试，不会直接造成
  业务数据永久失败。全仓库测试层面表现为偶发唯一失败。
- 本轮处置：**不修改**该模块；仅登记并保留证据。生产工作树及该模块保持基线不变。
- 建议后续独立任务：对 Windows 瞬时共享冲突做有界重试（读取和 replace 两侧），或让读取与更新在
  quota control lock 下串行；补充确定性并发回归测试后单独评审。
