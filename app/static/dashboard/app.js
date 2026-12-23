(function () {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g,
    (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const ACTIVE_MS = 5000, IDLE_MS = 30000, RETRY_MS = 10000;

  function businessDateFromSearch(search) {
    const value = new URLSearchParams(String(search || "")).get("date") || "";
    return /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : "";
  }
  const requestedBusinessDate = typeof window !== "undefined"
    ? businessDateFromSearch(window.location && window.location.search)
    : "";
  function datedApiPath(path, dateValue) {
    const date = String(dateValue || "");
    if (!date) return path;
    return path + (path.indexOf("?") === -1 ? "?" : "&") + "date=" + encodeURIComponent(date);
  }

  // ---- 轮询控制器(纯逻辑 seam,无 DOM;tests/js/run_dashboard_js_tests.js 直接驱动) ----
  // 语义(Review Fix Round 1 P2-1/P2-2):
  //   200 → 记一次成功同步 + 渲染内容 + 按状态排程;
  //   304 → 记一次成功同步,不重渲染,继续排程(数据没变不等于连接断了);
  //   失败 → 不记成功同步,进入 offline,仅在页面可见时排重试;
  //   页面隐藏 → 清除待触发 timer 且不再注册下一次;回到前台 → 立即补刷;
  //   在途 poll 期间重复触发(人工刷新连点)直接忽略,保证只有一条轮询链。
  function createPollController(deps) {
    const st = { timer: null, inFlight: false, lastPayload: null };
    function clearTimer() {
      if (st.timer !== null) { deps.clearTimeout(st.timer); st.timer = null; }
    }
    function schedule(payload) {
      clearTimer();
      if (!deps.visible()) return false;   // 不可见:不注册下一次 timer
      st.timer = deps.setTimeout(() => { st.timer = null; run(); }, deps.delay(payload));
      return true;
    }
    async function run() {
      if (st.inFlight) return;
      st.inFlight = true;
      try {
        const res = await deps.poll();
        if (res.status === 304) { deps.onSync(); schedule(st.lastPayload); return; }
        if (!res.status || res.status < 200 || res.status >= 300) throw new Error("HTTP " + res.status);
        st.lastPayload = res.payload;
        deps.onSync();
        deps.onContent(res.payload);
        schedule(res.payload);
      } catch (e) {
        deps.onOffline();
        clearTimer();
        if (deps.visible()) {
          st.timer = deps.setTimeout(() => { st.timer = null; run(); }, deps.retryDelay);
        }
      } finally {
        st.inFlight = false;
      }
    }
    return {
      run, schedule,
      onHidden: clearTimer,
      onVisible: () => { if (!st.inFlight) run(); },
      stop: clearTimer,
    };
  }

  let etag = null, lastSyncAt = null;

  function fmtAgoSeconds(s) {
    return s < 60 ? `${Math.round(s)} 秒前` : `${Math.round(s / 60)} 分钟前`;
  }
  function fmtAgoMs(ms) { return fmtAgoSeconds(Math.max(0, (Date.now() - ms) / 1000)); }
  function fmtAgo(iso) { return fmtAgoMs(new Date(iso).getTime()); }
  function fmtAgoAt(iso, nowMs) { return fmtAgoSeconds(Math.max(0, (nowMs - new Date(iso).getTime()) / 1000)); }
  // Bug1:后端全链路存 UTC ISO,展示必须固定为上海时区;不依赖系统/浏览器时区,
  // 也绝不做 +8 算术(时间戳可带任意 offset)。输出 "YYYY-MM-DD HH:mm:ss"。
  function fmtShanghaiDateTime(iso) {
    if (iso === null || iso === undefined || iso === "") return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Shanghai", hour12: false,
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit",
    }).formatToParts(d);
    const get = (type) => {
      const p = parts.find((x) => x.type === type);
      return p ? p.value : "";
    };
    const hour = get("hour") === "24" ? "00" : get("hour");   // 个别 ICU 小时档输出 24
    return get("year") + "-" + get("month") + "-" + get("day") + " " +
      hour + ":" + get("minute") + ":" + get("second");
  }
  function setLive(ok, text) {
    $("#live").textContent = text;
    $("#live-dot").className = "dot" + (ok ? "" : " err");
  }
  // P2-1:首页"实时/最后同步"基于最后一次成功 HTTP 200 或 304,而不是 payload
  // generated_at——连续 304 的稳态必须显示刚刚同步,否则用户误以为页面卡死。
  function updateLive() {
    const offline = document.body.classList.contains("offline");
    if (offline) { setLive(false, "⚠ 连接中断,正在重试"); return; }
    if (lastSyncAt) setLive(true, "实时 · 最后同步 " + fmtAgoMs(lastSyncAt));
    else setLive(true, "实时 · 连接中…");
  }

  async function fetchSummary() {
    const headers = {};
    if (etag) headers["If-None-Match"] = etag;
    const res = await fetch(datedApiPath("/dashboard/api/summary", requestedBusinessDate), { headers });
    if (res.status === 304) return { status: 304 };
    if (!res.ok) return { status: res.status };
    etag = res.headers.get("ETag");
    return { status: res.status, payload: await res.json() };
  }
  function pollDelay(payload, nowMs) {
    const st = (payload && payload.status) || {};
    const finalized = st.final && st.final.finalized;
    const active = (st.production_writer && st.production_writer.active) ||
      (st.final && st.final.computed_pending > 0 && !finalized);
    if (active) return ACTIVE_MS;
    if (!finalized && inCloseoutWatchWindow(nowMs)) return ACTIVE_MS;   // 自动收口窗口监视
    return IDLE_MS;
  }
  // R3 P2-2:上海时区 closeout 监视窗口 [17:55, 20:35](分钟闭区间,含两端):
  // Scheduler 18:00 自动 closeout 会让 writer 持锁,idle 30s 轮询最坏 30s 后才反映;
  // 窗口内即使当前 idle 也用 5s,让按钮/阶段卡在自动收口启动后 ≤5s 内跟上。显式
  // Asia/Shanghai 换算,不依赖浏览器/系统本地时区。finalized 后收口已出版,无需
  // 监视,恢复 idle。
  const CLOSEOUT_WATCH_START_MIN = 17 * 60 + 55;
  const CLOSEOUT_WATCH_END_MIN = 20 * 60 + 35;
  function shanghaiMinutesOfDay(nowMs) {
    const parts = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Shanghai", hour12: false,
      hour: "2-digit", minute: "2-digit",
    }).formatToParts(new Date(nowMs));
    const get = (type) => Number((parts.find((p) => p.type === type) || {}).value || 0);
    const hour = get("hour") === 24 ? 0 : get("hour");   // 个别 ICU 小时档输出 24
    return hour * 60 + get("minute");
  }
  function inCloseoutWatchWindow(nowMs) {
    const m = shanghaiMinutesOfDay(nowMs === undefined ? Date.now() : nowMs);
    return m >= CLOSEOUT_WATCH_START_MIN && m <= CLOSEOUT_WATCH_END_MIN;
  }
  const ctl = createPollController({
    poll: fetchSummary,
    delay: pollDelay,
    retryDelay: RETRY_MS,
    visible: () => document.visibilityState === "visible",
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (t) => clearTimeout(t),
    onSync: () => { lastSyncAt = Date.now(); document.body.classList.remove("offline"); updateLive(); },
    onContent: (p) => render(p),
    onOffline: () => { document.body.classList.add("offline"); updateLive(); },
  });

  function render(p) {
    // 首个成功 summary 即完成 summary 侧 hydration;writer 权威先于 overlay 计算,
    // closeoutRunning 覆盖必须施加在每次 summary 重渲上(5s 重刷不打回"○ 等待")。
    closeoutSummarySeen = true;
    if (p.status && p.status.business_date) {
      const priorDate = businessDate;
      businessDate = String(p.status.business_date);
      if (priorDate !== businessDate && typeof liveSync !== "undefined") {
        liveSync.setDate();
        if (priorDate) { sfNextDue = 0; sfPoller.run(); }
      }
    }
    closeoutWriterRunning = isCloseoutWriter(p.status && p.status.production_writer);
    renderHero(p.overall); renderAttention(p.overall.attention);
    renderStages(applyCloseoutRunningOverlay(p.overall.stages, { closeoutRunning: closeoutUIRunning() }));
    renderPerf(p.performance);
    renderZs(p.overall.zs_summary);
    renderLocalFallback(p.local_fallback);
    renderCustomerPrice(p.customer_price);
    renderFinal(p.overall, p.status); renderMeta(p);
    renderJobs(p.jobs);
    window._timelines = p.timelines;
    renderTech(p.status);
    updateCloseoutUI();
    // Review P1-4:SaaS Flow 有独立轮询生命周期,不再依赖 summary 的 200 render;
    // summary 连续 304 时 SaaS Flow 仍按自身 ~60s 周期刷新。
  }
  function renderHero(o) {
    const h = $("#hero");
    h.className = "hero " + o.color;
    $("#hero .word").textContent = (o.color === "red" ? "⚠ " : o.color === "blue" ? "● " :
      o.color === "green" ? "✓ " : "") + o.word;
    $("#hero .explain").textContent = o.explanation;
  }
  function renderAttention(items) {
    const box = $("#attn");
    const empty = box.querySelector(".empty"), ol = box.querySelector("ol");
    if (!items || !items.length) {
      box.classList.remove("has"); ol.innerHTML = ""; empty.style.display = ""; return;
    }
    box.classList.add("has"); empty.style.display = "none";
    ol.innerHTML = items.slice(0, 3).map((a) => `
      <li class="${a.level}">
        <div class="t"><span class="tag ${a.level}">${esc(a.tag)}</span>${esc(a.title)}</div>
        <div class="row"><b>问题</b> ${esc(a.problem)}</div>
        <div class="row"><b>影响</b> ${esc(a.impact)}</div>
        <div class="row"><b>系统动作</b> ${esc(a.system_action)}</div>
        <div class="row"><b>建议</b> ${esc(a.suggestion)}</div>
      </li>`).join("") +
      (items.length > 3 ? `<li class="t" style="color:var(--muted)">其余 ${items.length - 3} 项,详见技术详情</li>` : "");
  }
  function renderStages(stages) {
    $("#stages").innerHTML = (stages || []).map((s) => `
      <div class="stage ${s.state}" data-key="${s.key}">
        <div class="k">${s.name}</div>
        <div class="st">${s.state_word}</div><div class="num">${s.num}</div>
        <div class="sub">${(s.sub || []).map(([k, v]) =>
          `<div><span>${k}</span><span>${esc(outputDisplayName(v))}</span></div>`).join("")}</div>
      </div>`).join("");
    document.querySelectorAll("#stages .stage").forEach((el) =>
      el.addEventListener("click", () => el.classList.toggle("open")));
  }
  function renderZs(z) {
    const counts = $("#zs .counts");
    if (!z || !Object.keys(z).length) {
      counts.innerHTML = "<span class='lab'>暂无招商局任务</span>";
      return;
    }
    const map = [["executing", "执行中", "run"], ["awaiting_harvest", "等待回收", ""],
      ["awaiting_priority", "等待提优", ""], ["recovering", "自动恢复中", "run"],
      ["recovery_exhausted", "自动恢复已用尽", "warn"],
      ["manual", "需要人工", "err"], ["completed", "已完成", "ok"]];
    counts.innerHTML = map.map(([k, lab, cls]) =>
      `<span><span class="lab">${lab}</span><b class="${cls}">${z[k] ?? 0}</b></span>`).join("");
  }

  // ---- 客户价可观测性(2026-09-03,只读):汇总随 summary 刷新(200/304 机制
  // 驱动,无独立轮询链);明细仅在用户点击"查看明细"/过滤按钮时拉取。 ----
  // 纯逻辑 seam(tests/js 直测,无 DOM):状态中文映射与行过滤/排序。
  const CP_STATUS_CN = {
    READY: "✓ 已获取", PENDING: "● 获取中", RETRYING: "↻ 待重试",
    MISSING: "⚠ 客户价缺失", MISSING_PROVEN: "⚠ 客户价缺失",
    FAILED: "✕ 获取失败", INVALID: "✕ 获取失败",
  };
  function cpStatusCn(key) {
    return CP_STATUS_CN[key] || (key ? String(key) : "—");
  }
  function cpStatusPill(key) {
    if (key === "READY") return "ok";
    if (key === "RETRYING" || key === "PENDING") return "run";
    // R2-B:确定性缺席(MISSING_PROVEN)与缺失/失败/无效同为阻塞 → err。
    if (key === "MISSING_PROVEN" || key === "MISSING" || key === "FAILED" || key === "INVALID") return "err";
    return "wait";
  }
  // 行是否命中过滤(与后端 project_customer_price 同语义;仅用于前端已拉取数据的本地再过滤兜底)。
  function cpRowMatchesFilter(row, filter) {
    const st = row && row.state;
    if (filter === "retrying") return st === "RETRYING";
    if (filter === "terminal") return st === "MISSING" || st === "FAILED" || st === "INVALID";
    // R2-B:确定性缺席(MISSING_PROVEN)同属未获取——unacquired 只排除 READY。
    if (filter === "unacquired") return st !== "READY";
    return true;   // all(含未知 filter,防御为 all)
  }
  // 未完成优先排序:获取中→待重试→缺失→失败→无效,证据缺席次之,已获取最后。
  const CP_ORDER = { PENDING: 0, RETRYING: 1, MISSING: 2, FAILED: 3, INVALID: 4, MISSING_PROVEN: 5, READY: 6 };
  function cpSortRows(rows) {
    return (Array.isArray(rows) ? rows : []).slice()
      .sort((a, b) => (CP_ORDER[a && a.state] ?? CP_ORDER.PENDING) - (CP_ORDER[b && b.state] ?? CP_ORDER.PENDING));
  }
  function renderCustomerPrice(cp) {
    const box = $("#cp-counts");
    if (!box) return;
    if (!cp) { box.textContent = "客户价汇总暂不可用"; return; }
    const pct = cp.required > 0
      ? Math.round((Number(cp.ready || 0) / Number(cp.required)) * 100) + "%"
      : "—";
    const chips = [["已获取", cp.ready, "ok"], ["获取中", cp.pending, "run"],
      ["待重试", cp.retrying, "warn"], ["缺失", cp.missing, "err"],
      ["失败", cp.failed, "err"], ["无效", cp.invalid, "err"]];
    let html = chips.map(([lab, v, cls]) =>
      `<span><span class="lab">${lab}</span><b class="${cls}">${Number(v || 0)}</b></span>`).join("");
    if (Number(cp.absent_proven || 0) > 0) {
      // R2-B:确定性缺失同为阻塞 → err 配色,与“缺失/失败/无效”一致。
      html += `<span><span class="lab">确定性缺失</span><b class="err">${Number(cp.absent_proven)}</b></span>`;
    }
    html += `<span><span class="lab">获取率</span><b>${esc(pct)}</b></span>`;
    box.innerHTML = html;
  }

  let cpFilter = "unacquired";   // 明细默认"未获取"(先看拿不到的)
  function renderCpRows(data) {
    const tbody = $("#cp-table tbody");
    const meta = $("#cp-meta");
    if (!tbody) return;
    const rows = cpSortRows((data && data.rows) || []);
    tbody.innerHTML = rows.map((r) => `
      <tr>
        <td class="mono">${esc(r.document_id || "—")}</td>
        <td class="cp-title" title="${esc(r.title || "")}">${esc(r.title || "—")}</td>
        <td class="mono">${esc(r.sku_id || "—")}</td>
        <td class="num">${r.saas_price == null ? "—" : esc(r.saas_price)}</td>
        <td class="num">${r.customer_price == null ? "—" : esc(r.customer_price)}</td>
        <td><span class="pill ${cpStatusPill(r.state)}">${esc(cpStatusCn(r.state))}</span></td>
        <td class="num">${Number(r.attempts || 0)}/${Number(r.max_attempts || 3)}</td>
        <td class="num">${r.updated_at ? esc(fmtShanghaiDateTime(r.updated_at)) : "—"}</td>
        <td class="cp-err" title="${esc(r.error_text || "")}">${r.error_text ? esc(String(r.error_text).slice(0, 40)) : "—"}</td>
      </tr>`).join("") ||
      `<tr><td colspan="9" style="color:var(--muted)">当前过滤条件下没有明细行</td></tr>`;
    if (meta) {
      const truncated = Number((data && data.truncated) || 0);
      meta.textContent = `共 ${Number((data && data.total_required) || 0)} 条需求价行,本次显示 ${rows.length}` +
        (truncated > 0 ? `(已截断 ${truncated} 条,收窄过滤条件可见更多)` : "");
    }
  }
  function markCpFilterButtons() {
    document.querySelectorAll("#cp-filters .cp-filter").forEach((b) =>
      b.classList.toggle("active", b.dataset.filter === cpFilter));
  }
  async function fetchCpRows() {
    const tbody = $("#cp-table tbody");
    if (tbody) tbody.innerHTML = `<tr><td colspan="9" style="color:var(--muted)">加载中…</td></tr>`;
    try {
      const res = await fetch(datedApiPath(
        `/dashboard/api/customer-price?filter=${encodeURIComponent(cpFilter)}`,
        businessDate || requestedBusinessDate));
      if (!res.ok) throw new Error("HTTP " + res.status);
      renderCpRows(await res.json());
    } catch (e) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="9" style="color:var(--warn)">客户价明细读取失败,请稍后重试</td></tr>`;
    }
  }
  function openCpDrawer() {
    $("#cp-drawer").classList.add("show");
    markCpFilterButtons();
    // 明细只在用户打开/切换过滤时拉取(简单、可预期);汇总行仍随 summary 刷新。
    fetchCpRows();
  }
  function wireCustomerPrice() {
    const open = $("#cp-open");
    if (open) open.addEventListener("click", openCpDrawer);
    document.querySelectorAll("#cp-filters .cp-filter").forEach((b) =>
      b.addEventListener("click", () => {
        cpFilter = b.dataset.filter || "all";
        markCpFilterButtons();
        fetchCpRows();
      }));
  }

  let lastFinalStatus = null;
  function renderFinal(o, status) {
    const f = $("#final");
    f.className = "final" + (o.final_state === "ok" ? " ok" : "");
    f.querySelector(".why").textContent = o.final_text;
    // 已 finalized(final_state != "pending",含 forced)不显示收口按钮
    const finalized = o.final_state !== "pending";
    const actionsBox = $("#final-actions");
    if (actionsBox) actionsBox.style.display = finalized ? "none" : "";
    // 输出位置:完整路径仅在已出表且 payload 提供时显示(可选中复制)
    const outBox = $("#final-output");
    const outputPath = status && status.final && status.final.output_path;
    lastFinalStatus = (status && status.final) || null;
    const finalStatus = lastFinalStatus || {};
    const missing = Number(finalStatus.missing_page_price_rows || 0);
    const limit = Number(finalStatus.force_closeout_limit || 20);
    const rawCrawl = Number(((finalStatus.blocker_summary || {}).crawl_pending) || 0);
    if ($("#missing-page-price-count")) $("#missing-page-price-count").textContent = String(missing);
    if ($("#force-closeout-limit")) $("#force-closeout-limit").textContent = String(limit);
    if ($("#crawl-work-count")) $("#crawl-work-count").textContent = String(rawCrawl);
    if (outBox) {
      if (finalized && outputPath) {
        outBox.style.display = "";
        $("#final-output-path").textContent = outputPath;
      } else {
        outBox.style.display = "none";
      }
    }
  }
  function renderMeta(p) {
    const st = p.status || {};
    $("#bizdate").textContent = "业务日期:" + (esc(st.business_date) || "—");
    const picker = $("#business-date-picker");
    if (picker && st.business_date) picker.value = String(st.business_date);
    const s = p.scheduler || {};
    $("#sched").textContent = !s.available ? "计划任务:不可用" :
      (s.running ? "计划任务:正在运行" :
       (s.last_result_cn ? "计划任务:" + s.last_result_cn :
        (s.next_run ? "下次运行:" + String(s.next_run) : "计划任务:正常")));
  }
  function localFallbackView(raw) {
    const data = raw && typeof raw === "object" ? raw : {};
    const count = (key) => Math.max(0, Number(data[key]) || 0);
    const reasons = data.reasons && typeof data.reasons === "object" ? data.reasons : {};
    const sites = data.sites && typeof data.sites === "object" ? data.sites : {};
    return {
      counts: "待处理 " + count("pending") + " · 运行中 " + count("running") +
        " · 本地成功 " + count("success") + " · 远端抢先 " + count("remote_success") +
        " · 失败 " + count("failed"),
      reasons: "触发原因: " + (Object.entries(reasons).map(([key, value]) =>
        key + " " + (Math.max(0, Number(value) || 0))).join(" · ") || "无"),
      sites: "商城: " + (Object.entries(sites).map(([site, value]) => {
        const v = value && typeof value === "object" ? value : {};
        return site + " 待处理 " + (Number(v.pending) || 0) +
          " / 运行中 " + (Number(v.running) || 0) +
          " / 成功 " + (Number(v.success) || 0) +
          " / 远端 " + (Number(v.remote_success) || 0) +
          " / 失败 " + (Number(v.failed) || 0);
      }).join(" · ") || "无"),
      links: (Array.isArray(data.links) ? data.links : []).map((item) => {
        const link = item && typeof item === "object" ? item : {};
        return String(link.mall_key || "—") + " · " + String(link.state || "PENDING") +
          " · " + String(link.source || "待定") + " · " + String(link.exact_url || "—");
      }).join("\n") || "暂无本地兜底候选链接",
    };
  }
  function renderLocalFallback(raw) {
    const view = localFallbackView(raw);
    const counts = $("#local-fallback-counts");
    const reasons = $("#local-fallback-reasons");
    const sites = $("#local-fallback-sites");
    const links = $("#local-fallback-links");
    if (counts) counts.textContent = view.counts;
    if (reasons) reasons.textContent = view.reasons;
    if (sites) sites.textContent = view.sites;
    if (links) links.textContent = view.links;
  }
  function renderJobs(jobs) {
    lastSummaryJobs = jobs || [];
    $("#jobs-table tbody").innerHTML = (jobs || []).map((j) => {
      const cell = jobProgressCell(j);
      return `
      <tr class="row" data-id="${j.id}">
        <td><span class="sw pill-${j.pill}"></span>${esc(j.mall_key)}</td>
        <td class="mono">#${j.id} · ${esc(String(j.task_name).slice(0, 18))}…</td>
        <td><span class="pill ${j.pill}">${j.pill === "ok" ? "✓" : j.pill === "err" ? "✕" :
          j.pill === "warn" ? "?" : "○"} ${esc(j.state_cn)}</span></td>
        <td class="num${cell.cls ? " " + cell.cls : ""}">${esc(cell.text)}</td>
        <td class="num">${j.harvest_attempts} 次</td>
        <td class="num">${j.updated_at ? fmtAgo(j.updated_at) : "—"}</td>
      </tr>`; }).join("");
    document.querySelectorAll("#jobs-table tr.row").forEach((tr) =>
      tr.addEventListener("click", () => openDrawer(tr.dataset.id, jobs)));
    settleRebuildDrawerSwitch();   // 重建后等替代任务进入投影即自动切换
  }
  // P3(Review Fix Round 2):恢复时间线 signature 来自持久化 JSON,页面层不无条件
  // 信任——显式 Number 转换 + Number.isFinite 校验,恶意/损坏内容只能得到"—",
  // 永不作为 HTML 片段进入 innerHTML。
  function safeProgressText(signature) {
    if (!Array.isArray(signature) || signature.length < 6) return "—";
    const finished = Number(signature[5]);
    const total = Number(signature[0]);
    if (!Number.isFinite(finished) || !Number.isFinite(total)) return "—";
    return finished + "/" + total;
  }

  // ---- 本机受控操作台(2026-08-28)纯逻辑 seam(tests/js 直测,无 DOM) ----
  // jobs[i].live_progress 形状(projection + progress probe):
  //   {available, classification:"REMOTE_ACTIVE"|"REMOTE_TERMINAL"|"REMOTE_UNKNOWN"|null,
  //    progress:{total,pending,running,failed,waiting_db,finished}|null,
  //    observed_at, stale, conflict, error_code}
  // 铁律:子任务进度绝不输出裸 "—",所有分支都必须可解释。
  function jobProgressCell(job) {
    const lp = (job && job.live_progress) || null;
    const crawlTotal = Number((job && job.crawl_total) || 0);
    if (lp && lp.conflict) return { text: "名称重复,无法安全确定", cls: "err-warn" };
    if (lp && lp.available && lp.progress && Number(lp.progress.total) > 0) {
      const total = Number(lp.progress.total);
      const finished = Number(lp.progress.finished);
      const failed = Number(lp.progress.failed || 0);
      if (lp.classification === "REMOTE_TERMINAL") {
        if (failed > 0) {
          return { text: "⚠ " + (finished + failed) + "/" + total + "(失败 " + failed + ")", cls: "err-warn" };
        }
        return { text: "✓ " + finished + "/" + total, cls: "ok" };
      }
      return { text: finished + "/" + total, cls: "" };
    }
    if (lp && lp.available && !lp.progress) return { text: "远端进度暂不可用", cls: "err-warn" };
    if (lp && !lp.available && lp.error_code && lp.error_code !== "PROBE_DISABLED") {
      return { text: "远端进度暂不可用", cls: "err-warn" };
    }
    if (crawlTotal > 0) return { text: "含 " + crawlTotal + " 条采集", cls: "" };
    return { text: "未开始", cls: "" };
  }

  const LP_CLASS_CN = { REMOTE_ACTIVE: "执行中", REMOTE_TERMINAL: "已结束", REMOTE_UNKNOWN: "未知" };
  // Drawer 实时进度块的数据源(纯函数):conflict → 重复说明;不可用 → 占位 + 本地绑定数;
  // 可用 → classification 中文 + 六行 breakdown + observed/stale + 汇总句。
  function progressDetail(liveProgress, crawlTotal, nowMs) {
    if (nowMs === undefined) nowMs = Date.now();
    const lp = liveProgress || {};
    const localTotal = Number(crawlTotal || 0);
    if (lp.conflict) {
      return { conflict: true, available: false, crawlTotal: localTotal,
        text: "任务名称/批次号存在重复,无法安全确定远端任务" };
    }
    if (!lp.available || !lp.progress) {
      return { conflict: false, available: false, crawlTotal: localTotal,
        text: "远端进度暂不可用" };
    }
    const p = lp.progress;
    const failed = Number(p.failed || 0);
    const rows = [["总数", Number(p.total) || 0], ["已完成", Number(p.finished) || 0],
      ["执行中", Number(p.running) || 0], ["待执行", Number(p.pending) || 0],
      ["待入库", Number(p.waiting_db) || 0], ["失败", failed]];
    let summary = "远端执行状态未知";
    if (lp.classification === "REMOTE_TERMINAL") {
      summary = failed > 0 ? "远端任务已结束,其中失败 " + failed + " 个子任务" : "远端任务已全部完成";
    } else if (lp.classification === "REMOTE_ACTIVE") {
      summary = Number(p.running) > 0 ? "远端任务执行中"
        : Number(p.pending) > 0 ? "远端任务待执行"
        : Number(p.waiting_db) > 0 ? "远端任务待入库" : "远端执行状态未知";
    }
    const observedText = lp.observed_at
      ? "最后远端进度 " + fmtAgoAt(lp.observed_at, nowMs) + (lp.stale ? "(缓存)" : "")
      : "";
    return {
      conflict: false, available: true, crawlTotal: localTotal,
      classCn: lp.classification === "REMOTE_ACTIVE" && Number(p.running) === 0
        ? (Number(p.pending) > 0 ? "待执行" : Number(p.waiting_db) > 0 ? "待入库" : "未知")
        : LP_CLASS_CN[lp.classification] || String(lp.classification || "未知"),
      cls: lp.classification === "REMOTE_TERMINAL" ? "ok"
        : (lp.classification === "REMOTE_ACTIVE" ? "run" : "wait"),
      rows, observedText, summary,
    };
  }

  // 阶段卡/输出位置的文件名防御:服务端已只发布文件名,若历史缓存仍带
  // 完整路径(含 / 或 \),只显示最后一段,绝不撑坏布局。
  function outputDisplayName(v) {
    const s = String(v ?? "");
    const cut = Math.max(s.lastIndexOf("/"), s.lastIndexOf("\\"));
    return cut === -1 ? s : s.slice(cut + 1);
  }

  // ---- 操作结果文案映射(白名单;未知码原样透传由调用方 esc) ----
  const ACTION_ERROR_TEXT = {
    INVALID_ACTION_TOKEN: "操作令牌失效,请刷新页面",
    INVALID_REMOTE_STATE: "该任务缺少可用的精确远端身份",
    ACTION_IN_FLIGHT: "同类型操作正在执行,请等待其完成",
    CONFIRM_REQUIRED: "请先确认强制收口",
    STALE_MISSING_PRICE_COUNT: "缺价数量已变化,请刷新后重新确认",
    MISSING_PRICE_LIMIT_EXCEEDED: "缺价数量超过 30 条,不能强制收口",
    FORCE_CLOSEOUT_NOT_FROZEN: "业务数据尚未冻结,不能强制收口",
  };
  function _blockersSummary(outcome) {
    const b = outcome && outcome.publication_blocked;
    if (!b) return "";
    if (typeof b === "string") return b;
    if (Array.isArray(b)) return b.join("、");
    if (typeof b === "object") {
      if (Array.isArray(b.blockers)) return b.blockers.join("、");
      return Object.keys(b).join("、");
    }
    return String(b);
  }
  function closeoutOutcomeText(oc) {
    // 运行句柄带 result_code;durable 记录只带 {outcome, publication, publication_blocked},
    // 与服务端 _closeout_result_code 同规则推导兜底。
    let code = oc.result_code || "";
    if (!code) {
      const raw = String(oc.outcome || "");
      if (raw === "ALREADY_FINALIZED" || raw === "ALREADY_RUNNING") code = raw;
      else if (raw === "CLOSEOUT_DEADLINE") code = "DEADLINE";
      else if (oc.publication) code = "FINALIZED";
      else if (oc.publication_blocked) code = "BLOCKED";
    }
    if (code === "FINALIZED") return "✓ 最终 Excel 已生成";
    if (code === "ALREADY_FINALIZED") return "今日已完成最终出表";
    if (code === "ALREADY_RUNNING") return "已有生产 writer 正在运行,未启动第二个";
    if (code === "DEADLINE") return "本轮收口到达时限,进度已保存,下一次调度继续";
    if (code === "BLOCKED") return "暂时不能收口:" + (_blockersSummary(oc) || oc.outcome || "存在未清零阻塞");
    return "收口失败:" + (code || oc.error || oc.outcome || "未知错误");
  }
  function reexportOutcomeText(oc) {
    const code = oc.outcome || "";
    if (code === "REEXPORT_COMPLETED") {
      return "重新导出成功:导入 " + Number(oc.validated || oc.result_count || 0) + " 条结果";
    }
    if (code === "REEXPORT_COMPLETED_NO_RESULT") return "任务已完成,本次导出 0 条,可稍后重试";
    if (code === "REEXPORT_STILL_RUNNING") return "招商局任务仍在执行,本次未取得最终导出";
    if (code === "REEXPORT_MANUAL") return "导出进入人工诊断,请按人工恢复手册处理";
    if (code === "REEXPORT_REJECTED") {
      if (!oc.error_code || oc.error_code === "REMOTE_PROGRESS_UNKNOWN") return "无法确认远端进度,未执行导出";
      return "重新导出被拒绝:" + oc.error_code;
    }
    return "重新导出未完成:" + (code || oc.error_code || "未知结果");
  }
  function rebuildOutcomeText(oc) {
    const code = oc.outcome || "";
    if (code === "REBUILD_DISPATCHED") return "重建完成:新任务 " + (oc.new_task_name || "") + " 已提交";
    if (code === "REBUILD_QUEUED") return "重建完成:新任务已创建,等待调度提交";
    if (code === "REBUILD_SUBMIT_UNKNOWN") return "重建已创建新任务,提交结果待系统自动对账";
    if (code === "REBUILD_ALREADY_REPLACED") return "该任务已有替代任务,未重复重建";
    if (code === "REBUILD_NOT_ALLOWED") return "当前状态不允许重建:" + (oc.reason || oc.error_code || "");
    if (code === "REBUILD_REJECTED") return "重建被拒绝:" + (oc.error_code || oc.reason || "未知原因");
    return "重建结果:" + (code || "未知结果");
  }
  function actionOutcomeText(actionType, result) {
    if (!result) return "操作结果未知";
    if (result.duplicate) return ACTION_ERROR_TEXT.ACTION_IN_FLIGHT;
    if (result.error) {
      const code = result.error.code || "";
      if (code === "ACTION_IN_FLIGHT" && actionType === "closeout") return "收口已在进行中";
      if (ACTION_ERROR_TEXT[code]) return ACTION_ERROR_TEXT[code];
      return "操作失败:" + (code || ("HTTP " + result.error.status));
    }
    if (result.status === "TIMEOUT") return "操作仍在执行,结果请稍后在操作记录中查看";
    const oc = result.outcome || {};
    if (actionType === "closeout") return closeoutOutcomeText(oc);
    if (actionType === "force-closeout") {
      if (oc.outcome === "FORCE_FINALIZED" || oc.outcome === "ALREADY_FINALIZED") {
        return "强制收口完成,最终 Excel 已生成";
      }
      return "强制收口未完成:" + (oc.error_type || oc.outcome || oc.error || "未知结果");
    }
    if (actionType === "re-export") return reexportOutcomeText(oc);
    if (actionType === "rebuild") return rebuildOutcomeText(oc);
    return "操作完成";
  }

  // ---- action 客户端(纯逻辑 seam):受控写只能由用户点击触发,轮询仅存在于
  // post() 内部;summary 轮询控制器(createPollController)绝不 POST。 ----
  // deps: {token, fetchJson(url, opts)→{status, json}, pollIntervalMs=2000,
  //        maxPolls=150, setTimeout, clearTimeout}
  // post: 同 path 在途去重({duplicate:true});非 2xx → {error:{code,status}};
  //       2xx(202)→自动轮询 poll 路径至非 RUNNING,超 maxPolls → {status:"TIMEOUT"}。
  // refresh: 单次 POST,不轮询,2xx 直接返回响应 json。
  function createActionClient(deps) {
    const fetchJson = deps.fetchJson;
    const pollIntervalMs = deps.pollIntervalMs == null ? 2000 : Number(deps.pollIntervalMs);
    const maxPolls = deps.maxPolls == null ? 150 : Number(deps.maxPolls);
    const token = String(deps.token || "");
    const timers = {
      setTimeout: deps.setTimeout || ((fn, ms) => setTimeout(fn, ms)),
      clearTimeout: deps.clearTimeout || ((t) => clearTimeout(t)),
    };
    const inFlight = {};   // path → 进行中的 promise(同 path 重复点击直接 duplicate)
    function actionHeaders() {
      return { "X-Dashboard-Action-Token": token, "Content-Type": "application/json" };
    }
    function errorCode(json) {
      return (json && (json.error_code || (json.detail && json.detail.error_code))) || null;
    }
    function httpError(res) {
      const status = res ? Number(res.status) : 0;
      return { error: { code: errorCode(res && res.json) || ("HTTP_" + status), status } };
    }
    function sleep(ms) {
      return new Promise((resolve) => { timers.setTimeout(resolve, ms); });
    }
    async function pollUntilDone(pollPath) {
      for (let i = 0; i < maxPolls; i += 1) {
        await sleep(pollIntervalMs);
        const res = await fetchJson(pollPath, { method: "GET", headers: actionHeaders() });
        if (!res || typeof res.status !== "number" || res.status < 200 || res.status >= 300) {
          return httpError(res);
        }
        const data = res.json || {};
        if (data.status && data.status !== "RUNNING") {
          return { action_id: data.action_id, status: data.status, outcome: data.outcome };
        }
      }
      return { status: "TIMEOUT" };
    }
    function post(path, body) {
      if (inFlight[path]) return Promise.resolve({ duplicate: true });
      const run = (async () => {
        try {
          const res = await fetchJson(path, { method: "POST", headers: actionHeaders(), body: JSON.stringify(body || {}) });
          if (!res || typeof res.status !== "number" || res.status < 200 || res.status >= 300) {
            return httpError(res);
          }
          const json = res.json || {};
          if (!json.poll) return json;   // 同步结果(无轮询路径)
          return await pollUntilDone(json.poll);
        } finally {
          delete inFlight[path];
        }
      })();
      inFlight[path] = run;
      return run;
    }
    async function refresh(path, body) {
      const res = await fetchJson(path, { method: "POST", headers: actionHeaders(), body: JSON.stringify(body || {}) });
      if (!res || typeof res.status !== "number" || res.status < 200 || res.status >= 300) {
        return httpError(res);
      }
      return res.json || {};
    }
    return { post, refresh };
  }

  let drawerJob = null;

  // ---- 重建成功后的 drawer 自动切换(2026-09-04 hotfix) ----
  // 重建 POST 成功后触发一次 summary 刷新;刷新完成(以及此后每次 summary
  // 渲染)在投影里找替代任务:找到 → drawer 切到新任务;还没出现 → 明确
  // "正在同步状态"文案,绝不静默回退成旧任务视图。纯判定逻辑抽成
  // resolveRebuildDrawerSwitch(tests/js 直测,无 DOM)。
  let pendingRebuildSwitch = null;
  let lastSummaryJobs = [];

  function armRebuildDrawerSwitch(oldJobId, oc) {
    const newId = Number(oc && oc.new_remote_job_id);
    if (!Number.isFinite(newId) || newId <= 0) return null;
    if (String(newId) === String(oldJobId)) return null;
    return {
      oldJobId: String(oldJobId),
      newJobId: String(newId),
      newTaskName: String((oc && (oc.new_task_name || oc.new_batch_number)) || ""),
    };
  }

  // ---- 重建成功分支收紧(2026-09-04 Review Round 2) ----
  // 本地立即降级为 SUPERSEDED 视图只允许出现在服务端确认的重建成功 outcome
  // 上,且必须带有有效 new_remote_job_id。REBUILD_REJECTED / REBUILD_NOT_ALLOWED
  // 即使错误负载带了候选 new_task_name(例如 TASK_NAME_CONFLICT 的候选名)也
  // 绝不能把旧任务改写成 SUPERSEDED、绝不武装 drawer 自动切换。纯判定 seam
  // (tests/js 直测,无 DOM)。
  const REBUILD_LOCAL_SUPERSEDE_OUTCOMES = new Set([
    "REBUILD_DISPATCHED", "REBUILD_QUEUED", "REBUILD_SUBMIT_UNKNOWN", "REBUILD_ALREADY_REPLACED"]);

  function rebuildOutcomeAdmitsLocalSupersede(oc) {
    if (!oc || typeof oc !== "object") return false;
    if (!REBUILD_LOCAL_SUPERSEDE_OUTCOMES.has(oc.outcome)) return false;
    const newId = Number(oc.new_remote_job_id);
    return Number.isFinite(newId) && newId > 0;
  }

  function resolveRebuildDrawerSwitch(jobs, pending) {
    if (!pending) return { action: "none" };
    const list = Array.isArray(jobs) ? jobs : [];
    const target = list.find((x) => x && String(x.id) === pending.newJobId);
    if (target) return { action: "switch", job: target };
    const label = pending.newTaskName || ("#" + pending.newJobId);
    return { action: "wait", message: "旧任务已被替代,新任务:" + label + ",正在同步状态" };
  }

  function settleRebuildDrawerSwitch() {
    const pending = pendingRebuildSwitch;
    if (!pending) return;
    const drawer = $("#drawer");
    // 用户已收起 drawer 或手动打开了别的任务 → 放弃自动切换,不再打扰。
    if (!drawer || !drawer.classList.contains("show") ||
        !drawerJob || String(drawerJob.id) !== pending.oldJobId) {
      pendingRebuildSwitch = null;
      return;
    }
    const r = resolveRebuildDrawerSwitch(lastSummaryJobs, pending);
    if (r.action === "switch") {
      pendingRebuildSwitch = null;
      openDrawer(r.job.id, lastSummaryJobs);
      const st = drawerActionStatus();
      if (st) st.textContent = "已切换到替代任务";
      return;
    }
    if (r.action === "wait") {
      const st = drawerActionStatus();
      if (st) st.textContent = r.message;
    }
  }

  function renderLiveProgressBlock(statusDict, crawlTotal) {
    const box = $("#drawer-live .lp-body");
    if (!box) return;
    const d = progressDetail(statusDict, crawlTotal);
    if (d.conflict) {
      box.innerHTML = `<p class="lp-warn">${esc(d.text)}</p>`;
      return;
    }
    if (!d.available) {
      box.innerHTML = `<p>${esc(d.text)}</p>` +
        `<p class="lp-note">本地采集绑定数 ${Number(d.crawlTotal)}(非远端完成数)</p>`;
      return;
    }
    box.innerHTML = `
      <div class="lp-head"><span class="pill ${d.cls}">${esc(d.classCn)}</span>` +
      (d.observedText ? `<span class="lp-ago">${esc(d.observedText)}</span>` : "") + `</div>
      <div class="lp-rows">${d.rows.map(([k, v]) =>
        `<div><span>${esc(k)}</span><span>${Number(v)}</span></div>`).join("")}</div>
      <p class="lp-note">${esc(d.summary)}</p>`;
  }

  function remoteJobDiagnosticView(job) {
    const d = (job && job.diagnostic) || {};
    const state = String((job && job.state) || "");
    if (!d.stage && state !== "SUBMIT_UNKNOWN") return { html: "", note: "" };
    const reason = d.reason || (state === "SUBMIT_UNKNOWN"
      ? "原始提交诊断不可恢复" : "具体诊断不可恢复");
    let html = `
      <b>错误阶段</b><span>${esc(d.stage || "远端提交")}</span>
      <b>错误分类</b><span>${esc(d.classification || (state === "SUBMIT_UNKNOWN" ? "提交结果待确认" : "远端异常"))}</span>
      <b>具体原因</b><span>${esc(reason)}</span>
      <b>发生/最后更新时间</b><span>${esc(d.updated_at || (job && job.updated_at) || "—")}</span>`;
    if (state === "SUBMIT_UNKNOWN") {
      html += `
        <b>已确认事实</b><span>${esc(d.note || "远端创建请求已进入可能发送边界，但尚未取得 exact taskId/taskNumber。")}</span>
        <b>自动对账</b><span>${Number(d.reconcile_attempts || 0)} / ${Number(d.reconcile_threshold || 4)}</span>
        <b>最近对账结果</b><span>${esc(d.last_reconcile_diagnostic || "尚无自动对账诊断")}</span>
        <b>最近对账时间</b><span>${esc(d.last_reconcile_at || "—")}</span>`;
    }
    html += `<b>下一步系统动作</b><span>${esc(d.next_action || "保持 fail-closed，等待新的严格证据。")}</span>`;
    return { html, note: d.note || "" };
  }

  // ---- 操作按钮可用性(与后端门完全一致;不可用时禁用而非隐藏) ----
  const REEXPORT_ALLOWED_STATES = ["SUBMITTED", "RUNNING", "EXPORTED", "MANUAL_REQUIRED", "RECOVERY_EXHAUSTED"];
  const REBUILD_ALLOWED_STATES = ["SUBMITTED", "RUNNING", "EXPORTED", "RECOVERY_EXHAUSTED", "MANUAL_REQUIRED"];
  function drawerActionAvailability(job, usable) {
    const caps = (job && job.action_capabilities) || {};
    const state = job ? String(job.state || "") : "";
    return {
      refresh: !!usable && caps.refresh_progress === true,
      reexport: !!usable && caps.reexport === true && REEXPORT_ALLOWED_STATES.indexOf(state) !== -1,
      rebuild: !!usable && caps.rebuild === true && REBUILD_ALLOWED_STATES.indexOf(state) !== -1 && !job.superseded_by,
    };
  }
  function updateDrawerButtons() {
    const j = drawerJob;
    const available = drawerActionAvailability(j, !opsUnavailable);
    const refreshBtn = $("#btn-refresh-progress");
    const reexportBtn = $("#btn-reexport");
    const rebuildBtn = $("#btn-rebuild");
    if (refreshBtn) refreshBtn.disabled = !available.refresh;
    if (reexportBtn) reexportBtn.disabled = !available.reexport;
    if (rebuildBtn) rebuildBtn.disabled = !available.rebuild;
  }
  function setBtnLoading(btn, loading, loadingText, normalText) {
    if (!btn) return;
    if (loading) { btn.disabled = true; btn.textContent = loadingText; }
    else { btn.disabled = false; btn.textContent = normalText; }
  }
  function drawerActionStatus() { return $("#action-status"); }

  function openDrawer(id, jobs) {
    const j = jobs.find((x) => String(x.id) === String(id));
    if (!j) return;
    drawerJob = j;
    const tl = (window._timelines || {})[String(id)] || {};
    $("#drawer").classList.add("show");
    const diagnostic = remoteJobDiagnosticView(j);
    $("#drawer .kv").innerHTML = `
      <b>任务编号</b><span class="mono">#${j.id}</span>
      <b>任务名称</b><span class="mono">${esc(j.task_name)}</span>
      <b>批次号</b><span class="mono">${esc(j.task_name)}</span>
      <b>远端标识</b><span class="mono">${esc(j.remote_identity || "—")}</span>
      <b>当前状态</b><span>${esc(j.state_cn)}</span>
      <b>采集轮次</b><span>harvest ${Number(j.harvest_attempts)} 次</span>
      <b>恢复阶段</b><span>${esc(tl.phase || "—")}${tl.recovery_attempts > 0 ? " · 已执行 " + tl.recovery_attempts + " 次自动恢复" : ""}</span>` +
      diagnostic.html +
      (j.superseded_by
        ? `<b>替代任务</b><span class="mono">已被人工重建替代 → 新任务 ${esc(j.superseded_by.new_task_name)}(新批次 ${esc(j.superseded_by.new_batch_number)})</span>`
        : "");
    renderLiveProgressBlock(j.live_progress, j.crawl_total);
    const status = drawerActionStatus();
    if (status) status.textContent = "";
    hideRebuildConfirm();
    updateDrawerButtons();
    $("#drawer .tl").innerHTML = (tl.observations || []).slice(-8).map((o) => `
      <li><time>${(() => { const d = new Date(o.observed_at); return isNaN(d) ? "—" : d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", timeZone: "Asia/Shanghai" }); })()}</time>进度 ${safeProgressText(o.signature)} · 导出 ${o.export_count === 0 ? "无结果" : "有结果"}</li>`).join("");
    $("#drawer .note").textContent = diagnostic.note || "观察与探测不代表异常；系统按当前严格证据继续处理。";
    loadOpLog(j.id);
  }

  // ---- 操作记录(Drawer 底部;GET /dashboard/api/actions 的 recent 过滤本 job) ----
  const OPLOG_TYPE_CN = { "re-export": "重新导出", reexport: "重新导出", manual_reexport: "重新导出", rebuild: "重建", closeout: "收口" };
  function oplogOutcomeText(record) {
    if (typeof record.outcome === "string" && record.outcome) return record.outcome;
    if (record.outcome && typeof record.outcome === "object") {
      return String(record.outcome.outcome || record.outcome.result_code || "");
    }
    return String(record.result_code || "");
  }
  async function loadOpLog(jobId) {
    const ul = $("#drawer-oplog");
    if (!ul) return;
    const sec = ul.closest(".sec");
    try {
      const res = await fetch(datedApiPath("/dashboard/api/actions", businessDate || requestedBusinessDate));
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      const idStr = String(jobId);
      const rows = ((data && data.recent) || []).filter((r) =>
        String(r.remote_job_id || "") === idStr ||
        String(r.old_remote_job_id || "") === idStr ||
        String(r.target || "").endsWith(":" + idStr)).slice(0, 8);
      ul.innerHTML = rows.map((r) => {
        const d = new Date(r.recorded_at);
        const time = isNaN(d) ? "" : d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", timeZone: "Asia/Shanghai" });
        const typeCn = OPLOG_TYPE_CN[r.action_type] || esc(r.action_type);
        return `<li><time>${esc(time)}</time>${typeCn} · ${esc(oplogOutcomeText(r))}</li>`;
      }).join("");
      if (sec) sec.style.display = rows.length ? "" : "none";
    } catch (e) {
      if (sec) sec.style.display = "none";   // 请求失败静默隐藏
    }
  }

  // ---- operator-context 引导:拿 per-process 令牌;失败 → 操作按钮全部禁用 ----
  let actionToken = null, businessDate = null, actionClient = null, opsUnavailable = false;
  async function realFetchJson(url, opts) {
    const res = await fetch(url, opts);
    let json = null;
    try { json = await res.json(); } catch (e) { json = null; }
    return { status: res.status, json };
  }
  function getActionClient() { return opsUnavailable ? null : actionClient; }
  async function bootstrapOperatorContext() {
    try {
      const res = await fetch("/dashboard/api/operator-context");
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      actionToken = data.action_token || "";
      businessDate = requestedBusinessDate || data.business_date || "";
      actionClient = createActionClient({
        token: actionToken, fetchJson: realFetchJson,
        setTimeout: (fn, ms) => setTimeout(fn, ms), clearTimeout: (t) => clearTimeout(t),
      });
    } catch (e) {
      opsUnavailable = true;
      const status = drawerActionStatus();
      if (status) status.textContent = "操作台不可用";
      const finalStatus = $("#closeout-status");
      if (finalStatus) finalStatus.textContent = "操作台不可用";
    }
    // 成功(F5 恢复:拿到当天 businessDate 立即查 RUNNING)与失败(actions GET
    // 无需 token;操作台不可用也应显示正在收口)两条路径都要查一次。
    refreshCloseoutActions();
    updateDrawerButtons();
    updateInstantExportUI();
  }

  // ---- 收口进行中(closeoutRunning)统一权威:拒绝猜测 ----
  // 权威 = 本页 action 在途 OR /api/actions 报告当天 closeout RUNNING OR summary
  // 报告 production writer 正被 closeout/finalize 持有。后端 writer_active 经
  // summary stages 参与 fingerprint,自动出新 ETag,无 304 陈旧;F5/页面重启后靠
  // /api/actions 轮询恢复同状态,绝不用 localStorage 充当权威。
  let closeoutActionInFlight = false;   // 本页 POST 202 已接受,poll 未到终态
  let closeoutBackendRunning = false;   // /api/actions 报告当天 closeout RUNNING
  let closeoutWriterRunning = false;    // summary 报告 production writer 被收口链持有
  // hydration:settle(成功或失败)前按钮不得出现可点击"立即收口"。
  let closeoutSummarySeen = false, closeoutActionsSeen = false;
  function closeoutUIRunning() {
    return closeoutActionInFlight || closeoutBackendRunning || closeoutWriterRunning;
  }

  // 与后端 _closeout_writer_active 同语义:active 且 command ∈ {closeout,finalize};
  // tick/harvest-only/drain-only 持锁或 command 缺失都不算。
  const CLOSEOUT_WRITER_COMMANDS = ["closeout", "finalize", "force-finalize"];
  function isCloseoutWriter(writer) {
    if (!writer || !writer.active) return false;
    return CLOSEOUT_WRITER_COMMANDS.indexOf(String(writer.command || "")) !== -1;
  }

  // 纯函数:当天 running 列表是否存在 closeout RUNNING(business_date 优先,target 前缀兜底)
  function computeCloseoutBackendRunning(runningList, businessDate) {
    const date = String(businessDate || "");
    return (Array.isArray(runningList) ? runningList : []).some((r) =>
      r && (r.action_type === "closeout" || r.action_type === "force-closeout") &&
      r.status === "RUNNING" &&
      (date && (String(r.business_date || "") === date ||
                String(r.target || "").startsWith(date + ":"))));
  }

  // 纯函数:/api/actions 顶层 business_date(服务端权威)优先;operator-context 的
  // businessDate 兜底;都无则空串(computeCloseoutBackendRunning 拒绝匹配)。
  // bootstrap 失败时 businessDate 为空,此前导致该路径永远匹配不到 RUNNING。
  function resolveCloseoutActionsDate(actionsData, bootstrapBusinessDate) {
    return String((actionsData && actionsData.business_date) || bootstrapBusinessDate || "");
  }

  // 纯函数:summary stages 的 closeout 阶段叠加正在收口覆盖(不 mutate 入参)。
  // 规则:finalized(done)不动;closeoutRunning → cur/"● 正在收口",数据冻结行:
  //   原"已冻结"→"已冻结，正在收口";否则 →"收口任务已启动，正在准备"。
  function applyCloseoutRunningOverlay(stages, opts) {
    if (!opts || !opts.closeoutRunning || !Array.isArray(stages)) return stages;
    return stages.map((stg) => {
      if (!stg || stg.key !== "closeout" || stg.state === "done") return stg;
      const sub = (stg.sub || []).map(([k, v]) => {
        if (k !== "数据冻结") return [k, v];
        return [k, String(v || "").indexOf("已冻结") === 0 ? "已冻结，正在收口" : "收口任务已启动，正在准备"];
      });
      return Object.assign({}, stg, { state: "cur", state_word: "● 正在收口", sub });
    });
  }

  function forceCloseoutAvailability(finalStatus) {
    const f = finalStatus || {};
    const missing = Math.max(0, Number(f.missing_page_price_rows || 0));
    const limit = Math.max(0, Number(f.force_closeout_limit || 20));
    const visible = !!f.frozen && !f.finalized;
    return {
      visible,
      enabled: visible && missing <= limit,
      missing,
      limit,
    };
  }

  // 纯 DOM,幂等:summary 重刷(render)反复调用也不闪文案;finalized 后区域隐藏
  // 仍由 renderFinal 管,这里只负责"操作台不可用/进行中/hydration 未完成/可点"四态。
  function updateCloseoutUI() {
    const btn = $("#closeout-btn");
    if (!btn) return;
    const forceBtn = $("#force-closeout-btn");
    const force = forceCloseoutAvailability(lastFinalStatus);
    if (forceBtn) forceBtn.style.display = force.visible ? "" : "none";
    if (opsUnavailable) {
      // R3 P2-1:操作台不可用是最高优先级——按钮语义是"人工可发起收口",此时必不
      // 可能发起;收口运行态由阶段卡 overlay 传达,按钮只需不可点+说明原因。
      btn.disabled = true;
      if (btn.textContent !== "操作台不可用") btn.textContent = "操作台不可用";
    } else if (closeoutUIRunning()) {
      btn.disabled = true;
      if (btn.textContent !== "收口中…") btn.textContent = "收口中…";
    } else if (!(closeoutSummarySeen && closeoutActionsSeen)) {
      btn.disabled = true;   // hydration 未完成:不得出现可点击"立即收口"
      if (btn.textContent !== "检查收口状态…") btn.textContent = "检查收口状态…";
    } else {
      btn.disabled = false;
      if (btn.textContent !== "立即收口") btn.textContent = "立即收口";
    }
    if (!forceBtn) return;
    if (opsUnavailable) {
      forceBtn.disabled = true;
      forceBtn.textContent = "操作台不可用";
    } else if (closeoutUIRunning()) {
      forceBtn.disabled = true;
      forceBtn.textContent = "收口中…";
    } else if (!(closeoutSummarySeen && closeoutActionsSeen)) {
      forceBtn.disabled = true;
      forceBtn.textContent = "检查收口状态…";
    } else if (!force.enabled) {
      forceBtn.disabled = true;
      forceBtn.textContent = force.visible ? `缺价超过 ${force.limit} 条` : "强制收口";
    } else {
      forceBtn.disabled = false;
      forceBtn.textContent = "强制收口";
    }
  }
  // 测试 seam:行为级验证需要驱动模块内权威状态(与生产同源,生产路径绝不调用)。
  // seen 缺省 true,旧式只关心 running 的断言不必每次都传;hydration 专项测试显式传 false;
  // opsUnavailable 缺省 false。
  function _setCloseoutStateForTest(state) {
    const s = state || {};
    closeoutActionInFlight = !!s.actionInFlight;
    closeoutBackendRunning = !!s.backendRunning;
    closeoutWriterRunning = !!s.writerRunning;
    opsUnavailable = !!s.opsUnavailable;
    closeoutSummarySeen = s.summarySeen === undefined ? true : !!s.summarySeen;
    closeoutActionsSeen = s.actionsSeen === undefined ? true : !!s.actionsSeen;
    if (s.finalStatus !== undefined) lastFinalStatus = s.finalStatus;
  }

  // actions 轻量轮询:复用 createSaasFlowPoller,零新基建;有 RUNNING 收口时提速到 5s。
  const CLOSEOUT_ACTIONS_IDLE_MS = 30000, CLOSEOUT_ACTIONS_ACTIVE_MS = 5000;
  const closeoutActionsDeps = {
    visible: () => document.visibilityState === "visible",
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (t) => clearTimeout(t),
    intervalMs: CLOSEOUT_ACTIONS_IDLE_MS,
    poll: async () => {
      // try/finally 保证首轮读取 settle(成功或失败)都完成 hydration。
      try {
        const res = await fetch(datedApiPath("/dashboard/api/actions", businessDate || requestedBusinessDate));
        if (!res.ok) throw new Error("HTTP " + res.status);
        const data = await res.json();
        // 权威日期优先取服务端顶层 business_date(bootstrap 失败时 businessDate
        // 为空,此前导致该路径永远匹配不到);operator-context 兜底。
        const matchDate = resolveCloseoutActionsDate(data, businessDate);
        closeoutBackendRunning = computeCloseoutBackendRunning(data && data.running, matchDate);
        closeoutActionsDeps.intervalMs = closeoutBackendRunning ? CLOSEOUT_ACTIONS_ACTIVE_MS : CLOSEOUT_ACTIONS_IDLE_MS;
        if (closeoutBackendRunning) ctl.run();   // 立即拉一次 summary,阶段卡马上反映
      } finally {
        closeoutActionsSeen = true;
        updateCloseoutUI();
      }
    },
  };
  const closeoutActionsPoller = createSaasFlowPoller(closeoutActionsDeps);
  async function refreshCloseoutActions() { try { await closeoutActionsPoller.run(); } catch (e) { /* 下轮再试 */ } }

  function hideRebuildConfirm() {
    const panel = $("#rebuild-confirm");
    if (panel) panel.style.display = "none";
  }
  function showRebuildConfirm() {
    const j = drawerJob;
    const panel = $("#rebuild-confirm");
    if (!panel || !j) return;
    panel.querySelector(".rc-text").textContent =
      "即将停用当前招商局任务并创建新的替代任务。旧任务:" + j.task_name +
      "。新任务名称和批次号将由系统自动生成(不会复用旧值),未完成的采集行将迁移到新任务。";
    panel.style.display = "";
  }

  function hideForceCloseoutConfirm() {
    const panel = $("#force-closeout-confirm");
    if (panel) panel.style.display = "none";
  }
  function showForceCloseoutConfirm() {
    const panel = $("#force-closeout-confirm");
    const availability = forceCloseoutAvailability(lastFinalStatus);
    if (!panel || !availability.enabled) return;
    panel.querySelector(".fc-text").textContent =
      `将按当前冻结快照生成最终表，${availability.missing} 条页面价格保留为空；` +
      "不会新建、重试或修改招商局任务。";
    panel.style.display = "";
  }

  function wireOperatorButtons() {
    const refreshBtn = $("#btn-refresh-progress");
    if (refreshBtn) refreshBtn.addEventListener("click", async () => {
      const j = drawerJob, st = drawerActionStatus();
      if (!j || refreshBtn.disabled) return;
      setBtnLoading(refreshBtn, true, "刷新任务进度…");
      if (st) st.textContent = "";
      try {
        const client = getActionClient();
        if (!client) { if (st) st.textContent = "操作台不可用"; return; }
        const res = await client.refresh(`/dashboard/api/jobs/${j.id}/refresh-progress`, { business_date: businessDate });
        if (res.error) {
          if (st) st.textContent = ACTION_ERROR_TEXT[res.error.code] ||
            ("刷新失败:" + (res.error.code || ("HTTP " + res.error.status)));
          return;
        }
        if (res.rate_limited) {
          if (st) st.textContent = "刷新过于频繁,请稍候";
          return;
        }
        renderLiveProgressBlock(res, j.crawl_total);
        if (st) st.textContent = "已刷新";
      } catch (e) {
        if (st) st.textContent = "刷新请求失败,请稍后重试";
      } finally {
        setBtnLoading(refreshBtn, false, null, "刷新任务进度");
        updateDrawerButtons();
      }
    });

    const reexportBtn = $("#btn-reexport");
    if (reexportBtn) reexportBtn.addEventListener("click", async () => {
      const j = drawerJob, st = drawerActionStatus();
      if (!j || reexportBtn.disabled) return;
      setBtnLoading(reexportBtn, true, "重新导出…");
      if (st) st.textContent = "";
      try {
        const client = getActionClient();
        if (!client) { if (st) st.textContent = "操作台不可用"; return; }
        const res = await client.post(`/dashboard/api/jobs/${j.id}/re-export`, { business_date: businessDate });
        if (st) st.textContent = actionOutcomeText("re-export", res);
      } catch (e) {
        if (st) st.textContent = "重新导出请求失败,请稍后重试";
      } finally {
        setBtnLoading(reexportBtn, false, null, "重新导出");
        updateDrawerButtons();
        ctl.run();
        if (j) loadOpLog(j.id);
      }
    });

    const rebuildBtn = $("#btn-rebuild");
    if (rebuildBtn) rebuildBtn.addEventListener("click", () => {
      if (!drawerJob || rebuildBtn.disabled) return;
      const st = drawerActionStatus();
      if (st) st.textContent = "";
      showRebuildConfirm();   // 二次确认(内嵌面板,不用浏览器原生 confirm)
    });
    const rebuildOk = $("#btn-rebuild-ok");
    if (rebuildOk) rebuildOk.addEventListener("click", async () => {
      const j = drawerJob, st = drawerActionStatus();
      if (!j) return;
      hideRebuildConfirm();
      setBtnLoading(rebuildBtn, true, "重建中…");
      if (st) st.textContent = "";
      try {
        const client = getActionClient();
        if (!client) { if (st) st.textContent = "操作台不可用"; return; }
        const res = await client.post(`/dashboard/api/jobs/${j.id}/rebuild`, { business_date: businessDate, confirm: true });
        if (st) st.textContent = actionOutcomeText("rebuild", res);
        const oc = (res && res.outcome) || {};
        // Review Round 2:只有确认的重建成功 outcome + 有效 new_remote_job_id
        // 才本地降级为 superseded 视图;REBUILD_REJECTED(含 TASK_NAME_CONFLICT
        // 带候选名)不改旧任务、不武装自动切换。
        if (res && !res.error && rebuildOutcomeAdmitsLocalSupersede(oc)) {
          // 本地即时降级为 superseded 视图,等下一次 summary 校正
          j.superseded_by = j.superseded_by || {
            new_task_name: oc.new_task_name || "", new_batch_number: oc.new_batch_number || "" };
          j.state = "SUPERSEDED";
          // 2026-09-04 hotfix:重建成功后等 summary 刷新完成,自动把 drawer
          // 切到替代任务;新任务尚未进投影时给出明确同步文案,不回退旧视图。
          pendingRebuildSwitch = armRebuildDrawerSwitch(j.id, oc);
          if (pendingRebuildSwitch) {
            await ctl.run();
            settleRebuildDrawerSwitch();
          }
        }
      } catch (e) {
        if (st) st.textContent = "重建请求失败,请稍后重试";
      } finally {
        setBtnLoading(rebuildBtn, false, null, "重建任务");
        updateDrawerButtons();
        ctl.run();
        if (j) loadOpLog(j.id);
      }
    });
    const rebuildCancel = $("#btn-rebuild-cancel");
    if (rebuildCancel) rebuildCancel.addEventListener("click", hideRebuildConfirm);

    const closeoutBtn = $("#closeout-btn");
    if (closeoutBtn) closeoutBtn.addEventListener("click", async () => {
      const st = $("#closeout-status");
      // 双击/在途兜底:按钮态由 closeoutRunning 权威驱动(服务端 409 亦有 ACTION_IN_FLIGHT)
      if (closeoutUIRunning() || closeoutBtn.disabled) return;
      closeoutActionInFlight = true;   // POST 202 已接受→poll 到终态前保持"收口中…"
      updateCloseoutUI();
      if (st) st.textContent = "";
      try {
        const client = getActionClient();
        if (!client) { if (st) st.textContent = "操作台不可用"; return; }
        const res = await client.post("/dashboard/api/actions/closeout", { business_date: businessDate });
        if (res.error && res.error.code === "ACTION_IN_FLIGHT") {
          // 409:已有在途收口,同步真实状态为"正在收口",不当失败处理
          refreshCloseoutActions();
        }
        if (st) st.textContent = actionOutcomeText("closeout", res);
      } catch (e) {
        if (st) st.textContent = "收口请求失败,请稍后重试";
      } finally {
        closeoutActionInFlight = false;   // action client post 已轮询到终态才 resolve
        refreshCloseoutActions();   // 终态后立即刷新权威列表,马上清掉 backendRunning(FAILED/BLOCKED 不多等一轮轮询)
        updateCloseoutUI();
        ctl.run();   // 完成后刷新一次 summary
      }
    });

    const forceCloseoutBtn = $("#force-closeout-btn");
    if (forceCloseoutBtn) forceCloseoutBtn.addEventListener("click", () => {
      if (closeoutUIRunning() || forceCloseoutBtn.disabled) return;
      showForceCloseoutConfirm();
    });
    const forceCloseoutOk = $("#force-closeout-ok");
    if (forceCloseoutOk) forceCloseoutOk.addEventListener("click", async () => {
      const st = $("#closeout-status");
      const availability = forceCloseoutAvailability(lastFinalStatus);
      hideForceCloseoutConfirm();
      if (!availability.enabled || closeoutUIRunning()) {
        if (st) st.textContent = "状态已变化,请刷新后重新确认";
        return;
      }
      closeoutActionInFlight = true;
      updateCloseoutUI();
      if (st) st.textContent = "";
      try {
        const client = getActionClient();
        if (!client) { if (st) st.textContent = "操作台不可用"; return; }
        const res = await client.post("/dashboard/api/actions/force-closeout", {
          business_date: businessDate,
          confirm: true,
          expected_missing_page_price_rows: availability.missing,
        });
        if (res.error && res.error.code === "ACTION_IN_FLIGHT") refreshCloseoutActions();
        if (st) st.textContent = actionOutcomeText("force-closeout", res);
      } catch (e) {
        if (st) st.textContent = "强制收口请求失败,请稍后重试";
      } finally {
        closeoutActionInFlight = false;
        refreshCloseoutActions();
        updateCloseoutUI();
        ctl.run();
      }
    });
    const forceCloseoutCancel = $("#force-closeout-cancel");
    if (forceCloseoutCancel) forceCloseoutCancel.addEventListener("click", hideForceCloseoutConfirm);

    const copyBtn = $("#copy-path");
    if (copyBtn) copyBtn.addEventListener("click", () => {
      const text = $("#final-output-path") ? $("#final-output-path").textContent : "";
      if (text && navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(() => {});   // 复制失败静默
      }
    });

    const cnncLoginBtn = $("#cnnc-auth-login");
    if (cnncLoginBtn) cnncLoginBtn.addEventListener("click", cnncAuthLogin);
    const cnncRestartLoginBtn = $("#cnnc-auth-login-restart");
    if (cnncRestartLoginBtn) cnncRestartLoginBtn.addEventListener("click", cnncRestartLogin);
    const cnncRefreshCurlBtn = $("#cnnc-auth-refresh-curl");
    if (cnncRefreshCurlBtn) cnncRefreshCurlBtn.addEventListener("click", cnncRefreshCurl);
    const cnncImportBtn = $("#cnnc-auth-import");
    if (cnncImportBtn) cnncImportBtn.addEventListener("click", cnncImportToken);
  }
  function renderTech(status) {
    $("#tech pre").textContent = JSON.stringify(status, null, 2);
  }

  // ---- SaaS 首次采集链路(独立只读诊断;失败只降级本面板,不影响 summary 轮询) ----
  // Review P1-4:独立 polling 生命周期——页面 visible 时约每 60 秒自查询一次,
  // hidden 停止,回前台立即补刷;与 summary 的 ETag/304 生命周期完全解耦。
  // 服务端仍有 ≥60s cache 与 ≥30s 强刷限流,绝不形成 5 秒级生产 DB 轮询。
  const SF_POLL_INTERVAL_MS = 60000;
  let sfNextDue = 0, sfInFlight = false;
  function sfDelayMs(due, now) {
    return due ? Math.max(1000, due - now) : SF_POLL_INTERVAL_MS;
  }

  function createSaasFlowPoller(deps) {
    const st = { timer: null, inFlight: false };
    function clearTimer() {
      if (st.timer !== null) { deps.clearTimeout(st.timer); st.timer = null; }
    }
    function schedule() {
      clearTimer();
      if (!deps.visible()) return false;
      st.timer = deps.setTimeout(() => { st.timer = null; run(); }, deps.intervalMs);
      return true;
    }
    async function run() {
      if (st.inFlight) return;
      st.inFlight = true;
      try {
        await deps.poll();
      } catch (e) {
        // poll 契约是自吞错误;此处兜底防断链(poll reject 时仍排程)
      } finally {
        st.inFlight = false;
      }
      schedule();
    }
    return {
      run, schedule,
      onHidden: clearTimer,
      onVisible: () => { if (!st.inFlight) run(); },
      stop: clearTimer,
    };
  }

  // Customer documentId cohort is intentionally separate from the MySQL
  // IS_SYNC_STANDARD=0 tree. A reference URL is NOT evidence of a crawler task.
  let sfCoverageLastAt = 0, sfCoverageInFlight = false, sfCoverageDate = "";
  function sfCoverageText(p) {
    if (!p || p.status === "unavailable") {
      return "客户数据去向暂不可用（只读接口或登录态异常），不能把查询失败记为 0。";
    }
    if (p.status === "historical_unavailable") {
      return "客户数据去向仅支持实时查询；历史日期不拿今天的数据冒充。";
    }
    if (p.status !== "ok") return "客户数据去向暂不可用。";
    const total = Number(p.cohort_customer_count);
    const matched = Number(p.monitor_matched);
    const missing = Number(p.monitor_missing);
    if (!Number.isSafeInteger(total) || !Number.isSafeInteger(matched) ||
        !Number.isSafeInteger(missing) || total < 0 || matched < 0 ||
        missing < 0 || matched + missing !== total) {
      return "客户数据去向核对失败，已拒绝显示错误数量。";
    }
    return "客户当前待处理 " + total + "（其中有参考链接 " +
      Number(p.customer_with_reference_link) + "）= SaaS 监控已匹配 " +
      matched + " + SaaS 监控未返回 " + missing +
      "；已匹配中：采集中 " + Number(p.monitor_collecting) +
      "、采集成功 " + Number(p.monitor_collected) +
      "、其他/未确认 " + Number(p.monitor_other) +
      "。下方爬虫/回调/模型阶段是 SQL 商品池未收口存量，统计范围不同，不能与客户待处理总数相加。";
  }
  async function fetchCustomerSaasCoverage() {
    const box = $("#sf-coverage");
    if (!box || sfCoverageInFlight) return;
    const targetDate = businessDate || requestedBusinessDate;
    if (targetDate !== sfCoverageDate) {
      sfCoverageDate = targetDate;
      sfCoverageLastAt = 0;
      box.textContent = "客户数据去向：查询中…";
    }
    const now = Date.now();
    if (now - sfCoverageLastAt < 300000) return;
    sfCoverageLastAt = now;
    sfCoverageInFlight = true;
    try {
      const url = datedApiPath("/dashboard/api/customer-saas-coverage", targetDate);
      const response = await fetch(url);
      if (!response.ok) throw new Error("HTTP " + response.status);
      // Date picker may change while the network request is in flight.
      if (sfCoverageDate !== targetDate) return;
      box.textContent = sfCoverageText(await response.json());
    } catch (_) {
      if (sfCoverageDate === targetDate) box.textContent =
        "客户数据去向暂不可用（网络请求失败），不能把查询失败记为 0。";
    } finally {
      sfCoverageInFlight = false;
    }
  }

  async function fetchSaasFlow(force) {
    if (sfInFlight) return;
    const now = Date.now();
    if (!force && now < sfNextDue) return;
    sfInFlight = true;
    const day = businessDate || requestedBusinessDate;
    sfNextDue = now + SF_POLL_INTERVAL_MS;
    try {
      const url = datedApiPath(
        force ? "/dashboard/api/saas-flow?refresh=1" : "/dashboard/api/saas-flow",
        businessDate || requestedBusinessDate);
      const res = await fetch(url);
      if (!res.ok) throw new Error("HTTP " + res.status);
      const payload = await res.json();
      if (day !== (businessDate || requestedBusinessDate)) { sfNextDue = Date.now(); return; }
      sfNextDue = Date.now() + Math.max(1000, Number(payload.next_refresh_ms) || SF_POLL_INTERVAL_MS);
      renderSaasFlow(payload);
      void fetchCustomerSaasCoverage();
    } catch (e) {
      const notice = $("#sf-notice");
      if (notice) notice.textContent = "SaaS 链路诊断请求失败,稍后自动重试;主看板不受影响。";
    } finally {
      sfInFlight = false;
      if (force) sfPoller.schedule();
    }
  }

  const sfPoller = createSaasFlowPoller({
    poll: () => fetchSaasFlow(false),
    visible: () => document.visibilityState === "visible",
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (t) => clearTimeout(t),
    get intervalMs() { return sfDelayMs(sfNextDue, Date.now()); },
  });

  // R2 Central Bypass:crawl1 链改为 task→推送→回调证据;central 状态已退役。
  // "未发现记录"≠"未推送":缺记录只是当前证据下未见,文案不得写成确定未发生。
  const SF_STAGE_LABELS = {
    TASK_NOT_CREATED: "未生成task", PUSH_RECORD_NOT_FOUND: "未发现爬虫推送记录",
    PUSH_CONFIRMED_NO_CALLBACK_RECORD: "已推送，暂无回调记录",
    CALLBACK_IN_FLIGHT: "回调进行中", CALLBACK_PARTIAL: "部分回调完成",
    CALLBACK_DONE_SAAS_PENDING: "回调已完成，SaaS尚未推进",
    CALLBACK_DONE_NO_SEARCH: "callback后暂未search", MODEL_PENDING: "模型处理中",
    INTERNET_SAME_PENDING_APPROVAL: "互联网同款待审批",
    APPROVAL_OR_FINAL_CLOSURE_PENDING: "最终收口中",
    INTERNET_CANDIDATES_ALL_NON_SAME: "互联网候选全部判非同款",
    REFERENCE_SAME_ONLY: "只有参考链接同款", MODEL_DONE_NO_SAME: "模型完成无同款",
    NO_INTERNET_CANDIDATE: "无互联网候选", NO_COMMODITY_LIST: "未进入采集列表",
    EVIDENCE_INCOMPLETE: "证据不足",
  };
  // Review P2-2:区分"评估过=正常"与"证据不足/非评估时段",不把后者显示成"正常"
  // Review R2 P2-1:本地观察读取失败另有专用文案,不冒充"暂无观察"
  const SF_GROWTH_LABELS = { NORMAL: "正常", LAG_WATCH: "增长落后观察", LAG_PERSISTING: "持续增长落后" };
  const SF_REASON_LABELS = {
    NO_OBSERVATIONS: "暂无权威观察",
    INSUFFICIENT_OBSERVATIONS: "观察次数不足(需至少两次)",
    // UI Hotfix P2-1:evaluated=false,不能显示成"正常";只表达不评估
    AFTER_CUTOFF: "18:00 后不再评估",
    OBSERVATION_READ_FAILED: "权威观察读取失败",
  };

  function sfGrowthText(g) {
    if (!g) return "—";
    const reason = g.evaluation_reason || (g.evaluated ? "EVALUATED" : "");
    if (reason && SF_REASON_LABELS[reason]) return SF_REASON_LABELS[reason];
    return SF_GROWTH_LABELS[g.state] || g.state || "—";
  }

  // R3 P2:partial 顶部 notice 三态——查询失败 / 取证漂移 / 两者都有;
  // 纯函数 seam(tests/js 直接驱动),绝不出现"部分查询失败:;"空列表文案。
  function sfPartialNotice(degradedQueries, snapshotDrift) {
    const degraded = (degradedQueries || []).length > 0;
    const drift = (snapshotDrift || []).length > 0;
    if (degraded && drift) {
      return "部分查询失败,同时检测到查询期间数据变化;相关结果已降级,约 60 秒后重新取证。";
    }
    if (degraded) {
      return "部分诊断查询失败,相关证据已降级,不冒充业务 0:" + (degradedQueries || []).join(", ") + "。";
    }
    return "查询期间生产数据发生变化,本轮部分诊断按取证时点漂移处理;约 60 秒后自动重新取证。这不是业务异常。";
  }

  function renderSaasFlow(p) {
    const g = p.growth || {};
    const chips = [
      "客户 " + (g.customer_count ?? "—"),
      "SaaS " + (g.saas_count ?? "—"),
      "增长状态 " + sfGrowthText(g),
      "主等待阶段 " + (p.stages && p.stages.dominant_stage ? p.stages.dominant_stage.label_zh : "—"),
    ];
    $("#sf-chips").textContent = chips.join(" · ");
    const notice = $("#sf-notice");
    const driftList = (p.stages && p.stages.snapshot_drift) || [];
    if (p.status === "unconfigured") {
      notice.textContent = "数据库诊断未配置(需本机 CNNC_DIAG_DB_* 只读账号);以下仅显示本地权威观察的增长判断。";
    } else if (p.status === "unavailable") {
      notice.textContent = "数据库诊断不可用(连接失败或超时);已降级,主看板不受影响。";
    } else if (p.status === "rate_limited" || p.rate_limited) {
      notice.textContent = "刷新过于频繁,已按限流返回上次缓存结果(强制刷新间隔 ≥30 秒)。";
    } else if (p.status === "partial") {
      notice.textContent = sfPartialNotice(p.degraded_queries, driftList);
    } else {
      notice.textContent = "";
    }
    const growthBox = $("#sf-growth");
    const reason = g.evaluation_reason || "";
    if (reason === "OBSERVATION_READ_FAILED") {
      growthBox.textContent = "权威观察读取失败,增长判断暂不可用(本地状态文件异常;约 60 秒后自动重试)。";
    } else if (reason === "NO_OBSERVATIONS") {
      growthBox.textContent = "今日暂无权威观察(增量审计发现尚未运行),增长判断待首次快照后可用。";
    } else if (reason === "INSUFFICIENT_OBSERVATIONS") {
      growthBox.textContent = "今日权威观察仅 " + (g.observation_count ?? 0) +
        " 次,需至少两次才能判断增长分叉;最近一次:客户 " + (g.customer_count ?? "—") +
        ",SaaS " + (g.saas_count ?? "—") + "。";
    } else if (g.available) {
      let text = "今日权威观察 " + (g.observation_count ?? 0) + " 次;最近一次 " +
        fmtShanghaiDateTime(g.last_observed_at) +
        ":客户 " + (g.customer_count ?? "—") + ",SaaS " + (g.saas_count ?? "—");
      if (g.evaluated) text += ";本轮 客户 " + (g.customer_delta ?? 0) + " / SaaS " + (g.saas_delta ?? 0);
      growthBox.textContent = text;
      if (g.state === "LAG_WATCH" || g.state === "LAG_PERSISTING") {
        const dist = sfTopStages(p.stages, 4);
        growthBox.textContent += "。客户侧仍在新增,但 SaaS 数量本轮未增长;当前未收口链路主要分布于:" +
          (dist.length ? dist.join("、") : "证据不足") + "。";
      }
    } else {
      growthBox.textContent = "本地暂无今日权威观察序列,增长分叉判断不可用。";
    }
    $("#sf-tree").innerHTML = sfTreeHtml(p.stages);
    $("#sf-evidence").innerHTML = sfEvidenceHtml(p);
    $("#sf-meta").textContent = p.cached ? "缓存结果(≤60 秒)" : "实时查询";
  }

  function sfStageLine(label, count, extra) {
    return '<li><span>' + esc(label) + '</span><b>' + Number(count || 0) + '</b>' +
      (extra ? '<i>' + esc(extra) + '</i>' : "") + "</li>";
  }

  function sfTreeHtml(stages) {
    if (!stages) return "";
    if (stages.crawl_status_available === false) {
      return '<div class="sf-head">分层数据不可用(crawl_status 核心查询失败,不冒充业务 0)。</div>';
    }
    const drift = stages.snapshot_drift || [];
    const driftNote = "查询期间数据变化,本轮该分支分类暂不发布(约 60 秒后自动重新取证;这是取证时点问题,不是业务异常)";
    const crawler = stages.crawler_branch || {}, down = stages.downstream_branch || {};
    const crawlerKeys = ["TASK_NOT_CREATED", "PUSH_RECORD_NOT_FOUND",
      "PUSH_CONFIRMED_NO_CALLBACK_RECORD", "CALLBACK_IN_FLIGHT", "CALLBACK_PARTIAL",
      "CALLBACK_DONE_SAAS_PENDING"];
    const downKeys = ["CALLBACK_DONE_NO_SEARCH", "MODEL_PENDING", "INTERNET_SAME_PENDING_APPROVAL",
      "APPROVAL_OR_FINAL_CLOSURE_PENDING", "INTERNET_CANDIDATES_ALL_NON_SAME", "REFERENCE_SAME_ONLY",
      "MODEL_DONE_NO_SAME", "NO_INTERNET_CANDIDATE"];
    const graceNote = stages.callback_done_no_search_within_grace
      ? "其中 " + stages.callback_done_no_search_within_grace + " 个在回调宽限期(" +
        Math.round((stages.grace_seconds || 0) / 60) + " 分钟)内" : "";
    // Review P1-6:SQL 池计数不是权威客户计数,只称"当日新进池记录";
    // 权威客户/SaaS 数量只来自 growth.customer_count / growth.saas_count。
    // UI Hotfix P1:routing_evidence_incomplete 是 fail-safe 证据分类(同一商品
    // 多条 commodity_list、无法可靠选择 current row),不是业务故障;数量 > 0
    // 必须可见,且不得计入 crawl_status_1/2 或正常分支。
    // 2026-10-22 口径修正:链路树的分母改为"全部在途未收口"(routing_open_total),
    // 不再按池记录创建日切片——"未最终收口"本身是跨天状态,旧口径会把前一天
    // 沉淀、次日仍在推进的存量整批隐藏(10-21 那批次日仍 395 条未收口却显示 0)。
    // 当日新进只作参考数字并列展示,并显式暴露既非 0/1/2 的未标注取值,保证记账闭合。
    const dailyTotal = stages.pool_counts_available === false ? null : Number(stages.pool_scope_total || 0);
    const dailyClosed = stages.pool_counts_available === false ? null
      : Number(stages.closed_standard || 0) + Number(stages.closed_no_same || 0);
    const dailyUnlabeled = stages.pool_counts_available === false ? null : Number(stages.unlabeled_standard || 0);
    const dailyNote = (dailyTotal == null || dailyClosed == null || dailyUnlabeled == null) ? ""
      : "(已收口 " + dailyClosed + (dailyUnlabeled > 0 ? " / 未标注 " + dailyUnlabeled : "") + ")";
    const head = "未最终收口(全部在途):" +
      (stages.routing_open_total == null ? "不可用" : Number(stages.routing_open_total)) +
      " · 当日新进池记录:" + (dailyTotal == null ? "不可用" : dailyTotal) + dailyNote +
      // 记账闭合:routing_open_total = c1 + c2 + other + 未进采集列表 + 路由证据不足,
      // 树只画 c1/c2 两个父节点,其余三项非 0 时必须在头部可见,否则"总数 1 / 两个父节点 0+0"无法对账。
      (stages.crawl_status_0 ? " · 原始采集状态0(已计入爬虫链路):" + Number(stages.crawl_status_0) : "") +
      (stages.crawl_status_other ? " · 其他采集状态(非 0/1/2):" + Number(stages.crawl_status_other) : "") +
      (stages.no_commodity_list ? " · 未进入采集列表:" + Number(stages.no_commodity_list) : "") +
      (stages.routing_evidence_incomplete
        ? " · 路由证据不足(同商品存在多条采集记录,无法可靠确定当前记录):" +
          Number(stages.routing_evidence_incomplete)
        : "");
    // R2 Review P1-3:父节点语义。crawl_status=1 的子状态已包含
    // CALLBACK_DONE_SAAS_PENDING(回调已完成,SaaS尚未推进),旧的"未回调"
    // 父标签与之自相矛盾;改为按链路进度命名的"爬虫链路未完成"。
    // crawl_status=2 的"爬虫已回调"不受影响。
    const crawlerHtml = stages.crawler_branch === null
      ? '<li class="bf">├─ 爬虫链路未完成:' + (drift.includes("crawler_branch") ? esc(driftNote) : "本轮不可用") + "</li>"
      : '<li class="bf">├─ 爬虫链路未完成:' + Number(stages.crawl_status_1 || 0) + "<ul>" +
        crawlerKeys.map((k) => sfStageLine(SF_STAGE_LABELS[k], crawler[k])).join("") +
        sfStageLine("证据不足", crawler.EVIDENCE_INCOMPLETE) + "</ul></li>";
    const downHtml = stages.downstream_branch === null
      ? '<li class="bf">└─ 爬虫已回调:' + (drift.includes("downstream_branch") ? esc(driftNote) : "本轮不可用") + "</li>"
      : '<li class="bf">└─ 爬虫已回调:' + Number(stages.crawl_status_2 || 0) + "<ul>" +
        downKeys.map((k) => sfStageLine(SF_STAGE_LABELS[k], down[k],
          k === "CALLBACK_DONE_NO_SEARCH" ? graceNote : "")).join("") +
        sfStageLine("证据不足", down.EVIDENCE_INCOMPLETE) + "</ul></li>";
    return '<div class="sf-head">' + esc(head) + "</div>" +
      '<ul class="sf-branch">' + crawlerHtml + downHtml + "</ul>";
  }

  function sfEvidenceHtml(p) {
    const stages = p.stages || {};
    const parts = [];
    if (stages.reference_pending_approval_total) {
      parts.push("其中参考链接同款待人工审批 " + Number(stages.reference_pending_approval_total) + " 个商品");
    }
    if (!parts.length) return "";
    return "<p>" + parts.join("。</p><p>") + "。</p>";
  }

  function sfTopStages(stages, n) {
    if (!stages) return [];
    const merged = Object.assign({}, stages.crawler_branch || {}, stages.downstream_branch || {});
    if (stages.no_commodity_list) merged.NO_COMMODITY_LIST = stages.no_commodity_list;
    return Object.keys(merged)
      .filter((k) => k !== "EVIDENCE_INCOMPLETE" && merged[k] > 0)
      .sort((a, b) => merged[b] - merged[a])
      .slice(0, n)
      .map((k) => (SF_STAGE_LABELS[k] || k) + " " + merged[k]);
  }

  // ---- CNNC 认证状态(只读 30s 轮询;login_required 时显示受控重新登录按钮) ----
  const CNNC_POLL_INTERVAL_MS = 30000;
  const CNNC_STATUS_LABELS = {
    CNNC_AUTH_OK: "正常",
    CNNC_AUTH_REFRESHED: "正常（已自动续签）",
    SSO_LOGIN_REQUIRED: "⚠ 中核登录态已失效，需要重新登录",
    CNNC_AUTH_REFRESH_IN_PROGRESS: "正在续签",
    AUTH_REFRESH_DEADLINE_EXCEEDED: "续签超时（业务预算内未完成）",
    CNNC_WAF_CONTEXT_STALE: "WAF 安全层拦截（非登录失效）",
    LOGIN_RECOVERY_FAILED: "恢复失败（查看错误信息）",
    OC_NOT_CAPTURED: "⚠ 登录态失效（旧刷新失败），需要重新登录",
    AT_VERIFY_FAILED: "⚠ 登录态验证失败，需要重新登录",
    AUTH_RETRY_FAILED: "⚠ 认证请求失败，请重试或重新登录",
  };
  function cnncStatusText(p) {
    return CNNC_STATUS_LABELS[p.status] || ("异常：" + p.status);
  }
  const CNNC_LOGIN_TASK_LABELS = {
    STARTING: "启动独立登录窗口…",
    WAITING_USER: "等待你在独立窗口人工登录",
    VERIFYING: "正在验证本次人工登录",
    COMMITTING: "正在提交凭证（提交中不可重开）",
    SUCCEEDED: "登录并同步完成",
    FAILED: "登录未完成，可查看原因后重试",
    CANCELLED: "登录任务已取消",
    PARTIAL: "凭证已生效，但 cURL 未全部同步；请勿盲重试",
    OUTCOME_UNKNOWN: "登录结果待核对，不会自动重发",
  };
  function cnncLoginTaskView(p) {
    const holder = p && p.login_task;
    if (!holder) return { text: "", active: false, canRestart: false, state: "" };
    if (holder.available === false || holder.corrupted) {
      return { text: "登录任务状态不可读；不会自动启动新任务", active: false, canRestart: false, state: "CORRUPT" };
    }
    const task = holder.task;
    if (!task) return { text: "", active: false, canRestart: false, state: "" };
    const state = String(task.state || "");
    const active = ["STARTING", "WAITING_USER", "VERIFYING", "COMMITTING"].includes(state);
    const canRestart = ["WAITING_USER", "VERIFYING", "FAILED", "CANCELLED"].includes(state);
    const bits = ["登录任务：" + (CNNC_LOGIN_TASK_LABELS[state] || state)];
    if (task.attempt_id) bits.push("第 " + String(task.generation || "?") + " 代");
    if (task.reason || task.result_category) bits.push(String(task.reason || task.result_category));
    if (state === "WAITING_USER" && task.foreground_result === "FOREGROUND_FAILED") {
      bits.push("前置窗口失败，可明确重开");
    }
    return { text: bits.join(" · "), active: Boolean(active && task.live), canRestart, state };
  }
  function cnncReminderView(p) {
    const r = p && p.login_reminder;
    if (!r) return "";
    if (r.available === false || r.corrupted) {
      return "失效提醒状态不可读；不会重复弹窗，请人工核对登录态";
    }
    const ep = r.episode;
    if (!ep) {
      const cls = r.last_observation && r.last_observation.classification;
      return cls === "indeterminate" ? "登录态证据不足：未知" : "";
    }
    const state = String(ep.state || "");
    const display = String(ep.display_outcome || "");
    if (display === "UNKNOWN" || (state === "CLAIMED" && display === "AWAITING_RECEIPT")) {
      return "登录失效提醒展示结果未知；同一事件不会重复弹窗，请查看登录任务";
    }
    if (state === "SNOOZED") return "已稍后处理：本次失效不再提醒";
    if (state === "LOGIN_STARTED") return "已通过提醒发起重新登录";
    if (state === "SHOWN") return "已显示原生登录失效提醒";
    if (state === "PENDING") return "等待显示原生登录失效提醒";
    if (state === "RESOLVED") return "登录态已由新的健康证据确认恢复";
    return "";
  }
  // 纯函数 seam(离线单测,不触碰 DOM):登录区视图模型。
  // manualRecoveryText 由 last_manual_recovery 工件(后端 /api/cnnc-auth/status
  // 原样透传)生成非敏感文案:只含时间(HH:mm 上海)、outcome、cURL 计数与
  // 失败文件名——绝不含 at_redacted/路径/任何凭证形态;无该字段返回 ""。
  // curlRefreshText 同理,来自 last_curl_refresh 工件(--refresh-curl 写入);
  // SSO_LOGIN_REQUIRED → 明确提示需重新登录;无该字段返回 ""。
  function cnncAuthView(p) {
    const r = p && p.last_manual_recovery;
    let manualRecoveryText = "";
    if (r && typeof r === "object") {
      const bits = ["上次手动刷新"];
      const t = fmtShanghaiDateTime(r.completed_at);
      if (t !== "—") bits.push(t.slice(11, 16));
      bits.push(String(r.outcome || "UNKNOWN"));
      const expected = Number(r.curl_expected);
      const synced = Number(r.curl_synced);
      if (Number.isFinite(expected) && Number.isFinite(synced)) {
        bits.push("cURL " + synced + "/" + expected);
      }
      const failed = Array.isArray(r.curl_failed_files)
        ? r.curl_failed_files.filter((f) => f) : [];
      if (failed.length) bits.push("失败: " + failed.join(","));
      manualRecoveryText = bits.join(" · ");
    }
    const c = p && p.last_curl_refresh;
    let curlRefreshText = "";
    if (c && typeof c === "object") {
      const bits = ["上次 cURL 刷新"];
      const t = fmtShanghaiDateTime(c.completed_at);
      if (t !== "—") bits.push(t.slice(11, 16));
      if (String(c.outcome) === "SSO_LOGIN_REQUIRED") {
        bits.push("cURL 刷新需要重新登录");
      } else {
        bits.push(String(c.outcome || "UNKNOWN"));
        const expected = Number(c.curl_expected);
        const synced = Number(c.curl_synced);
        if (Number.isFinite(expected) && Number.isFinite(synced)) {
          bits.push("cURL " + synced + "/" + expected);
        }
        const failed = Array.isArray(c.curl_failed_files)
          ? c.curl_failed_files.filter((f) => f) : [];
        if (failed.length) bits.push("失败: " + failed.join(","));
      }
      curlRefreshText = bits.join(" · ");
    }
    return {
      statusText: cnncStatusText(p || {}),
      autoExpand: Boolean(p && p.login_required),
      manualRecoveryText,
      curlRefreshText,
      loginTask: cnncLoginTaskView(p),
      reminderText: cnncReminderView(p),
    };
  }
  function renderCnncAuth(p) {
    const chips = $("#cnnc-auth-chips");
    if (!chips) return;
    const view = cnncAuthView(p);
    const parts = ["状态 " + view.statusText];
    const refreshedAt = new Date(p.last_refresh_at || "").getTime();
    if (!Number.isNaN(refreshedAt) && p.last_refresh_at) {
      parts.push("最后刷新 " + fmtAgoAt(p.last_refresh_at, Date.now()));
    }
    chips.textContent = parts.join(" · ");
    const meta = $("#cnnc-auth-meta");
    if (meta) {
      const metaBits = [];
      if (view.manualRecoveryText) metaBits.push(view.manualRecoveryText);
      if (view.curlRefreshText) metaBits.push(view.curlRefreshText);
      if (view.loginTask.text) metaBits.push(view.loginTask.text);
      if (view.reminderText) metaBits.push(view.reminderText);
      if (p.last_error) metaBits.push("最近错误：" + p.last_error);
      meta.textContent = metaBits.join(" ｜ ");
    }
    const restartBtn = $("#cnnc-auth-login-restart");
    if (restartBtn) {
      restartBtn.style.display = view.loginTask.canRestart ? "" : "none";
      restartBtn.disabled = !view.loginTask.canRestart;
    }
    // 重新登录入口常驻(2026-09-10):login_required 只决定警告与自动展开,
    // 不决定按钮存在性——认证正常也可主动点。details 只开不关:正常状态
    // 绝不强制展开/收起,不重置用户操作。
    const d = $("#cnnc-auth");
    if (d && view.autoExpand && !d.open) d.open = true;
    if (view.loginTask.active) scheduleCnncLoginFastPoll(1000);
  }
  // Bug2B:fetch 必须有超时——永久 pending 的响应曾让 inFlight 永真、轮询链死亡。
  // fetcher 做成可注入 factory(tests/js 用 fake clock 驱动超时行为),失败文案逐字保留。
  const CNNC_FETCH_TIMEOUT_MS = 8000;
  // deps: {fetchImpl(url,opts), timers:{setTimeout,clearTimeout}, timeoutMs}
  function createCnncAuthFetcher(deps) {
    const fetchImpl = deps.fetchImpl || ((url, opts) => fetch(url, opts));
    const timers = deps.timers || {
      setTimeout: (fn, ms) => setTimeout(fn, ms),
      clearTimeout: (t) => clearTimeout(t),
    };
    const timeoutMs = deps.timeoutMs == null ? CNNC_FETCH_TIMEOUT_MS : Number(deps.timeoutMs);
    const st = { inFlight: false, lastPayload: null };
    async function run() {
      if (st.inFlight) return;
      st.inFlight = true;
      const abort = new AbortController();
      const timer = timers.setTimeout(() => abort.abort(), timeoutMs);
      try {
        const res = await fetchImpl("/dashboard/api/cnnc-auth/status", { signal: abort.signal });
        if (!res.ok) throw new Error("HTTP " + res.status);
        st.lastPayload = await res.json();
        renderCnncAuth(st.lastPayload);
      } catch (e) {
        const chips = $("#cnnc-auth-chips");
        if (chips) chips.textContent = "状态 — · CNNC 认证状态读取失败，稍后自动重试";
      } finally {
        timers.clearTimeout(timer);
        st.inFlight = false;
      }
    }
    return { run, state: st };
  }
  const cnncAuthFetcher = createCnncAuthFetcher({});
  let cnncLoginFastTimer = null;
  function scheduleCnncLoginFastPoll(delayMs) {
    if (typeof document !== "undefined" && document.visibilityState && document.visibilityState !== "visible") return;
    if (cnncLoginFastTimer !== null) return;
    cnncLoginFastTimer = setTimeout(async () => {
      cnncLoginFastTimer = null;
      await cnncAuthFetcher.run();
      const payload = cnncAuthFetcher.state && cnncAuthFetcher.state.lastPayload;
      if (cnncLoginTaskView(payload).active) scheduleCnncLoginFastPoll(1000);
    }, delayMs == null ? 1000 : delayMs);
  }
  const cnncPoller = createSaasFlowPoller({
    poll: () => cnncAuthFetcher.run(),
    visible: () => document.visibilityState === "visible",
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (t) => clearTimeout(t),
    intervalMs: CNNC_POLL_INTERVAL_MS,
  });

  // 重登 notice 三态文案（纯函数,Blocker 3 2026-09-10）:409 跨进程恢复锁被
  // 持有(后端 body 平铺 error_code 经 createActionClient 后 code 退化为
  // HTTP_409,故 status/code 双判)/429 60 秒节流/其他失败(code 优先,兜底
  // HTTP status,与既有通用文案同形)。
  function cnncLoginNoticeText(error) {
    if (error && (error.code === "LOGIN_RECONCILE_REQUIRED" || error.code === "RECONCILE_REQUIRED")) {
      return "上次登录结果仍需核对，未自动重开；请查看任务状态与凭证同步证据。";
    }
    if (error && (error.code === "COMMITTING_CANNOT_RESTART" || error.code === "STALE_LOGIN_TASK")) {
      return "该登录任务正在提交、已结束或已不是当前代际，不能重开。";
    }
    if (error && (error.code === "CNNC_LOGIN_ALREADY_RUNNING" || (error.status === 409 && error.code === "HTTP_409"))) {
      return "重新登录流程已经在进行中，请完成当前登录窗口";
    }
    if (error && error.status === 429) {
      return "登录浏览器已在启动中（60 秒内），请稍候。";
    }
    return "登录请求失败：" + ((error && error.code) || ("HTTP " + (error && error.status)));
  }

  async function cnncAuthLogin() {
    const btn = $("#cnnc-auth-login");
    const notice = $("#cnnc-auth-notice");
    if (!btn || btn.disabled) return;
    const client = getActionClient();
    if (!client) { if (notice) notice.textContent = "操作台不可用，无法发起重新登录。"; return; }
    setBtnLoading(btn, true, "正在启动登录浏览器…");
    if (notice) notice.textContent = "";
    try {
      const idem = "ui-login-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
      const res = await client.refresh("/dashboard/api/cnnc-auth/login", { idempotency_key: idem });
      if (res.error) {
        if (notice) notice.textContent = cnncLoginNoticeText(res.error);
        return;
      }
      if (notice) notice.textContent = (res && res.note) || "已创建或前置当前登录任务。";
      await cnncAuthFetcher.run();
      scheduleCnncLoginFastPoll(900);
    } catch (e) {
      if (notice) notice.textContent = "登录请求失败，请稍后重试。";
    } finally {
      setBtnLoading(btn, false, null, "重新登录");
    }
  }

  let cnncPendingRestart = null;
  async function cnncRestartLogin() {
    const btn = $("#cnnc-auth-login-restart");
    const notice = $("#cnnc-auth-notice");
    const client = getActionClient();
    const payload = cnncAuthFetcher.state && cnncAuthFetcher.state.lastPayload;
    const task = payload && payload.login_task && payload.login_task.task;
    if (!client || !task) {
      if (notice) notice.textContent = "当前没有可重开的登录任务。";
      return;
    }
    const target = cnncPendingRestart;
    if (!target || target.attempt_id !== task.attempt_id || target.generation !== task.generation) {
      // The dedicated button is itself the explicit restart intent.  No native
      // browser confirm is used; the first POST carries the exact target
      // attempt/generation and idempotency key.
      cnncPendingRestart = {
        attempt_id: task.attempt_id,
        generation: task.generation,
        idempotency_key: "ui-restart-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2),
      };
    }
    if (btn) setBtnLoading(btn, true, "正在请求重开…");
    try {
      const res = await client.refresh("/dashboard/api/cnnc-auth/login/restart", cnncPendingRestart);
      if (res.error) {
        cnncPendingRestart = null;
        if (notice) notice.textContent = cnncLoginNoticeText(res.error);
        return;
      }
      if (res.restart_pending) {
        if (notice) notice.textContent = (res && res.note) || "已请求取消旧窗口，收到释放确认后继续重开。";
        setTimeout(() => { if (cnncPendingRestart) cnncRestartLogin(); }, 900);
        return;
      }
      cnncPendingRestart = null;
      if (notice) notice.textContent = "已创建新的独立登录窗口；旧窗口与旧代际结果不会再写入。";
      await cnncAuthFetcher.run();
      scheduleCnncLoginFastPoll(900);
    } catch (e) {
      if (notice) notice.textContent = "重开请求失败，请稍后重试。";
    } finally {
      if (btn) setBtnLoading(btn, false, null, "明确重开新窗口");
    }
  }

  // 手动 cURL 刷新 notice 三态文案（纯函数,2026-09-10）:409 认证维护锁
  // 被持有(后端 body 平铺,code 经 createActionClient 退化为 HTTP_409,故
  // status/code 双判)/429 60 秒独立节流/其他失败(code 优先,兜底 HTTP
  // status,与 cnncLoginNoticeText 同形)。
  function cnncCurlRefreshNoticeText(error) {
    if (error && (error.status === 409 || error.code === "AUTH_MAINTENANCE_BUSY")) {
      return "CNNC 认证维护正在进行，请先完成当前操作";
    }
    if (error && error.status === 429) {
      return "cURL 刷新已在启动中（60 秒内），请稍候";
    }
    return "cURL 刷新请求失败：" + ((error && error.code) || ("HTTP " + (error && error.status)));
  }

  // 手动 cURL 刷新(2026-09-10):detached 拉起后端 --refresh-curl,立即返回;
  // 结果经 status 轮询的 last_curl_refresh 工件透出。请求期间按钮 disabled。
  async function cnncRefreshCurl() {
    const btn = $("#cnnc-auth-refresh-curl");
    const notice = $("#cnnc-auth-notice");
    if (!btn || btn.disabled) return;
    const client = getActionClient();
    if (!client) { if (notice) notice.textContent = "操作台不可用，无法发起 cURL 刷新。"; return; }
    setBtnLoading(btn, true, "正在启动 cURL 刷新…");
    if (notice) notice.textContent = "";
    try {
      const res = await client.refresh("/dashboard/api/cnnc-auth/refresh-curl", {});
      if (res.error) {
        if (notice) notice.textContent = cnncCurlRefreshNoticeText(res.error);
        return;
      }
      if (notice) notice.textContent = "已开始刷新 cURL，完成后状态区显示结果";
    } catch (e) {
      if (notice) notice.textContent = "cURL 刷新请求失败，请稍后重试。";
    } finally {
      setBtnLoading(btn, false, null, "刷新 cURL");
    }
  }

  // 从用户当前已登录浏览器导入 token（不新登录、不弹新窗口）。
  // 只把用户粘贴的值原样 POST 给本机受控端点；不写 console、不回显。
  async function cnncImportToken() {
    const btn = $("#cnnc-auth-import");
    const input = $("#cnnc-auth-token-input");
    const notice = $("#cnnc-auth-notice");
    if (!btn || btn.disabled) return;
    const token = String((input && input.value) || "").trim();
    if (!token) {
      if (notice) notice.textContent = "请先粘贴当前浏览器里的 token。";
      return;
    }
    const client = getActionClient();
    if (!client) {
      if (notice) notice.textContent = "操作台不可用，无法导入登录态。";
      return;
    }
    setBtnLoading(btn, true, "正在验证…");
    if (notice) notice.textContent = "";
    try {
      const res = await client.refresh(
        "/dashboard/api/cnnc-auth/import-token", { token });
      if (res.error) {
        if (notice) notice.textContent =
          "token 导入失败；请确认它来自当前已登录门户且仍有效。";
        return;
      }
      if (input) input.value = "";
      if (notice) notice.textContent = (res && res.note) || "当前浏览器登录态已导入。";
      cnncAuthFetcher.run();
    } catch (e) {
      if (notice) notice.textContent = "token 导入请求失败，请稍后重试。";
    } finally {
      setBtnLoading(btn, false, null, "导入当前登录态");
    }
  }


  // ---- 生产运行版本(Production Deployment Identity;只读 60s 轮询,与主看板解耦) ----
  const PI_POLL_INTERVAL_MS = 60000;
  const PI_FETCH_TIMEOUT_MS = 8000;
  const PI_STATUS_TEXTS = {
    MATCH: "✅ 当前生产代码与 GitHub 生产分支一致",
    CODE_CHANGED_AFTER_PROCESS_START: "⚠ 代码已更新但进程未重启(进程仍在运行旧版本)",
    BEHIND: "⚠ 当前生产机运行版本落后于 GitHub Production HEAD",
    AHEAD: "⚠ 本地存在未推送的生产提交",
    REMOTE_DIFFERS: "⚠ 本机代码与 GitHub 生产分支不一致",
    REMOTE_UNKNOWN: "GitHub 生产分支 HEAD 暂不可达(本地版本状态未知)",
  };
  function piStatusText(versionStatus) {
    return PI_STATUS_TEXTS[versionStatus] || "运行版本状态未知";
  }
  const PI_STATUS_WORDS = {
    MATCH: "版本一致",
    CODE_CHANGED_AFTER_PROCESS_START: "代码已更新未重启",
    BEHIND: "落后远端",
    AHEAD: "领先远端",
    REMOTE_DIFFERS: "与远端不一致",
    REMOTE_UNKNOWN: "远端不可达",
  };
  function piStatusWord(versionStatus) {
    return PI_STATUS_WORDS[versionStatus] || "未知";
  }
  function piWorkingTreeText(local) {
    const wt = local && local.working_tree;
    if (wt !== "CLEAN" && wt !== "DIRTY") return "未知";
    if (wt === "CLEAN") return "CLEAN";
    const cls = local.dirty && local.dirty.classification;
    if (cls === "ALL_ARTIFACTS") return "DIRTY(仅运行产物)";
    if (cls === "HAS_CODE_CHANGES") return "DIRTY(含代码改动)";
    return "DIRTY";
  }
  function piShaText(sha) {
    if (!sha) return "未知";
    return sha.length > 16 ? sha.slice(0, 8) + "…" + sha.slice(-6) : sha;
  }
  function renderProductionIdentity(p) {
    const chips = $("#pi-chips");
    if (!chips) return;
    const local = p.local || {}, startup = p.startup || {};
    const remote = p.remote || {}, cmp = p.comparison || {};
    const schedOk = p.scheduler && p.scheduler.status === "OK";
    chips.textContent = "版本 " + piStatusWord(cmp.version_status) +
      " · " + (local.git_branch || remote.branch || "—") +
      " · " + (local.git_sha || startup.git_sha || "").slice(0, 8) +
      " · 调度器 " + (schedOk ? "已注册" : "未知");
    const statusEl = $("#pi-status");
    if (statusEl) {
      const color = cmp.version_status === "MATCH" ? "var(--ok)"
        : (cmp.version_status === "REMOTE_UNKNOWN" || !cmp.version_status ||
           cmp.version_status === "UNKNOWN") ? "var(--muted)"
        : "var(--warn)";
      let html = '<div style="color:' + color + ';font-weight:600">' +
        esc(piStatusText(cmp.version_status)) + "</div>";
      (cmp.alerts || []).forEach((a) => {
        html += '<div style="color:var(--warn)">⚠ ' + esc(a) + "</div>";
      });
      statusEl.innerHTML = html;
    }
    const kv = $("#pi-kv");
    if (kv) {
      const proc = startup.process || {}, py = startup.python || {};
      const rows = [
        ["运行进程版本 Startup SHA", piShaText(startup.git_sha)],
        ["本地仓库 HEAD", piShaText(local.git_sha)],
        ["GitHub 生产分支 HEAD", piShaText(remote.git_sha)],
        ["生产分支", remote.branch || "—"],
        ["工作区", piWorkingTreeText(local)],
        ["进程启动时间", (proc.started_at || "—") +
          (proc.started_at_source ? "(" + proc.started_at_source + ")" : "")],
        ["Python", (py.version || "—") + (py.virtualenv ? " · venv" : " · 系统")],
      ];
      ((p.scheduler && p.scheduler.tasks) || []).forEach((t) => {
        rows.push(["计划任务 " + (t.name || "—"),
          (t.registered ? "已注册" : "未注册") +
          " · " + (t.state || "—") +
          " · LastRun " + (t.last_run_time || "—") +
          " · Result " + (t.last_task_result == null ? "—" : t.last_task_result)]);
      });
      kv.innerHTML = rows.map((r) => "<b>" + esc(r[0]) + "</b><span>" + esc(r[1]) + "</span>").join("");
    }
    const meta = $("#pi-meta");
    if (meta) meta.textContent = "生成于 " + (p.generated_at || "—");
  }
  // fetch 必须有超时(与 cnnc-auth 同型 factory;失败只降级本卡 chips 文案)
  function createProductionIdentityFetcher(deps) {
    const fetchImpl = deps.fetchImpl || ((url, opts) => fetch(url, opts));
    const timers = deps.timers || {
      setTimeout: (fn, ms) => setTimeout(fn, ms),
      clearTimeout: (t) => clearTimeout(t),
    };
    const timeoutMs = deps.timeoutMs == null ? PI_FETCH_TIMEOUT_MS : Number(deps.timeoutMs);
    const st = { inFlight: false };
    async function run() {
      if (st.inFlight) return;
      st.inFlight = true;
      const abort = new AbortController();
      const timer = timers.setTimeout(() => abort.abort(), timeoutMs);
      try {
        const res = await fetchImpl("/dashboard/api/production-identity", { signal: abort.signal });
        if (!res.ok) throw new Error("HTTP " + res.status);
        renderProductionIdentity(await res.json());
      } catch (e) {
        const chips = $("#pi-chips");
        if (chips) chips.textContent = "状态 — · 生产运行版本读取失败，稍后自动重试";
      } finally {
        timers.clearTimeout(timer);
        st.inFlight = false;
      }
    }
    return { run, state: st };
  }
  const prodIdentityFetcher = createProductionIdentityFetcher({});
  const prodIdentityPoller = createSaasFlowPoller({
    poll: () => prodIdentityFetcher.run(),
    visible: () => document.visibilityState === "visible",
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (t) => clearTimeout(t),
    intervalMs: PI_POLL_INTERVAL_MS,
  });

  // ---- v1.3 live local facts: independent ~3s poller, generation/date fences ----
  function createLiveSyncController(deps) {
    const timers = deps.timers || {
      setTimeout: (fn, ms) => setTimeout(fn, ms),
      clearTimeout: (t) => clearTimeout(t),
    };
    const nowMs = deps.nowMs || (() => Date.now());
    const visible = deps.visible || (() => true);
    const currentDate = deps.currentDate || (() => "");
    const timeoutMs = deps.timeoutMs == null ? 2500 : Number(deps.timeoutMs);
    const st = {
      generation: 0, dateKey: "", seq: 0, appliedSeq: 0, inFlight: false,
      controller: null, timer: null, coalesced: false, failures: 0,
      latest: null, lastSuccessAt: 0, lastSyncAt: 0, offline: false, error: null,
    };
    function clearTimer() {
      if (st.timer !== null) { timers.clearTimeout(st.timer); st.timer = null; }
    }
    function schedule(ms) {
      clearTimer();
      if (!visible() || deps.stopped) return false;
      st.timer = timers.setTimeout(() => { st.timer = null; run("poll"); }, Math.max(0, ms));
      return true;
    }
    async function run(reason) {
      if (deps.stopped) return { stopped: true };
      const key = String(currentDate() || "");
      if (key !== st.dateKey) {
        st.dateKey = key;
        st.generation += 1;
        st.appliedSeq = 0;
        st.latest = null;
        st.lastSuccessAt = 0;
        st.failures = 0;
        st.offline = false;
        st.error = null;
        if (st.controller) st.controller.abort();
        st.inFlight = false;
        st.controller = null;
      }
      if (!visible()) return { skipped: "hidden" };
      if (st.inFlight) { st.coalesced = true; return { coalesced: true }; }
      clearTimer();
      st.inFlight = true;
      st.coalesced = false;
      const gen = st.generation;
      const seq = ++st.seq;
      const ac = new AbortController();
      st.controller = ac;
      const timer = timers.setTimeout(() => ac.abort(), timeoutMs);
      try {
        const res = await deps.fetchLive(key, { signal: ac.signal });
        if (gen !== st.generation || seq !== st.seq || key !== String(currentDate() || "")) {
          return { ignored: true };
        }
        if (res && res.status === 304) {
          // Not modified updates only connection evidence; cached facts/timestamps stay put.
          st.lastSyncAt = nowMs();
          st.offline = false;
          if (deps.onConnection) deps.onConnection(st);
          return { notModified: true };
        }
        if (!res || res.status !== 200) throw new Error("HTTP " + (res && res.status));
        const payload = await res.json();
        if (gen !== st.generation || seq !== st.seq || key !== String(currentDate() || "")) {
          return { ignored: true };
        }
        st.appliedSeq = seq;
        st.latest = payload;
        st.lastSuccessAt = nowMs();
        st.lastSyncAt = st.lastSuccessAt;
        st.offline = false;
        st.error = null;
        st.failures = 0;
        if (deps.onData) deps.onData(payload, st, reason || "poll");
        return { ok: true };
      } catch (err) {
        if (gen !== st.generation || seq !== st.seq || key !== String(currentDate() || "")) {
          return { ignored: true };
        }
        st.failures += 1;
        st.offline = true;
        st.error = (err && err.name === "AbortError") ? "TIMEOUT" : "READ_FAILED";
        if (deps.onError) deps.onError(err, st);
        return { error: true };
      } finally {
        timers.clearTimeout(timer);
        if (gen === st.generation && seq === st.seq) {
          st.inFlight = false;
          st.controller = null;
          if (st.coalesced) {
            st.coalesced = false;
            timers.setTimeout(() => run("coalesced"), 0);
          } else if (st.offline) {
            schedule(Math.min(10000, 1000 * Math.pow(2, Math.min(st.failures - 1, 4))));
          } else {
            const next = Number((st.latest && st.latest.next_poll_ms) || 3000);
            schedule(Math.max(1000, Number.isFinite(next) ? next : 3000));
          }
        }
      }
    }
    function wake(reason) {
      if (deps.stopped) return { stopped: true };
      if (st.inFlight) { st.coalesced = true; return { coalesced: true }; }
      clearTimer();
      if (visible()) return run(reason || "wake");
      return { skipped: "hidden" };
    }
    function onHidden() { clearTimer(); }
    function stop() { deps.stopped = true; clearTimer(); if (st.controller) st.controller.abort(); }
    return {
      run, wake, onHidden, onVisible: () => wake("visible"), onFocus: () => wake("focus"),
      onOnline: () => wake("online"), onPageshow: () => wake("pageshow"), stop,
      setDate: () => wake("date-change"), state: st, _run: run,
    };
  }

  function liveFactsView(payload, meta) {
    const p = payload || {};
    const gw = p.growth_watch || {};
    const invalid = Boolean(meta && meta.invalid);
    let growthText = String(gw.text || "客户增长证据不足：未知");
    let tone = gw.state === "STALLED" ? "warn" : (gw.state === "NORMAL" ? "ok" : "unknown");
    if (invalid) {
      growthText = "数据已过期：连接中断或读取失败，无法判断客户增长";
      tone = "stale";
    }
    const customer = p.customer || {};
    const saas = p.saas || {};
    const customerText = customer.available
      ? ("客户 " + customer.count + "（观察 " + fmtShanghaiDateTime(customer.observed_at) + "）")
      : "客户 —（" + (customer.reason_code || "暂无可用观察") + "）";
    const saasText = saas.available
      ? ("SaaS " + saas.count + "（观察 " + fmtShanghaiDateTime(saas.observed_at) + "）")
      : "SaaS —（" + (saas.reason_code || "暂无观察") + "）";
    const close = p.closeout || {};
    const w = p.writer || {};
    let detail = (invalid ? "最后可信数据：" : "") + customerText + " · " + saasText +
      " · 阶段 " + (close.state || "未知") + (w.active ? (" · writer " + (w.command || "运行中")) : " · writer 空闲");
    if (invalid && p.server_time) detail += " · 最后成功服务时间 " + fmtShanghaiDateTime(p.server_time);
    const d = p.delivery || {};
    const f = d.final || {};
    const s = d.snapshot || {};
    let filesText = f.available
      ? ("正式表：已校验 FINALIZED/冻结/登记/清单/文件哈希 · " + String(f.mode || "normal") + (f.attention ? (" · 注意 " + f.attention) : ""))
      : ("正式表：" + (f.available === false ? (f.state || "不可用") : "尚未生成"));
    filesText += " ｜ 快照：" + (s.available ? ("已验证 " + String(s.row_count == null ? "?" : s.row_count) + " 行") : (s.state === "NONE" ? "尚无" : String(s.reason_code || "不可用")));
    const h = p.handoff || {};
    if (h.state && h.state !== "NONE") {
      filesText += " ｜ 18点交接：" + h.state + (h.reason_code ? ("（" + h.reason_code + "）") : "");
      if (h.manual_action_required) {
        filesText += " · 需人工处理" + (h.next_action ? ("：" + String(h.next_action)) : "");
      }
    }
    return {
      growthText, tone, detail, filesText,
      finalUrl: f.available && f.delivery_id ? ("/dashboard/api/deliveries/formal/" + encodeURIComponent(f.delivery_id) + "?date=" + encodeURIComponent(p.business_date || "")) : "",
      snapshotUrl: s.available && s.delivery_id ? ("/dashboard/api/deliveries/snapshot/" + encodeURIComponent(s.delivery_id) + "?date=" + encodeURIComponent(p.business_date || "")) : "",
      hasFinal: Boolean(f.available), hasSnapshot: Boolean(s.available),
    };
  }

  function renderLiveFacts(payload, meta) {
    const view = liveFactsView(payload, meta);
    const growth = $("#live-growth");
    if (growth) {
      growth.textContent = view.growthText;
      growth.className = "live-growth tone-" + view.tone;
    }
    const detail = $("#live-facts-detail");
    if (detail) detail.textContent = view.detail;
    const files = $("#live-files");
    if (files) files.textContent = view.filesText;
    const conn = $("#live-conn");
    if (conn) {
      conn.textContent = meta && meta.invalid
        ? "⚠ 连接失败，显示已失效"
        : ("连接正常 · " + fmtShanghaiDateTime(payload && payload.server_time));
    }
    const finalLink = $("#live-final-download");
    if (finalLink) {
      finalLink.style.display = view.hasFinal ? "" : "none";
      if (view.hasFinal) finalLink.setAttribute("href", view.finalUrl);
    }
    const snapLink = $("#live-snapshot-download");
    if (snapLink) {
      snapLink.style.display = view.hasSnapshot ? "" : "none";
      if (view.hasSnapshot) snapLink.setAttribute("href", view.snapshotUrl);
    }
  }

  function createLiveFetcher(fetchImpl) {
    const impl = fetchImpl || ((url, opts) => fetch(url, opts));
    return async (dateKey, opts) => impl(datedApiPath("/dashboard/api/live", dateKey), opts);
  }
  const liveSync = createLiveSyncController({
    fetchLive: createLiveFetcher((url, opts) => fetch(url, opts)),
    currentDate: () => requestedBusinessDate || businessDate || "",
    visible: () => document.visibilityState === "visible",
    onData: (payload) => renderLiveFacts(payload, { invalid: false }),
    onError: () => renderLiveFacts(liveSync.state.latest, { invalid: true }),
    timeoutMs: 2000,
  });

  let instantExportInFlight = false;
  function updateInstantExportUI() {
    const btn = $("#instant-export-btn");
    if (!btn) return;
    if (instantExportInFlight) {
      btn.disabled = true; btn.textContent = "正在生成当前快照…";
    } else if (!actionClient || opsUnavailable) {
      btn.disabled = true; btn.textContent = "操作台不可用";
    } else {
      btn.disabled = false;
      btn.textContent = "立即出表（当前快照）";
    }
  }
  async function instantExportClick() {
    if (instantExportInFlight) return;
    const st = $("#instant-export-status");
    const client = getActionClient();
    if (!client) { if (st) st.textContent = "操作台不可用"; return; }
    instantExportInFlight = true;
    updateInstantExportUI();
    if (st) st.textContent = "正在读取同一提交点的当前结果并生成快照…";
    try {
      const key = "ui-instant-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
      const res = await client.refresh("/dashboard/api/instant-exports", {
        business_date: businessDate || requestedBusinessDate || undefined,
        idempotency_key: key,
        snapshot_requested: true,
      });
      if (res && res.ok === false) {
        if (st) st.textContent = "未生成快照：" + (res.message || res.error_code || "未知错误");
        return;
      }
      if (res && res.download_url) {
        if (st) st.textContent = "当前快照已生成并可下载（" + (res.row_count == null ? "?" : res.row_count) + " 行；不可审批）";
        // Navigate only to the server-returned controlled delivery URL.
        const a = document.createElement("a");
        a.href = res.download_url;
        a.download = "";
        document.body.appendChild(a);
        a.click();
        a.remove();
        liveSync.wake("after-export");
      } else if (st) {
        st.textContent = "未收到可下载结果；未将该响应当作成功";
      }
    } catch (e) {
      if (st) st.textContent = "生成当前快照失败，请稍后重试";
    } finally {
      instantExportInFlight = false;
      updateInstantExportUI();
    }
  }

  function start() {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        ctl.onVisible(); sfPoller.onVisible(); cnncPoller.onVisible(); prodIdentityPoller.onVisible(); closeoutActionsPoller.onVisible();
        liveSync.onVisible();
      } else {
        ctl.onHidden(); sfPoller.onHidden(); cnncPoller.onHidden(); prodIdentityPoller.onHidden(); closeoutActionsPoller.onHidden();
        liveSync.onHidden();
      }
    });
    if (typeof window !== "undefined" && window.addEventListener) {
      window.addEventListener("focus", () => liveSync.onFocus());
      window.addEventListener("pageshow", () => liveSync.onPageshow());
      window.addEventListener("online", () => liveSync.onOnline());
    }
    const instantBtn = $("#instant-export-btn");
    if (instantBtn) instantBtn.addEventListener("click", instantExportClick);
    $("#refresh").addEventListener("click", () => ctl.run());
    updateInstantExportUI();
    const datePicker = $("#business-date-picker");
    if (datePicker) {
      datePicker.value = requestedBusinessDate;
      datePicker.addEventListener("change", () => {
        if (/^\d{4}-\d{2}-\d{2}$/.test(datePicker.value || "")) {
          window.location.search = "?date=" + encodeURIComponent(datePicker.value);
        }
      });
    }
    $("#jobs-toggle").addEventListener("click", () => {
      const m = $("#more"); m.classList.toggle("show");
      $("#jobs-toggle").textContent = m.classList.contains("show") ? "收起任务列表 ↑" : "查看全部招商局任务 ↓";
    });
    const sfRefresh = $("#sf-refresh");
    if (sfRefresh) sfRefresh.addEventListener("click", () => fetchSaasFlow(true));
    wireCustomerPrice();            // 客户价汇总/明细(只读 GET;无独立轮询链)
    wireOperatorButtons();          // 受控操作按钮(唯一允许 POST 的入口)
    bootstrapOperatorContext();     // 拿 per-process 操作令牌;失败 → 按钮禁用
    setInterval(updateLive, 1000);
    ctl.run();
    sfPoller.run();  // SaaS Flow 独立启动,不等 summary
    cnncPoller.run();  // CNNC 认证状态独立启动(30s 只读轮询)
    prodIdentityPoller.run();  // 生产运行版本独立启动(60s 只读轮询)
    liveSync.run("start");
  }
  // ---- 全链路性能监控(只读、纯展示) ------------------------------------
  // Unknown values stay "暂无数据"; a real zero is rendered as 0.  This view
  // never mixes the configured concurrency ceiling with observed in-flight.
  function perfVal(v) {
    if (v === null || v === undefined || v === "") return "暂无数据";
    const num = Number(v);
    if (!Number.isFinite(num)) return "暂无数据";
    return String(v);
  }
  function perfLatency(latency, keys) {
    if (!latency || latency.available === false) return "暂无数据";
    const values = keys.map((k) => perfVal(latency[k]));
    if (values.every((v) => v === "暂无数据")) return "暂无数据";
    return values.join(" / ") + " 毫秒";
  }
  function perfScopeShort(scope) {
    const labels = {
      frozen_snapshot: "计入权威收口",
      deduplicated_overlap: "与采集重叠，只计一次",
      excluded_stale_closed: "已关闭，不计入",
      excluded_out_of_scope: "范围外，不计入",
      run_level_only: "仅运行级",
      run_level_unattributed: "仅运行级未归属",
    };
    return labels[scope] || scope || "未标注范围";
  }
  function perfStageSum(stage) {
    if (!stage || !stage.count || stage.sum_ms === null || stage.sum_ms === undefined) return "暂无数据";
    return `${perfVal(stage.sum_ms)} 毫秒（${perfVal(stage.count)} 次）`;
  }
  function performanceView(perf) {
    if (!perf || perf.available === false) {
      return { bottleneck: (perf && (perf.bottleneck || perf.message)) || "暂无数据", rows: [] };
    }
    const m = perf.model || {}, d = perf.detail || {}, z = perf.zhaoshang || {};
    const s = perf.sqlite || {}, b = perf.business || {}, a = perf.auth || {};
    const c = perf.closeout || {}, ex = perf.excel || {}, w = perf.waits || {};
    const mb = perf.manual_blockers || {}, eo = perf.excel_output || {};
    const modelAvail = m.available !== false;
    const detailAvail = d.available !== false;
    const zsAvail = z.available !== false;
    const sql = s.latest_command || null;
    const wait = m.slot_wait_ms || {};
    const cfg = m.configured || {};
    const conc = m.concurrency || {};
    const tick = m.latest_tick || {};
    const wt = w.latest_tick || {};
    const wdb = w.day_from_db || {};
    const cs = c.single || {}, cd = c.daily || {};
    const exLatest = ex.latest || {}, exDay = ex.day || {}, exStages = exDay.stages || {};
    const dayWait = wdb.eligible_to_submit_wait_seconds || {};
    const rows = [];
    const add = (label, value) => rows.push({
      label,
      value: value === null || value === undefined || value === "" ? "暂无数据" : String(value),
    });

    add("模型：当日请求 / 成功 / 失败", modelAvail ? `${perfVal(m.requests)} / ${perfVal(m.success)} / ${perfVal(m.failed)}` : "暂无数据");
    add("模型：配置并发上限（产品硬上限，非实际在途）", perfVal(conc.configured_cap !== undefined ? conc.configured_cap : cfg.effective_concurrency));
    add("模型：本 tick 本地已派发未结算峰值（非服务商并发）", modelAvail ? perfVal(tick.model_max_inflight !== undefined ? tick.model_max_inflight : conc.local_dispatched_unsettled_peak_latest_tick) : "暂无数据");
    add("模型：客户端日志估算 HTTP 区间重叠峰值（非服务商并发）", modelAvail ? perfVal(m.peak_inflight) : "暂无数据");
    add("模型：客户端日志估算平均在途（活跃时段 / 全时段）", modelAvail ? `${perfVal(m.avg_concurrency)} / ${perfVal(m.avg_concurrency_window)}` : "暂无数据");
    add("模型：完成吞吐 QPS（活跃时段 / 全时段）", modelAvail ? `${perfVal(m.qps)} / ${perfVal(m.qps_window)} 次/秒` : "暂无数据");
    add("模型并发口径", "配置上限=产品/策略硬上限；本 tick 本地派发峰值=已派发未结算批次（含 gate 等待）；客户端日志估算峰值=以完成日志 ts 减 duration_ms 回推区间重叠（非起止计时实测）；服务商侧真实并发=未知（不可本地观测）");
    add("模型：响应耗时 P50 / P95 / P99", modelAvail ? perfLatency(m.latency_ms, ["p50_ms", "p95_ms", "p99_ms"]) : "暂无数据");
    add("模型：槽位等待 P95 / 最大（客户端 gate）", perfLatency(wait, ["p95_ms", "max_ms"]));
    add("模型：429 / 重试 / 超时", modelAvail ? `${perfVal(m.rate_limited)} / ${perfVal(m.retried_calls)} / ${perfVal(m.timeouts)}` : "暂无数据");
    add("模型：配额读取失败 / 重试（最近运行）", `${perfVal((m.quota_io || {}).read_failures)} / ${perfVal((m.quota_io || {}).read_retries)}`);
    add("DETAIL：已处理 / 成功率", detailAvail ? `${perfVal(d.processed)} / ${perfVal(d.success_rate)}` : "暂无数据");
    add("DETAIL：响应耗时 P95", detailAvail ? perfLatency(d.response_ms, ["p95_ms"]) : "暂无数据");

    add("收口：最近一次耗时（秒）", cs.available ? `${perfVal(cs.elapsed_seconds)} 秒${cs.outcome ? `（${cs.outcome}）` : ""}` : "暂无数据");
    add("收口：当日累计耗时（秒） / 次数", cd.available ? `${perfVal(cd.elapsed_seconds)} 秒 / ${perfVal(cd.count)} 次` : "暂无数据");
    let excelLatestPair = "暂无数据";
    if (exLatest.available) {
      if (exLatest.outcome === "reused" && (exLatest.excel_generate_ms === null || exLatest.excel_generate_ms === undefined) && (exLatest.excel_save_publish_ms === null || exLatest.excel_save_publish_ms === undefined)) {
        excelLatestPair = "未重新生成（复用已有 Excel）";
      } else {
        excelLatestPair = `${perfVal(exLatest.excel_generate_ms)} / ${perfVal(exLatest.excel_save_publish_ms)} 毫秒`;
      }
    }
    add("Excel：最近一次生成 / 保存发布（毫秒）", excelLatestPair);
    add("清单：最近一次生成+校验（毫秒）", exLatest.available ? perfVal(exLatest.manifest_generate_validate_ms) : "暂无数据");
    add("Excel：当日累计生成 / 保存发布 / 清单校验", exDay.available
      ? `${perfStageSum(exStages.excel_generate_ms)} / ${perfStageSum(exStages.excel_save_publish_ms)} / ${perfStageSum(exStages.manifest_generate_validate_ms)}`
      : "暂无数据");

    const act = wt.active_aggregation_wait || {}, elig = wt.eligible_to_submit_wait || {};
    add("等待：活跃聚合 / 资格→提交（最近 tick，最大毫秒）", (act.available || elig.available) ? `${perfVal(act.max_ms)} / ${perfVal(elig.max_ms)} 毫秒` : "暂无数据");
    add("等待：资格→提交（当日已提交 平均 / P95 / 最大，秒）", dayWait.available ? `${perfVal(dayWait.avg)} / ${perfVal(dayWait.p95)} / ${perfVal(dayWait.max)}` : "暂无数据");
    const tickOldest = wt.oldest_pending_age_seconds, liveOldest = wdb.oldest_pending_wait_seconds;
    add("等待：最老待提交（最近 tick / 实时，秒）", (tickOldest === null || tickOldest === undefined) && (liveOldest === null || liveOldest === undefined) ? "暂无数据" : `${perfVal(tickOldest)} / ${perfVal(liveOldest)}`);
    add("等待：待提交行数（实时）", wdb.pending_rows === null || wdb.pending_rows === undefined ? "暂无数据" : `${perfVal(wdb.pending_rows)} 条（缺 pending_since 锚点 ${perfVal(wdb.pending_rows_missing_anchor)} 条）`);
    add("延迟提交：原因", (w.delayed_submit || {}).available ? w.delayed_submit.text : "暂无数据：旧数据没有提交延迟计数");
    if (wt.flush_reason_detail && wt.flush_reason_detail.length) {
      add("等待：最近 tick 冲刷原因", wt.flush_reason_detail.map((r) => `${r.label}×${perfVal(r.count)}`).join("；"));
    }

    let authRecoveryText = "暂无数据";
    if (a.available) {
      if (a.recovery_counts) {
        authRecoveryText = `${perfVal(a.recovery_counts.auto)} / ${perfVal(a.recovery_counts.manual)} / ${perfVal(a.recovery_counts.unknown)}`;
      } else if (a.auto_refresh_success !== null && a.auto_refresh_success !== undefined) {
        authRecoveryText = `暂无数据 / 暂无数据 / ${perfVal(a.auto_refresh_success)}（旧字段合计，来源未分）`;
      }
    }
    add("认证：自动恢复 / 人工重登恢复 / 来源未知（今日）", authRecoveryText);
    add("认证：需人工登录事件 / 其他异常事件", a.available ? `${perfVal(a.manual_login_required_events)} / ${perfVal(a.auth_exception_events)}` : "暂无数据");

    add("招商局：创建任务数 / 平均任务大小", zsAvail ? `${perfVal(z.created_tasks)} / ${perfVal(z.avg_task_size)}` : "暂无数据");
    add("招商局：未完成任务 / 远端异常", zsAvail ? `${perfVal(z.unfinished_tasks)} / ${perfVal(z.remote_errors)}` : "暂无数据");
    add("招商局：平均排队等待（秒）", zsAvail && (z.queue_wait_seconds || {}).available ? perfVal(z.queue_wait_seconds.avg) : "暂无数据");

    add("人工阻塞：口径", mb.summary || "暂无数据");
    const groups = Array.isArray(mb.groups) ? mb.groups : [];
    groups.filter((g) => g && Number(g.count) > 0).slice(0, 8).forEach((g) => {
      const impact = g.affected_business_rows !== null && g.affected_business_rows !== undefined && Number.isFinite(Number(g.affected_business_rows))
        ? `，影响 ${perfVal(g.affected_business_rows)} 条业务行`
        : "";
      add(`人工阻塞：${g.label || g.reason_code || "未分类"}（${perfScopeShort(g.scope)}）`, `${perfVal(g.count)} 项${impact}`);
    });
    add("无 Excel：直接原因", eo.available === false ? "暂无数据" : (eo.summary_text || "暂无数据"));
    add("最终 Excel：已生成 / 已收口", eo.available === false || eo.available === undefined ? "暂无数据" : `${eo.has_excel ? "是" : "否"} / ${eo.finalized ? "是" : "否"}`);
    if (b.run_level_backlog !== undefined && b.run_level_backlog !== null) {
      add("业务：积压口径（权威 / 运行级）", `${b.backlog_scope && b.backlog_scope.basis === "frozen_snapshot" ? "冻结快照去重" : (b.backlog_scope && b.backlog_scope.basis) || "未标注"} / 运行级 ${perfVal(b.run_level_backlog)} 条`);
    }

    add("SQLite：事务数 / 平均提交（毫秒）", sql ? `${perfVal(sql.tx_count)} / ${perfVal(sql.commit_ms_avg)}` : "暂无数据");
    add("SQLite：最大锁等待（毫秒） / 繁忙次数", sql ? `${perfVal(sql.lock_wait_ms_max)} / ${perfVal(sql.busy_count)}` : "暂无数据");
    add("业务：商品总数 / 已处理 / 当前积压", `${perfVal(b.total_products)} / ${perfVal(b.processed)} / ${perfVal(b.backlog)}`);
    return {
      bottleneck: (perf.bottleneck || {}).text || "暂无数据",
      rows,
      scopeNote: (perf.scopes || {}).day || "",
    };
  }
  function renderPerf(perf) {
    const view = performanceView(perf);
    const bottleneck = $("#perf-bottleneck");
    if (bottleneck) bottleneck.textContent = view.bottleneck;
    const box = $("#perf-rows");
    if (box) {
      box.innerHTML = view.rows.map((r) =>
        `<div class="perf-row"><span>${esc(r.label)}</span><b>${esc(r.value)}</b></div>`
      ).join("");
    }
  }
  const api = { start, stop: () => { ctl.stop(); sfPoller.stop(); cnncPoller.stop(); prodIdentityPoller.stop(); closeoutActionsPoller.stop(); },
    performanceView, renderPerf,
    createPollController, createSaasFlowPoller, safeProgressText, sfPartialNotice,
    sfTreeHtml, sfGrowthText, sfCoverageText, jobProgressCell, progressDetail, outputDisplayName, drawerActionAvailability,
    createActionClient, actionOutcomeText, cnncStatusText, renderCnncAuth, cnncAuthView,
    cnncLoginTaskView, cnncReminderView,
    createLiveSyncController, liveFactsView, renderLiveFacts, createLiveFetcher, sfDelayMs,
    updateInstantExportUI, instantExportClick,
    cnncLoginNoticeText, cnncCurlRefreshNoticeText,
    fmtShanghaiDateTime, createCnncAuthFetcher,
    piStatusText, piStatusWord, piWorkingTreeText, renderProductionIdentity,
    createProductionIdentityFetcher,
    computeCloseoutBackendRunning, applyCloseoutRunningOverlay, isCloseoutWriter,
    resolveCloseoutActionsDate, closeoutUIRunning, updateCloseoutUI,
    forceCloseoutAvailability,
    pollDelay, inCloseoutWatchWindow, _setCloseoutStateForTest,
    armRebuildDrawerSwitch, resolveRebuildDrawerSwitch,
    rebuildOutcomeAdmitsLocalSupersede,
    businessDateFromSearch, datedApiPath,
    cpStatusCn, cpStatusPill, cpRowMatchesFilter, cpSortRows,
    localFallbackView, renderLocalFallback, remoteJobDiagnosticView };
  if (typeof window !== "undefined") { window.Dashboards = api; }
  if (typeof module !== "undefined" && module.exports) { module.exports = api; }
  if (typeof document !== "undefined") { document.addEventListener("DOMContentLoaded", start); }
})();
