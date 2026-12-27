const state = {
  tab: "live",
  win: "all",
  attrMode: "tokens",
  dailyMode: "tokens",
  excludeSub: false,
  paused: false,
  selectedCid: "",
  followLatest: true,
  metrics: null,
  conv: null,
  logs: [],
  sortKey: "steps",
  sortDir: -1,
  es: null,
  fetchSeq: 0,
  handoffCid: "",
  handoffData: null,
  weightsData: null,
};

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function fmtTok(n) {
  n = Number(n || 0);
  if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(Math.round(n));
}

function fmtDur(sec) {
  sec = Math.max(0, Math.floor(Number(sec || 0)));
  if (sec < 60) return sec + "s";
  if (sec < 3600) return Math.floor(sec / 60) + "m " + (sec % 60) + "s";
  if (sec < 86400) return Math.floor(sec / 3600) + "h " + Math.floor((sec % 3600) / 60) + "m";
  return Math.floor(sec / 86400) + "d " + Math.floor((sec % 86400) / 3600) + "h";
}

function fmtPct(v) { return v == null ? "—" : Number(v).toFixed(1) + "%"; }

function hitColor(v) {
  if (v == null) return "var(--muted)";
  if (v >= 85) return "var(--good)";
  if (v >= 60) return "var(--warn)";
  return "var(--bad)";
}

function badgeClass(b) {
  if (!b) return "b-LEGACY";
  return "b-" + b.replace(/[^a-zA-Z0-9-]/g, "-").replace(/-+/g, "-").replace(/-5m/, "");
}

function shortTs(ts) {
  if (!ts) return "";
  if (ts.endsWith("Z") || ts.includes("T")) {
    const d = new Date(ts);
    if (!isNaN(d.getTime())) {
      const p = (n) => String(n).padStart(2, "0");
      return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    }
  }
  return ts.slice(5, 19);
}

function showToast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove("show"), 1800);
}

function fmtUnits(v, ul) {
  const n = Number(v || 0);
  const unit = ul || (state.metrics && state.metrics.quota && state.metrics.quota.unit_label) || "$";
  if (unit === "$") {
    if (n >= 100) return "$" + n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (n >= 1) return "$" + n.toFixed(2);
    if (n >= 0.01) return "$" + n.toFixed(3);
    return "$" + n.toFixed(4);
  }
  if (n >= 1000) return n.toFixed(0) + " " + unit;
  if (n >= 100) return n.toFixed(1) + " " + unit;
  if (n >= 1) return n.toFixed(2) + " " + unit;
  return n.toFixed(3) + " " + unit;
}

function fmtRate(r, ul) {
  const unit = ul || (state.metrics && state.metrics.quota && state.metrics.quota.unit_label) || "$";
  return unit === "$" ? `$${r.in}/$${r.cac}/$${r.out}` : `${r.in}×/${r.cac}×/${r.out}×`;
}

function warmthForIdle(idleS, bands) {
  const list = Array.isArray(bands) && bands.length ? bands : [];
  for (const b of list) {
    if (b.max_s == null || idleS <= b.max_s) return b;
  }
  return list[list.length - 1] || { label: "Unknown", pct: 0, zone: "warn" };
}

async function openWeightsModal() {
  $("weightsModal").classList.add("open");
  try {
    const res = await fetch("/api/weights");
    if (!res.ok) throw new Error("fetch failed");
    state.weightsData = await res.json();
    renderWeightsModal(state.weightsData);
  } catch {
    showToast("Failed to load weights");
  }
}

function renderWeightsModal(data) {
  const w = data.weights;
  $("wUnitLabel").value = w.unit_label || "QU";
  $("wBudget5h").value = w.budgets && w.budgets.h5 != null ? w.budgets.h5 : "";
  $("wBudget7d").value = w.budgets && w.budgets.d7 != null ? w.budgets.d7 : "";
  if (data.note) $("wNoteText").textContent = data.note;

  $("wPresets").innerHTML = Object.entries(data.presets || {}).map(([k, p]) =>
    `<button class="btn-sm ${w.preset === k ? "active" : ""}" data-preset="${esc(k)}" title="${esc(p.description)}">${esc(p.label)}</button>`
  ).join("");
  $("wPresets").querySelectorAll("[data-preset]").forEach((btn) => {
    btn.onclick = () => {
      const p = data.presets[btn.dataset.preset];
      if (!p) return;
      state.weightsData.weights.preset = btn.dataset.preset;
      state.weightsData.weights.families = structuredClone(p.families);
      state.weightsData.weights.unit_label = p.unit_label || "QU";
      renderWeightsModal(state.weightsData);
    };
  });

  const famOrder = ["hydrogen", "helium", "flash", "neon", "carbon", "unknown"];
  $("wTableBody").innerHTML = famOrder.map((fam) => {
    const r = (w.families && w.families[fam]) || { in: 1, cac: 0.1, out: 4 };
    return `<tr data-fam="${esc(fam)}">
      <td><b>${esc(fam)}</b></td>
      <td class="num"><input type="number" step="0.05" min="0" data-f="in" value="${r.in}" style="width:76px;text-align:right;" /></td>
      <td class="num"><input type="number" step="0.01" min="0" data-f="cac" value="${r.cac}" style="width:76px;text-align:right;" /></td>
      <td class="num"><input type="number" step="0.1" min="0" data-f="out" value="${r.out}" style="width:76px;text-align:right;" /></td>
    </tr>`;
  }).join("");

  // Editing any rate switches preset to custom so saved state stays honest
  $("wTableBody").querySelectorAll("input").forEach((inp) => {
    inp.oninput = () => {
      if (state.weightsData && state.weightsData.weights) {
        state.weightsData.weights.preset = "custom";
        $("wPresets").querySelectorAll("[data-preset]").forEach((b) => b.classList.remove("active"));
      }
    };
  });
}

async function saveWeights() {
  const families = {};
  document.querySelectorAll("#wTableBody tr[data-fam]").forEach((tr) => {
    families[tr.dataset.fam] = {
      in: Number(tr.querySelector('[data-f="in"]').value || 0),
      cac: Number(tr.querySelector('[data-f="cac"]').value || 0),
      out: Number(tr.querySelector('[data-f="out"]').value || 0),
    };
  });
  const b5 = $("wBudget5h").value.trim();
  const b7 = $("wBudget7d").value.trim();
  const payload = {
    preset: (state.weightsData && state.weightsData.weights && state.weightsData.weights.preset) || "custom",
    unit_label: $("wUnitLabel").value.trim() || "QU",
    families,
    budgets: { h5: b5 ? Number(b5) : null, d7: b7 ? Number(b7) : null },
  };
  try {
    const res = await fetch("/api/weights", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) throw new Error("invalid");
    state.weightsData = await res.json();
    $("weightsModal").classList.remove("open");
    showToast("Weights saved!");
    fetchAll(false);
  } catch {
    showToast("Failed to save weights");
  }
}

async function openHandoff(cid) {
  if (!cid) return;
  state.handoffCid = cid;
  const maxChars = $("hoMaxChars").value || "14000";
  $("handoffModal").classList.add("open");
  $("hoTitle").textContent = `Handoff Prompt · ${cid.slice(0, 8)}`;
  $("hoText").value = "Extracting compact handoff from transcript…";
  $("hoSavings").innerHTML = "";
  try {
    const res = await fetch(`/api/conversation/${encodeURIComponent(cid)}/handoff?max_chars=${encodeURIComponent(maxChars)}`);
    if (!res.ok) throw new Error("handoff failed");
    const d = await res.json();
    state.handoffData = d;
    $("hoTitle").textContent = `Handoff: ${d.title} (${d.short_id})`;
    $("hoMeta").textContent = `${d.turns_included}/${d.turns_total} text turns included · ${d.chars.toLocaleString()} chars`;
    $("hoText").value = d.prompt;
    const pills = [
      `<span class="pill bad">Original ctx: ${fmtTok(d.last_ctx)}</span>`,
      `<span class="pill good">Compact handoff: ~${fmtTok(d.handoff_est_tokens)} (${d.reduction_vs_ctx_pct}% smaller)</span>`,
      `<span class="pill">Raw transcript: ~${fmtTok(d.raw_tx_est_tokens)}</span>`,
    ];
    if (d.est_prefill_units_saved > 0) {
      pills.push(`<span class="pill purple">~${fmtUnits(d.est_prefill_units_saved, d.unit_label)} next-turn prefill saved</span>`);
    }
    if (d.media_count) {
      pills.push(`<span class="pill warn">${d.media_count} uploaded file(s) (${d.media_mb} MB) omitted</span>`);
    }
    $("hoSavings").innerHTML = pills.join("");
  } catch {
    $("hoText").value = "Failed to generate handoff prompt.";
  }
}

async function fetchAll(includeLogs = true) {
  const seq = ++state.fetchSeq;
  try {
    const excl = state.excludeSub ? "1" : "0";
    const mRes = await fetch(`/api/metrics?window=${encodeURIComponent(state.win)}&exclude_sub=${excl}`);
    if (!mRes.ok) throw new Error("metrics failed");
    const metrics = await mRes.json();
    if (seq !== state.fetchSeq) return;
    state.metrics = metrics;

    if (state.followLatest || !state.selectedCid) {
      state.selectedCid = state.metrics.active_cid || "";
    }
    if (state.selectedCid) {
      const cRes = await fetch(`/api/conversation/${encodeURIComponent(state.selectedCid)}`);
      if (seq !== state.fetchSeq) return;
      if (cRes.ok) state.conv = await cRes.json();
    } else {
      state.conv = null;
    }
    if (includeLogs) await fetchLogs();
    if (seq !== state.fetchSeq) return;
    renderChrome();
    renderActiveTab();
  } catch {
    if (seq === state.fetchSeq) $("liveDot").className = "dot off";
  }
}

async function fetchLogs() {
  const src = $("logSource").value;
  const lvl = $("logLevel").value;
  const q = $("logSearch").value;
  try {
    const res = await fetch(`/api/logs?source=${encodeURIComponent(src)}&level=${encodeURIComponent(lvl)}&q=${encodeURIComponent(q)}&limit=180`);
    if (res.ok) {
      const data = await res.json();
      state.logs = data.logs || [];
      if (state.tab === "logs") renderLogs();
    }
  } catch {
    // Keep existing log lines on transient error
  }
}

function connectSSE() {
  if (state.es) state.es.close();
  const es = new EventSource("/api/events");
  state.es = es;
  es.addEventListener("tick", () => {
    if (!state.paused) {
      $("liveDot").className = "dot";
      fetchAll(state.tab === "logs");
    }
  });
  es.onopen = () => { $("liveDot").className = state.paused ? "dot paused" : "dot"; };
  es.onerror = () => { $("liveDot").className = "dot off"; };
}

function renderChrome() {
  if (!state.metrics) return;
  const m = state.metrics;
  const ls = m.health.ls_meta || {};
  $("lsPill").textContent = `LS v${ls.version || "?"} · pid ${ls.pid || "?"} · :${ls.port || "?"}`;
  $("refreshPill").textContent = `v${m.version} · ${m.refresh_ms}ms`;
  if (m.quota) {
    const ul = m.quota.unit_label || "$";
    $("quotaTopPill").textContent = `Est. 5h ${fmtUnits(m.quota.rolling_5h.est_cost, ul)} · 7d ${fmtUnits(m.quota.rolling_7d.est_cost, ul)}`;
    $("liveCostCol").textContent = `Est. ${ul}`;
    $("modelsCostCol").textContent = `Est. ${ul}`;
    $("modelsCpsCol").textContent = `${ul}/Stp`;
    $("reasCpsCol").textContent = `${ul}/Stp`;
    $("convCostCol").textContent = `Est. ${ul}`;
  }
  if (m.health) {
    const alertCount = (m.health.crashes && m.health.crashes.nonzero || 0)
      + (m.health.quota_events && m.health.quota_events.length || 0)
      + (m.health.ls_levels && m.health.ls_levels.error || 0)
      + (m.health.ls_levels && m.health.ls_levels.warn || 0);
    const bad = (m.health.crashes && m.health.crashes.nonzero > 0)
      || (m.health.quota_events && m.health.quota_events.length > 0)
      || (m.health.ls_levels && m.health.ls_levels.error > 0);
    const lb = $("logsBadge");
    if (alertCount > 0) {
      lb.style.display = "inline-block";
      lb.textContent = String(alertCount);
      lb.className = "tab-badge" + (bad ? " bad" : "");
    } else {
      lb.style.display = "none";
    }
  }

  const sel = $("convSelect");
  const prev = state.selectedCid;
  const opts = (m.conversations || []).slice(0, 60).map((c) =>
    `<option value="${esc(c.cid)}"${c.cid === prev ? " selected" : ""}>[${c.mode}] ${esc(c.short_id)} — ${esc(c.title.slice(0, 44))} (${fmtTok(c.last_ctx)})</option>`
  ).join("");
  if (sel.dataset.lastHtml !== opts) {
    sel.innerHTML = opts;
    sel.dataset.lastHtml = opts;
  }
}

function renderActiveTab() {
  if (!state.metrics) return;
  if (state.tab === "live") renderLive();
  else if (state.tab === "overview") renderOverview();
  else if (state.tab === "models") renderModels();
  else if (state.tab === "convs") renderConversations();
  else if (state.tab === "logs") { renderHealth(); renderLogs(); }
}

function renderWarmthPill(conv) {
  const w = warmthForIdle(conv.idle_s, conv.warmth_bands);
  const wp = $("liveWarmthPill");
  wp.className = "pill " + w.zone;
  wp.textContent = `Cache ${w.label} (~${w.pct}%) · idle ${fmtDur(conv.idle_s)}`;
}

function renderLive() {
  const c = state.conv;
  if (!c) {
    $("liveKpis").innerHTML = "";
    $("liveMeter").innerHTML = `<div class="muted">No conversations in current filter.</div>`;
    $("liveChart").innerHTML = "";
    $("liveStepsBody").innerHTML = "";
    return;
  }
  const cs = c.summary;
  renderWarmthPill(c);

  const ap = $("liveAdvicePill");
  ap.className = "pill " + (c.advice_key === "warm" ? "good" : c.advice_key.includes("stale") || c.advice_key === "cold" ? "bad" : "warn");
  ap.textContent = c.advice_label;

  const ul = cs.unit_label || "$";
  const ctxColor = cs.last_ctx >= 200000 ? "var(--bad)" : cs.last_ctx >= 150000 ? "var(--warn)" : "var(--text)";
  $("liveKpis").innerHTML = [
    ["Cache Hit Rate", fmtPct(cs.overall_hit), hitColor(cs.overall_hit), `${fmtTok(cs.total_cac)} cached (${fmtUnits(cs.est_cost_cac, ul)}) · ${fmtTok(cs.total_in)} uncached (${fmtUnits(cs.est_cost_in, ul)})`],
    ["Current Context", fmtTok(cs.last_ctx), ctxColor, `peak ${fmtTok(cs.peak_ctx)} · start ${fmtTok(cs.first_ctx)}`],
    ["Model Steps", cs.model_steps, "var(--accent)", `${cs.user_turns} user turns · ${cs.handoffs} handoffs · ${cs.plan_reviews} reviews`],
    ["Output Tokens", fmtTok(cs.total_out), "var(--purple)", `Output ${fmtUnits(cs.est_cost_out, ul)} · total ${fmtUnits(cs.est_cost, ul)}`],
    ["Tool Reliability", `${cs.step_err} err`, cs.step_err ? "var(--warn)" : "var(--good)", `${cs.cmd_fail}/${cs.cmd_total} cmd≠0 · ${cs.edit_err} edit err / ${cs.tool_results} tools`],
    ["Uploaded Media", `${cs.media_count} files`, cs.media_count >= 5 ? "var(--warn)" : "var(--text)", `${cs.media_mb} MB · transcript ${cs.file_kb} KB`],
  ].map(([k, v, col, sub]) => `
    <div class="card">
      <h3>${esc(k)}</h3>
      <div class="kpi-val" style="color:${col}">${esc(v)}</div>
      <div class="kpi-sub">${esc(sub)}</div>
    </div>
  `).join("");

  const totP = Math.max(1, cs.total_in + cs.total_cac);
  const cacPct = (cs.total_cac / totP) * 100;
  const inPct = (cs.total_in / totP) * 100;
  const cTot = Math.max(0.0001, cs.est_cost || 0);
  const cpIn = ((cs.est_cost_in || 0) / cTot) * 100;
  const cpCac = ((cs.est_cost_cac || 0) / cTot) * 100;
  const cpOut = ((cs.est_cost_out || 0) / cTot) * 100;
  const ctxPct = Math.min(100, (cs.last_ctx / 500000) * 100);
  const lastStep = c.steps[c.steps.length - 1];
  $("liveMeterMeta").textContent = `${c.short_id} · ${c.mode}`;
  $("liveMeter").innerHTML = `
    <div class="row-between">
      <span>Prompt Cache Efficiency</span>
      <span class="mono" style="color:${hitColor(cs.overall_hit)}"><b>${fmtPct(cs.overall_hit)}</b></span>
    </div>
    <div class="meter">
      <div style="width:${cacPct.toFixed(1)}%;background:var(--good)"></div>
      <div style="width:${inPct.toFixed(1)}%;background:var(--bad)"></div>
    </div>
    <div class="row-between muted" style="font-size:11px;margin-bottom:12px;">
      <span>■ Cache read: ${fmtTok(cs.total_cac)} (${cacPct.toFixed(1)}%)</span>
      <span>■ Uncached in: ${fmtTok(cs.total_in)} (${inPct.toFixed(1)}%)</span>
    </div>
    <div class="row-between">
      <span>Session Cost Split (${esc(ul)})</span>
      <span class="mono"><b>${fmtUnits(cs.est_cost, ul)}</b> <span class="muted" style="font-size:10.5px;">(saved ${fmtUnits(cs.est_cost_saved, ul)})</span></span>
    </div>
    <div class="meter" style="height:8px;">
      <div style="width:${cpIn.toFixed(1)}%;background:#f87171"></div>
      <div style="width:${cpCac.toFixed(1)}%;background:#5b9cf6"></div>
      <div style="width:${cpOut.toFixed(1)}%;background:#a78bfa"></div>
    </div>
    <div class="muted" style="font-size:11px;margin-bottom:12px;">
      <span style="color:#f87171">■</span> In ${fmtUnits(cs.est_cost_in, ul)} ·
      <span style="color:#5b9cf6">■</span> Cache ${fmtUnits(cs.est_cost_cac, ul)} ·
      <span style="color:#a78bfa">■</span> Out ${fmtUnits(cs.est_cost_out, ul)}
    </div>
    <div class="row-between">
      <span>Context Budget (vs 500k ref / 150k handoff mark)</span>
      <span class="mono" style="color:${ctxColor}"><b>${cs.last_ctx.toLocaleString()}</b> tok</span>
    </div>
    <div class="meter">
      <div style="width:${ctxPct.toFixed(1)}%;background:${cs.last_ctx >= 150000 ? "var(--warn)" : "var(--accent)"}"></div>
    </div>
    <div class="muted" style="font-size:11px;margin-bottom:12px;">
      ${lastStep ? `Last step #${lastStep.step}: <b class="mono">${esc(lastStep.model_label)}</b> · hit <b class="mono" style="color:${hitColor(lastStep.hit)}">${fmtPct(lastStep.hit)}</b> · in <b class="mono">${fmtTok(lastStep.in)}</b> · cache <b class="mono">${fmtTok(lastStep.cac)}</b> · out <b class="mono">${fmtTok(lastStep.out)}</b> · <span class="badge ${badgeClass(lastStep.badge)}">${esc(lastStep.badge)}</span>` : "No model steps yet."}
    </div>
    <div class="muted" style="font-size:11.5px;padding:8px 10px;border-radius:6px;background:var(--panel-2);border:1px solid var(--border);">
      <strong style="color:var(--text);">Handoff check:</strong> ${esc(c.advice_label)}
      ${c.settings_changes.length ? `<br/>Model changes in thread: ${c.settings_changes.length}` : ""}
      ${cs.checkpoints ? ` · Checkpoints: ${cs.checkpoints}` : ""}
    </div>
    ${c.top_jumps && c.top_jumps.length ? `
      <div style="margin-top:10px;">
        <div class="muted" style="font-size:10.5px;text-transform:uppercase;letter-spacing:.04em;">Top Context Jumps</div>
        <div class="jump-list">
          ${c.top_jumps.map((j) => `<span class="pill warn">#${j.step} +${fmtTok(j.delta_ctx)}${j.tools.length ? " · " + esc(j.tools[0]) : ""}</span>`).join("")}
        </div>
      </div>` : ""}
  `;

  const rel = $("liveRelations");
  const relItems = [];
  if (c.parent) {
    relItems.push(`<span class="muted" style="font-size:11.5px;">Parent:</span><button class="btn-sm" data-jump="${esc(c.parent.cid)}">${esc(c.parent.short_id)} · ${esc(c.parent.title.slice(0, 32))}</button>`);
  }
  if (c.children && c.children.length) {
    relItems.push(`<span class="muted" style="font-size:11.5px;">Subagents (${c.children.length}):</span>`);
    c.children.slice(0, 6).forEach((ch) => {
      relItems.push(`<button class="btn-sm" data-jump="${esc(ch.cid)}">${esc(ch.short_id)} (${ch.steps}s · ${fmtTok(ch.last_ctx)})</button>`);
    });
  }
  if (relItems.length) {
    rel.style.display = "flex";
    rel.innerHTML = relItems.join("");
    rel.querySelectorAll("[data-jump]").forEach((b) => {
      b.onclick = () => {
        state.selectedCid = b.dataset.jump;
        state.followLatest = false;
        $("followLatest").checked = false;
        fetchAll(false);
      };
    });
  } else {
    rel.style.display = "none";
    rel.innerHTML = "";
  }

  renderLiveChart(c.steps);

  const steps = [...c.steps].reverse();
  $("liveStepsCount").textContent = `showing ${Math.min(steps.length, 150)} of ${steps.length} model steps (newest first)`;
  $("liveStepsBody").innerHTML = steps.slice(0, 150).map((s) => {
    const toolTxt = [
      s.is_ep ? '<span class="badge b-ep">exit_plan</span>' : "",
      s.tools.filter((t) => t !== "exit_plan_mode").slice(0, 3).map(esc).join(", "),
      s.tool_err ? `<span class="badge b-err">${s.tool_err} err</span>` : "",
      s.cmd_fail ? `<span class="badge b-SWITCH">${s.cmd_fail} ≠0</span>` : "",
    ].filter(Boolean).join(" ");
    const dlt = Number(s.delta_ctx || 0);
    const dltCol = dlt >= 25000 ? "var(--bad)" : dlt >= 10000 ? "var(--warn)" : "var(--muted)";
    return `<tr>
      <td class="mono">${s.step}</td>
      <td class="mono muted">${shortTs(s.ts)}</td>
      <td><span class="badge ${s.phase === "exec" ? "b-orch" : s.phase === "plan" ? "b-NEW" : "b-solo"}">${s.phase}</span></td>
      <td class="nowrap">${esc(s.model_label)}</td>
      <td class="num">${fmtTok(s.ctx)}</td>
      <td class="num" style="color:${dltCol}">${dlt > 0 ? "+" + fmtTok(dlt) : fmtTok(dlt)}</td>
      <td class="num" style="color:${s.in > 50000 ? "var(--bad)" : "var(--text)"}">${fmtTok(s.in)}</td>
      <td class="num muted">${fmtTok(s.cac)}</td>
      <td class="num">${fmtTok(s.out)}</td>
      <td class="num" style="color:${hitColor(s.hit)}"><b>${fmtPct(s.hit)}</b></td>
      <td class="num muted">${fmtUnits(s.est_cost || 0, cs.unit_label)}</td>
      <td class="num muted">${s.gap_s == null ? "—" : fmtDur(s.gap_s)}</td>
      <td class="num muted">${s.lat_s == null ? "—" : s.lat_s.toFixed(1) + "s"}</td>
      <td><span class="badge ${badgeClass(s.badge)}">${esc(s.badge)}</span></td>
      <td class="truncate" style="max-width:260px;">${toolTxt || "—"}</td>
    </tr>`;
  }).join("");
}

function renderLiveChart(steps) {
  const el = $("liveChart");
  if (!steps || steps.length < 2) {
    $("liveChartMeta").textContent = `${steps ? steps.length : 0} step${steps && steps.length === 1 ? "" : "s"}`;
    el.innerHTML = `<div class="muted" style="padding:36px 0;text-align:center;">Not enough steps to plot yet.</div>`;
    return;
  }
  const W = 620, H = 200, padL = 44, padR = 38, padT = 14, padB = 26;
  const cw = W - padL - padR, ch = H - padT - padB;
  const maxCtx = Math.max(150000, ...steps.map((s) => s.ctx || 0));
  const x = (i) => padL + (i / Math.max(1, steps.length - 1)) * cw;
  const yCtx = (v) => padT + ch - (v / maxCtx) * ch;
  const yHit = (v) => padT + ch - (Math.max(0, Math.min(100, v)) / 100) * ch;

  const ctxPts = steps.map((s, i) => `${x(i).toFixed(1)},${yCtx(s.ctx).toFixed(1)}`).join(" ");
  const ctxArea = `${padL},${padT + ch} ${ctxPts} ${x(steps.length - 1).toFixed(1)},${padT + ch}`;
  const hitPts = steps.map((s, i) => s.hit == null ? null : `${x(i).toFixed(1)},${yHit(s.hit).toFixed(1)}`).filter(Boolean).join(" ");
  const markers = steps.map((s, i) =>
    s.switch ? `<line x1="${x(i).toFixed(1)}" x2="${x(i).toFixed(1)}" y1="${padT}" y2="${padT + ch}" stroke="rgba(245,158,11,.35)" stroke-dasharray="2,3"/>` : ""
  ).join("");
  const y150 = yCtx(150000);
  $("liveChartMeta").textContent = `${steps.length} steps · dashed = model switch`;
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}">
    <rect x="${padL}" y="${padT}" width="${cw}" height="${ch}" fill="#0d111a" rx="4"/>
    ${[0, .5, 1].map((f) => {
      const yy = padT + ch * (1 - f);
      return `<line x1="${padL}" x2="${padL + cw}" y1="${yy}" y2="${yy}" stroke="#1c2433"/>
        <text x="${padL - 6}" y="${yy + 4}" text-anchor="end" font-size="10" fill="#8b98b0">${fmtTok(maxCtx * f)}</text>
        <text x="${padL + cw + 5}" y="${yy + 4}" font-size="10" fill="#34d399">${Math.round(f * 100)}%</text>`;
    }).join("")}
    <line x1="${padL}" x2="${padL + cw}" y1="${y150}" y2="${y150}" stroke="rgba(245,158,11,.4)" stroke-dasharray="4,4"/>
    <text x="${padL + 4}" y="${y150 - 3}" font-size="9.5" fill="#f59e0b">150k</text>
    ${markers}
    <polygon points="${ctxArea}" fill="rgba(91,156,246,.14)"/>
    <polyline points="${ctxPts}" fill="none" stroke="#5b9cf6" stroke-width="2"/>
    <polyline points="${hitPts}" fill="none" stroke="#34d399" stroke-width="1.6"/>
    <text x="${padL}" y="${H - 6}" font-size="10" fill="#8b98b0">■ Context (blue)</text>
    <text x="${padL + 100}" y="${H - 6}" font-size="10" fill="#34d399">■ Cache Hit % (green)</text>
    <text x="${padL + cw}" y="${H - 6}" text-anchor="end" font-size="10" fill="#8b98b0">step #${steps[steps.length - 1].step}</text>
  </svg>`;
}

function renderOverview() {
  const m = state.metrics;
  const s = m.summary;
  const h = m.health;
  const q = m.quota || {};
  const ul = q.unit_label || "$";
  $("ovKpis").innerHTML = [
    ["Overall Cache Hit", fmtPct(s.overall_hit_pct), hitColor(s.overall_hit_pct), `${fmtTok(s.total_cache_read_tokens)} / ${fmtTok(s.total_prompt_tokens)} prompt`],
    ["Est. API Cost", fmtUnits(s.est_cost_total, ul), "var(--purple)", `saved ${fmtUnits(s.est_cost_saved, ul)} (${s.cache_savings_pct}%)`],
    ["Uncached Input", fmtTok(s.total_in_tokens), "var(--warn)", `Output: ${fmtTok(s.total_out_tokens)}`],
    ["Conversations", s.conversations_total, "var(--accent)", `orch ${s.orch_convs} · solo ${s.solo_convs} · sub ${s.subagent_convs}`],
    ["Handoffs", s.total_handoffs, "var(--text)", `${s.short_handoffs} ≤2 steps (${s.short_handoff_pct}%) · ${s.total_plan_reviews} reviews`],
    ["System Health", h.crashes.nonzero ? `${h.crashes.nonzero} CRASH` : "Clean", h.crashes.nonzero || h.quota_events.length ? "var(--bad)" : "var(--good)", `${h.crashes.total} empty logs · ${h.quota_events.length} quota alerts`],
  ].map(([k, v, col, sub]) => `
    <div class="card"><h3>${esc(k)}</h3><div class="kpi-val" style="color:${col}">${esc(v)}</div><div class="kpi-sub">${esc(sub)}</div></div>
  `).join("");

  $("quotaPresetMeta").textContent = `preset: ${q.preset || "relative"}`;
  const cTot = Math.max(0.001, s.est_cost_total || 0);
  const pIn = ((s.est_cost_in || 0) / cTot) * 100;
  const pCac = ((s.est_cost_cac || 0) / cTot) * 100;
  const pOut = ((s.est_cost_out || 0) / cTot) * 100;
  const r5 = q.rolling_5h || { est_cost: 0, steps: 0, budget: null, budget_pct: null };
  const r7 = q.rolling_7d || { est_cost: 0, steps: 0, budget: null, budget_pct: null };
  const budgetBar = (r) => r.budget
    ? `<div class="meter" style="height:8px;"><div style="width:${Math.min(100, r.budget_pct)}%;background:${r.budget_pct >= 90 ? "var(--bad)" : r.budget_pct >= 70 ? "var(--warn)" : "var(--good)"}"></div></div>
       <div class="muted" style="font-size:11px;">${r.budget_pct}% of ${r.budget} ${esc(ul)} ref budget</div>`
    : `<div class="muted" style="font-size:11px;">${r.steps} steps · no budget ref set</div>`;
  $("quotaStrip").innerHTML = `
    <div>
      <div class="row-between"><span>Window Cost Split (${esc(ul)})</span><span class="mono"><b>${fmtUnits(s.est_cost_total, ul)}</b></span></div>
      <div class="meter">
        <div style="width:${pIn.toFixed(1)}%;background:#f87171"></div>
        <div style="width:${pCac.toFixed(1)}%;background:#5b9cf6"></div>
        <div style="width:${pOut.toFixed(1)}%;background:#a78bfa"></div>
      </div>
      <div class="muted" style="font-size:11px;">
        <span style="color:#f87171">■</span> In ${fmtUnits(s.est_cost_in, ul)} ·
        <span style="color:#5b9cf6">■</span> Cache ${fmtUnits(s.est_cost_cac, ul)} ·
        <span style="color:#a78bfa">■</span> Out ${fmtUnits(s.est_cost_out, ul)}
      </div>
    </div>
    <div>
      <div class="row-between"><span>Rolling 5-Hour Window</span><span class="mono" style="color:var(--accent)"><b>${fmtUnits(r5.est_cost, ul)}</b></span></div>
      ${budgetBar(r5)}
    </div>
    <div>
      <div class="row-between"><span>Rolling 7-Day Window</span><span class="mono" style="color:var(--purple)"><b>${fmtUnits(r7.est_cost, ul)}</b></span></div>
      ${budgetBar(r7)}
    </div>
  `;

  const colors = {
    "model_switch_<=5m": "#f59e0b",
    "same_model_<=5m_normal_growth": "#34d399",
    "same_model_idle>5m": "#5b9cf6",
    "model_switch_and_idle>5m": "#f87171",
    "same_model_<=5m_partial_evict": "#e879f9",
    "same_model_<=5m_full_evict": "#ef4444",
    "first_step_of_conv": "#64748b",
  };
  const byCost = state.attrMode === "cost";
  const attrRows = [...m.attribution].sort((a, b) => byCost ? (b.est_cost - a.est_cost) : (b.tokens - a.tokens));
  const totalAttr = byCost
    ? attrRows.reduce((a, b) => a + (b.est_cost || 0), 0)
    : attrRows.reduce((a, b) => a + b.tokens, 0);
  $("attrTotal").textContent = byCost ? `${fmtUnits(totalAttr, ul)} uncached` : `${fmtTok(totalAttr)} uncached`;
  $("attrBars").innerHTML = attrRows.map((a) => {
    const pct = byCost ? a.cost_share_pct : a.share_pct;
    const valStr = byCost ? fmtUnits(a.est_cost, ul) : fmtTok(a.tokens);
    return `
      <div class="hbar-row">
        <div title="${esc(a.key)}">${esc(a.label)}</div>
        <div class="hbar-track"><div class="hbar-fill" style="width:${Math.max(1.5, pct)}%;background:${colors[a.key] || "#5b9cf6"}"></div></div>
        <div class="num">${valStr} <span class="muted">(${pct}%)</span></div>
      </div>`;
  }).join("") || `<div class="muted">No tagged steps in window.</div>`;

  renderTTLChart(m.ttl_curve);
  renderDailyChart(m.daily_trend);

  const totMin = Math.max(0.1, s.plan_gen_min + s.exec_gen_min);
  const planOnlyPct = ((s.plan_gen_min - s.plan_ep_gen_min) / totMin) * 100;
  const epPct = (s.plan_ep_gen_min / totMin) * 100;
  const execPct = (s.exec_gen_min / totMin) * 100;
  $("timeSplitMeta").textContent = `${(s.plan_gen_min + s.exec_gen_min).toFixed(1)} min total`;
  $("timeSplit").innerHTML = `
    <div class="meter" style="height:18px;border-radius:6px;">
      <div style="width:${planOnlyPct.toFixed(1)}%;background:#5b9cf6" title="Planning"></div>
      <div style="width:${epPct.toFixed(1)}%;background:#f59e0b" title="exit_plan_mode"></div>
      <div style="width:${execPct.toFixed(1)}%;background:#a78bfa" title="Execution"></div>
    </div>
    <div class="muted" style="display:flex;gap:14px;flex-wrap:wrap;font-size:11.5px;">
      <span><span style="color:#5b9cf6">■</span> Plan (other): ${(s.plan_gen_min - s.plan_ep_gen_min).toFixed(1)}m</span>
      <span><span style="color:#f59e0b">■</span> exit_plan_mode: ${s.plan_ep_gen_min}m (${s.ep_share_of_total_pct}%)</span>
      <span><span style="color:#a78bfa">■</span> Executor: ${s.exec_gen_min}m (${(100 - s.plan_share_pct).toFixed(1)}%)</span>
    </div>
  `;

  $("insightsList").innerHTML = (m.insights || []).map((ins) => `
    <div class="insight ${esc(ins.level)}">
      <div>
        <div class="insight-title">${esc(ins.title)}</div>
        <div class="insight-detail">${esc(ins.detail)}</div>
      </div>
    </div>
  `).join("") || `<div class="muted">No notable alerts.</div>`;
}

function renderTTLChart(curve) {
  const el = $("ttlChart");
  if (!curve || !curve.length) { el.innerHTML = ""; return; }
  const W = 600, H = 205, padL = 38, padR = 14, padT = 18, padB = 42;
  const cw = W - padL - padR, ch = H - padT - padB;
  const bw = cw / curve.length;

  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}">
    ${[0, 50, 100].map((v) => {
      const y = padT + ch - (v / 100) * ch;
      return `<line x1="${padL}" x2="${padL + cw}" y1="${y}" y2="${y}" stroke="#1c2433"/>
        <text x="${padL - 5}" y="${y + 4}" text-anchor="end" font-size="10" fill="#8b98b0">${v}%</text>`;
    }).join("")}
    ${curve.map((b, i) => {
      const h = b.hit_pct == null ? 0 : (b.hit_pct / 100) * ch;
      const bx = padL + i * bw + bw * 0.16;
      const barW = bw * 0.68;
      const by = padT + ch - h;
      const col = b.hit_pct == null ? "#2a3346" : b.hit_pct >= 80 ? "#34d399" : b.hit_pct >= 50 ? "#f59e0b" : "#f87171";
      return `<rect x="${bx.toFixed(1)}" y="${by.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(2, h).toFixed(1)}" fill="${col}" rx="3"/>
        <text x="${(bx + barW / 2).toFixed(1)}" y="${(by - 4).toFixed(1)}" text-anchor="middle" font-size="10" fill="#e6ecf5">${b.hit_pct == null ? "—" : b.hit_pct.toFixed(0) + "%"}</text>
        <text x="${(bx + barW / 2).toFixed(1)}" y="${padT + ch + 15}" text-anchor="middle" font-size="10" fill="#cbd5e1">${esc(b.label)}</text>
        <text x="${(bx + barW / 2).toFixed(1)}" y="${padT + ch + 28}" text-anchor="middle" font-size="9" fill="#8b98b0">n=${b.n}</text>`;
    }).join("")}
  </svg>`;
}

function renderDailyChart(daily) {
  const el = $("dailyChart");
  if (!daily || !daily.length) {
    el.innerHTML = `<div class="muted" style="padding:36px 0;text-align:center;">No data in window.</div>`;
    return;
  }
  const ul = (state.metrics && state.metrics.quota && state.metrics.quota.unit_label) || "$";
  const byCost = state.dailyMode === "cost";
  const W = 600, H = 205, padL = 48, padR = 34, padT = 16, padB = 34;
  const cw = W - padL - padR, ch = H - padT - padB;
  const bw = cw / daily.length;
  const yHit = (v) => padT + ch - (v / 100) * ch;
  const hitPts = daily.map((d, i) => d.hit_pct == null ? null : `${(padL + i * bw + bw / 2).toFixed(1)},${yHit(d.hit_pct).toFixed(1)}`).filter(Boolean).join(" ");

  if (byCost) {
    const maxCost = Math.max(0.01, ...daily.map((d) => d.est_cost || 0));
    $("dailyMeta").textContent = `max ${fmtUnits(maxCost, ul)}/day`;
    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}">
      ${[0, .5, 1].map((f) => {
        const y = padT + ch * (1 - f);
        return `<line x1="${padL}" x2="${padL + cw}" y1="${y}" y2="${y}" stroke="#1c2433"/>
          <text x="${padL - 5}" y="${y + 4}" text-anchor="end" font-size="10" fill="#8b98b0">${f === 0 ? (ul === "$" ? "$0" : "0") : fmtUnits(maxCost * f, ul)}</text>
          <text x="${padL + cw + 4}" y="${y + 4}" font-size="10" fill="#34d399">${Math.round(f * 100)}%</text>`;
      }).join("")}
      ${daily.map((d, i) => {
        const barH = ((d.est_cost || 0) / maxCost) * ch;
        const bx = padL + i * bw + bw * 0.18;
        const barW = Math.max(3, bw * 0.64);
        const showLbl = daily.length <= 12 || i % 3 === 0 || i === daily.length - 1;
        return `<rect x="${bx.toFixed(1)}" y="${(padT + ch - barH).toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1.5, barH).toFixed(1)}" fill="rgba(167,139,250,.75)" rx="2"/>
          ${showLbl ? `<text x="${(bx + barW / 2).toFixed(1)}" y="${padT + ch + 14}" text-anchor="middle" font-size="9" fill="#8b98b0">${d.date.slice(5)}</text>` : ""}`;
      }).join("")}
      <polyline points="${hitPts}" fill="none" stroke="#34d399" stroke-width="1.6"/>
      <text x="${padL}" y="${H - 5}" font-size="10" fill="#a78bfa">■ Est. ${esc(ul)} / Day</text>
      <text x="${padL + 112}" y="${H - 5}" font-size="10" fill="#34d399">― Hit %</text>
    </svg>`;
    return;
  }

  $("dailyMeta").textContent = "last 21 active days";
  const maxTot = Math.max(1, ...daily.map((d) => d.in + d.cac));
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}">
    ${[0, .5, 1].map((f) => {
      const y = padT + ch * (1 - f);
      return `<line x1="${padL}" x2="${padL + cw}" y1="${y}" y2="${y}" stroke="#1c2433"/>
        <text x="${padL - 5}" y="${y + 4}" text-anchor="end" font-size="10" fill="#8b98b0">${fmtTok(maxTot * f)}</text>
        <text x="${padL + cw + 4}" y="${y + 4}" font-size="10" fill="#34d399">${Math.round(f * 100)}%</text>`;
    }).join("")}
    ${daily.map((d, i) => {
      const cacH = (d.cac / maxTot) * ch;
      const inH = (d.in / maxTot) * ch;
      const bx = padL + i * bw + bw * 0.18;
      const barW = Math.max(3, bw * 0.64);
      const showLbl = daily.length <= 12 || i % 3 === 0 || i === daily.length - 1;
      return `<rect x="${bx.toFixed(1)}" y="${(padT + ch - cacH).toFixed(1)}" width="${barW.toFixed(1)}" height="${cacH.toFixed(1)}" fill="rgba(91,156,246,.55)"/>
        <rect x="${bx.toFixed(1)}" y="${(padT + ch - cacH - inH).toFixed(1)}" width="${barW.toFixed(1)}" height="${inH.toFixed(1)}" fill="rgba(248,113,113,.85)"/>
        ${showLbl ? `<text x="${(bx + barW / 2).toFixed(1)}" y="${padT + ch + 14}" text-anchor="middle" font-size="9" fill="#8b98b0">${d.date.slice(5)}</text>` : ""}`;
    }).join("")}
    <polyline points="${hitPts}" fill="none" stroke="#34d399" stroke-width="1.6"/>
    <text x="${padL}" y="${H - 5}" font-size="10" fill="#5b9cf6">■ Cache Read</text>
    <text x="${padL + 84}" y="${H - 5}" font-size="10" fill="#f87171">■ Uncached In</text>
    <text x="${padL + 170}" y="${H - 5}" font-size="10" fill="#34d399">― Hit %</text>
  </svg>`;
}

function renderModels() {
  const ul = (state.metrics.quota && state.metrics.quota.unit_label) || "$";
  const rows = [...(state.metrics.models || [])];
  const k = state.sortKey, dir = state.sortDir;
  rows.sort((a, b) => {
    const va = a[k] ?? -1, vb = b[k] ?? -1;
    if (typeof va === "string") return va.localeCompare(vb) * dir;
    return (va - vb) * dir;
  });

  $("modelsBody").innerHTML = rows.map((r) => `<tr>
    <td><b>${esc(r.label)}</b><div class="muted mono" style="font-size:10px;">${esc(r.model)}</div></td>
    <td><span class="badge ${r.role === "exec" ? "b-orch" : r.role === "plan" ? "b-NEW" : "b-LEGACY"}">${esc(r.role)}</span></td>
    <td class="num">${r.convs}</td>
    <td class="num">${r.steps}</td>
    <td class="num">${r.handoffs}</td>
    <td class="num" style="color:${hitColor(r.hit_pct)}"><b>${fmtPct(r.hit_pct)}</b></td>
    <td class="num"><b>${fmtUnits(r.est_cost || 0, ul)}</b></td>
    <td class="num muted">${r.cost_share_pct}%</td>
    <td class="num muted">${fmtUnits(r.cost_per_step || 0, ul)}</td>
    <td class="num" style="color:${hitColor(r.sm_hit_pct)}">${fmtPct(r.sm_hit_pct)} <span class="muted" style="font-size:10px;">(${r.sm_n})</span></td>
    <td class="num" style="color:${hitColor(r.sw_hit_pct)}">${fmtPct(r.sw_hit_pct)} <span class="muted" style="font-size:10px;">(${r.sw_n})</span></td>
    <td class="num">${r.lat_med}s</td>
    <td class="num muted">${r.lat_p90}s</td>
    <td class="num">${r.ep_lat_med ? r.ep_lat_med + "s" : "—"}</td>
    <td class="num">${fmtTok(r.out_avg)}</td>
    <td class="num muted">${r.tps_med || "—"}</td>
    <td class="num" style="color:${r.step_err_pct > 1 ? "var(--bad)" : "var(--muted)"}">${r.step_err_pct}%</td>
    <td class="num muted" title="${r.cmd_fail}/${r.cmd_total} commands">${r.cmd_fail_pct == null ? "—" : r.cmd_fail_pct + "%"}</td>
  </tr>`).join("");

  const execRows = (state.metrics.models || []).filter((r) => r.first_h_n > 0 || r.later_h_n > 0);
  $("handoffPrefillBody").innerHTML = execRows.map((r) => `<tr>
    <td><b>${esc(r.label)}</b></td>
    <td class="num">${r.first_h_n}</td>
    <td class="num" style="color:${r.first_h_zero ? "var(--bad)" : "var(--muted)"}">${r.first_h_zero}/${r.first_h_n}</td>
    <td class="num" style="color:${hitColor(r.first_h_hit_pct)}"><b>${fmtPct(r.first_h_hit_pct)}</b></td>
    <td class="num">${r.later_h_n}</td>
    <td class="num">${r.later_h_zero}/${r.later_h_n}</td>
    <td class="num" style="color:${hitColor(r.later_h_hit_pct)}">${fmtPct(r.later_h_hit_pct)}</td>
  </tr>`).join("") || `<tr><td colspan="7" class="muted">No executor handoffs in window.</td></tr>`;

  const revs = state.metrics.plan_reviews || [];
  $("reviewsCount").textContent = `${revs.length} shown`;
  $("reviewsBody").innerHTML = revs.slice(0, 30).map((r) => `<tr>
    <td class="mono muted nowrap">${shortTs(r.ts)}</td>
    <td class="mono">${esc(r.cid.slice(0, 8))}</td>
    <td class="nowrap">${esc(r.exec_model.replace("gemini-4-", "").replace("gemini-", ""))}</td>
    <td><span class="badge b-NEW">${esc(r.outcome)}</span></td>
    <td class="muted" style="max-width:260px;">${esc(r.excerpt)}</td>
  </tr>`).join("") || `<tr><td colspan="5" class="muted">No [plan review] events in window.</td></tr>`;

  const pairs = state.metrics.pairings || [];
  $("pairingsBody").innerHTML = pairs.map((p) => `<tr>
    <td class="nowrap"><b>${esc(p.plan_label)}</b> <span class="muted">→</span> <b>${esc(p.exec_label)}</b></td>
    <td class="num">${p.convs}</td>
    <td class="num">${p.handoffs}</td>
    <td class="num">${p.exec_steps_med} <span class="muted">/ ${p.exec_steps_avg}</span></td>
    <td class="num" style="color:${p.short_pct >= 15 ? "var(--warn)" : "var(--muted)"}">${p.short_pct}%</td>
    <td class="num muted">${p.review_pct}%</td>
    <td class="num">${p.plan_lat_med}s</td>
    <td class="num muted">${p.step1_lat_med}s</td>
    <td class="num" style="color:${hitColor(p.step1_hit_pct)}">${fmtPct(p.step1_hit_pct)}</td>
    <td class="num muted">${fmtTok(p.step1_in_avg)}</td>
  </tr>`).join("") || `<tr><td colspan="10" class="muted">No handoff pairings in window.</td></tr>`;

  const famCols = { neon: "#f59e0b", carbon: "#f87171", hydrogen: "#34d399", helium: "#5b9cf6", flash: "#22d3ee", unknown: "#64748b" };
  const costSorted = [...(state.metrics.models || [])].sort((a, b) => (b.est_cost || 0) - (a.est_cost || 0));
  $("modelCostMeta").textContent = `${fmtUnits(state.metrics.summary.est_cost_total, ul)} total · ${fmtUnits(state.metrics.summary.est_cost_saved, ul)} saved by cache`;
  $("modelCostBars").innerHTML = costSorted.map((r) => `
    <div class="hbar-row wide">
      <div><b>${esc(r.label)}</b> <span class="muted mono" style="font-size:10px;">${fmtRate(r.rates, ul)}</span></div>
      <div class="hbar-track"><div class="hbar-fill" style="width:${Math.max(1, r.cost_share_pct)}%;background:${famCols[r.family] || "#5b9cf6"}"></div></div>
      <div class="num">${fmtUnits(r.est_cost, ul)} <span class="muted">(${r.cost_share_pct}%)</span></div>
    </div>
  `).join("") || `<div class="muted">No model data in window.</div>`;

  const rs = state.metrics.reasoning_summary || [];
  $("reasoningBody").innerHTML = rs.map((r) => `<tr>
    <td><b>${esc(r.label)}</b></td>
    <td><span class="badge ${r.role === "exec" ? "b-orch" : r.role === "plan" ? "b-NEW" : "b-LEGACY"}">${esc(r.role)}</span></td>
    <td class="num">${r.convs}</td>
    <td class="num">${r.steps}</td>
    <td class="num">${r.handoffs}</td>
    <td class="num">${r.lat_med}s <span class="muted">/ ${r.lat_p90}s</span></td>
    <td class="num">${r.ep_lat_med ? r.ep_lat_med + "s" : "—"}</td>
    <td class="num">${fmtTok(r.out_avg)}</td>
    <td class="num" style="color:${hitColor(r.hit_pct)}">${fmtPct(r.hit_pct)}</td>
    <td class="num muted" title="${r.cmd_total} commands">${r.cmd_fail_pct == null ? "—" : r.cmd_fail_pct + "%"}</td>
    <td class="num">${fmtUnits(r.cost_per_step, ul)}</td>
  </tr>`).join("") || `<tr><td colspan="11" class="muted">No reasoning tier samples in window.</td></tr>`;
}

function renderConversations() {
  const ul = (state.metrics.quota && state.metrics.quota.unit_label) || "$";
  const q = $("convSearch").value.toLowerCase();
  const modeF = $("convModeFilter").value;
  const rows = (state.metrics.conversations || []).filter((c) => {
    if (modeF === "stale-bloated" && c.advice_key !== "stale-bloated") return false;
    else if (modeF !== "all" && modeF !== "stale-bloated" && c.mode !== modeF) return false;
    if (q && !c.title.toLowerCase().includes(q) && !c.cid.toLowerCase().includes(q) && !c.last_model.toLowerCase().includes(q)) return false;
    return true;
  });
  $("convListMeta").textContent = `${rows.length} conversations`;
  $("convsBody").innerHTML = rows.map((c) => `<tr class="clickable" data-cid="${esc(c.cid)}">
    <td>
      <div style="font-weight:500;">${esc(c.title.slice(0, 56))}</div>
      <div class="mono muted" style="font-size:10.5px;">${esc(c.short_id)} · ${shortTs(c.last_ts)}</div>
    </td>
    <td><span class="badge b-${esc(c.mode)}">${esc(c.mode)}</span></td>
    <td class="nowrap">${esc(c.last_model)}</td>
    <td class="num">${c.model_steps}</td>
    <td class="num" style="color:${c.last_ctx >= 150000 ? "var(--warn)" : "var(--text)"}">${fmtTok(c.last_ctx)}</td>
    <td class="num muted">${fmtTok(c.peak_ctx)}</td>
    <td class="num" style="color:${hitColor(c.hit_pct)}"><b>${fmtPct(c.hit_pct)}</b></td>
    <td class="num muted">${fmtUnits(c.est_cost || 0, ul)}</td>
    <td class="num muted">${fmtTok(c.total_in)}</td>
    <td class="num ${c.media_count >= 5 ? "" : "muted"}" style="${c.media_count >= 5 ? "color:var(--warn)" : ""}">${c.media_count ? `${c.media_count} (${c.media_mb}M)` : "—"}</td>
    <td class="num muted">${fmtDur(c.idle_s)}</td>
    <td><span class="badge ${badgeClass(c.advice_key)}">${esc(c.advice_label)}</span></td>
    <td><button class="btn-sm ho-btn" data-ho="${esc(c.cid)}">Handoff</button></td>
  </tr>`).join("");

  document.querySelectorAll("#convsBody tr.clickable").forEach((tr) => {
    tr.onclick = (e) => {
      if (e.target.closest(".ho-btn")) return;
      state.selectedCid = tr.dataset.cid;
      state.followLatest = false;
      $("followLatest").checked = false;
      switchTab("live");
      fetchAll(false);
    };
  });
  document.querySelectorAll("#convsBody .ho-btn").forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      openHandoff(btn.dataset.ho);
    };
  });
}

function renderHealth() {
  const h = state.metrics.health;
  const ls = h.ls_meta || {};
  const mm = h.main_meta || {};
  $("healthKpis").innerHTML = [
    ["Language Server", `v${ls.version || "?"}`, "var(--good)", `pid ${ls.pid || "?"} · port ${ls.port || "?"} · init ${ls.init_time || "?"}`],
    ["Desktop App", `v${mm.app_version || "?"}`, "var(--accent)", `hub :${mm.hub_port || "?"} · LS resets: ${h.ls_resets}`],
    ["Crash Logs", `${h.crashes.nonzero}/${h.crashes.total}`, h.crashes.nonzero ? "var(--bad)" : "var(--good)", h.crashes.nonzero ? "Non-empty crash file(s) found!" : "All crash logs are 0 bytes"],
    ["LS Warn / Err", `${h.ls_levels.warn || 0} / ${h.ls_levels.error || 0}`, (h.ls_levels.error || 0) ? "var(--bad)" : (h.ls_levels.warn || 0) ? "var(--warn)" : "var(--good)", `${(h.ls_size / 1024).toFixed(1)} KB active log`],
    ["Quota / 429", String(h.quota_events.length), h.quota_events.length ? "var(--bad)" : "var(--good)", h.quota_events.length ? "See live stream" : "No rate-limit events"],
    ["main.log Err", String(h.main_levels.error || 0), (h.main_levels.error || 0) ? "var(--warn)" : "var(--good)", `${h.main_levels.warn || 0} warn · ${h.main_levels.info || 0} info`],
  ].map(([k, v, col, sub]) => `
    <div class="card"><h3>${esc(k)}</h3><div class="kpi-val sm" style="color:${col}">${esc(v)}</div><div class="kpi-sub">${esc(sub)}</div></div>
  `).join("");

  $("latencyBody").innerHTML = (h.latency_breakdowns || []).map((l) => `<tr>
    <td class="mono muted">${esc(l.ts)}</td>
    <td class="mono">${esc(l.cascade_id)}</td>
    <td class="num"><b>${l.total_ms}</b></td>
    <td class="num muted">${l.hooks_ms}</td>
    <td class="num muted">${l.load_ms}</td>
    <td class="num muted">${l.send_ms}</td>
    <td class="num muted">${l.media_count}</td>
    <td><span class="badge ${l.status === "OK" ? "b-WARM" : "b-err"}">${esc(l.status)}</span></td>
  </tr>`).join("") || `<tr><td colspan="8" class="muted">No send-latency lines in current LS log.</td></tr>`;

  $("endpointsRow").innerHTML = Object.entries(h.endpoints || {}).map(([ep, n]) =>
    `<span class="pill info">${esc(ep)}: ${n}</span>`
  ).join("");

  const warns = [
    ...(h.top_ls_warnings || []).map((w) => ({ src: "LS", ...w })),
    ...(h.top_main_warnings || []).map((w) => ({ src: "MAIN", ...w })),
  ];
  $("warningsList").innerHTML = warns.map((w) => `
    <div style="display:flex;justify-content:space-between;gap:8px;padding:5px 6px;border-bottom:1px solid #1c2433;font-size:11.5px;">
      <span class="mono" style="word-break:break-word;"><span class="badge b-SWITCH">${w.src}</span> ${esc(w.msg)}</span>
      <span class="pill">${w.count}×</span>
    </div>
  `).join("") || `<div class="muted">No warnings or errors captured.</div>`;
}

function renderLogs() {
  $("logBox").innerHTML = (state.logs || []).map((l) => `
    <div class="log-line ${esc(l.level)}">
      <span class="muted">${esc(l.ts)}</span>
      <span>${esc(l.source.toUpperCase())}</span>
      <span>${esc(l.level.toUpperCase())}</span>
      <span style="word-break:break-word;">${l.component ? `<span class="muted">[${esc(l.component)}]</span> ` : ""}${esc(l.msg)}</span>
    </div>
  `).join("") || `<div class="muted" style="padding:18px;">No matching log lines.</div>`;
}

function switchTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === "view-" + tab));
  renderActiveTab();
  if (tab === "logs") fetchLogs();
}

function closeModals() {
  $("handoffModal").classList.remove("open");
  $("weightsModal").classList.remove("open");
}

function debounce(fn, ms) {
  let timer;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

// Wire controls
document.querySelectorAll(".tab").forEach((b) => { b.onclick = () => switchTab(b.dataset.tab); });
document.querySelectorAll("#windowSeg button").forEach((b) => {
  b.onclick = () => {
    state.win = b.dataset.win;
    document.querySelectorAll("#windowSeg button").forEach((x) => x.classList.toggle("active", x === b));
    fetchAll(false);
  };
});
$("pauseBtn").onclick = () => {
  state.paused = !state.paused;
  $("pauseBtn").textContent = state.paused ? "Resume" : "Pause";
  $("pauseBtn").classList.toggle("active", state.paused);
  $("liveDot").className = state.paused ? "dot paused" : "dot";
};
$("refreshBtn").onclick = async () => {
  try {
    await fetch("/api/refresh", { method: "POST" });
    await fetchAll(state.tab === "logs");
  } catch {
    showToast("Refresh failed");
  }
};
$("convSelect").onchange = (e) => {
  state.selectedCid = e.target.value;
  state.followLatest = false;
  $("followLatest").checked = false;
  fetchAll(false);
};
$("followLatest").onchange = (e) => {
  state.followLatest = e.target.checked;
  if (state.followLatest) fetchAll(false);
};
$("exclSubChk").onchange = (e) => {
  state.excludeSub = e.target.checked;
  fetchAll(false);
};
$("weightsBtn").onclick = openWeightsModal;
$("quotaEditInlineBtn").onclick = openWeightsModal;
$("wCloseBtn").onclick = () => $("weightsModal").classList.remove("open");
$("weightsModal").onclick = (e) => { if (e.target === $("weightsModal")) $("weightsModal").classList.remove("open"); };
$("wSaveBtn").onclick = saveWeights;
$("wResetBtn").onclick = async () => {
  try {
    const res = await fetch("/api/weights/reset", { method: "POST" });
    if (!res.ok) throw new Error("reset failed");
    state.weightsData = await res.json();
    renderWeightsModal(state.weightsData);
    showToast("Reset to default weights");
    fetchAll(false);
  } catch {
    showToast("Reset failed");
  }
};
document.querySelectorAll("#attrModeSeg button").forEach((b) => {
  b.onclick = () => {
    state.attrMode = b.dataset.mode;
    document.querySelectorAll("#attrModeSeg button").forEach((x) => x.classList.toggle("active", x === b));
    renderOverview();
  };
});
document.querySelectorAll("#dailyModeSeg button").forEach((b) => {
  b.onclick = () => {
    state.dailyMode = b.dataset.mode;
    document.querySelectorAll("#dailyModeSeg button").forEach((x) => x.classList.toggle("active", x === b));
    renderDailyChart(state.metrics && state.metrics.daily_trend);
  };
});
$("exportJsonBtn").onclick = () => {
  const excl = state.excludeSub ? "1" : "0";
  window.location.href = `/api/export.json?window=${encodeURIComponent(state.win)}&exclude_sub=${excl}`;
};
$("liveHandoffBtn").onclick = () => openHandoff(state.selectedCid || (state.conv && state.conv.cid));
$("liveCsvBtn").onclick = () => {
  const cid = state.selectedCid || (state.conv && state.conv.cid);
  if (cid) window.location.href = `/api/conversation/${encodeURIComponent(cid)}/export.csv`;
};
$("hoCloseBtn").onclick = () => $("handoffModal").classList.remove("open");
$("handoffModal").onclick = (e) => { if (e.target === $("handoffModal")) $("handoffModal").classList.remove("open"); };
$("hoMaxChars").onchange = () => { if (state.handoffCid) openHandoff(state.handoffCid); };
$("hoCopyBtn").onclick = async () => {
  const txt = $("hoText").value;
  try {
    await navigator.clipboard.writeText(txt);
    showToast("Handoff prompt copied!");
  } catch {
    $("hoText").select();
    document.execCommand("copy");
    showToast("Handoff prompt copied!");
  }
};
$("hoDownloadBtn").onclick = () => {
  if (!state.handoffData) return;
  const blob = new Blob([state.handoffData.prompt], { type: "text/markdown;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `handoff-${state.handoffData.short_id}.md`;
  a.click();
  URL.revokeObjectURL(a.href);
};

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeModals();
    return;
  }
  if (e.target.matches("input, textarea, select")) return;
  if (e.key === "1") switchTab("live");
  else if (e.key === "2") switchTab("overview");
  else if (e.key === "3") switchTab("models");
  else if (e.key === "4") switchTab("convs");
  else if (e.key === "5") switchTab("logs");
  else if (e.key === "r" || e.key === "R") $("refreshBtn").click();
  else if (e.key === "p" || e.key === "P") $("pauseBtn").click();
  else if (e.key === "w" || e.key === "W") openWeightsModal();
});

$("convSearch").oninput = renderConversations;
$("convModeFilter").onchange = renderConversations;
$("logSource").onchange = fetchLogs;
$("logLevel").onchange = fetchLogs;
$("logSearch").oninput = debounce(fetchLogs, 200);

document.querySelectorAll("#modelsTable th.sort").forEach((th) => {
  th.onclick = () => {
    const k = th.dataset.k;
    if (state.sortKey === k) state.sortDir *= -1;
    else { state.sortKey = k; state.sortDir = k === "label" || k === "role" ? 1 : -1; }
    renderModels();
  };
});

setInterval(() => {
  if (!state.paused && state.conv && state.tab === "live") {
    state.conv.idle_s += 1;
    renderWarmthPill(state.conv);
  }
}, 1000);

fetchAll(false);
connectSSE();
