# 中核 cURL 法定工作日定时维护

## 范围与时间
- 独立维护任务 `CNNC-CurlRefresh-1800`，每天北京时间 18:00 唤醒，由年度日历过滤中国法定非工作日；周末调休补班照常执行。它不运行任何业务步骤。
- 仅维护 `data/latest_cnnc_query.curl`、`data/detail_request.curl`、`data/cnnc_biaozhun.curl`。不读取、修改 SaaS 或招商局认证，也不审批、驳回、建采集任务、推送或执行 SQL。
- 复用 `run_curl_refresh(trigger="scheduled-1800")`：先只读核验当前 AT，有效则只同步陈旧模板；明确认证拒绝才按现有冷却和预算刷新。不每晚强制更换有效 AT，不自动登录，不绕过验证码、WAF 或权限限制。
- 复用 `.cnnc_login_recovery.lock` 和 provider 发布锁，严格核验全部期望 cURL；忙锁、登录失效或部分同步均保留真实非零退出码，不自动重跑。

## 法定工作日日历
日历是版本控制内的 `scripts/cnnc_workday_calendar.json`，来源为[国务院办公厅 2026 年节假日安排通知](https://www.gov.cn/zhengce/zhengceku/202511/content_7047091.htm)。`holidays` 包含全部放假日，`makeup_workdays` 包含周末补班日，优先于通常的周一至周五规则。

当前只配置已核对的 2026 年；其他年份、缺文件、JSON 错误、跨年日期、重复或冲突日期均 fail-closed，返回 `WORKDAY_CALENDAR_UNAVAILABLE` / exit 6，不碰认证文件。新年度必须根据正式通知补齐年度记录、核对全部放假/补班日并跑回归后发布，不爬网页猜测新日历。CLI 使用 `Asia/Shanghai`；安装器拒绝非 `China Standard Time` 系统时区，不擅自修改系统时区。

## 只读预览
```powershell
# 只显示注册计划，不注册或启动任务，不触碰认证文件。
& E:\.A中核运维\cnnc-prod-runtime\scripts\register_cnnc_curl_refresh_task.ps1 -Preview -RepoRoot E:\.A中核运维\cnnc-prod-runtime
# 只显示本次命令、日志目录及有界时限，不启动 Python。
& E:\.A中核运维\cnnc-prod-runtime\scripts\run_cnnc_curl_refresh_scheduled.ps1 -Preview -RepoRoot E:\.A中核运维\cnnc-prod-runtime
# 日历和当前时段计划，零认证读取/写入、零网络、零浏览器。
& E:\Python314\python.exe -B -X utf8 E:\.A中核运维\cnnc-prod-runtime\scripts\cnnc_auth_refresh.py --scheduled-refresh-curl --preview
```

## 发布与启用
代码开发、生产发布、注册和自然运行验收分别报告。修改认证文件或注册前，先用中文说明：后续运行可能更新中核 AT 状态、认证台账、3 份 cURL 及其既有备份/结果工件，然后等待用户确认。开发授权不等于启用或即时刷新授权。

用户确认准确生产目录、任务名和影响范围后，才允许在已发布的生产目录运行安装器 `-Apply`。默认和 `-Preview` 零 Scheduler 写入；`-WhatIf` 不注册。安装器只注册这一任务，不 `Start-ScheduledTask`，不动业务调度器。若注册时已到 18:00，则首个 trigger 在次日 18:00，不补跑当天。

单个 Daily trigger 覆盖所有星期，再由 CLI 校验法定工作日；`IgnoreNew` 丢弃重叠唤醒，不补跑错过的时刻。任务使用当前用户 `Interactive` / `Limited`，依赖机器在线且该用户已登录；登录态失效需要人工恢复。PowerShell 与 child 均隐藏窗口，认证总预算 240 秒、Python child 硬上限 300 秒、Scheduler 上限 6 分钟；CLI 只在上海时间 18 点时段执行，其他时段跳过。

## 结果与验收
- 脱敏日志：`runtime/cnnc_curl_refresh/logs/YYYY-MM-DD.log`；认证结果复用 `data/cnnc_curl_refresh_result.json`。成功须同时满足 `trigger=scheduled-1800`、正确业务日期、`outcome=CURL_REFRESH_OK`、`curl_expected=curl_synced=3`、无失败文件；只见 exit 0 可能是非工作日/非时段跳过，不算刷新验收。
- exit 1 为认证错误，2 为需要人工登录，4 为同步不完整，5 为维护锁忙，6 为日历/时钟/认证物理路径问题；child 超时 124、日志写入失败 74 均不冒充成功。
- 正式注册后只读核对 Daily 18:00 trigger、Action、生产目录、`IgnoreNew`、6 分钟限时及无 catch-up；等待自然工作日运行，不人工启动制造验收。
- 所有可写目录、TEMP/TMP、Python/包缓存和日志在 E 盘；两个入口的只读物理路径校验包括最终日志及已有祖先，允许绝对目标 E→E junction，拒绝 E→C、相对目标和未知 reparse，先验证再写盘。相对链接需改为可核验的 E 盘绝对目标后使用。Python 定时入口亦在操作前校验认证状态、台账、cURL、锁、暂停状态和结果文件的物理目标。runner 在调用共用 process host 和任何 child 前设置 E 盘环境；预览在设置环境和建目录前退出。回归只用临时认证状态、fake verify/harvest 和 in-memory Scheduler，不刷新真实凭证、不注册真实任务。
