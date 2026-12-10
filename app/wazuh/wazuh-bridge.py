"""Authenticated Wazuh management tools over MCP HTTP and OpenAPI on loopback."""

import base64
import os
import hmac
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

CONFIG = json.loads(Path("/etc/wazuh-bridge/config.json").read_text())
# Wazuh manager API (toolhost.env WAZUH_API_URL). The CA file is files/wazuh-api.crt (the API's own certificate,
# pinned) or your internal CA. Wazuh's default API certificate is issued for CN=wazuh.com, so hostname checking is
# off by default (WAZUH_TLS_CHECK_HOSTNAME=true once the API has a certificate for its real name).
ORIGIN = CONFIG.get("api_url") or os.environ["WAZUH_API_URL"]
TLS = ssl.create_default_context(cafile="/etc/wazuh-bridge/server.crt")
TLS.check_hostname = CONFIG.get("check_hostname", False)
TOKEN = None
TOKEN_EXPIRY = 0
TOKEN_LOCK = threading.Lock()
MAX_BODY = 65536
MAX_RESPONSE = 4 * 1024 * 1024
PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

LIMIT = {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}
AGENT = {"type": "string", "pattern": "^[0-9]{3,8}$"}
GROUP = {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"}

# name: (HTTP method, bridge route, upstream route, description, inputs, required inputs)
TOOLS = {
    "wazuh_agent_status": ("GET", "/agents/status", "/agents/summary/status", "Count agents by connection status.", {}, ()),
    "wazuh_list_agents": ("GET", "/agents", "/agents", "List agents and their connection status.", {"limit": LIMIT}, ()),
    "wazuh_manager_info": ("GET", "/manager", "/manager/info", "Get Wazuh manager information.", {}, ()),
    "wazuh_manager_status": ("GET", "/manager/status", "/manager/status", "Get Wazuh manager daemon status.", {}, ()),
    "wazuh_manager_stats": ("GET", "/manager/stats", "/manager/stats", "Get Wazuh manager statistics.", {}, ()),
    "wazuh_list_groups": ("GET", "/groups", "/groups", "List Wazuh agent groups.", {"limit": LIMIT}, ()),
    "wazuh_list_rules": ("GET", "/rules", "/rules", "List Wazuh detection rules.", {"limit": LIMIT}, ()),
    "wazuh_list_decoders": ("GET", "/decoders", "/decoders", "List Wazuh decoders.", {"limit": LIMIT}, ()),
    "wazuh_cluster_status": ("GET", "/cluster/status", "/cluster/status", "Get Wazuh cluster status.", {}, ()),
    "wazuh_create_group": ("POST", "/groups", "/groups", "Create a Wazuh agent group.", {"group_id": GROUP}, ("group_id",)),
    "wazuh_assign_agent_group": ("PUT", "/agents/assign-group", "/agents/{agent_id}/group/{group_id}", "Add one agent to a group.", {"agent_id": AGENT, "group_id": GROUP}, ("agent_id", "group_id")),
    "wazuh_unassign_agent_group": ("PUT", "/agents/unassign-group", "/agents/{agent_id}/group/{group_id}", "Remove one agent from a group.", {"agent_id": AGENT, "group_id": GROUP}, ("agent_id", "group_id")),
    "wazuh_restart_agent": ("PUT", "/agents/restart", "/agents/{agent_id}/restart", "Restart one Wazuh agent.", {"agent_id": AGENT}, ("agent_id",)),
}
# Full Wazuh API access : any manager API endpoint, bounded by the
# wazuh-mcp user's Wazuh RBAC role. Path must be an absolute API path; no scheme, host, '..' or control chars.
API_PATH = {"type": "string", "pattern": "^/[A-Za-z0-9_./,:=@*%+-]{0,300}$"}
API_QUERY = {"type": "object", "additionalProperties": {"type": ["string", "integer", "boolean"]}}
TOOLS["wazuh_api_get"] = ("GET", "/api/get", "", "Read any Wazuh manager API endpoint (GET). Example path: /agents, /syscollector/001/packages, /vulnerability/001.", {"path": API_PATH, "query": API_QUERY}, ("path",))
TOOLS["wazuh_api_request"] = ("POST", "/api/request", "", "Call any Wazuh manager API endpoint with GET, POST, PUT or DELETE and an optional JSON body. Writes change the Wazuh manager.", {"method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE"]}, "path": API_PATH, "query": API_QUERY, "body": {"type": ["object", "array"]}}, ("method", "path"))
GENERIC = {"wazuh_api_get", "wazuh_api_request"}
ROUTES = {(method, route): name for name, (method, route, *_) in TOOLS.items()}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


UPSTREAM = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=TLS), NoRedirect())


def wazuh_token():
    global TOKEN, TOKEN_EXPIRY
    with TOKEN_LOCK:
        if TOKEN and time.monotonic() < TOKEN_EXPIRY:
            return TOKEN
        credentials = f"{CONFIG['username']}:{CONFIG['password']}".encode()
        request = urllib.request.Request(
            ORIGIN + "/security/user/authenticate?raw=true", data=b"",
            headers={"Authorization": "Basic " + base64.b64encode(credentials).decode()},
        )
        with UPSTREAM.open(request, timeout=15) as response:
            TOKEN = response.read(32768).decode().strip()
        TOKEN_EXPIRY = time.monotonic() + 600
        return TOKEN


def tool_schema(name):
    method, _, _, description, properties, required = TOOLS[name]
    return {
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False},
        "annotations": {"readOnlyHint": method == "GET"},
    }


def openapi():
    paths = {}
    for name, (method, route, _, description, properties, required) in TOOLS.items():
        operation = {"operationId": name, "summary": description, "responses": {"200": {"description": "Wazuh result"}}}
        if method == "GET" and properties:
            operation["parameters"] = [
                {"name": field, "in": "query", "required": field in required, "schema": spec}
                for field, spec in properties.items() if spec.get("type") != "object"
            ]
        if method != "GET":
            operation["requestBody"] = {"required": True, "content": {"application/json": {"schema": tool_schema(name)["inputSchema"]}}}
        paths.setdefault(route, {})[method.lower()] = operation
    return {
        "openapi": "3.0.3",
        "info": {"title": "Wazuh DevNet management", "version": "2.0.0"},
        "paths": paths,
        "components": {"securitySchemes": {"bridgeBearer": {"type": "http", "scheme": "bearer"}}},
        "security": [{"bridgeBearer": []}],
    }


def execute(name, arguments):
    global TOKEN
    if not isinstance(name, str) or name not in TOOLS or not isinstance(arguments, dict):
        raise ValueError("Expected a known tool and an arguments object.")
    method, _, path, _, properties, required = TOOLS[name]
    if set(arguments) - set(properties) or set(required) - set(arguments):
        raise ValueError("Unexpected or missing tool arguments.")
    if name in GENERIC:
        method = arguments.get("method", "GET") if name == "wazuh_api_request" else "GET"
        if method not in ("GET", "POST", "PUT", "DELETE"):
            raise ValueError("Invalid method.")
        path = arguments["path"]
        if not isinstance(path, str) or not re.fullmatch(API_PATH["pattern"], path) or ".." in path or path.startswith("//"):
            raise ValueError("Invalid path.")
        query = arguments.get("query") or {}
        if not isinstance(query, dict) or any(not isinstance(v, (str, int, bool)) for v in query.values()):
            raise ValueError("Invalid query.")
        if query:
            path += "?" + urlencode({k: (str(v).lower() if isinstance(v, bool) else v) for k, v in query.items()})
        body = arguments.get("body")
        if body is not None and (name != "wazuh_api_request" or not isinstance(body, (dict, list))):
            raise ValueError("Invalid body.")
        data = json.dumps(body).encode() if body is not None else None
        if data is not None and len(data) > MAX_BODY:
            raise ValueError("Body too large.")
        return upstream(method, path, data)
    for field, value in arguments.items():
        spec = properties[field]
        if spec["type"] == "integer":
            valid = type(value) is int and spec["minimum"] <= value <= spec["maximum"]
        else:
            valid = isinstance(value, str) and re.fullmatch(spec["pattern"], value)
        if not valid:
            raise ValueError(f"Invalid {field}.")
    if name == "wazuh_unassign_agent_group":
        if arguments["group_id"] == "default":
            raise ValueError("The default group cannot be removed with this tool.")
        method = "DELETE"
    path = path.format(**arguments)
    if "limit" in properties:
        query = {"limit": arguments.get("limit", 50)}
        if name == "wazuh_list_agents":
            query["select"] = "id,name,status,ip,os.name,lastKeepAlive"
        path += "?" + urlencode(query)
    body = json.dumps({"group_id": arguments["group_id"]}).encode() if name == "wazuh_create_group" else None
    return upstream(method, path, body)


def upstream(method, path, body):
    global TOKEN
    token = wazuh_token()
    request = urllib.request.Request(
        ORIGIN + path, data=body, method=method,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with UPSTREAM.open(request, timeout=25) as response:
            data = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            with TOKEN_LOCK:
                if TOKEN == token:
                    TOKEN = None
        raise
    if len(data) > MAX_RESPONSE:
        raise OSError("Wazuh response exceeds the size limit.")
    return json.loads(data)


def rpc_error(ident, code, message):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def mcp(message):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return rpc_error(None, -32600, "Invalid request.")
    if "id" not in message:
        return None
    ident = message["id"]
    method = message.get("method")
    params = message.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(ident, -32602, "Expected an arguments object.")
    if method == "initialize":
        requested = params.get("protocolVersion")
        result = {
            "protocolVersion": requested if requested in PROTOCOLS else "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "wazuh-devnet", "version": "2.0.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [tool_schema(name) for name in TOOLS]}
    elif method == "tools/call":
        try:
            data = execute(params.get("name"), params.get("arguments", {}))
            error = bool(data.get("error") or (data.get("data") or {}).get("total_failed_items"))
            result = {"content": [{"type": "text", "text": json.dumps(data)}], "isError": error}
        except ValueError as exc:
            return rpc_error(ident, -32602, str(exc))
        except urllib.error.HTTPError as exc:
            result = {"content": [{"type": "text", "text": f"Wazuh returned HTTP {exc.code}."}], "isError": True}
        except OSError:
            result = {"content": [{"type": "text", "text": "Wazuh API unavailable."}], "isError": True}
    else:
        return rpc_error(ident, -32601, "Method not found.")
    return {"jsonrpc": "2.0", "id": ident, "result": result}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def respond(self, status, value=None):
        data = json.dumps(value, separators=(",", ":")).encode() if value is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def read_json(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= MAX_BODY:
            raise ValueError("Missing or oversized request body.")
        return json.loads(self.rfile.read(size))

    def handle_request(self):
        url = urlsplit(self.path)
        if self.headers.get("Origin") or self.headers.get("Host") not in {"127.0.0.1:8765", "localhost:8765", "127.0.0.1:18765", "127.0.0.1:28765", "localhost:28765"}:
            return self.respond(403, {"error": "unexpected origin or host"})
        if self.command == "GET" and url.path == "/openapi.json":
            return self.respond(200, openapi())
        auth = self.headers.get("Authorization", "").encode()
        if not any(hmac.compare_digest(auth, ("Bearer " + token).encode()) for token in (CONFIG["bridge_token"], CONFIG.get("extra_token") or CONFIG["bridge_token"])):
            return self.respond(401, {"error": "unauthorized"})
        if url.path == "/mcp":
            if self.command != "POST":
                return self.respond(405)
            try:
                result = mcp(self.read_json())
            except (ValueError, UnicodeError):
                result = rpc_error(None, -32700, "Invalid JSON body.")
            return self.respond(202 if result is None else 200, result)
        name = ROUTES.get((self.command, url.path))
        if not name:
            return self.respond(404, {"error": "not found"})
        try:
            if self.command == "GET":
                query = parse_qs(url.query, keep_blank_values=True)
                if name == "wazuh_api_get":
                    if any(len(values) != 1 for values in query.values()) or "path" not in query:
                        raise ValueError("Invalid query parameters.")
                    path = query.pop("path")[0]
                    arguments = {"path": path, "query": {key: values[0] for key, values in query.items()}}
                else:
                    if set(query) - {"limit"} or any(len(values) != 1 for values in query.values()):
                        raise ValueError("Invalid query parameters.")
                    arguments = {key: int(values[0]) for key, values in query.items()}
            else:
                arguments = self.read_json()
            return self.respond(200, execute(name, arguments))
        except ValueError as exc:
            return self.respond(400, {"error": str(exc)})
        except urllib.error.HTTPError as exc:
            return self.respond(exc.code, {"error": f"Wazuh returned HTTP {exc.code}."})
        except OSError:
            return self.respond(502, {"error": "Wazuh API unavailable."})

    do_GET = do_POST = do_PUT = do_DELETE = handle_request


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8765), Handler).serve_forever()
