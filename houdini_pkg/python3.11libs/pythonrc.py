# Autostart for the Claude Houdini bridge (claude_bridge package).
# Runs in every Houdini Python session; only starts the bridge in GUI
# sessions unless HOUDINI_MCP_FORCE is set (so batch hython jobs stay clean).
import os
import sys


def _start_claude_bridge():
    try:
        import hou
        if not hou.isUIAvailable() and not os.environ.get("HOUDINI_MCP_FORCE"):
            return
        mcp_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
        if mcp_dir not in sys.path:
            sys.path.insert(0, mcp_dir)
        import houdini_bridge
        houdini_bridge.start()
    except Exception:
        import traceback
        sys.stderr.write("[claude-bridge] autostart failed:\n")
        traceback.print_exc()


_start_claude_bridge()
