// Virtualised, lazily-loaded file tree. Only rows inside the viewport exist in the DOM, and a
// directory's children are fetched the first time it is expanded — so a repository with
// hundreds of thousands of files scrolls as smoothly as one with ten.
const ROW = 24;

export class FileTree {
  constructor(el, { load, onFile, onFolder }) {
    this.el = el; this.load = load; this.onFile = onFile; this.onFolder = onFolder;
    this.children = new Map();    // dir path -> [entries]
    this.open = new Set([""]);
    this.rows = [];
    this.selected = null;
    this.spacer = document.createElement("div");
    this.spacer.className = "spacer";
    el.addEventListener("scroll", () => this.paint());
    new ResizeObserver(() => this.paint()).observe(el);
    el.addEventListener("click", (e) => this.click(e));
    el.addEventListener("keydown", (e) => this.key(e));
  }

  async reset() {
    this.children.clear();
    this.open = new Set([""]);
    this.selected = null;
    this.el.replaceChildren(this.spacer);
    await this.expand("");
  }

  async expand(path) {
    if (!this.children.has(path)) this.children.set(path, await this.load(path));
    this.open.add(path);
    this.flatten();
  }

  collapse(path) { this.open.delete(path); this.flatten(); }

  async reveal(path) {
    // open every ancestor of `path`, then scroll it into view
    const parts = path.split("/");
    for (let i = 1; i < parts.length; i++) await this.expand(parts.slice(0, i).join("/"));
    this.selected = path;
    this.flatten();
    const idx = this.rows.findIndex((r) => r.path === path);
    if (idx >= 0) {
      const top = idx * ROW;
      if (top < this.el.scrollTop || top > this.el.scrollTop + this.el.clientHeight - ROW)
        this.el.scrollTop = top - this.el.clientHeight / 3;
    }
    this.paint();
  }

  flatten() {
    const out = [];
    const walk = (dir, depth) => {
      for (const c of this.children.get(dir) || []) {
        out.push({ ...c, depth });
        if (c.type === "dir" && this.open.has(c.path)) walk(c.path, depth + 1);
      }
    };
    walk("", 0);
    this.rows = out;
    this.spacer.style.height = `${out.length * ROW}px`;
    this.paint();
  }

  paint() {
    const top = this.el.scrollTop, h = this.el.clientHeight || 600;
    const a = Math.max(0, Math.floor(top / ROW) - 10), b = Math.min(this.rows.length, Math.ceil((top + h) / ROW) + 10);
    const frag = document.createDocumentFragment();
    for (let i = a; i < b; i++) {
      const r = this.rows[i];
      const d = document.createElement("div");
      const off = r.type === "file" && (!r.py || !r.ok);
      d.className = `row ${r.type}${off ? " off" : ""}${r.err ? " err" : ""}${r.path === this.selected ? " sel" : ""}`;
      d.style.top = `${i * ROW}px`;
      d.style.paddingLeft = `${6 + r.depth * 14}px`;
      d.dataset.i = i;
      const tw = r.type === "dir" ? (this.open.has(r.path) ? "▾" : "▸") : "";
      const count = r.type === "dir" ? (r.py ? `${r.py} py` : "") : "";
      d.title = off ? (r.py ? "Too large to analyse" : "Not a Python file") : r.path;
      d.innerHTML = `<span class="tw">${tw}</span><span class="ico"></span><span class="nm"></span><span class="ct">${count}</span>`;
      d.querySelector(".nm").textContent = r.name;
      if (off) d.setAttribute("aria-disabled", "true");
      frag.appendChild(d);
    }
    this.spacer.replaceChildren(frag);
  }

  async click(e) {
    const rowEl = e.target.closest(".row");
    if (!rowEl) return;
    const r = this.rows[+rowEl.dataset.i];
    if (!r) return;
    if (r.type === "dir") {
      if (e.target.classList.contains("tw")) {
        this.open.has(r.path) ? this.collapse(r.path) : await this.expand(r.path);
        return;
      }
      if (!this.open.has(r.path)) await this.expand(r.path);
      this.selected = r.path; this.paint();
      if (r.py) this.onFolder(r.path);
      return;
    }
    if (!r.py || !r.ok) return;
    this.selected = r.path; this.paint();
    this.onFile(r.path);
  }

  key(e) {
    if (!["ArrowDown", "ArrowUp", "Enter", "ArrowRight", "ArrowLeft"].includes(e.key)) return;
    e.preventDefault();
    let i = this.rows.findIndex((r) => r.path === this.selected);
    if (e.key === "ArrowDown") i = Math.min(this.rows.length - 1, i + 1);
    if (e.key === "ArrowUp") i = Math.max(0, i - 1);
    const r = this.rows[i];
    if (!r) return;
    if (e.key === "ArrowRight" && r.type === "dir") return this.expand(r.path);
    if (e.key === "ArrowLeft" && r.type === "dir") return this.collapse(r.path);
    this.selected = r.path;
    if (e.key === "Enter") r.type === "dir" ? r.py && this.onFolder(r.path) : r.py && r.ok && this.onFile(r.path);
    this.reveal(r.path);
  }
}
