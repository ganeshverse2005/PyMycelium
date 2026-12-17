# PyMycelium: Python Code Map

**See the code between the code.** Every call, in the order it runs.

See how the Python code in your workspace fits together. Like the fungal network that quietly connects a forest, your code is held together by calls and imports you can't see. PyMycelium reads your project and draws its **call graph with every call numbered in the order it runs**, along with class, module and folder dependency maps. Each map is linked to your editor.

> **Requires Python 3.10 or newer.** On first use, PyMycelium offers to install the four packages it needs (fastapi, uvicorn, httpx, python-multipart) into a private environment.

![Tracing what a method calls, in execution order](images/screens/trace.png)

## Features

**Calls in execution order.** `f(g(), h())` is drawn as `g` 1, `h` 2, `f` 3, the order Python actually runs them. Double-click any function to trace what it calls, or who calls it, as deep as you like.

**Linked to your code.** Click a node and the file opens in your editor at that function. Press **Ctrl+Alt+G** inside a function to find it in the graph, or turn on `pymycelium.followCursor` to follow your cursor as you move.

![Selecting a method opens its code with numbered call sites](images/screens/code-sync.png)

**Four maps, three zoom levels.** Calls, classes (inheritance, has-a, creates, uses), modules (import cycles in red) and folders. Each one works for the whole workspace, one folder, or one file. Right-click a folder or `.py` file in the Explorer and choose **Visualize with PyMycelium**.

![Class relationships inside a package](images/screens/classes.png)
![Module imports grouped by folder](images/screens/modules.png)

**Hover for context.** Every node shows its file, folder, full name, size, how often it's called and its docstring.

![Hover card](images/screens/hover.png)

**Find every use of anything.** Type `os`, a function or a class in the search box to see how many times it is used, then open the full list grouped by file: called, imported, referenced, used as a decorator or as a base class. The **Stats** tab ranks the most used packages, functions, classes and decorators, and lists functions nothing refers to.

**Decorators on the map.** `@log_calls def ping()` is drawn as an `@` edge from the decorator to what it wraps, for your own decorators, library ones and factories like `@app.route(...)`.

**Anomalies.** The **Anomalies** tab finds call cycles (mutual recursion), recursion, inheritance cycles, import cycles, duplicate definitions and missing base classes, and highlights each cycle in the graph.

**Focus without clutter.** Click a node to keep its connections lit until you click the background (Shift-click follows them all the way); hover still previews others. Hide the files or code panel with `[` and `]` to give the graph the whole window.

**Built for big codebases.** Tested on 10,700 Python files (4.7 million lines, 1.16 million calls). Graphs above your chosen size collapse into files or folders that you double-click to open. Saving a file re-analyses only what changed.

![A 10,000-file project as a folder dependency map](images/screens/large.png)

## Getting started

1. Open a folder that contains Python code.
2. Click **PyMycelium** in the status bar, or run **PyMycelium: Visualize Workspace** from the Command Palette.
3. On first use, choose **Create a private venv** when PyMycelium asks to install its packages.

If your organisation blocks Python in some folders, set **`pymycelium.pythonPath`** to a `python.exe` you are allowed to run. That Python needs the four packages above.

## Commands

| Command | What it does |
|---|---|
| PyMycelium: Visualize Workspace | Analyse the workspace and open the map |
| Visualize with PyMycelium (Explorer right-click) | Open the map scoped to that folder or file |
| PyMycelium: Show Current Function in Graph (`Ctrl+Alt+G`) | Find the function under the cursor |
| PyMycelium: Open Graph in Browser | Open the map in Chrome or Edge instead |
| PyMycelium: Re-analyse Workspace | Force a fresh analysis |
| PyMycelium: Clear Cache | Delete stored analyses (your code is never touched) |
| PyMycelium: Set Up Python Environment | Install or repair the analyzer's packages |
| PyMycelium: Stop Analyzer | Stop the background process |

## Settings

| Setting | Default | |
|---|---|---|
| `pymycelium.pythonPath` | auto | Python used for the analyzer |
| `pymycelium.openIn` | `panel` | `panel` (beside your code) or `browser` |
| `pymycelium.autoRefreshOnSave` | `true` | Re-analyse when Python files change |
| `pymycelium.followCursor` | `false` | Highlight the function under the cursor |
| `pymycelium.port` | `0` | Analyzer port (0 = pick a free one) |

## Privacy and security

* **Your code stays on your computer.** The analyzer runs locally and uploads nothing. It reads files with Python's parser and **never executes your code**.
* It accepts requests only when they are addressed to this computer and come from its own page, so websites and other devices can't query it.
* Each session gets a random secret token, and every request must carry it, so other programs on your PC can't read your code through it either.
* The graph page runs under a strict Content-Security-Policy. Fonts are bundled. The only outside resource is the code viewer (Monaco), loaded from a pinned version on jsDelivr; without it, a built-in viewer is used.
* Cached analyses (`~/.pymycelium`) are stored as plain JSON, never pickle, so a tampered cache file can't run code. Only the 40 most recent projects are kept, and **PyMycelium: Clear Cache** removes everything.
* The analyzer starts only when you use PyMycelium and exits when VS Code closes, including after a crash.

Found a security issue? Please report it privately: see [SECURITY.md](SECURITY.md).

## Limits

Static analysis can't follow calls made through `getattr`, dictionaries of functions, monkey-patching or untyped parameters. These appear as "not resolved" in a function's call list and are never guessed; turn on **Unresolved** to see them in the graph too. Usage counts cover code PyMycelium can resolve: a name reached only through `getattr` or a string is not counted. Memory use is roughly 200 MB per 1,000 Python files while analysing.

## Without VS Code

The analyzer is also a standalone web app. It takes a GitHub link, a folder upload or pasted code:

```
cd server
python -m pip install -r requirements.txt
python run.py          # opens http://127.0.0.1:8000
```

## Feedback

Bugs and ideas: [github.com/ganeshverse2005/PyMycelium/issues](https://github.com/ganeshverse2005/PyMycelium/issues)
