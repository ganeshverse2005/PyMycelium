// Cytoscape renderer. The server sends views that are already filtered, numbered and size-limited;
// this module turns them into a styled, interactive map and picks a layout that suits the view.
/* global cytoscape, cytoscapeFcose, cytoscapeDagre */
try { cytoscape.use(cytoscapeFcose); } catch { /* auto-registered */ }
try { cytoscape.use(cytoscapeDagre); } catch { /* auto-registered */ }

const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const KIND_VAR = { function: "--func", method: "--method", class: "--class", scope: "--scope", external: "--ext",
  file: "--module", folder: "--folder", package: "--ext", unresolved: "--ink-3" };

function palette() {
  const p = {};
  for (const v of ["--paper", "--sheet", "--ink", "--ink-2", "--ink-3", "--rule", "--func", "--method", "--class",
    "--scope", "--ext", "--module", "--folder", "--cycle", "--route", "--route-ink", "--font", "--mono"]) p[v] = css(v);
  return p;
}

function styles(c, big, dense) {
  const kindColor = (k) => c[KIND_VAR[k]] || c["--ext"];
  const denseRules = dense ? [
    // dense maps: dots sized by fan-in, labels appear as you zoom in
    { selector: "node[kind!='folder'][kind!='group'][kind!='classgroup']", style: { shape: "ellipse", width: "data(sz)", height: "data(sz)",
      "text-valign": "bottom", "text-margin-y": 3, color: c["--ink"], "font-size": 10, "min-zoomed-font-size": 11,
      "text-wrap": "none" } },
    { selector: "node[kind='class']", style: { "border-width": 2, "background-color": c["--class"] } },
  ] : [];
  return [
    { selector: "node", style: {
      label: "data(label)", "font-family": c["--font"], "font-size": 12.5, color: "#fff", "text-valign": "center",
      "text-halign": "center", shape: "round-rectangle", width: "data(w)", height: 26,
      "background-color": (n) => kindColor(n.data("kind")), "border-width": 0,
      "min-zoomed-font-size": big ? 9 : 6, "text-max-width": 220, "text-wrap": "ellipsis",
      "transition-property": "opacity", "transition-duration": big ? 0 : 120 } },
    { selector: "node[kind='class']", style: { "background-color": c["--sheet"], color: c["--ink"], "border-width": 2.5,
      "border-color": c["--class"], "font-weight": 600, height: 30 } },
    { selector: "node[kind='external']", style: { shape: "round-rectangle", "background-color": c["--paper"],
      color: c["--ink-2"], "border-width": 1, "border-color": c["--ext"], "border-style": "dashed", height: 18, "font-size": 10 } },
    { selector: "node[kind='unresolved']", style: { shape: "round-rectangle", "background-color": c["--paper"],
      color: c["--ink-3"], "border-width": 1, "border-color": c["--ink-3"], "border-style": "dotted", height: 18, "font-size": 10,
      "font-style": "italic" } },
    { selector: "node[kind='package']", style: { shape: "ellipse", "background-color": c["--paper"], color: c["--ink-2"],
      "border-width": 1.5, "border-color": c["--ext"], height: 26 } },
    { selector: "node[kind='file']", style: { shape: "rectangle", "background-color": c["--module"] } },
    { selector: "node[kind='folder']", style: { shape: "round-tag", "background-color": c["--folder"], height: 30,
      "font-weight": 600 } },
    { selector: "node[kind='scope']", style: { shape: "cut-rectangle", "background-color": c["--scope"] } },
    { selector: "node[?entry]", style: { "border-width": 3, "border-color": c["--func"] } },
    { selector: "node[?error]", style: { "border-width": 3, "border-color": c["--cycle"], "border-style": "dotted" } },
    { selector: "node[cycle >= 0]", style: { "border-width": 2.5, "border-color": c["--cycle"] } },
    { selector: "node[?decorated]", style: { "border-width": 3, "border-style": "double", "border-color": c["--class"] } },
    { selector: "node[ccycle >= 0], node[?icycle]", style: { "border-width": 2.5, "border-color": c["--cycle"], "border-style": "dashed" } },
    { selector: "node[?ghost]", style: { opacity: 0.42, "border-style": "dashed", "border-width": 1, "border-color": c["--ink-3"] } },
    { selector: "node[?root]", style: { "border-width": 4, "border-color": c["--ink"], height: 28, "font-size": 12.5, "font-weight": 700 } },
    ...denseRules,
    { selector: ":parent", style: {
      "background-color": c["--ink-3"], "background-opacity": 0.07, "border-width": 1, "border-color": c["--rule"],
      shape: "round-rectangle", label: "data(label)", color: c["--ink-2"], "font-size": 11, "text-valign": "top",
      "text-halign": "center", "text-margin-y": -3, padding: 12, "font-weight": 600, "min-zoomed-font-size": 5 } },
    { selector: "node[kind='classgroup']:parent", style: { "border-color": c["--class"], "border-width": 1.5,
      "background-color": c["--class"], "background-opacity": 0.06, color: c["--class"] } },
    { selector: "node[kind='folder']:parent", style: { "border-color": c["--folder"], color: c["--folder"],
      "background-color": c["--folder"] } },

    { selector: "edge", style: {
      width: "data(lw)", "line-color": c["--ink-3"], "target-arrow-color": c["--ink-3"], "target-arrow-shape": "triangle",
      "arrow-scale": 0.8, "curve-style": big ? "straight" : "bezier", opacity: 0.85,
      "control-point-step-size": 30 } },
    // the signature: numbered call routes drawn as stop markers
    { selector: "edge[lab]", style: {
      label: "data(lab)", "font-family": c["--font"], "font-size": 10.5, "font-weight": 600, color: c["--route-ink"],
      "text-background-color": c["--route"], "text-background-opacity": 1, "text-background-shape": "round-rectangle",
      "text-background-padding": 2.5, "text-rotation": "none", "min-zoomed-font-size": 7,
      "line-color": c["--ink-2"], "target-arrow-color": c["--ink-2"] } },
    { selector: "edge[kind='init']", style: { "line-style": "dashed", "line-color": c["--class"], "target-arrow-color": c["--class"] } },
    { selector: "edge[kind='ref']", style: { "line-style": "dotted", "target-arrow-shape": "vee" } },
    { selector: "edge[kind='decorates']", style: { "line-style": "dashed", "line-dash-pattern": [2, 3], "line-color": c["--class"],
      "target-arrow-color": c["--class"], "target-arrow-shape": "tee", label: "@", "font-size": 11, "font-weight": 700,
      color: c["--class"], "text-background-color": c["--paper"], "text-background-opacity": 1, "text-background-padding": 1.5,
      "min-zoomed-font-size": 7 } },
    { selector: "edge[kind='unresolved']", style: { "line-style": "dotted", "line-color": c["--ink-3"], "target-arrow-color": c["--ink-3"] } },
    { selector: "edge[kind='inherits']", style: { "line-color": c["--class"], "target-arrow-color": c["--class"],
      "target-arrow-shape": "triangle", "target-arrow-fill": "hollow", "arrow-scale": 1.3, width: 2 } },
    { selector: "edge[kind='has']", style: { "source-arrow-shape": "diamond", "source-arrow-color": c["--method"],
      "line-color": c["--method"], "target-arrow-shape": "vee", "target-arrow-color": c["--method"] } },
    { selector: "edge[kind='creates']", style: { "line-style": "dashed", "line-color": c["--func"], "target-arrow-color": c["--func"] } },
    { selector: "edge[kind='uses']", style: { "line-style": "dotted", "line-color": c["--ink-3"] } },
    { selector: "edge[kind='import'], edge[kind='dep'], edge[kind='calls'], edge[kind='classdep']", style: {
      "line-color": c["--module"], "target-arrow-color": c["--module"], opacity: 0.6 } },
    { selector: "edge[kind='extimport']", style: { "line-color": c["--ext"], "target-arrow-color": c["--ext"], opacity: 0.35, "line-style": "dashed" } },
    { selector: "edge[?lazy]", style: { "line-style": "dotted" } },
    { selector: "edge[?cycle]", style: { "line-color": c["--cycle"], "target-arrow-color": c["--cycle"], opacity: 0.95 } },
    { selector: "edge[?incoming]", style: { opacity: 0.35 } },

    { selector: ".faded", style: { opacity: 0.09, "text-opacity": 0 } },
    { selector: "edge.hot", style: { opacity: 1, width: (e) => e.data("lw") + 1.2, "z-index": 9 } },
    // pinned highlight: what the clicked node calls (out) and what calls it (in)
    { selector: "edge.hot-out", style: { opacity: 1, "line-color": c["--func"], "target-arrow-color": c["--func"],
      width: (e) => e.data("lw") + 1.6, "z-index": 10 } },
    { selector: "edge.hot-in", style: { opacity: 1, "line-color": c["--method"], "target-arrow-color": c["--method"],
      width: (e) => e.data("lw") + 1.6, "z-index": 10 } },
    { selector: "edge.hot-cyc", style: { opacity: 1, "line-color": c["--cycle"], "target-arrow-color": c["--cycle"],
      width: (e) => e.data("lw") + 1.6, "z-index": 10 } },
    { selector: "node.n-out", style: { "underlay-color": c["--func"], "underlay-opacity": 0.28, "underlay-padding": 5 } },
    { selector: "node.n-in", style: { "underlay-color": c["--method"], "underlay-opacity": 0.28, "underlay-padding": 5 } },
    { selector: "node.pin", style: { "underlay-color": c["--ink"], "underlay-opacity": 0.22, "underlay-padding": 7 } },
    { selector: "node:selected", style: { "border-width": 3.5, "border-color": c["--ink"], "overlay-opacity": 0 } },
    { selector: "edge:selected", style: { "line-color": c["--ink"], "target-arrow-color": c["--ink"], width: 3 } },
  ];
}

export class GraphView {
  constructor(el, tip, handlers) {
    this.el = el; this.tip = tip; this.h = handlers;
    this.cy = null; this.data = null; this.big = false;
    this.pinned = null;        // { id, deep } while a clicked node's connections stay highlighted
  }

  _init(big, dense) {
    this.cy?.destroy();
    this.big = big; this.dense = dense;
    this.cy = cytoscape({
      container: this.el, style: styles(palette(), big, dense), minZoom: 0.03, maxZoom: 4,
      textureOnViewport: big, hideEdgesOnViewport: big, motionBlur: false, pixelRatio: big ? 1 : "auto",
      boxSelectionEnabled: false,
    });
    const cy = this.cy;
    this.pinned = null;
    cy.on("tap", "node", (e) => {
      const n = e.target;
      if (!n.isParent()) this.pin(n.id(), !!(e.originalEvent?.shiftKey || e.originalEvent?.altKey));
      this.h.onTap(n.data());
    });
    cy.on("dbltap", "node", (e) => this.h.onDbl(e.target.data()));
    cy.on("tap", "edge", (e) => this.h.onEdge(e.target.data(), cy.getElementById(e.target.data("source")).data()));
    cy.on("tap", (e) => { if (e.target === cy) { this.unpin(); this.h.onBlank(); } });
    cy.on("mouseover", "node", (e) => this._hover(e, true));
    cy.on("mouseout", "node", (e) => this._hover(e, false));
    cy.on("mouseover", "edge", (e) => this._edgeTip(e));
    cy.on("mouseout", "edge", () => { this.tip.hidden = true; });
    cy.on("mousemove", (e) => this._moveTip(e.originalEvent));
    cy.on("viewport", () => { this.tip.hidden = true; });
  }

  render(data, { view, scope, layout, focus }) {
    this.data = data;
    const nodes = data.nodes, edges = data.edges;
    const big = nodes.length + edges.length > 2500;
    const dense = nodes.filter((n) => !n.compound).length > 450;
    this._init(big, dense);
    const ids = new Set(nodes.map((n) => n.id));
    const els = [];
    for (const n of nodes) {
      const insideClassBox = n.parent && n.parent.includes("::");          // grp:<class node id>
      const label = n.cls && !insideClassBox ? `${n.cls}.${n.label}` : n.label;
      const agg = n.agg ? ` (${n.agg})` : "";
      const text = label + agg;
      els.push({ group: "nodes", data: { ...n, label: text, decorated: !!n.decos?.length, w: Math.min(260, Math.max(38, text.length * 7.1 + 20)),
        sz: 9 + 4 * Math.log2(1 + (n.in || n.agg || n.py || 0)), cycle: n.cycle ?? -1 } });
    }
    const sorted = [...edges].sort((a, b) => (a.source < b.source ? -1 : a.source > b.source ? 1 : (a.order?.[0] ?? 1e9) - (b.order?.[0] ?? 1e9)));
    for (const e of sorted) {
      if (!ids.has(e.source) || !ids.has(e.target)) continue;
      const lab = e.order?.length ? (e.order.length > 4 ? `${e.order.slice(0, 3).join(",")},+${e.order.length - 3}` : e.order.join(",")) : undefined;
      els.push({ group: "edges", data: { ...e, lab, lw: Math.min(6, 1 + Math.log2(e.w || 1) * 0.9) } });
    }
    this.cy.add(els);
    this.relayout(layout, { view, scope, focus });
  }

  relayout(choice, { view, scope, focus } = {}) {
    const cy = this.cy;
    if (!cy) return;
    const n = cy.nodes().length;
    let name = choice;
    if (choice === "auto") {
      if (view === "focus") name = "dagre-LR";
      else if (view === "classes") name = n < 450 ? "dagre-BT" : "fcose";
      else if (view === "calls" && scope?.startsWith("file:") && n < 260) name = "dagre-LR";
      else name = "fcose";
    }
    let opts;
    if (name.startsWith("dagre")) {
      opts = { name: "dagre", rankDir: name.split("-")[1], nodeSep: 14, rankSep: 70, edgeSep: 6, ranker: "network-simplex",
        animate: false, fit: true, padding: 50 };
    } else if (name === "concentric") {
      opts = { name: "concentric", concentric: (nd) => nd.data("in") || nd.degree(), levelWidth: () => 2, minNodeSpacing: 12,
        animate: false, padding: 30 };
    } else if (name === "grid") {
      opts = { name: "grid", avoidOverlap: true, animate: false, padding: 30, condense: true };
    } else {
      opts = { name: "fcose", quality: n > 900 ? "draft" : "default", randomize: true, animate: false, fit: true,
        nodeRepulsion: () => (this.dense ? 4500 : 7500), idealEdgeLength: () => (this.dense ? 55 : 85), edgeElasticity: () => 0.4, nestingFactor: 0.12,
        padding: 50, gravity: 0.3, numIter: n > 2000 ? 1200 : 2500, packComponents: true, tile: true, nodeSeparation: this.dense ? 25 : 70,
        tilingPaddingVertical: 20, tilingPaddingHorizontal: 20 };
    }
    try {
      cy.layout(opts).run();
    } catch (err) {
      console.warn("layout failed, falling back to grid", err);
      cy.layout({ name: "grid", animate: false }).run();
    }
    if (cy.zoom() > 1.6) { cy.zoom(1.6); cy.center(); }          // tiny graphs: don't blow up
    if (focus) {
      const r = cy.getElementById(focus);
      if (r.nonempty()) { r.select(); }
    }
  }

  _hover(e, on) {
    const node = e.target;
    if (on) {
      this._tipNode(node.data(), e.originalEvent);
      if (this.cy.elements().length < 5000 && !node.isParent()) this._highlight(node, false, true);
    } else {
      this.tip.hidden = true;
      this._restore();
    }
  }

  /** Light up a node's connections and fade the rest. deep: follow calls transitively. */
  _highlight(node, deep, hover = false) {
    const cy = this.cy;
    const out = deep ? node.successors() : node.outgoers();
    const inc = deep ? node.predecessors() : node.incomers();
    const keep = node.union(out).union(inc);
    cy.batch(() => {
      cy.elements().removeClass("faded hot hot-out hot-in hot-cyc n-out n-in pin");
      cy.elements().not(keep).not(keep.ancestors()).addClass("faded");
      out.edges().addClass("hot-out"); out.nodes().addClass("n-out");
      inc.edges().addClass("hot-in"); inc.nodes().addClass("n-in");
      if (!hover) node.addClass("pin");
    });
  }

  _restore() {
    if (this.pinned?.set) { const s = this.pinned.set; this.pinned = null; this.pinSet(s); this.cy.stop(); return; }
    const p = this.pinned && this.cy.getElementById(this.pinned.id);
    if (p && p.nonempty()) this._highlight(p, this.pinned.deep);
    else this.cy.batch(() => { this.cy.elements().removeClass("faded hot hot-out hot-in hot-cyc n-out n-in pin"); });
  }

  /** Keep a node's connections highlighted until the background is clicked (or unpin()). */
  pin(id, deep = false) {
    if (!this.cy || this.cy.elements().length >= 8000) return;
    const n = this.cy.getElementById(id);
    if (n.empty()) return;
    this.pinned = { id, deep };
    this._highlight(n, deep);
  }

  /** Pin a whole set (for example the members of a cycle): those nodes and the edges between them. */
  pinSet(ids) {
    if (!this.cy) return 0;
    const nodes = this.cy.collection(ids.map((id) => this.cy.getElementById(id)).filter((n) => n.nonempty()));
    if (nodes.empty()) return 0;
    const edges = nodes.edgesWith(nodes);
    const keep = nodes.union(edges);
    this.pinned = { set: ids };
    this.cy.batch(() => {
      this.cy.elements().removeClass("faded hot hot-out hot-in hot-cyc n-out n-in pin");
      this.cy.elements().not(keep).not(keep.ancestors()).addClass("faded");
      nodes.addClass("pin"); edges.addClass("hot-cyc");
    });
    this.cy.animate({ fit: { eles: nodes, padding: 120 } }, { duration: 300, complete: () => {
      if (this.cy.zoom() > 1.6) this.cy.zoom({ level: 1.6, renderedPosition: { x: this.cy.width() / 2, y: this.cy.height() / 2 } });
    } });
    return nodes.length;
  }

  unpin() {
    this.pinned = null;
    this.cy?.batch(() => { this.cy.elements().removeClass("faded hot hot-out hot-in hot-cyc n-out n-in pin"); });
  }

  _tipNode(d, ev) {
    const esc = (s) => String(s ?? "").replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[c]);
    const kinds = { function: "Function", method: "Method", class: "Class", scope: "Module-level code", external: d.builtin ? "Built-in" : "Library",
      file: "Module", folder: "Folder", package: "External package", group: "File", classgroup: "Class",
      unresolved: "Call PyMycelium could not resolve" };
    let html = `<b>${esc(d.cls && d.kind === "method" ? d.cls + "." : "")}${esc(d.label)}</b> <span class="k">${kinds[d.kind] || esc(d.kind)}${d.async ? ", async" : ""}${d.ghost ? ", outside this view" : ""}</span>`;
    if (d.fqn && d.kind !== "folder") html += `<div class="p">${esc(d.fqn)}</div>`;
    if (d.path) html += `<div class="p">${esc(d.path)}${d.line > 1 ? ":" + d.line : ""}</div>`;
    if (d.folder) html += `<div class="k">Folder: ${esc(d.folder)}/</div>`;
    const bits = [];
    if (d.loc) bits.push(`${d.loc} lines`);
    if (d.in != null && d.kind !== "file") bits.push(`called from ${d.in} place${d.in === 1 ? "" : "s"}`);
    if (d.out) bits.push(`calls ${d.out}`);
    if (d.classes != null) bits.push(`${d.classes} classes, ${d.functions} functions`);
    if (d.py != null) bits.push(`${d.py} Python files`);
    if (d.methods != null) bits.push(`${d.methods} methods`);
    if (d.bases?.length) bits.push(`inherits ${d.bases.join(", ")}`);
    if (d.decos?.length) bits.push(`decorated with ${d.decos.join(" ")}`);
    if (d.agg) bits.push(`${d.agg} symbols collapsed`);
    if (d.cycle >= 0) bits.push("part of an import cycle");
    if (d.ccycle >= 0) bits.push("part of a call cycle (mutual recursion)");
    if (d.icycle) bits.push("part of an inheritance cycle");
    if (d.error) bits.push(`parse error: ${d.error}`);
    if (bits.length) html += `<div>${esc(bits.join(" · "))}</div>`;
    if (d.doc) html += `<div class="doc">${esc(d.doc)}</div>`;
    if (d.drill) html += `<div class="k">Double-click to open</div>`;
    else if (["function", "method", "scope"].includes(d.kind)) html += `<div class="k">Double-click to trace its calls</div>`;
    this.tip.innerHTML = html;
    this.tip.hidden = false;
    this._moveTip(ev);
  }

  _edgeTip(e) {
    const esc = (x) => String(x ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
    const d = e.target.data();
    const s = esc(this.cy.getElementById(d.source).data("label")), t = esc(this.cy.getElementById(d.target).data("label"));
    const what = { call: "calls", init: "creates", ref: "passes as callback", inherits: "inherits from", has: "has a", creates: "creates",
      uses: "uses", import: "imports", dep: "depends on", calls: "calls into", extimport: "imports", classdep: "depends on",
      unresolved: "calls (unresolved)", decorates: "decorates" }[d.kind] || esc(d.kind);
    let html = `<b>${s}</b> ${what} <b>${t}</b>`;
    if (d.order?.length) html += `<div>Call order: ${d.order.join(", ")}</div>`;
    if (d.sites?.length) html += `<div class="k">Line${d.sites.length > 1 ? "s" : ""} ${d.sites.slice(0, 8).map((x) => x[0]).join(", ")} · click to jump</div>`;
    if (d.names?.length) html += `<div class="p">${esc(d.names.join(", "))}</div>`;
    if (d.w > 1) html += `<div class="k">weight ${d.w}</div>`;
    if (d.lazy) html += `<div class="k">Imported inside a function (lazy)</div>`;
    if (d.cycle) html += `<div class="k">${d.kind === "import" || d.kind === "dep" ? "Part of an import cycle" : d.kind === "inherits" ? "Part of an inheritance cycle" : "Part of a call cycle"}</div>`;
    this.tip.innerHTML = html;
    this.tip.hidden = false;
    this._moveTip(e.originalEvent);
  }

  _moveTip(ev) {
    if (this.tip.hidden || !ev) return;
    const pad = 14, w = this.tip.offsetWidth, h = this.tip.offsetHeight;
    let x = ev.clientX + pad, y = ev.clientY + pad;
    if (x + w > innerWidth - 8) x = ev.clientX - w - pad;
    if (y + h > innerHeight - 8) y = ev.clientY - h - pad;
    this.tip.style.left = `${x}px`; this.tip.style.top = `${y}px`;
  }

  select(id, center = true) {
    if (!this.cy) return false;
    const n = this.cy.getElementById(id);
    if (n.empty()) return false;
    this.cy.$(":selected").unselect();
    n.select();
    if (center) {
      const bb = this.cy.extent(), p = n.position();
      if (p.x < bb.x1 || p.x > bb.x2 || p.y < bb.y1 || p.y > bb.y2) this.cy.animate({ center: { eles: n } }, { duration: 250 });
    }
    return true;
  }

  fit() { this.cy?.fit(undefined, 30); }

  png() {
    if (!this.cy) return;
    const uri = this.cy.png({ full: true, scale: 2, maxWidth: 8000, maxHeight: 8000, bg: css("--paper") });
    const a = document.createElement("a");
    a.href = uri; a.download = "pymycelium-graph.png"; a.click();
  }

  retheme() { if (this.cy) this.cy.style(styles(palette(), this.big, this.dense)); }
}
