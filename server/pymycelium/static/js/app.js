import { P, clearCache, followJob, getJSON, postForm, postJSON } from "./api.js";
import { CodeView } from "./code.js";
import { GraphView } from "./graph.js";
import { FileTree } from "./tree.js";

const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const SKIP = new Set([".git", "__pycache__", ".mypy_cache", ".pytest_cache", ".tox", ".venv", "venv", "node_modules", ".eggs", "site-packages", ".ruff_cache", ".idea", ".vscode"]);
const KCOLOR = { function: "--func", method: "--method", class: "--class", scope: "--scope", external: "--ext", file: "--module", folder: "--folder" };

// ------------------------------------------------------------------ VS Code bridge
// Inside the extension the page runs in an iframe; clicks open the real file in the editor.
const EMBED = new URLSearchParams(location.search).get("embed") === "vscode" && window.parent !== window;
if (EMBED) document.documentElement.classList.add("embed");
function tellEditor(path, line, end) {
  if (EMBED && path) window.parent.postMessage({ type: "pyviz-open", path, line: line || 1, end: end || line || 1 }, "*");
}
function vscodeLink(path, line) {
  if (EMBED || !S.root || !path) return "";
  const abs = `${S.root.replace(/\\/g, "/").replace(/\/$/, "")}/${path}`;
  return esc(encodeURI(`vscode://file/${abs.startsWith("/") ? abs.slice(1) : abs}:${Number(line) || 1}:1`));
}

// ------------------------------------------------------------------ state
const S = { pid: null, label: "", view: "calls", scope: "global", focus: null, dir: "out", depth: 3, selected: null, file: null, detail: null };
let api = null;
const opts = () => ({ ext: +$("#optExt").checked, builtins: +$("#optBuiltins").checked, context: +$("#optContext").checked,
  group: $("#optGroup").value, max: $("#optMax").value });

const status = (msg) => { $("#status").textContent = msg; };

// ------------------------------------------------------------------ components
const graph = new GraphView($("#cy"), $("#tip"), {
  onTap: (d) => selectNode(d),
  onDbl: (d) => drill(d),
  onEdge: (e, src) => jumpEdge(e, src),
  onBlank: () => { S.selected = null; },
});
const code = new CodeView($("#editor"), $("#fileBar"), { onJump: (row) => gotoSymbol(row.target) });
const tree = new FileTree($("#tree"), {
  load: (path) => api.tree(path),
  onFile: (path) => { setScope(`file:${path}`, { keepView: true }); openFile(path, 1); },
  onFolder: (path) => setScope(`folder:${path}`, { keepView: true }),
});

// ------------------------------------------------------------------ URL state (shareable, back button)
function writeHash(push = true) {
  if (!S.pid) return;
  const h = new URLSearchParams({ p: S.pid, v: S.view, s: S.scope });
  if (S.focus) { h.set("f", S.focus); h.set("d", S.dir); h.set("n", S.depth); }
  const str = `#${h}`;
  if (location.hash !== str) push ? history.pushState(null, "", str) : history.replaceState(null, "", str);
}
async function readHash() {
  const h = new URLSearchParams(location.hash.slice(1));
  const pid = h.get("p");
  if (!pid) return false;
  S.view = h.get("v") || "calls"; S.focus = h.get("f"); S.dir = h.get("d") || "out"; S.depth = +(h.get("n") || 3);
  if (pid !== S.pid) await openProject(pid, h.get("s") || "global", null, false);
  else { S.scope = h.get("s") || "global"; await loadGraph(false); }
  if (S.scope.startsWith("file:")) openFile(S.scope.slice(5), 1, undefined, true);
  if (S.focus) gotoSymbol(S.focus, false, true);
  return true;
}
addEventListener("popstate", () => readHash());

// ------------------------------------------------------------------ project lifecycle
async function openProject(pid, scope = "global", label = null, push = true) {
  S.pid = pid; S.scope = scope; S.file = null; api = P(pid);
  $("#welcome").hidden = true;
  $("#search").disabled = false;
  status("Loading project…");
  try {
    const sum = await api.summary();
    S.label = label || sum.meta?.label || pid;
    $("#projectLabel").textContent = S.label;
    document.title = `${S.label} — PyMycelium`;
    S.root = sum.meta?.source?.root || null;
    S.errors = Object.fromEntries((sum.errors || []).map((e) => [e.path, e]));
    renderOverview(sum);
    await tree.reset();
    if (scope !== "global") tree.reveal(scope.split(":")[1]);
    await loadGraph(push);
    const st = sum.stats;
    status(`${st.files_py.toLocaleString()} Python files · ${st.functions.toLocaleString()} functions · ${st.classes.toLocaleString()} classes · ${st.calls.toLocaleString()} calls (${Math.round(100 * st.resolved_calls / Math.max(1, st.calls))}% resolved)`);
    if (scope.startsWith("file:")) openFile(scope.slice(5), 1, undefined, true);
  } catch (e) {
    status(`Could not open project: ${e.message}`);
  }
}

function setScope(scope, { keepView = true, push = true } = {}) {
  S.scope = scope; S.focus = null;
  if (!keepView && scope.startsWith("file:") && (S.view === "modules" || S.view === "folders")) S.view = "calls";
  if (scope.startsWith("file:") && S.view === "folders") S.view = "calls";
  loadGraph(push);
}

async function loadGraph(push = true) {
  if (!api) return;
  writeHash(push);
  $$("#viewTabs button").forEach((b) => b.classList.toggle("on", b.dataset.view === S.view && !S.focus));
  renderCrumbs();
  const params = { view: S.focus ? "focus" : S.view, scope: S.scope, ...opts() };
  if (S.view === "folders") params.depth = 1;
  if (S.focus) Object.assign(params, { node: S.focus, dir: S.dir, depth: S.depth });
  $("#busy").hidden = false;
  try {
    const t0 = performance.now();
    const data = await api.graph(params);
    const t1 = performance.now();
    graph.render(data, { view: params.view, scope: S.scope, layout: $("#optLayout").value, focus: S.focus });
    const t2 = performance.now();
    const m = data.meta || {};
    $("#banner").hidden = !m.message;
    $("#banner").textContent = m.message || "";
    if (!data.nodes.length) { $("#banner").hidden = false; $("#banner").textContent = emptyMessage(); }
    renderLegend(params.view, m);
    status(`${data.nodes.length.toLocaleString()} nodes, ${data.edges.length.toLocaleString()} edges · fetched in ${Math.round(t1 - t0)} ms, laid out in ${Math.round(t2 - t1)} ms`);
    if (S.selected) graph.select(S.selected, false);
  } catch (e) {
    if (e.name !== "AbortError") status(`Could not build the graph: ${e.message}`);
  } finally { $("#busy").hidden = true; }
}

function emptyMessage() {
  const err = S.scope.startsWith("file:") && S.errors?.[S.scope.slice(5)];
  if (err) return `This file could not be parsed (line ${err.line}: ${err.msg}), so there is nothing to draw. Fix the syntax error and analyse it again.`;
  if (S.view === "classes") return "No classes here. Try the Calls or Modules view.";
  if (S.view === "calls" && S.scope === "global") return "No calls between project functions were found.";
  return "Nothing to draw for this selection. Turn on Libraries or Neighbours, or pick another folder.";
}

// ------------------------------------------------------------------ crumbs + legend
function renderCrumbs() {
  const c = $("#crumbs");
  c.replaceChildren();
  const add = (label, fn) => {
    if (c.children.length) { const s = document.createElement("span"); s.className = "sep"; s.textContent = "/"; c.appendChild(s); }
    const b = document.createElement("button"); b.textContent = label; b.onclick = fn; c.appendChild(b);
  };
  add(S.label || "Project", () => { setScope("global"); tree.selected = null; tree.paint(); });
  if (S.scope !== "global") {
    const [kind, path] = [S.scope.split(":")[0], S.scope.slice(S.scope.indexOf(":") + 1)];
    const parts = path.split("/").filter(Boolean);
    parts.forEach((p, i) => {
      const sub = parts.slice(0, i + 1).join("/");
      const isFile = kind === "file" && i === parts.length - 1;
      add(p, () => { setScope(isFile ? `file:${sub}` : `folder:${sub}`); tree.reveal(sub); });
    });
  }
  if (S.focus) {
    const name = S.focus.split("::")[1] || S.focus;
    add(`Tracing ${name}`, () => {});
    const wrap = document.createElement("span");
    wrap.style.cssText = "display:flex;gap:2px;margin-left:8px";
    for (const [d, l] of [["out", "What it calls"], ["in", "Who calls it"], ["both", "Both"]]) {
      const b = document.createElement("button");
      b.textContent = l; b.style.fontWeight = S.dir === d ? "700" : "400";
      b.onclick = () => { S.dir = d; loadGraph(); };
      wrap.appendChild(b);
    }
    const dsel = document.createElement("select");
    dsel.title = "Depth"; dsel.style.marginLeft = "6px";
    for (let i = 1; i <= 6; i++) dsel.add(new Option(`Depth ${i}`, i, false, i === S.depth));
    dsel.onchange = () => { S.depth = +dsel.value; loadGraph(); };
    wrap.appendChild(dsel);
    const x = document.createElement("button"); x.textContent = "Stop tracing"; x.onclick = () => { S.focus = null; loadGraph(); };
    wrap.appendChild(x);
    c.appendChild(wrap);
  }
}

function renderLegend(view, meta) {
  const dot = (v, l) => `<span><i style="--k:var(${v})"></i>${l}</span>`;
  const line = (v, l, dash) => `<span><i class="ln" style="--k:var(${v});${dash ? "background:repeating-linear-gradient(90deg,var(" + v + ") 0 4px,transparent 4px 7px)" : ""}"></i>${l}</span>`;
  let html = "";
  if (meta.lod === "folder") html = dot("--folder", "Folder") + dot("--module", "Module") + line("--module", "Imports") + line("--cycle", "Import cycle");
  else if (meta.lod === "file" && view !== "modules") html = dot("--module", "File (collapsed)") + line("--module", "Dependencies");
  else if (view === "calls" || view === "focus")
    html = dot("--func", "Function") + dot("--method", "Method") + dot("--class", "Class") + dot("--scope", "Module code") +
      dot("--ext", "Library / built-in") + `<span><b class="seqmark" style="cursor:default">1</b> Call order</span>` + line("--class", "Creates", true);
  else if (view === "classes")
    html = dot("--class", "Class") + line("--class", "Inherits") + line("--method", "Has (attribute)") + line("--func", "Creates", true) + line("--ink-3", "Uses (annotation)", true);
  else html = dot("--module", "Module") + dot("--folder", "Folder") + line("--module", "Imports") + line("--cycle", "Import cycle") + line("--module", "Lazy import", true);
  $("#legend").innerHTML = html;
}

// ------------------------------------------------------------------ selection / navigation
async function selectNode(d, quiet = false) {
  if (!d) return;
  if (d.kind === "group") { if (d.drill) openFile(d.path, 1); return; }
  if (d.kind === "classgroup" && d.ref) return gotoSymbol(d.ref, false);
  if (d.kind === "folder" || d.kind === "package") { showDetailsFor(d); return; }
  S.selected = d.id;
  if (d.path) {
    await openFile(d.path, d.line || 1, d.end, quiet);
    tree.reveal(d.path);
  }
  showDetailsFor(d);
}

async function showDetailsFor(d) {
  if (d.kind === "folder") {
    $("#details").innerHTML = `<div class="det"><h2>${esc(d.label)}</h2><div class="sub">${esc(d.path)}</div>
      <dl class="kv"><dt>Python files</dt><dd>${d.py ?? d.files ?? "?"}</dd>${d.loc ? `<dt>Lines</dt><dd>${d.loc.toLocaleString()}</dd>` : ""}</dl>
      <div class="acts"><button data-act="drill">Open this folder</button></div></div>`;
    $("#details").querySelector("[data-act=drill]").onclick = () => drill(d);
    return paneTab("details");
  }
  if (d.kind === "package") {
    $("#details").innerHTML = `<div class="det"><h2>${esc(d.label)}</h2><div class="sub">External package, imported by ${d.n} module(s)</div></div>`;
    return paneTab("details");
  }
  try {
    const det = await api.node(d.id);
    S.detail = det;
    renderDetails(det, d);
  } catch (e) { if (e.name !== "AbortError") status(e.message); }
}

function visibleNumbering(seq) {
  const o = opts();
  let n = 0;
  return seq.map((r) => {
    const shown = r.res === "p" || (r.res === "e" && o.ext) || (r.res === "b" && o.builtins);
    return { ...r, n: shown ? ++n : null };
  });
}

function renderDetails(det, d) {
  const box = $("#details");
  if (det.kind === "file") {
    box.innerHTML = `<div class="det"><h2>${esc(det.path.split("/").pop())}</h2><div class="sub">${esc(det.module || "")} · ${esc(det.path)}${vscodeLink(det.path, 1) ? ` · <a href="${vscodeLink(det.path, 1)}">Open in VS Code</a>` : ""}</div>
      ${det.error ? `<p class="doc">Could not parse this file: ${esc(det.error.msg)} (line ${det.error.line})</p>` : ""}
      <div class="acts"><button data-a="calls">Call graph</button><button data-a="classes">Class graph</button><button data-a="modules">Imports</button></div>
      ${det.cycle ? `<h3>Import cycle (${det.cycle.length} modules)</h3><ul class="lst">${det.cycle.map((p) => `<li data-file="${esc(p)}">${esc(p)}</li>`).join("")}</ul>` : ""}
      <h3>Defined here (${det.symbols.length})</h3><ul class="lst">${det.symbols.map((s) => `<li data-id="${esc(s.id)}"><span class="dot" style="--k:var(${KCOLOR[s.kind]})"></span>${esc(s.cls ? s.cls + "." : "")}${esc(s.label)} <small>line ${s.line}</small></li>`).join("")}</ul>
      <h3>Imports (${det.imports.length})</h3><ul class="lst">${det.imports.map((i) => `<li data-file="${esc(i.path)}">${esc(i.path)} <small>${esc(i.names.join(", "))}${i.lazy ? " · lazy" : ""}</small></li>`).join("")}</ul>
      <h3>Imported by (${det.imported_by.length})</h3><ul class="lst">${det.imported_by.map((i) => `<li data-file="${esc(i.path)}">${esc(i.path)}</li>`).join("")}</ul>
      ${det.external.length ? `<h3>External packages</h3><p>${det.external.map(esc).join(", ")}</p>` : ""}</div>`;
    box.querySelectorAll("[data-a]").forEach((b) => (b.onclick = () => { S.view = b.dataset.a; setScope(`file:${det.path}`); }));
  } else {
    const seq = visibleNumbering(det.sequence || []);
    const where = (r) => r.target ? (r.tpath ? `${r.tpath.split("/").pop()}:${r.tline}` : (r.res === "b" ? "built-in" : "library")) : "not resolved";
    const info = det.info || {};
    box.innerHTML = `<div class="det">
      <h2>${esc(det.cls ? det.cls + "." : "")}${esc(det.label)}${det.kind === "class" ? "" : "()"}</h2>
      <div class="sub">${esc(det.fqn)}${det.path ? ` · ${esc(det.path)}:${det.line}` : ""}${vscodeLink(det.path, det.line) ? ` · <a href="${vscodeLink(det.path, det.line)}">Open in VS Code</a>` : ""}</div>
      ${det.doc ? `<p class="doc">${esc(det.doc)}</p>` : ""}
      <dl class="kv">${info.args ? `<dt>Parameters</dt><dd>${esc(info.args.join(", "))}</dd>` : ""}${info.dec?.length ? `<dt>Decorators</dt><dd>${esc(info.dec.map((x) => "@" + x).join(" "))}</dd>` : ""}${info.ret ? `<dt>Returns</dt><dd>${esc(info.ret)}</dd>` : ""}${info.bases?.length ? `<dt>Bases</dt><dd>${esc(info.bases.join(", "))}</dd>` : ""}${det.loc ? `<dt>Size</dt><dd>${det.loc} lines</dd>` : ""}</dl>
      <div class="acts">${det.kind !== "external" && det.kind !== "class" ? `<button data-f="out">Trace what it calls</button><button data-f="in">Trace who calls it</button>` : ""}${det.path ? `<button data-a="file">Graph of its file</button>` : ""}${det.kind === "class" ? `<button data-a="cls">Class graph of its file</button>` : ""}</div>
      ${seq.length ? `<h3>Calls, in execution order (${seq.length})</h3><ol class="seq">${seq.map((r, i) => `<li class="res-${r.res}" data-i="${i}" title="${esc(r.expr)} at line ${r.line}"><span class="n">${r.n ?? "–"}</span><span class="e">${esc(r.label || r.expr)}</span><span class="w">${esc(where(r))}</span></li>`).join("")}</ol>
        <p class="sub" style="margin-top:6px">Grey numbers are hidden calls: turn on Libraries or Built-ins to number them in the graph too.</p>` : ""}
      ${det.members?.length ? `<h3>Members (${det.members.length})</h3><ul class="lst">${det.members.map((m) => `<li data-id="${esc(m.id)}"><span class="dot" style="--k:var(${KCOLOR[m.kind]})"></span>${esc(m.label)} <small>line ${m.line}</small></li>`).join("")}</ul>` : ""}
      ${det.relations?.length ? `<h3>Relations</h3><ul class="lst">${det.relations.map((r) => `<li data-id="${esc(r.target || r.source)}">${r.incoming ? "← " : "→ "}${esc(r.kind)} <b>${esc(r.label)}</b></li>`).join("")}</ul>` : ""}
      <h3>Called from (${det.callers.length})</h3><ul class="lst">${det.callers.map((c) => `<li data-id="${esc(c.id)}">${esc(c.label)} <small>${esc(c.path)}:${c.sites?.[0]?.[0] ?? ""}${c.kind === "ref" ? " · as callback" : ""}</small></li>`).join("") || "<li><small>No callers found in the project</small></li>"}</ul>
    </div>`;
    box.querySelectorAll("[data-f]").forEach((b) => (b.onclick = () => focusOn(det.id, b.dataset.f)));
    box.querySelector("[data-a=file]")?.addEventListener("click", () => { S.view = "calls"; setScope(`file:${det.path}`); });
    box.querySelector("[data-a=cls]")?.addEventListener("click", () => { S.view = "classes"; setScope(`file:${det.path}`); });
    box.querySelectorAll(".seq li").forEach((li) => (li.onclick = () => {
      const r = seq[+li.dataset.i];
      if (r.target && r.tpath) gotoSymbol(r.target);
      else code.reveal(r.line);
    }));
    if (det.path && det.path === S.file) code.setSequence(seq.filter((r) => r.n));
  }
  box.querySelectorAll("[data-id]").forEach((li) => (li.onclick = () => gotoSymbol(li.dataset.id)));
  box.querySelectorAll("[data-file]").forEach((li) => (li.onclick = () => { setScope(`file:${li.dataset.file}`); openFile(li.dataset.file, 1); tree.reveal(li.dataset.file); }));
  if (!$("#right").querySelector('[data-pane="code"]').classList.contains("on") || d?.kind === "file" || d?.kind === "external") paneTab(d?.kind === "external" ? "details" : currentTab());
}

const currentTab = () => $(".rtabs button.on")?.dataset.pane || "code";

async function openFile(path, line = 1, end, quiet = false) {
  if (!quiet) tellEditor(path, line, end);
  try {
    if (S.file !== path) {
      const f = await api.file(path);
      await code.show(path, f.content);
      S.file = path;
    }
    code.reveal(line, end);
  } catch (e) { status(`Could not open ${path}: ${e.message}`); }
}

/** Jump to any symbol: select it if it's on screen, otherwise move to its file's view first. */
async function gotoSymbol(id, switchScope = true, quiet = false) {
  if (!id) return;
  try { await gotoSymbolInner(id, switchScope, quiet); }
  catch (e) { if (e.name !== "AbortError") status(e.message); }
}

async function gotoSymbolInner(id, switchScope, quiet) {
  if (graph.select(id)) {
    const d = graph.cy.getElementById(id).data();
    return selectNode(d, quiet);
  }
  const det = await api.node(id);
  if (!det || det.error) return;
  if (switchScope && det.path) {
    S.selected = id;
    if (S.focus) S.focus = null;
    S.scope = `file:${det.path}`;
    if (S.view === "folders" || S.view === "modules") S.view = "calls";
    await loadGraph();
    tree.reveal(det.path);
  }
  graph.select(id);
  await openFile(det.path, det.line, det.end, quiet);
  renderDetails(det, det);
}

function drill(d) {
  if (d.drill) {
    tree.reveal(d.drill.split(":")[1]);
    setScope(d.drill, { keepView: d.drill.startsWith("folder:") });
    if (d.drill.startsWith("file:")) openFile(d.drill.slice(5), 1);
    return;
  }
  if (["function", "method", "scope"].includes(d.kind)) focusOn(d.id, "out");
  else if (d.kind === "class") { S.view = "classes"; setScope(`file:${d.path}`); }
}

function focusOn(id, dir) {
  S.focus = id; S.dir = dir; S.selected = id;
  loadGraph();
}

function jumpEdge(e, src) {
  const line = e.sites?.[0]?.[0] || e.lines?.[0];
  const path = src?.path;
  if (!path || !line) return;
  openFile(path, line);
  paneTab("code");
}

function paneTab(name) {
  $$(".rtabs button").forEach((b) => b.classList.toggle("on", b.dataset.pane === name));
  $$(".right .pane").forEach((p) => (p.hidden = p.dataset.pane !== name));
}

// ------------------------------------------------------------------ overview
function renderOverview(sum) {
  const st = sum.stats;
  const tile = (n, l) => `<div><b>${Number(n || 0).toLocaleString()}</b><span>${l}</span></div>`;
  $("#overview").innerHTML = `<div class="det">
    <h2>${esc(sum.meta?.label || "")}</h2><div class="sub">${esc(sum.meta?.source?.type || "")}${sum.meta?.source?.sha ? " · commit " + esc(sum.meta.source.sha.slice(0, 12)) : ""}</div>
    <div class="stats">${tile(st.files_py, "Python files")}${tile(st.files_total, "files in total")}${tile(st.loc, "lines of Python")}${tile(st.classes, "classes")}${tile(st.functions, "functions and methods")}${tile(st.calls, "call sites")}${tile(st.import_edges, "internal imports")}${tile(st.parse_errors, "files that failed to parse")}</div>
    <h3>Most called</h3><ul class="lst">${sum.hubs.map((h) => `<li data-id="${esc(h.id)}">${esc(h.label)} <small>${h.callers} callers · ${esc(h.path)}</small></li>`).join("")}</ul>
    ${sum.cycles.length ? `<h3>Import cycles</h3><ul class="lst">${sum.cycles.map((c) => `<li data-file="${esc(c.files[0])}">${c.size} modules <small>${esc(c.files.slice(0, 3).join(", "))}…</small></li>`).join("")}</ul>` : ""}
    ${sum.entries.length ? `<h3>Entry points</h3><ul class="lst">${sum.entries.map((p) => `<li data-file="${esc(p)}">${esc(p)}</li>`).join("")}</ul>` : ""}
    <h3>Largest modules</h3><ul class="lst">${sum.largest.map((f) => `<li data-file="${esc(f.path)}">${esc(f.path)} <small>${f.loc.toLocaleString()} lines</small></li>`).join("")}</ul>
    ${sum.external.length ? `<h3>Libraries used</h3><p>${sum.external.map(([p, n]) => `${esc(p)} <small>(${n})</small>`).join(", ")}</p>` : ""}
    ${sum.errors.length ? `<h3>Parse errors</h3><ul class="lst">${sum.errors.map((e) => `<li data-file="${esc(e.path)}">${esc(e.path)} <small>line ${e.line}: ${esc(e.msg)}</small></li>`).join("")}</ul>` : ""}
  </div>`;
  $("#overview").querySelectorAll("[data-id]").forEach((li) => (li.onclick = () => gotoSymbol(li.dataset.id)));
  $("#overview").querySelectorAll("[data-file]").forEach((li) => (li.onclick = () => { setScope(`file:${li.dataset.file}`); openFile(li.dataset.file, 1); tree.reveal(li.dataset.file); }));
}

// ------------------------------------------------------------------ search
let searchTimer, results = [], active = 0;
$("#search").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  if (!q) { $("#searchResults").hidden = true; return; }
  searchTimer = setTimeout(async () => {
    try { results = await api.search(q); } catch { return; }
    active = 0; paintResults();
  }, 110);
});
$("#search").addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown") { active = Math.min(results.length - 1, active + 1); paintResults(); e.preventDefault(); }
  if (e.key === "ArrowUp") { active = Math.max(0, active - 1); paintResults(); e.preventDefault(); }
  if (e.key === "Enter" && results[active]) pickResult(results[active]);
  if (e.key === "Escape") { $("#searchResults").hidden = true; e.target.blur(); }
});
function paintResults() {
  const box = $("#searchResults");
  box.hidden = !results.length;
  box.innerHTML = results.map((r, i) => `<button class="${i === active ? "on" : ""}" data-i="${i}"><span class="dot" style="--k:var(${KCOLOR[r.kind] || "--ext"})"></span><span>${esc(r.cls ? r.cls + "." : "")}${esc(r.label)}</span><small>${esc(r.fqn || r.path)}</small></button>`).join("");
  box.querySelectorAll("button").forEach((b) => (b.onmousedown = (e) => { e.preventDefault(); pickResult(results[+b.dataset.i]); }));
}
function pickResult(r) {
  $("#searchResults").hidden = true;
  $("#search").value = "";
  if (r.kind === "file") { setScope(`file:${r.path}`); openFile(r.path, 1); tree.reveal(r.path); }
  else gotoSymbol(r.id);
}

// ------------------------------------------------------------------ sources / ingest
$$(".srctabs button").forEach((b) => (b.onclick = () => {
  $$(".srctabs button").forEach((x) => x.classList.toggle("on", x === b));
  $$(".src").forEach((s) => (s.hidden = s.dataset.src !== b.dataset.src));
}));

async function runJob(promise) {
  const box = $("#job"), bar = $("#jobBar");
  box.hidden = false; $("#jobStage").textContent = "Starting…"; bar.style.width = "0";
  try {
    const job = await promise;
    const result = await followJob(job, (s) => {
      $("#jobStage").textContent = s.stage + (s.total ? ` — ${s.done.toLocaleString()} / ${s.total.toLocaleString()}` : "");
      bar.parentElement.classList.toggle("indet", !s.total);
      bar.style.width = s.total ? `${Math.min(100, (100 * s.done) / s.total)}%` : "0";
    });
    box.hidden = true;
    S.view = "calls"; S.focus = null; S.selected = null;
    await openProject(result.project, result.scope, result.label);
    loadRecent();
  } catch (e) {
    $("#jobStage").textContent = `Failed: ${e.message}`;
    bar.parentElement.classList.remove("indet");
  }
}

$("#ghForm").addEventListener("submit", (e) => {
  e.preventDefault();
  runJob(postJSON("/api/ingest/github", { url: $("#ghUrl").value, token: $("#ghToken").value || null }));
});
$("#pasteForm").addEventListener("submit", (e) => {
  e.preventDefault();
  runJob(postJSON("/api/ingest/paste", { code: $("#pasteCode").value, filename: $("#pasteName").value || "snippet.py" }));
});
$("#zipInput").addEventListener("change", (e) => {
  const f = e.target.files[0];
  if (!f) return;
  const form = new FormData(); form.append("file", f, f.name);
  runJob(postForm("/api/ingest/zip", form));
});

function uploadFiles(list, name) {
  // the server gets the full listing (for the tree) but only .py file bodies
  const manifest = [], form = new FormData();
  let n = 0;
  for (const { file, path } of list) {
    const parts = path.split("/");
    if (parts.slice(0, -1).some((p) => SKIP.has(p))) continue;
    manifest.push([path, file.size]);
    if (path.endsWith(".py")) { form.append("files", file, path); n++; }
  }
  if (!n) { $("#job").hidden = false; $("#jobStage").textContent = "No Python files found in that folder."; return; }
  form.append("manifest", JSON.stringify(manifest));
  form.append("name", name);
  runJob(postForm("/api/ingest/upload", form));
}
$("#folderInput").addEventListener("change", (e) => {
  const files = [...e.target.files];
  if (!files.length) return;
  uploadFiles(files.map((f) => ({ file: f, path: f.webkitRelativePath || f.name })), (files[0].webkitRelativePath || "folder").split("/")[0]);
});
const dz = $("#dropZone");
["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("over"); }));
["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, () => dz.classList.remove("over")));
dz.addEventListener("drop", async (e) => {
  e.preventDefault();
  const items = [...e.dataTransfer.items].map((i) => i.webkitGetAsEntry?.()).filter(Boolean);
  const out = [];
  const walk = (entry, prefix) => new Promise((res) => {
    if (entry.isFile) entry.file((f) => { out.push({ file: f, path: prefix + f.name }); res(); }, res);
    else if (SKIP.has(entry.name)) res();
    else {
      const reader = entry.createReader(), all = [];
      const read = () => reader.readEntries(async (batch) => {
        if (!batch.length) { for (const c of all) await walk(c, `${prefix}${entry.name}/`); res(); }
        else { all.push(...batch); read(); }
      }, res);
      read();
    }
  });
  for (const it of items) await walk(it, "");
  if (out.length) uploadFiles(out, items[0].name);
});

async function loadRecent() {
  try {
    const list = await getJSON("/api/projects", { cache: false });
    $("#recent").innerHTML = list.length ? list.slice(0, 12).map((p) => `<button data-p="${esc(p.id)}" title="${esc(p.label)}">${esc(p.label)} <small>· ${Number(p.stats?.files_py || 0).toLocaleString()} files</small></button>`).join("") : "";
    $("#recent").querySelectorAll("button").forEach((b) => (b.onclick = () => { S.view = "calls"; S.focus = null; openProject(b.dataset.p); }));
  } catch { /* offline */ }
}

// ------------------------------------------------------------------ toolbar, tabs, keys, theme, resize
$$("#viewTabs button").forEach((b) => (b.onclick = () => { S.view = b.dataset.view; S.focus = null; if (S.view === "folders" && S.scope.startsWith("file:")) S.scope = `folder:${S.scope.slice(5).split("/").slice(0, -1).join("/")}`.replace(/:$/, ":"); if (S.scope === "folder:") S.scope = "global"; loadGraph(); }));
["#optExt", "#optBuiltins", "#optContext", "#optGroup", "#optMax"].forEach((s) => $(s).addEventListener("change", () => loadGraph(false)));
$("#optLayout").addEventListener("change", () => graph.relayout($("#optLayout").value, { view: S.focus ? "focus" : S.view, scope: S.scope }));
$("#fitBtn").onclick = () => graph.fit();
$("#pngBtn").onclick = () => graph.png();
$("#treeGlobal").onclick = () => { if (api) { setScope("global"); tree.selected = null; tree.paint(); } };
$$(".rtabs button").forEach((b) => (b.onclick = () => paneTab(b.dataset.pane)));
addEventListener("keydown", (e) => {
  const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName) || document.activeElement?.closest(".monaco-editor");
  if (typing) return;
  if (e.key === "/") { e.preventDefault(); $("#search").focus(); }
  if (e.key === "f" || e.key === "F") graph.fit();
  if (e.key === "Escape" && S.focus) { S.focus = null; loadGraph(); }
});

function setTheme(t) {
  document.documentElement.dataset.theme = t;
  try { localStorage.setItem("pymycelium-theme", t); } catch { /* storage unavailable */ }
  graph.retheme(); code.theme(t === "dark");
}
$("#themeBtn").onclick = () => setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
try { const t = localStorage.getItem("pymycelium-theme"); if (t) document.documentElement.dataset.theme = t; } catch { /* ignore */ }

$$(".gutter").forEach((g) => g.addEventListener("pointerdown", (e) => {
  e.preventDefault(); g.setPointerCapture(e.pointerId);
  const side = g.dataset.resize;
  const move = (ev) => {
    if (side === "left") document.documentElement.style.setProperty("--left", `${Math.max(180, Math.min(600, ev.clientX))}px`);
    else document.documentElement.style.setProperty("--right", `${Math.max(260, Math.min(innerWidth - 400, innerWidth - ev.clientX))}px`);
  };
  const up = () => { g.removeEventListener("pointermove", move); g.removeEventListener("pointerup", up); graph.cy?.resize(); };
  g.addEventListener("pointermove", move); g.addEventListener("pointerup", up);
}));

// ------------------------------------------------------------------ messages from VS Code
addEventListener("message", async (e) => {
  if (!EMBED || e.source !== window.parent) return;          // only the VS Code webview may drive the page
  const m = e.data;
  if (!m || typeof m !== "object" || !String(m.type || "").startsWith("pyviz-")) return;
  if (m.type === "pyviz-project") {
    S.focus = null; S.selected = null;
    await openProject(m.pid, m.scope || "global");
    if ((m.scope || "").startsWith("file:")) openFile(m.scope.slice(5), 1, undefined, true);
  } else if (m.type === "pyviz-scope") {
    setScope(m.scope);
    if (m.scope.startsWith("file:")) openFile(m.scope.slice(5), 1, undefined, true);
  } else if (m.type === "pyviz-refresh" && m.pid) {
    clearCache();                               // same project id, new analysis generation
    const keepFile = S.file;
    await openProject(m.pid, S.scope, null, false);
    if (keepFile) openFile(keepFile, 1, undefined, true);
    status("Refreshed after save");
  } else if (m.type === "pyviz-reveal" && api) {
    const hit = await api.at(m.path, m.line).catch(() => null);
    if (hit?.id && hit.id !== S.selected) {
      if (hit.id.startsWith("f:")) { if (S.scope !== `file:${m.path}`) setScope(`file:${m.path}`); }
      else gotoSymbol(hit.id, true, true);
    }
  }
});

// ------------------------------------------------------------------ boot
window.pymycelium = { S, graph, code, tree, gotoSymbol, selectNode };     // handy from the dev console
loadRecent();
readHash();
