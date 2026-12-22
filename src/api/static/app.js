/* WorkPilot 极简统一智能体控制器（单悬浮框 · 内网安全 · RBAC · HITL 暂停续跑） */

const MODE_CONFIG = {
  delivery: {
    title: "课题组项目要交付了，还有哪里没对齐？",
    sub: "只读挂载本地课题组项目目录（协议、代码、仿真日志、验收报告），内网离线一键体检，直接出红线图、整改清单与 Word 原位批注。",
    placeholder: "一句话交代即可（例如：帮我体检一下这个项目，明天要交验收了）...",
    quick: [
      { label: "一键交付前全量体检", prompt: "帮我全面体检一下当前项目，明天要交验收了。" },
      { label: "排查协议与软硬件代码冲突", prompt: "对照技术协议与工程代码，查出所有软硬件参数不一致与高危隐患。" },
      { label: "复算仿真/测试日志并批注报告", prompt: "复算全部仿真/测试原始数据，画红线对比图并批注验收报告初稿。" },
    ],
  },
  chat: {
    title: "关于这个项目，想深入查哪一块？",
    sub: "针对当前已挂载的课题组代码仓、技术协议、测试日志或报告，进行多轮深度问答、代码排查或定制 Python 复算。",
    placeholder: "针对当前项目直接追问（例如：帮我看看驱动代码第 14 行该怎么改、或者只重算 S05 工况）...",
    quick: [
      { label: "梳理当前目录代码与文件结构", prompt: "帮我梳理当前工作区全部文件的作用和依赖关系。" },
      { label: "分析驱动/业务代码里的风险点", prompt: "通读当前工作区的源码文件，指出所有可能影响硬件安全或验收指标的代码风险。" },
    ],
  },
};

let currentMode = localStorage.getItem("wp_mode") || "delivery";
let currentRole = localStorage.getItem("wp_role") || "admin";
let workspaces = [];
let providers = [];
let vendorPresets = {};
let rolesMeta = {};
let securityCfg = { airgap_mode: false, hitl_on_sensitive: true, hitl_on_annotate: false, sensitive_keywords: [] };
let allSessions = [];
let activeWsId = localStorage.getItem("wp_active_ws") || null;
let activeSessionId = localStorage.getItem("wp_active_session") || null;
let wsDetail = null;
let isStreaming = false;
let previewCodeText = "";
let editingProviderId = null;

function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove("show"), 2800);
}

function apiFetch(url, opts = {}) {
  const headers = Object.assign({ "X-WorkPilot-Role": currentRole }, opts.headers || {});
  return fetch(url, Object.assign({}, opts, { headers }));
}

function renderMd(md) {
  if (!md) return "";
  const blocks = [];
  let text = md.replace(/```(\w*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const i = blocks.length;
    blocks.push(`<pre><code>${esc(code.trimEnd())}</code></pre>`);
    return `@@CB_${i}@@`;
  });
  const lines = text.split("\n");
  let html = "", inUl = false, inOl = false, inTbl = false, tRows = [];
  const closeList = () => {
    if (inUl) { html += "</ul>"; inUl = false; }
    if (inOl) { html += "</ol>"; inOl = false; }
  };
  const closeTbl = () => {
    if (!inTbl) return;
    if (tRows.length >= 2) {
      html += `<div class="md-tbl-wrap"><table><thead><tr>` +
        tRows[0].map(h => `<th>${fmt(h)}</th>`).join("") + `</tr></thead><tbody>`;
      for (let i = 2; i < tRows.length; i++) {
        html += `<tr>` + tRows[i].map(c => `<td>${fmt(c)}</td>`).join("") + `</tr>`;
      }
      html += `</tbody></table></div>`;
    }
    inTbl = false; tRows = [];
  };
  const fmt = s => esc(s)
    .replace(/`\[达标\]`/g, `<span class="badge-pass">达标</span>`)
    .replace(/`\[超标\]`/g, `<span class="badge-fail">超标</span>`)
    .replace(/`\[高危\]`/g, `<span class="badge-fail">高危</span>`)
    .replace(/`\[中危\]`/g, `<span class="badge-warn">中危</span>`)
    .replace(/`\[需确认\]`/g, `<span class="badge-info">需确认</span>`)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\*([^*]+)\*/g, "<em>$1</em>");

  for (const raw of lines) {
    const l = raw.trimEnd();
    if (/^@@CB_\d+@@$/.test(l.trim())) { closeList(); closeTbl(); html += l.trim(); continue; }
    if (l.trim().startsWith("|") && l.trim().endsWith("|")) {
      closeList(); inTbl = true;
      tRows.push(l.trim().slice(1, -1).split("|").map(x => x.trim()));
      continue;
    } else closeTbl();
    if (/^####\s+/.test(l)) { closeList(); html += `<h4>${fmt(l.replace(/^####\s+/, ""))}</h4>`; continue; }
    if (/^###\s+/.test(l)) { closeList(); html += `<h3>${fmt(l.replace(/^###\s+/, ""))}</h3>`; continue; }
    if (/^##\s+/.test(l))  { closeList(); html += `<h2>${fmt(l.replace(/^##\s+/, ""))}</h2>`; continue; }
    if (/^#\s+/.test(l))   { closeList(); html += `<h1>${fmt(l.replace(/^#\s+/, ""))}</h1>`; continue; }
    if (/^>\s?/.test(l))   { closeList(); html += `<blockquote>${fmt(l.replace(/^>\s?/, ""))}</blockquote>`; continue; }
    if (/^[-*]\s+/.test(l)) {
      if (inOl) { html += "</ol>"; inOl = false; }
      if (!inUl) { html += "<ul>"; inUl = true; }
      html += `<li>${fmt(l.replace(/^[-*]\s+/, ""))}</li>`; continue;
    }
    if (/^\d+\.\s+/.test(l)) {
      if (inUl) { html += "</ul>"; inUl = false; }
      if (!inOl) { html += "<ol>"; inOl = true; }
      html += `<li>${fmt(l.replace(/^\d+\.\s+/, ""))}</li>`; continue;
    }
    closeList();
    if (l.trim() === "" || /^---+$/.test(l.trim())) continue;
    html += `<p>${fmt(l)}</p>`;
  }
  closeList(); closeTbl();
  return html.replace(/@@CB_(\d+)@@/g, (_, i) => blocks[Number(i)] || "");
}

/* ---------- 侧栏与模式 ---------- */
function toggleSidebar() {
  document.body.classList.toggle("sidebar-collapsed");
  document.getElementById("btnExpandSb").hidden = !document.body.classList.contains("sidebar-collapsed");
}

function setMode(mode) {
  if (!MODE_CONFIG[mode]) mode = "delivery";
  currentMode = mode;
  localStorage.setItem("wp_mode", mode);
  document.querySelectorAll(".mode-pill-btn").forEach(b => b.classList.toggle("active", b.dataset.mode === mode));
  const cfg = MODE_CONFIG[mode];
  document.getElementById("welcomeTitle").textContent = cfg.title;
  document.getElementById("welcomeSub").textContent = cfg.sub;
  document.getElementById("msgInput").placeholder = cfg.placeholder;
  const si = document.getElementById("scholarInline");
  if (si) si.hidden = true;
  const qc = document.getElementById("quickChips");
  if (qc) {
    const items = cfg.quick || [];
    qc.innerHTML = items.map((item, i) => `<button type="button" class="quick-chip" onclick="runQuickPrompt(${i})">${esc(item.label)}</button>`).join("");
  }
}

function runQuickPrompt(idx) {
  const cfg = MODE_CONFIG[currentMode];
  if (!cfg || !cfg.quick || !cfg.quick[idx]) return;
  const inp = document.getElementById("msgInput");
  inp.value = cfg.quick[idx].prompt;
  sendTask();
}

function setIdleState(isIdle) {
  document.getElementById("welcomeBlock").hidden = !isIdle;
  document.getElementById("contentCol").classList.toggle("centered-idle", isIdle);
}

function startNewTask() {
  if (isStreaming) return;
  activeSessionId = null;
  localStorage.removeItem("wp_active_session");
  document.getElementById("conversation").innerHTML = "";
  document.getElementById("headTitle").textContent = "新任务";
  setIdleState(true);
  renderHistory();
}

/* ---------- 初始化与工作区加载 ---------- */
async function bootstrap() {
  const r = await apiFetch("/api/bootstrap");
  const d = await r.json();
  workspaces = d.workspaces || [];
  providers = d.providers || [];
  vendorPresets = d.vendor_presets || {};
  allSessions = d.recent_sessions || [];
  securityCfg = d.security || securityCfg;
  rolesMeta = d.roles || {};

  renderModelAndSecurityBadges();

  const sel = document.getElementById("wsSelect");
  if (!activeWsId || !workspaces.some(w => w.workspace_id === activeWsId)) {
    activeWsId = workspaces[0].workspace_id;
  }
  localStorage.setItem("wp_active_ws", activeWsId);
  sel.innerHTML = workspaces.map(w => {
    const p = w.mode === "linked" ? "[挂载] " : "";
    return `<option value="${esc(w.workspace_id)}" ${w.workspace_id === activeWsId ? "selected" : ""}>${esc(p + w.name)}</option>`;
  }).join("");

  setMode(currentMode);
  await loadWorkspaceDetail();

  if (activeSessionId && allSessions.some(s => s.session_id === activeSessionId)) {
    await openSession(activeSessionId);
  } else {
    activeSessionId = null;
    localStorage.removeItem("wp_active_session");
    setIdleState(true);
  }
}

function renderModelAndSecurityBadges() {
  const act = providers.find(p => p.is_active) || providers[0];
  document.getElementById("sbModelLabel").textContent = act ? act.model : "配置模型";

  const roleLabel = (rolesMeta[currentRole] && rolesMeta[currentRole].label) || currentRole;
  const airgap = Boolean(securityCfg.airgap_mode);

  const sbBadge = document.getElementById("sbSecBadge");
  sbBadge.textContent = airgap ? "内网隔离" : roleLabel;
  sbBadge.className = airgap ? "badge-airgap" : "meta";

  const headSec = document.getElementById("headSecBtn");
  headSec.textContent = `${roleLabel} · ${airgap ? "内网隔离" : "标准模式"}`;
  headSec.classList.toggle("airgap", airgap);

  const si = document.getElementById("scholarInline");
  if (si) si.hidden = true;
}

async function loadWorkspaceDetail() {
  if (!activeWsId) return;
  const r = await apiFetch(`/api/workspaces/${encodeURIComponent(activeWsId)}/detail`);
  if (!r.ok) return;
  wsDetail = await r.json();
  const ws = wsDetail.workspace;
  const files = wsDetail.files || [];
  const arts = wsDetail.artifacts || [];
  const isLinked = ws.mode === "linked";

  const sr = await apiFetch("/api/sessions");
  if (sr.ok) allSessions = (await sr.json()).sessions || [];

  document.getElementById("btnAddFolder").hidden = isLinked;
  document.getElementById("btnAddFiles").hidden = isLinked;

  const bar = document.getElementById("composerFilesBar");
  bar.hidden = files.length === 0 && !isLinked;
  document.getElementById("composerFilesText").textContent = files.length
    ? `${ws.name} · 已就绪 ${files.length} 份材料${arts.length ? ` / ${arts.length} 份产物` : ""}`
    : `${ws.name} · 暂无文件`;
  document.getElementById("composerRoTag").hidden = !isLinked;

  document.getElementById("sbFileCount").textContent = `${files.length + arts.length} 份`;
  document.getElementById("headFilesBtn").textContent = `${files.length} 份材料${arts.length ? ` · ${arts.length} 产物` : ""}`;

  renderHistory();
  renderDrawer();
}

async function switchWorkspace(wid) {
  if (isStreaming) return;
  activeWsId = wid;
  localStorage.setItem("wp_active_ws", wid);
  startNewTask();
  await loadWorkspaceDetail();
}

function renderHistory() {
  const el = document.getElementById("historyList");
  const list = allSessions.filter(s => !activeWsId || s.workspace_id === activeWsId);
  if (!list.length) {
    el.innerHTML = `<div style="padding:12px 8px;font-size:12.5px;color:var(--muted);">当前项目暂无任务记录</div>`;
    return;
  }
  const trashSvg = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg>`;
  el.innerHTML = list.map(s => `
    <div class="hist-item ${s.session_id === activeSessionId ? "active" : ""}" onclick="openSession('${esc(s.session_id)}')">
      <span class="hist-title" title="${esc(s.title)}">${esc(s.title)}</span>
      <button type="button" class="hist-del" title="删除此条对话记录（不删原文件）" aria-label="删除对话记录" onclick="deleteSession(event, '${esc(s.session_id)}')">${trashSvg}</button>
    </div>`).join("");
}

/* ---------- 渲染产物条、图表与轨迹 ---------- */
function renderArtBar(arts) {
  if (!arts || !arts.length) return "";
  const docx = arts.filter(a => a.kind === "docx");
  const tables = arts.filter(a => a.kind === "table");
  const tex = arts.filter(a => a.kind === "latex");
  let html = `<div class="art-bar">`;
  for (const d of docx) {
    html += `<a class="art-primary" href="${esc(d.download_url)}" download="${esc(d.name)}">下载批注版 Word · ${esc(d.name)}</a>`;
  }
  for (const t of tables) {
    html += `<a class="art-btn" href="${esc(t.download_url)}" download="${esc(t.name)}">下载表格 · ${esc(t.name)} (${t.size_kb}K)</a>`;
  }
  for (const l of tex) {
    html += `<button type="button" class="art-btn" onclick="previewArtifact('${esc(l.name)}')">预览 / 复制 · ${esc(l.name)}</button>`;
  }
  html += `<button type="button" class="art-btn" onclick="openDrawer()">全部产物 (${arts.length})</button></div>`;
  return html;
}

function renderCharts(arts) {
  const imgs = (arts || []).filter(a => a.is_image);
  if (!imgs.length) return "";
  return imgs.map(im => `
    <div class="chart-wrap">
      <img src="${esc(im.url)}?t=${Date.now()}" alt="${esc(im.name)}" />
      <div class="chart-cap">
        <span>${esc(im.name)}</span>
        <a href="${esc(im.download_url)}" download="${esc(im.name)}">下载原图</a>
      </div>
    </div>`).join("");
}

function renderTraceBody(plan, steps, skills) {
  let html = "";
  if (skills && skills.length) {
    html += `<div style="margin-bottom:6px;display:flex;gap:6px;flex-wrap:wrap;">` +
      skills.map(s => `<span class="step-tag">技能 · ${esc(s)}</span>`).join("") + `</div>`;
  }
  if (plan && plan.length) {
    html += `<div style="margin-bottom:8px;">` +
      plan.map(p => `<div class="plan-line"><span class="plan-dot ${esc(p.status)}"></span><span>${esc(p.step)}</span></div>`).join("") + `</div>`;
  }
  for (const st of (steps || [])) {
    let tag = `<span class="step-tag">工具</span>`;
    if (st.tool === "run_python") tag = `<span class="step-tag">CodeAct</span>`;
    else if (st.tool === "annotate_docx_report") tag = `<span class="step-tag">Word 批注</span>`;
    else if (st.tool === "delegate_subagent") tag = `<span class="step-tag sub">Subagent</span>`;
    else if (st.via_mcp) tag = `<span class="step-tag">MCP · ${esc(st.mcp_server || "workspace")}</span>`;
    if (st.ok === false) tag += `<span class="step-tag err">异常</span>`;

    const desc = st.purpose ? ` ${st.purpose}` : (st.args && st.args.query ? ` (${st.args.query})` : (st.args && st.args.file_path ? ` (${st.args.file_path})` : ""));
    html += `<div class="step-row"><div class="step-meta">${tag}<span>${esc(st.tool)}${esc(desc)}</span><span class="step-ms">${st.ms || 0} ms</span></div>`;
    if (st.sub_trace && st.sub_trace.length) html += `<pre class="out-pre">${esc(st.sub_trace.join("\n"))}</pre>`;
    if (st.code) html += `<pre class="code-pre">${esc(st.code)}</pre>`;
    if (st.stdout || st.stderr) html += `<pre class="out-pre">${esc((st.stdout || "") + (st.stderr ? "\n[STDERR]\n" + st.stderr : ""))}</pre>`;
    else if (st.preview && st.tool !== "update_plan") html += `<pre class="out-pre">${esc(st.preview)}</pre>`;
    html += `</div>`;
  }
  return html;
}

function traceText(n, skills, ms, tok) {
  const arr = [`已完成`, `${n} 次调用`];
  if (skills && skills.length) arr.push(skills.join(", "));
  if (ms) arr.push(`${(ms / 1000).toFixed(1)}s`);
  if (tok) arr.push(`${Number(tok).toLocaleString()} tokens`);
  return arr.join(" · ");
}

async function openSession(sid) {
  if (isStreaming) return;
  const r = await apiFetch(`/api/sessions/${encodeURIComponent(sid)}`);
  if (!r.ok) return;
  const d = await r.json();
  const sess = d.session;
  const msgs = d.messages || [];

  activeSessionId = sid;
  localStorage.setItem("wp_active_session", sid);
  document.getElementById("headTitle").textContent = sess.title || "任务对话";
  if (sess.mode && MODE_CONFIG[sess.mode]) setMode(sess.mode);

  if (sess.workspace_id && sess.workspace_id !== activeWsId) {
    activeWsId = sess.workspace_id;
    localStorage.setItem("wp_active_ws", activeWsId);
    document.getElementById("wsSelect").value = activeWsId;
    await loadWorkspaceDetail();
  }

  const conv = document.getElementById("conversation");
  conv.innerHTML = "";
  setIdleState(msgs.length === 0);

  for (const m of msgs) {
    if (m.role === "user") {
      const u = document.createElement("div");
      u.className = "turn-user";
      u.innerHTML = `<div class="bubble">${esc(m.content)}</div>`;
      conv.appendChild(u);
    } else {
      const hasSteps = (m.steps && m.steps.length > 0) || (m.plan && m.plan.length > 0);
      const tHtml = hasSteps ? `
        <div class="trace-inline">
          <button type="button" class="trace-trigger" onclick="this.parentElement.classList.toggle('open')">
            <span>${esc(traceText(m.steps.length, m.skills, m.elapsed_ms, m.tokens))}</span>
            <span style="color:var(--green);font-weight:600;">展开过程</span>
          </button>
          <div class="trace-body">${renderTraceBody(m.plan, m.steps, m.skills)}</div>
        </div>` : "";
      const b = document.createElement("div");
      b.className = "turn-bot";
      b.innerHTML = `${tHtml}${renderArtBar(m.artifacts)}${renderCharts(m.artifacts)}<div class="md">${renderMd(m.content)}</div>`;
      conv.appendChild(b);
    }
  }
  const sc = document.getElementById("scrollArea");
  sc.scrollTop = sc.scrollHeight;
  renderHistory();
}

async function deleteSession(ev, sid) {
  ev.stopPropagation();
  if (!confirm("确定删除这条历史任务记录吗？（仅清除聊天记录，不会删除工作区原文件或已生成产物）")) return;
  const r = await apiFetch(`/api/sessions/${encodeURIComponent(sid)}`, { method: "DELETE" });
  if (!r.ok) { const e = await r.json().catch(() => ({})); toast(e.detail || "无权删除"); return; }
  if (sid === activeSessionId) startNewTask();
  await loadWorkspaceDetail();
  toast("已删除该条历史对话记录");
}

/* ---------- 流式执行与 HITL 人工审批交互 ---------- */
function autoGrow(el) {
  el.style.height = "auto";
  const next = Math.min(el.scrollHeight, 150);
  el.style.height = next + "px";
  el.style.overflowY = el.scrollHeight > 150 ? "auto" : "hidden";
}

function handleKey(ev) {
  if (ev.key === "Enter" && !ev.shiftKey) {
    ev.preventDefault();
    sendTask();
  }
}

async function resolveHitl(approvalId, approved, stripEl) {
  const noteInput = stripEl.querySelector("input");
  const note = noteInput ? noteInput.value.trim() : "";
  stripEl.querySelectorAll("button").forEach(b => b.disabled = true);

  const r = await apiFetch(`/api/approvals/${encodeURIComponent(approvalId)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approved, note }),
  });
  if (!r.ok) {
    const err = await r.json().catch(() => ({}));
    toast(err.detail || "审批提交失败（请检查当前角色权限）");
    stripEl.querySelectorAll("button").forEach(b => b.disabled = false);
    return;
  }
  const ctrl = stripEl.querySelector(".hitl-controls");
  ctrl.innerHTML = `<span class="hitl-resolved ${approved ? "" : "rejected"}">${approved ? "已放行继续执行" : "已拒绝拦截"}${note ? "（备注：" + esc(note) + "）" : ""}</span>`;
}

async function sendTask() {
  const inp = document.getElementById("msgInput");
  const q = inp.value.trim();
  if (!q || isStreaming || !activeWsId) return;

  isStreaming = true;
  document.getElementById("sendBtn").disabled = true;
  inp.value = "";
  autoGrow(inp);
  setIdleState(false);

  const conv = document.getElementById("conversation");
  const sc = document.getElementById("scrollArea");

  const uDiv = document.createElement("div");
  uDiv.className = "turn-user";
  uDiv.innerHTML = `<div class="bubble">${esc(q)}</div>`;
  conv.appendChild(uDiv);

  const bDiv = document.createElement("div");
  bDiv.className = "turn-bot";
  bDiv.innerHTML = `
    <div class="trace-inline open">
      <button type="button" class="trace-trigger running" onclick="this.parentElement.classList.toggle('open')">
        <span class="spinner"></span>
        <span class="tr-status">正在进行安全校验并调度多智能体...</span>
      </button>
      <div class="trace-body"></div>
    </div>
    <div class="hitl-slot"></div>
    <div class="art-slot"></div>
    <div class="chart-slot"></div>
    <div class="md ans-slot"></div>`;
  conv.appendChild(bDiv);
  sc.scrollTop = sc.scrollHeight;

  const traceWrap = bDiv.querySelector(".trace-inline");
  const traceBtn = bDiv.querySelector(".trace-trigger");
  const trStatus = bDiv.querySelector(".tr-status");
  const traceBody = bDiv.querySelector(".trace-body");
  const hitlSlot = bDiv.querySelector(".hitl-slot");
  const artSlot = bDiv.querySelector(".art-slot");
  const chartSlot = bDiv.querySelector(".chart-slot");
  const ansSlot = bDiv.querySelector(".ans-slot");

  let livePlan = [], liveSteps = [], liveSkills = [], liveArts = [], ansBuf = "";
  const enableScholar = false;

  try {
    const resp = await apiFetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        workspace_id: activeWsId,
        message: q,
        session_id: activeSessionId,
        mode: currentMode,
        enable_scholar: enableScholar,
      }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }

    const reader = resp.body.getReader();
    const dec = new TextDecoder("utf-8");
    let buf = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop() || "";

      for (const part of parts) {
        if (!part.startsWith("data:")) continue;
        const ev = JSON.parse(part.slice(5).trim());

        if (ev.type === "session_bound") {
          activeSessionId = ev.session_id;
          localStorage.setItem("wp_active_session", activeSessionId);
          document.getElementById("headTitle").textContent = ev.title || "任务对话";
        } else if (ev.type === "hitl_required") {
          trStatus.textContent = "触发安全审批断点，等待人工确认...";
          const strip = document.createElement("div");
          strip.className = "hitl-strip";
          strip.innerHTML = `
            <div class="hitl-title">人工审批暂停（HITL · ${esc(ev.action)}）</div>
            <div class="hitl-reason">${esc(ev.reason)}</div>
            <div class="hitl-controls">
              <input type="text" placeholder="可选：填写审批意见或修改要求..." />
              <button type="button" class="btn-primary">放行继续</button>
              <button type="button" class="btn-danger">拒绝拦截</button>
            </div>`;
          const btns = strip.querySelectorAll("button");
          btns[0].onclick = () => resolveHitl(ev.approval_id, true, strip);
          btns[1].onclick = () => resolveHitl(ev.approval_id, false, strip);
          hitlSlot.appendChild(strip);
          sc.scrollTop = sc.scrollHeight;
        } else if (ev.type === "hitl_resolved") {
          trStatus.textContent = ev.approved ? "人工审批已放行，继续执行..." : "人工审批已拒绝，安全中止。";
        } else if (ev.type === "mcp_ready") {
          trStatus.textContent = `MCP 已连接（${(ev.servers || []).join(" + ")} · ${ev.tool_count || 0} 工具），正在规划...`;
        } else if (ev.type === "plan_update") {
          livePlan = ev.plan || [];
          trStatus.textContent = `已制定 ${livePlan.length} 步计划，推进中...`;
          traceBody.innerHTML = renderTraceBody(livePlan, liveSteps, liveSkills);
        } else if (ev.type === "skill_loaded") {
          if (!liveSkills.includes(ev.skill)) liveSkills.push(ev.skill);
          trStatus.textContent = `已加载技能：${ev.skill}`;
          traceBody.innerHTML = renderTraceBody(livePlan, liveSteps, liveSkills);
        } else if (ev.type === "tool_start") {
          const map = {
            ingest_workspace: "正在全量解析项目文档、代码并精确预复算原始数据...",
            structured_audit: "正在交叉审计协议、代码、仿真数据与验收初稿...",
            render_chart: "正在渲染高清红线/消融对比图 PNG...",
            export_audit_excel: "正在生成精排整改清单 Excel...",
            render_latex_table: "正在生成 booktabs 规范 LaTeX 三线表...",
            run_python: `沙箱运行 Python：${(ev.args && ev.args.purpose) || "数据复算"}`,
            annotate_docx_report: "正在生成 Word 原位批注修订版...",
            delegate_subagent: "Subagent 隔离调研中...",
            search_arxiv_papers: "检索 arXiv 文献中...",
          };
          trStatus.textContent = map[ev.tool] || `调用工具：${ev.tool}...`;
        } else if (ev.type === "tool_end") {
          liveSteps.push(ev.record);
          traceBody.innerHTML = renderTraceBody(livePlan, liveSteps, liveSkills);
          sc.scrollTop = sc.scrollHeight;
        } else if (ev.type === "verify_rejected") {
          trStatus.textContent = `防幻觉校验拦截（第 ${ev.attempt || 1} 次），正在自动修正重算...`;
        } else if (ev.type === "artifact_created") {
          if (!liveArts.some(a => a.name === ev.artifact.name)) liveArts.push(ev.artifact);
          artSlot.innerHTML = renderArtBar(liveArts);
          chartSlot.innerHTML = renderCharts(liveArts);
          sc.scrollTop = sc.scrollHeight;
        } else if (ev.type === "token") {
          ansBuf += ev.content;
          ansSlot.innerHTML = renderMd(ansBuf);
          sc.scrollTop = sc.scrollHeight;
        } else if (ev.type === "done") {
          const sp = traceBtn.querySelector(".spinner");
          if (sp) sp.remove();
          if (liveSteps.length === 0 && livePlan.length === 0) {
            traceWrap.hidden = true;
          } else {
            traceBtn.className = "trace-trigger";
            trStatus.textContent = traceText(liveSteps.length, liveSkills, ev.elapsed_ms, ev.tokens) + "  · 展开过程";
            traceWrap.classList.remove("open");
          }
          await loadWorkspaceDetail();
        } else if (ev.type === "error") {
          const sp = traceBtn.querySelector(".spinner");
          if (sp) sp.remove();
          traceBtn.className = "trace-trigger error";
          trStatus.textContent = ev.message;
        }
      }
    }
  } catch (e) {
    const sp = traceBtn.querySelector(".spinner");
    if (sp) sp.remove();
    traceBtn.className = "trace-trigger error";
    trStatus.textContent = e.message;
  } finally {
    isStreaming = false;
    document.getElementById("sendBtn").disabled = false;
  }
}

/* ---------- 拖拽与上传 ---------- */
async function uploadFiles(fileList) {
  if (!fileList || !fileList.length || !activeWsId) return;
  if (wsDetail && wsDetail.workspace.mode === "linked") {
    toast("当前为只读挂载目录，请点左侧 + 新建上传工作区");
    return;
  }
  const items = [];
  for (const f of fileList) {
    const rel = f.webkitRelativePath || f.name;
    const b64 = await new Promise((resolve, reject) => {
      const rd = new FileReader();
      rd.onload = () => resolve(String(rd.result).split(",")[1] || "");
      rd.onerror = reject;
      rd.readAsDataURL(f);
    });
    items.push({ path: rel, content_base64: b64 });
  }
  const r = await apiFetch(`/api/workspaces/${encodeURIComponent(activeWsId)}/upload`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ files: items }),
  });
  if (!r.ok) {
    const err = await r.json().catch(() => ({}));
    toast(err.detail || "上传被拒绝");
    return;
  }
  const d = await r.json();
  toast(`已导入 ${d.saved.length} 份材料`);
  await loadWorkspaceDetail();
}

function handleUpload(ev) {
  uploadFiles(ev.target.files);
  ev.target.value = "";
}

const canvas = document.getElementById("mainCanvas");
canvas.addEventListener("dragover", e => { e.preventDefault(); canvas.classList.add("dragover"); });
canvas.addEventListener("dragleave", e => { if (e.target === canvas) canvas.classList.remove("dragover"); });
canvas.addEventListener("drop", e => {
  e.preventDefault(); canvas.classList.remove("dragover");
  if (e.dataTransfer.files && e.dataTransfer.files.length) uploadFiles(e.dataTransfer.files);
});

/* ---------- 右侧抽屉 ---------- */
function openDrawer() { renderDrawer(); document.getElementById("drawerBg").classList.add("open"); }
function closeDrawer() { document.getElementById("drawerBg").classList.remove("open"); }

function renderDrawer() {
  if (!wsDetail) return;
  const arts = wsDetail.artifacts || [];
  const files = wsDetail.files || [];
  const mems = wsDetail.memories || [];
  const isLinked = wsDetail.workspace.mode === "linked";

  document.getElementById("drawerArts").innerHTML = arts.length
    ? arts.map(a => {
      const canPrev = [".tex", ".bib", ".csv", ".md", ".txt"].some(ext => a.name.toLowerCase().endsWith(ext));
      return `<div class="d-row">
        <div class="d-name" title="${esc(a.name)}">${esc(a.name)}<div class="d-sub">${esc(a.kind.toUpperCase())} · ${a.size_kb} KB</div></div>
        ${canPrev ? `<button class="btn-outline" style="padding:3px 9px;font-size:12px;" onclick="previewArtifact('${esc(a.name)}')">预览</button>` : ""}
        <a class="btn-outline" style="padding:3px 9px;font-size:12px;" href="${esc(a.download_url)}" download="${esc(a.name)}">下载</a>
      </div>`;
    }).join("")
    : `<div style="font-size:12.5px;color:var(--muted);padding:4px 0;">暂无生成产物</div>`;

  document.getElementById("drawerFiles").innerHTML = files.length
    ? files.map(f => `<div class="d-row">
        <div class="d-name" title="${esc(f.path)}">${esc(f.path)}<div class="d-sub">${esc(f.category)} · ${f.size_kb} KB</div></div>
        ${!isLinked ? `<button class="btn-danger" style="padding:2px 8px;font-size:11.5px;" onclick="removeFile('${esc(f.path)}')">移除</button>` : ""}
      </div>`).join("")
    : `<div style="font-size:12.5px;color:var(--muted);padding:4px 0;">暂无输入文件</div>`;

  document.getElementById("drawerMemories").innerHTML = mems.length
    ? mems.map(m => `<div class="d-row">
        <div class="d-name" style="white-space:normal;">${esc(m.content)}<div class="d-sub">${esc(m.category)}${m.source ? " · " + esc(m.source) : ""}</div></div>
        <button class="btn-danger" style="padding:2px 8px;font-size:11.5px;" onclick="removeMemory(${m.id})">删</button>
      </div>`).join("")
    : `<div style="font-size:12.5px;color:var(--muted);padding:4px 0;">暂无长期记忆</div>`;
}

async function previewArtifact(name) {
  openDrawer();
  const r = await apiFetch(`/api/workspaces/${encodeURIComponent(activeWsId)}/artifacts/${encodeURIComponent(name)}/text`);
  if (!r.ok) { toast("无法预览此文件"); return; }
  const d = await r.json();
  previewCodeText = d.content || "";
  document.getElementById("previewName").textContent = d.name;
  document.getElementById("previewContent").textContent = previewCodeText;
  document.getElementById("previewBox").hidden = false;
}

async function copyPreview() {
  try { await navigator.clipboard.writeText(previewCodeText); toast("已复制到剪贴板"); }
  catch { toast("复制失败"); }
}

async function removeFile(path) {
  const r = await apiFetch(`/api/workspaces/${encodeURIComponent(activeWsId)}/files?path=${encodeURIComponent(path)}`, { method: "DELETE" });
  if (!r.ok) { const e = await r.json().catch(() => ({})); toast(e.detail || "操作被拒绝"); return; }
  await loadWorkspaceDetail();
}

async function removeMemory(id) {
  await apiFetch(`/api/memories/${id}`, { method: "DELETE" });
  await loadWorkspaceDetail();
}

/* ---------- 弹窗：安全治理 / 审计 / 评测 ---------- */
function openModal(id) { document.getElementById(id).classList.add("open"); }
function closeModal(id) { document.getElementById(id).classList.remove("open"); }

async function openGovernanceModal(tab) {
  openModal("govModal");
  await refreshGovernanceData();
  switchGovTab(tab || "security");
}

function switchGovTab(tab) {
  ["security", "audit", "eval"].forEach(t => {
    document.getElementById(`gtab-${t}`).classList.toggle("active", t === tab);
    document.getElementById(`gpane-${t}`).hidden = t !== tab;
  });
}

async function refreshGovernanceData() {
  const [sr, or] = await Promise.all([apiFetch("/api/security"), apiFetch("/api/observability")]);
  const sd = await sr.json();
  const od = await or.json();
  securityCfg = sd.settings || securityCfg;
  rolesMeta = sd.roles || rolesMeta;

  const rsel = document.getElementById("roleSelect");
  rsel.innerHTML = Object.entries(rolesMeta).map(([k, v]) => `<option value="${esc(k)}" ${k === currentRole ? "selected" : ""}>${esc(v.label)} (${esc(k)})</option>`).join("");
  document.getElementById("roleDesc").textContent = (rolesMeta[currentRole] && rolesMeta[currentRole].description) || "";

  document.getElementById("chkAirgap").checked = Boolean(securityCfg.airgap_mode);
  document.getElementById("chkHitlSens").checked = Boolean(securityCfg.hitl_on_sensitive);
  document.getElementById("chkHitlAnn").checked = Boolean(securityCfg.hitl_on_annotate);
  document.getElementById("sensKeywords").value = (securityCfg.sensitive_keywords || []).join(", ");
  renderModelAndSecurityBadges();

  // 审计日志表
  const logs = sd.audit_logs || [];
  document.getElementById("auditTableWrap").innerHTML = logs.length
    ? `<div class="md-tbl-wrap"><table><thead><tr><th>时间</th><th>角色</th><th>动作</th><th>结果</th><th>详情</th></tr></thead><tbody>` +
      logs.slice(0, 30).map(l => {
        const cls = l.outcome === "deny" ? "pill-deny" : (l.outcome === "pending_hitl" ? "pill-warn" : "pill-ok");
        return `<tr><td>${esc((l.created_at || "").slice(5, 19))}</td><td>${esc(l.actor_role)}</td><td><code>${esc(l.action)}</code></td><td><span class="${cls}">${esc(l.outcome)}</span></td><td title="${esc(l.detail)}">${esc((l.detail || l.target || "").slice(0, 56))}</td></tr>`;
      }).join("") + `</tbody></table></div>`
    : `<p style="font-size:13px;color:var(--muted);">暂无审计记录。</p>`;

  // 评测与压测观测
  const traces = od.traces || [];
  const ab = od.ablation;
  const st = od.stress_test;
  const totalTok = traces.reduce((a, b) => a + (b.tokens || 0), 0);
  const avgSec = traces.length ? (traces.reduce((a, b) => a + (b.elapsed_ms || 0), 0) / traces.length / 1000).toFixed(1) : "0.0";
  const codeRuns = traces.reduce((a, b) => a + (b.codeact_calls || 0), 0);

  let html = `<div class="stat-row">
    <div class="stat-box"><div class="v">${traces.length}</div><div class="l">执行 Trace</div></div>
    <div class="stat-box"><div class="v">${avgSec}s</div><div class="l">平均耗时</div></div>
    <div class="stat-box"><div class="v">${codeRuns}</div><div class="l">CodeAct 复算</div></div>
    <div class="stat-box"><div class="v">${totalTok.toLocaleString()}</div><div class="l">累计 Token</div></div>
  </div>`;

  if (ab && ab.variants) {
    html += `<div style="font-size:13px;font-weight:700;margin-bottom:8px;">三阶段真机消融评测对比（15 项客观真值检查）</div>
      <div class="md-tbl-wrap"><table><thead><tr><th>配置</th><th>通过率</th><th>交付产物</th><th>耗时</th><th>Token</th></tr></thead><tbody>` +
      ab.variants.map(v => `<tr><td><strong>${esc(v.label)}</strong></td><td>${v.passed}/${v.total} (${Number(v.rate_pct).toFixed(1)}%)</td><td>${esc(v.artifact_summary)}</td><td>${v.elapsed_s}s</td><td>${Number(v.tokens || 0).toLocaleString()}</td></tr>`).join("") +
      `</tbody></table></div>`;
  }

  if (st) {
    html += `<div style="font-size:13px;font-weight:700;margin:14px 0 8px;">真实企业大文档压测（${esc(st.dataset)}）</div>
      <div class="md-tbl-wrap"><table><thead><tr><th>文档规模</th><th>解析与索引</th><th>缓存热加载</th><th>批注无损校验</th><th>端到端耗时</th></tr></thead><tbody>
        <tr><td>${st.file_count} 份 (${st.total_mb} MB · ${st.total_chunks} 块)</td><td>${st.index_build_s}s</td><td>${st.cache_hit_ms} ms</td><td><span class="pill-ok">${st.annotated_docx_valid ? "OOXML 无损通过" : "未生成"}</span></td><td>${st.agent_elapsed_s}s</td></tr>
      </tbody></table></div>`;
  }

  document.getElementById("evalObsWrap").innerHTML = html;
}

function changeRole(role) {
  currentRole = role;
  localStorage.setItem("wp_role", role);
  document.getElementById("roleDesc").textContent = (rolesMeta[role] && rolesMeta[role].description) || "";
  renderModelAndSecurityBadges();
  toast(`已切换角色：${(rolesMeta[role] && rolesMeta[role].label) || role}`);
}

async function saveSecurityPolicy() {
  const kws = document.getElementById("sensKeywords").value.split(/[,，\n]/).map(x => x.trim()).filter(Boolean);
  const r = await apiFetch("/api/security", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      airgap_mode: document.getElementById("chkAirgap").checked,
      hitl_on_sensitive: document.getElementById("chkHitlSens").checked,
      hitl_on_annotate: document.getElementById("chkHitlAnn").checked,
      sensitive_keywords: kws,
    }),
  });
  if (!r.ok) {
    const err = await r.json().catch(() => ({}));
    toast(err.detail || "保存失败（权限不足）");
    await refreshGovernanceData();
    return;
  }
  const d = await r.json();
  securityCfg = d.settings;
  renderModelAndSecurityBadges();
  toast("安全策略已更新并记入审计日志");
  await refreshGovernanceData();
}

async function exportAuditCsv() {
  const r = await apiFetch("/api/audit/export");
  if (!r.ok) { const e = await r.json().catch(() => ({})); toast(e.detail || "无权导出"); return; }
  const blob = await r.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "workpilot_audit_logs.csv";
  a.click();
}

/* ---------- 弹窗：工作区 / 模型设置 ---------- */
function openWsModal() {
  document.getElementById("wsNewName").value = "";
  document.getElementById("wsLocalDir").value = "";
  openModal("wsModal");
}

async function createWorkspace() {
  const name = document.getElementById("wsNewName").value.trim() || "新建工作区";
  const local_dir = document.getElementById("wsLocalDir").value.trim() || null;
  const r = await apiFetch("/api/workspaces", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, local_dir }),
  });
  if (!r.ok) { const e = await r.json().catch(() => ({})); toast(e.detail || "创建失败"); return; }
  const d = await r.json();
  closeModal("wsModal");
  activeWsId = d.workspace.workspace_id;
  activeSessionId = null;
  localStorage.setItem("wp_active_ws", activeWsId);
  localStorage.removeItem("wp_active_session");
  await bootstrap();
  toast(local_dir ? "已只读挂载本机目录" : "工作区已创建");
}

function openProviderModal() {
  const vsel = document.getElementById("pVendor");
  vsel.innerHTML = Object.entries(vendorPresets).map(([k, v]) => `<option value="${esc(k)}">${esc(v.label)}</option>`).join("");
  resetProviderForm();
  renderProviders();
  openModal("providerModal");
}

function resetProviderForm() {
  editingProviderId = null;
  document.getElementById("pFormTitle").textContent = "添加云端或内网模型（兼容 Ollama / vLLM）";
  document.getElementById("pCancelEditBtn").hidden = true;
  document.getElementById("pSaveBtn").textContent = "保存并启用";
  document.getElementById("pKey").value = "";
  document.getElementById("pKey").placeholder = "sk-...（本地 Ollama 可留空）";
  document.getElementById("pTestMsg").textContent = "";
  const msel = document.getElementById("pModelSelect");
  if (msel) { msel.hidden = true; msel.innerHTML = ""; }
  applyPreset();
  renderProviders();
}

function applyPreset() {
  if (editingProviderId) return;
  const v = document.getElementById("pVendor").value;
  const p = vendorPresets[v] || {};
  document.getElementById("pUrl").value = p.base_url || "";
  document.getElementById("pModel").value = (p.models && p.models[0]) || "";
  document.getElementById("pName").value = p.label ? `${p.label} (${(p.models && p.models[0]) || "默认"})` : "";
  const msel = document.getElementById("pModelSelect");
  if (msel) { msel.hidden = true; msel.innerHTML = ""; }
}

function startEditProvider(pid) {
  const p = providers.find(x => x.id === pid);
  if (!p) return;
  editingProviderId = p.id;
  document.getElementById("pFormTitle").textContent = `正在编辑配置：${p.name}`;
  document.getElementById("pCancelEditBtn").hidden = false;
  document.getElementById("pSaveBtn").textContent = "保存修改";
  const vsel = document.getElementById("pVendor");
  vsel.value = vendorPresets[p.vendor] ? p.vendor : "custom";
  document.getElementById("pName").value = p.name || "";
  document.getElementById("pUrl").value = p.base_url || "";
  document.getElementById("pModel").value = p.model || "";
  document.getElementById("pKey").value = "";
  document.getElementById("pKey").placeholder = p.has_key
    ? `留空保留已存密钥（${p.api_key_masked}），填入则覆盖`
    : "无密钥（本地 Ollama / 无鉴权内网可留空）";
  document.getElementById("pTestMsg").textContent = "";
  const msel = document.getElementById("pModelSelect");
  if (msel) { msel.hidden = true; msel.innerHTML = ""; }
  renderProviders();
  // 本地/内网端点直接自动探测可用模型，云端按需点按钮拉取
  if (p.vendor === "ollama" || (p.base_url || "").includes("127.0.0.1") || (p.base_url || "").includes("localhost")) {
    discoverModels(true);
  }
}

function pickDiscoveredModel(val) {
  if (!val) return;
  document.getElementById("pModel").value = val;
}

async function discoverModels(silent = false) {
  const msg = document.getElementById("pTestMsg");
  const btn = document.getElementById("btnFetchModels");
  const msel = document.getElementById("pModelSelect");
  const baseUrl = document.getElementById("pUrl").value.trim();
  if (!baseUrl) {
    if (!silent) { msg.style.color = "var(--red)"; msg.textContent = "请先填写 API Base URL"; }
    return;
  }
  btn.disabled = true;
  btn.textContent = "拉取中...";
  if (!silent) { msg.style.color = "var(--green)"; msg.textContent = "正在从上游获取模型列表..."; }
  try {
    const r = await apiFetch("/api/providers/models", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        vendor: document.getElementById("pVendor").value,
        base_url: baseUrl,
        api_key: document.getElementById("pKey").value.trim(),
        provider_id: editingProviderId,
      }),
    });
    const d = await r.json();
    if (d.ok && Array.isArray(d.models) && d.models.length > 0) {
      const curModel = document.getElementById("pModel").value.trim();
      msel.innerHTML = `<option value="">-- 从上游拉取到 ${d.models.length} 个模型（点击选择）--</option>` +
        d.models.map(m => `<option value="${esc(m)}" ${m === curModel ? "selected" : ""}>${esc(m)}</option>`).join("");
      msel.hidden = false;
      if (!curModel) document.getElementById("pModel").value = d.models[0];
      msg.style.color = "var(--green)";
      msg.textContent = `已从上游获取到 ${d.models.length} 个真实可用模型（${d.latency_ms} ms），可直接下拉选择。`;
    } else {
      msel.hidden = true;
      if (!silent) {
        msg.style.color = "var(--red)";
        msg.textContent = `获取失败：${d.error || "上游未返回模型列表"}`;
      }
    }
  } catch (e) {
    msel.hidden = true;
    if (!silent) { msg.style.color = "var(--red)"; msg.textContent = `请求异常：${e.message}`; }
  } finally {
    btn.disabled = false;
    btn.textContent = "获取上游模型";
  }
}

function renderProviders() {
  const el = document.getElementById("providerList");
  el.innerHTML = providers.map(p => `
    <div class="prov-row ${p.is_active ? "active" : ""} ${editingProviderId === p.id ? "editing" : ""}">
      <div style="min-width:0;">
        <div style="font-size:13.5px;font-weight:650;">${p.is_active ? "[当前] " : ""}${esc(p.name)}</div>
        <div style="font-size:12px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;">${esc(p.model)} · ${esc(p.base_url)} · Key: ${esc(p.api_key_masked || "无")}</div>
      </div>
      <div style="display:flex;gap:6px;flex-shrink:0;">
        ${!p.is_active ? `<button class="btn-primary" style="padding:4px 10px;font-size:12px;" onclick="activateProvider('${esc(p.id)}')">启用</button>` : ""}
        <button class="btn-outline" style="padding:4px 9px;font-size:12px;" onclick="startEditProvider('${esc(p.id)}')">编辑</button>
        <button class="btn-danger" style="padding:4px 9px;font-size:12px;" onclick="deleteProvider('${esc(p.id)}')">删</button>
      </div>
    </div>`).join("");
}

async function activateProvider(pid) {
  const r = await apiFetch(`/api/providers/${encodeURIComponent(pid)}/activate`, { method: "POST" });
  if (!r.ok) { const e = await r.json().catch(() => ({})); toast(e.detail || "无权切换"); return; }
  providers = (await r.json()).providers || [];
  renderModelAndSecurityBadges(); renderProviders();
}

async function deleteProvider(pid) {
  const r = await apiFetch(`/api/providers/${encodeURIComponent(pid)}`, { method: "DELETE" });
  if (!r.ok) { const e = await r.json().catch(() => ({})); toast(e.detail || "无权删除"); return; }
  if (editingProviderId === pid) resetProviderForm();
  providers = (await r.json()).providers || [];
  renderModelAndSecurityBadges(); renderProviders();
}

async function testProvider() {
  const msg = document.getElementById("pTestMsg");
  msg.style.color = "var(--green)";
  msg.textContent = "测试中...";
  const r = await apiFetch("/api/providers/test", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      vendor: document.getElementById("pVendor").value,
      base_url: document.getElementById("pUrl").value.trim(),
      model: document.getElementById("pModel").value.trim(),
      api_key: document.getElementById("pKey").value.trim(),
      provider_id: editingProviderId,
    }),
  });
  const d = await r.json();
  msg.style.color = d.ok ? "var(--green)" : "var(--red)";
  msg.textContent = d.ok ? `连通成功 (${d.latency_ms} ms)` : `失败：${d.error}`;
}

async function saveProvider() {
  const isEditing = Boolean(editingProviderId);
  const existing = isEditing ? providers.find(x => x.id === editingProviderId) : null;
  const r = await apiFetch("/api/providers", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      id: editingProviderId,
      vendor: document.getElementById("pVendor").value,
      name: document.getElementById("pName").value.trim() || document.getElementById("pModel").value.trim(),
      base_url: document.getElementById("pUrl").value.trim(),
      model: document.getElementById("pModel").value.trim(),
      api_key: document.getElementById("pKey").value.trim(),
      activate: isEditing ? Boolean(existing && existing.is_active) : true,
    }),
  });
  if (!r.ok) { const e = await r.json().catch(() => ({})); toast(e.detail || "保存失败"); return; }
  providers = (await r.json()).providers || [];
  resetProviderForm();
  renderModelAndSecurityBadges(); renderProviders();
  toast(isEditing ? "模型配置已更新" : "模型配置已保存并切换");
}

bootstrap();
