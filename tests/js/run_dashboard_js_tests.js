"use strict";
// Dashboard 前端轮询控制器行为测试(node 直跑,零依赖、无 DOM)。
// 覆盖 Independent Review Fix Round 1:
//   P2-1  304 也是成功同步(不重渲染、不误显"最后同步 X 分钟前");
//   P2-2  页面 hidden 真暂停(clearTimeout + 不再注册),visible 立即补刷;
//         在途 poll 去重,人工刷新不产生重复轮询链。
// 覆盖 Independent Review Fix Round 2:
//   P3    恢复时间线 signature 的安全渲染(safeProgressText)。
// 覆盖 SaaS Flow Diagnostic Review Fix Round 1:
//   P1-4  SaaS Flow 独立轮询生命周期:summary 连续 304 仍按 ~60s 周期刷新;
//         hidden 停止、visible 立即补刷;与 summary ETag/304 生命周期解耦。
// 覆盖 Dashboard Auth/Timezone/Closeout 修复(2026-09-02):
//   TZ    fmtShanghaiDateTime 按 Asia/Shanghai 展示 UTC ISO(不做 +8 算术);
//   CNNC  fetch 8s 超时(AbortController)→ 失败文案 → inFlight 释放 →
//         poller 继续排程 → 下次恢复;在途去重无双链;poller 兜底 catch 防断链;
//   CACHE index.html 磁盘契约(不手写 ?v=,版本由服务端 mtime 注入);
//   CLOSE closeoutRunning 统一权威:applyCloseoutRunningOverlay /
//         computeCloseoutBackendRunning / 收口按钮两态幂等 / summary 重刷不覆盖。
// 覆盖 Review Fix Round 2 Round 2(2026-09-02):P1-1/P1-2/P2-2 前端同源谓词
//   isCloseoutWriter(与后端 _closeout_writer_active 同语义:tick/harvest-only/
//   drain-only 持锁或 command 缺失都不算收口)、closeoutWriterRunning 并入
//   closeoutUIRunning、hydration 未见 settle 前按钮不得可点(summarySeen/
//   actionsSeen)、/api/actions 顶层 business_date 服务端权威兜底
//   (resolveCloseoutActionsDate)、index.html 静态初始态契约。
// 覆盖 Review Fix Round 3(2026-09-03):
//   P2-1  updateCloseoutUI 最高优先级 opsUnavailable 四态:operator-context
//         引导失败 → 按钮 disabled"操作台不可用",不再出现可点"立即收口";
//   P2-2  pollDelay 上海时区 closeout 监视窗口 [17:55, 20:35](含两端):窗口内
//         未 finalized 即使 idle 也 5s 轮询(显式 Asia/Shanghai 换算,不依赖本地
//         时区);writer active / computed_pending 判定优先级不变,finalized 恢复 idle。
// 覆盖 Independent Review Fix Round 2(2026-09-04):P1 rebuild 本地降级门
//   rebuildOutcomeAdmitsLocalSupersede:仅确认的重建成功 outcome + 有效
//   new_remote_job_id 才本地降级 SUPERSEDED/武装自动切换;REBUILD_REJECTED
//   (含 TASK_NAME_CONFLICT 候选名形状)零 mutate、不武装。
// 覆盖 Production Identity(2026-09-04):
//   PI    piStatusText/piStatusWord/piWorkingTreeText 纯文案 seam
//   (与后端 comparison.version_status / dirty.classification 枚举一一对应)。
// 被测对象:app/static/dashboard/app.js 暴露的 createPollController /
// createSaasFlowPoller / safeProgressText / fmtShanghaiDateTime /
// createCnncAuthFetcher / computeCloseoutBackendRunning / applyCloseoutRunningOverlay /
// isCloseoutWriter / resolveCloseoutActionsDate / pollDelay / inCloseoutWatchWindow /
// cnncAuthView(2026-09-10 重新登录入口常驻 + login_required 自动展开 + 手动恢复文案)。
const path = require("path");

// R2 Case 22:renderCnncAuth 前端测试需要的最小 document stub,必须在 require
// app.js 之前设置。按选择器缓存同一假元素(测试要断言 renderCnncAuth 写入的
// display),未知选择器返回 null;其他测试不用 document,不受影响。
// fix06: the visible #closeout-btn is removed; #force-closeout-btn is the
// mutable button object whose four independent states remain under test.
// 2026-09-10:#cnnc-auth-login 初始 style 为空(index.html 不再 display:none,
// 重新登录入口常驻);#cnnc-auth 返回可变 details 对象(自动展开断言)。
const cnncFakeElements = new Map();
const cnncKnownSelectors = new Set(["#cnnc-auth", "#cnnc-auth-chips", "#cnnc-auth-meta", "#cnnc-auth-login", "#force-closeout-btn", "#local-fallback-counts", "#local-fallback-reasons", "#local-fallback-sites", "#local-fallback-links"]);
global.document = {
  addEventListener() {},
  querySelector(sel) {
    if (!cnncKnownSelectors.has(sel)) return null;
    if (!cnncFakeElements.has(sel)) {
      cnncFakeElements.set(sel, sel === "#cnnc-auth-login"
        ? { style: {} }
        : sel === "#cnnc-auth"
          ? { open: false }
          : sel === "#force-closeout-btn"
            ? { textContent: "强制收口", disabled: false, dataset: {}, style: {} }
            : { textContent: "" });
    }
    return cnncFakeElements.get(sel);
  },
};

const { createPollController, createSaasFlowPoller, safeProgressText, sfPartialNotice,
        sfTreeHtml, sfGrowthText, sfCoverageText, jobProgressCell, progressDetail, outputDisplayName,
        drawerActionAvailability,
        createActionClient, actionOutcomeText, renderCnncAuth, cnncAuthView, cnncStatusText,
        isValidEarlyDownloadUrl, earlyExportSucceeded,
        cnncLoginNoticeText, cnncCurlRefreshNoticeText,
        createLiveSyncController, liveFactsView, sfDelayMs,
        fmtShanghaiDateTime, createCnncAuthFetcher, computeCloseoutBackendRunning,
        applyCloseoutRunningOverlay, isCloseoutWriter, resolveCloseoutActionsDate,
        updateCloseoutUI, pollDelay, inCloseoutWatchWindow, _setCloseoutStateForTest,
        forceCloseoutAvailability,
        businessDateFromSearch, datedApiPath,
        armRebuildDrawerSwitch, resolveRebuildDrawerSwitch,
        rebuildOutcomeAdmitsLocalSupersede,
        remoteJobDiagnosticView,
        cpStatusCn, cpStatusPill, cpRowMatchesFilter, cpSortRows,
        piStatusText, piStatusWord, piWorkingTreeText,
        localFallbackView, renderLocalFallback, performanceView } = require(
  path.join(__dirname, "..", "..", "app", "static", "dashboard", "app.js"));

let failed = 0;
function check(name, cond, detail) {
  if (cond) {
    console.log("ok - " + name);
  } else {
    failed += 1;
    console.error("FAIL - " + name + (detail === undefined ? "" : " :: " + String(detail)));
  }
}
const flush = () => new Promise((resolve) => setImmediate(resolve));

function test_performance_view_seams() {
  const missing = performanceView(null);
  check("perf: missing -> 暂无数据", missing.bottleneck.includes("暂无数据"));
  const view = performanceView({
    bottleneck: { text: "主要等待人工处理" }, scopes: { day: "当日" },
    closeout: {
      single: { available: true, elapsed_seconds: 12.5, outcome: "COMPLETED", passes: 2 },
      daily: { available: true, elapsed_seconds: 30, count: 2 },
    },
    excel: {
      available: true,
      latest: { available: true, outcome: "published", excel_generate_ms: 100, excel_save_publish_ms: 40, manifest_generate_validate_ms: 20 },
      day: { available: true, stages: {
        excel_generate_ms: { count: 1, sum_ms: 100 },
        excel_save_publish_ms: { count: 1, sum_ms: 40 },
        manifest_generate_validate_ms: { count: 1, sum_ms: 20 },
      } },
    },
    waits: {
      latest_tick: {
        active_aggregation_wait: { available: true, rows: 0, max_ms: 0 },
        eligible_to_submit_wait: { available: true, rows: 2, max_ms: 120 },
        oldest_pending_age_seconds: 0,
        flush_reason_detail: [{ label: "同 tick 立即提交（新策略）", count: 1 }],
      },
      delayed_submit: { available: true, text: "最近一次 tick 未因聚合策略或预算不足延迟提交。" },
      day_from_db: {
        eligible_to_submit_wait_seconds: { available: true, avg: 5, p95: 8, max: 9 },
        oldest_pending_wait_seconds: 0, pending_rows: 0, pending_rows_missing_anchor: 0,
      },
    },
    manual_blockers: {
      summary: "冻结快照内人工阻塞 13 条；运行级另有范围外残留 4 个。",
      groups: [
        { label: "远端任务已结束但未找到精确 SQL 结果（无价格行）", reason_code: "REMOTE_TASK_NO_SQL_RESULT", count: 12, scope: "frozen_snapshot" },
        { label: "远端任务需人工（无错误文本）", reason_code: "REMOTE_MANUAL_NO_ERROR", count: 4, scope: "excluded_out_of_scope" },
      ],
    },
    excel_output: {
      available: true, has_excel: false, finalized: false, summary_text: "13 条必爬行采集终态失败/需人工",
      code: "CRAWL_TERMINAL",
    },
    model: {
      available: true, requests: 4, success: 2, failed: 2, avg_concurrency: 1.5,
      avg_concurrency_window: 0.75, peak_inflight: 2, qps: 3, qps_window: 1.5,
      configured: { effective_concurrency: 256 }, concurrency: { configured_cap: 256 },
      latest_tick: { model_max_inflight: 7 },
      latency_ms: { available: true, p50_ms: 10, p95_ms: 20, p99_ms: 30 },
      slot_wait_ms: { available: true, p95_ms: 20, max_ms: 30 }, rate_limited: 1, retried_calls: 1, timeouts: 0,
    },
    detail: { available: true, processed: 1, success_rate: 1, response_ms: { available: true, p95_ms: 5 } },
    auth: { available: true, auto_refresh_success: 1, recovery_counts: { auto: 1, manual: 2, unknown: 3, total: 6 }, manual_login_required_events: 0, auth_exception_events: 1 },
    zhaoshang: { available: true, created_tasks: 2, avg_task_size: 3, unfinished_tasks: 0, remote_errors: 0, queue_wait_seconds: { available: false } },
    sqlite: { available: true, latest_command: { tx_count: 10, commit_ms_avg: 0.5, lock_wait_ms_max: 0.1, busy_count: 0 } },
    business: { total_products: 10, processed: 9, backlog: 1, run_level_backlog: 5, backlog_scope: { basis: "frozen_snapshot" } },
  });
  check("perf: bottleneck text", view.bottleneck === "主要等待人工处理");
  const byLabel = Object.fromEntries(view.rows.map((r) => [r.label, r.value]));
  check("perf: configured cap / local dispatched peak / client overlap peak are distinct",
    byLabel["模型：配置并发上限（产品硬上限，非实际在途）"] === "256" &&
    byLabel["模型：本 tick 本地已派发未结算峰值（非服务商并发）"] === "7" &&
    byLabel["模型：客户端日志估算 HTTP 区间重叠峰值（非服务商并发）"] === "2");
  check("perf: client avg in-flight active/whole window", byLabel["模型：客户端日志估算平均在途（活跃时段 / 全时段）"] === "1.5 / 0.75");
  check("perf: active and whole-window QPS both explicit", byLabel["模型：完成吞吐 QPS（活跃时段 / 全时段）"] === "3 / 1.5 次/秒");
  check("perf: concurrency caveat is rendered", (byLabel["模型并发口径"] || "").includes("服务商侧真实并发=未知"));
  check("perf: zero is 0", byLabel["模型：429 / 重试 / 超时"] === "1 / 1 / 0");
  check("perf: slot wait P95/max", byLabel["模型：槽位等待 P95 / 最大（客户端 gate）"] === "20 / 30 毫秒");
  check("perf: single closeout elapsed", byLabel["收口：最近一次耗时（秒）"] === "12.5 秒（COMPLETED）");
  check("perf: daily cumulative closeout", byLabel["收口：当日累计耗时（秒） / 次数"] === "30 秒 / 2 次");
  check("perf: excel generate/save-publish latest", byLabel["Excel：最近一次生成 / 保存发布（毫秒）"] === "100 / 40 毫秒");
  check("perf: manifest generate+validate latest", byLabel["清单：最近一次生成+校验（毫秒）"] === "20");
  check("perf: excel day cumulative", byLabel["Excel：当日累计生成 / 保存发布 / 清单校验"] === "100 毫秒（1 次） / 40 毫秒（1 次） / 20 毫秒（1 次）");
  check("perf: active aggregation vs eligible->submit max", byLabel["等待：活跃聚合 / 资格→提交（最近 tick，最大毫秒）"] === "0 / 120 毫秒");
  check("perf: day eligible->submit distribution", byLabel["等待：资格→提交（当日已提交 平均 / P95 / 最大，秒）"] === "5 / 8 / 9");
  check("perf: oldest pending tick/live", byLabel["等待：最老待提交（最近 tick / 实时，秒）"] === "0 / 0");
  check("perf: delayed-submit reason text", byLabel["延迟提交：原因"].includes("未因聚合策略或预算不足延迟提交"));
  check("perf: auth recovery auto/manual/unknown", byLabel["认证：自动恢复 / 人工重登恢复 / 来源未知（今日）"] === "1 / 2 / 3");
  check("perf: manual blocker grouping by reason and scope",
    byLabel["人工阻塞：远端任务已结束但未找到精确 SQL 结果（无价格行）（计入权威收口）"] === "12 项" &&
    byLabel["人工阻塞：远端任务需人工（无错误文本）（范围外，不计入）"] === "4 项");
  const overlapView = performanceView({
    manual_blockers: {
      summary: "冻结快照内人工阻塞 1 条；范围内 MANUAL_REQUIRED 任务 1 个，影响业务行 17 条，其中待采集行被其阻塞 17 条；权威 final.pending=17。",
      groups: [{
        label: "远端任务需人工", reason_code: "REMOTE_MANUAL_OTHER", count: 1,
        scope: "deduplicated_overlap", affected_business_rows: 17,
      }],
    },
  });
  const overlapLabels = Object.fromEntries(overlapView.rows.map((r) => [r.label, r.value]));
  check("perf: job86 manual overlap is shown as manual, not out-of-scope",
    overlapLabels["人工阻塞：远端任务需人工（与采集重叠，只计一次）"] === "1 项，影响 17 条业务行" &&
    overlapLabels["人工阻塞：口径"].includes("影响业务行 17 条") &&
    overlapLabels["人工阻塞：口径"].includes("final.pending=17") &&
    !Object.keys(overlapLabels).some((key) => key.includes("范围外，不计入")));
  const idleReasonView = performanceView({
    waits: {
      latest_tick: {
        active_aggregation_wait: { available: true, rows: 0, max_ms: 0 },
        eligible_to_submit_wait: { available: true, rows: 0, max_ms: 0 },
        oldest_pending_age_seconds: 0, flush_events: 0, flushed_members: 0,
        flush_reason_detail: null,
      },
      delayed_submit: { available: true, text: "最近一次 tick 未因聚合策略或预算不足延迟提交。" },
    },
  });
  const idleLabels = Object.keys(Object.fromEntries(idleReasonView.rows.map((r) => [r.label, r.value])));
  check("perf: idle latest tick does not inherit or render prior flush reasons",
    !idleLabels.includes("等待：最近 tick 冲刷原因"));
  const newReasonView = performanceView({
    waits: {
      latest_tick: {
        active_aggregation_wait: { available: true, rows: 0, max_ms: 0 },
        eligible_to_submit_wait: { available: true, rows: 2, max_ms: 100 },
        oldest_pending_age_seconds: 0,
        flush_reason_detail: [{ label: "同 tick 立即提交（新策略）", count: 1 }],
      },
    },
  });
  const newReasonLabels = Object.fromEntries(newReasonView.rows.map((r) => [r.label, r.value]));
  check("perf: latest tick renders only the current flush reason",
    newReasonLabels["等待：最近 tick 冲刷原因"] === "同 tick 立即提交（新策略）×1");
  check("perf: direct reason no Excel", byLabel["无 Excel：直接原因"] === "13 条必爬行采集终态失败/需人工");
  check("perf: final excel flags", byLabel["最终 Excel：已生成 / 已收口"] === "否 / 否");
  check("perf: unknown queue wait", byLabel["招商局：平均排队等待（秒）"] === "暂无数据");
  const zeros = performanceView({ model: {
    available: true, requests: 0, success: 0, failed: 0,
    slot_wait_ms: { available: false }, configured: { effective_concurrency: 256 }, latest_tick: {},
  } });
  const zr = Object.fromEntries(zeros.rows.map((r) => [r.label, r.value]));
  check("perf: zero requests stays 0", zr["模型：当日请求 / 成功 / 失败"] === "0 / 0 / 0");
  check("perf: zero/deferred waits are rendered as real zero when present", zr["模型：429 / 重试 / 超时"] === "暂无数据 / 暂无数据 / 暂无数据");
  check("perf: unknown slot wait is 暂无数据", zr["模型：槽位等待 P95 / 最大（客户端 gate）"] === "暂无数据");
  check("perf: active+whole QPS label is explicit", !!zr["模型：完成吞吐 QPS（活跃时段 / 全时段）"]);
  check("perf: missing timings stay 暂无数据, not 0",
    zr["收口：最近一次耗时（秒）"] === "暂无数据" &&
    zr["收口：当日累计耗时（秒） / 次数"] === "暂无数据" &&
    zr["Excel：最近一次生成 / 保存发布（毫秒）"] === "暂无数据" &&
    zr["清单：最近一次生成+校验（毫秒）"] === "暂无数据" &&
    zr["延迟提交：原因"].includes("暂无数据") &&
    zr["无 Excel：直接原因"] === "暂无数据");
  const reused = performanceView({
    excel: { latest: { available: true, outcome: "reused", excel_generate_ms: null, excel_save_publish_ms: null, manifest_generate_validate_ms: 5 } },
  });
  const reusedMap = Object.fromEntries(reused.rows.map((r) => [r.label, r.value]));
  check("perf: reused Excel is not reported as zero generation",
    reusedMap["Excel：最近一次生成 / 保存发布（毫秒）"].includes("复用已有 Excel") &&
    reusedMap["清单：最近一次生成+校验（毫秒）"] === "5");
  const legacyAuth = performanceView({ auth: { available: true, auto_refresh_success: 3 } });
  const legacyMap = Object.fromEntries(legacyAuth.rows.map((r) => [r.label, r.value]));
  check("perf: legacy auth total without provenance is labelled unknown",
    legacyMap["认证：自动恢复 / 人工重登恢复 / 来源未知（今日）"] === "暂无数据 / 暂无数据 / 3（旧字段合计，来源未分）");
}

function test_remote_job_diagnostic_view() {
  const manual = remoteJobDiagnosticView({
    state: "MANUAL_REQUIRED",
    updated_at: "2026-09-20T05:00:00+00:00",
    diagnostic: {
      stage: "提优确认", classification: "PriorityScopeSafetyError",
      reason: "task_status changed during priority update",
      note: "该异常来自 priority 确认阶段，不代表远端爬虫失败。",
      next_action: "等待 exact terminal proof",
    },
  });
  check("drawer diagnostic:MANUAL 展示具体 priority 原因",
    manual.html.includes("错误阶段") && manual.html.includes("PriorityScopeSafetyError") &&
    manual.html.includes("task_status changed during priority update") &&
    manual.note.includes("不代表远端爬虫失败"));

  const unknown = remoteJobDiagnosticView({
    state: "SUBMIT_UNKNOWN",
    diagnostic: {
      stage: "远端提交", classification: "提交结果待确认", reason: "socket timeout",
      reconcile_attempts: 1, reconcile_threshold: 4,
      last_reconcile_diagnostic: "exact task not found yet",
      last_reconcile_at: "2026-09-20T05:10:00+00:00",
      next_action: "继续 exact reconcile",
    },
  });
  check("drawer diagnostic:SUBMIT_UNKNOWN 展示原因、1/4 与最近对账",
    unknown.html.includes("socket timeout") && unknown.html.includes("1 / 4") &&
    unknown.html.includes("exact task not found yet") && unknown.html.includes("继续 exact reconcile"));

  const lost = remoteJobDiagnosticView({ state: "SUBMIT_UNKNOWN", diagnostic: {} });
  check("drawer diagnostic:历史缺失不编造原因",
    lost.html.includes("原始提交诊断不可恢复"));
}

function test_local_fallback_visible_metrics() {
  const html = require("fs").readFileSync(
    path.join(__dirname, "..", "..", "app", "static", "dashboard", "index.html"), "utf-8");
  check("本地兜底 DOM hook 存在", html.includes('id="local-fallback-counts"') &&
    html.includes('id="local-fallback-reasons"') && html.includes('id="local-fallback-sites"') &&
    html.includes('id="local-fallback-links"'));
  const data = {
    pending: 2, running: 1, success: 3, remote_success: 1, failed: 1,
    reasons: { PEAK_3M: 3, AFTER_1800: 1 },
    sites: { qstbg: { pending: 1, running: 0, success: 2, remote_success: 1, failed: 0 } },
    links: [{ mall_key: "qstbg", exact_url: "https://www.qstbg.com/gd/detail.do?goods_id=1", state: "SUCCESS", source: "本地兜底:qstbg" }],
  };
  renderLocalFallback(data);
  check("本地兜底计数可见", cnncFakeElements.get("#local-fallback-counts").textContent ===
    "待处理 2 · 运行中 1 · 本地成功 3 · 远端抢先 1 · 失败 1");
  check("本地兜底原因可见", cnncFakeElements.get("#local-fallback-reasons").textContent.includes("PEAK_3M 3"));
  check("本地兜底商城可见", cnncFakeElements.get("#local-fallback-sites").textContent.includes("qstbg 待处理 1"));
  check("本地兜底逐链接来源可见", cnncFakeElements.get("#local-fallback-links").textContent.includes("本地兜底:qstbg") &&
    cnncFakeElements.get("#local-fallback-links").textContent.includes("goods_id=1"));
  check("本地兜底缺失数据安全", localFallbackView(null).counts.includes("待处理 0"));
}

function makeClock() {
  const timers = new Map();
  let nextId = 1;
  let now = 0;
  return {
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.set(id, { fn, at: now + ms });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    pending: () => timers.size,
    now: () => now,
    delays: () => Array.from(timers.values()).map((t) => t.at - now),
    advance(ms) {
      const end = now + ms;
      for (;;) {
        let bestId = null;
        let bestAt = Infinity;
        for (const [id, t] of timers) {
          if (t.at <= end && t.at < bestAt) { bestId = id; bestAt = t.at; }
        }
        if (bestId === null) break;
        const t = timers.get(bestId);
        timers.delete(bestId);
        now = Math.max(now, t.at);
        t.fn();
      }
      now = end;
    },
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function makeHarness() {
  const clock = makeClock();
  const polls = [];
  const counters = { poll: 0, sync: 0, content: 0, offline: 0 };
  let visible = true;
  const deps = {
    visible: () => visible,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    delay: () => 5000,
    retryDelay: 10000,
    poll: () => { counters.poll += 1; const d = deferred(); polls.push(d); return d.promise; },
    onSync: () => { counters.sync += 1; },
    onContent: () => { counters.content += 1; },
    onOffline: () => { counters.offline += 1; },
  };
  return { clock, polls, counters, deps, setVisible: (v) => { visible = v; } };
}

async function test_304_keeps_sync_fresh_without_rerender() {
  const h = makeHarness();
  const ctl = createPollController(h.deps);
  ctl.run();
  await h.polls[0].resolve({ status: 200, payload: { generated_at: "t0" } });
  await flush();
  check("P2-1 首次 200 渲染一次内容并记一次成功同步",
        h.counters.content === 1 && h.counters.sync === 1, JSON.stringify(h.counters));
  for (let i = 0; i < 3; i += 1) {
    h.clock.advance(5000);  // 到点触发下一次轮询
    await h.polls[h.polls.length - 1].resolve({ status: 304 });
    await flush();
  }
  check("P2-1 连续 304 不重复渲染内容", h.counters.content === 1, JSON.stringify(h.counters));
  check("P2-1 连续 304 每次都记成功同步", h.counters.sync === 4, JSON.stringify(h.counters));
  check("P2-1 304 后继续排程且只有一条链", h.clock.pending() === 1 && h.counters.poll === 4);
}

async function test_hidden_pauses_and_visible_resumes() {
  const h = makeHarness();
  const ctl = createPollController(h.deps);
  ctl.run();
  await h.polls[0].resolve({ status: 200, payload: { generated_at: "t0" } });
  await flush();
  check("P2-2 可见时排程下一次轮询", h.clock.pending() === 1);
  h.setVisible(false);
  ctl.onHidden();  // 模拟 visibilitychange → hidden
  check("P2-2 hidden 清除待触发 timer", h.clock.pending() === 0);
  h.clock.advance(600000);
  check("P2-2 hidden 期间不再发起轮询", h.counters.poll === 1, JSON.stringify(h.counters));
  h.setVisible(true);
  ctl.onVisible();  // 模拟 visibilitychange → visible
  check("P2-2 回到前台立即补刷", h.counters.poll === 2);
  await h.polls[1].resolve({ status: 304 });
  await flush();
}

async function test_schedule_refuses_when_hidden() {
  const h = makeHarness();
  h.setVisible(false);
  const ctl = createPollController(h.deps);
  ctl.run();
  await h.polls[0].resolve({ status: 200, payload: { generated_at: "t0" } });
  await flush();
  check("P2-2 隐藏状态下收到 200 后不注册下一次 timer", h.clock.pending() === 0);
  h.clock.advance(600000);
  check("P2-2 隐藏状态下不继续轮询", h.counters.poll === 1);
}

async function test_no_duplicate_poll_chains() {
  const h = makeHarness();
  const ctl = createPollController(h.deps);
  ctl.run();
  ctl.run();  // 在途时重复触发(等价人工刷新连点)
  await flush();
  check("P2-2 在途 poll 去重", h.counters.poll === 1, JSON.stringify(h.counters));
  await h.polls[0].resolve({ status: 200, payload: { generated_at: "t0" } });
  await flush();
  check("P2-2 完成后仅排程一条链", h.clock.pending() === 1);
  ctl.run();  // 有 pending timer 时人工刷新
  await flush();
  check("P2-2 人工刷新立即发起一次轮询", h.counters.poll === 2);
  await h.polls[1].resolve({ status: 200, payload: { generated_at: "t1" } });
  await flush();
  check("P2-2 人工刷新后仍只有一条排程链", h.clock.pending() === 1);
  h.clock.advance(5000);
  check("P2-2 到点只发起一次轮询", h.counters.poll === 3);
}

async function test_offline_retry_then_recover() {
  const h = makeHarness();
  const ctl = createPollController(h.deps);
  ctl.run();
  h.polls[0].reject(new Error("network down"));
  await flush();
  check("P2-1 失败进入 offline 且不记成功同步",
        h.counters.offline === 1 && h.counters.sync === 0, JSON.stringify(h.counters));
  check("P2-1 失败后排重试 timer", h.clock.pending() === 1);
  h.clock.advance(10000);
  await h.polls[1].resolve({ status: 200, payload: { generated_at: "t1" } });
  await flush();
  check("P2-1 重试成功恢复内容与同步",
        h.counters.content === 1 && h.counters.sync === 1 && h.counters.offline === 1);
}

function test_safe_progress_text() {
  check("P3 正常 signature 渲染 45/120", safeProgressText([120, 75, 0, 0, 0, 45]) === "45/120",
        safeProgressText([120, 75, 0, 0, 0, 45]));
  const evil = safeProgressText(["<img src=x onerror=alert(1)>", "75", 0, 0, 0, "45"]);
  check("P3 恶意 signature 不作为 HTML 注入", evil === "—" && !String(evil).includes("<img"), evil);
  check("P3 非数组 signature 返回占位",
        safeProgressText(null) === "—" && safeProgressText("45/120") === "—");
  check("P3 长度不足 signature 返回占位", safeProgressText([120, 75]) === "—");
  check("P3 NaN/Infinity signature 返回占位",
        safeProgressText([120, 75, 0, 0, 0, NaN]) === "—" &&
        safeProgressText([Infinity, 1, 1, 1, 1, 1]) === "—");
}

// ---- SaaS Flow Diagnostic Review Fix P1-4:独立轮询生命周期 ----

function makeSfHarness(clock) {
  const polls = [];
  const counters = { poll: 0 };
  const deps = {
    visible: () => true,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    intervalMs: 60000,
    poll: () => { counters.poll += 1; const d = deferred(); polls.push(d); return d.promise; },
  };
  return { polls, counters, deps };
}

async function test_sf_polls_independently_of_summary_304() {
  const h = makeHarness();            // summary 控制器(5s 延迟)
  const clock = h.clock;
  const sf = makeSfHarness(clock);    // 共享同一 fake clock,60s 周期
  const sfPoller = createSaasFlowPoller(sf.deps);
  const ctl = createPollController(h.deps);

  sfPoller.run();
  ctl.run();
  await sf.polls[0].resolve({ ok: true });
  await h.polls[0].resolve({ status: 200, payload: { generated_at: "t0" } });
  await flush();

  let resolvedSummary = 1;
  let resolvedSf = 1;
  // 推进 125 秒:summary 全程 304(数据指纹不变),SaaS Flow 必须仍按自身周期刷新
  for (let i = 0; i < 25; i += 1) {
    clock.advance(5000);
    while (resolvedSummary < h.polls.length) { h.polls[resolvedSummary].resolve({ status: 304 }); resolvedSummary += 1; }
    while (resolvedSf < sf.polls.length) { sf.polls[resolvedSf].resolve({ ok: true }); resolvedSf += 1; }
    await flush();
  }
  check("P1-4 summary 连续 304 不再重渲染", h.counters.content === 1, JSON.stringify(h.counters));
  check("P1-4 SaaS Flow 120+ 秒内独立刷新 >=3 次", sf.counters.poll >= 3, JSON.stringify(sf.counters));
  check("P1-4 SaaS Flow 只有一条排程链", clock.pending() === 2);  // summary 5s + sf 60s 各一个 timer
}

async function test_sf_hidden_pauses_and_visible_resumes() {
  const clock = makeClock();
  const sf = makeSfHarness(clock);
  let visible = true;
  sf.deps.visible = () => visible;
  const sfPoller = createSaasFlowPoller(sf.deps);
  sfPoller.run();
  await sf.polls[0].resolve({ ok: true });
  await flush();
  check("P1-4 SaaS Flow 可见时排下一次 60s", clock.pending() === 1);
  visible = false;
  sfPoller.onHidden();
  check("P1-4 hidden 清除 SaaS Flow timer", clock.pending() === 0);
  clock.advance(600000);
  check("P1-4 hidden 期间 SaaS Flow 不轮询", sf.counters.poll === 1, JSON.stringify(sf.counters));
  visible = true;
  sfPoller.onVisible();
  check("P1-4 回前台立即补刷 SaaS Flow", sf.counters.poll === 2);
  await sf.polls[1].resolve({ ok: true });
  await flush();
  check("P1-4 补刷后恢复排程", clock.pending() === 1);
}

async function test_sf_inflight_dedup() {
  const clock = makeClock();
  const sf = makeSfHarness(clock);
  const sfPoller = createSaasFlowPoller(sf.deps);
  sfPoller.run();
  sfPoller.run();  // 在途时重复触发
  await flush();
  check("P1-4 SaaS Flow 在途 poll 去重", sf.counters.poll === 1, JSON.stringify(sf.counters));
  await sf.polls[0].resolve({ ok: true });
  await flush();
  check("P1-4 完成后仅一条排程链", clock.pending() === 1);
}

function test_sf_partial_notice_three_states() {
  // R3 P2:pure query failure / pure snapshot drift / both 三态文案分开
  const degradedOnly = sfPartialNotice(["crawl1_central_rows"], []);
  check("R3 纯查询失败文案含降级与查询名",
        degradedOnly.includes("部分诊断查询失败") && degradedOnly.includes("crawl1_central_rows"),
        degradedOnly);
  const driftOnly = sfPartialNotice([], ["pool_vs_routing"]);
  check("R3 纯漂移文案不提查询失败且说明非业务异常",
        driftOnly.includes("查询期间") && driftOnly.includes("不是业务异常") &&
        !driftOnly.includes("查询失败"), driftOnly);
  const both = sfPartialNotice(["crawl1_task_rows"], ["downstream_branch"]);
  check("R3 双态文案同时提及失败与数据变化",
        both.includes("部分查询失败") && both.includes("数据变化"), both);
  check("R3 不得出现空列表拼接文案",
        !sfPartialNotice([], []).includes("::") &&
        !sfPartialNotice(["x"], []).includes(":;"));
}

function test_cnnc_login_notice_text_three_states() {
  // Blocker 3(2026-09-10):重登 notice 三态纯函数——409 跨进程恢复锁被持有 /
  // 429 60 秒节流 / 其他失败(code 优先兜底 HTTP status)。
  const already409 = cnncLoginNoticeText({ status: 409, code: "HTTP_409" });
  check("409(即使 code 只是 HTTP_409)文案提示完成当前登录窗口",
        already409 === "重新登录流程已经在进行中，请完成当前登录窗口", already409);
  const alreadyCode = cnncLoginNoticeText(
    { status: 409, code: "CNNC_LOGIN_ALREADY_RUNNING" });
  check("409 + CNNC_LOGIN_ALREADY_RUNNING code 命中同一文案",
        alreadyCode === "重新登录流程已经在进行中，请完成当前登录窗口", alreadyCode);
  const throttle429 = cnncLoginNoticeText({ status: 429, code: "HTTP_429" });
  check("429 节流文案保留",
        throttle429 === "登录浏览器已在启动中（60 秒内），请稍候。", throttle429);
  const other = cnncLoginNoticeText({ status: 500, code: "CNNC_LOGIN_LAUNCH_FAILED" });
  check("其他错误走 code 通用失败文案",
        other === "登录请求失败：CNNC_LOGIN_LAUNCH_FAILED", other);
  const fallback = cnncLoginNoticeText({ status: 503, code: null });
  check("code 缺失兜底 HTTP status",
        fallback === "登录请求失败：HTTP 503", fallback);
}

// ---- 2026-09-10:手动 cURL 刷新——cnncAuthView.curlRefreshText 各态 ----

function test_cnnc_auth_view_curl_refresh_text() {
  const ok = cnncAuthView({
    status: "CNNC_AUTH_OK",
    last_curl_refresh: {
      completed_at: "2026-09-10T08:00:00+00:00",
      outcome: "CURL_REFRESH_OK", curl_expected: 3, curl_synced: 3,
      curl_failed_files: [], at_redacted: "abc1234***",
    },
  }).curlRefreshText;
  check("AUTH cURL 刷新成功文案:上次 cURL 刷新 · HH:mm · CURL_REFRESH_OK · cURL 3/3",
        ok.indexOf("上次 cURL 刷新") !== -1 && ok.indexOf("16:00") !== -1 &&
        ok.indexOf("CURL_REFRESH_OK") !== -1 && ok.indexOf("cURL 3/3") !== -1, ok);
  check("AUTH cURL 刷新成功文案不列失败文件", ok.indexOf("失败") === -1, ok);

  const partial = cnncAuthView({
    status: "CNNC_AUTH_OK",
    last_curl_refresh: {
      completed_at: "2026-09-10T08:00:00+00:00",
      outcome: "AUTH_REFRESH_OK_CURL_SYNC_FAILED", curl_expected: 3, curl_synced: 2,
      curl_failed_files: ["detail_request.curl", "latest_cnnc_query.curl"],
      at_redacted: "abc1234***",
    },
  }).curlRefreshText;
  check("AUTH cURL 部分失败文案含 outcome、cURL 2/3 与文件名",
        partial.indexOf("AUTH_REFRESH_OK_CURL_SYNC_FAILED") !== -1 &&
        partial.indexOf("cURL 2/3") !== -1 &&
        partial.indexOf("detail_request.curl") !== -1 &&
        partial.indexOf("latest_cnnc_query.curl") !== -1, partial);
  check("AUTH cURL 文案非敏感:绝无 at_redacted 值/路径/盘符/secret 字样",
        partial.indexOf("abc1234") === -1 && ok.indexOf("abc1234") === -1 &&
        partial.indexOf("\\") === -1 && partial.indexOf("data") === -1 &&
        partial.toLowerCase().indexOf("secret") === -1 &&
        ok.toLowerCase().indexOf("secret") === -1, partial);

  const sso = cnncAuthView({
    status: "SSO_LOGIN_REQUIRED",
    last_curl_refresh: { completed_at: "2026-09-10T08:00:00+00:00",
                         outcome: "SSO_LOGIN_REQUIRED",
                         curl_expected: 0, curl_synced: 0,
                         curl_failed_files: [], at_redacted: "" },
  }).curlRefreshText;
  check("AUTH SSO_LOGIN_REQUIRED → cURL 刷新需要重新登录文案",
        sso.indexOf("cURL 刷新需要重新登录") !== -1, sso);

  check("AUTH 无 last_curl_refresh → curlRefreshText 为空串",
        cnncAuthView({ status: "CNNC_AUTH_OK" }).curlRefreshText === "" &&
        cnncAuthView({ status: "CNNC_AUTH_OK", last_curl_refresh: null }).curlRefreshText === "" &&
        cnncAuthView(null).curlRefreshText === "");
}

function test_cnnc_auth_meta_renders_curl_refresh_text() {
  const meta = global.document.querySelector("#cnnc-auth-meta");
  renderCnncAuth({
    status: "CNNC_AUTH_OK", last_error: "boom", last_refresh_at: "", login_required: false,
    last_manual_recovery: { completed_at: "2026-09-10T06:30:00+00:00",
                            outcome: "RECOVERY_OK", curl_expected: 3, curl_synced: 3 },
    last_curl_refresh: { completed_at: "2026-09-10T08:00:00+00:00",
                         outcome: "CURL_REFRESH_OK", curl_expected: 3, curl_synced: 3 },
  });
  check("AUTH meta 手动恢复/cURL 刷新/最近错误三者以 ｜ 共存",
        meta.textContent.indexOf("上次手动刷新") !== -1 &&
        meta.textContent.indexOf("上次 cURL 刷新") !== -1 &&
        meta.textContent.indexOf("最近错误：boom") !== -1 &&
        meta.textContent.indexOf(" ｜ ") !== -1, meta.textContent);
  renderCnncAuth({ status: "CNNC_AUTH_OK", last_error: "", last_refresh_at: "", login_required: false });
  check("AUTH 无工件且无错误 → meta 清空(含 cURL 刷新文案)", meta.textContent === "",
        meta.textContent);
}

function test_cnnc_curl_refresh_notice_text_three_states() {
  // 手动 cURL 刷新 notice 三态纯函数:409 认证维护锁(后端 body 平铺,code
  // 经 createActionClient 退化为 HTTP_409,故 status/code 双判)/429 60 秒
  // 独立节流/其他失败(code 优先兜底 HTTP status)。
  const busy409 = cnncCurlRefreshNoticeText({ status: 409, code: "HTTP_409" });
  check("cURL 刷新 409(即使 code 退化为 HTTP_409)提示认证维护进行中",
        busy409 === "CNNC 认证维护正在进行，请先完成当前操作", busy409);
  const busyCode = cnncCurlRefreshNoticeText(
    { status: 409, code: "AUTH_MAINTENANCE_BUSY" });
  check("cURL 刷新 409 + AUTH_MAINTENANCE_BUSY code 命中同一文案",
        busyCode === "CNNC 认证维护正在进行，请先完成当前操作", busyCode);
  const throttle429 = cnncCurlRefreshNoticeText({ status: 429, code: "HTTP_429" });
  check("cURL 刷新 429 节流文案",
        throttle429 === "cURL 刷新已在启动中（60 秒内），请稍候", throttle429);
  const other = cnncCurlRefreshNoticeText(
    { status: 500, code: "CNNC_CURL_REFRESH_LAUNCH_FAILED" });
  check("cURL 刷新其他错误走 code 通用失败文案",
        other === "cURL 刷新请求失败：CNNC_CURL_REFRESH_LAUNCH_FAILED", other);
  const fallback = cnncCurlRefreshNoticeText({ status: 503, code: null });
  check("cURL 刷新 code 缺失兜底 HTTP status",
        fallback === "cURL 刷新请求失败：HTTP 503", fallback);
}

// ---- UI/Contract Hotfix 2026-08-28:P1 路由证据不足可见 / P2-1 AFTER_CUTOFF 文案 ----

function sfStagesFixture() {
  return {
    crawl_status_available: true,
    pool_counts_available: true,
    snapshot_consistent: true,
    snapshot_drift: [],
    pool_scope_total: 5, not_closed: 5,
    routing_open_total: 5,
    no_commodity_list: 0,
    crawl_status_1: 1, crawl_status_2: 1, crawl_status_other: 0,
    routing_evidence_incomplete: 3,
    grace_seconds: 1800,
    crawler_branch: { TASK_NOT_CREATED: 1 },
    downstream_branch: { CALLBACK_DONE_NO_SEARCH: 1 },
  };
}

function test_sf_tree_shows_routing_evidence_incomplete() {
  const html = sfTreeHtml(sfStagesFixture());
  const head = html.slice(0, html.indexOf("</div>"));  // routing 文案所在的头部行
  check("P1 routing_evidence_incomplete=3 时阶段树必须可见该分类与数量",
        html.includes("路由证据不足") && html.includes("3"), html);
  check("P1 文案必须体现证据不足语义(同商品存在多条采集记录/无法可靠确定当前记录)",
        head.includes("同商品存在多条采集记录") || head.includes("无法可靠确定"), head);
  check("P1 不得把 3 加进正常分支计数",
        html.includes("爬虫链路未完成:1") && html.includes("爬虫已回调:1") &&
        !html.includes("爬虫链路未完成:4") && !html.includes("爬虫已回调:4"), html);
  check("P1 routing 文案不得误标为系统错误/数据丢失/爬虫失败/未生成任务",
        !head.includes("系统错误") && !head.includes("数据丢失") &&
        !head.includes("爬虫失败") && !head.includes("未生成任务"), head);
  const zero = sfTreeHtml(Object.assign(sfStagesFixture(), { routing_evidence_incomplete: 0 }));
  check("P1 数量为 0 时不额外突出", !zero.includes("路由证据不足"), zero);
}

// ---- 2026-10-22 口径修正:链路树分母 = 全部在途未收口,不再按池记录创建日切片 ----

function test_sf_tree_head_uses_cross_day_open_scope() {
  const stages = {
    crawl_status_available: true, pool_counts_available: true,
    snapshot_consistent: true, snapshot_drift: [],
    // 当日口径:今天只新进 2 条且都已收口;跨天在途存量 395 条
    pool_scope_total: 2, not_closed: 0,
    closed_standard: 2, closed_no_same: 0, unlabeled_standard: 0,
    routing_open_total: 395,
    no_commodity_list: 0,
    crawl_status_1: 0, crawl_status_2: 395, crawl_status_other: 0,
    routing_evidence_incomplete: 0,
    grace_seconds: 1800,
    crawler_branch: { TASK_NOT_CREATED: 0 },
    downstream_branch: { CALLBACK_DONE_NO_SEARCH: 395 },
  };
  const html = sfTreeHtml(stages);
  const head = html.slice(0, html.indexOf("</div>"));
  check("口径:头部未最终收口取全部在途(routing_open_total=395),不得显示 0",
        head.includes("未最终收口(全部在途):395"), head);
  check("口径:当日新进只作并列参考数字(2 条,已收口 2)",
        head.includes("当日新进池记录:2") && head.includes("已收口 2"), head);
  check("口径:链路树父节点必须显示跨天存量,不得因当日新进已收口而全 0",
        html.includes("爬虫已回调:395") && html.includes("callback后暂未search"), html);
  check("口径:旧的当日口径标题不得再出现",
        !head.includes("当日商品池记录:"), head);
  // 未标注(既非 0/1/2)必须显式暴露,保证当日记账闭合
  const withUnlabeled = sfTreeHtml(Object.assign({}, stages, {
    pool_scope_total: 3, not_closed: 0, closed_standard: 2, unlabeled_standard: 1,
  }));
  const head2 = withUnlabeled.slice(0, withUnlabeled.indexOf("</div>"));
  check("口径:IS_SYNC_STANDARD 未标注值必须显式可见", head2.includes("未标注 1"), head2);
  check("口径:未标注为 0 时不显示该段", !head.includes("未标注"), head);
  // 池计数不可用时不得冒充 0
  const unavailable = sfTreeHtml(Object.assign({}, stages, { pool_counts_available: false }));
  const head3 = unavailable.slice(0, unavailable.indexOf("</div>"));
  check("口径:当日池计数不可用时显示不可用而非 0",
        head3.includes("当日新进池记录:不可用"), head3);
  // 记账闭合:routing_open_total = c1 + c2 + other + 未进采集列表 + 路由证据不足。
  // 树只画 c1/c2 两个父节点,其余三项非 0 必须在头部可见,否则"总数 1 / 父节点 0+0"无法对账
  // (真实生产 2026-10-22 实测:total=1,c1=c2=0,other=1)。
  const withOther = sfTreeHtml(Object.assign({}, stages, {
    routing_open_total: 1, crawl_status_1: 0, crawl_status_2: 0, crawl_status_other: 1,
    crawler_branch: { TASK_NOT_CREATED: 0 }, downstream_branch: {},
    callback_done_no_search_within_grace: 0,
  }));
  const head4 = withOther.slice(0, withOther.indexOf("</div>"));
  check("口径:非 1 非 2 的采集状态非 0 时必须在头部可见",
        head4.includes("未最终收口(全部在途):1") &&
        head4.includes("其他采集状态(非 0/1/2):1"), head4);
  check("口径:其他采集状态为 0 时不显示该段",
        !head.includes("其他采集状态"), head);
  const withZero = sfTreeHtml(Object.assign({}, stages, {
    routing_open_total: 1, crawl_status_0: 1,
    crawl_status_1: 1, crawl_status_2: 0, crawl_status_other: 0,
    crawler_branch: { TASK_NOT_CREATED: 1 }, downstream_branch: {},
  }));
  check("状态0要计入爬虫未完成和未生成task,并在头部显示原始状态0",
        withZero.includes("爬虫链路未完成:1") &&
        withZero.includes("未生成task") &&
        withZero.includes("原始采集状态0(已计入爬虫链路):1"), withZero);
}

function test_customer_saas_coverage_text() {
  const text = sfCoverageText({
    status: "ok", cohort_customer_count: 22, customer_with_reference_link: 22,
    monitor_matched: 0, monitor_missing: 22, monitor_collecting: 0,
    monitor_collected: 0, monitor_other: 0,
  });
  check("客户22匹配0缺失22,绝不与SQL未收口树混算",
        text.includes("客户当前待处理 22") &&
        text.includes("SaaS 监控已匹配 0 + SaaS 监控未返回 22") &&
        text.includes("统计范围不同"), text);
  check("覆盖率上游失败必须标注不可用而非0",
        sfCoverageText({status:"unavailable",cohort_customer_count:null}).includes("暂不可用"));
  check("覆盖率分母不闭合则拒绝错误统计",
        sfCoverageText({status:"ok",cohort_customer_count:22,
                        monitor_matched:3,monitor_missing:5}).includes("核对失败"));
}

function test_sf_growth_after_cutoff_text_not_normal() {
  const text = sfGrowthText({ evaluation_reason: "AFTER_CUTOFF", evaluated: false, state: "NORMAL" });
  check("P2-1 AFTER_CUTOFF 文案表达不评估",
        text.includes("不评估") || text.includes("不再评估"), text);
  check("P2-1 AFTER_CUTOFF 文案不得包含「正常」", !text.includes("正常"), text);
}

// ---- R2 Central Bypass:crawl1 状态树文案契约 ----

function test_r2_crawler_tree_uses_callback_evidence_labels() {
  const fs = require("fs");
  const js = fs.readFileSync(
    path.join(__dirname, "..", "..", "app", "static", "dashboard", "app.js"), "utf-8");
  for (const oldLabel of ["task未进分控", "中控未入队", "已入队等待", "正在执行",
                          "爬虫失败", "callback lag"]) {
    check("R2 旧 central 文案必须从页面移除:" + oldLabel,
          !js.includes('"' + oldLabel + '"'), oldLabel);
  }
  for (const newLabel of ["未发现爬虫推送记录", "已推送，暂无回调记录", "回调进行中",
                          "部分回调完成", "回调已完成，SaaS尚未推进"]) {
    check("R2 新回调链文案必须存在:" + newLabel, js.includes('"' + newLabel + '"'), newLabel);
  }
  check("R2 禁止出现未经验证的 PENDING_URL_SYNC",
        !js.includes("PENDING_URL_SYNC") && !js.includes("s_task_info"));
  // 阶段树渲染:新状态键生成对应 <li>
  const stages = {
    crawl_status_available: true, pool_counts_available: true,
    snapshot_consistent: true, snapshot_drift: [],
    pool_scope_total: 2, not_closed: 2, crawl_status_1: 2, crawl_status_2: 0,
    grace_seconds: 1800,
    crawler_branch: { TASK_NOT_CREATED: 1, CALLBACK_IN_FLIGHT: 1 },
    downstream_branch: {},
  };
  const html = sfTreeHtml(stages);
  check("R2 阶段树渲染新状态(未生成task/回调进行中)",
        html.includes("未生成task") && html.includes("回调进行中") &&
        html.includes("爬虫链路未完成:2"), html);
}

// ---- R2 Review P1-3:父节点标签语义(爬虫未回调 → 爬虫链路未完成) ----

function test_r2_review_p1_3_parent_label_no_contradiction() {
  const fs = require("fs");
  const js = fs.readFileSync(
    path.join(__dirname, "..", "..", "app", "static", "dashboard", "app.js"), "utf-8");
  check("P1-3 新父标签「爬虫链路未完成」必须存在", js.includes("爬虫链路未完成"));
  check("P1-3 旧父标签「爬虫未回调」不得再出现在页面主逻辑",
        !js.includes("爬虫未回调"));
  // 子状态 CALLBACK_DONE_SAAS_PENDING 挂在新父节点下不再自相矛盾
  const stages = {
    crawl_status_available: true, pool_counts_available: true,
    snapshot_consistent: true, snapshot_drift: [],
    pool_scope_total: 2, not_closed: 2, crawl_status_1: 2, crawl_status_2: 0,
    grace_seconds: 1800,
    crawler_branch: { CALLBACK_DONE_SAAS_PENDING: 2 },
    downstream_branch: {},
  };
  const html = sfTreeHtml(stages);
  check("P1-3 「回调已完成，SaaS尚未推进」归类于「爬虫链路未完成」父节点",
        html.includes("爬虫链路未完成:2") &&
        html.includes("回调已完成，SaaS尚未推进") &&
        !html.includes("爬虫未回调"), html);
}

// ---- 本机受控操作台 UI(2026-08-28):进度单元格 / 实时进度 / 路径防御 / action 客户端 ----
// live_progress 形状对齐 app/services/dashboard_projection.py + zhaoshang_progress_probe.py。

function lpFixture(overrides) {
  return Object.assign({
    available: true, classification: "REMOTE_TERMINAL",
    progress: { total: 18, pending: 0, running: 0, failed: 0, waiting_db: 0, finished: 18 },
    observed_at: "2026-08-28T10:00:00Z", stale: false, conflict: false, error_code: null,
  }, overrides || {});
}

function test_job_progress_cell() {
  const cells = {
    termOk: jobProgressCell({ live_progress: lpFixture(), crawl_total: 18 }),
    termFail: jobProgressCell({ live_progress: lpFixture(
      { progress: { total: 18, pending: 0, running: 0, failed: 1, waiting_db: 0, finished: 17 } }), crawl_total: 18 }),
    active: jobProgressCell({ live_progress: lpFixture(
      { classification: "REMOTE_ACTIVE",
        progress: { total: 18, pending: 10, running: 3, failed: 0, waiting_db: 0, finished: 5 } }), crawl_total: 18 }),
    nullProgress: jobProgressCell({ live_progress: lpFixture({ progress: null }), crawl_total: 3 }),
    probeFailed: jobProgressCell({ live_progress: lpFixture(
      { available: false, classification: null, progress: null, observed_at: null, error_code: "PROBE_FAILED" }),
      crawl_total: 4 }),
    probeDisabled: jobProgressCell({ live_progress: lpFixture(
      { available: false, classification: null, progress: null, observed_at: null, error_code: "PROBE_DISABLED" }),
      crawl_total: 18 }),
    conflict: jobProgressCell({ live_progress: lpFixture(
      { available: false, classification: null, progress: null, observed_at: null,
        conflict: true, error_code: "TASK_BATCH_CONFLICT" }), crawl_total: 18 }),
    notStarted: jobProgressCell({ live_progress: lpFixture(
      { available: false, classification: null, progress: null, observed_at: null, error_code: "PROBE_DISABLED" }),
      crawl_total: 0 }),
  };
  check("OPS TERMINAL 18/18 全成功", cells.termOk.text === "✓ 18/18", cells.termOk.text);
  check("OPS TERMINAL 17+1 失败", cells.termFail.text === "⚠ 18/18(失败 1)", cells.termFail.text);
  check("OPS ACTIVE 5/18", cells.active.text === "5/18", cells.active.text);
  check("OPS available 但 progress null", cells.nullProgress.text === "远端进度暂不可用", cells.nullProgress.text);
  check("OPS 非 PROBE_DISABLED 失败同样不可用", cells.probeFailed.text === "远端进度暂不可用", cells.probeFailed.text);
  check("OPS PROBE_DISABLED+crawl_total 显示本地采集数", cells.probeDisabled.text === "含 18 条采集", cells.probeDisabled.text);
  check("OPS conflict 重复文案", cells.conflict.text === "名称重复,无法安全确定", cells.conflict.text);
  check("OPS 全都无 → 未开始", cells.notStarted.text === "未开始", cells.notStarted.text);
  for (const key of Object.keys(cells)) {
    check("OPS 进度格绝无裸 —:" + key, cells[key].text !== "—", cells[key].text);
  }
}

function test_progress_detail() {
  const capabilities = typeof drawerActionAvailability === "function"
    ? drawerActionAvailability : () => ({ refresh: false, reexport: true, rebuild: true });
  const batchButtons = capabilities({ state: "RUNNING", remote_identity: "not-a-legacy-pipe",
    action_capabilities: { refresh_progress: true, reexport: false, rebuild: false } }, true);
  check("BATCH only refresh-progress button is available", batchButtons.refresh &&
    !batchButtons.reexport && !batchButtons.rebuild, JSON.stringify(batchButtons));
  const unknownButtons = capabilities({ state: "SUBMIT_UNKNOWN", remote_identity: "" }, true);
  check("BATCH unknown identity has no button capability", !unknownButtons.refresh &&
    !unknownButtons.reexport && !unknownButtons.rebuild, JSON.stringify(unknownButtons));
  const legacyButtons = capabilities({ state: "RUNNING", remote_identity: "JD|1|2",
    action_capabilities: { refresh_progress: true, reexport: true, rebuild: true } }, true);
  check("LEGACY verified capabilities retain existing buttons", legacyButtons.refresh &&
    legacyButtons.reexport && legacyButtons.rebuild, JSON.stringify(legacyButtons));
  const offlineButtons = capabilities({ state: "RUNNING",
    action_capabilities: { refresh_progress: true, reexport: true, rebuild: true } }, false);
  check("OPS unavailable disables all capabilities", !offlineButtons.refresh &&
    !offlineButtons.reexport && !offlineButtons.rebuild, JSON.stringify(offlineButtons));
  const queued = progressDetail(lpFixture({ classification: "REMOTE_ACTIVE",
    progress: { total: 18, pending: 18, running: 0, failed: 0, waiting_db: 0, finished: 0 } }), 18);
  check("BATCH queued progress is not executing", queued.classCn === "待执行" &&
    queued.summary === "远端任务待执行", queued.classCn + " " + queued.summary);
  const storing = progressDetail(lpFixture({ classification: "REMOTE_ACTIVE",
    progress: { total: 18, pending: 0, running: 0, failed: 0, waiting_db: 1, finished: 17 } }), 18);
  check("BATCH waiting-store progress is not executing", storing.classCn === "待入库" &&
    storing.summary === "远端任务待入库", storing.classCn + " " + storing.summary);
  const lp = lpFixture({ progress: { total: 18, pending: 0, running: 0, failed: 1, waiting_db: 0, finished: 17 } });
  const d = progressDetail(lp, 18, Date.parse("2026-08-28T10:00:05Z"));
  check("OPS DETAIL 六行 breakdown 存在",
        ["总数", "已完成", "执行中", "待执行", "待入库", "失败"]
          .every((k) => d.rows.some(([rk]) => rk === k)), JSON.stringify(d.rows));
  check("OPS DETAIL TERMINAL failed>0 含 失败 1",
        d.rows.some(([k, v]) => k === "失败" && v === 1), JSON.stringify(d.rows));
  check("OPS DETAIL 失败态不显示全成功文案", !d.summary.includes("全部完成"), d.summary);
  check("OPS DETAIL classification 中文", d.classCn === "已结束", d.classCn);
  check("OPS DETAIL observed X 秒前",
        d.observedText.includes("最后远端进度") && d.observedText.includes("秒前"), d.observedText);
  const staleD = progressDetail(Object.assign({}, lp, { stale: true }), 18, Date.parse("2026-08-28T10:00:05Z"));
  check("OPS DETAIL stale 附缓存标记", staleD.observedText.includes("(缓存)"), staleD.observedText);
  const conflictD = progressDetail(lpFixture(
    { available: false, classification: null, progress: null, observed_at: null, conflict: true }), 5);
  check("OPS DETAIL conflict 文案", conflictD.conflict && conflictD.text.includes("无法安全确定"), conflictD.text);
  const unD = progressDetail(lpFixture(
    { available: false, classification: null, progress: null, observed_at: null, error_code: "PROBE_DISABLED" }), 7);
  check("OPS DETAIL 不可用文案", unD.text === "远端进度暂不可用" && !unD.available, unD.text);
  check("OPS DETAIL 不可用附本地绑定数", unD.crawlTotal === 7, String(unD.crawlTotal));
}

function test_output_display_name() {
  check("OPS PATH 反斜杠取最后一段",
        outputDisplayName("E:\\a\\b\\saas_audit_final_20260828.xlsx") === "saas_audit_final_20260828.xlsx",
        outputDisplayName("E:\\a\\b\\saas_audit_final_20260828.xlsx"));
  check("OPS PATH 正斜杠取最后一段", outputDisplayName("/data/out/final.xlsx") === "final.xlsx");
  check("OPS PATH 短名透传",
        outputDisplayName("saas_audit_final_20260828.xlsx") === "saas_audit_final_20260828.xlsx");
  check("OPS PATH 空值安全", outputDisplayName("") === "" && outputDisplayName(null) === "");
}

function immediateTimers() {
  return { setTimeout: (fn) => { fn(); return 0; }, clearTimeout: () => {} };
}

async function test_action_client_post_dedup_and_poll() {
  const calls = [];
  const gates = [];
  const fetchJson = (url, opts) => {
    calls.push({ url, opts });
    const d = deferred();
    gates.push(d);
    return d.promise;
  };
  const client = createActionClient(Object.assign({ token: "tok-1", fetchJson }, immediateTimers()));
  const p1 = client.post("/dashboard/api/actions/closeout", {});
  const p2 = client.post("/dashboard/api/actions/closeout", {});
  check("OPS CLIENT 在途重复 post → duplicate:true", (await p2).duplicate === true);
  check("OPS CLIENT 在途重复只发一次 fetch", calls.length === 1, String(calls.length));
  await gates[0].resolve({ status: 202, json: { action_id: "a1", status: "RUNNING", poll: "/dashboard/api/actions/a1" } });
  await flush();
  await gates[1].resolve({ status: 200, json: { action_id: "a1", status: "RUNNING", outcome: null } });
  await flush();
  await gates[2].resolve({ status: 200, json: { action_id: "a1", status: "SUCCEEDED", outcome: { result_code: "FINALIZED" } } });
  const res = await p1;
  check("OPS CLIENT 轮询到 SUCCEEDED",
        res.status === "SUCCEEDED" && res.outcome && res.outcome.result_code === "FINALIZED", JSON.stringify(res));
  const pollCalls = calls.filter((c) => c.opts.method === "GET");
  check("OPS CLIENT poll 恰好两次(RUNNING→SUCCEEDED)", pollCalls.length === 2, String(pollCalls.length));
  // 完成后同一 path 可再次发起(in-flight 已清除)
  const p3 = client.post("/dashboard/api/actions/closeout", {});
  await flush();
  await gates[3].resolve({ status: 409, json: { detail: { error_code: "ACTION_IN_FLIGHT" } } });
  const r3 = await p3;
  check("OPS CLIENT 完成后同 path 不再 duplicate",
        r3.duplicate !== true && r3.error && r3.error.code === "ACTION_IN_FLIGHT", JSON.stringify(r3));
}

async function test_action_client_error_and_timeout() {
  const fetch403 = async () => ({ status: 403, json: { detail: { error_code: "INVALID_ACTION_TOKEN" } } });
  const client403 = createActionClient(Object.assign({ token: "t", fetchJson: fetch403 }, immediateTimers()));
  const err = await client403.post("/dashboard/api/actions/closeout", {});
  check("OPS CLIENT 非 2xx → error.code/status",
        err.error && err.error.code === "INVALID_ACTION_TOKEN" && err.error.status === 403, JSON.stringify(err));
  let polls = 0;
  const fetchRunning = async (url, opts) => {
    if (opts.method === "GET") { polls += 1; return { status: 200, json: { status: "RUNNING" } }; }
    return { status: 202, json: { action_id: "a2", status: "RUNNING", poll: "/p" } };
  };
  const clientTimeout = createActionClient(
    Object.assign({ token: "t", fetchJson: fetchRunning, maxPolls: 2 }, immediateTimers()));
  const timed = await clientTimeout.post("/x", {});
  check("OPS CLIENT 超时 maxPolls → TIMEOUT", timed.status === "TIMEOUT" && polls === 2,
        JSON.stringify(timed) + " polls=" + polls);
  let count = 0;
  const fetchOnce = async () => { count += 1; return { status: 200, json: { available: true, job_id: 1 } }; };
  const clientRefresh = createActionClient(Object.assign({ token: "t", fetchJson: fetchOnce }, immediateTimers()));
  const r = await clientRefresh.refresh("/dashboard/api/jobs/1/refresh-progress", {});
  check("OPS CLIENT refresh 单次不轮询", r.available === true && count === 1,
        JSON.stringify(r) + " count=" + count);
}

async function test_action_client_headers() {
  let seen = null;
  const fetchJson = async (url, opts) => { seen = opts; return { status: 403, json: { detail: { error_code: "X" } } }; };
  const client = createActionClient(Object.assign({ token: "tok-abc", fetchJson }, immediateTimers()));
  await client.post("/dashboard/api/actions/closeout", {});
  check("OPS CLIENT POST 头含 X-Dashboard-Action-Token",
        seen && seen.headers["X-Dashboard-Action-Token"] === "tok-abc", JSON.stringify(seen && seen.headers));
  check("OPS CLIENT POST 头含 Content-Type",
        seen && seen.headers["Content-Type"] === "application/json", JSON.stringify(seen && seen.headers));
}

async function test_fix06_action_client_refresh_with_status_and_early_guard() {
  const queued = [
    { status: 200, json: { ok: true, download_url: "/dashboard/api/deliveries/early/exp_" + "a".repeat(32) + "?date=2026-12-21" } },
    { status: 202, json: { ok: true, download_url: "/dashboard/api/deliveries/early/exp_" + "a".repeat(32) + "?date=2026-12-21" } },
    { status: 200, json: { ok: true, download_url: "/dashboard/api/deliveries/early/../bad?date=2026-12-21" } },
    { status: 200, json: { ok: false, download_url: "/dashboard/api/deliveries/early/exp_" + "a".repeat(32) + "?date=2026-12-21" } },
  ];
  const client = createActionClient(Object.assign({
    token: "t", fetchJson: async () => queued.shift(),
  }, immediateTimers()));
  const ok200 = await client.refreshWithStatus("/dashboard/api/early-exports", {});
  const fake202 = await client.refreshWithStatus("/dashboard/api/early-exports", {});
  const badUrl = await client.refreshWithStatus("/dashboard/api/early-exports", {});
  const okFalse = await client.refreshWithStatus("/dashboard/api/early-exports", {});
  check("fix06 refreshWithStatus keeps 200 status and JSON",
    ok200.status === 200 && ok200.ok === true && ok200.json.ok === true);
  check("fix06 early export success requires HTTP 200 only", earlyExportSucceeded(ok200) === true);
  check("fix06 202 fake success never succeeds or downloads",
    fake202.status === 202 && fake202.json.ok === true && earlyExportSucceeded(fake202) === false);
  check("fix06 missing/unsafe download URL fails success guard",
    earlyExportSucceeded(badUrl) === false && earlyExportSucceeded({ status: 200, json: { ok: true } }) === false);
  check("fix06 ok:false fails success guard", earlyExportSucceeded(okFalse) === false);
  check("fix06 controlled early URL validator rejects old/other namespace",
    !isValidEarlyDownloadUrl("/dashboard/api/deliveries/snapshot/exp_" + "a".repeat(32) + "?date=2026-12-21") &&
    isValidEarlyDownloadUrl("/dashboard/api/deliveries/early/exp_" + "a".repeat(32) + "?date=2026-12-21"));
  let oldRefreshCalls = 0;
  const oldClient = createActionClient(Object.assign({
    token: "t", fetchJson: async () => { oldRefreshCalls += 1; return { status: 202, json: { ok: true } }; },
  }, immediateTimers()));
  const oldBody = await oldClient.refresh("/old/caller", {});
  check("fix06 old refresh() caller behavior is unchanged (2xx returns body)",
    oldRefreshCalls === 1 && oldBody.ok === true && oldBody.status === undefined);
}

function test_action_outcome_text() {
  check("OPS TEXT REEXPORT_COMPLETED 含条数",
        actionOutcomeText("re-export", { status: "SUCCEEDED", outcome: { outcome: "REEXPORT_COMPLETED", validated: 18 } })
          .includes("18 条"));
  check("OPS TEXT REEXPORT_COMPLETED_NO_RESULT 文案",
        actionOutcomeText("re-export", { status: "SUCCEEDED", outcome: { outcome: "REEXPORT_COMPLETED_NO_RESULT", validated: 0 } })
          === "任务已完成,本次导出 0 条,可稍后重试");
  check("OPS TEXT REEXPORT_STILL_RUNNING 文案",
        actionOutcomeText("re-export", { status: "SUCCEEDED", outcome: { outcome: "REEXPORT_STILL_RUNNING" } })
          === "招商局任务仍在执行,本次未取得最终导出");
  check("OPS TEXT REJECTED+REMOTE_PROGRESS_UNKNOWN 文案",
        actionOutcomeText("re-export", { status: "SUCCEEDED", outcome: { outcome: "REEXPORT_REJECTED", error_code: "REMOTE_PROGRESS_UNKNOWN" } })
          === "无法确认远端进度,未执行导出");
  check("OPS TEXT closeout BLOCKED 文案",
        actionOutcomeText("closeout", { status: "SUCCEEDED", outcome: { result_code: "BLOCKED", publication_blocked: "remote_manual" } })
          .includes("暂时不能收口"));
  check("OPS TEXT closeout durable 记录(无 result_code)也推导 BLOCKED",
        actionOutcomeText("closeout", { status: "SUCCEEDED", outcome: { outcome: "INCOMPLETE", publication_blocked: true } })
          .includes("暂时不能收口"));
  check("OPS TEXT closeout ALREADY_RUNNING 文案",
        actionOutcomeText("closeout", { status: "SUCCEEDED", outcome: { result_code: "ALREADY_RUNNING" } })
          .includes("未启动第二个"));
  check("OPS TEXT closeout ALREADY_FINALIZED 文案",
        actionOutcomeText("closeout", { status: "SUCCEEDED", outcome: { result_code: "ALREADY_FINALIZED" } })
          .includes("今日已完成最终出表"));
  check("OPS TEXT closeout FINALIZED 文案",
        actionOutcomeText("closeout", { status: "SUCCEEDED", outcome: { result_code: "FINALIZED" } })
          .includes("最终 Excel 已生成"));
  check("OPS TEXT closeout DEADLINE 文案",
        actionOutcomeText("closeout", { status: "SUCCEEDED", outcome: { result_code: "DEADLINE" } })
          .includes("下一次调度继续"));
  check("OPS TEXT closeout 409 ACTION_IN_FLIGHT 文案",
        actionOutcomeText("closeout", { error: { code: "ACTION_IN_FLIGHT", status: 409 } }) === "收口已在进行中");
  check("OPS TEXT closeout FAILED 附错误码",
        actionOutcomeText("closeout", { status: "FAILED", outcome: { result_code: "FAILED" } }).includes("收口失败"));
}

// ---- R2 Case 22(F3) + 2026-09-10 行为变更:重新登录入口常驻 ----
// 2026-09-10 用户需求:重新登录入口必须常驻,认证正常也可主动点;
// login_required 只决定警告与自动展开详情,不决定按钮存在性。
// 旧契约「login_required=false → renderCnncAuth 把按钮 display:none」废止:
// renderCnncAuth 不再写按钮 display(存在性交给 index.html 静态初始态)。

function test_r2_case22_login_required_covers_recovery_failure() {
  const btn = global.document.querySelector("#cnnc-auth-login");
  // payload 形状对齐后端 get_status 契约(login_required 由后端计算);
  // last_refresh_at 留空,避免 renderCnncAuth 走 fmtAgoAt/Date 路径
  const payload = (status, loginRequired) => ({
    status, last_error: "", last_refresh_at: "", login_required: loginRequired,
  });
  for (const status of ["SSO_LOGIN_REQUIRED", "LOGIN_RECOVERY_FAILED"]) {
    btn.style.display = "";  // 每个断言前重置,防上一轮结果泄漏
    renderCnncAuth(payload(status, true));
    check("R2 Case 22 " + status + " → 重新登录按钮可见(入口常驻)",
          btn.style.display === "", btn.style.display);
  }
  for (const status of ["CNNC_AUTH_OK", "CNNC_AUTH_REFRESHED",
                        "OC_EXCHANGE_FAILED", "CNNC_WAF_CONTEXT_STALE"]) {
    btn.style.display = "";  // 认证正常态按钮同样常驻,绝不被打回 hidden
    renderCnncAuth(payload(status, false));
    check("R2 Case 22 " + status + " → 重新登录按钮仍可见(不再 display:none)",
          btn.style.display === "", btn.style.display);
  }
}

// ---- 2026-09-10:cnncAuthView 纯函数 seam + details 只开不关 + meta 文案 ----

function test_cnnc_auth_view_seam() {
  check("AUTH view login_required=false → autoExpand=false",
        cnncAuthView({ status: "CNNC_AUTH_OK", login_required: false }).autoExpand === false);
  check("AUTH view login_required=true → autoExpand=true",
        cnncAuthView({ status: "SSO_LOGIN_REQUIRED", login_required: true }).autoExpand === true);
  check("AUTH view statusText 复用 cnncStatusText(含未知状态兜底)",
        cnncAuthView({ status: "CNNC_AUTH_OK" }).statusText === cnncStatusText({ status: "CNNC_AUTH_OK" }) &&
        cnncAuthView({ status: "SOMETHING_NEW" }).statusText === "异常：SOMETHING_NEW" &&
        cnncAuthView({ status: "CNNC_AUTH_OK" }).statusText === "正常");
  check("AUTH view 无 last_manual_recovery → 手动恢复文案为空串",
        cnncAuthView({ status: "CNNC_AUTH_OK" }).manualRecoveryText === "" &&
        cnncAuthView({ status: "CNNC_AUTH_OK", last_manual_recovery: null }).manualRecoveryText === "" &&
        cnncAuthView(null).autoExpand === false && cnncAuthView(null).manualRecoveryText === "");
}

function test_cnnc_auth_view_manual_recovery_text() {
  const ok = cnncAuthView({
    status: "CNNC_AUTH_OK",
    last_manual_recovery: {
      completed_at: "2026-09-10T06:30:00+00:00",
      outcome: "RECOVERY_OK", curl_expected: 3, curl_synced: 3,
      curl_failed_files: [], at_redacted: "abc1234***",
    },
  }).manualRecoveryText;
  check("AUTH 恢复成功文案:上次手动刷新 HH:mm · RECOVERY_OK · cURL 3/3",
        ok.indexOf("上次手动刷新") !== -1 && ok.indexOf("14:30") !== -1 &&
        ok.indexOf("RECOVERY_OK") !== -1 && ok.indexOf("cURL 3/3") !== -1, ok);
  check("AUTH 成功文案不列失败文件", ok.indexOf("失败") === -1, ok);

  const partial = cnncAuthView({
    status: "CNNC_AUTH_OK",
    last_manual_recovery: {
      completed_at: "2026-09-10T06:30:00+00:00",
      outcome: "AUTH_REFRESH_OK_CURL_SYNC_FAILED", curl_expected: 3, curl_synced: 2,
      curl_failed_files: ["detail_request.curl", "latest_cnnc_query.curl"],
      at_redacted: "abc1234***",
    },
  }).manualRecoveryText;
  check("AUTH 部分失败文案含 cURL 2/3 与 outcome",
        partial.indexOf("cURL 2/3") !== -1 &&
        partial.indexOf("AUTH_REFRESH_OK_CURL_SYNC_FAILED") !== -1, partial);
  check("AUTH 失败只展示文件名(绝无路径/盘符)",
        partial.indexOf("detail_request.curl") !== -1 &&
        partial.indexOf("latest_cnnc_query.curl") !== -1 &&
        partial.indexOf("\\") === -1 && partial.indexOf("data") === -1, partial);
  check("AUTH 手动恢复文案非敏感:不含 at_redacted 值也不含 secret 字样",
        partial.indexOf("abc1234") === -1 &&
        ok.indexOf("abc1234") === -1 &&
        partial.toLowerCase().indexOf("secret") === -1 &&
        ok.toLowerCase().indexOf("secret") === -1, partial);

  const broken = cnncAuthView({
    status: "CNNC_AUTH_OK",
    last_manual_recovery: { outcome: "RECOVERY_OK" },  // completed_at/curl 字段缺失
  }).manualRecoveryText;
  check("AUTH 工件字段缺失时文案降级仍可读(不抛错)",
        broken.indexOf("上次手动刷新") !== -1 && broken.indexOf("RECOVERY_OK") !== -1, broken);
}

function test_cnnc_auth_auto_expand_only_opens() {
  const details = global.document.querySelector("#cnnc-auth");
  const payload = (loginRequired) => ({
    status: loginRequired ? "SSO_LOGIN_REQUIRED" : "CNNC_AUTH_OK",
    last_error: "", last_refresh_at: "", login_required: loginRequired,
  });
  details.open = false;
  renderCnncAuth(payload(true));
  check("AUTH login_required → details 自动展开", details.open === true);
  renderCnncAuth(payload(false));
  check("AUTH 正常态绝不强制收起(只开不关,不重置用户操作)", details.open === true);
  details.open = false;
  renderCnncAuth(payload(false));
  check("AUTH 正常态不自动展开也不强行折叠用户已收起的详情", details.open === false);
}

function test_cnnc_auth_meta_renders_manual_recovery_and_error() {
  const meta = global.document.querySelector("#cnnc-auth-meta");
  renderCnncAuth({
    status: "CNNC_AUTH_OK", last_error: "", last_refresh_at: "", login_required: false,
    last_manual_recovery: { completed_at: "2026-09-10T06:30:00+00:00",
                             outcome: "RECOVERY_OK", curl_expected: 3, curl_synced: 3 },
  });
  check("AUTH meta 渲染手动恢复结果文案",
        meta.textContent.indexOf("上次手动刷新") !== -1 &&
        meta.textContent.indexOf("cURL 3/3") !== -1, meta.textContent);
  renderCnncAuth({
    status: "CNNC_AUTH_REFRESHED", last_error: "boom", last_refresh_at: "", login_required: false,
    last_manual_recovery: { completed_at: "2026-09-10T06:30:00+00:00",
                             outcome: "RECOVERY_OK", curl_expected: 3, curl_synced: 3 },
  });
  check("AUTH meta 手动恢复文案与最近错误共存",
        meta.textContent.indexOf("上次手动刷新") !== -1 &&
        meta.textContent.indexOf("最近错误：boom") !== -1, meta.textContent);
  renderCnncAuth({ status: "CNNC_AUTH_OK", last_error: "", last_refresh_at: "", login_required: false });
  check("AUTH 无手动恢复且无错误 → meta 清空", meta.textContent === "", meta.textContent);
}

// ---- Dashboard Auth/Timezone/Closeout 修复(2026-09-02):F1-F9 ----

// F1:UTC/任意 offset ISO → 上海时区 "YYYY-MM-DD HH:mm:ss"(纯函数,无 +8 算术)
function test_fmt_shanghai_datetime() {
  check("TZ +00:00 → 上海 17:20:22",
        fmtShanghaiDateTime("2026-09-02T09:20:22+00:00") === "2026-09-02 17:20:22",
        fmtShanghaiDateTime("2026-09-02T09:20:22+00:00"));
  check("TZ Z 后缀 → 上海 17:20:22",
        fmtShanghaiDateTime("2026-09-02T09:20:22Z") === "2026-09-02 17:20:22",
        fmtShanghaiDateTime("2026-09-02T09:20:22Z"));
  check("TZ +08:00 原值即上海 → 17:20:22",
        fmtShanghaiDateTime("2026-09-02T17:20:22+08:00") === "2026-09-02 17:20:22",
        fmtShanghaiDateTime("2026-09-02T17:20:22+08:00"));
  check("TZ +05:30 非±8 offset 也按真实换算(非本地时区)",
        fmtShanghaiDateTime("2026-09-02T14:50:22+05:30") === "2026-09-02 17:20:22",
        fmtShanghaiDateTime("2026-09-02T14:50:22+05:30"));
  check("TZ null/undefined/空串/坏值 → —",
        fmtShanghaiDateTime(null) === "—" && fmtShanghaiDateTime(undefined) === "—" &&
        fmtShanghaiDateTime("") === "—" && fmtShanghaiDateTime("not-a-date") === "—");
}

function cnncOkPayload() {
  return { status: "CNNC_AUTH_OK", last_refresh_at: "", last_error: "", login_required: false };
}

// F2:CNNC auth 正常返回 → chips 恢复"状态 正常"
async function test_cnnc_fetcher_ok() {
  const chips = global.document.querySelector("#cnnc-auth-chips");
  chips.textContent = "状态 — · 检测中…";
  const fetcher = createCnncAuthFetcher({
    fetchImpl: async () => ({ ok: true, json: async () => cnncOkPayload() }),
  });
  await fetcher.run();
  check("CNNC 正常返回后 chips 显示 状态 正常", chips.textContent.includes("状态 正常"),
        chips.textContent);
  check("CNNC 正常返回后 inFlight 释放", fetcher.state.inFlight === false);
}

// F3:HTTP 500 / fetch reject → 失败文案;poller 链继续排程(不死亡)
async function test_cnnc_fetcher_failure_keeps_chain() {
  const chips = global.document.querySelector("#cnnc-auth-chips");
  const clock = makeClock();

  chips.textContent = "";
  const f500 = createCnncAuthFetcher({ fetchImpl: async () => ({ ok: false, status: 500 }) });
  await f500.run();
  check("CNNC HTTP 500 → 失败文案", chips.textContent.includes("CNNC 认证状态读取失败"),
        chips.textContent);

  chips.textContent = "";
  const fReject = createCnncAuthFetcher({
    fetchImpl: async () => { throw new Error("network down"); },
  });
  await fReject.run();
  check("CNNC fetch reject → 失败文案", chips.textContent.includes("CNNC 认证状态读取失败"),
        chips.textContent);

  // 失败被 fetcher 自吞 → poll reject 不外泄 → poller 必须继续排程(唯一一条链)
  const poller = createSaasFlowPoller({
    poll: fReject.run,
    visible: () => true,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    intervalMs: 30000,
  });
  poller.run();
  await flush();
  check("CNNC 失败 settle 后 poller 继续排程(clock.pending===1)", clock.pending() === 1,
        String(clock.pending()));
}

// F4(关键):永久 pending fetch → 8s 超时 abort → 失败文案 + inFlight 释放 +
// poller 继续排程;第二次 fetch 正常返回 → chips 恢复"状态 正常"(恢复闭环)
async function test_cnnc_fetcher_timeout_recovers() {
  const clock = makeClock();
  const chips = global.document.querySelector("#cnnc-auth-chips");
  let savedSignal = null;
  let calls = 0;
  const fetchImpl = (url, opts) => {
    calls += 1;
    if (calls === 1) {
      savedSignal = opts.signal;
      return new Promise((_, reject) => {
        savedSignal.addEventListener("abort", () => reject(new Error("AbortError")));
      });
    }
    return Promise.resolve({ ok: true, json: async () => cnncOkPayload() });
  };
  const fetcher = createCnncAuthFetcher({
    fetchImpl,
    timers: { setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout },
    timeoutMs: 8000,
  });
  chips.textContent = "";
  fetcher.run();
  await flush();
  check("CNNC 永久 pending:超时前 fetch 只发一次且 8s timer 在挂",
        calls === 1 && clock.pending() === 1 && fetcher.state.inFlight === true &&
        chips.textContent === "",
        JSON.stringify({ calls, pending: clock.pending(), chips: chips.textContent }));
  clock.advance(7999);
  await flush();
  check("CNNC 7999ms:尚未 abort、仍在途、无失败文案",
        savedSignal.aborted === false && fetcher.state.inFlight === true &&
        !chips.textContent.includes("读取失败"), savedSignal.aborted + "/" + chips.textContent);
  clock.advance(1);
  await flush();
  check("CNNC 8000ms:abort 触发 → 失败文案 + inFlight 释放",
        savedSignal.aborted === true && chips.textContent.includes("读取失败") &&
        fetcher.state.inFlight === false,
        savedSignal.aborted + "/" + chips.textContent);
  check("CNNC 超时后独立 fetcher 不自挂 timer", clock.pending() === 0, String(clock.pending()));

  const poller = createSaasFlowPoller({
    poll: fetcher.run,
    visible: () => true,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    intervalMs: 30000,
  });
  poller.run();
  await flush();
  check("CNNC 失败后 poller 立即发起第二次 fetch 且只排一条链",
        calls === 2 && clock.pending() === 1,
        JSON.stringify({ calls, pending: clock.pending() }));
  clock.advance(30000);
  await flush();
  check("CNNC 第二次正常返回 → chips 恢复 状态 正常(闭环)",
        chips.textContent.includes("状态 正常"), chips.textContent);
  check("CNNC 恢复后仍只有一条轮询链", clock.pending() === 1, String(clock.pending()));
}

// F5:在途去重无双链(poller 连续触发 + fetcher 直调 + onVisible 都不算新链)
async function test_cnnc_fetcher_inflight_dedup() {
  const clock = makeClock();
  let fetchCalls = 0;
  const gates = [];
  const fetchImpl = () => { fetchCalls += 1; const d = deferred(); gates.push(d); return d.promise; };
  const fetcher = createCnncAuthFetcher({
    fetchImpl,
    timers: { setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout },
    timeoutMs: 600000,
  });
  const poller = createSaasFlowPoller({
    poll: fetcher.run,
    visible: () => true,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    intervalMs: 30000,
  });
  poller.run();
  poller.run();          // 在途时重复触发
  fetcher.run();         // fetcher 直调(在途直接忽略)
  poller.onVisible();    // 回前台补刷(在途忽略)
  await flush();
  check("CNNC 在途期间各种触发都去重:fetch 恰好 1 次", fetchCalls === 1, String(fetchCalls));
  await gates[0].resolve({ ok: true, json: async () => cnncOkPayload() });
  await flush();
  check("CNNC 完成后仅排一条链", clock.pending() === 1, String(clock.pending()));
}

// F6:poller 兜底 catch——poll 直接 reject 也不断链
async function test_sf_poller_broken_poll_still_schedules() {
  const clock = makeClock();
  const poller = createSaasFlowPoller({
    poll: async () => { throw new Error("poll exploded"); },
    visible: () => true,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    intervalMs: 30000,
  });
  poller.run();
  await flush();
  check("POLLER poll reject 后仍继续排程(clock.pending===1)", clock.pending() === 1,
        String(clock.pending()));
}

// F7:index.html 磁盘契约——不手写 ?v=(版本由服务端 mtime 注入)
function test_index_html_disk_contract() {
  const fs = require("fs");
  const html = fs.readFileSync(
    path.join(__dirname, "..", "..", "app", "static", "dashboard", "index.html"), "utf-8");
  check("CACHE 磁盘 index.html 引用 /dashboard/static/app.js",
        html.includes('src="/dashboard/static/app.js'), "missing src hook");
  check("CACHE 磁盘 index.html 引用 /dashboard/static/app.css",
        html.includes('href="/dashboard/static/app.css'), "missing href hook");
  check("CACHE 磁盘 index.html 不得手写 ?v=", !html.includes("?v="), "found ?v= on disk");
  // 2026-09-10 行为变更:重新登录入口常驻——index.html 静态初始态不再
  // display:none 隐藏 #cnnc-auth-login(login_required 只决定警告与自动
  // 展开),并附静态说明文案(认证正常也可主动重新登录)。
  check("AUTH index.html cnnc-auth-login 初始不得 display:none(入口常驻)",
        !html.includes('id="cnnc-auth-login" style="display:none"'),
        "cnnc-auth-login still hidden on disk");
  check("AUTH index.html 含重新登录静态说明文案",
        html.includes("可随时重新登录") && html.includes("cURL"),
        "missing static re-login hint");
  // 2026-09-10:手动 cURL 刷新按钮——两按钮都常驻(无 display:none),且
  // 刷新 cURL 位于重新登录之前。
  const refreshCurlIdx = html.indexOf('id="cnnc-auth-refresh-curl"');
  const loginIdx = html.indexOf('id="cnnc-auth-login"');
  check("AUTH index.html 含刷新 cURL 按钮",
        refreshCurlIdx !== -1, "missing cnnc-auth-refresh-curl");
  check("AUTH index.html cnnc-auth-refresh-curl 初始不得 display:none(按钮常驻)",
        refreshCurlIdx !== -1 &&
        !html.includes('id="cnnc-auth-refresh-curl" style="display:none"'),
        "cnnc-auth-refresh-curl still hidden on disk");
  check("AUTH index.html 刷新 cURL 按钮位于重新登录按钮之前",
        refreshCurlIdx !== -1 && loginIdx !== -1 && refreshCurlIdx < loginIdx,
        JSON.stringify({ refreshCurlIdx, loginIdx }));
}

// F8:Bug3/4 closeoutRunning——纯函数覆盖 + 当天 RUNNING 判定 + 按钮两态
function closeoutStageFixture(stateWord, freezeText) {
  return [{ key: "closeout", name: "最终收口", state: stateWord === "✓ 完成" ? "done"
            : (stateWord === "● 进行中" ? "cur" : "wait"),
            state_word: stateWord, num: "18:00 口径",
            sub: [["数据冻结", freezeText]] }];
}

function test_closeout_running_seam() {
  const wait = closeoutStageFixture("○ 等待", "未开始(等待 18:00)");
  const frozen = closeoutStageFixture("● 进行中", "已冻结");
  const done = closeoutStageFixture("✓ 完成", "已完成");

  const overlaid = applyCloseoutRunningOverlay(wait, { closeoutRunning: true });
  check("CLOSE wait+running → cur/● 正在收口",
        overlaid[0].state === "cur" && overlaid[0].state_word === "● 正在收口",
        JSON.stringify(overlaid));
  check("CLOSE wait+running → 数据冻结=收口任务已启动，正在准备",
        overlaid[0].sub[0][1] === "收口任务已启动，正在准备", JSON.stringify(overlaid[0].sub));
  const json = JSON.stringify(overlaid);
  check("CLOSE wait+running 输出绝无 ○ 等待/未开始 残留",
        !json.includes("○ 等待") && !json.includes("未开始"), json);

  const overlaidFrozen = applyCloseoutRunningOverlay(frozen, { closeoutRunning: true });
  check("CLOSE frozen+running → 数据冻结=已冻结，正在收口",
        overlaidFrozen[0].sub[0][1] === "已冻结，正在收口" &&
        overlaidFrozen[0].state === "cur", JSON.stringify(overlaidFrozen));

  const doneUntouched = applyCloseoutRunningOverlay(done, { closeoutRunning: true });
  check("CLOSE finalized(done)+running 不改写",
        doneUntouched[0].state === "done" && doneUntouched[0].state_word === "✓ 完成" &&
        doneUntouched[0].sub[0][1] === "已完成", JSON.stringify(doneUntouched));

  const notRunning = applyCloseoutRunningOverlay(wait, { closeoutRunning: false });
  check("CLOSE running=false 原样保留(○ 等待/未开始)",
        notRunning[0].state === "wait" && notRunning[0].sub[0][1] === "未开始(等待 18:00)",
        JSON.stringify(notRunning));

  const original = closeoutStageFixture("○ 等待", "未开始(等待 18:00)");
  applyCloseoutRunningOverlay(original, { closeoutRunning: true });
  check("CLOSE overlay 不 mutate 入参",
        original[0].state === "wait" && original[0].sub[0][1] === "未开始(等待 18:00)",
        JSON.stringify(original));

  const running = [{ action_type: "closeout", status: "RUNNING",
                     business_date: "2026-09-02", target: "2026-09-02:-" }];
  check("CLOSE 当天 closeout RUNNING → true",
        computeCloseoutBackendRunning(running, "2026-09-02") === true);
  check("CLOSE 空 running 列表 → false",
        computeCloseoutBackendRunning([], "2026-09-02") === false);
  check("CLOSE business_date 缺失但 target 前缀匹配 → true",
        computeCloseoutBackendRunning(
          [{ action_type: "closeout", status: "RUNNING", target: "2026-09-02:-" }],
          "2026-09-02") === true);
  check("CLOSE 别的日期 → false",
        computeCloseoutBackendRunning(running, "2026-09-01") === false);
  check("CLOSE 非 closeout 类型 → false",
        computeCloseoutBackendRunning(
          [{ action_type: "re-export", status: "RUNNING", business_date: "2026-09-02",
             target: "2026-09-02:7" }], "2026-09-02") === false);
  check("CLOSE force-closeout RUNNING → true",
        computeCloseoutBackendRunning(
          [{ action_type: "force-closeout", status: "RUNNING", business_date: "2026-09-02",
             target: "2026-09-02:-" }], "2026-09-02") === true);
  check("CLOSE status 非 RUNNING → false",
        computeCloseoutBackendRunning(
          [{ action_type: "closeout", status: "SUCCEEDED", business_date: "2026-09-02",
             target: "2026-09-02:-" }], "2026-09-02") === false);

  // 按钮两态(updateCloseoutUI 幂等;权威状态经测试 seam 驱动,与生产同源;
  // seen 缺省 true——旧式只关心 running 的断言不必每次都传)
  check("fix06 visible closeout button is absent from the DOM contract",
        global.document.querySelector("#closeout-btn") === null);
  const btn = global.document.querySelector("#force-closeout-btn");
  _setCloseoutStateForTest({ actionInFlight: false, backendRunning: false,
    finalStatus: { frozen: true, finalized: false, missing_page_price_rows: 0, force_closeout_limit: 20 } });
  btn.disabled = false; btn.textContent = "立即收口";
  updateCloseoutUI();
  check("CLOSE 空闲态:强制收口按钮 enabled+强制收口",
        btn.disabled === false && btn.textContent === "强制收口",
        btn.disabled + "/" + btn.textContent);
  _setCloseoutStateForTest({ actionInFlight: true, backendRunning: false });
  updateCloseoutUI();
  check("CLOSE 本页在途:按钮 disabled+收口中…",
        btn.disabled === true && btn.textContent === "收口中…",
        btn.disabled + "/" + btn.textContent);
  _setCloseoutStateForTest({ actionInFlight: true, backendRunning: true });
  updateCloseoutUI();
  check("CLOSE 本页在途+后端 RUNNING:仍 disabled+收口中…",
        btn.disabled === true && btn.textContent === "收口中…",
        btn.disabled + "/" + btn.textContent);
  _setCloseoutStateForTest({ actionInFlight: false, backendRunning: true });
  updateCloseoutUI();
  check("CLOSE 仅后端 RUNNING(F5 恢复场景):disabled+收口中…",
        btn.disabled === true && btn.textContent === "收口中…",
        btn.disabled + "/" + btn.textContent);
  _setCloseoutStateForTest({ actionInFlight: false, backendRunning: false });
  updateCloseoutUI();
  check("CLOSE 终态后恢复:enabled+强制收口",
        btn.disabled === false && btn.textContent === "强制收口",
        btn.disabled + "/" + btn.textContent);
  _setCloseoutStateForTest({ actionInFlight: false, backendRunning: false });
}

// F9(Test C 语义):5s summary 重刷反复重渲,overlay 必须每轮都生效,不打回"○ 等待"
function test_closeout_overlay_survives_summary_rerenders() {
  let allCur = true;
  for (let round = 0; round < 3; round += 1) {
    const fresh = closeoutStageFixture("○ 等待", "未开始(等待 18:00)");
    const rendered = applyCloseoutRunningOverlay(fresh, { closeoutRunning: true });
    if (rendered[0].state !== "cur" || rendered[0].state_word !== "● 正在收口" ||
        rendered[0].sub[0][1] !== "收口任务已启动，正在准备") {
      allCur = false;
    }
  }
  check("CLOSE 3 轮 summary 重刷每轮都是 ● 正在收口(不被打回等待)", allCur);
}

// R2 Round 2(2026-09-02):P1-1 前端同源谓词 / P1-2 writerRunning 并入权威 /
// P2-2 hydration 防护 / actions 顶层 business_date 兜底 / index.html 初始契约。
function test_closeout_r2_round2() {
  // ---- isCloseoutWriter 矩阵(与后端 _closeout_writer_active 完全同语义) ----
  check("R2R2 tick 持锁 → false", isCloseoutWriter({ active: true, command: "tick" }) === false);
  check("R2R2 harvest-only 持锁 → false",
        isCloseoutWriter({ active: true, command: "harvest-only" }) === false);
  check("R2R2 drain-only 持锁 → false",
        isCloseoutWriter({ active: true, command: "drain-only" }) === false);
  check("R2R2 closeout 持锁 → true", isCloseoutWriter({ active: true, command: "closeout" }) === true);
  check("R2R2 finalize 持锁 → true", isCloseoutWriter({ active: true, command: "finalize" }) === true);
  check("R2R2 active=false + closeout → false",
        isCloseoutWriter({ active: false, command: "closeout" }) === false);
  check("R2R2 active 但缺 command → false", isCloseoutWriter({ active: true }) === false);
  check("R2R2 null/undefined → false",
        isCloseoutWriter(null) === false && isCloseoutWriter(undefined) === false);

  // ---- P1-2:closeoutWriterRunning 并入 closeoutUIRunning(经 seam + updateCloseoutUI) ----
  const btn = global.document.querySelector("#force-closeout-btn");
  _setCloseoutStateForTest({
    finalStatus: { frozen: true, finalized: false, missing_page_price_rows: 0, force_closeout_limit: 20 },
  });
  // a. scheduler closeout(writer 权威)持锁:即使 action 权威为空也必须"收口中…"
  _setCloseoutStateForTest({ writerRunning: true, actionInFlight: false, backendRunning: false });
  btn.disabled = false; btn.textContent = "立即收口";
  updateCloseoutUI();
  check("R2R2 scheduler closeout writer 持锁 → disabled+收口中…(actions 为空也禁用)",
        btn.disabled === true && btn.textContent === "收口中…",
        btn.disabled + "/" + btn.textContent);
  // b. 普通 tick 持锁:不得误判收口中
  _setCloseoutStateForTest({ writerRunning: false });
  updateCloseoutUI();
  check("R2R2 普通 tick(writerRunning=false)→ enabled+强制收口(不误判收口中)",
        btn.disabled === false && btn.textContent === "强制收口",
        btn.disabled + "/" + btn.textContent);
  // c. Dashboard action 内存丢失(进程重启)但 writer closeout 持锁:仍禁用
  _setCloseoutStateForTest({ writerRunning: true, backendRunning: false, actionInFlight: false });
  updateCloseoutUI();
  check("R2R2 action 内存丢失但 writer closeout → disabled+收口中…",
        btn.disabled === true && btn.textContent === "收口中…",
        btn.disabled + "/" + btn.textContent);
  // d. Dashboard action RUNNING(经典后端权威路径)→ disabled
  _setCloseoutStateForTest({ backendRunning: true });
  updateCloseoutUI();
  check("R2R2 Dashboard action RUNNING → disabled+收口中…",
        btn.disabled === true && btn.textContent === "收口中…",
        btn.disabled + "/" + btn.textContent);

  // ---- P2-2 hydration:settle 前按钮不得出现可点击"立即收口" ----
  _setCloseoutStateForTest({ summarySeen: false, actionsSeen: true });
  btn.disabled = false; btn.textContent = "立即收口";
  updateCloseoutUI();
  check("R2R2 summary 未见 settle → disabled+检查收口状态…",
        btn.disabled === true && btn.textContent === "检查收口状态…",
        btn.disabled + "/" + btn.textContent);
  _setCloseoutStateForTest({ summarySeen: true, actionsSeen: false });
  updateCloseoutUI();
  check("R2R2 actions 未见 settle → disabled+检查收口状态…",
        btn.disabled === true && btn.textContent === "检查收口状态…",
        btn.disabled + "/" + btn.textContent);
  _setCloseoutStateForTest({ summarySeen: true, actionsSeen: true });
  updateCloseoutUI();
  check("R2R2 双侧 settle 且无 running → enabled+强制收口",
        btn.disabled === false && btn.textContent === "强制收口",
        btn.disabled + "/" + btn.textContent);
  _setCloseoutStateForTest({ summarySeen: false, actionsSeen: false });
  updateCloseoutUI();
  check("R2R2 双侧都未 settle → disabled+检查收口状态…",
        btn.disabled === true && btn.textContent === "检查收口状态…",
        btn.disabled + "/" + btn.textContent);

  // ---- resolveCloseoutActionsDate:/api/actions 顶层 business_date 服务端权威 ----
  check("R2R2 actions 顶层日期恢复 bootstrap 失败场景",
        resolveCloseoutActionsDate({ business_date: "2026-09-02" }, "") === "2026-09-02");
  check("R2R2 服务端权威优先于 operator-context 兜底",
        resolveCloseoutActionsDate({ business_date: "2026-09-02" }, "2026-09-01") === "2026-09-02");
  check("R2R2 actions 无日期时回退 bootstrap",
        resolveCloseoutActionsDate(null, "2026-09-02") === "2026-09-02");
  check("R2R2 都无日期 → 空串(拒绝匹配)",
        resolveCloseoutActionsDate(null, "") === "");

  // ---- index.html 静态初始契约(JS 加载前不得出现可点击"立即收口") ----
  const fs = require("fs");
  const html = fs.readFileSync(
    path.join(__dirname, "..", "..", "app", "static", "dashboard", "index.html"), "utf-8");
  check("R2R2/fix06 index.html closeout-btn entirely removed",
        !html.includes('id="closeout-btn"') && !html.includes("立即收口"), "old button residue");
  check("fix06 index.html early export copy",
        html.includes('id="instant-export-btn"') && html.includes("临时提前出表") &&
        html.includes("下载临时提前出表") && !html.includes("当前快照"), "missing early copy");
  check("FORCE index.html 有强制收口按钮和业务缺价计数",
        html.includes('id="force-closeout-btn"') &&
        html.includes('id="missing-page-price-count"') &&
        html.includes('id="crawl-work-count"'), "missing force closeout controls");
  // 结束前复位 seam(不影响后续/既有断言)
  _setCloseoutStateForTest({ actionInFlight: false, backendRunning: false,
                             writerRunning: false, summarySeen: false, actionsSeen: false });
}

function test_force_closeout_availability() {
  let out = forceCloseoutAvailability({
    frozen: true, finalized: false, missing_page_price_rows: 7, force_closeout_limit: 20,
  });
  check("FORCE 冻结且缺价 7/20 → 可强制收口",
        out.visible === true && out.enabled === true && out.missing === 7 && out.limit === 20,
        JSON.stringify(out));
  out = forceCloseoutAvailability({
    frozen: true, finalized: false, missing_page_price_rows: 21, force_closeout_limit: 20,
  });
  check("FORCE 缺价 21/20 → 禁止", out.visible === true && out.enabled === false,
        JSON.stringify(out));
  out = forceCloseoutAvailability({
    frozen: false, finalized: false, missing_page_price_rows: 7, force_closeout_limit: 20,
  });
  check("FORCE 未冻结 → 不显示", out.visible === false && out.enabled === false,
        JSON.stringify(out));
  check("FORCE outcome 文案",
        actionOutcomeText("force-closeout", {
          status: "SUCCEEDED", outcome: { outcome: "FORCE_FINALIZED", missing_page_price_rows: 7 },
        }).includes("强制收口完成"));
}

function test_dashboard_business_date_routing() {
  check("DATE query 读取历史业务日",
        businessDateFromSearch("?date=2026-09-16") === "2026-09-16");
  check("DATE 非法日期格式拒绝",
        businessDateFromSearch("?date=2026-9-16") === "");
  check("DATE summary URL 附带业务日",
        datedApiPath("/dashboard/api/summary", "2026-09-16") ===
          "/dashboard/api/summary?date=2026-09-16");
  check("DATE 已有 query 时使用 &",
        datedApiPath("/dashboard/api/customer-price?filter=all", "2026-09-16") ===
          "/dashboard/api/customer-price?filter=all&date=2026-09-16");
  const fs = require("fs");
  const html = fs.readFileSync(
    path.join(__dirname, "..", "..", "app", "static", "dashboard", "index.html"), "utf-8");
  check("DATE 页面提供业务日期选择器",
        html.includes('id="business-date-picker"'), "missing business date picker");
}

// R3 P2-1(2026-09-03):opsUnavailable 最高优先级——operator-context 引导失败时
// 按钮必须 disabled"操作台不可用",不得出现可点"立即收口"。
function test_closeout_r3_ops_unavailable() {
  const btn = global.document.querySelector("#force-closeout-btn");
  _setCloseoutStateForTest({
    finalStatus: { frozen: true, finalized: false, missing_page_price_rows: 0, force_closeout_limit: 20 },
  });
  // bootstrapOperatorContext 失败(#closeout-status 已写"操作台不可用"):按钮同步。
  _setCloseoutStateForTest({ opsUnavailable: true, summarySeen: true, actionsSeen: true });
  btn.disabled = false; btn.textContent = "立即收口";
  updateCloseoutUI();
  check("R3 opsUnavailable → disabled+操作台不可用(不出现可点立即收口)",
        btn.disabled === true && btn.textContent === "操作台不可用",
        btn.disabled + "/" + btn.textContent);
  // 收口运行态并存时仍"操作台不可用":按钮语义=人工发起面,此时必不可能发起;
  // 运行态由阶段卡 overlay 传达,disabled 已保证不可点。
  _setCloseoutStateForTest({ opsUnavailable: true, writerRunning: true });
  updateCloseoutUI();
  check("R3 opsUnavailable+writerRunning → disabled+操作台不可用(运行态由阶段卡传达)",
        btn.disabled === true && btn.textContent === "操作台不可用",
        btn.disabled + "/" + btn.textContent);
  // 回归:opsUnavailable=false 时既有三态语义不变。
  _setCloseoutStateForTest({ opsUnavailable: false, writerRunning: true });
  updateCloseoutUI();
  check("R3 回归 opsUnavailable=false+writerRunning → disabled+收口中…",
        btn.disabled === true && btn.textContent === "收口中…",
        btn.disabled + "/" + btn.textContent);
  _setCloseoutStateForTest({});   // seen 缺省 true
  updateCloseoutUI();
  check("R3 回归 空状态(seen 缺省 true)→ enabled+强制收口",
        btn.disabled === false && btn.textContent === "强制收口",
        btn.disabled + "/" + btn.textContent);
  // 结束前复位 seam
  _setCloseoutStateForTest({});
}

// R3 P2-2(2026-09-03):pollDelay 上海时区 closeout 监视窗口 [17:55, 20:35]。
// 时间输入一律用带 offset 的 ISO,证明走 offset 换算而非本地时区;ACTIVE_MS /
// IDLE_MS 未导出,以"断言返回值 === 5000/30000"同时锁定常量未变。
function test_closeout_r3_poll_watch_window() {
  const idle = { status: { production_writer: { active: false, command: "tick" },
                           final: { finalized: false, computed_pending: 0 } } };
  // 窗口边界(上海分钟闭区间,含两端):
  check("R3 窗口前 17:54:59 上海 → IDLE 30000",
        pollDelay(idle, Date.parse("2026-09-02T09:54:59Z")) === 30000);
  check("R3 窗口起点 17:55:00 上海 → ACTIVE 5000(起点含端)",
        pollDelay(idle, Date.parse("2026-09-02T09:55:00Z")) === 5000);
  check("R3 窗口内 18:00 上海 → ACTIVE 5000",
        pollDelay(idle, Date.parse("2026-09-02T10:00:00Z")) === 5000);
  check("R3 窗口终点 20:35 上海 → ACTIVE 5000(闭区间含端)",
        pollDelay(idle, Date.parse("2026-09-02T12:35:00Z")) === 5000);
  check("R3 窗口后 20:36 上海 → IDLE 30000",
        pollDelay(idle, Date.parse("2026-09-02T12:36:00Z")) === 30000);
  // 非上海 offset 表达同一时刻(=09:55Z=17:55 上海):证明按 Asia/Shanghai 换算,
  // 不依赖浏览器/系统本地时区。
  check("R3 -07:00 offset 同一时刻 17:55 上海 → ACTIVE 5000",
        pollDelay(idle, Date.parse("2026-09-02T02:55:00-07:00")) === 5000);
  // 跨天:16:00Z 是上海次日 00:00,不在窗口。
  check("R3 跨天窗口外 上海 00:00 → IDLE 30000",
        pollDelay(idle, Date.parse("2026-09-02T16:00:00Z")) === 30000);
  // finalized + 窗口内 → IDLE:收口已出版,无需监视,恢复 idle(监视只为尽早发现
  // 自动收口启动;已终态后 5s 轮询纯属浪费)。
  const fin = { status: { production_writer: { active: false },
                          final: { finalized: true, computed_pending: 0 } } };
  check("R3 finalized+窗口内 → IDLE 30000(收口已出版恢复 idle)",
        pollDelay(fin, Date.parse("2026-09-02T10:00:00Z")) === 30000);
  // 回归:writer active / computed_pending 原判定优先级不变(窗口外仍 ACTIVE)。
  const activeWriter = { status: { production_writer: { active: true, command: "tick" },
                                   final: { finalized: false, computed_pending: 0 } } };
  check("R3 回归 writer.active=true 窗口外(03:00 上海)→ ACTIVE 5000",
        pollDelay(activeWriter, Date.parse("2026-09-01T19:00:00Z")) === 5000);
  const pending = { status: { production_writer: { active: false, command: "tick" },
                              final: { finalized: false, computed_pending: 3 } } };
  check("R3 回归 computed_pending>0 未 finalized 窗口外 → ACTIVE 5000",
        pollDelay(pending, Date.parse("2026-09-01T19:00:00Z")) === 5000);
  // inCloseoutWatchWindow 直测(导出即测试面):边界含端 + 无参走 Date.now()。
  check("R3 inCloseoutWatchWindow 边界含端",
        inCloseoutWatchWindow(Date.parse("2026-09-02T09:55:00Z")) === true &&
        inCloseoutWatchWindow(Date.parse("2026-09-02T12:35:00Z")) === true &&
        inCloseoutWatchWindow(Date.parse("2026-09-02T09:54:59Z")) === false &&
        inCloseoutWatchWindow(Date.parse("2026-09-02T12:36:00Z")) === false);
  check("R3 inCloseoutWatchWindow 无参不抛(默认 Date.now())",
        typeof inCloseoutWatchWindow() === "boolean");
}

// ---- 客户价可观测性(2026-09-03,plan §8/§9.E):状态映射 + 过滤/排序纯函数 ----
function test_customer_price_seams() {
  check("CP 状态中文映射:READY→✓ 已获取 / PENDING→● 获取中 / RETRYING→↻ 待重试",
        cpStatusCn("READY") === "✓ 已获取" && cpStatusCn("PENDING") === "● 获取中" &&
        cpStatusCn("RETRYING") === "↻ 待重试");
  check("CP 状态中文映射:MISSING 与 MISSING_PROVEN 同为 ⚠ 客户价缺失;FAILED/INVALID → ✕ 获取失败",
        cpStatusCn("MISSING") === "⚠ 客户价缺失" && cpStatusCn("MISSING_PROVEN") === "⚠ 客户价缺失" &&
        cpStatusCn("FAILED") === "✕ 获取失败" && cpStatusCn("INVALID") === "✕ 获取失败");
  check("CP 未知状态透传原文,空值显示 —(esc 由调用方负责)",
        cpStatusCn("SOMETHING_NEW") === "SOMETHING_NEW" && cpStatusCn("") === "—" &&
        cpStatusCn(null) === "—");
  check("CP 状态 pill 配色:ok/run/warn/err 分桶;R2-B MISSING_PROVEN 阻塞 → err",
        cpStatusPill("READY") === "ok" && cpStatusPill("PENDING") === "run" &&
        cpStatusPill("RETRYING") === "run" && cpStatusPill("MISSING_PROVEN") === "err" &&
        cpStatusPill("MISSING") === "err" && cpStatusPill("FAILED") === "err" &&
        cpStatusPill("INVALID") === "err" && cpStatusPill("OTHER") === "wait");
  const rows = [
    { id: "a", state: "READY" }, { id: "b", state: "MISSING" }, { id: "c", state: "PENDING" },
    { id: "d", state: "MISSING_PROVEN" }, { id: "e", state: "RETRYING" },
    { id: "f", state: "INVALID" }, { id: "g", state: "FAILED" }];
  const sorted = cpSortRows(rows);
  check("CP 排序:未完成(获取中→待重试→缺失→失败→无效)在前,证据缺席次之,已获取最后",
        JSON.stringify(sorted.map((r) => r.id)) ===
        JSON.stringify(["c", "e", "b", "g", "f", "d", "a"]));
  check("CP 排序不 mutate 入参,未知状态兜底排最前(先处理)",
        rows[0].id === "a" &&
        cpSortRows([{ id: "x", state: "MYSTERY" }, { id: "y", state: "READY" }])[0].id === "x" &&
        cpSortRows(null).length === 0);
  check("CP 过滤 unacquired:R2-B 只排除 READY(确定性缺席同属未获取)",
        ["a", "b", "c", "d", "e", "f", "g"].filter((id) =>
          cpRowMatchesFilter(rows.find((r) => r.id === id), "unacquired")).join(",") ===
        "b,c,d,e,f,g");
  check("CP 过滤 retrying / terminal:语义与后端 project_customer_price 一致",
        rows.filter((r) => cpRowMatchesFilter(r, "retrying")).map((r) => r.id).join(",") === "e" &&
        rows.filter((r) => cpRowMatchesFilter(r, "terminal")).map((r) => r.id).join(",") === "b,f,g");
  check("CP 过滤 all 与未知值防御为全部(含异常入参不抛)",
        rows.every((r) => cpRowMatchesFilter(r, "all")) &&
        rows.every((r) => cpRowMatchesFilter(r, ";drop")) &&
        cpRowMatchesFilter(null, "all") === true);
}

// ---- 2026-09-04 Review Round 2:rebuild 本地 SUPERSEDED 降级门(纯判定 seam) ----
// 只有确认的重建成功 outcome(REBUILD_DISPATCHED/QUEUED/SUBMIT_UNKNOWN/
// ALREADY_REPLACED)+ 有效 new_remote_job_id 才允许把旧任务本地降级为
// SUPERSEDED 并武装 drawer 自动切换;REBUILD_REJECTED / REBUILD_NOT_ALLOWED
// 即使带候选 new_task_name(TASK_NAME_CONFLICT 形状)也绝不 mutate 旧任务。
function test_rebuild_local_supersede_gate() {
  const LEGACY_MANUAL_JOB = { id: 30, task_name: "cnnc_current_opt_zjmi_111", state: "MANUAL_REQUIRED", superseded_by: null };

  check("重建降级门:REBUILD_DISPATCHED 带完整字段 → 允许(UI-1 正例不回归)",
        rebuildOutcomeAdmitsLocalSupersede({
          outcome: "REBUILD_DISPATCHED", new_remote_job_id: 41,
          new_task_name: "cnnc_current_opt_zjmi_222", new_batch_number: "cnnc_current_opt_zjmi_222" }) === true);

  check("重建降级门:QUEUED / SUBMIT_UNKNOWN / ALREADY_REPLACED + 有效新任务 id → 允许",
        rebuildOutcomeAdmitsLocalSupersede({ outcome: "REBUILD_QUEUED", new_remote_job_id: 41 }) === true &&
        rebuildOutcomeAdmitsLocalSupersede({ outcome: "REBUILD_SUBMIT_UNKNOWN", new_remote_job_id: 41 }) === true &&
        rebuildOutcomeAdmitsLocalSupersede({ outcome: "REBUILD_ALREADY_REPLACED", new_remote_job_id: 41 }) === true);

  check("重建降级门:REBUILD_REJECTED 带候选 new_task_name、无 new_remote_job_id → 拒绝,不武装切换、不改旧任务",
        (() => {
          const j = { ...LEGACY_MANUAL_JOB };
          // 服务端拒绝负载:候选名可能出现在错误负载里(TASK_NAME_CONFLICT 形状)。
          const oc = { outcome: "REBUILD_REJECTED", error_code: "INVALID_REMOTE_STATE",
                       new_task_name: "cnnc_current_opt_zjmi_999", new_batch_number: "cnnc_current_opt_zjmi_999" };
          // 旧前端条件(过宽)会走进 mutate 分支;新门必须拒绝。
          if (rebuildOutcomeAdmitsLocalSupersede(oc)) return false;
          // 拒绝 → 不武装 drawer 自动切换,旧任务对象保持原状。
          if (armRebuildDrawerSwitch(j.id, oc) !== null) return false;
          return j.state === "MANUAL_REQUIRED" && j.superseded_by === null && j.task_name === LEGACY_MANUAL_JOB.task_name;
        })());

  check("重建降级门:TASK_NAME_CONFLICT 形状(REBUILD_REJECTED + 候选名)同样零 mutate",
        (() => {
          const j = { ...LEGACY_MANUAL_JOB };
          const oc = { outcome: "REBUILD_REJECTED", error_code: "TASK_NAME_CONFLICT",
                       reason: "replacement task name already exists", new_task_name: "cnnc_current_opt_zjmi_888" };
          if (rebuildOutcomeAdmitsLocalSupersede(oc)) return false;
          if (armRebuildDrawerSwitch(j.id, oc) !== null) return false;
          return j.state === "MANUAL_REQUIRED" && j.superseded_by === null;
        })());

  check("重建降级门:REBUILD_NOT_ALLOWED / 未知 outcome / 缺 new_remote_job_id / 非法 id / 非对象 → 拒绝",
        rebuildOutcomeAdmitsLocalSupersede({ outcome: "REBUILD_NOT_ALLOWED", new_remote_job_id: 41 }) === false &&
        rebuildOutcomeAdmitsLocalSupersede({ outcome: "SOMETHING_ELSE", new_remote_job_id: 41 }) === false &&
        rebuildOutcomeAdmitsLocalSupersede({ outcome: "REBUILD_DISPATCHED", new_task_name: "n" }) === false &&
        rebuildOutcomeAdmitsLocalSupersede({ outcome: "REBUILD_DISPATCHED", new_remote_job_id: 0 }) === false &&
        rebuildOutcomeAdmitsLocalSupersede({ outcome: "REBUILD_DISPATCHED", new_remote_job_id: -1 }) === false &&
        rebuildOutcomeAdmitsLocalSupersede({ outcome: "REBUILD_DISPATCHED" }) === false &&
        rebuildOutcomeAdmitsLocalSupersede(null) === false &&
        rebuildOutcomeAdmitsLocalSupersede("REBUILD_DISPATCHED") === false);
}

// ---- 2026-09-04 hotfix:rebuild 成功后 drawer 自动切到替代任务(纯判定 seam) ----
function test_rebuild_drawer_switch_seam() {
  const jobs = [
    { id: 30, task_name: "cnnc_current_opt_zjmi_111", state: "SUPERSEDED" },
    { id: 41, task_name: "cnnc_current_opt_zjmi_222", state: "SUBMITTED" }];

  check("重建切换:替代任务已在投影 → switch 到新任务对象",
        (() => {
          const pending = armRebuildDrawerSwitch(30, { new_remote_job_id: 41, new_task_name: "cnnc_current_opt_zjmi_222" });
          const r = resolveRebuildDrawerSwitch(jobs, pending);
          return r.action === "switch" && r.job.id === 41 && r.job.task_name === "cnnc_current_opt_zjmi_222";
        })());

  check("重建切换:替代任务尚未进投影 → wait + 明确同步文案(含新任务名)",
        (() => {
          const pending = armRebuildDrawerSwitch(30, { new_remote_job_id: 42, new_task_name: "cnnc_current_opt_zjmi_333" });
          const r = resolveRebuildDrawerSwitch(jobs, pending);
          return r.action === "wait" &&
            r.message.indexOf("旧任务已被替代") !== -1 &&
            r.message.indexOf("cnnc_current_opt_zjmi_333") !== -1 &&
            r.message.indexOf("正在同步状态") !== -1;
        })());

  check("重建切换:缺 new_task_name 时文案回退为新任务 id,绝不回退旧视图",
        (() => {
          const pending = armRebuildDrawerSwitch(30, { new_remote_job_id: 43 });
          const r = resolveRebuildDrawerSwitch(jobs, pending);
          return r.action === "wait" && r.message.indexOf("#43") !== -1;
        })());

  check("重建切换:无 new_remote_job_id / 新旧同 id / 入参异常 → 不武装或 none",
        armRebuildDrawerSwitch(30, {}) === null &&
        armRebuildDrawerSwitch(30, { new_remote_job_id: 30 }) === null &&
        armRebuildDrawerSwitch("30", { new_remote_job_id: "30" }) === null &&
        resolveRebuildDrawerSwitch(jobs, null).action === "none" &&
        resolveRebuildDrawerSwitch(null, { oldJobId: "30", newJobId: "41", newTaskName: "x" }).action === "wait" &&
        resolveRebuildDrawerSwitch(jobs, undefined).action === "none");

  check("重建切换:id 比较一律字符串化(数字/字符串 id 混排不漏判)",
        (() => {
          const pending = armRebuildDrawerSwitch("30", { new_remote_job_id: "41", new_task_name: "n" });
          const r = resolveRebuildDrawerSwitch([{ id: "41", task_name: "n" }], pending);
          return r.action === "switch" && r.job.id === "41";
        })());
}

// ---- 2026-09-04:生产运行版本(Production Deployment Identity)状态文案 seam ----
// piStatusText 七态中文句逐字匹配(与后端 comparison.version_status 枚举一一对应);
// piWorkingTreeText 工作区四态;piStatusWord 折叠卡 chips 短词。
function test_production_identity_seams() {
  check("PI 状态文案:七态中文句逐字匹配,未知/null 兜底",
        piStatusText("MATCH") === "✅ 当前生产代码与 GitHub 生产分支一致" &&
        piStatusText("CODE_CHANGED_AFTER_PROCESS_START") === "⚠ 代码已更新但进程未重启(进程仍在运行旧版本)" &&
        piStatusText("BEHIND") === "⚠ 当前生产机运行版本落后于 GitHub Production HEAD" &&
        piStatusText("AHEAD") === "⚠ 本地存在未推送的生产提交" &&
        piStatusText("REMOTE_DIFFERS") === "⚠ 本机代码与 GitHub 生产分支不一致" &&
        piStatusText("REMOTE_UNKNOWN") === "GitHub 生产分支 HEAD 暂不可达(本地版本状态未知)" &&
        piStatusText("UNKNOWN") === "运行版本状态未知" &&
        piStatusText(null) === "运行版本状态未知" &&
        piStatusText("SOMETHING") === "运行版本状态未知");
  check("PI 工作区文案:CLEAN/仅运行产物/含代码改动/未知(含异常入参不抛)",
        piWorkingTreeText({ working_tree: "CLEAN" }) === "CLEAN" &&
        piWorkingTreeText({ working_tree: "DIRTY", dirty: { classification: "ALL_ARTIFACTS" } }) === "DIRTY(仅运行产物)" &&
        piWorkingTreeText({ working_tree: "DIRTY", dirty: { classification: "HAS_CODE_CHANGES" } }) === "DIRTY(含代码改动)" &&
        piWorkingTreeText({ working_tree: "DIRTY" }) === "DIRTY" &&
        piWorkingTreeText({ working_tree: "UNKNOWN" }) === "未知" &&
        piWorkingTreeText(null) === "未知");
  check("PI chips 短词:六态 + 未知兜底",
        piStatusWord("MATCH") === "版本一致" &&
        piStatusWord("CODE_CHANGED_AFTER_PROCESS_START") === "代码已更新未重启" &&
        piStatusWord("BEHIND") === "落后远端" &&
        piStatusWord("AHEAD") === "领先远端" &&
        piStatusWord("REMOTE_DIFFERS") === "与远端不一致" &&
        piStatusWord("REMOTE_UNKNOWN") === "远端不可达" &&
        piStatusWord("UNKNOWN") === "未知" &&
        piStatusWord(undefined) === "未知");
}

function _manualTimers() {
  const tasks = new Map();
  let nextId = 1;
  return {
    tasks,
    api: {
      setTimeout(fn, ms) { const id = nextId++; tasks.set(id, { fn, ms }); return id; },
      clearTimeout(id) { tasks.delete(id); },
    },
    takeDelay(ms) {
      for (const [id, task] of Array.from(tasks.entries())) {
        if (ms === undefined || task.ms === ms) { tasks.delete(id); return task.fn; }
      }
      return null;
    },
  };
}
const _tick = () => new Promise((resolve) => setImmediate(resolve));

function test_live_facts_same_evidence_and_invalid_removes_alert() {
  const payload = {
    business_date: "2026-12-21", server_time: "2026-12-21T09:27:00+00:00",
    customer: { available: true, count: 101, observed_at: "2026-12-21T09:24:00+00:00" },
    saas: { available: true, count: 88, observed_at: "2026-12-21T09:24:00+00:00" },
    growth_watch: { state: "STALLED", text: "截至 17:27，已 15 分钟未观察到客户数新高" },
    closeout: { state: "FINALIZING" }, writer: { active: false },
    handoff: { state: "PENDING" },
    delivery: {
      final: { available: true, delivery_id: "final_abc", mode: "forced", attention: "CWX" },
      snapshot: { available: true, delivery_id: "exp_" + "a".repeat(32), row_count: 12 },
    },
  };
  const ok = liveFactsView(payload, { invalid: false });
  check("LIVE fact view: count and prompt come from same payload",
    ok.growthText === payload.growth_watch.text && ok.detail.includes("101") && ok.detail.includes("88") && ok.tone === "warn");
  check("LIVE fact view: formal and early links are separate controlled IDs",
    ok.finalUrl.includes("/deliveries/formal/final_abc") && ok.snapshotUrl.includes("/deliveries/early/exp_") &&
    ok.finalUrl !== ok.snapshotUrl && ok.filesText.includes("forced") && ok.filesText.includes("CWX") &&
    ok.filesText.includes("临时提前出表"));
  const stale = liveFactsView(payload, { invalid: true });
  check("LIVE fact view: connection failure invalidates alert and keeps last facts labeled stale",
    stale.tone === "stale" && stale.growthText.includes("数据已过期") && !stale.growthText.includes("15 分钟") &&
    stale.detail.includes("最后可信数据") && stale.detail.includes("101"));
  const manual = liveFactsView({
    ...payload,
    handoff: {
      state: "BLOCKED",
      reason_code: "AUTO_OPPORTUNITIES_EXHAUSTED",
      manual_action_required: true,
      next_action: "请在 Dashboard 查看具体原因并使用人工收口入口；不跨日重放",
    },
  }, { invalid: false });
  check("LIVE fact view: exhausted handoff shows read-only manual action hint",
    manual.filesText.includes("18点交接：BLOCKED（AUTO_OPPORTUNITIES_EXHAUSTED）") &&
    manual.filesText.includes("需人工处理") && manual.filesText.includes("人工收口入口"));
  const integrity = liveFactsView({
    ...payload,
    handoff: {
      state: "BLOCKED",
      reason_code: "DONE_FINAL_VERIFICATION_FAILED",
      manual_action_required: true,
      integrity_error: true,
      next_action: "禁止自动重做，请人工核对正式文件、清单哈希与登记",
    },
  }, { invalid: false });
  check("LIVE fact view: post-DONE formal integrity anomaly is explicit",
    integrity.filesText.includes("DONE_FINAL_VERIFICATION_FAILED") &&
    integrity.filesText.includes("需人工处理") && integrity.filesText.includes("禁止自动重做"));
}

async function test_live_sync_polls_3s_coalesces_and_ignores_cross_date() {
  const timers = _manualTimers();
  const state = { date: "2026-12-21", visible: true, now: 1000 };
  const calls = [];
  const data = [];
  const errors = [];
  function fetchLive(date, opts) {
    return new Promise((resolve, reject) => {
      const entry = { date, opts, resolve, reject };
      calls.push(entry);
      opts.signal.addEventListener("abort", () => {
        const e = new Error("aborted"); e.name = "AbortError"; reject(e);
      });
    });
  }
  const c = createLiveSyncController({
    fetchLive, currentDate: () => state.date, visible: () => state.visible,
    nowMs: () => state.now, timers: timers.api, timeoutMs: 5000,
    onData: (p) => data.push(p), onError: (e) => errors.push(e),
  });
  const payloadA = { business_date: state.date, revision: "A", next_poll_ms: 3000 };
  const first = c.run("start");
  check("LIVE sync: starts one request", calls.length === 1 && calls[0].date === state.date);
  check("LIVE sync: focus/manual while in flight only marks one coalesced catch-up",
    c.onFocus().coalesced === true && c.onVisible().coalesced === true && calls.length === 1);
  calls[0].resolve({ status: 200, json: async () => payloadA });
  await first; await _tick();
  check("LIVE sync: response renders newest payload once", data.length === 1 && data[0].revision === "A");
  // Execute the coalesced zero-delay catch-up: one follow-up request, no pile-up.
  let zero = timers.takeDelay(0);
  check("LIVE sync: coalesced catch-up scheduled", typeof zero === "function");
  if (zero) {
    zero(); await _tick();
    check("LIVE sync: coalesced catch-up issues exactly one extra request", calls.length === 2);
    // Change business date while the old-date response is still in flight.
    state.date = "2026-12-22";
    state.now = 4000;
    c.setDate();
    const old = calls[1];
    old.resolve({ status: 200, json: async () => ({ revision: "OLD-DATE" }) });
    await _tick(); await _tick();
    check("LIVE sync: late response from old date cannot overwrite", data.length === 1);
    const follow = Array.from(timers.tasks.entries()).find(([, t]) => t.ms === 0);
    if (follow) { timers.tasks.delete(follow[0]); follow[1].fn(); await _tick(); }
    check("LIVE sync: new date issues a fresh request", calls.length === 3 && calls[2].date === "2026-12-22");
    calls[2].resolve({ status: 200, json: async () => ({ revision: "B", next_poll_ms: 3000 }) });
    await _tick(); await _tick();
    check("LIVE sync: only new-date payload is applied", data.length === 2 && data[1].revision === "B");
    check("LIVE sync: successful next poll honours server ~3s cadence",
      Array.from(timers.tasks.values()).some((t) => t.ms === 3000));
  }
  // Hidden pauses scheduling; visible/focus/online/pageshow are coalesced wake reasons.
  state.visible = false; c.onHidden();
  check("LIVE sync: hidden clears timer", timers.tasks.size === 0);
  const skipped = await c.run("poll");
  check("LIVE sync: hidden run performs no fetch", skipped.skipped === "hidden" && calls.length === 3);
  state.visible = true; state.now = 5000;
  c.onVisible(); c.onFocus(); c.onOnline();
  check("LIVE sync: visible/focus/online wake coalesces to one request", calls.length === 4);
  calls[3].resolve({ status: 304 });
  await _tick(); await _tick();
  check("LIVE sync: 304 only refreshes connection time, not data timestamp",
    c.state.lastSyncAt === 5000 && c.state.lastSuccessAt === 4000 && data.length === 2);
  // Connection failure keeps last facts marked offline; next retry is bounded.
  zero = timers.takeDelay(0) || timers.takeDelay(3000);
  if (zero) zero(); await _tick();
  const errCall = calls[calls.length - 1];
  errCall.reject(new Error("network down"));
  await _tick(); await _tick();
  check("LIVE sync: error flags offline and retains cached facts for stale display",
    c.state.offline === true && c.state.latest && c.state.latest.revision === "B" && errors.length === 1);
  const delays = Array.from(timers.tasks.values()).map((t) => t.ms);
  check("LIVE sync: reconnect backoff is bounded (not hot loop)", delays.includes(1000));
  state.now = 6000;
  c.onOnline();
  check("LIVE sync: online reconnect immediately replaces the backoff wait",
    calls.length === 6 && c.state.inFlight === true);
  calls[5].resolve({
    status: 200, json: async () => ({ revision: "C", next_poll_ms: 3000 }),
  });
  await _tick(); await _tick();
  check("LIVE sync: reconnect recovery clears offline and applies fresh payload",
    c.state.offline === false && c.state.error === null &&
    c.state.latest.revision === "C" && data.length === 3 && data[2].revision === "C");
  c.stop();
}

async function test_live_sync_multi_tab_and_hidden_inflight_recovery() {
  const timersA = _manualTimers();
  const timersB = _manualTimers();
  let visibleA = true;
  const callsA = [];
  const callsB = [];
  const dataA = [];
  const dataB = [];
  function fetchQueue(queue) {
    return (_date, opts) => new Promise((resolve, reject) => {
      const entry = { resolve, reject };
      queue.push(entry);
      opts.signal.addEventListener("abort", () => {
        const error = new Error("aborted"); error.name = "AbortError"; reject(error);
      });
    });
  }
  const a = createLiveSyncController({
    fetchLive: fetchQueue(callsA), currentDate: () => "2026-12-21",
    visible: () => visibleA, nowMs: () => 1000, timers: timersA.api, timeoutMs: 5000,
    onData: (p) => dataA.push(p), onError: () => {},
  });
  const b = createLiveSyncController({
    fetchLive: fetchQueue(callsB), currentDate: () => "2026-12-21",
    visible: () => true, nowMs: () => 1000, timers: timersB.api, timeoutMs: 5000,
    onData: (p) => dataB.push(p), onError: () => {},
  });
  a.run("tab-a-start");
  b.run("tab-b-start");
  check("LIVE tabs: two tabs each issue their own read", callsA.length === 1 && callsB.length === 1);
  callsB[0].reject(new Error("tab-b network down"));
  await _tick(); await _tick();
  check("LIVE tabs: one tab offline does not mark the other offline or overwrite it",
    b.state.offline === true && a.state.offline === false &&
    a.state.inFlight === true && dataA.length === 0 && dataB.length === 0);
  callsA[0].resolve({
    status: 200, json: async () => ({ revision: "A1", next_poll_ms: 3000 }),
  });
  await _tick(); await _tick();
  check("LIVE tabs: each tab keeps its own latest payload update",
    dataA.length === 1 && dataA[0].revision === "A1" &&
    dataB.length === 0 && b.state.latest === null);
  b.onOnline();
  check("LIVE tabs: tab B reconnect fetches only B", callsB.length === 2 && callsA.length === 1);
  callsB[1].resolve({
    status: 200, json: async () => ({ revision: "B1", next_poll_ms: 3000 }),
  });
  await _tick(); await _tick();
  check("LIVE tabs: recovered tab B updates without changing tab A facts",
    b.state.offline === false && dataB.length === 1 && dataB[0].revision === "B1" &&
    a.state.latest.revision === "A1" && dataA.length === 1);
  // Hidden while a request is in flight: no new timer is registered; returning
  // visible immediately starts one fresh request and eventually schedules 3s.
  const nextA = timersA.takeDelay(3000);
  check("LIVE tabs/hidden: tab A has its own ~3s timer", typeof nextA === "function");
  if (nextA) {
    nextA();
    await _tick();
    const last = callsA[callsA.length - 1];
    visibleA = false;
    a.onHidden();
    check("LIVE hidden: in-flight response is still allowed to settle but no timer is armed",
      !Array.from(timersA.tasks.values()).some((t) => t.ms === 3000) &&
      a.state.inFlight === true);
    last.resolve({
      status: 200, json: async () => ({ revision: "A2", next_poll_ms: 3000 }),
    });
    await _tick(); await _tick();
    check("LIVE hidden: settled response retained while hidden, schedule remains paused",
      dataA.length === 2 && dataA[1].revision === "A2" && timersA.tasks.size === 0);
    visibleA = true;
    a.onVisible();
    check("LIVE hidden: return to visible immediately fetches once",
      callsA.length === 3 &&
      !Array.from(timersA.tasks.values()).some((t) => t.ms === 3000));
    callsA[2].resolve({
      status: 200, json: async () => ({ revision: "A3", next_poll_ms: 3000 }),
    });
    await _tick(); await _tick();
    check("LIVE hidden: recovered tab resumes bounded 3s polling",
      dataA.length === 3 && dataA[2].revision === "A3" &&
      Array.from(timersA.tasks.values()).some((t) => t.ms === 3000));
  }
  a.stop();
  b.stop();
}

async function test_sf_remaining_ttl_schedules_about_three_seconds() {
  const clock = makeClock();
  let due = 0;
  let polls = 0;
  const deps = {
    visible: () => true,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    get intervalMs() { return sfDelayMs(due, clock.now()); },
    poll: async () => {
      polls += 1;
      const payload = { next_refresh_ms: 3050 };
      due = clock.now() + Math.max(1000, Number(payload.next_refresh_ms));
      return payload;
    },
  };
  const poller = createSaasFlowPoller(deps);
  await poller.run();
  const firstDelays = clock.delays();
  check("SF TTL: cache age 57s/TTL 60s next refresh is ~3.05s instead of a long cycle",
    polls === 1 && clock.pending() === 1 &&
    Math.abs(firstDelays[0] - 3050) <= 1,
    JSON.stringify(firstDelays));
  clock.advance(3049);
  await flush();
  check("SF TTL: timer has not fired before the remaining cache lifetime", polls === 1);
  clock.advance(1);
  await flush();
  check("SF TTL: timer fires at ~3.05s and schedules the next remaining lifetime",
    polls === 2 && clock.pending() === 1 && Math.abs(clock.delays()[0] - 3050) <= 1,
    JSON.stringify(clock.delays()));
  poller.stop();
}

(async () => {
  await test_304_keeps_sync_fresh_without_rerender();
  await test_hidden_pauses_and_visible_resumes();
  await test_schedule_refuses_when_hidden();
  await test_no_duplicate_poll_chains();
  await test_offline_retry_then_recover();
  test_safe_progress_text();
  await test_sf_polls_independently_of_summary_304();
  await test_sf_hidden_pauses_and_visible_resumes();
  await test_sf_inflight_dedup();
  test_sf_partial_notice_three_states();
  test_sf_tree_shows_routing_evidence_incomplete();
  test_sf_tree_head_uses_cross_day_open_scope();
  test_customer_saas_coverage_text();
  test_sf_growth_after_cutoff_text_not_normal();
  test_r2_crawler_tree_uses_callback_evidence_labels();
  test_r2_review_p1_3_parent_label_no_contradiction();
  test_job_progress_cell();
  test_progress_detail();
  test_remote_job_diagnostic_view();
  test_output_display_name();
  await test_action_client_post_dedup_and_poll();
  await test_action_client_error_and_timeout();
  await test_action_client_headers();
  await test_fix06_action_client_refresh_with_status_and_early_guard();
  test_action_outcome_text();
  test_r2_case22_login_required_covers_recovery_failure();
  test_cnnc_auth_view_seam();
  test_cnnc_auth_view_manual_recovery_text();
  test_cnnc_auth_auto_expand_only_opens();
  test_cnnc_auth_meta_renders_manual_recovery_and_error();
  test_cnnc_login_notice_text_three_states();
  test_cnnc_auth_view_curl_refresh_text();
  test_cnnc_auth_meta_renders_curl_refresh_text();
  test_cnnc_curl_refresh_notice_text_three_states();
  test_fmt_shanghai_datetime();
  await test_cnnc_fetcher_ok();
  await test_cnnc_fetcher_failure_keeps_chain();
  await test_cnnc_fetcher_timeout_recovers();
  await test_cnnc_fetcher_inflight_dedup();
  await test_sf_poller_broken_poll_still_schedules();
  test_index_html_disk_contract();
  test_closeout_running_seam();
  test_force_closeout_availability();
  test_dashboard_business_date_routing();
  test_closeout_overlay_survives_summary_rerenders();
  test_closeout_r2_round2();
  test_closeout_r3_ops_unavailable();
  test_closeout_r3_poll_watch_window();
  test_customer_price_seams();
  test_rebuild_local_supersede_gate();
  test_rebuild_drawer_switch_seam();
  test_production_identity_seams();
  test_local_fallback_visible_metrics();
  test_performance_view_seams();
  check("service TTL schedules only remaining time", sfDelayMs(63000, 59000) === 4000 && sfDelayMs(800, 900) === 1000);
  const css = require("fs").readFileSync(path.join(__dirname, "../../app/static/dashboard/app.css"), "utf8");
  check("STALLED has a visible warning style", css.includes(".live-growth.tone-warn"));
  check("STALLED warning style is explicit high-contrast amber",
    /\.live-growth\.tone-warn\s*\{[^}]*background:\s*#ffe3a3[^}]*color:\s*#753400[^}]*font-weight:\s*700/.test(css));
  check("UNKNOWN/stale live style is neutral instead of warning",
    /\.live-growth\.tone-stale,\s*\.live-growth\.tone-unknown\s*\{[^}]*background:\s*#edf1f5/.test(css));
  test_live_facts_same_evidence_and_invalid_removes_alert();
  await test_live_sync_polls_3s_coalesces_and_ignores_cross_date();
  await test_live_sync_multi_tab_and_hidden_inflight_recovery();
  await test_sf_remaining_ttl_schedules_about_three_seconds();
  if (failed === 0) { console.log("ALL PASS"); process.exit(0); }
  console.error(failed + " failing checks");
  process.exit(1);
})();
