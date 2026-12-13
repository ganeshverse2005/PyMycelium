# Changelog

## 1.0.0
- Call graph with every call numbered in execution order; trace callers / callees to any depth
- Class (inheritance, has-a, creates, uses), module (with import-cycle detection) and folder graphs
- Whole workspace, folder or single-file scope; automatic collapsing for very large codebases
- Click a node to open the code in the editor; Ctrl+Alt+G shows the current function in the graph
- Incremental re-analysis on save; content-addressed cache with automatic pruning
- Analyzer runs locally, accepts requests only from this computer, and exits with VS Code
