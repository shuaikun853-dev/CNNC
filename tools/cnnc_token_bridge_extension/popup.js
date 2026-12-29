const statusEl = document.getElementById("status");

function show(result) {
  if (!result) {
    statusEl.textContent = "失败：扩展后台没有返回结果";
    return;
  }
  if (result.ok) {
    statusEl.textContent = result.skipped
      ? "已导入过这个 token，无需重复导入。"
      : "成功：已导入 Dashboard 并同步 cURL。";
    return;
  }
  const parts = ["失败"];
  if (result.reason) parts.push("reason=" + result.reason);
  if (result.httpStatus) parts.push("http=" + result.httpStatus);
  if (result.tokenFound === false) parts.push("没有找到 token cookie");
  if (result.detail) parts.push("detail=" + result.detail);
  statusEl.textContent = parts.join("\n");
}

document.getElementById("capture").addEventListener("click", async () => {
  statusEl.textContent = "正在抓取/导入…";
  try {
    const result = await chrome.runtime.sendMessage({ type: "capture", force: true });
    show(result);
  } catch (e) {
    statusEl.textContent = "扩展后台通信失败：" + (e && e.message ? e.message : String(e));
  }
});

document.getElementById("open").addEventListener("click", () => {
  chrome.tabs.create({ url: "https://one.cnncecp.com/cnnc-web/" });
});
