const state = {
  data: null,
  serverMode: false,
  activeBatch: null,
  activeTab: "overview",
  gateKind: "all",
  gateStatus: "pending",
  roleFilter: "all",
  selectedGate: null,
  selectedSku: null,
  requests: [],
  drafts: [],
};

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));

const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;",
}[ch]));

const text = (value) => {
  if (value == null) return "";
  if (Array.isArray(value)) return value.map(text).filter(Boolean).join("；");
  if (typeof value === "object") return Object.entries(value).map(([k, v]) => `${k}: ${text(v)}`).join("；");
  return String(value);
};

const short = (value, limit = 140) => {
  const raw = text(value);
  return raw.length > limit ? `${raw.slice(0, limit - 1)}…` : raw;
};

const statusLabel = (status) => ({
  completed: "已自动完成",
  action_required: "待人工确认",
  blocked: "阻塞",
  pending: "待执行",
  approved: "已确认",
  rejected: "已驳回",
  "可上传": "可上传",
  "整理中": "整理中",
  "待供应商补充": "待供应商补充",
  "待核对": "待核对",
  "暂不整理": "暂不整理",
  "待确认": "待确认",
}[status] || status || "待确认");

const statusClass = (status) => ({
  completed: "completed", action_required: "action_required", blocked: "blocked", pending: "pending",
  approved: "ok", rejected: "bad", "可上传": "ok", "暂不整理": "warn",
}[status] || "pending");

const kindLabel = (kind) => ({
  send: "发送确认",
  business: "业务判断",
  financial: "价格/财务",
  file_write: "外部写入",
  unknown: "身份/归属",
}[kind] || kind || "确认");

const fmtTime = (value) => String(value || "").replace("T", " ").slice(0, 19);

function toast(message) {
  const node = $("#toast");
  node.textContent = message;
  node.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => node.classList.remove("show"), 2800);
}

async function getJSON(url) {
  const response = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" });
  if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
  return response.json();
}

async function postJSON(url, payload) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `${response.status} ${response.statusText}`);
  return data;
}

function runData(payload) {
  if (payload && payload.sop_run) return payload.sop_run;
  if (payload && Array.isArray(payload.batches)) return payload;
  return null;
}

async function loadServerData() {
  try {
    const payload = await getJSON("/api/run");
    const data = runData(payload);
    if (!data) throw new Error("报告中缺少 batches");
    state.data = data;
    state.serverMode = true;
    const known = state.activeBatch === "ALL" || data.batches.some((b) => b.batch_id === state.activeBatch);
    if (!known) {
      // Open on the overview: the tab counts people see first are totals.
      state.activeBatch = "ALL";
    }
    await mergeLiveGateStatus();
    await mergeLiveRequestStatus();
    await mergeLiveDraftStatus();
    renderAll();
    return true;
  } catch (error) {
    state.serverMode = false;
    renderMeta();
    showStartupHint();
    return false;
  }
}

/**
 * The run file stores the gate list as it was generated; review decisions
 * live in SQLite. Pull the live status so the counters and badges reflect
 * what was actually approved or rejected.
 */
async function mergeLiveGateStatus() {
  if (!state.data) return;
  let live = [];
  try {
    live = await getJSON("/api/gates?status=all");
  } catch (error) {
    return;
  }
  if (!Array.isArray(live) || !live.length) return;
  const byId = new Map(live.map((item) => [String(item.gate_id || ""), item]));
  for (const gate of state.data.gates || []) {
    const fresh = byId.get(String(gate.gate_id || ""));
    if (!fresh) continue;
    gate.status = fresh.status || gate.status;
    gate.resolution = fresh.resolution ?? gate.resolution;
    gate.resolved_at = fresh.resolved_at ?? gate.resolved_at;
  }
  for (const batch of state.data.batches || []) {
    for (const gate of batch.gates || []) {
      const fresh = byId.get(String(gate.gate_id || ""));
      if (!fresh) continue;
      gate.status = fresh.status || gate.status;
      gate.resolution = fresh.resolution ?? gate.resolution;
    }
  }
}

async function mergeLiveRequestStatus() {
  if (!state.data) return;
  state.requests = (state.data.requests || []).map((item) => ({ ...item }));
  let live = [];
  try {
    live = await getJSON("/api/requests?status=all");
  } catch (error) {
    return;
  }
  if (!Array.isArray(live)) return;
  const byId = new Map(live.map((item) => [String(item.request_id || ""), item]));
  const merged = new Map();
  for (const item of state.requests) merged.set(String(item.request_id || ""), item);
  for (const item of live) {
    const rid = String(item.request_id || "");
    if (!rid) continue;
    merged.set(rid, { ...(merged.get(rid) || {}), ...item });
  }
  state.requests = [...merged.values()];
}

async function mergeLiveDraftStatus() {
  state.drafts = [];
  try {
    state.drafts = await getJSON("/api/drafts?status=all");
  } catch (error) {
    state.drafts = [];
  }
}

function syncReportLink() {
  // The report lives outside the frontend root, so it is served through the
  // explicit /report/13steps route; the timestamp defeats browser caching.
  const link = $("#report-link");
  if (!link) return;
  const stamp = state.data?.generated_at || String(Date.now());
  link.href = `/report/13steps?t=${encodeURIComponent(stamp)}`;
}

function syncBanner(text, tone) {
  let node = $("#sync-banner");
  if (!node) {
    node = document.createElement("div");
    node.id = "sync-banner";
    const meta = $("#run-meta");
    if (meta && meta.parentNode) meta.parentNode.insertBefore(node, meta);
    else document.body.insertBefore(node, document.body.firstChild);
  }
  node.className = `sync-banner ${tone || ""}`;
  node.textContent = text;
  node.hidden = !text;
  return node;
}

async function loadNetdiskPanel() {
  const panel = $("#netdisk-panel");
  if (!panel) return;
  let status = null;
  try {
    status = await getJSON("/api/netdisk/status");
  } catch (error) {
    panel.innerHTML = '<span class="muted">无法读取归档状态</span>';
    return;
  }
  if (!status) return;
  if (status.running) {
    panel.innerHTML = `
      <p><b>${esc(status.message || "正在归档")}</b></p>
      <p class="muted">新增 ${status.copied || 0} · 跳过 ${status.skipped || 0} · 失败 ${status.failed || 0}（共 ${status.total || 0}）</p>`;
    setTimeout(loadNetdiskPanel, 1500);
    return;
  }
  const planned = status.planned || 0;
  const finished = status.finished_at ? `<p class="muted">上次结果：${esc(status.message || "")}</p>` : "";
  panel.innerHTML = `
    <p>计划归档 <b>${planned}</b> 个文件${status.accessible ? "" : "（当前网盘不可访问）"}</p>
    ${finished}
    <button class="btn btn-primary" id="netdisk-apply" ${planned ? "" : "disabled"}>归档到网盘</button>`;
  const button = $("#netdisk-apply");
  if (button) {
    button.addEventListener("click", async () => {
      const ok = window.confirm(`将 ${planned} 个文件写入网盘（\\192.0.2.42\\示例企业）。\n\n同名同大小的文件会自动跳过，不会覆盖不同内容的文件。\n\n确认开始？`);
      if (!ok) return;
      try {
        const result = await postJSON("/api/netdisk/apply", { confirm: true });
        toast(result.message || "已开始归档");
        loadNetdiskPanel();
      } catch (error) {
        toast(`归档失败：${error.message}`);
      }
    });
  }
}

async function watchBackgroundSync() {
  // The page opens before the sync finishes, so show what is happening and
  // reload the data once it lands.
  for (let i = 0; i < 400; i += 1) {
    let status = null;
    try {
      status = await getJSON("/api/sync/status");
    } catch (error) {
      return;
    }
    if (!status || (!status.running && status.stage === "idle")) {
      syncBanner("", "");
      return;
    }
    if (status.running) {
      // 后端按阶段给文案，前端只补一个已用时，让"在动"是可见的
      const stage = status.message || "正在同步最新数据";
      const elapsed = status.started_at ? Math.max(0, Math.round(Date.now() / 1000 - status.started_at)) : 0;
      syncBanner(`${stage}… 已 ${elapsed} 秒（页面可先看旧数据，完成后自动刷新）`, "running");
    } else {
      if (status.stage === "done") {
        const result = status.result || {};
        syncBanner(`同步完成：${result.message_count ?? "-"} 条消息，数据截止 ${result.data_cutoff ?? "-"}`, "done");
        await loadServerData();
        setTimeout(() => syncBanner("", ""), 4000);
      } else if (status.stage === "failed") {
        syncBanner(`同步失败：${status.message || "未知原因"}`, "failed");
      } else {
        syncBanner("", "");
      }
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 1500));
  }
}

function showStartupHint() {
  const view = $("#view");
  if (!view) return;
  view.innerHTML = `
    <section class="card">
      <h3>请通过启动脚本打开</h3>
      <p>这个页面需要后台服务配合。请关闭本页，回到文件夹，双击 <b>启动审核工作台.cmd</b>。</p>
      <p class="muted">直接双击 index.html 打开时页面拿不到数据，这是正常的。</p>
    </section>`;
}

function loadFile(file) {
  const reader = new FileReader();
  reader.onload = () => {
    try {
      const payload = JSON.parse(String(reader.result || "{}"));
      const data = runData(payload);
      if (!data) throw new Error("不是 sop_run.json / latest.json");
      state.data = data;
      state.serverMode = false;
      state.activeBatch = data.batches[0]?.batch_id || null;
      state.selectedGate = null;
      state.selectedSku = null;
      renderAll();
      toast("已导入报告；审核操作仅在本地标记，未写入数据库");
    } catch (error) {
      toast(`导入失败：${error.message}`);
    }
  };
  reader.readAsText(file, "utf-8");
}

function isAllBatches() {
  return state.activeBatch === "ALL";
}

function currentBatch() {
  if (!state.data) return null;
  if (isAllBatches()) return null;
  return state.data.batches.find((batch) => batch.batch_id === state.activeBatch) || state.data.batches[0] || null;
}

function batchesInScope() {
  if (!state.data) return [];
  return isAllBatches() ? state.data.batches || [] : [currentBatch()].filter(Boolean);
}

function renderMeta() {
  const node = $("#run-meta");
  if (!state.data) {
    node.innerHTML = '<span class="chip">等待数据</span>';
    return;
  }
  const summary = state.data.summary || {};
  node.innerHTML = [
    `<span class="chip ok">运行 ${esc(state.data.run_id || "-")}</span>`,
    `<span class="chip">最后一条消息 ${esc(fmtTime(state.data.data_cutoff))}</span>`,
    `<span class="chip">同步于 ${esc(fmtTime(state.data.generated_at))}</span>`,
    `<span class="chip ${state.serverMode ? "ok" : "warn"}">${state.serverMode ? "本地 API 已连接" : "离线 JSON 模式"}</span>`,
    `<span class="chip ${summary.netdisk_accessible ? "ok" : "bad"}">网盘 ${summary.netdisk_accessible ? "只读可访问" : "未连接"}</span>`,
    ...(state.data.unresolved_senders || []).length
      ? [`<span class="chip bad" title="${esc((state.data.unresolved_senders || []).map((u) => `${u.sender}（${u.count} 条，${u.conversation}）`).join('\n'))}">${(state.data.unresolved_senders || []).length} 个发送人待解析</span>`]
      : [],
  ].join("");
}

function renderMetrics() {
  const node = $("#metrics");
  if (!state.data) { node.innerHTML = ""; return; }
  const summary = state.data.summary || {};
  const scopeIds = new Set(batchesInScope().map((batch) => batch.batch_id));
  const pending = (state.data.gates || [])
    .filter((gate) => scopeIds.has(gate.batch_id) && gate.status === "pending").length;
  const all = isAllBatches();
  const batch = all ? null : currentBatch();
  const totalBatches = summary.batch_count ?? state.data.batches.length;
  const totalSku = summary.sku_count ?? 0;
  // 批次视图下，全局指标写成「本批 / 全部」，避免看着像总数变少了
  const pair = (value) => (all ? String(value) : `${value} / ${totalBatches}`);
  const metrics = all
    ? [
        ["批次数", totalBatches],
        ["SKU", totalSku],
        ["待确认", pending],
        ["缺口问题", summary.question_count ?? 0],
        ["命名问题", summary.naming_issue_count ?? 0],
        ["网盘", summary.netdisk_accessible ? "只读" : "阻塞"],
        ["价格提醒", summary.price_alert_count ?? 0],
      ]
    : [
        ["批次数（本批 / 全部）", `1 / ${totalBatches}`],
        ["SKU（本批 / 全部）", `${(batch?.skus || []).length} / ${totalSku}`],
        ["本批待确认", pending],
        ["缺口问题（全局）", summary.question_count ?? 0],
        ["命名问题（全局）", summary.naming_issue_count ?? 0],
        ["网盘", summary.netdisk_accessible ? "只读" : "阻塞"],
        ["价格提醒（全局）", summary.price_alert_count ?? 0],
      ];
  node.innerHTML = metrics.map(([label, value]) => `<div class="metric"><span>${esc(label)}</span><b>${esc(value)}</b></div>`).join("");
}

function renderBatchSelect() {
  const select = $("#batch-select");
  if (!state.data) { select.innerHTML = ""; return; }
  const options = state.data.batches.map((batch) => {
    const label = `${batch.batch_id} · ${batch.supplier_name || batch.supplier_code || "供应商待确认"}`;
    return `<option value="${esc(batch.batch_id)}" ${batch.batch_id === state.activeBatch ? "selected" : ""}>${esc(label)}</option>`;
  });
  // 总览：跨批次汇总，给需要统一处理的人看总量。
  options.unshift(`<option value="ALL" ${state.activeBatch === "ALL" ? "selected" : ""}>全部批次（总览）</option>`);
  select.innerHTML = options.join("");
  const batch = currentBatch();
  $("#batch-summary").textContent = batch
    ? `${batch.batch_status || ""} · ${batch.category || "类目待确认"} · ${batch.region || "区域待确认"} · ${batch.platform || "平台待确认"}`
    : "";
}

function renderTabs() {
  $$(".tab").forEach((button) => button.classList.toggle("active", button.dataset.tab === state.activeTab));
  const scopeIds = new Set(batchesInScope().map((batch) => batch.batch_id));
  const scopeGates = (state.data?.gates || []).filter((gate) => scopeIds.has(gate.batch_id));
  // 标签显示「还要处理多少」，和列表里的「N 项待处理」保持一致。
  $("#pending-badge").textContent = scopeGates.filter((gate) => gate.status === "pending").length;
  const scopeRequests = state.requests.filter((item) => scopeIds.has(item.batch_id));
  const requestBadge = $("#request-badge");
  if (requestBadge) requestBadge.textContent = scopeRequests.filter((item) => item.status !== "answered").length;
  const draftPending = state.drafts.filter((item) => item.status === "draft" || item.status === "confirmed").length;
  const draftBadge = $("#draft-badge");
  if (draftBadge) draftBadge.textContent = draftPending;
}

function renderAll() {
  renderMeta();
  renderMetrics();
  renderBatchSelect();
  renderTabs();
  renderView();
  syncReportLink();
}

function renderView() {
  const node = $("#view");
  if (!state.data) {
    node.innerHTML = '<div class="empty"><h2>还没有加载数据</h2><p>请关闭本页，双击 <code>启动审核工作台.cmd</code>。</p></div>';
    return;
  }
  if (!currentBatch() && !isAllBatches()) {
    node.innerHTML = '<div class="empty"><h2>报告里没有批次</h2><p>请检查 <code>sop_run.json</code> 是否包含 batches。</p></div>';
    return;
  }
  if (state.activeTab === "overview") renderOverview(node);
  else if (state.activeTab === "gates") renderGates(node);
  else if (state.activeTab === "requests") renderRequests(node);
  else if (state.activeTab === "drafts") renderDrafts(node);
  else if (state.activeTab === "skus") renderSkus(node);
  else if (state.activeTab === "steps") renderSteps(node);
  else if (state.activeTab === "naming") renderNaming(node);
  else if (state.activeTab === "messages") renderMessages(node);
}

function renderOverviewAll(node) {
  const batches = state.data.batches || [];
  const gates = state.data.gates || [];
  const requests = state.requests || [];
  const pendingGates = gates.filter((gate) => gate.status === "pending");
  const openRequests = requests.filter((item) => item.status !== "answered");
  const skuTotal = batches.reduce((sum, batch) => sum + (batch.skus || []).length, 0);
  const pendingByBatch = {};
  for (const gate of pendingGates) pendingByBatch[gate.batch_id] = (pendingByBatch[gate.batch_id] || 0) + 1;
  const requestByBatch = {};
  for (const item of openRequests) requestByBatch[item.batch_id] = (requestByBatch[item.batch_id] || 0) + 1;
  const roleCount = (list) => {
    const counts = { supplier: 0, developer: 0, operations: 0, employee: 0 };
    for (const item of list) {
      const role = item.ask_role || "employee";
      counts[role] = (counts[role] || 0) + 1;
    }
    return counts;
  };
  const gateRoles = roleCount(pendingGates);
  const requestRoles = roleCount(openRequests);

  node.innerHTML = `
    <div class="metric-row">
      <div class="metric"><span>批次</span><b>${batches.length}</b></div>
      <div class="metric"><span>SKU</span><b>${skuTotal}</b></div>
      <div class="metric"><span>待审核（全部批次）</span><b>${pendingGates.length}</b></div>
      <div class="metric"><span>待你提供（全部批次）</span><b>${openRequests.length}</b></div>
    </div>
    <div class="grid-2">
      <section class="card">
        <h3>按角色分布（全部批次）</h3>
        <table class="table">
          <thead><tr><th>角色</th><th>待审核</th><th>待你提供</th></tr></thead>
          <tbody>
            ${Object.entries(ROLE_LABELS).map(([key, label]) => `
              <tr><td><span class="role-tag role-${key}">${label}</span></td><td>${gateRoles[key] || 0}</td><td>${requestRoles[key] || 0}</td></tr>`).join("")}
          </tbody>
        </table>
        <p class="muted">点上面的「批次」下拉可以切到单个批次，每个模块只显示那个批次的内容。</p>
      </section>
      <section class="card">
        <h3>媒体归档到网盘</h3>
        <p class="muted">图片、说明书等聊天文件按「供应商 / 类目 / SKU」重命名后归档到网盘。</p>
        <div id="netdisk-panel" class="netdisk-panel">正在读取归档计划…</div>
      </section>
      <section class="card">
        <h3>各批次待处理量</h3>
        <table class="table">
          <thead><tr><th>批次</th><th>供应商</th><th>SKU</th><th>待审核</th><th>待提供</th></tr></thead>
          <tbody>
            ${batches.map((batch) => `
              <tr>
                <td>${esc(batch.batch_id)}</td>
                <td>${esc(batch.supplier_name || batch.supplier_code || "-")}</td>
                <td>${(batch.skus || []).length}</td>
                <td>${pendingByBatch[batch.batch_id] || 0}</td>
                <td>${requestByBatch[batch.batch_id] || 0}</td>
              </tr>`).join("")}
          </tbody>
        </table>
      </section>
    </div>`;
  loadNetdiskPanel();
}

function renderOverview(node) {
  if (isAllBatches()) { renderOverviewAll(node); return; }
  const batch = currentBatch();
  const steps = batch.steps || [];
  const gates = (batch.gates || []).filter((gate) => gate.status === "pending");
  const questions = batch.questions || [];
  const changes = batch.changes || [];
  const counts = steps.reduce((acc, step) => {
    acc[step.status] = (acc[step.status] || 0) + 1;
    return acc;
  }, {});
  node.innerHTML = `
    <div class="grid-2">
      <section class="card">
        <div class="eyebrow">当前批次</div>
        <h2>${esc(batch.batch_id)} · ${esc(batch.supplier_name || "供应商待确认")}</h2>
        <span class="badge ${statusClass(batch.batch_status)}">${esc(statusLabel(batch.batch_status))}</span>
        <dl class="kv" style="margin-top:14px">
          <dt>供应商代码</dt><dd>${esc(batch.supplier_code || "待确认")}</dd>
          <dt>类目 / 区域</dt><dd>${esc(batch.category || "待确认")} / ${esc(batch.region || "待确认")}</dd>
          <dt>平台</dt><dd>${esc(batch.platform || "待确认")}</dd>
          <dt>群聊 roomid</dt><dd><code>${esc(batch.roomid || "未定位")}</code></dd>
          <dt>提供 SKU</dt><dd>${esc(batch.provided_sku_count ?? "未取得")}</dd>
          <dt>实际整理</dt><dd>${esc(batch.actual_organized_sku_count ?? 0)}</dd>
          <dt>数据截止</dt><dd>${esc(fmtTime(state.data.data_cutoff))}</dd>
        </dl>
        <div class="queue-toolbar" style="margin-top:14px">
          <span class="badge completed">已自动完成 ${counts.completed || 0}</span>
          <span class="badge action_required">待确认 ${counts.action_required || 0}</span>
          <span class="badge blocked">阻塞 ${counts.blocked || 0}</span>
          <span class="badge">待执行 ${counts.pending || 0}</span>
        </div>
      </section>
      <section class="card">
        <h3>需要先处理的 ${gates.length} 项</h3>
        <div class="queue-list">
          ${gates.length ? gates.slice(0, 8).map((gate) => `
            <article class="queue-item kind-${esc(gate.kind)}" data-gate-id="${esc(gate.gate_id)}">
              <h4>${esc(gate.title)}</h4>
              <p>${esc(short(gate.detail, 90))}</p>
              <div class="meta"><span class="badge">第 ${esc(gate.step)} 步</span><span class="badge">${esc(kindLabel(gate.kind))}</span></div>
            </article>`).join("") : '<p class="muted">当前批次没有待确认项。</p>'}
        </div>
      </section>
    </div>
    <div class="grid-2">
      <section class="card">
        <h3>本轮自动执行</h3>
        <dl class="kv">
          <dt>自动更新字段</dt><dd>${esc((state.data.auto_updates || []).filter((u) => u.batch_id === batch.batch_id).length)} 项（已直接写入，无需确认）</dd>
          <dt>智能体判断</dt><dd>${esc((batch.gates || []).filter((g) => g.ai_judgement).length)} 条审核项已由模型读聊天后判断</dd>
          <dt>自动生成的询问</dt><dd>${esc((state.requests || []).filter((r) => r.batch_id === batch.batch_id && r.status !== "answered").length)} 项待你填写</dd>
        </dl>
        ${(state.data.auto_updates || []).filter((u) => u.batch_id === batch.batch_id).length ? `<ul class="issue-list">${(state.data.auto_updates || []).filter((u) => u.batch_id === batch.batch_id).slice(0, 6).map((u) => `<li><b>${esc(u.sku)}</b> ${esc(u.field)}：${esc(u.old_value || "空")} → ${esc(u.new_value)}</li>`).join("")}</ul>` : '<p class="muted">本批次没有检测到需要自动更新的字段变化。</p>'}
      </section>
      <section class="card">
        <h3>缺口与追问（${questions.length}）</h3>
        ${questions.length ? `<ul class="issue-list">${questions.slice(0, 10).map((q) => `<li><b>${esc(q.field_label || q.field)}</b>：${esc(q.question)}</li>`).join("")}</ul>` : '<p class="muted">没有缺口问题。</p>'}
      </section>
      <section class="card">
        <h3>变更与提醒（${changes.length}）</h3>
        ${changes.length ? `<ul class="issue-list">${changes.slice(0, 10).map((c) => `<li><b>${esc(c.field)}</b>：${esc(short(c.summary, 110))} <span class="badge">${esc(c.status)}</span></li>`).join("")}</ul>` : '<p class="muted">没有检测到变更。</p>'}
      </section>
    </div>`;
  node.querySelectorAll("[data-gate-id]").forEach((item) => item.addEventListener("click", () => {
    const gate = (state.data.gates || []).find((g) => g.gate_id === item.dataset.gateId);
    if (gate) openGate(gate);
  }));
}

const ROLE_LABELS = { supplier: "供应商", developer: "开发", operations: "运营", employee: "员工", colleague: "同事" };

function roleName(role) {
  return ROLE_LABELS[role] || "未分类";
}

function roleBar(counts) {
  const entries = [["all", "全部"], ...Object.entries(ROLE_LABELS)];
  return `<div class="role-bar">${entries.map(([key, label]) => {
    const count = key === "all" ? counts.all : counts[key] || 0;
    return `<button type="button" class="role-chip ${state.roleFilter === key ? "active" : ""}" data-role="${key}">${label} <b>${count}</b></button>`;
  }).join("")}</div>`;
}

function bindRoleBar(node) {
  node.querySelectorAll(".role-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.roleFilter = chip.dataset.role;
      renderView();
    });
  });
}

function roleTag(role, suffix = "索取") {
  const key = ROLE_LABELS[role] ? role : "employee";
  return `<span class="role-tag role-${key}">需向${roleName(role)}${suffix}</span>`;
}

function gateMatches(gate) {
  if (!isAllBatches() && gate.batch_id !== state.activeBatch && gate.batch_id !== "待归属") return false;
  if (state.gateKind !== "all" && gate.kind !== state.gateKind) return false;
  if (state.gateStatus !== "all" && gate.status !== state.gateStatus) return false;
  if (state.roleFilter !== "all" && (gate.ask_role || "employee") !== state.roleFilter) return false;
  return true;
}

function requestKindLabel(kind) {
  return {
    permission: "权限/许可",
    credential: "凭据/账号",
    confirm: "需要确认",
    value: "需要填写",
    opinion: "流程意见",
  }[kind] || kind || "需要提供";
}

function renderRequests(node) {
  const scopeIds = new Set(batchesInScope().map((batch) => batch.batch_id));
  const inScope = state.requests.filter((item) => scopeIds.has(item.batch_id));
  const all = inScope;
  const requests = state.roleFilter === "all"
    ? all
    : all.filter((item) => (item.ask_role || "employee") === state.roleFilter);
  const open = requests.filter((item) => item.status !== "answered");
  const answered = requests.filter((item) => item.status === "answered");
  const openInScope = all.filter((item) => item.status !== "answered");
  const counts = { all: openInScope.length };
  for (const item of openInScope) {
    const role = item.ask_role || "employee";
    counts[role] = (counts[role] || 0) + 1;
  }
  node.innerHTML = `
    <section class="card">
      ${roleBar(counts)}
      <div class="queue-toolbar">
        <h3 style="margin:0">智能体需要你提供（${open.length} 项待处理）</h3>
        <span class="muted">这些是智能体无法自己取得的信息；填完它才能继续往下走。</span>
      </div>
      <div class="queue-list">
        ${open.length ? open.map((item) => `
          <article class="queue-item kind-${esc(item.kind)}" data-request-id="${esc(item.request_id)}">
            <h4>${esc(item.title)}</h4>
            <p>${esc(short(item.detail, 160))}</p>
            <div class="meta">
              ${roleTag(item.ask_role, "提供")}
              <span class="badge">${esc(item.batch_id)}</span>
              <span class="badge">第 ${esc(item.step)} 步</span>
              <span class="badge">${esc(requestKindLabel(item.kind))}</span>
            </div>
            <div class="request-answer" data-answer-for="${esc(item.request_id)}">
              <input class="input" type="text" placeholder="在这里填写${esc(requestKindLabel(item.kind))}…" />
              <button class="btn btn-primary" type="button">提交</button>
            </div>
          </article>`).join("") : '<p class="muted">没有待处理的需求。智能体当前没有需要你提供的信息。</p>'}
      </div>
    </section>
    ${answered.length ? `
    <section class="card">
      <h3>已提供（${answered.length}）</h3>
      <div class="queue-list">
        ${answered.map((item) => `
          <article class="queue-item resolved">
            <h4>${esc(item.title)}</h4>
            <p class="muted">已提供：${esc(short(item.answer, 120))}</p>
            <div class="meta"><span class="badge">${esc(item.batch_id)}</span><span class="badge">第 ${esc(item.step)} 步</span></div>
          </article>`).join("")}
      </div>
    </section>` : ""}`;

  bindRoleBar(node);
  node.querySelectorAll("[data-answer-for]").forEach((box) => {
    const requestId = box.dataset.answerFor;
    const input = box.querySelector("input");
    const button = box.querySelector("button");
    button.addEventListener("click", () => submitAnswer(requestId, input.value));
    input.addEventListener("keydown", (event) => { if (event.key === "Enter") submitAnswer(requestId, input.value); });
  });
}

async function submitAnswer(requestId, answer) {
  const value = (answer || "").trim();
  if (!value) { toast("请先填写内容"); return; }
  if (!state.serverMode) { toast("离线模式无法提交；请用本地 API 模式打开工作台"); return; }
  try {
    const updated = await postJSON(`/api/requests/${encodeURIComponent(requestId)}/answer`, { answer: value });
    const idx = state.requests.findIndex((item) => item.request_id === requestId);
    if (idx >= 0) state.requests[idx] = { ...state.requests[idx], ...updated };
    toast("已提供给智能体，下次执行会读取");
    renderAll();
  } catch (error) {
    toast(`提交失败：${error.message}`);
  }
}

function renderGates(node) {
  const gates = (state.data.gates || []).filter(gateMatches);
  node.innerHTML = `
    <div class="queue-layout">
      <section class="card">
        ${roleBar((() => {
          const all = (state.data.gates || []).filter((gate) => gate.status === "pending");
          const counts = { all: all.length };
          for (const gate of all) {
            const role = gate.ask_role || "employee";
            counts[role] = (counts[role] || 0) + 1;
          }
          return counts;
        })())}
        <div class="queue-toolbar">
          <select class="select" id="gate-kind" style="min-width:150px">
            ${[
              ["all", "全部类型"], ["send", "发送确认"], ["business", "业务判断"],
              ["financial", "价格/财务"], ["file_write", "外部写入"], ["unknown", "身份/归属"],
            ].map(([value, label]) => `<option value="${value}" ${state.gateKind === value ? "selected" : ""}>${label}</option>`).join("")}
          </select>
          <select class="select" id="gate-status" style="min-width:130px">
            ${[["pending", "待确认"], ["approved", "已确认"], ["rejected", "已驳回"], ["all", "全部状态"]]
              .map(([value, label]) => `<option value="${value}" ${state.gateStatus === value ? "selected" : ""}>${label}</option>`).join("")}
          </select>
          <span class="muted">${gates.length} 项</span>
        </div>
        <div class="queue-list" id="gate-list">
          ${gates.length ? gates.map((gate) => `
            <article class="queue-item kind-${esc(gate.kind)} ${gate.status !== "pending" ? "resolved" : ""}" data-gate-id="${esc(gate.gate_id)}">
              <h4>${esc(gate.title)}</h4>
              <p>${esc(short(gate.detail, 110))}</p>
              ${gate.ai_judgement ? `<p class="ai-note"><b>智能体判断：</b>${esc(short(gate.ai_judgement, 120))}</p>` : ""}
              <div class="meta">
                ${roleTag(gate.ask_role)}
                <span class="badge">${esc(gate.batch_id)}</span>
                <span class="badge">第 ${esc(gate.step)} 步</span>
                <span class="badge">${esc(kindLabel(gate.kind))}</span>
                <span class="badge ${statusClass(gate.status)}">${esc(statusLabel(gate.status))}</span>
              </div>
            </article>`).join("") : `<div class="empty">本批次没有「${roleName(state.roleFilter === "all" ? "employee" : state.roleFilter)}」相关的事项${state.roleFilter === "all" ? "" : "，可切换上方批次查看其他批次"}。</div>`}
        </div>
      </section>
      <section class="card" id="gate-preview">
        <h3>选择左侧一项查看证据</h3>
        <p class="muted">审核只写本地审核状态，不会发送企业微信消息，也不会写入网盘。</p>
      </section>
    </div>`;
  bindRoleBar(node);
  $("#gate-kind").addEventListener("change", (event) => { state.gateKind = event.target.value; renderView(); });
  $("#gate-status").addEventListener("change", (event) => { state.gateStatus = event.target.value; renderView(); });
  node.querySelectorAll("[data-gate-id]").forEach((item) => item.addEventListener("click", () => {
    const gate = gates.find((g) => g.gate_id === item.dataset.gateId);
    if (gate) openGate(gate);
  }));
  if (state.selectedGate) renderGatePreview();
}

function renderGatePreview() {
  const preview = $("#gate-preview");
  if (!preview || !state.selectedGate) return;
  const gate = state.selectedGate;
  preview.innerHTML = `
    <h3>${esc(gate.title)}</h3>
    <div class="queue-toolbar">
      <span class="badge">${esc(gate.batch_id)}</span>
      <span class="badge">第 ${esc(gate.step)} 步</span>
      <span class="badge">${esc(kindLabel(gate.kind))}</span>
      <span class="badge ${statusClass(gate.status)}">${esc(statusLabel(gate.status))}</span>
    </div>
    <p>${esc(gate.detail)}</p>
    ${gate.ai_judgement ? `<div class="ai-block"><div class="eyebrow">智能体判断</div><p>${esc(gate.ai_judgement)}</p>${gate.ai_missing ? `<p class="muted"><b>缺少：</b>${esc(gate.ai_missing)}</p>` : ""}</div>` : ""}
    <h3 style="margin-top:14px">证据</h3>
    <div class="evidence-list">${renderEvidence(gate.evidence)}</div>
    ${gate.status === "pending" ? `
      <div style="margin-top:14px">
        <textarea id="gate-note-preview" placeholder="审核备注（可选）"></textarea>
        <div class="queue-toolbar">
          <button class="btn btn-ok" id="approve-gate" type="button">确认通过</button>
          <button class="btn btn-bad" id="reject-gate" type="button">驳回</button>
        </div>
      </div>` : `<p class="muted">该事项已处理：${esc(gate.resolution || gate.status)}</p>`}
  `;
  const approve = $("#approve-gate");
  const reject = $("#reject-gate");
  if (approve) approve.addEventListener("click", () => decideGate(gate.gate_id, "approved"));
  if (reject) reject.addEventListener("click", () => decideGate(gate.gate_id, "rejected"));
}

function renderEvidence(evidence) {
  if (!evidence || !evidence.length) return '<p class="muted">该事项没有附消息证据；请以规则和字段说明为准。</p>';
  return evidence.map((item) => {
    if (typeof item === "string") return `<div class="evidence-item"><p>${esc(item)}</p></div>`;
    return `<div class="evidence-item">
      <div class="meta">${esc(item.time || "")} · ${esc(item.sender || "")} · ${esc(item.role || "")}</div>
      <p>${esc(short(item.text || "", 500))}</p>
    </div>`;
  }).join("");
}

async function decideGate(gateId, decision) {
  const gate = (state.data.gates || []).find((item) => item.gate_id === gateId);
  if (!gate) return;
  const note = ($("#gate-note-drawer")?.value || $("#gate-note-preview")?.value || "").trim();
  if (state.serverMode) {
    try {
      const updated = await postJSON(`/api/gates/${encodeURIComponent(gateId)}/decision`, { decision, note });
      gate.status = updated.status;
      gate.resolution = updated.resolution;
      gate.resolved_at = updated.resolved_at;
      toast(decision === "approved" ? "已确认并写入本地数据库" : "已驳回并写入本地数据库");
      state.selectedGate = gate;
      renderAll();
      renderGatePreview();
      renderDrawerFoot(gate);
      return;
    } catch (error) {
      toast(`写入失败：${error.message}`);
      return;
    }
  }
  gate.status = decision;
  gate.resolution = note || "本地标记（未持久化）";
  toast("离线模式：仅本地标记，未写入数据库");
  renderAll();
  renderGatePreview();
  renderDrawerFoot(gate);
}

function bindGateChat(gate) {
  const log = $("#ai-chat-log");
  const input = $("#ai-ask-input");
  const button = $("#ai-ask-btn");
  if (!log || !input || !button) return;
  const ask = async (question) => {
    if (!question) return;
    const bubble = document.createElement("p");
    bubble.className = "ai-q";
    bubble.textContent = "你：" + question;
    log.appendChild(bubble);
    const answer = document.createElement("p");
    answer.className = "ai-a";
    answer.textContent = "智能体思考中…";
    log.appendChild(answer);
    log.scrollTop = log.scrollHeight;
    try {
      const result = await postJSON("/api/gate/ask", { gate_id: gate.gate_id, question });
      answer.textContent = result.answer || "（没有返回内容）";
      const note = $("#gate-note-drawer");
      if (note && !note.value.trim()) note.value = result.answer || "";
    } catch (error) {
      answer.textContent = "问不到智能体：" + error.message;
    }
    log.scrollTop = log.scrollHeight;
  };
  button.addEventListener("click", () => {
    const question = input.value.trim();
    input.value = "";
    ask(question);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      button.click();
    }
  });
  const box = log.closest(".ai-chat");
  if (box) box.querySelectorAll(".quick-asks button").forEach((quick) => quick.addEventListener("click", () => ask(quick.dataset.q)));
}

function openGate(gate) {
  state.selectedGate = gate;
  state.activeTab = "gates";
  renderAll();
  renderGatePreview();
  const drawer = $("#drawer");
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
  $("#drawer-kind").textContent = `${gate.batch_id} · 第 ${gate.step} 步 · ${kindLabel(gate.kind)}`;
  $("#drawer-title").textContent = gate.title;
  $("#drawer-body").innerHTML = `<p>${esc(gate.detail)}</p>${gate.ai_judgement ? `<div class="ai-block"><div class="eyebrow">智能体判断</div><p>${esc(gate.ai_judgement)}</p>${gate.ai_missing ? `<p class="muted"><b>缺少：</b>${esc(gate.ai_missing)}</p>` : ""}</div>` : ""}<h3 style="margin-top:14px">证据</h3><div class="evidence-list">${renderEvidence(gate.evidence)}</div>`;
  renderDrawerFoot(gate);
  const approve = $("#drawer-approve");
  const reject = $("#drawer-reject");
  if (approve) approve.addEventListener("click", () => decideGate(gate.gate_id, "approved"));
  if (reject) reject.addEventListener("click", () => decideGate(gate.gate_id, "rejected"));
}

function renderDrawerFoot(gate) {
  const foot = $("#drawer-foot");
  if (!foot) return;
  foot.innerHTML = gate.status === "pending"
    ? `<div class="ai-chat">
         <div class="eyebrow">问智能体（基于这条审核项自己的聊天记录回答）</div>
         <div class="ai-chat-log" id="ai-chat-log"></div>
         <div class="quick-asks">
           <button type="button" data-q="这条能不能通过？依据是什么，还需要补什么？">能否通过</button>
           <button type="button" data-q="该向供应商问什么？给出可直接复制发送的中文问句。">该问供应商什么</button>
           <button type="button" data-q="还缺哪些数据？按重要性排序列出来。">缺什么</button>
         </div>
         <div class="ai-chat-input">
           <input id="ai-ask-input" placeholder="直接问，例如：供应商全称怎么确认？" />
           <button type="button" class="btn btn-ghost" id="ai-ask-btn">问</button>
         </div>
       </div>
       <textarea id="gate-note-drawer" placeholder="审核备注（可选）"></textarea>
       <button class="btn btn-ok" id="drawer-approve" type="button">确认通过</button>
       <button class="btn btn-bad" id="drawer-reject" type="button">驳回</button>`
    : `<span class="badge ${statusClass(gate.status)}">${esc(statusLabel(gate.status))}</span><span class="muted">${esc(gate.resolution || "")}</span>`;
  bindGateChat(gate);
  const approve = $("#drawer-approve");
  const reject = $("#drawer-reject");
  if (approve) approve.addEventListener("click", () => decideGate(gate.gate_id, "approved"));
  if (reject) reject.addEventListener("click", () => decideGate(gate.gate_id, "rejected"));
}

function renderDrafts(node) {
  const drafts = state.drafts;
  const statusLabelMap = { draft: "待发送", confirmed: "已确认待发", sent: "已发送", failed: "发送失败", skipped: "已跳过" };
  node.innerHTML = `
    <section class="card">
      <div class="queue-toolbar">
        <h3 style="margin:0">外发草稿（${drafts.length}）</h3>
        <span class="muted">发送前必须人工确认；发送走企业微信客户群接口，会以应用身份发出。</span>
      </div>
      <div class="queue-list">
        ${drafts.length ? drafts.map((item) => `
          <article class="queue-item ${item.status === "sent" ? "resolved" : ""}">
            <h4>${esc(item.batch_id)} · ${esc(item.supplier_code)}</h4>
            <p class="muted">${item.missing_roomid ? '<b style="color:#c0392b">缺少群聊 roomid，无法发送</b>' : esc(item.roomid)}</p>
            <pre class="draft-content">${esc(item.content)}</pre>
            <div class="meta">
              <span class="badge">${esc(statusLabelMap[item.status] || item.status)}</span>
              <span class="badge">${item.source === "model" ? "模型润色" : "规则生成"}</span>
              ${item.status === "draft" && !item.missing_roomid ? '<button class="btn btn-primary" data-send-id="' + esc(item.draft_id) + '" type="button">确认并发送</button>' : ""}
              ${item.status === "confirmed" && !item.missing_roomid ? '<button class="btn btn-ok" data-send-id="' + esc(item.draft_id) + '" type="button">立即发送</button>' : ""}
              ${item.status === "failed" ? '<span class="muted">' + esc(item.send_result || "") + '</span>' : ""}
            </div>
          </article>`).join("") : '<p class="muted">还没有外发草稿。先运行 13 步并生成追问草稿。</p>'}
      </div>
    </section>`;

  node.querySelectorAll("[data-send-id]").forEach((button) => {
    button.addEventListener("click", () => sendDraft(button.dataset.sendId));
  });
}

async function sendDraft(draftId) {
  if (!state.serverMode) { toast("离线模式无法发送；请用本地 API 模式"); return; }
  if (!confirm("确认向供应商群发送这条消息吗？发送后供应商会看到，且无法撤回。")) return;
  try {
    const result = await postJSON(`/api/drafts/${encodeURIComponent(draftId)}/send`, {});
    if (result.ok) { toast("已发送"); }
    else { toast(`发送失败：${result.error}`); }
  } catch (error) {
    toast(`发送失败：${error.message}`);
  }
  await mergeLiveDraftStatus();
  renderAll();
}

function batchOnlyHint(node) {
  node.innerHTML = `<div class="empty"><h2>总览模式下不显示单个批次的明细</h2>
    <p>请在上方「批次」下拉里选择一个具体批次。</p></div>`;
}

function renderSkus(node) {
  if (isAllBatches()) { batchOnlyHint(node); return; }
  const batch = currentBatch();
  const skus = batch.skus || [];
  node.innerHTML = `
    <section class="card">
      <h3>SKU 明细（${skus.length}）</h3>
      <div class="table-wrap">
        <table>
          <thead><tr><th>SKU</th><th>状态</th><th>库存</th><th>产品/包装尺寸</th><th>净重/毛重</th><th>自提 DDP / 一件代发</th><th>颜色</th><th>缺口</th><th>Ota 备注</th></tr></thead>
          <tbody>
            ${skus.length ? skus.map((sku) => {
              const f = sku.fields || {};
              return `<tr class="clickable" data-sku="${esc(sku.sku)}">
                <td><b>${esc(sku.sku)}</b></td>
                <td><span class="badge ${statusClass(sku.status)}">${esc(statusLabel(sku.status))}</span></td>
                <td>${esc(f.stock ?? "—")}</td>
                <td>${esc(f.product_dimensions || "—")}<br><span class="muted">${esc(f.package_dimensions || "—")}</span></td>
                <td>${esc(f.net_weight || "—")}<br><span class="muted">${esc(f.gross_weight || "—")}</span></td>
                <td>${esc(f.pickup_ddp_price ?? "—")}<br><span class="muted">${esc(f.dropship_price ?? "—")}</span></td>
                <td>${esc(text(f.product_color) || "—")}</td>
                <td>${esc((sku.gaps || []).length)}</td>
                <td>${esc(sku.ota_remark || "—")}</td>
              </tr>`;
            }).join("") : '<tr><td colspan="9">没有 SKU</td></tr>'}
          </tbody>
        </table>
      </div>
    </section>`;
  node.querySelectorAll("[data-sku]").forEach((row) => row.addEventListener("click", () => {
    const sku = skus.find((item) => item.sku === row.dataset.sku);
    if (sku) openSku(sku);
  }));
}

function openSku(sku) {
  state.selectedSku = sku;
  const drawer = $("#drawer");
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
  $("#drawer-kind").textContent = `${sku.batch_id} · ${sku.region || "区域待确认"} · ${sku.platform || "平台待确认"}`;
  $("#drawer-title").textContent = sku.sku;
  const fields = sku.fields || {};
  const gaps = sku.gaps || [];
  const media = (sku.media || []).filter((item) => item.sender_role === "supplier");
  $("#drawer-body").innerHTML = `
    <div class="queue-toolbar"><span class="badge ${statusClass(sku.status)}">${esc(statusLabel(sku.status))}</span><span class="badge">${esc(sku.ota_remark || "无 Ota 备注")}</span></div>
    <dl class="kv">
      ${Object.entries(fields).filter(([key]) => !key.startsWith("_")).map(([key, value]) => `<dt>${esc(key)}</dt><dd>${esc(text(value) || "—")}</dd>`).join("")}
    </dl>
    <h3 style="margin-top:14px">缺口（${gaps.length}）</h3>
    ${gaps.length ? `<ul class="issue-list">${gaps.map((gap) => `<li><b>${esc(gap.label || gap.rule)}</b>：${esc(gap.detail)}</li>`).join("")}</ul>` : '<p class="muted">没有缺口。</p>'}
    <h3 style="margin-top:14px">供应商附件（${media.length}）</h3>
    <div class="evidence-list">
      ${media.map((item) => {
        const path = item.file_path || "";
        const link = state.serverMode && path ? `/api/media?path=${encodeURIComponent(path)}` : "";
        return `<div class="evidence-item"><b>${esc(item.file_name || path)}</b><div class="meta">${esc(item.category || "")} · ${esc(item.width || "")}${item.height ? `×${esc(item.height)}` : ""}</div>${link ? `<a href="${esc(link)}" target="_blank" rel="noopener">打开附件</a>` : `<span class="muted">${esc(path)}</span>`}</div>`;
      }).join("") || '<p class="muted">没有供应商附件。</p>'}
    </div>`;
  $("#drawer-foot").innerHTML = `<a class="btn btn-ghost" href="/report/sop_run.xlsx" target="_blank" rel="noopener">打开 Excel 报告</a><button class="btn btn-ghost" id="drawer-close-2" type="button">关闭</button>`;
  $("#drawer-close-2").addEventListener("click", closeDrawer);
}

function renderSteps(node) {
  if (isAllBatches()) { batchOnlyHint(node); return; }
  const batch = currentBatch();
  node.innerHTML = `
    <section class="card">
      <h3>${esc(batch.batch_id)} · 13 步执行</h3>
      <div class="steps-grid">
        ${(batch.steps || []).map((step) => `<article class="step-card ${esc(step.status)}">
          <div class="step-top"><b>${esc(step.seq)}. ${esc(step.title)}</b><span class="badge ${statusClass(step.status)}">${esc(statusLabel(step.status))}</span></div>
          <p>${esc((step.evidence || []).join("；") || "无证据")}</p>
          <div class="gates">${(step.gate_ids || []).length ? `关联 ${esc(step.gate_ids.length)} 个确认项` : "无关联确认项"}</div>
        </article>`).join("")}
      </div>
    </section>`;
}

function renderNaming(node) {
  const plan = ((state.data.naming || {}).plan || []).filter((item) => item.batch_id === state.activeBatch);
  node.innerHTML = `
    <section class="card">
      <h3>命名与归档计划（${plan.length}）</h3>
      <p class="muted">只生成目标文件名和目录，不代表已写入网盘。</p>
      <div class="table-wrap">
        <table>
          <thead><tr><th>SKU</th><th>原始文件</th><th>目标文件</th><th>角色</th><th>问题</th></tr></thead>
          <tbody>${plan.length ? plan.map((item) => `<tr>
            <td>${esc(item.sku)}</td>
            <td>${esc(item.original_name || item.file_name)}</td>
            <td><code>${esc(item.file_name)}</code></td>
            <td>${esc(item.role || "")}</td>
            <td>${esc((item.issues || []).join("；") || "—")}</td>
          </tr>`).join("") : '<tr><td colspan="5">没有命名计划</td></tr>'}</tbody>
        </table>
      </div>
    </section>`;
}

function renderMessages(node) {
  if (isAllBatches()) { batchOnlyHint(node); return; }
  const batch = currentBatch();
  const allMessages = batch.messages || [];
  const counts = { all: allMessages.length };
  for (const message of allMessages) {
    const role = message.role || "unknown";
    counts[role] = (counts[role] || 0) + 1;
  }
  const messages = allMessages
    .filter((message) => state.roleFilter === "all" || (message.role || "unknown") === state.roleFilter)
    .slice(-40)
    .reverse();
  node.innerHTML = `
    ${roleBar(counts)}
    <div class="grid-2">
      <section class="card">
        <h3>最近消息（${messages.length}${state.roleFilter === "all" ? "" : " / 已筛选"}）</h3>
        <div class="evidence-list">
          ${messages.length ? messages.map((message) => `<div class="evidence-item">
            <div class="meta">${esc(fmtTime(message.time))} · ${esc(message.sender || "未标注")} · <span class="role-pill role-${esc(message.role || "unknown")}">${esc(roleName(message.role))}</span></div>
            <p>${esc(short(message.text || "[媒体/无文字]", 500))}</p>
          </div>`).join("") : '<p class="muted">这个角色下该批次没有消息。</p>'}
        </div>
      </section>
      <section class="card">
        <h3>完整核对</h3>
        <p>消息、发送人、时间、附件和嵌套记录在独立报告中查看。</p>
        <p><a class="btn btn-primary" href="/report/batch/${encodeURIComponent(batch.batch_id)}.xlsx" target="_blank" rel="noopener">下载本批次聊天记录 Excel（${(batch.messages || []).length} 条）</a></p>
        <p><a class="btn btn-ghost" href="/report/conversations.xlsx" target="_blank" rel="noopener">打开会话核对 Excel（全部会话汇总）</a></p>
        <p><a class="btn btn-ghost" href="/report/all_messages.xlsx" target="_blank" rel="noopener">打开全部消息 Excel（所有批次）</a></p>
        <h3 style="margin-top:16px">当前边界</h3>
        <ul class="issue-list">
          <li>审核只写本地 gate 状态，不发送企业微信消息。</li>
          <li>网盘写入、金山 Ota 写入、后端日志写入仍需人工确认。</li>
          <li>没有证据的字段不猜，保留为缺口或待确认。</li>
        </ul>
      </section>
    </div>`;
  bindRoleBar(node);
}

function closeDrawer() {
  const drawer = $("#drawer");
  drawer.classList.remove("open");
  drawer.setAttribute("aria-hidden", "true");
}

function bind() {
  $("#tabs").addEventListener("click", (event) => {
    const button = event.target.closest("[data-tab]");
    if (!button) return;
    state.activeTab = button.dataset.tab;
    renderAll();
  });
  $("#batch-select").addEventListener("change", (event) => {
    state.activeBatch = event.target.value;
    state.selectedGate = null;
    renderAll();
  });
  $("#refresh-btn").addEventListener("click", async () => {
    const button = $("#refresh-btn");
    const label = button.textContent;
    button.disabled = true;
    button.textContent = "同步中…（约 10 秒）";
    try {
      const result = await postJSON("/api/refresh", {});
      await loadServerData();
      toast(`已同步到 ${fmtTime(result.data_cutoff)}，共 ${result.message_count} 条消息`);
    } catch (error) {
      toast(`同步失败：${error.message}`);
    } finally {
      button.disabled = false;
      button.textContent = label;
      syncReportLink();
    }
  });
  $("#drawer-close").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeDrawer(); });
}

bind();
loadServerData();  // 失败时由 showStartupHint 给出启动指引，不再渲染空态覆盖它
watchBackgroundSync();
