// Code Cleanup Agent - front end. All untrusted text (code, file names, model
// output) is inserted with textContent via h(); innerHTML is never used for it.
"use strict";

const state = {
  config: null,
  session: null,
  tab: "dashboard",
  reviewFile: null,
  issueFilters: { category: "", severity: "", file: "", q: "" },
  views: {},          // suggestion id -> "sbs" | "unified"
  fileCache: {},      // path -> text
  poll: null,
};

const CATEGORY_LABELS = {
  duplicate_code: "Duplicate code", repeated_logic: "Repeated logic", complexity: "Complex function",
  long_function: "Long function", deep_nesting: "Deep nesting", unused_import: "Unused import",
  unused_variable: "Unused variable", naming: "Poor naming", error_handling: "Error handling",
  maintainability: "Maintainability", parse_error: "Could not parse",
};

// ------------------------------------------------------------------ helpers
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}
const $ = (id) => document.getElementById(id);
// replaceChildren() stringifies arrays and null; flatten and drop empty values first
const fill = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* non-JSON */ }
  if (!res.ok) throw new Error((data && data.detail) || `Request failed (${res.status})`);
  return data;
}

let toastTimer;
function toast(msg, isErr = false) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast" + (isErr ? " err" : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), isErr ? 7000 : 3500);
}

const sevBadge = (s) => h("span", { class: `badge sev-${s}` }, s);
const riskBadge = (r) => h("span", { class: `badge risk-${r}`, title: "Risk that this change alters behavior" }, `risk: ${r}`);
const catBadge = (c) => h("span", { class: "badge cat" }, CATEGORY_LABELS[c] || c);

function codeBlock(text, startLine = 1, highlight = null) {
  const lines = text.replace(/\n$/, "").split("\n");
  return h("pre", { class: "code" }, lines.map((l, i) => {
    const no = startLine + i;
    const hl = highlight && no >= highlight[0] && no <= highlight[1];
    return h("span", { class: "ln" + (hl ? " hl" : "") }, h("span", { class: "no" }, no), l);
  }));
}

function unifiedBlock(diffText) {
  const lines = diffText.replace(/\n$/, "").split("\n");
  return h("pre", { class: "code" }, lines.map((l) => {
    const cls = l.startsWith("@@") ? "hunk" : l.startsWith("+") && !l.startsWith("+++") ? "add"
      : l.startsWith("-") && !l.startsWith("---") ? "del" : "";
    return h("span", { class: "ln " + cls }, l || " ");
  }));
}

// Split a changed line pair into [prefix, changed middle, suffix] so the edit itself can be highlighted.
function inlineDiff(a, b) {
  let p = 0;
  while (p < a.length && p < b.length && a[p] === b[p]) p++;
  let s = 0;
  while (s < a.length - p && s < b.length - p && a[a.length - 1 - s] === b[b.length - 1 - s]) s++;
  const part = (t) => [t.slice(0, p), t.slice(p, t.length - s), t.slice(t.length - s)];
  return [part(a), part(b)];
}

function lineContent(text, parts) {
  if (!parts || (!parts[1] && !parts[0].trim())) return text;
  return [parts[0], parts[1] ? h("mark", {}, parts[1]) : null, parts[2]];
}

function sideBySide(rows, rightLabel = "Proposed") {
  const grid = h("div", { class: "sbs" },
    h("div", { class: "col-head" }, "Original"), h("div", { class: "col-head" }, rightLabel));
  for (const r of rows) {
    const lcls = r.type === "same" ? "" : r.l === null ? "empty" : "del";
    const rcls = r.type === "same" ? "" : r.r === null ? "empty" : "add";
    let lp = null, rp = null;
    if (r.type === "replace" && r.l !== null && r.r !== null) {
      [lp, rp] = inlineDiff(r.l, r.r);
      // only highlight inside the line when a real part of it is unchanged (indentation doesn't count)
      const indent = Math.min(r.l.length - r.l.trimStart().length, r.r.length - r.r.trimStart().length);
      const common = r.l.length - lp[1].length - indent;
      const size = Math.max(r.l.trim().length, r.r.trim().length, 1);
      if (common < 3 || common < 0.3 * size) lp = rp = null;
    }
    grid.append(
      h("div", { class: `cell left ${lcls}` }, h("span", { class: "no" }, r.l_no ?? ""), r.l === null ? "" : lineContent(r.l, lp)),
      h("div", { class: `cell ${rcls}` }, h("span", { class: "no" }, r.r_no ?? ""), r.r === null ? "" : lineContent(r.r, rp)),
    );
  }
  return grid;
}

// ------------------------------------------------------------------ boot
async function boot() {
  state.config = await api("/api/config");
  renderChips();
  $("limits").textContent =
    `Supported: ${state.config.languages.join(", ")}. Max upload ${state.config.max_upload_mb} MB. ` +
    "Dependency folders (node_modules, vendor, .git, venv...) are skipped automatically.";
  setupUpload();
  document.querySelectorAll(".step").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
  $("newProject").addEventListener("click", () => {
    history.replaceState(null, "", location.pathname);
    location.reload();
  });
  const params = new URLSearchParams(location.search);
  const sid = params.get("p");
  if (["dashboard", "issues", "review", "verify"].includes(params.get("tab"))) state.tab = params.get("tab");
  if (params.get("file")) state.reviewFile = params.get("file");
  if (sid) {
    try { await loadSession(sid); } catch (e) { toast(e.message, true); }
  }
}

function renderChips() {
  const c = state.config;
  fill($("chips"), 
    h("span", { class: "chip " + (c.ai_available ? "on" : "off"), title: c.ai_available ? `Model: ${c.ai_model}` : "Set GROQ_API_KEY (free) or ANTHROPIC_API_KEY on the server to enable" },
      c.ai_available ? `AI refactoring: on (${PROVIDER_NAMES[c.ai_provider] || c.ai_provider})` : "AI refactoring: off (no API key)"),
    h("span", { class: "chip " + (c.test_execution ? "on" : "off"), title: "Running tests executes uploaded code" },
      c.test_execution ? "Test execution: enabled" : "Test execution: disabled"),
  );
}

const PROVIDER_NAMES = { groq: "Groq", anthropic: "Claude" };

// ------------------------------------------------------------------ upload
const PASTE_EXTS = ["py", "js", "ts", "java", "php", "jsx", "tsx", "mjs", "cjs"];

function detectLanguage(code) {
  if (/<\?php\b/.test(code)) return "php";
  if (/^\s*(package\s+[\w.]+;|import\s+java\.)|\b(public|private|protected)\s+(static\s+)?(class|interface|enum|void|int|String|boolean)\b|System\.out\./m.test(code)) return "java";
  if (/^\s*(def\s+\w+\s*\(.*\)\s*(->[^:]+)?:|class\s+\w+(\(.*\))?\s*:\s*$|from\s+[\w.]+\s+import\s|import\s+[\w.]+(\s+as\s+\w+)?\s*$|elif\s|if\s+__name__)/m.test(code)) return "py";
  if (/^\s*(export\s+)?(interface|type)\s+\w+|:\s*(string|number|boolean|any|void|unknown)\b|\bimport\s+type\b|<\w+>\(|\w+\s+as\s+(string|number|any)\b/m.test(code)) return "ts";
  if (/\$\w+\s*=|\bfunction\s+\w+\s*\(\s*\$|->\w+\(/.test(code)) return "php";
  return "js";
}

function pasteFileName() {
  const code = $("pasteCode").value;
  const chosen = $("pasteLang").value;
  const ext = chosen === "auto" ? detectLanguage(code) : chosen;
  let name = $("pasteName").value.trim().replace(/[\\/:*?"<>|]+/g, "_");
  const m = name.match(/\.([A-Za-z0-9]+)$/);
  if (!name) name = "snippet." + ext;
  else if (!m || !PASTE_EXTS.includes(m[1].toLowerCase())) name += "." + ext;
  return name;
}

function setupPaste() {
  const area = $("pasteCode");
  const update = () => {
    const has = area.value.trim().length > 0;
    $("pasteGo").disabled = !has;
    $("pasteReport").disabled = !has;
    $("pasteInfo").textContent = has
      ? `${area.value.split("\n").length} line(s) - will be analyzed as ${pasteFileName()}`
      : "Nothing you paste is executed.";
  };
  ["input", "change"].forEach((ev) => {
    area.addEventListener(ev, update);
    $("pasteLang").addEventListener(ev, update);
    $("pasteName").addEventListener(ev, update);
  });
  // Tab inserts indentation instead of leaving the box
  area.addEventListener("keydown", (e) => {
    if (e.key === "Tab" && !e.shiftKey && !e.ctrlKey && !e.altKey) {
      e.preventDefault();
      area.setRangeText("    ", area.selectionStart, area.selectionEnd, "end");
      update();
    }
  });
  $("pasteGo").addEventListener("click", quickClean);
  $("pasteReport").addEventListener("click", () => {
    const code = area.value;
    if (!code.trim()) return;
    const name = pasteFileName();
    const file = new File([code.endsWith("\n") ? code : code + "\n"], name, { type: "text/plain" });
    upload([[file, name]]);
  });
  update();
}

// ------------------------------------------------------------------ quick clean (pasted code)
async function quickClean() {
  const code = $("pasteCode").value;
  if (!code.trim()) return;
  const btn = $("pasteGo");
  const err = $("uploadError");
  err.hidden = true;
  btn.disabled = true;
  btn.textContent = state.config.ai_available ? "Cleaning with AI..." : "Cleaning...";
  try {
    const r = await api("/api/quick-clean", { method: "POST", body: { code, filename: pasteFileName() } });
    renderQuick(r);
  } catch (e) {
    err.textContent = e.message;
    err.hidden = false;
  } finally {
    btn.disabled = false;
    btn.textContent = "Clean code";
  }
}

function copyText(text, label) {
  navigator.clipboard.writeText(text).then(() => toast(`${label} copied`), () => toast("Could not copy - select the code and copy it manually", true));
}

function downloadText(text, name) {
  const a = h("a", { href: URL.createObjectURL(new Blob([text], { type: "text/plain" })), download: name });
  document.body.append(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
}

function renderQuick(r) {
  const ai = r.mode === "ai";
  const by = ai ? `${PROVIDER_NAMES[r.ai_provider] || "AI"} (${r.ai_model})` : "rule-based fixes";
  const langName = { python: "Python", javascript: "JavaScript", typescript: "TypeScript", java: "Java", php: "PHP" }[r.language] || r.language;
  const nChanged = r.rows.filter((x) => x.type !== "same").length;
  const back = () => { $("quick").hidden = true; $("upload").hidden = false; window.scrollTo({ top: 0 }); };

  const head = h("div", { class: "quick-head" },
    h("div", {},
      h("h2", {}, r.changed ? "Cleaned code" : "No changes needed"),
      h("div", { class: "meta" }, `${langName} - ${r.filename}`, " - cleaned by ", by,
        r.changed ? riskBadge(r.risk) : null),
    ),
    h("div", { class: "quick-actions" },
      r.changed ? h("button", { class: "primary", onclick: () => copyText(r.cleaned, "Cleaned code") }, "Copy cleaned code") : null,
      r.changed ? h("button", { onclick: () => downloadText(r.cleaned, r.filename) }, "Download") : null,
      h("button", { class: "ghost", onclick: back }, "Paste another"),
    ),
  );

  const notices = [];
  if (r.ai_error) notices.push(h("div", { class: "warnbox" }, r.ai_error));
  else if (!ai && state.config && !state.config.ai_available)
    notices.push(h("div", { class: "warnbox" }, "AI is off (no API key), so only safe rule-based fixes were applied."));
  const warn = [...(r.warnings || []), ...(r.risk_notes || [])];
  if (r.changed && warn.length)
    notices.push(h("div", { class: "warnbox" + (r.risk === "high" ? " bad" : "") },
      h("strong", {}, "Check before using:"), h("ul", {}, warn.map((w) => h("li", {}, w)))));

  const diff = r.changed
    ? [h("div", { class: "legend" }, h("span", { class: "l-del" }, "removed / changed"), h("span", { class: "l-add" }, "added / new"),
         h("span", {}, `${nChanged} line(s) differ`)),
       sideBySide(r.rows, "Cleaned")]
    : [h("p", { class: "sub" }, r.summary || "This code already looks clean - nothing worth changing safely."), codeBlock(r.original)];

  const changesCard = r.changed && r.changes.length
    ? h("div", { class: "card" }, h("h3", {}, "What changed and why"), h("ul", {}, r.changes.map((c) => h("li", {}, c))))
    : null;

  const issuesCard = r.issues.length
    ? h("div", { class: "card" }, h("h3", {}, `Problems found in the original (${r.issues.length})`),
        r.issues.map((i) => h("div", { class: "quick-issue" },
          h("span", { class: "ln" }, i.end_line > i.line ? `L${i.line}-${i.end_line}` : `L${i.line}`),
          sevBadge(i.severity),
          h("div", {}, h("strong", {}, i.title), " - ", i.message,
            i.how_fixed ? h("div", { class: "fixnote" }, "Fix: ", i.how_fixed) : null))))
    : null;

  const note = r.changed
    ? h("p", { class: "hint" }, "The code was checked for syntax and for renamed or missing functions, but it was not run. Test it before relying on it.")
    : null;

  fill($("quick"), h("div", { class: "quick" }, head,
    r.summary && r.changed ? h("p", { class: "quick-summary" }, r.summary) : null,
    notices, diff, changesCard, issuesCard, note));
  $("upload").hidden = true;
  $("quick").hidden = false;
  window.scrollTo({ top: 0 });
}

function setupUpload() {
  setupPaste();
  const dz = $("dropzone");
  ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("drag"); }));
  ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("drag"); }));
  dz.addEventListener("drop", (e) => {
    const files = [...e.dataTransfer.files];
    if (files.length) upload(files.map((f) => [f, f.name]));
  });
  $("zipInput").addEventListener("change", (e) => e.target.files.length && upload([[e.target.files[0], e.target.files[0].name]]));
  $("filesInput").addEventListener("change", (e) => upload([...e.target.files].map((f) => [f, f.name])));
  $("folderInput").addEventListener("change", (e) => upload([...e.target.files].map((f) => [f, f.webkitRelativePath || f.name])));
}

function upload(items) {
  if (!items.length) return;
  const err = $("uploadError");
  err.hidden = true;
  const fd = new FormData();
  for (const [file, path] of items) {
    fd.append("files", file, file.name);
    fd.append("paths", path);
  }
  const prog = $("uploadProgress");
  const bar = prog.querySelector(".bar");
  const label = prog.querySelector("span");
  prog.hidden = false;
  bar.style.width = "0%";
  label.textContent = "Uploading...";
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/upload");
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) {
      const pct = Math.round((e.loaded / e.total) * 100);
      bar.style.width = pct + "%";
      label.textContent = pct < 100 ? `Uploading... ${pct}%` : "Extracting and analyzing...";
    }
  };
  xhr.onload = async () => {
    let data = {};
    try { data = JSON.parse(xhr.responseText); } catch { /* ignore */ }
    if (xhr.status !== 200) {
      prog.hidden = true;
      err.textContent = data.detail || `Upload failed (${xhr.status}).`;
      err.hidden = false;
      return;
    }
    history.replaceState(null, "", `?p=${data.session_id}`);
    await loadSession(data.session_id);
    prog.hidden = true;
  };
  xhr.onerror = () => { prog.hidden = true; err.textContent = "Network error during upload."; err.hidden = false; };
  xhr.send(fd);
}

// ------------------------------------------------------------------ session
async function loadSession(sid) {
  state.session = await api(`/api/sessions/${sid}`);
  $("upload").hidden = true;
  $("steps").hidden = false;
  $("projectName").textContent = state.session.name;
  render();
  showTab(state.tab);
  maybePoll();
}

async function refresh() {
  if (!state.session) return;
  state.session = await api(`/api/sessions/${state.session.id}`);
  render();
  maybePoll();
}

function maybePoll() {
  const s = state.session;
  const running = s.ai_job.status === "running" || s.test_job.status === "running";
  if (running && !state.poll) {
    state.poll = setInterval(async () => {
      try {
        const st = await api(`/api/sessions/${s.id}/status`);
        const changed = st.suggestions !== state.session.suggestions.length
          || st.ai_job.status !== state.session.ai_job.status || st.test_job.status !== state.session.test_job.status
          || (st.ai_job.done ?? 0) !== (state.session.ai_job.done ?? 0);
        if (changed) await refresh();
        if (st.ai_job.status !== "running" && st.test_job.status !== "running") {
          clearInterval(state.poll); state.poll = null;
          await refresh();
        }
      } catch (e) { clearInterval(state.poll); state.poll = null; toast(e.message, true); }
    }, 2000);
  }
}

function showTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".step").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".tab").forEach((t) => (t.hidden = t.id !== tab));
  window.scrollTo({ top: 0 });
}

function render() {
  renderDashboard();
  renderIssues();
  renderReview();
  renderVerify();
}

// ------------------------------------------------------------------ dashboard
function metric(value, label, detail) {
  return h("div", { class: "metric" }, h("div", { class: "value" }, value), h("div", { class: "label" }, label),
    detail ? h("div", { class: "detail" }, detail) : null);
}

function renderDashboard() {
  const s = state.session;
  const d = s.dashboard;
  const cats = Object.entries(d.by_category).filter(([, n]) => n > 0).sort((a, b) => b[1] - a[1]);
  const maxCat = Math.max(1, ...cats.map(([, n]) => n));
  const el = $("dashboard");
  fill(el, 
    h("h2", {}, "Analysis results"),
    h("p", { class: "sub" }, `${d.files_scanned} source files and ${d.functions} functions analyzed. Nothing in the upload was executed.`),
    h("div", { class: "metrics" },
      metric(d.files_scanned, "Files scanned", `${d.files_skipped} skipped, ${d.files_excluded} in dependency/build folders`),
      metric(d.total_issues, "Issues detected", `${d.by_severity.high} high · ${d.by_severity.medium} medium · ${d.by_severity.low} low`),
      metric(d.duplicate_blocks, "Duplicate code blocks", `${d.duplicate_copies} copies · ${d.repeated_logic} repeated-logic groups`),
      metric(d.complex_functions, "Complex functions", "too complex, too long or deeply nested"),
      metric(d.unused_imports + d.unused_variables, "Unused imports & variables", `${d.unused_imports} imports · ${d.unused_variables} variables`),
      metric(d.suggestions_total, "Suggested improvements", `${d.suggestions_rule} rule-based · ${d.suggestions_ai} AI · ${d.suggestions_may_break} may affect behavior`),
      metric(d.files_modified, "Files modified", `${d.suggestions_by_status.accepted} accepted change(s) in ${d.files_with_proposals} file(s) with proposals`),
    ),
    aiCard(),
    h("div", { class: "grid2" },
      h("div", { class: "card" }, h("h3", {}, "Issues by type"),
        cats.length ? h("div", { class: "bars" }, cats.map(([c, n]) =>
          h("div", { class: "barrow", style: "cursor:pointer", title: "Show these issues",
            onclick: () => { state.issueFilters = { category: c, severity: "", file: "", q: "" }; renderIssues(); showTab("issues"); } },
            h("span", {}, CATEGORY_LABELS[c] || c),
            h("div", { class: "track" }, h("div", { class: "fill", style: `width:${(n / maxCat) * 100}%` })),
            h("span", { class: "num" }, n)))) : h("p", { class: "sub" }, "No issues found.")),
      h("div", {},
        h("div", { class: "card" }, h("h3", {}, "Files with the most issues"),
          h("ul", { class: "list-plain" }, d.top_files.map((f) =>
            h("li", {}, h("span", { class: "mono" }, f.path), h("span", {}, f.issues))))),
        h("div", { class: "card" }, h("h3", {}, "Languages"),
          h("ul", { class: "list-plain" }, Object.entries(d.languages).map(([l, n]) =>
            h("li", {}, h("span", {}, l), h("span", {}, `${n} file(s)`))))),
        skippedCard(),
      ),
    ),
  );
}

function aiCard() {
  const s = state.session;
  const job = s.ai_job;
  const cfg = state.config;
  const btn = h("button", {
    class: "primary", disabled: !cfg.ai_available || job.status === "running",
    onclick: () => startAI(null),
  }, job.status === "running" ? "Generating..." : `Generate AI refactorings (top ${cfg.ai_max_functions} functions)`);
  const children = [
    h("h3", {}, "AI-powered refactoring"),
    h("p", { class: "sub" }, cfg.ai_available
      ? `${PROVIDER_NAMES[cfg.ai_provider] || "The AI model"} (${cfg.ai_model}) rewrites the functions with the most serious structural issues, one function at a time, keeping names, parameters and behavior. Every proposal is syntax-checked and risk-rated, and nothing is applied until you accept it.`
      : "AI refactoring is off because the server has no API key (set GROQ_API_KEY for a free key, or ANTHROPIC_API_KEY). Rule-based fixes (unused imports) are still available, and every issue includes a plain-language explanation and improvement advice."),
    h("div", { class: "row" }, btn,
      job.status === "running" ? h("span", {}, `${job.done} of ${job.total} functions done${job.current && job.current.length ? " - working on " + job.current.slice(0, 3).join(", ") : ""}`) : null,
      job.status === "done" ? h("span", {}, `Finished: ${job.results.filter((r) => r.outcome === "suggested").length} suggestion(s) created.`) : null,
      job.status === "error" ? h("span", { class: "sev-high" }, job.message) : null),
  ];
  if (job.results && job.results.length) {
    children.push(h("details", { class: "jobresults" }, h("summary", {}, "Per-function results"),
      h("ul", {}, job.results.map((r) => h("li", {},
        h("span", { class: "mono" }, `${r.file} · ${r.function}`), ": ",
        r.outcome === "suggested" ? "suggestion created" : r.outcome === "no_change" ? "no safe improvement found" : r.outcome === "invalid" ? "proposal failed validation" : "error",
        r.detail && r.outcome !== "suggested" ? ` - ${r.detail}` : "")))));
  }
  return h("div", { class: "card ai-card" }, children);
}

function skippedCard() {
  const s = state.session;
  const skipped = [...s.files.filter((f) => f.status !== "analyzed").map((f) => ({ path: f.path, reason: f.reason || f.status })), ...s.skipped];
  const excluded = Object.entries(s.excluded_dirs);
  if (!skipped.length && !excluded.length) return null;
  return h("div", { class: "card" }, h("h3", {}, "Not analyzed"),
    excluded.length ? h("p", { class: "sub" }, "Skipped folders: " + excluded.map(([d, n]) => `${d} (${n} files)`).join(", ") + ". They are copied unchanged into the cleaned ZIP.") : null,
    skipped.length ? h("details", {}, h("summary", {}, `${skipped.length} file(s) skipped`),
      h("ul", { class: "list-plain" }, skipped.slice(0, 300).map((f) => h("li", {}, h("span", { class: "mono" }, f.path), h("span", {}, f.reason || ""))))) : null);
}

async function startAI(functionIds) {
  try {
    await api(`/api/sessions/${state.session.id}/refactor`, { method: "POST", body: { function_ids: functionIds } });
    toast(functionIds ? "AI refactoring started for this function." : "AI refactoring started.");
    await refresh();
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ issues
function renderIssues() {
  const s = state.session;
  const f = state.issueFilters;
  const files = [...new Set(s.issues.map((i) => i.file))].sort();
  const cats = [...new Set(s.issues.map((i) => i.category))];
  const q = f.q.toLowerCase();
  const shown = s.issues.filter((i) =>
    (!f.category || i.category === f.category) && (!f.severity || i.severity === f.severity) && (!f.file || i.file === f.file)
    && (!q || (i.title + i.message + i.file).toLowerCase().includes(q)));
  const groups = {};
  for (const i of shown) (groups[i.file] ||= []).push(i);
  const select = (key, options, label) => h("select", { onchange: (e) => { f[key] = e.target.value; renderIssues(); } },
    h("option", { value: "" }, label), options.map(([v, t]) => h("option", { value: v, selected: f[key] === v }, t)));
  const sugByIssue = {};
  for (const sg of s.suggestions) for (const id of sg.issue_ids) (sugByIssue[id] ||= []).push(sg);

  fill($("issues"), 
    h("h2", {}, "Issues"),
    h("p", { class: "sub" }, "Each issue is explained in plain language with a concrete way to improve it."),
    h("div", { class: "filters" },
      select("category", cats.map((c) => [c, CATEGORY_LABELS[c] || c]), "All types"),
      select("severity", [["high", "High"], ["medium", "Medium"], ["low", "Low"]], "All severities"),
      select("file", files.map((x) => [x, x]), "All files"),
      h("input", { type: "search", placeholder: "Search...", value: f.q, oninput: (e) => { f.q = e.target.value; clearTimeout(renderIssues.t); renderIssues.t = setTimeout(() => { renderIssues(); const inp = document.querySelector("#issues input[type=search]"); inp.focus(); inp.setSelectionRange(inp.value.length, inp.value.length); }, 250); } }),
      h("span", { class: "count" }, `${shown.length} of ${s.issues.length} issues`)),
    shown.length ? h("div", {}, Object.entries(groups).map(([file, items]) => h("div", { class: "file-group" },
      h("h4", {}, file), items.map((i) => issueCard(i, sugByIssue[i.id] || [])))))
      : h("div", { class: "empty-state" }, "No issues match these filters."),
  );
}

function issueCard(i, sugs) {
  const snippet = h("div", { class: "snippet" });
  const fn = i.function_id && state.session.functions.find((f) => f.id === i.function_id);
  const aiTried = fn && state.session.suggestions.some((sg) => sg.source === "ai" && sg.symbol === fn.qualname && sg.file === fn.file);
  return h("div", { class: "issue" },
    h("div", { class: "issue-head" }, sevBadge(i.severity), catBadge(i.category), h("span", { class: "title" }, i.title),
      h("span", { class: "loc" }, `${i.file}:${i.line}${i.end_line !== i.line ? "-" + i.end_line : ""}`)),
    h("p", {}, h("span", { class: "label" }, "What's wrong"), i.message),
    h("p", {}, h("span", { class: "label" }, "How to improve"), i.suggestion),
    i.related && i.related.length ? h("p", {}, h("span", { class: "label" }, "Also found at"),
      i.related.map((r) => `${r.file}:${r.line}-${r.end_line}`).join(", ")) : null,
    h("div", { class: "issue-actions" },
      h("button", { class: "small", onclick: () => toggleSnippet(snippet, i) }, "View code"),
      sugs.length ? h("button", { class: "small", onclick: () => { state.reviewFile = sugs[0].file; renderReview(); showTab("review"); } },
        `Review ${sugs.length} proposed change(s)`) : null,
      fn && !aiTried && state.config.ai_available && i.category !== "unused_import"
        ? h("button", { class: "small", disabled: state.session.ai_job.status === "running", onclick: () => startAI([fn.id]) }, `Refactor '${fn.qualname}' with AI`) : null),
    snippet);
}

async function fileText(path) {
  if (!(path in state.fileCache)) {
    state.fileCache[path] = (await api(`/api/sessions/${state.session.id}/file?path=${encodeURIComponent(path)}`)).text;
  }
  return state.fileCache[path];
}

async function toggleSnippet(container, issue) {
  if (container.firstChild) { container.replaceChildren(); return; }
  try {
    const lines = (await fileText(issue.file)).split("\n");
    const from = Math.max(1, issue.line - 3);
    const to = Math.min(lines.length, Math.max(issue.end_line, issue.line) + 3, from + 80);
    fill(container, codeBlock(lines.slice(from - 1, to).join("\n"), from, [issue.line, issue.end_line]));
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ review
function renderReview() {
  const s = state.session;
  const byFile = {};
  for (const sg of s.suggestions) (byFile[sg.file] ||= []).push(sg);
  const files = Object.keys(byFile).sort();
  const el = $("review");
  if (!files.length) {
    fill(el, h("h2", {}, "Review changes"),
      h("div", { class: "empty-state" }, state.config.ai_available
        ? "No proposed changes yet. Generate AI refactorings from the Dashboard."
        : "No proposed changes. Rule-based fixes found nothing to change, and AI refactoring is not configured."));
    return;
  }
  if (!state.reviewFile || !byFile[state.reviewFile]) state.reviewFile = files[0];
  const current = byFile[state.reviewFile];
  fill(el, 
    h("h2", {}, "Review changes"),
    h("p", { class: "sub" }, "Compare original and proposed code, read why each change was made, and accept or reject it. Accepted changes go into the downloadable project; the original stays untouched."),
    h("div", { class: "review-layout" },
      h("div", { class: "filelist" }, files.map((f) => {
        const items = byFile[f];
        const acc = items.filter((x) => x.status === "accepted").length;
        const pend = items.filter((x) => x.status === "pending").length;
        return h("button", { class: f === state.reviewFile ? "sel" : "", onclick: () => { state.reviewFile = f; renderReview(); } },
          h("span", {}, f), h("span", { class: "counts" },
            pend ? h("span", { class: "pill", title: "pending" }, pend) : null,
            acc ? h("span", { class: "pill acc", title: "accepted" }, `✓${acc}`) : null));
      })),
      h("div", {},
        h("div", { class: "review-toolbar" },
          h("h3", {}, state.reviewFile),
          h("button", { class: "small", onclick: () => bulk("accepted", state.reviewFile, "low") }, "Accept all low-risk in file"),
          h("button", { class: "small danger", onclick: () => bulk("rejected", state.reviewFile) }, "Reject all in file"),
          h("button", { class: "small", onclick: () => showFilePatch(state.reviewFile) }, "File patch (accepted)")),
        h("div", { id: "filePatch" }),
        current.map(suggestionCard)),
    ),
  );
}

function suggestionCard(sg) {
  const view = state.views[sg.id] || "sbs";
  const v = sg.validation || { checks: [], warnings: [] };
  const issues = Object.fromEntries(state.session.issues.map((i) => [i.id, i]));
  const setView = (mode) => { state.views[sg.id] = mode; renderReview(); };
  const statusBtn = (status, label, activeCls) => h("button", {
    class: "small " + (sg.status === status ? activeCls : ""), disabled: sg.status === "invalid",
    onclick: () => review(sg.id, sg.status === status ? "pending" : status),
  }, label);
  return h("div", { class: `sug ${sg.status}` },
    h("div", { class: "sug-head" },
      h("span", { class: "badge src" }, sg.source === "ai" ? "AI" : "Rule"),
      h("span", { class: "title" }, sg.title),
      h("span", { class: "loc" }, `lines ${sg.start_line}-${sg.end_line}`),
      riskBadge(sg.risk),
      h("span", { class: `badge st-${sg.status}` }, sg.status),
      h("div", { class: "actions" },
        statusBtn("accepted", "✓ Accept", "active-accept"),
        statusBtn("rejected", "✕ Reject", "active-reject"))),
    h("div", { class: "sug-body" },
      sg.status === "invalid" ? h("div", { class: "warnbox bad" }, h("strong", {}, "This proposal failed validation and cannot be accepted."),
        h("ul", {}, v.checks.filter((c) => !c.ok).map((c) => h("li", {}, `${c.name}: ${c.detail}`)))) : null,
      sg.may_break && sg.status !== "invalid" ? h("div", { class: "warnbox" },
        h("strong", {}, "⚠ This change could alter existing behavior. Review it carefully" + (state.config.test_execution ? " and run the tests." : ".")),
        sg.risk_notes.length ? h("ul", {}, sg.risk_notes.map((n) => h("li", {}, n))) : null)
        : sg.risk_notes.length ? h("div", { class: "warnbox" }, h("strong", {}, "Notes"), h("ul", {}, sg.risk_notes.map((n) => h("li", {}, n)))) : null,
      h("div", {}, h("strong", {}, "What changed and why: "), sg.summary),
      sg.changes.length ? h("ul", {}, sg.changes.map((c) => h("li", {}, c))) : null,
      sg.explanations.length ? h("details", { open: sg.source === "ai" },
        h("summary", {}, "Issues addressed"),
        h("div", { class: "explain" }, sg.explanations.map((e) => h("div", { class: "item" },
          h("b", {}, issues[e.issue_id] ? issues[e.issue_id].title : e.issue_id),
          h("div", {}, e.explanation), h("div", { class: "sub", style: "margin:0" }, "→ " + e.how_fixed))))) : null,
      h("div", { class: "checks" }, h("span", {}, "Checks:"), v.checks.map((c) =>
        h("span", { class: "check" + (c.ok ? "" : " fail"), title: c.detail }, (c.ok ? "✓ " : "✕ ") + c.name))),
      h("div", { class: "view-toggle" },
        h("button", { class: "small " + (view === "sbs" ? "primary" : ""), onclick: () => setView("sbs") }, "Side by side"),
        h("button", { class: "small " + (view === "unified" ? "primary" : ""), onclick: () => setView("unified") }, "Unified diff")),
      view === "sbs" ? sideBySide(sg.rows) : unifiedBlock(sg.diff || "(no textual change)"),
    ));
}

async function review(id, status) {
  try {
    await api(`/api/sessions/${state.session.id}/suggestions/${id}`, { method: "POST", body: { status } });
    await refresh();
  } catch (e) { toast(e.message, true); }
}

async function bulk(status, file, maxRisk = "high") {
  try {
    const r = await api(`/api/sessions/${state.session.id}/suggestions/bulk`, { method: "POST", body: { status, file, max_risk: maxRisk } });
    toast(`${r.changed} change(s) ${status}` + (r.skipped_conflicts ? `, ${r.skipped_conflicts} skipped (overlapping)` : "") + ".");
    await refresh();
  } catch (e) { toast(e.message, true); }
}

async function showFilePatch(path) {
  const box = $("filePatch");
  if (box.firstChild) { box.replaceChildren(); return; }
  const r = await api(`/api/sessions/${state.session.id}/diff?path=${encodeURIComponent(path)}&mode=accepted`);
  fill(box, h("div", { class: "card" }, h("h3", {}, "Patch for this file (accepted changes)"),
    r.diff ? unifiedBlock(r.diff) : h("p", { class: "sub" }, "No accepted changes in this file yet.")));
}

// ------------------------------------------------------------------ verify & download
function renderVerify() {
  const s = state.session;
  const v = s.verification;
  const d = s.dashboard;
  const job = s.test_job;
  const acceptedRisky = s.suggestions.filter((x) => x.status === "accepted" && x.may_break);
  const titles = { verified: "Verified by tests", unverified: "Not fully verified", pending: "Tests not run yet", stale: "Test results out of date", failed: "Regressions detected" };
  const runnable = s.test_suites.some((t) => t.runnable);
  fill($("verify"), 
    h("h2", {}, "Verify & download"),
    h("p", { class: "sub" }, `${d.suggestions_by_status.accepted} accepted change(s) across ${d.files_modified} file(s). The cleaned project is a new ZIP; your upload is never overwritten.`),
    h("div", { class: `verdict ${v.level}` }, h("h3", {}, titles[v.level] || v.level), h("div", {}, v.message)),
    acceptedRisky.length ? h("div", { class: "warnbox", style: "margin-bottom:16px" },
      h("strong", {}, `${acceptedRisky.length} accepted change(s) are rated as possibly behavior-changing:`),
      h("ul", {}, acceptedRisky.map((x) => h("li", {}, `${x.file}: ${x.title} (risk ${x.risk})`)))) : null,
    h("div", { class: "card" }, h("h3", {}, "Tests"),
      s.test_suites.length ? h("table", {}, h("tr", {}, h("th", {}, "Suite"), h("th", {}, "Runner"), h("th", {}, "Test files"), h("th", {}, "Can run here?")),
        s.test_suites.map((t) => h("tr", {}, h("td", { class: "mono" }, t.id), h("td", {}, t.runner), h("td", {}, t.files),
          h("td", {}, t.runnable ? (state.config.test_execution ? "yes" : "yes, but execution is disabled on this server") : t.note || "no"))))
        : h("p", { class: "sub" }, "No tests were detected in this project."),
      h("div", { style: "margin-top:12px; display:flex; gap:10px; align-items:center; flex-wrap:wrap" },
        h("button", { class: "primary", disabled: !state.config.test_execution || !runnable || job.status === "running", onclick: runTests },
          job.status === "running" ? "Running tests..." : "Run tests before & after"),
        !state.config.test_execution ? h("span", { class: "sub", style: "margin:0" },
          "Running tests executes code from the upload, so it is off by default. An administrator can enable it with CLEANUP_ALLOW_TEST_EXECUTION=1 (preferably inside a container).") : null),
      job.status === "done" ? testResults(job) : null,
      job.status === "error" ? h("p", { class: "sev-high" }, job.message) : null),
    h("div", { class: "card" }, h("h3", {}, "Download"),
      h("div", { class: "downloads" },
        h("a", { class: "btn primary", href: `/api/sessions/${s.id}/download/zip` }, "⬇ Cleaned project (.zip)"),
        h("a", { class: "btn", href: `/api/sessions/${s.id}/download/patch` }, "⬇ Patch (.patch)"),
        h("a", { class: "btn", href: `/api/sessions/${s.id}/download/report` }, "⬇ Report (.md)")),
      h("p", { class: "sub", style: "margin:10px 0 0" }, "The ZIP contains your full project (including skipped folders) with only the accepted changes applied. Apply the patch to your own checkout with 'git apply'.")),
  );
}

function testResults(job) {
  return h("div", { style: "margin-top:14px" },
    job.suites.map((r) => {
      const c = r.comparison;
      const fmt = (run) => run.timed_out ? "timed out" : `${run.counts.passed} passed, ${run.counts.failed} failed, ${run.counts.error} errors, ${run.counts.skipped} skipped`;
      return h("div", { class: "card", style: "margin:10px 0 0" },
        h("h3", {}, `${r.suite} - ${c.verdict === "no_regressions" ? "no regressions" : c.verdict.replace("_", " ")}`),
        h("table", {}, h("tr", {}, h("th", {}, "Before (original)"), h("th", {}, "After (accepted changes)")),
          h("tr", {}, h("td", {}, fmt(r.before)), h("td", {}, fmt(r.after)))),
        c.regressions.length ? h("div", { class: "warnbox bad", style: "margin-top:10px" }, h("strong", {}, "Tests that passed before and fail now:"),
          h("ul", {}, c.regressions.map((t) => h("li", { class: "mono" }, t)))) : null,
        c.fixed.length ? h("p", {}, `Now passing: ${c.fixed.join(", ")}`) : null,
        h("details", {}, h("summary", {}, "Output (after)"), h("pre", {}, r.after.output || "(empty)")),
        h("details", {}, h("summary", {}, "Output (before)"), h("pre", {}, r.before.output || "(empty)")));
    }));
}

async function runTests() {
  try {
    await api(`/api/sessions/${state.session.id}/tests/run`, { method: "POST" });
    toast("Tests started (original copy and changed copy).");
    await refresh();
  } catch (e) { toast(e.message, true); }
}

boot().catch((e) => toast(e.message, true));
