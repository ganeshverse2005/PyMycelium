// PyMycelium VS Code extension.
// Starts the bundled Python analyzer on 127.0.0.1, analyses workspace folders in place (no upload),
// shows the map in a webview (or the browser), and keeps editor <-> graph in sync.
const vscode = require("vscode");
const cp = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const net = require("net");
const path = require("path");

const DEPS_CHECK = "import fastapi, uvicorn, httpx, multipart";
let ctx, out, statusItem;
let server = null;            // { proc, port, base, token, python }
let starting = null;          // Promise while the server boots
let panel = null;
let current = { pid: null, root: null, label: null };
let suppressFollowUntil = 0;

// ============================================================== activation
function activate(context) {
  ctx = context;
  out = vscode.window.createOutputChannel("PyMycelium");
  statusItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 50);
  statusItem.text = "$(type-hierarchy) PyMycelium";
  statusItem.tooltip = "Visualize this workspace's Python code";
  statusItem.command = "pymycelium.visualizeWorkspace";
  statusItem.show();

  const reg = (id, fn) => context.subscriptions.push(vscode.commands.registerCommand(id, fn));
  reg("pymycelium.visualizeWorkspace", () => visualize(null));
  reg("pymycelium.visualizeResource", (uri) => visualize(uri || vscode.window.activeTextEditor?.document.uri));
  reg("pymycelium.revealInGraph", () => revealCursor(true));
  reg("pymycelium.openInBrowser", () => openInBrowser());
  reg("pymycelium.refresh", () => refresh(true));
  reg("pymycelium.setupPython", () => setupPython(true));
  reg("pymycelium.clearCache", () => clearCache());
  reg("pymycelium.stopServer", () => { stopServer(); vscode.window.showInformationMessage("PyMycelium analyzer stopped."); });

  // keep the map fresh: re-analysis is incremental (unchanged files are never re-read or re-parsed)
  let timer;
  const schedule = (uri) => {
    if (!current.root || !cfg().get("autoRefreshOnSave")) return;
    if (uri && !isInside(uri.fsPath, current.root)) return;
    clearTimeout(timer);
    timer = setTimeout(() => refresh(false), 1200);
  };
  context.subscriptions.push(
    vscode.workspace.onDidSaveTextDocument((d) => d.languageId === "python" && schedule(d.uri)),
    (() => { const w = vscode.workspace.createFileSystemWatcher("**/*.py", false, true, false);
      w.onDidCreate(schedule); w.onDidDelete(schedule); return w; })(),
  );

  let follow;
  context.subscriptions.push(vscode.window.onDidChangeTextEditorSelection((e) => {
    if (!cfg().get("followCursor") || e.textEditor.document.languageId !== "python") return;
    clearTimeout(follow);
    follow = setTimeout(() => revealCursor(false), 350);
  }));
}

function deactivate() { stopServer(); }

const cfg = () => vscode.workspace.getConfiguration("pymycelium");
const isInside = (p, root) => {
  const rel = path.relative(root, p);
  return !!rel && !rel.startsWith("..") && !path.isAbsolute(rel);
};

// ============================================================== python discovery
function run(cmd, args, opts = {}) {
  return new Promise((resolve) => {
    let stdout = "", stderr = "";
    let p;
    try { p = cp.spawn(cmd, args, { windowsHide: true, ...opts }); }
    catch (e) { return resolve({ code: -1, stdout, stderr: String(e) }); }
    p.stdout?.on("data", (d) => { stdout += d; opts.onData?.(String(d)); });
    p.stderr?.on("data", (d) => { stderr += d; opts.onData?.(String(d)); });
    p.on("error", (e) => resolve({ code: -1, stdout, stderr: String(e) }));
    p.on("close", (code) => resolve({ code, stdout, stderr }));
  });
}

function venvPython() {
  const dir = path.join(ctx.globalStorageUri.fsPath, "venv");
  return process.platform === "win32" ? path.join(dir, "Scripts", "python.exe") : path.join(dir, "bin", "python");
}

/** Candidate interpreters as [cmd, prefixArgs]. */
function candidates() {
  const list = [];
  const configured = cfg().get("pythonPath");
  if (configured) list.push([configured, []]);
  if (fs.existsSync(venvPython())) list.push([venvPython(), []]);
  if (process.platform === "win32") list.push(["py", ["-3"]]);
  list.push(["python", []], ["python3", []]);
  return list;
}

/** First interpreter that has the analyzer's dependencies, else first one that runs at all. */
async function findPython() {
  let fallback = null;
  for (const [cmd, pre] of candidates()) {
    const ok = await run(cmd, [...pre, "-c", DEPS_CHECK]);
    if (ok.code === 0) return { cmd, pre, ready: true };
    if (!fallback) {
      const any = await run(cmd, [...pre, "-c", "import sys; print(sys.version_info >= (3, 10))"]);
      if (any.code === 0 && any.stdout.trim() === "True") fallback = { cmd, pre, ready: false };
      else if (any.code !== 0) out.appendLine(`[python] ${cmd}: ${(any.stderr || "").trim().split("\n").pop()}`);
    }
  }
  return fallback;
}

async function setupPython(interactive) {
  const py = await findPython();
  if (py?.ready && interactive) {
    vscode.window.showInformationMessage(`PyMycelium is ready (using ${py.cmd}).`);
    return py;
  }
  if (!py) {
    const pick = await vscode.window.showErrorMessage(
      "PyMycelium needs Python 3.10 or newer, but none could be started (it may be blocked by your system's application policy).",
      "Choose python.exe…", "Show log");
    if (pick === "Choose python.exe…") return choosePython();
    if (pick === "Show log") out.show();
    return null;
  }
  const choice = await vscode.window.showWarningMessage(
    "PyMycelium needs a few Python packages (fastapi, uvicorn, httpx, python-multipart). Install them now?",
    { modal: true },
    "Create a private venv (recommended)", `Install with ${py.cmd} --user`, "Choose python.exe…");
  if (!choice) return null;
  if (choice.startsWith("Choose")) return choosePython();
  const req = path.join(ctx.extensionPath, "server", "requirements.txt");
  return vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: "PyMycelium: installing Python packages", cancellable: false },
    async (progress) => {
      out.show(true);
      const log = (d) => { out.append(d); const line = d.trim().split("\n").pop(); if (line) progress.report({ message: line.slice(0, 80) }); };
      let target = py;
      if (choice.startsWith("Create")) {
        fs.mkdirSync(ctx.globalStorageUri.fsPath, { recursive: true });
        const v = await run(py.cmd, [...py.pre, "-m", "venv", path.join(ctx.globalStorageUri.fsPath, "venv")], { onData: log });
        if (v.code !== 0 || !fs.existsSync(venvPython())) {
          vscode.window.showErrorMessage("Could not create the venv. Try “Install with --user” or choose an existing python.exe in settings (pymycelium.pythonPath).");
          return null;
        }
        target = { cmd: venvPython(), pre: [] };
        await run(target.cmd, ["-m", "pip", "install", "--upgrade", "pip"], { onData: log });
        const r = await run(target.cmd, ["-m", "pip", "install", "-r", req], { onData: log });
        if (r.code !== 0) { vscode.window.showErrorMessage(`Installing packages failed. See the PyMycelium output for details.`); return null; }
      } else {
        const r = await run(py.cmd, [...py.pre, "-m", "pip", "install", "--user", "-r", req], { onData: log });
        if (r.code !== 0) { vscode.window.showErrorMessage(`Installing packages failed. See the PyMycelium output for details.`); return null; }
      }
      const check = await run(target.cmd, [...target.pre, "-c", DEPS_CHECK]);
      if (check.code !== 0) {
        if (/blocked|policy|denied/i.test(check.stderr)) vscode.window.showErrorMessage("Windows blocked the new Python. Set pymycelium.pythonPath to a python.exe you are allowed to run.");
        else vscode.window.showErrorMessage("Packages installed but could not be imported. See the PyMycelium output.");
        out.appendLine(check.stderr);
        return null;
      }
      vscode.window.showInformationMessage("PyMycelium is ready.");
      return { ...target, ready: true };
    });
}

async function choosePython() {
  const picked = await vscode.window.showOpenDialog({ canSelectMany: false, title: "Choose the python.exe PyMycelium should use",
    filters: process.platform === "win32" ? { Python: ["exe"] } : undefined });
  if (!picked?.length) return null;
  await cfg().update("pythonPath", picked[0].fsPath, vscode.ConfigurationTarget.Global);
  return setupPython(false);
}

// ============================================================== server lifecycle
function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.unref();
    s.on("error", reject);
    s.listen(0, "127.0.0.1", () => { const { port } = s.address(); s.close(() => resolve(port)); });
  });
}

function request(method, urlPath, body, headers = {}) {
  return new Promise((resolve, reject) => {
    const data = body ? JSON.stringify(body) : null;
    const req = http.request({ host: "127.0.0.1", port: server.port, path: urlPath, method, timeout: 120000,
      headers: { "x-pyviz-token": server.token, ...(data ? { "content-type": "application/json", "content-length": Buffer.byteLength(data) } : {}), ...headers } }, (res) => {
      let buf = "";
      res.on("data", (d) => (buf += d));
      res.on("end", () => {
        let json = null;
        try { json = JSON.parse(buf); } catch { /* not json */ }
        if (res.statusCode >= 400) reject(new Error(json?.detail || `HTTP ${res.statusCode}`));
        else resolve(json);
      });
    });
    req.on("error", reject);
    req.on("timeout", () => req.destroy(new Error("timeout")));
    if (data) req.write(data);
    req.end();
  });
}

async function ensureServer() {
  if (server) return server;
  if (starting) return starting;
  starting = (async () => {
    let py = await findPython();
    if (!py?.ready) py = await setupPython(false);
    if (!py?.ready) throw new Error("Python environment is not ready");
    const port = cfg().get("port") || (await freePort());
    const token = crypto.randomBytes(24).toString("hex");
    const serverDir = path.join(ctx.extensionPath, "server");
    out.appendLine(`[pymycelium] starting analyzer with ${py.cmd} on port ${port}`);
    const proc = cp.spawn(py.cmd, [...py.pre, "run.py", "--no-browser", "--port", String(port)], {
      cwd: serverDir, windowsHide: true,
      env: { ...process.env, PYVIZ_LOCAL_TOKEN: token, PYVIZ_PARENT_PID: String(process.pid), PYTHONUNBUFFERED: "1", PYTHONIOENCODING: "utf-8" },
      // No stdin at all: on Windows a pending read on an inherited stdin pipe blocks the parser
      // worker processes. The analyzer instead exits when this (VS Code's) process disappears.
      stdio: ["ignore", "pipe", "pipe"],
    });
    proc.stdout.on("data", (d) => out.append(String(d)));
    proc.stderr.on("data", (d) => out.append(String(d)));
    server = { proc, port, token, base: `http://127.0.0.1:${port}`, python: py.cmd };
    let exited = false;
    proc.on("exit", (code) => {
      exited = true;
      out.appendLine(`[pymycelium] analyzer exited (${code})`);
      if (server?.proc === proc) server = null;
    });
    const t0 = Date.now();
    while (Date.now() - t0 < 45000) {
      if (exited) { out.show(true); throw new Error("The analyzer stopped while starting. See the PyMycelium output."); }
      try { await request("GET", "/api/projects"); return server; } catch { await new Promise((r) => setTimeout(r, 300)); }
    }
    stopServer();
    throw new Error("The analyzer did not start within 45 s. See the PyMycelium output.");
  })();
  try { return await starting; } finally { starting = null; }
}

function stopServer() {
  if (server?.proc && !server.proc.killed) {
    try { server.proc.kill(); } catch { /* already gone */ }
  }
  server = null;
}

// ============================================================== analysis
async function analyse(root, silent) {
  await ensureServer();
  const job = await request("POST", "/api/ingest/local", { path: root }, { "x-pyviz-token": server.token });
  const poll = async (report) => {
    for (;;) {
      const s = await request("GET", `/api/jobs/${job.id}`);
      if (s.status === "done") return s.result;
      if (s.status === "error") throw new Error(s.error || "analysis failed");
      report?.(s);
      await new Promise((r) => setTimeout(r, 350));
    }
  };
  if (silent) {
    statusItem.text = "$(sync~spin) PyMycelium";
    try { return await poll(); } finally { statusItem.text = "$(type-hierarchy) PyMycelium"; }
  }
  return vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: `PyMycelium: analysing ${path.basename(root)}` },
    (progress) => poll((s) => progress.report({ message: s.total ? `${s.stage} — ${s.done.toLocaleString()} / ${s.total.toLocaleString()}` : s.stage })));
}

function workspaceRootFor(uri) {
  const folders = vscode.workspace.workspaceFolders || [];
  if (uri) {
    const f = vscode.workspace.getWorkspaceFolder(uri);
    if (f) return f.uri.fsPath;
  }
  if (folders.length === 1) return folders[0].uri.fsPath;
  return null;
}

async function visualize(uri, forceBrowser = false) {
  try {
    let root = workspaceRootFor(uri);
    if (!root) {
      const folders = vscode.workspace.workspaceFolders || [];
      if (!folders.length) {
        const pick = await vscode.window.showOpenDialog({ canSelectFolders: true, canSelectFiles: false, title: "Choose a folder to visualize" });
        if (!pick?.length) return;
        root = pick[0].fsPath;
      } else {
        const f = await vscode.window.showWorkspaceFolderPick({ placeHolder: "Which folder should PyMycelium map?" });
        if (!f) return;
        root = f.uri.fsPath;
      }
    }
    const res = await analyse(root, false);
    current = { pid: res.project, root, label: res.label };
    let scope = "global";
    if (uri && uri.fsPath !== root && isInside(uri.fsPath, root)) {
      const rel = path.relative(root, uri.fsPath).split(path.sep).join("/");
      let isDir = false;
      try { isDir = fs.statSync(uri.fsPath).isDirectory(); } catch { /* deleted */ }
      scope = `${isDir ? "folder" : "file"}:${rel}`;
    }
    await show(scope, forceBrowser);
  } catch (e) {
    vscode.window.showErrorMessage(`PyMycelium: ${e.message}`, "Show log").then((x) => x && out.show());
  }
}

async function refresh(manual) {
  if (!current.root) return manual ? visualize(null) : undefined;
  try {
    const res = await analyse(current.root, !manual);
    current.pid = res.project;
    if (res.changed || manual) panel?.webview.postMessage({ type: "pyviz-refresh", pid: res.project });
  } catch (e) {
    out.appendLine(`[pymycelium] refresh failed: ${e.message}`);
  }
}

// ============================================================== views
async function show(scope, forceBrowser = false) {
  const hash = `#${new URLSearchParams({ p: current.pid, v: "calls", s: scope, t: server.token })}`;
  if (forceBrowser || cfg().get("openIn") === "browser") {
    const ext = await vscode.env.asExternalUri(vscode.Uri.parse(`${server.base}/`));
    return vscode.env.openExternal(vscode.Uri.parse(`${ext.toString(true).replace(/\/$/, "")}/${hash}`));
  }
  if (panel && panel.port !== server.port) {        // analyzer restarted on another port: re-point
    panel.dispose();
    panel = null;
  }
  if (panel) {
    panel.reveal(panel.viewColumn ?? vscode.ViewColumn.Beside, false);
    panel.title = `PyMycelium: ${current.label}`;
    panel.webview.postMessage({ type: "pyviz-project", pid: current.pid, scope });
    return;
  }
  const ext = await vscode.env.asExternalUri(vscode.Uri.parse(`${server.base}/`));
  const origin = ext.toString(true).replace(/\/$/, "");
  panel = vscode.window.createWebviewPanel("pymycelium", `PyMycelium: ${current.label}`, { viewColumn: vscode.ViewColumn.Beside, preserveFocus: false },
    { enableScripts: true, retainContextWhenHidden: true });
  panel.port = server.port;
  panel.iconPath = new vscode.ThemeIcon("type-hierarchy");
  panel.webview.html = webviewHtml(`${origin}/?embed=vscode${hash}`, origin);
  panel.onDidDispose(() => { panel = null; });
  panel.webview.onDidReceiveMessage((m) => onPageMessage(m));
}

function webviewHtml(src, origin) {
  const nonce = crypto.randomBytes(16).toString("base64");
  return `<!DOCTYPE html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; frame-src ${origin} http://127.0.0.1:* http://localhost:*; style-src 'unsafe-inline'; script-src 'nonce-${nonce}';">
<style>html,body{margin:0;padding:0;height:100%;overflow:hidden;background:transparent}iframe{border:0;width:100%;height:100vh;display:block}</style>
</head><body><iframe id="f" src="${src}" allow="clipboard-read; clipboard-write"></iframe>
<script nonce="${nonce}">
  const vscode = acquireVsCodeApi();
  const frame = document.getElementById("f");
  window.addEventListener("message", (e) => {
    const m = e.data;
    if (!m || typeof m.type !== "string" || !m.type.startsWith("pyviz-")) return;
    if (e.source === frame.contentWindow) vscode.postMessage(m);      // page -> extension
    else frame.contentWindow.postMessage(m, "*");                     // extension -> page
  });
</script></body></html>`;
}

async function onPageMessage(m) {
  if (m?.type !== "pyviz-open" || !current.root || typeof m.path !== "string" || m.path.length > 4096) return;
  if (!Number.isFinite(m.line) || !Number.isFinite(m.end ?? m.line)) return;
  const abs = path.resolve(current.root, m.path);
  if (!isInside(abs, current.root)) return;                      // never open anything outside the workspace
  try {
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(abs));
    const line = Math.max(0, (m.line || 1) - 1);
    const end = Math.max(line, (m.end || m.line || 1) - 1);
    suppressFollowUntil = Date.now() + 1000;
    const editor = await vscode.window.showTextDocument(doc, { viewColumn: vscode.ViewColumn.One, preserveFocus: true, preview: true });
    const range = new vscode.Range(line, 0, line, 0);
    editor.selection = new vscode.Selection(range.start, range.start);
    editor.revealRange(new vscode.Range(line, 0, end, 0), vscode.TextEditorRevealType.InCenterIfOutsideViewport);
    flash(editor, line, end);
  } catch (e) {
    out.appendLine(`[pymycelium] could not open ${abs}: ${e.message}`);
  }
}

const flashDeco = vscode.window.createTextEditorDecorationType({ isWholeLine: true, backgroundColor: new vscode.ThemeColor("editor.rangeHighlightBackground") });
function flash(editor, line, end) {
  editor.setDecorations(flashDeco, [new vscode.Range(line, 0, end, 0)]);
  setTimeout(() => editor.setDecorations(flashDeco, []), 1600);
}

async function revealCursor(explicit) {
  const ed = vscode.window.activeTextEditor;
  if (!ed || ed.document.languageId !== "python") return;
  if (!explicit && Date.now() < suppressFollowUntil) return;
  const file = ed.document.uri.fsPath;
  if (!current.root || !isInside(file, current.root)) {
    if (!explicit) return;
    await visualize(ed.document.uri);
    if (!current.root) return;
  }
  if (!panel) {
    if (!explicit) return;
    await show("global");
    await new Promise((r) => setTimeout(r, 1500));
  }
  const rel = path.relative(current.root, file).split(path.sep).join("/");
  panel?.reveal(undefined, true);
  panel?.webview.postMessage({ type: "pyviz-reveal", path: rel, line: ed.selection.active.line + 1 });
}

async function clearCache() {
  try {
    await ensureServer();
    const info = await request("GET", "/api/admin/cache", null, { "x-pyviz-token": server.token });
    const mb = (info.bytes / 1e6).toFixed(1);
    const ok = await vscode.window.showWarningMessage(
      `Delete PyMycelium's cache (${mb} MB, ${info.projects} analysed projects)? Your code is not touched; projects are re-analysed next time you open them.`,
      { modal: true }, "Clear cache");
    if (ok !== "Clear cache") return;
    const res = await request("POST", "/api/admin/clear", {}, { "x-pyviz-token": server.token });
    current = { pid: null, root: null, label: null };
    panel?.dispose();
    vscode.window.showInformationMessage(`PyMycelium cache cleared (now ${(res.bytes / 1e6).toFixed(1)} MB).`);
  } catch (e) {
    vscode.window.showErrorMessage(`PyMycelium: ${e.message}`);
  }
}

async function openInBrowser() {
  try {
    if (!current.pid || !server) return visualize(current.root ? vscode.Uri.file(current.root) : null, true);
    const ext = await vscode.env.asExternalUri(vscode.Uri.parse(`${server.base}/`));
    vscode.env.openExternal(vscode.Uri.parse(`${ext.toString(true).replace(/\/$/, "")}/#${new URLSearchParams({ p: current.pid, v: "calls", s: "global", t: server.token })}`));
  } catch (e) {
    vscode.window.showErrorMessage(`PyMycelium: ${e.message}`);
  }
}

module.exports = { activate, deactivate };
