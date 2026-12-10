import vbr_mcp
from vbr_mcp.server import mcp

TOOL_NAMES = {"list_jobs", "list_sessions", "list_backups", "list_repositories"}
register_tool = mcp.tool


def read_only_tool(*args, **kwargs):
    if args and callable(args[0]):
        raise RuntimeError("Unexpected Veeam tool registration")

    def register(function):
        if function.__name__ in TOOL_NAMES:
            if (kwargs.get("annotations") or {}).get("readOnlyHint") is not True:
                raise RuntimeError("Veeam tool is missing its read-only annotation")
            return register_tool(*args, **kwargs)(function)
        return function

    return register


mcp.tool = read_only_tool
mcp.instructions = "Read-only access to Bunker's backup jobs, sessions, backups, and repositories."
vbr_mcp.TRANSPORT = "http"
vbr_mcp.HTTP_PORT = 8794
vbr_mcp.main()
