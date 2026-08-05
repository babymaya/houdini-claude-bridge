"""
Houdini MCP server — stdio Model Context Protocol server that exposes a live
Houdini session (GUI or hython) to Claude as a set of tools.

Zero third-party dependencies: speaks newline-delimited JSON-RPC 2.0 over
stdin/stdout (the MCP stdio transport) directly, and forwards each tool call
as one JSON line over TCP to houdini_bridge.py running inside Houdini
(127.0.0.1:18811 by default, override with HOUDINI_MCP_PORT).

Register in .mcp.json:
    {"mcpServers": {"houdini": {"type": "stdio",
                                "command": "python",
                                "args": ["<this file>"]}}}
"""

import json
import os
import socket
import sys
from pathlib import Path

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = int(os.environ.get("HOUDINI_MCP_PORT", "18811"))
BRIDGE_CONNECT_TIMEOUT = 5
BRIDGE_CALL_TIMEOUT = int(os.environ.get("HOUDINI_MCP_TIMEOUT", "180"))

SERVER_NAME = "houdini-mcp"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2025-06-18"

CHEATSHEET_PATH = Path(__file__).with_name("vex_cheatsheet.md")

INSTRUCTIONS = (
    "Drives a live SideFX Houdini session (GUI or hython) over a local bridge. "
    "Start Houdini and the Claude Bridge before calling tools (see "
    "projects/3d/houdini/mcp/README.md). Prefer the structured tools "
    "(create_node, set_parameters, ...) and use execute_python for anything "
    "not covered. IMPORTANT: before writing any VEX / wrangle code, call "
    "get_vex_cheatsheet — it lists real signatures and the recurring "
    "hallucinated-VEX mistakes to avoid."
)


# --------------------------------------------------------------------------
# tool definitions  (bridge_op None => handled locally)
# --------------------------------------------------------------------------

def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required)}

NODE_PATH = {"type": "string", "description": "Absolute node path, e.g. /obj/geo1 or /obj/geo1/box1"}

TOOLS = [
    {
        "name": "get_scene_info",
        "bridge_op": "get_scene_info",
        "description": "Get info about the live Houdini session: hip file, Houdini version, fps, current frame, frame range, unsaved changes. Also the cheapest way to check the bridge is up.",
        "inputSchema": _schema({}),
    },
    {
        "name": "get_nodes",
        "bridge_op": "get_nodes",
        "description": "List the child nodes of a network path (default /obj): name, path, type, category, display flag.",
        "inputSchema": _schema({
            "parent_path": {"type": "string", "description": "Network to list, e.g. /obj or /obj/geo1 (default /obj)"},
        }),
    },
    {
        "name": "create_node",
        "bridge_op": "create_node",
        "description": "Create a node inside a parent network, optionally set parameters, and (for SOPs) set the display/render flags. Returns the new node's path plus any cook errors/warnings.",
        "inputSchema": _schema({
            "parent_path": {"type": "string", "description": "Parent network, e.g. /obj or /obj/geo1"},
            "node_type": {"type": "string", "description": "Node type name, e.g. geo, box, attribwrangle, sphere"},
            "name": {"type": "string", "description": "Optional node name"},
            "parameters": {"type": "object", "description": "Optional {parm_name: value}; use a list for tuples, e.g. {\"t\": [0, 1, 0]}"},
            "set_display": {"type": "boolean", "description": "Set display+render flags on the new node (default true)"},
        }, required=["parent_path", "node_type"]),
    },
    {
        "name": "set_parameters",
        "bridge_op": "set_parameters",
        "description": "Set parameters on an existing node. Values: number/string for scalar parms, list for tuples (e.g. {\"t\": [0, 2, 0], \"scale\": 0.5, \"snippet\": \"@P.y += 1;\"}). Reports per-parameter success/failure.",
        "inputSchema": _schema({
            "node_path": NODE_PATH,
            "parameters": {"type": "object", "description": "{parm_name: value}"},
        }, required=["node_path", "parameters"]),
    },
    {
        "name": "get_parameters",
        "bridge_op": "get_parameters",
        "description": "Read parameter values from a node. With 'names', returns those; without, returns every parameter that differs from its default.",
        "inputSchema": _schema({
            "node_path": NODE_PATH,
            "names": {"type": "array", "items": {"type": "string"}, "description": "Optional parameter names to read"},
        }, required=["node_path"]),
    },
    {
        "name": "get_node_errors",
        "bridge_op": "get_node_errors",
        "description": "Cook a node and return its errors and warnings. With recurse=true, also reports every descendant that has issues. Call this after building a network to verify it actually cooks.",
        "inputSchema": _schema({
            "node_path": NODE_PATH,
            "recurse": {"type": "boolean", "description": "Also check all descendants (default false)"},
        }, required=["node_path"]),
    },
    {
        "name": "get_geometry_stats",
        "bridge_op": "get_geometry_stats",
        "description": "Get cooked-geometry statistics for a SOP node (or an OBJ container's display SOP): point/prim/vertex counts, attribute names, bounding box. Use to verify generated geometry is what you intended.",
        "inputSchema": _schema({"node_path": NODE_PATH}, required=["node_path"]),
    },
    {
        "name": "delete_node",
        "bridge_op": "delete_node",
        "description": "Delete (destroy) the node at the given path.",
        "inputSchema": _schema({"node_path": NODE_PATH}, required=["node_path"]),
    },
    {
        "name": "execute_python",
        "bridge_op": "execute_python",
        "description": "Escape hatch: run arbitrary Python in the live Houdini session with `hou` in scope. A single expression returns its value; in multi-line code, assign to `result` to return a value. stdout is captured. The namespace persists across calls. Use the structured tools first; use this for anything they don't cover (node wiring, hou.hipFile.save(), keyframes, ...).",
        "inputSchema": _schema({
            "code": {"type": "string", "description": "Python source to execute inside Houdini"},
        }, required=["code"]),
    },
    {
        "name": "get_vex_cheatsheet",
        "bridge_op": None,
        "description": "REQUIRED READING before writing any VEX / wrangle snippet: compact correctness sheet of real VEX signatures and the recurring mistakes (CHOP statelessness, Run Over: Detail for addpoint/addprim, nearpoints/getbbox/chop signatures, no frac(), seeded rand()).",
        "inputSchema": _schema({}),
    },
]


# --------------------------------------------------------------------------
# bridge client
# --------------------------------------------------------------------------

def call_bridge(op, args):
    try:
        conn = socket.create_connection((BRIDGE_HOST, BRIDGE_PORT),
                                        timeout=BRIDGE_CONNECT_TIMEOUT)
    except OSError as e:
        raise BridgeUnavailable(
            f"Cannot reach the Houdini bridge at {BRIDGE_HOST}:{BRIDGE_PORT} ({e}). "
            "Start Houdini, then start the bridge: in a Python Shell run "
            "`import sys; sys.path.insert(0, r'" + str(Path(__file__).parent) + "'); "
            "import houdini_bridge; houdini_bridge.start()` — or install the "
            "claude_bridge package for autostart (see README.md)."
        )
    with conn:
        conn.settimeout(BRIDGE_CALL_TIMEOUT)
        with conn.makefile("rw", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps({"id": 1, "op": op, "args": args}) + "\n")
            f.flush()
            line = f.readline()
    if not line.strip():
        raise RuntimeError("Bridge closed the connection without a response")
    reply = json.loads(line)
    if not reply.get("ok"):
        msg = reply.get("error", "unknown bridge error")
        tb = reply.get("traceback")
        raise ToolError(msg + (f"\n{tb}" if tb else ""))
    return reply.get("result")


class BridgeUnavailable(Exception):
    pass


class ToolError(Exception):
    pass


# --------------------------------------------------------------------------
# tool dispatch
# --------------------------------------------------------------------------

def run_tool(name, arguments):
    tool = next((t for t in TOOLS if t["name"] == name), None)
    if tool is None:
        raise ToolError(f"Unknown tool: {name}")
    if tool["bridge_op"] is None:
        if name == "get_vex_cheatsheet":
            return CHEATSHEET_PATH.read_text(encoding="utf-8")
        raise ToolError(f"No local handler for tool: {name}")
    result = call_bridge(tool["bridge_op"], arguments or {})
    return result if isinstance(result, str) else json.dumps(result, indent=2)


# --------------------------------------------------------------------------
# JSON-RPC / MCP stdio loop
# --------------------------------------------------------------------------

def _send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def _result(req_id, result):
    _send({"jsonrpc": "2.0", "id": req_id, "result": result})


def _error(req_id, code, message):
    _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def handle(msg):
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        _result(req_id, {
            "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        })
    elif method == "ping":
        _result(req_id, {})
    elif method == "tools/list":
        _result(req_id, {"tools": [
            {"name": t["name"], "description": t["description"],
             "inputSchema": t["inputSchema"]} for t in TOOLS
        ]})
    elif method == "tools/call":
        try:
            text = run_tool(params.get("name"), params.get("arguments") or {})
            _result(req_id, {"content": [{"type": "text", "text": text}],
                             "isError": False})
        except (ToolError, BridgeUnavailable, Exception) as e:
            _result(req_id, {"content": [{"type": "text", "text": str(e)}],
                             "isError": True})
    elif method is not None and method.startswith("notifications/"):
        pass  # no response to notifications
    elif req_id is not None:
        _error(req_id, -32601, f"Method not found: {method}")


def main():
    # Keep the transport byte-exact on Windows: no \r\n translation.
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stderr.write(f"[{SERVER_NAME}] ready (bridge {BRIDGE_HOST}:{BRIDGE_PORT})\n")
    sys.stderr.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            _error(None, -32700, "Parse error")
            continue
        try:
            handle(msg)
        except Exception as e:  # never let one message kill the server
            if msg.get("id") is not None:
                _error(msg.get("id"), -32603, f"Internal error: {e}")


if __name__ == "__main__":
    main()
