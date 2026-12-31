#!/usr/bin/env python3
"""Web MCP bridge: an MCP server (stdio) offering web_search and web_fetch, answered by a model server's web
endpoints (POST /v1/web/search and /v1/web/fetch, as oMLX provides them).

Standalone and standard library only, so any MCP client can use it:

    python3 web_mcp_bridge.py --base-url http://127.0.0.1:8000 --token-env OMLX_API_KEY

subcontract starts it for workers with --web, pointed at the job's gateway, so the API key stays outside the
sandbox and every query and URL is recorded. Searches and fetches happen on the model server, so the bridge
also works when the worker's own network is blocked.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

NAME, VERSION = "web-mcp-bridge", "1.0"
PROTOCOL = "2025-06-18"
TOOLS = [
    {"name": "web_search",
     "description": "Search the web. Returns titles, URLs and snippets of the top results. Use it to find "
                    "public documentation and reference pages; never put private code, names or credentials "
                    "in the query.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "description": "search terms"}},
                     "required": ["query"], "additionalProperties": False},
     "annotations": {"title": "Web search", "readOnlyHint": True, "openWorldHint": True}},
    {"name": "web_fetch",
     "description": "Fetch a public web page and return its content as Markdown (long pages are truncated).",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string", "description": "http(s) URL"}},
                     "required": ["url"], "additionalProperties": False},
     "annotations": {"title": "Web fetch", "readOnlyHint": True, "openWorldHint": True}},
]


class Bridge:
    def __init__(self, base_url, token, timeout=120, host_mcp=None):
        self.base, self.token, self.timeout = base_url.rstrip("/").removesuffix("/v1"), token, timeout
        self.host_mcp = host_mcp

    def post(self, path, body):
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers.update({"Authorization": "Bearer " + self.token, "x-api-key": self.token})
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            what = "this server has no web endpoints" if e.code == 404 else f"HTTP {e.code}"
            return {"ok": False, "error": {"message": what}}
        except (urllib.error.URLError, OSError, ValueError) as e:
            return {"ok": False, "error": {"message": f"server unreachable: {getattr(e, 'reason', e)}"}}

    def call(self, name, args):
        """Returns (text, is_error)."""
        if name == "web_search":
            query = str(args.get("query") or "").strip()
            if not query:
                return "query is required", True
            d = self.post("/v1/web/search", {"query": query})
            if not d.get("ok"):
                return "search failed: " + error_text(d), True
            results = d.get("results") or []
            if not results:
                return f"No results for {query!r}.", False
            lines = []
            for i, r in enumerate(results, 1):
                lines.append(f"{i}. {r.get('title') or '(no title)'}\n   {r.get('url', '')}")
                text = (r.get("snippet") or r.get("content") or r.get("body") or "").strip()
                if text:
                    lines.append("   " + text.replace("\n", "\n   "))
            return "\n".join(lines), False
        if name == "web_fetch":
            url = str(args.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                return "url must start with http:// or https://", True
            d = self.post("/v1/web/fetch", {"url": url})
            if not d.get("ok"):
                return "fetch failed: " + error_text(d), True
            note = "\n\n[truncated]" if d.get("truncated") else ""
            return (d.get("content") or "") + note, False
        return f"unknown tool {name}", True


def error_text(d):
    e = d.get("error")
    return (e.get("message") or e.get("code") or json.dumps(e)) if isinstance(e, dict) else str(e or "unknown error")


def handle(bridge, msg):
    """One JSON-RPC message in, the response (or None for notifications) out."""
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    if method == "initialize":
        asked = (msg.get("params") or {}).get("protocolVersion")
        result = {"protocolVersion": asked or PROTOCOL, "capabilities": {"tools": {}},
                  "serverInfo": {"name": NAME, "version": VERSION}}
    elif method == "ping":
        result = {}
    elif bridge.host_mcp and method in ("tools/list", "tools/call"):
        params = msg.get("params") or {}
        result = bridge.post("/mcp/" + bridge.host_mcp, {"method": method, "name": params.get("name"),
                                                        "arguments": params.get("arguments", {})})
        if result.get("ok") is False:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": error_text(result)}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}
        text, err = bridge.call(p.get("name"), p.get("arguments") or {})
        result = {"content": [{"type": "text", "text": text}], "isError": err}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(bridge, rfile=sys.stdin, wfile=sys.stdout):
    for line in rfile:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            out = handle(bridge, msg) if isinstance(msg, dict) else None
        if out is not None:
            wfile.write(json.dumps(out) + "\n")
            wfile.flush()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", required=True, help="model server root, e.g. http://127.0.0.1:8000")
    ap.add_argument("--token-env", default="WEB_MCP_TOKEN", help="environment variable holding the API key")
    ap.add_argument("--host-mcp", help="name of a host MCP session exposed by the job gateway")
    ap.add_argument("--timeout", type=int, default=120, help="seconds per search or fetch")
    args = ap.parse_args(argv)
    serve(Bridge(args.base_url, os.environ.get(args.token_env, ""), args.timeout, args.host_mcp))


if __name__ == "__main__":
    main()
