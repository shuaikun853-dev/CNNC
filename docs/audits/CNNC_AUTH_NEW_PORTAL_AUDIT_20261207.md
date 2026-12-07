# 中核新门户认证适配 — 代码审计（2026-12-07）

## 1. 范围

本次改动覆盖中核 2026-12-05 新门户后的认证层适配：

- 新门户 token 捕获、验证、发布、cURL 同步；
- 旧 SSO/TGC/OC 链路退出；
- Dashboard 重登/刷新 cURL/导入登录态；
- 日常 Chrome 本机扩展（token bridge）；
- 相关业务 401 路径的 fail-fast；
- 测试与文档。

审计对象是当前生产 checkout `cnnc-prod-runtime` 的未提交改动。审计结论以
本地工作区实测为准；GitHub 分支只包含本次认证相关改动，不包含工作区里既有的
“同款二分策略”等其他未提交改动。

## 2. 功能描述

### 2.1 新门户 token 捕获

`scripts/cnnc_auth_browser.py`

- `login` 不再等待旧 SSO `TGC`，改为读取 `one.cnncecp.com` 的 `token`
  cookie（及 localStorage 兜底），成功时 stdout 单行 `AT=<token>`；
- `--persistent`：使用 E 盘持久 Profile `runtime/cnnc_portal_browser`；
  已有 CDP 窗口则接管，没有则启动；捕获后**不关闭**窗口，用户可继续使用；
- Chrome 参数加 `--no-proxy-server`，避免 Veee 系统代理导致新门户
  `ERR_EMPTY_RESPONSE`；
- 持久模式只用 `one.cnncecp.com` 页面或新建 tab，不再劫持用户其它 tab；
- 临时模式保留一次性 Profile + 清理。

### 2.2 认证 provider

`scripts/cnnc_auth_core.py`

- `AT_PATTERN` 兼容新 token `AT-{WEB}:...`；
- `replace_token_fields()` 按 `token=` cookie / `access-token:` 头替换，
  取代旧 `AT-\d+-...` 全文件替换；
- `publish_manual_token()`：验证→写 state→同步 cURL→ledger，验证失败不写 state；
- `request_json_cnnc()` 认证失败 fail-fast：落 `SSO_LOGIN_REQUIRED`，不启动浏览器、
  不自动重试；
- `ensure_valid(allow_browser_refresh=False)` 供 Dashboard/定时 cURL 维护使用；
- `get_status().login_required` 纳入 `OC_NOT_CAPTURED` / `AT_VERIFY_FAILED`。

### 2.3 CLI 与 Dashboard

`scripts/cnnc_auth_refresh.py`

- `--login-and-recover --persistent`：启动/接管门户窗口，捕获 token 后发布；
- `--refresh-curl`：只验证当前 token 并同步 cURL，不弹浏览器；
- `--ensure`：只验证，不弹浏览器。

`app/dashboard_api.py`

- 重登端点改为 `--login-and-recover --persistent`；
- 新增 `POST /dashboard/api/cnnc-auth/import-token`：从当前浏览器粘贴 token，
  验证后发布并同步 cURL；
- import-token 只放行本机扩展的固定 `chrome-extension://...` Origin，其他
  POST 仍严格同源；
- token 长度手动校验，避免 Pydantic 422 回显敏感输入。

`app/static/dashboard`

- 状态文案改为“登录态失效，需要重新登录”；
- 新增“从当前浏览器导入登录态”的说明、输入框和按钮；
- 重登提示改为“窗口保持打开”。

### 2.4 本机 Chrome 扩展

`tools/cnnc_token_bridge_extension`

- 读取 `one.cnncecp.com` 的 `token` cookie；
- 仅 POST 到本机 `127.0.0.1:8765`；
- `chrome.cookies.onChanged` 自动导入；`onInstalled/onStartup` 兜底；
- 弹窗手动“抓取并导入”作为诊断/兜底；
- 不在 storage 保存 token 明文，只存 SHA-256 去重。

## 3. 审计发现

| ID | 级别 | 问题 | 状态 |
|---|---|---|---|
| A-01 | 高 | 旧 TGC/OC 登录链路已失效，重登必然超时 | 已修复：新 token 捕获 |
| A-02 | 高 | 旧 `AT-\d+-...` 正则无法同步新 token | 已修复：字段级替换 |
| A-03 | 高 | 业务 401 lazy refresh 仍会启动旧 harvest 浏览器 | 已修复：fail-fast |
| A-04 | 高 | Dashboard guard 拒绝扩展 Origin，导入 403 | 已修复：精确放行扩展 Origin |
| A-05 | 中 | Pydantic `max_length` 422 可能回显 token | 已修复：手动长度校验 |
| A-06 | 中 | 持久模式可能导航用户已有的非门户 tab | 已修复：只接管门户 tab/新建 |
| A-07 | 中 | `--refresh-curl`/`--ensure` 可能弹浏览器 | 已修复：`allow_browser_refresh=False` |
| A-08 | 中 | 旧 `cmd_harvest`/`refresh(force)` 死代码仍在 | 未删；新入口不再调用；见建议 |
| A-09 | 中 | 扩展目录含 `token`，被 `.gitignore *token*` 忽略 | 本次 `git add -f` 纳入；后续改名需换 ID |
| A-10 | 中 | 持久 Profile 含登录 cookie，无显式 ACL | 运行在 E 盘用户目录；建议收紧 ACL |
| A-11 | 低 | 持久 CDP 端口元数据陈旧/端口冲突 | 端口探活失败会重启动；文档提示 |
| A-12 | 低 | import 写 state 后 cURL 同步失败会返回 503 | 已知部分成功语义；建议后续拆分 |
| A-13 | 低 | 扩展自动导入无自动化 E2E | 弹窗已实测；建议补 Playwright 扩展测试 |
| A-14 | 信息 | 无 refresh token，8h TTL，账号级单会话 | 产品/运维约束，见文档 |

## 4. 本次修复的关键 bug

1. **业务 401 不再弹浏览器**：`request_json_cnnc` 与 detail worker 改为
   `SSO_LOGIN_REQUIRED` fail-fast；旧 `refresh` 仅保留测试/历史 seam。
2. **扩展导入 403**：`_guard_operator_action` 增加可选
   `extra_allowed_origins`，仅 import-token 放行固定扩展 ID。
3. **持久窗口不劫持 tab**：`_pick_portal_page` 只返回门户页；无门户页时新建 tab。
4. **token 输入不回显**：移除 Pydantic `max_length`，端点内手动 400。
5. **扩展启动兜底**：`onStartup` 强制再导入，Dashboard state 丢失后可自愈。
6. **刷新 cURL 不弹浏览器**：manual/自动 cURL 维护都走
   `ensure_valid(allow_browser_refresh=False)`。

## 5. 测试与验证

- 认证 + Dashboard pytest：**248 passed**
  - `test_cnnc_new_portal_auth.py`（新增）
  - `test_cnnc_auth_provider_autorenew.py`
  - `test_cnnc_auth_recover.py`
  - `test_cnnc_curl_refresh.py`
  - `test_cnnc_auth_write_amplification.py`
  - `test_cnnc_auth_browser_*`
  - `test_cnnc_login_autofill.py`
  - `test_dashboard_api.py`
- Dashboard JS：`ALL PASS`
- 实测：
  - 新门户受控登录：`RECOVERY_OK at=AT-{WEB*** curl_synced=3`
  - 持久窗口再次点击：`RECOVERY_OK`，无新登录/2FA，窗口保持；
  - 扩展导入：`source=browser-import`，`CNNC_AUTH_REFRESHED`；
  - `--refresh-curl`：`CURL_REFRESH_OK curl_synced=3/3`，无 Chrome 进程；
  - 扩展 Origin 导入：从 403 修复为业务 400（无效测试 token），真实导入 200。

## 6. 已知限制 / 未在本次修复

1. **无 refresh token**：登录响应 `expires_in=28800`（8h），但
   `refresh_token` 为空；到期需人工重登。账号级单会话：任何新登录会顶掉旧
   token，日常 Chrome 与自动化必须共用同一会话（扩展导入）。
2. **旧 harvest 死代码**：`cmd_harvest` 与 `refresh(force=True)` 仍存在，
   供旧测试/历史 CLI；生产新入口不调用。建议下一轮删除并清理对应测试。
3. **扩展路径被 gitignore**：本次强制 add；如果后续重命名目录，扩展 ID 会变，
   需同步 `_TOKEN_IMPORT_EXTENSION_ORIGINS` 并让用户重载扩展。
4. **持久 Profile 的 ACL/保留策略**：未显式收紧 ACL；不在现有 runtime
   retention 清理范围内；建议在部署脚本中加 user-only ACL 与备份说明。
5. **import 部分成功**：state 已写、cURL 同步失败时端点返回 503；下一次
   验证/导入会重试同步，但语义可再明确。

## 7. 部署与回滚

- 代码已在本机生产 checkout 生效；Dashboard 服务于 17:43:01 重启。
- 未提交前已运行上述测试；本审计随代码提交到 GitHub 分支。
- 回滚代码会恢复旧 SSO 流程（新门户不可用）；`data/*.bak_20261207171910`
  为 cURL 备份；旧 token 已失效，不建议回滚数据。
- 扩展为 Chrome 本地加载；移除扩展即可停止导入。

## 8. 建议的后续工作

1. 删除旧 `cmd_harvest`/`refresh`/`AT_COOKIE_RE` 死代码与对应测试；
2. 持久 Profile 目录增加 user-only ACL，并加入备份/清理白名单；
3. 扩展目录改名（如 `cnnc_auth_bridge_extension`）并重新生成/放行 ID，
   使其不再被 `*token*` 忽略；
4. 增加扩展 E2E（Playwright + unpacked extension）与 token 过期预警；
5. 向中核申请服务账号/长期 token，彻底消除 8h 人工重登。

## 9. 变更文件

- `app/dashboard_api.py`
- `app/services/incremental_audit_runtime.py`（仅认证失败 hunk；其余为既有未提交改动）
- `app/static/dashboard/app.js`
- `app/static/dashboard/index.html`
- `scripts/cnnc_auth_browser.py`
- `scripts/cnnc_auth_core.py`
- `scripts/cnnc_auth_refresh.py`
- `scripts/cnnc_login_autofill.py`
- `tests/test_cnnc_new_portal_auth.py`（新增）
- `tests/test_cnnc_auth_browser_harvest.py`
- `tests/test_cnnc_auth_browser_login_autofill.py`
- `tests/test_cnnc_auth_provider_autorenew.py`
- `tests/test_cnnc_auth_write_amplification.py`
- `tests/test_cnnc_login_autofill.py`
- `tests/test_dashboard_api.py`
- `tools/cnnc_token_bridge_extension/`（新增，force-add）
- `docs/audits/CNNC_AUTH_NEW_PORTAL_AUDIT_20261207.md`（本文件）
