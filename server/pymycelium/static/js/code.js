// Code panel: Monaco (from CDN) with a dependency-free fallback viewer.
// Call sites of the selected function get numbered markers matching the graph's edge numbers,
// and clicking a call in the code jumps to its target.
const MONACO = "https://cdn.jsdelivr.net/npm/monaco-editor@0.52.2/min";
const KW = /\b(def|class|return|if|elif|else|for|while|try|except|finally|with|as|import|from|yield|await|async|lambda|raise|pass|break|continue|in|not|and|or|is|None|True|False|self|global|nonlocal|assert|del|match|case)\b/g;

function loadMonaco() {
  if (window.__monacoPromise) return window.__monacoPromise;
  window.__monacoPromise = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("timeout")), 9000);
    const s = document.createElement("script");
    s.src = `${MONACO}/vs/loader.js`;
    s.onerror = () => { clearTimeout(timer); reject(new Error("offline")); };
    s.onload = () => {
      window.MonacoEnvironment = { getWorkerUrl: () => `data:text/javascript;charset=utf-8,${encodeURIComponent(
        `self.MonacoEnvironment={baseUrl:'${MONACO}/'};importScripts('${MONACO}/vs/base/worker/workerMain.js');`)}` };
      window.require.config({ paths: { vs: `${MONACO}/vs` } });
      window.require(["vs/editor/editor.main"], () => { clearTimeout(timer); resolve(window.monaco); }, reject);
    };
    document.head.appendChild(s);
  });
  return window.__monacoPromise;
}

export class CodeView {
  constructor(el, bar, { onJump }) {
    this.el = el; this.bar = bar; this.onJump = onJump;
    this.mode = null; this.editor = null; this.path = null; this.seq = []; this.decos = null;
    this.ready = loadMonaco().then((m) => this._initMonaco(m)).catch(() => { this.mode = "plain"; });
  }

  _initMonaco(monaco) {
    this.monaco = monaco;
    const dark = document.documentElement.dataset.theme === "dark";
    this.editor = monaco.editor.create(this.el, {
      value: "", language: "python", readOnly: true, automaticLayout: true, minimap: { enabled: true, renderCharacters: false },
      fontFamily: "JetBrains Mono, Consolas, monospace", fontSize: 12.5, lineHeight: 19, scrollBeyondLastLine: false,
      theme: dark ? "vs-dark" : "vs", renderLineHighlight: "none", glyphMargin: false, folding: true,
    });
    this.decos = this.editor.createDecorationsCollection([]);
    this.editor.onMouseDown((e) => {
      const pos = e.target.position;
      if (!pos) return;
      const hit = this.seq.find((r) => r.line === pos.lineNumber && pos.column >= r.col && pos.column <= r.end_col + 2 && r.target);
      if (hit && (e.event.ctrlKey || e.event.metaKey || e.target.type === 6 /* CONTENT_TEXT */ && e.target.detail?.injectedText)) this.onJump(hit);
      else if (hit && e.event.detail === 2) this.onJump(hit);
    });
    this.mode = "monaco";
  }

  theme(dark) { if (this.monaco) this.monaco.editor.setTheme(dark ? "vs-dark" : "vs"); }

  async show(path, content) {
    await this.ready;
    this.path = path;
    this.seq = [];
    this.bar.textContent = path;
    if (this.mode === "monaco") {
      const uri = this.monaco.Uri.parse(`file:///${path}`);
      let model = this.monaco.editor.getModel(uri);
      if (!model) model = this.monaco.editor.createModel(content, "python", uri);
      this.editor.setModel(model);
      this.decos.clear();
      // bound memory: keep at most 30 models
      const models = this.monaco.editor.getModels();
      if (models.length > 30) models.slice(0, models.length - 30).forEach((m) => m !== model && m.dispose());
    } else {
      this._plain(content);
    }
  }

  _plain(content) {
    // single-pass tokenizer: strings, comments and keywords never re-match inside each other's markup
    const esc = (t) => t.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[c]);
    const TOK = new RegExp(`("""[\\s\\S]*?"""|'\'\'[\\s\\S]*?'\'\'|"(?:\\\\.|[^"\\\\])*"|'(?:\\\\.|[^'\\\\])*')|(#.*)|${KW.source}`, "g");
    const lines = content.split("\n");
    const html = lines.map((ln) => {
      let out = "", last = 0;
      for (const m of ln.matchAll(TOK)) {
        out += esc(ln.slice(last, m.index));
        const cls = m[1] ? "st" : m[2] ? "cm" : "kw";
        out += `<span class="${cls}">${esc(m[0])}</span>`;
        last = m.index + m[0].length;
      }
      out += esc(ln.slice(last));
      return `<div>${out || " "}</div>`;
    }).join("");
    this.el.innerHTML = `<pre class="plaincode">${html}</pre>`;
    this.pre = this.el.firstChild;
    this.pre.addEventListener("click", (e) => {
      const m = e.target.closest(".seqmark");
      if (m) { const r = this.seq[+m.dataset.i]; if (r?.target) this.onJump(r); }
    });
  }

  reveal(line, end) {
    if (this.mode === "monaco") {
      this.editor.revealLineInCenterIfOutsideViewport(line);
      this.editor.setSelection(new this.monaco.Range(line, 1, line, 1));
      this._defRange = end ? [line, end] : null;
      this._paintDecos();
    } else if (this.pre) {
      this.pre.querySelectorAll(".hl").forEach((x) => x.classList.remove("hl"));
      const rows = this.pre.children;
      for (let i = line - 1; i < (end || line) && i < rows.length; i++) rows[i]?.classList.add("hl");
      rows[line - 1]?.scrollIntoView({ block: "center" });
    }
  }

  /** rows: [{seq, line, col, end_line, end_col, target, label}] — `n` is the display number. */
  setSequence(rows) {
    this.seq = rows;
    if (this.mode === "monaco") this._paintDecos();
    else if (this.pre) {
      this.pre.querySelectorAll(".seqmark").forEach((x) => x.remove());
      rows.forEach((r, i) => {
        const row = this.pre.children[r.end_line - 1];
        if (!row) return;
        const m = document.createElement("span");
        m.className = "seqmark"; m.dataset.i = i; m.textContent = r.n; m.title = r.label ? `→ ${r.label}` : r.expr;
        row.appendChild(m);
      });
    }
  }

  _paintDecos() {
    if (!this.decos) return;
    const M = this.monaco;
    const d = [];
    if (this._defRange) d.push({ range: new M.Range(this._defRange[0], 1, this._defRange[1], 1), options: { isWholeLine: true, className: "monaco-defline" } });
    for (const r of this.seq) {
      d.push({ range: new M.Range(r.end_line, r.end_col + 1, r.end_line, r.end_col + 1),
        options: { after: { content: ` ${r.n} `, inlineClassName: "monaco-seq" },
          hoverMessage: { value: r.label ? `**${r.n}.** calls \`${r.label}\` — Ctrl+click or double-click to jump` : `**${r.n}.** \`${r.expr}\`` } } });
      if (r.target) d.push({ range: new M.Range(r.line, r.col + 1, r.end_line, r.end_col + 1), options: { inlineClassName: "monaco-callsite" } });
    }
    this.decos.set(d);
  }
}
