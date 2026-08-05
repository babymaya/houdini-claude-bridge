"""
Houdini-side bridge for the Houdini MCP server.

Runs INSIDE a Houdini session (GUI or hython). Listens on a localhost TCP
socket for newline-delimited JSON requests from mcp_server.py, executes them
against the HOM (`hou`) API, and replies with one JSON line per request.

In a GUI session all hou work is marshalled onto Houdini's main thread via
hdefereval (HOM is not thread-safe); in hython it executes directly.

Start it from the Python Shell / a shelf tool:

    import sys; sys.path.insert(0, r"<path to this repo>")
    import houdini_bridge; houdini_bridge.start()

or let the claude_bridge Houdini package autostart it (see README.md).

Protocol (one JSON object per line, UTF-8):
    request:  {"id": 1, "op": "create_node", "args": {...}}
    response: {"id": 1, "ok": true, "result": {...}}
              {"id": 1, "ok": false, "error": "...", "traceback": "..."}
"""

import io
import json
import os
import socket
import sys
import textwrap
import threading
import traceback
import contextlib

import hou

DEFAULT_PORT = int(os.environ.get("HOUDINI_MCP_PORT", "18811"))

_server_socket = None
_server_thread = None

# Persistent namespace for execute_python so state survives across calls.
_EXEC_NS = {"hou": hou}


# --------------------------------------------------------------------------
# main-thread marshalling
# --------------------------------------------------------------------------

def _run_on_main(fn):
    """Run fn on Houdini's main thread when a UI event loop exists."""
    if hou.isUIAvailable():
        import hdefereval
        return hdefereval.executeInMainThreadWithResult(fn)
    return fn()


# --------------------------------------------------------------------------
# op implementations (all run on the main thread)
# --------------------------------------------------------------------------

def _op_ping(args):
    return {
        "houdini_version": hou.applicationVersionString(),
        "hip_file": hou.hipFile.path(),
        "ui_available": hou.isUIAvailable(),
        "pid": os.getpid(),
    }


def _op_execute_python(args):
    code = args.get("code", "")
    if not code.strip():
        raise ValueError("No code provided")
    code = textwrap.dedent(code)

    stdout = io.StringIO()
    result = None
    with contextlib.redirect_stdout(stdout):
        try:
            # Whole input is a single expression -> return its value.
            compiled = compile(code, "<mcp>", "eval")
            result = eval(compiled, _EXEC_NS)
        except SyntaxError:
            exec(compile(code, "<mcp>", "exec"), _EXEC_NS)
            # Convention: assign to `result` in the code to return a value.
            result = _EXEC_NS.get("result")
            _EXEC_NS.pop("result", None)

    out = {"stdout": stdout.getvalue()}
    if result is not None:
        out["result"] = _jsonable(result)
    return out


def _op_get_scene_info(args):
    fr = hou.playbar.frameRange()
    return {
        "hip_file": hou.hipFile.path(),
        "houdini_version": hou.applicationVersionString(),
        "fps": hou.fps(),
        "frame": hou.frame(),
        "frame_range": [fr.x(), fr.y()],
        "has_unsaved_changes": hou.hipFile.hasUnsavedChanges(),
    }


def _op_get_nodes(args):
    parent = _node(args.get("parent_path", "/obj"))
    nodes = []
    for child in parent.children():
        info = {
            "name": child.name(),
            "path": child.path(),
            "type": child.type().name(),
            "category": child.type().category().name(),
        }
        if hasattr(child, "isDisplayFlagSet"):
            try:
                info["display_flag"] = child.isDisplayFlagSet()
            except hou.OperationFailed:
                pass
        nodes.append(info)
    return {"parent": parent.path(), "count": len(nodes), "nodes": nodes}


def _op_create_node(args):
    parent = _node(args["parent_path"])
    node_type = args["node_type"]
    name = args.get("name")
    node = parent.createNode(node_type, name) if name else parent.createNode(node_type)
    node.moveToGoodPosition()

    parm_results = {}
    if args.get("parameters"):
        parm_results = _set_parms(node, args["parameters"])

    if args.get("set_display", True) and hasattr(node, "setDisplayFlag"):
        try:
            node.setDisplayFlag(True)
            if hasattr(node, "setRenderFlag"):
                node.setRenderFlag(True)
        except hou.OperationFailed:
            pass

    out = {"path": node.path(), "name": node.name(), "type": node.type().name()}
    if parm_results:
        out["parameters"] = parm_results
    errors = _cook_and_collect_errors(node)
    if errors["errors"] or errors["warnings"]:
        out.update(errors)
    return out


def _op_set_parameters(args):
    node = _node(args["node_path"])
    return {"path": node.path(), "parameters": _set_parms(node, args["parameters"])}


def _op_get_parameters(args):
    node = _node(args["node_path"])
    names = args.get("names")
    if names:
        parms = []
        for n in names:
            pt = node.parmTuple(n)
            if pt is None:
                parms.append((n, None))
            else:
                parms.append((n, pt))
    else:
        # No names -> only parms changed from their defaults (full list is huge).
        seen = set()
        parms = []
        for p in node.parms():
            pt = p.tuple()
            if pt.name() in seen:
                continue
            seen.add(pt.name())
            if not p.isAtDefault():
                parms.append((pt.name(), pt))

    out = {}
    for name, pt in parms:
        if pt is None:
            out[name] = {"error": "no such parameter"}
            continue
        vals = [_jsonable(v) for v in pt.eval()]
        out[name] = vals[0] if len(vals) == 1 else vals
    return {"path": node.path(), "parameters": out}


def _op_get_node_errors(args):
    node = _node(args["node_path"])
    out = {"path": node.path()}
    out.update(_cook_and_collect_errors(node))
    if args.get("recurse"):
        children = {}
        for child in node.allSubChildren():
            e = _cook_and_collect_errors(child, cook=False)
            if e["errors"] or e["warnings"]:
                children[child.path()] = e
        out["children_with_issues"] = children
    return out


def _op_get_geometry_stats(args):
    node = _node(args["node_path"])
    sop = node if isinstance(node, hou.SopNode) else node.displayNode()
    if sop is None or not isinstance(sop, hou.SopNode):
        raise ValueError(f"{node.path()} is not a SOP and has no SOP display node")

    geometry = sop.geometry()
    if geometry is None:
        raise ValueError(f"{sop.path()} has no cooked geometry (check node errors)")
    bounds = geometry.boundingBox()
    return {
        "sop_path": sop.path(),
        "point_count": len(geometry.iterPoints()),
        "prim_count": len(geometry.iterPrims()),
        "vertex_count": sum(prim.numVertices() for prim in geometry.iterPrims()),
        "point_attributes": [a.name() for a in geometry.pointAttribs()],
        "prim_attributes": [a.name() for a in geometry.primAttribs()],
        "bounds": {
            "min": list(bounds.minvec()),
            "max": list(bounds.maxvec()),
            "size": list(bounds.sizevec()),
            "center": list(bounds.center()),
        },
    }


def _op_delete_node(args):
    node = _node(args["node_path"])
    path = node.path()
    node.destroy()
    return {"deleted": path}


_OPS = {
    "ping": _op_ping,
    "execute_python": _op_execute_python,
    "get_scene_info": _op_get_scene_info,
    "get_nodes": _op_get_nodes,
    "create_node": _op_create_node,
    "set_parameters": _op_set_parameters,
    "get_parameters": _op_get_parameters,
    "get_node_errors": _op_get_node_errors,
    "get_geometry_stats": _op_get_geometry_stats,
    "delete_node": _op_delete_node,
}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _node(path):
    node = hou.node(path)
    if node is None:
        raise ValueError(f"No node at path: {path}")
    return node


def _set_parms(node, parameters):
    results = {}
    for name, value in parameters.items():
        try:
            if isinstance(value, (list, tuple)):
                pt = node.parmTuple(name)
                if pt is None:
                    raise ValueError("no such parameter tuple")
                pt.set(tuple(value))
            else:
                p = node.parm(name)
                if p is None:
                    raise ValueError("no such parameter")
                p.set(value)
            results[name] = "ok"
        except Exception as e:  # report per-parm, keep going
            results[name] = f"error: {e}"
    return results


def _cook_and_collect_errors(node, cook=True):
    if cook and isinstance(node, hou.SopNode):
        try:
            node.cook()
        except hou.OperationFailed:
            pass  # cook errors land in node.errors()
    return {"errors": list(node.errors()), "warnings": list(node.warnings())}


def _jsonable(value):
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        if isinstance(value, (list, tuple)):
            return [_jsonable(v) for v in value]
        if isinstance(value, dict):
            return {str(k): _jsonable(v) for k, v in value.items()}
        return repr(value)


# --------------------------------------------------------------------------
# socket server
# --------------------------------------------------------------------------

def _handle_request(line):
    try:
        req = json.loads(line)
    except json.JSONDecodeError as e:
        return {"ok": False, "error": f"Bad JSON request: {e}"}

    req_id = req.get("id")
    op = req.get("op")
    handler = _OPS.get(op)
    if handler is None:
        return {"id": req_id, "ok": False,
                "error": f"Unknown op '{op}'. Valid: {sorted(_OPS)}"}
    try:
        result = _run_on_main(lambda: handler(req.get("args") or {}))
        return {"id": req_id, "ok": True, "result": _jsonable(result)}
    except Exception as e:
        return {"id": req_id, "ok": False,
                "error": f"{type(e).__name__}: {e}",
                "traceback": traceback.format_exc()}


def _serve(server):
    while True:
        try:
            conn, _addr = server.accept()
        except OSError:
            return  # socket closed by stop()
        try:
            conn.settimeout(600)
            with conn, conn.makefile("rw", encoding="utf-8", newline="\n") as f:
                line = f.readline()
                if line.strip():
                    response = _handle_request(line)
                    f.write(json.dumps(response) + "\n")
                    f.flush()
        except Exception:
            traceback.print_exc(file=sys.stderr)


def start(port=DEFAULT_PORT):
    """Start the bridge listener (idempotent)."""
    global _server_socket, _server_thread
    if _server_socket is not None:
        print(f"[claude-bridge] already listening on 127.0.0.1:{port}")
        return
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(4)
    _server_socket = server
    _server_thread = threading.Thread(target=_serve, args=(server,),
                                      name="claude-bridge", daemon=True)
    _server_thread.start()
    print(f"[claude-bridge] listening on 127.0.0.1:{port} "
          f"(Houdini {hou.applicationVersionString()}, ui={hou.isUIAvailable()})")


def stop():
    global _server_socket
    if _server_socket is not None:
        _server_socket.close()
        _server_socket = None
        print("[claude-bridge] stopped")


if __name__ == "__main__":
    # hython entry point: run the bridge in the foreground (used for testing
    # and for headless batch sessions).
    start()
    threading.Event().wait()
