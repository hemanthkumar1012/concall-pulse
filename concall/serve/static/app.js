// Concall Pulse UI. Plain JS, no build step.
// Everything that comes from a PDF or the LLM goes through esc() before it touches the DOM.
(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const state = {
    companies: [],
    selected: null,
    summaryId: null,
    summary: null,
    tab: "overview",
    view: "summary",          // summary | filings | search
    lastSeq: 0,
    feedCount: 0,
    wsRetry: 0,
    loadedAt: Date.now(),
  };

  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtTime = (iso) => { try { return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }); } catch { return ""; } };
  const fmtDate = (iso) => { if (!iso) return "-"; try { return new Date(iso).toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" }); } catch { return iso; } };
  const toneText = (t) => (t || "neutral").replace("_", " ");
  const safeUrl = (u) => (/^https?:\/\//i.test(u || "") ? u : null);
  const local = {
    get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private mode etc. */ } },
  };

  // On a public deployment, actions that write or spend the Gemini quota (Ask, Backfill, Retry, webhooks)
  // need the admin key; browsing, search and summaries stay open. The key is kept in this browser only.
  const ADMIN_KEY = "concall.adminKey";
  async function api(path, opts, retried) {
    const key = local.get(ADMIN_KEY, "");
    const req = { ...(opts || {}) };
    if (key) req.headers = { ...(req.headers || {}), "X-Admin-Token": key };
    const res = await fetch(path, req);
    if (res.status === 401) {
      let body = {};
      try { body = await res.clone().json(); } catch { /* not JSON */ }
      if (body.admin_required) {
        if (retried) local.set(ADMIN_KEY, "");
        const entered = window.prompt(`${retried ? "That key did not work. " : ""}This action needs the admin key. Enter it to continue:`, "");
        if (entered && entered.trim()) {
          local.set(ADMIN_KEY, entered.trim());
          return api(path, opts, true);
        }
        throw new Error("This action needs the admin key. Browsing, search and the summaries are open to everyone.");
      }
    }
    if (res.status === 403) {
      let body = {};
      try { body = await res.clone().json(); } catch { /* not JSON */ }
      if (body.admin_required) throw new Error(body.error);
    }
    if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
    return (res.headers.get("content-type") || "").includes("json") ? res.json() : res.text();
  }

  // wrap query terms in <mark>; text is escaped first and terms are plain words, so this stays safe
  function highlight(text, terms) {
    let out = esc(text);
    (terms || []).filter((t) => /^[a-z0-9.]+$/i.test(t)).forEach((t) => {
      out = out.replace(new RegExp(`\\b(${t.replace(".", "\\.")}\\w*)`, "gi"), "<mark>$1</mark>");
    });
    return out;
  }

  let refreshTimer = null;
  const refreshCompaniesSoon = () => { clearTimeout(refreshTimer); refreshTimer = setTimeout(loadCompanies, 600); };

  // --- companies ---

  async function loadCompanies() {
    try {
      state.companies = await api("/api/companies");
      renderCompanies();
      if (!state.selected && state.view === "summary") {
        const first = state.companies.find((c) => c.latest);
        if (first) selectCompany(first.key);
      }
    } catch (e) { console.warn("companies", e); }
  }

  function renderCompanies() {
    const q = ($("#search").value || "").toLowerCase();
    const list = state.companies.filter((c) => !q || [c.key, c.name, c.sector, c.nse_symbol, c.bse_code].join(" ").toLowerCase().includes(q));
    $("#company-list").innerHTML = list.map((c) => {
      const l = c.latest;
      const badges = [];
      if (c.processing) badges.push('<span class="badge processing">processing…</span>');
      if (c.awaiting_transcript) badges.push('<span class="badge awaiting">audio filed · transcript awaited</span>');
      if (l && l.provisional) badges.push('<span class="badge provisional">provisional</span>');
      if (l) badges.push(`<span class="badge">${esc(l.period_label || "")}</span>`);
      if (c.summaries > 1) badges.push(`<span class="badge">${c.summaries} calls</span>`);
      return `<div class="company ${state.selected === c.key ? "active" : ""}" data-key="${esc(c.key)}">
        <div class="name"><span>${esc(c.name)}</span>${l ? `<span class="tone-dot tone-${esc(l.tone_label)}" title="tone: ${esc(toneText(l.tone_label))}"></span>` : ""}</div>
        <div class="meta">${esc(c.nse_symbol || c.key)}${c.bse_code ? " · " + esc(c.bse_code) : ""}${c.sector ? " · " + esc(c.sector) : ""}</div>
        <div class="meta">${l ? "Call " + esc(fmtDate(l.call_date)) : "No summary yet"}</div>
        <div class="badges">${badges.join("")}</div>
      </div>`;
    }).join("") || '<div class="company muted">No companies</div>';
  }

  async function selectCompany(key) {
    state.selected = key;
    state.view = "summary";
    renderCompanies();
    const c = state.companies.find((x) => x.key === key);
    if (c && c.latest) await loadSummary(c.latest.id);
    else renderEmptyCompany(c || { key });
  }

  function renderEmptyCompany(c) {
    const why = c.awaiting_transcript ? "The audio recording is filed; the transcript is awaited (SEBI allows 5 working days)."
      : c.processing ? "A filing is being processed right now." : "Waiting for the next concall. Use Backfill to fetch past calls.";
    $("#main").innerHTML = `<div class="empty"><h2>${esc(c.name || c.key)}</h2><p>No summary yet. ${why}</p></div>`;
  }

  // --- one summary ---

  async function loadSummary(id) {
    try {
      state.summary = await api(`/api/summaries/${id}`);
      state.summaryId = id;
      state.view = "summary";
      if (state.tab === "changes" && !state.summary.comparison) state.tab = "overview";
      renderSummary();
    } catch (e) {
      $("#main").innerHTML = `<div class="empty"><h2>Could not load summary</h2><p>${esc(e.message)}</p></div>`;
    }
  }

  const evidenceHtml = (evs) => (evs || []).map((e) =>
    `<div class="ev">“${esc(e.quote)}”${e.speaker ? ` <b>${esc(e.speaker)}</b>` : ""}${e.turn != null ? ` <span class="muted">[T${esc(e.turn)}]</span>` : ""}</div>`).join("");

  const items = (arr, fmt) => (arr && arr.length)
    ? `<ul class="items">${arr.map((it) => `<li title="click for the source quote">${fmt(it)}${evidenceHtml(it.evidence)}</li>`).join("")}</ul>`
    : '<p class="muted">Nothing on this in the call.</p>';

  function renderSummary() {
    const s = state.summary;
    if (!s) return;
    const id = state.summaryId;
    const t = s.tone || {};
    const q = s.quality || {};
    const others = ((s._meta || {}).other_calls || []);
    const sources = (s.sources || []).map((r) => safeUrl(r.url) ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.exchange)} filing</a>` : esc(r.exchange)).join(" · ");
    const tabs = [["overview", "Overview"], ["metrics", `Numbers (${(s.key_metrics || []).length})`], ["qa", `Q&A (${(s.notable_qa || []).length})`]];
    if (s.comparison) tabs.push(["changes", `What changed (${(s.comparison.changes || []).length})`]);
    tabs.push(["tone", "Tone & quality"], ["json", "JSON"]);
    $("#main").innerHTML = `
      <div class="sum-head">
        <div>
          <h1>${esc(s.company)} <span class="muted">· ${esc(s.quarter || "")}</span></h1>
          <div class="muted">${esc(s.nse_symbol || "")}${s.scrip_code ? " / BSE " + esc(s.scrip_code) : ""}${s.sector ? " · " + esc(s.sector) : ""} · call ${esc(fmtDate(s.call_date))} · ${sources}</div>
          <div class="pills">
            ${s.provisional ? '<span class="pill provisional" title="built from an audio transcription; replaced when the transcript is filed">provisional · from audio</span>' : ""}
            <span class="pill tone-pill ${esc(t.label)}">tone: ${esc(toneText(t.label))} (${Number(t.score || 0).toFixed(2)})</span>
            <span class="pill" title="share of extracted facts whose quotes and numbers were found in the transcript">grounding ${Math.round((q.grounding_rate || 0) * 100)}%</span>
            <span class="pill">${q.pages ? esc(q.pages) + " pages · " : ""}${Number(q.words || 0).toLocaleString()} words</span>
            ${q.ocr_used ? '<span class="pill">OCR used</span>' : ""}
          </div>
          ${others.length ? `<div class="calls"><span class="muted">Other calls:</span>${others.map((o) => `<a class="btn ghost small" data-summary="${esc(o.id)}">${esc(o.period_label || fmtDate(o.call_date))}${o.provisional ? " (prov.)" : ""}</a>`).join("")}</div>` : ""}
        </div>
        <div class="downloads">
          <a class="btn ghost small" href="/api/summaries/${id}" target="_blank">JSON</a>
          <a class="btn ghost small" href="/api/summaries/${id}?format=v1" target="_blank">JSON (v1 schema)</a>
          <a class="btn ghost small" href="/api/summaries/${id}?format=md" target="_blank">Markdown</a>
          <a class="btn ghost small" href="/api/summaries/${id}/transcript" target="_blank">Transcript</a>
          ${s.provisional ? "" : `<a class="btn ghost small" href="/api/summaries/${id}/pdf" target="_blank">PDF</a>`}
        </div>
      </div>
      <div class="tabs">${tabs.map(([k, label]) => `<div class="tab ${state.tab === k ? "active" : ""}" data-tab="${k}">${esc(label)}</div>`).join("")}</div>
      <div id="tab-body">${renderTab(s)}</div>`;
  }

  function renderTab(s) {
    switch (state.tab) {
      case "metrics": return metricsTab(s);
      case "qa": return qaTab(s);
      case "changes": return changesTab(s);
      case "tone": return toneTab(s);
      case "json": return `<pre class="json">${esc(JSON.stringify(s, null, 2))}</pre>`;
      default: return overviewTab(s);
    }
  }

  function overviewTab(s) {
    const g = (x) => esc(x.text) + ([x.target, x.timeframe].some(Boolean) ? ` <span class="muted">(${esc([x.target, x.timeframe].filter(Boolean).join(" · "))})</span>` : "");
    return `
      <div class="card tldr"><h3>TL;DR</h3>${items(s.tldr, (i) => esc(i.text))}</div>
      <div class="grid2">
        <div class="card"><h3>Management commentary</h3>${items(s.management_commentary, (i) => esc(i.text))}</div>
        <div class="card"><h3>Guidance & outlook</h3>${items(s.guidance, g)}</div>
      </div>
      <div class="grid2">
        <div class="card"><h3>Segment / vertical performance</h3>${items(s.segment_performance, (x) => `<span class="seg"><b>${esc(x.segment)}</b>: ${esc(x.notes)}</span>`)}</div>
        <div class="card"><h3>Risks & concerns</h3>${items(s.risks, (i) => esc(i.text))}</div>
      </div>`;
  }

  function metricsTab(s) {
    if (!(s.key_metrics || []).length) return '<p class="muted">No numbers extracted.</p>';
    return `<div class="card"><table><thead><tr><th>Metric</th><th>Value</th><th>Period</th><th>Change</th><th>Context</th></tr></thead><tbody>
      ${s.key_metrics.map((m) => `<tr class="metric-row" title="click for the source quote"><td>${esc(m.metric)}${evidenceHtml(m.evidence)}</td><td class="value">${esc(m.value)}</td><td>${esc(m.period || "")}</td><td>${esc(m.change || "")}</td><td>${esc(m.context || "")}</td></tr>`).join("")}
    </tbody></table></div>`;
  }

  function qaTab(s) {
    if (!(s.notable_qa || []).length) return '<p class="muted">No Q&A extracted.</p>';
    return `<div class="card">${s.notable_qa.map((x) => `<div class="qa" title="click for the source quotes">
      <div class="q">Q: ${esc(x.question)}</div>
      <div class="who">${esc([x.asked_by, x.firm].filter(Boolean).join(", ") || "Analyst")}${x.answered_by ? " → answered by " + esc(x.answered_by) : ""}</div>
      <div>A: ${esc(x.answer)}</div>${evidenceHtml(x.evidence)}</div>`).join("")}</div>`;
  }

  function changesTab(s) {
    const c = s.comparison;
    const t = c.tone || {};
    const delta = Number(t.delta || 0);
    const changes = (c.changes || []).map((ch) => `<li class="qa" title="click for the source quotes">
        <span class="kind kind-${esc(ch.kind)}">${esc(ch.kind)}</span><b>${esc(ch.topic || "")}</b>
        <div style="margin-top:4px">${esc(ch.text)}</div>
        ${(ch.current_evidence || []).length ? `<div class="ev"><b>${esc(s.quarter)}:</b> “${esc(ch.current_evidence[0].quote)}”</div>` : ""}
        ${(ch.previous_evidence || []).length ? `<div class="ev"><b>${esc(c.previous_quarter)}:</b> “${esc(ch.previous_evidence[0].quote)}”</div>` : ""}
      </li>`).join("");
    const metrics = (c.metrics || []).map((m) => `<tr><td>${esc(m.metric)}</td><td>${esc(m.previous)}</td><td class="value">${esc(m.current)}</td></tr>`).join("");
    return `<div class="grid2">
        <div class="card"><h3>Compared with ${esc(c.previous_quarter || "the previous call")}</h3>
          <div class="kv">
            <div>Tone then</div><div>${esc(toneText((t.previous || {}).label))} (${Number((t.previous || {}).score || 0).toFixed(2)})</div>
            <div>Tone now</div><div>${esc(toneText((t.current || {}).label))} (${Number((t.current || {}).score || 0).toFixed(2)})</div>
            <div>Movement</div><div style="color:var(${delta > 0.05 ? "--pos" : delta < -0.05 ? "--neg" : "--muted"})">${delta > 0 ? "+" : ""}${delta.toFixed(2)}</div>
            <div>Previous call</div><div>${esc(fmtDate(c.previous_call_date))}</div>
          </div>
        </div>
        <div class="card"><h3>Same metric, both calls</h3>${metrics ? `<table><thead><tr><th>Metric</th><th>${esc(c.previous_quarter)}</th><th>${esc(s.quarter)}</th></tr></thead><tbody>${metrics}</tbody></table>` : '<p class="muted">No metric was called out on both calls.</p>'}</div>
      </div>
      <div class="card"><h3>What changed</h3>${changes ? `<ul style="list-style:none;padding:0;margin:0">${changes}</ul>` : '<p class="muted">Nothing material changed, or the comparison needs the LLM.</p>'}
        ${c.dropped ? `<p class="muted">${esc(c.dropped)} suggested change(s) were dropped because their numbers were not in either call.</p>` : ""}</div>`;
  }

  function toneTab(s) {
    const t = s.tone || {};
    const q = s.quality || {};
    const lx = t.lexicon || {};
    const pct = Math.round(((Number(t.score || 0) + 1) / 2) * 100);
    const people = (list, f) => esc((list || []).map(f).join("; ") || "-");
    return `<div class="grid2">
      <div class="card"><h3>Management tone</h3>
        <div><b>${esc(toneText(t.label))}</b> · blended score ${Number(t.score || 0).toFixed(2)} (−1 … +1)</div>
        <div class="meter"><span style="width:${pct}%"></span></div>
        ${t.rationale ? `<p>${esc(t.rationale)}</p>` : ""}
        ${t.shift_in_qa ? `<p><b>Under questioning:</b> ${esc(t.shift_in_qa)}</p>` : ""}
        <div class="kv">
          <div>LLM label / score</div><div>${esc(t.llm_label || "-")} / ${esc(t.llm_score ?? "-")}</div>
          <div>Lexicon: prepared remarks</div><div>${esc(lx.prepared_remarks ?? "-")}</div>
          <div>Lexicon: Q&amp;A answers</div><div>${esc(lx.qa_answers ?? "-")}</div>
          <div>Hedging per 1,000 words</div><div>${esc(lx.hedging_per_1k_words ?? "-")}</div>
        </div>${evidenceHtml(t.evidence).replaceAll('class="ev"', 'class="ev" style="display:block"')}
      </div>
      <div class="card"><h3>Grounding & processing</h3>
        <div class="kv">
          <div>Facts extracted</div><div>${esc(q.facts_extracted)}</div>
          <div>Facts verified</div><div>${esc(q.facts_verified)} (${Math.round((q.grounding_rate || 0) * 100)}%)</div>
          <div>Facts rejected</div><div>${esc(q.facts_rejected)}</div>
          <div>Summary items</div><div>${esc(q.final_items)} (${esc(q.final_items_dropped)} dropped by final check)</div>
          <div>Chunks / reduce</div><div>${esc(q.chunks)} / ${esc(q.reduce_strategy)}</div>
          <div>Speaker turns</div><div>${esc(q.speaker_turns)}</div>
          <div>OCR</div><div>${q.ocr_used ? "pages " + esc((q.ocr_pages || []).join(", ")) : "not needed"}</div>
          <div>LLM calls</div><div>${esc(q.llm_calls)} · ${esc(Object.values(q.models || {}).join(", "))}</div>
          <div>Processing time</div><div>${esc(q.processing_seconds)} s</div>
        </div>
        ${(q.warnings || []).length ? `<p class="muted">Warnings: ${esc(q.warnings.join("; "))}</p>` : ""}
      </div>
    </div>
    <div class="card"><h3>Participants</h3>
      <p><b>Management:</b> ${people((s.participants || {}).management, (p) => p.name + (p.designation ? ` (${p.designation})` : ""))}</p>
      <p><b>Analysts:</b> ${people((s.participants || {}).analysts, (p) => p.name + (p.firm ? ` (${p.firm})` : ""))}</p>
    </div>`;
  }

  // --- search & ask ---

  async function showSearch(query) {
    state.view = "search";
    $("#main").innerHTML = `<div class="sum-head"><div><h1>Search</h1><div class="muted">Keyword + semantic search over every call · “${esc(query)}”</div></div>
      <div><button class="btn" id="ask-btn">Ask Gemini</button></div></div>
      <div id="answer"></div><div class="card" id="hits" style="margin-top:14px"><p class="muted">Searching…</p></div>`;
    $("#ask-btn").onclick = () => runAsk(query);
    try {
      const res = await api(`/api/search?q=${encodeURIComponent(query)}&limit=15`);
      $("#hits").innerHTML = res.hits.length ? `<h3>Matching passages</h3>` + res.hits.map((h) => `<div class="hit">
          <div class="where"><a data-summary="${esc(h.summary_id)}">${esc(h.company_key)} · ${esc(h.period_label || "")}</a> · ${esc(h.speaker || "")} (${esc(h.role || "")}) · <span title="which ranker found it">${esc((h.matched_by || []).join(" + "))}</span></div>
          <div>${highlight(h.text, h.terms)}</div></div>`).join("")
        : '<p class="muted">Nothing found. Try other words.</p>';
    } catch (e) { $("#hits").innerHTML = `<p class="muted">${esc(e.message)}</p>`; }
  }

  async function runAsk(question) {
    $("#answer").innerHTML = '<div class="card"><p class="muted">Reading the matching passages…</p></div>';
    try {
      const res = await api("/api/ask", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question }) });
      const points = (res.answer || []).map((p) => `<li>${esc(p.text)} ${(p.citations || []).map((c) =>
        `<span class="cite" data-summary="${esc(c.summary_id)}" title="${esc(c.quote.slice(0, 300))}">[${esc(c.company_key)} ${esc(c.period_label || "")}, ${esc(c.speaker || "")}]</span>`).join("")}</li>`).join("");
      $("#answer").innerHTML = `<div class="card tldr"><h3>Answer</h3>${points ? `<ul class="answer">${points}</ul>` : `<p class="muted">${esc(res.note || "The calls we have do not answer that.")}</p>`}
        ${res.dropped ? `<p class="muted">${esc(res.dropped)} point(s) dropped: their numbers or citations did not check out.</p>` : ""}</div>`;
    } catch (e) { $("#answer").innerHTML = `<div class="card"><p class="muted">${esc(e.message)}</p></div>`; }
  }

  // --- filings ---

  async function showFilings() {
    state.view = "filings";
    try {
      const rows = await api("/api/filings?limit=200");
      $("#main").innerHTML = `<div class="sum-head"><div><h1>Concall filings</h1><div class="muted">Analyst-meet filings seen on NSE and BSE and what the pipeline did with each.</div></div></div>
        <div class="card" style="margin-top:16px"><table><thead><tr><th>Filed</th><th>Exch.</th><th>Company</th><th>Subject</th><th>Kind</th><th>Status</th><th></th></tr></thead><tbody>
        ${rows.map((r) => `<tr><td>${esc(fmtDate(r.filed_at))} <span class="muted">${esc(fmtTime(r.filed_at))}</span></td><td>${esc(r.source)}</td><td>${esc(r.company_key || r.company_name)}</td>
          <td>${safeUrl(r.attachment_url) ? `<a href="${esc(r.attachment_url)}" target="_blank" rel="noopener">${esc((r.subject || "").slice(0, 90))}</a>` : esc((r.subject || "").slice(0, 90))}
            ${r.last_error ? `<div class="muted" style="font-size:11px">${esc(r.last_error.slice(0, 140))}</div>` : ""}</td>
          <td class="muted">${esc(r.kind)}</td><td><span class="status-pill st-${esc(r.status)}">${esc(r.status)}</span></td>
          <td>${["failed", "skipped"].includes(r.status) ? `<button class="btn ghost small" data-retry="${esc(r.id)}">Retry</button>` : ""}</td></tr>`).join("") || '<tr><td colspan="7" class="muted">No concall filings seen yet.</td></tr>'}
        </tbody></table></div>`;
    } catch (e) { $("#main").innerHTML = `<div class="empty"><p>${esc(e.message)}</p></div>`; }
  }

  // --- live feed ---

  const FEED = {
    "summary.ready": (e) => ["summary", `${e.data.provisional ? "Provisional summary" : "Summary ready"}: <b>${esc(e.data.company)}</b> ${esc(e.data.quarter || "")} · tone ${esc(toneText(e.data.tone))}`],
    "summary.compared": (e) => ["summary", `<b>${esc(e.company)}</b> ${esc(e.data.quarter)} vs ${esc(e.data.previous_quarter)}: ${esc(e.data.changes)} change(s)`],
    "filing.detected": (e) => ["detected", `${esc(e.data.source)} filing detected: <b>${esc(e.company || e.data.company)}</b> · ${esc((e.data.subject || "").slice(0, 70))}`],
    "filing.duplicate": (e) => ["", `${esc(e.data.source)} duplicate of ${esc(e.data.duplicate_of)} (${esc(e.data.reason)})`],
    "transcript.pending": (e) => ["pending", `<b>${esc(e.company)}</b>: audio filed, transcript awaited (due ${esc(fmtDate(e.data.due_by))})`],
    "transcript.overdue": (e) => ["failed", `<b>${esc(e.company)}</b>: transcript overdue`],
    "transcript.resolved": (e) => ["summary", `<b>${esc(e.company)}</b>: awaited transcript arrived`],
    "pipeline.status": (e) => [e.data.status === "failed" ? "failed" : e.data.status === "retry" ? "retry" : "", `${esc(e.company || "")}: ${esc(e.data.status)}${e.data.error ? " · " + esc(String(e.data.error).slice(0, 80)) : ""}`],
    "backfill.progress": (e) => ["", `Backfill ${esc(e.data.company)}: ${esc(e.data.queued)} queued (${esc(e.data.rows)} rows)`],
    "backfill.done": (e) => ["summary", `Backfill finished: ${esc(e.data.queued)} filings queued`],
    "service.started": (e) => ["", `Service started (${esc((e.data.sources || []).join(", ") || "no sources")}${e.data.demo ? ", demo mode" : ""})`],
  };

  function pushFeed(evt) {
    const f = FEED[evt.type];
    if (!f) return;
    const [cls, html] = f(evt);
    const li = document.createElement("li");
    li.className = cls;
    li.innerHTML = `<div class="t">${esc(fmtTime(evt.ts))} · ${esc(evt.type)}</div><div>${html}</div>`;
    const list = $("#feed");
    list.prepend(li);
    while (list.children.length > 150) list.lastChild.remove();
    state.feedCount += 1;
    $("#feed-count").textContent = `${state.feedCount} events`;
  }

  function toast(html, onClick) {
    const el = document.createElement("div");
    el.className = "toast";
    el.innerHTML = html;
    el.onclick = () => { if (onClick) onClick(); el.remove(); };
    $("#toasts").appendChild(el);
    setTimeout(() => el.remove(), 9000);
  }

  function handleEvent(evt, isReplay) {
    if (evt.seq) {
      if (evt.seq <= state.lastSeq && !isReplay) return;  // delivery is at-least-once
      state.lastSeq = Math.max(state.lastSeq, evt.seq);
      local.set("concall.lastSeq", state.lastSeq);
    }
    pushFeed(evt);
    // events from before the page was opened only go to the feed, no toasts or jumping around
    if (isReplay || new Date(evt.ts).getTime() < state.loadedAt - 5000) return;
    if (evt.type === "summary.ready") {
      refreshCompaniesSoon();
      const open = () => { state.selected = evt.company; state.tab = "overview"; loadSummary(evt.data.summary_id).then(renderCompanies); };
      toast(`<b>${evt.data.provisional ? "Provisional summary" : "New summary"}</b><br>${esc(evt.data.company)} ${esc(evt.data.quarter || "")} · tone ${esc(toneText(evt.data.tone))}`, open);
      if (state.view === "summary" && (!state.selected || state.selected === evt.company)) open();
    } else if (evt.type === "summary.compared") {
      if (state.view === "summary" && state.summaryId === evt.data.summary_id) loadSummary(evt.data.summary_id);
    } else if (["filing.detected", "pipeline.status", "transcript.pending", "transcript.resolved"].includes(evt.type)) {
      refreshCompaniesSoon();
      if (state.view === "filings") showFilings();
    }
  }

  // if a proxy blocks WebSockets, read the same event log over REST
  let pollTimer = null;
  function startPolling() {
    if (pollTimer) return;
    setChip("#ws-status", "live (polling)", "wait");
    const tick = async () => {
      try {
        const rows = await api(`/api/events?since=${state.lastSeq}&limit=200`);
        rows.forEach((r) => handleEvent({ seq: r.seq, type: r.type, ts: r.created_at, company: r.company_key, data: r.payload }, false));
      } catch { /* server restarting, try again next tick */ }
    };
    tick();
    pollTimer = setInterval(tick, 5000);
  }
  const stopPolling = () => { clearInterval(pollTimer); pollTimer = null; };

  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const since = Math.max(0, state.lastSeq - 50);  // a bit of history for the feed panel
    let ws;
    try { ws = new WebSocket(`${proto}://${location.host}/ws?since=${since}`); } catch { startPolling(); return; }
    if (!pollTimer) setChip("#ws-status", "connecting…", "wait");
    ws.onopen = () => { state.wsRetry = 0; stopPolling(); setChip("#ws-status", "live", "ok"); };
    ws.onmessage = (m) => {
      let evt; try { evt = JSON.parse(m.data); } catch { return; }
      if (["hello", "heartbeat", "pong"].includes(evt.type)) return;
      handleEvent(evt, !!evt.replay);
    };
    ws.onclose = () => {
      state.wsRetry += 1;
      if (state.wsRetry >= 3) startPolling();
      else setChip("#ws-status", "reconnecting…", "bad");
      setTimeout(connect, Math.min(30000, 1000 * 2 ** state.wsRetry));
    };
  }

  function setChip(sel, text, kind) {
    const el = $(sel);
    el.textContent = text;
    el.className = `chip ${kind ? "chip-" + kind : ""}`;
  }

  async function loadHealth() {
    try {
      const h = await api("/api/health");
      const w = Object.values(h.watcher || {});
      const failing = w.filter((x) => x.consecutive_errors > 0).length;
      if (h.demo_mode) setChip("#watch-status", "demo mode", "wait");
      else if (!w.length) setChip("#watch-status", "watcher starting", "wait");
      else setChip("#watch-status", failing ? `watcher: ${failing} source(s) failing` : `watching ${w.map((x) => x.name.toUpperCase()).join(" + ")}`, failing ? "bad" : "ok");
      setChip("#llm-status", h.llm && h.llm.enabled ? `Gemini · ${h.llm.calls || 0} calls` : "LLM off (no key)", h.llm && h.llm.enabled ? "ok" : "bad");
      const counts = (h.pipeline && h.pipeline.by_status) || {};
      $("#pipeline-counts").innerHTML = ["queued", "running", "retry", "done", "duplicate", "awaiting_transcript", "failed"]
        .filter((k) => counts[k]).map((k) => `<span class="status-pill st-${k}">${k.replace("_", " ")} ${counts[k]}</span>`).join("")
        + (h.search && h.search.passages ? `<span class="status-pill">${h.search.passages} passages indexed</span>` : "");
    } catch { setChip("#watch-status", "server unreachable", "bad"); }
  }

  // --- wiring ---

  document.addEventListener("click", (ev) => {
    const company = ev.target.closest(".company[data-key]");
    if (company) { state.tab = "overview"; selectCompany(company.dataset.key); return; }
    const link = ev.target.closest("[data-summary]");
    if (link) { loadSummary(link.dataset.summary).then(() => { state.selected = state.summary.company_key; renderCompanies(); }); return; }
    const tab = ev.target.closest(".tab[data-tab]");
    if (tab) { state.tab = tab.dataset.tab; renderSummary(); return; }
    const row = ev.target.closest("ul.items li, .qa, .metric-row");
    if (row && !ev.target.closest("a")) {
      if (row.classList.contains("metric-row")) row.querySelectorAll(".ev").forEach((e) => { e.style.display = e.style.display === "block" ? "none" : "block"; });
      else row.classList.toggle("open");
      return;
    }
    const retry = ev.target.closest("[data-retry]");
    if (retry) api(`/api/filings/${retry.dataset.retry}/retry`, { method: "POST" }).then(showFilings)
      .catch((e) => toast(`<b>Retry failed</b><br>${esc(e.message)}`));
  });
  $("#search").addEventListener("input", renderCompanies);
  $("#search-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const q = $("#global-search").value.trim();
    if (q) showSearch(q);
  });
  $("#btn-filings").addEventListener("click", showFilings);
  $("#btn-backfill").addEventListener("click", () => {
    $("#backfill-companies").innerHTML = state.companies.filter((c) => c.watchlist)
      .map((c) => `<label><input type="checkbox" value="${esc(c.key)}" checked> ${esc(c.name)}</label>`).join("");
    $("#backfill-dialog").showModal();
  });
  $("#backfill-form").addEventListener("submit", async (ev) => {
    if (ev.submitter && ev.submitter.value !== "go") return;
    const companies = [...document.querySelectorAll("#backfill-companies input:checked")].map((i) => i.value);
    const days = Number($("#backfill-days").value || 120);
    const calls = Number($("#backfill-calls").value || 0) || null;
    try {
      await api("/api/backfill", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ companies, days, calls }) });
      toast(`<b>Backfill started</b><br>${companies.length} companies, ${days} days`);
    } catch (e) { toast(`<b>Backfill failed</b><br>${esc(e.message)}`); }
  });

  state.lastSeq = local.get("concall.lastSeq", 0);
  loadCompanies();
  loadHealth();
  setInterval(loadHealth, 15000);
  setInterval(loadCompanies, 60000);
  connect();
})();
