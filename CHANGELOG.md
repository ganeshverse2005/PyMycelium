# Changelog

## 2.0.0 — usages, decorators and anomalies
**Find every use of anything**
- Type a name in the search box (for example `os`, a function or a class) to see how many times it is used
  and in how many files. Pick it to list every occurrence, grouped by file: called, imported, referenced,
  used as a decorator or as a base class, with the function it happens in. Click one to open the line.
- Packages roll up their members: `os` counts `import os`, `os.getcwd()`, `os.path.join()` and `os.sep`.
- New **Stats** tab: most used packages, functions, classes, decorators, modules and built-ins, the files
  with the most uses, and functions nothing in the project refers to.

**Decorators are mapped**
- `@log_calls def ping()` is drawn as a dashed `@` edge from `log_calls` to `ping`, for project decorators,
  library decorators and factories like `@app.route(...)`. Decorated nodes get a double gold border.
- Details list a function's decorators in the order they apply, and everything a decorator wraps.

**Anomalies**
- New **Anomalies** tab with a count badge: call cycles (mutual recursion), recursive functions,
  inheritance cycles, import cycles, functions or classes defined twice, base classes that can't be
  found, and files that don't parse. **Show in graph** highlights a cycle in red.

**Easier to read graphs**
- Click a node to keep its connections lit (green: what it calls, blue: who calls it) until you click the
  background or press Escape. Shift-click follows the calls all the way. Hover still previews.
- The files panel and the code panel can be hidden: header buttons, the arrow on each divider,
  double-click a divider, or press `[` and `]`.
- New **Unresolved** toggle shows calls PyMycelium could not resolve (such as `url.strip()` on an
  unannotated parameter), so the graph matches the code. `def f(sep=",")` now types `sep` as a string.

**Under the hood**
- On Windows the analyzer runs in a kill-on-close job object, so its parser processes always end with it,
  and it watches VS Code through a process handle instead of polling the process ID. On Linux it uses a
  pidfd, and parser workers ask to be stopped when their parent dies.
- Project views are built off the server's event loop, so large projects no longer stall other requests.
- Analyses from 1.x are re-done once after updating (new cache format).

## 1.0.2 — Windows fix
- Fixed: on Windows, analysis could stay at "parsing 0 / N" forever. The analyzer's crash watchdog read
  from a stdin pipe that the parser worker processes inherited, and Windows blocked them. It now watches
  VS Code's process ID instead and gets no stdin at all.
- If parallel parsing ever stops making progress for 60 seconds, PyMycelium finishes in a single process
  instead of waiting forever.
- Parser worker processes are stopped when the analyzer exits.

## 1.0.1 — security and reliability update
- Every request to the local analyzer now needs the per-session token, so other programs on your PC can't read your code through it
- Fixed HTML injection in graph hover cards (a file name could inject markup); added a strict Content-Security-Policy as a second layer
- The page only accepts messages from VS Code itself
- Graph cache switched from pickle to JSON, so a tampered cache can't execute code
- Size limits on uploads and on graph requests; stricter GitHub URL validation; constant-time token checks
- A crashing parser worker no longer fails the whole analysis; deep inheritance chains can't crash linking
- Fonts are bundled (no Google Fonts requests); dependency versions pinned to tested ranges
- New screenshots; SECURITY.md, Dependabot and CI added to the repository

## 1.0.0
- Call graph with every call numbered in execution order; trace callers / callees to any depth
- Class (inheritance, has-a, creates, uses), module (with import-cycle detection) and folder graphs
- Whole workspace, folder or single-file scope; automatic collapsing for very large codebases
- Click a node to open the code in the editor; Ctrl+Alt+G shows the current function in the graph
- Incremental re-analysis on save; content-addressed cache with automatic pruning
- Analyzer runs locally, accepts requests only from this computer, and exits with VS Code
