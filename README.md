# Houdini MCP bridge

Claude drives a **live SideFX Houdini session** through MCP — the Houdini analogue of a
TouchDesigner MCP bridge. Design chosen 2026-07-16: MCP server, live GUI session, curated
tools + python escape hatch, registered in the project's `.mcp.json`.

```
Claude Code ── stdio (JSON-RPC / MCP) ──> mcp_server.py ── TCP 127.0.0.1:18811 ──> houdini_bridge.py
                                          (any Python 3,                           (inside Houdini,
                                           zero deps)                              GUI or hython)
```

## Files

| File | Runs where | What it is |
|---|---|---|
| `mcp_server.py` | launched by Claude Code (any Python 3.8+) | stdlib-only stdio MCP server; forwards tool calls to the bridge |
| `houdini_bridge.py` | inside Houdini (GUI or hython) | TCP listener executing ops via HOM; GUI-safe (main-thread via `hdefereval`) |
| `vex_cheatsheet.md` | served by the `get_vex_cheatsheet` tool | compact VEX correctness sheet distilled from a longer VEX reference |
| `houdini_pkg/` | Houdini package | autostarts the bridge in GUI sessions |

## Setup

1. **MCP registration** — add server `houdini` (`python mcp_server.py`) to the `.mcp.json`
   of your project. New Claude Code sessions in that project get the tools automatically.
2. **Bridge autostart** — a package file `<Houdini user pref dir>/packages/claude_bridge.json`
   points at `houdini_pkg/`, whose `python3.11libs/pythonrc.py` starts the bridge in every
   **GUI** Houdini launch (hython/batch sessions are skipped unless `HOUDINI_MCP_FORCE=1`).

Manual start (if the package isn't installed, or in an already-running session):

```python
# Houdini: Windows ▸ Python Shell
import sys; sys.path.insert(0, r"<path to this repo>")
import houdini_bridge; houdini_bridge.start()
```

Headless bridge for testing / batch:

```
"C:\Program Files\Side Effects Software\Houdini 21.0.671\bin\hython.exe" houdini_bridge.py
```

## Tools

`get_scene_info` · `get_nodes` · `create_node` · `set_parameters` · `get_parameters` ·
`get_node_errors` (cooks first; `recurse` sweeps descendants) · `get_geometry_stats` ·
`delete_node` · `execute_python` (escape hatch: persistent namespace, `hou` in scope,
single expression returns its value, else assign to `result`) · `get_vex_cheatsheet`
(**call before writing any wrangle code**).

Parameter values: scalar for single parms, list for tuples — `{"t": [0, 2, 0], "scale": 0.5}`.

Config via env on the server entry in `.mcp.json`: `HOUDINI_MCP_PORT` (default 18811),
`HOUDINI_MCP_TIMEOUT` (per-call seconds, default 180).

## Verified

End-to-end tested 2026-07-16 against real hython 21.0.671 (19-step run: scene build,
wrangle wiring, per-parm error reporting, VEX compile errors surfaced through
`get_node_errors`, geometry stats, delete, persistent exec namespace). Note: `frac()`
**does** exist in H21 VEX — the older reference doc claims otherwise; the cheat-sheet
carries the correction.

## Security posture (deliberate)

`execute_python` is arbitrary code execution inside Houdini, by design — same trust model
as the TouchDesigner MCP bridge's `execute_python_script`: the code author is Claude in an
authorized local session, not an untrusted small LLM. The bridge binds to 127.0.0.1 only.
The old `files2.zip` draft's substring-blocklist "sandbox" was rejected as security theater
(see the consolidated report §2.3).
