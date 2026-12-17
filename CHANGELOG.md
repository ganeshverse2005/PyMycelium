# Changelog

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
