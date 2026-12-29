# CNNC Token Bridge（本机 Chrome 扩展）

用途：在**你日常运行的 Chrome** 里读取 `one.cnncecp.com` 的 `token` cookie，
POST 到本机 Dashboard（`127.0.0.1:8765`），让自动化和你当前浏览器共用同一个
登录态。**不新开浏览器窗口、不新登录、不关闭你的页面。**

## 安装（一次性）

1. Chrome 地址栏打开 `chrome://extensions/`
2. 右上角打开“开发者模式”
3. 点“加载已解压的扩展程序”
4. 选择目录：
   `E:\.A中核运维\cnnc-prod-runtime\tools\cnnc_token_bridge_extension`
5. 可把它固定到工具栏。

## 使用

- 在**日常 Chrome**里打开/登录中核门户。
- 登录成功、token cookie 写入时，扩展会自动把 token 导入 Dashboard。
- 也可以点扩展图标：会在当前 Chrome 打开一个门户 tab（不是新窗口），并尝试
  抓取当前 token。
- Dashboard 的“CNNC 认证”状态会变成正常；3 个 cURL 自动同步。
- 你的门户页面不会关闭。

## 安全边界

- 只读取 `one.cnncecp.com` 的 `token` cookie；
- 只发送到 `http://127.0.0.1:8765`（本机 Dashboard），不访问任何外部地址；
- 不在浏览器 storage 中保存 token 明文，只保存 SHA-256 用于去重；
- 不注入页面、不修改页面、不点击/提交；
- 卸载扩展即停止。

## 注意

- 中核是账号级单会话：这个扩展让你日常 Chrome 和自动化共用**同一个 token**，
  所以不会互顶；但如果你在第三个浏览器再登录，仍会顶掉当前会话。
- token 8 小时到期后，在当前 Chrome 重新登录一次，扩展会自动重新导入。
- Dashboard 必须在本机运行（`http://127.0.0.1:8765`）。
