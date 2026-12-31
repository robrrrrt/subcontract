"""Host-side stdio MCP sessions. The job gateway exposes only selected tools."""
import json
import os
import re
import signal
import subprocess
import threading
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def validate(servers):
    if not isinstance(servers, dict):
        raise ValueError("mcp must contain named server tables")
    for name, spec in servers.items():
        if not NAME.fullmatch(name) or name == "web" or not isinstance(spec, dict):
            raise ValueError(f"invalid or reserved MCP server name {name!r}")
        if spec.keys() - {"command", "args", "env_vars", "tools"}:
            raise ValueError(f"unknown setting in mcp.{name}")
        command = spec.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError(f"mcp.{name} needs a command")
        for key in ("args", "env_vars", "tools"):
            values = spec.get(key, [])
            if not isinstance(values, list) or not all(isinstance(v, str) and "\0" not in v for v in values):
                raise ValueError(f"mcp.{name}.{key} must be a list of strings")
        if not spec.get("tools") or not all(NAME.fullmatch(t) for t in spec["tools"]):
            raise ValueError(f"mcp.{name} needs a list of allowed tool names")
        if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v) for v in spec.get("env_vars", [])):
            raise ValueError(f"mcp.{name} has an invalid environment variable name")


def select(servers, requested):
    allowed = {}
    for item in requested:
        name, _, tool = item.partition(":")
        if name not in servers or tool not in servers[name]["tools"]:
            raise ValueError(f"MCP tool {item!r} is not configured; use --mcp SERVER:TOOL")
        allowed.setdefault(name, set()).add(tool)
    return allowed


class Session:
    """Serialize tool requests so a single stdio response always goes to the correct caller."""
    def __init__(self, spec, allowed):
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "SYSTEMROOT") if k in os.environ}
        for key in spec.get("env_vars", []):
            if key not in os.environ:
                raise ValueError(f"missing MCP environment variable {key}")
            env[key] = os.environ[key]
        self.lock = threading.Lock()
        self.sequence = 0
        self.process = subprocess.Popen([spec["command"], *spec.get("args", [])], cwd=Path.home(), env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        start_new_session=True)
        try:
            self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "subcontract", "version": "1"}})
            self.send({"method": "notifications/initialized"})
            self.tools = {}
            params = {}
            for _ in range(100):
                page = self.request("tools/list", params)
                for tool in page["tools"]:
                    if tool["name"] in allowed:
                        self.tools[tool["name"]] = tool
                if not page.get("nextCursor") or self.tools.keys() == allowed:
                    break
                params = {"cursor": page["nextCursor"]}
            if allowed - self.tools.keys():
                raise ValueError("MCP server did not advertise every requested tool")
        except BaseException:
            self.close()
            raise

    def send(self, message):
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        self.process.stdin.flush()

    def request(self, method, params):
        with self.lock:
            self.sequence += 1
            timer = threading.Timer(120 if method == "tools/call" else 15, self.terminate)
            timer.daemon = True
            timer.start()
            try:
                self.send({"method": method, "id": self.sequence, "params": params})
                while line := self.process.stdout.readline(8 * 1024 * 1024):
                    reply = json.loads(line)
                    if "method" in reply or reply.get("id") != self.sequence:
                        continue
                    if not isinstance(reply.get("result"), dict):
                        raise ValueError(f"MCP {method} failed")
                    return reply["result"]
                raise ValueError("MCP server stopped responding")
            finally:
                timer.cancel()

    def terminate(self):
        try:
            if os.name == "posix":
                os.killpg(self.process.pid, signal.SIGKILL)
            else:
                self.process.kill()
        except ProcessLookupError:
            pass

    def close(self):
        self.terminate()
        self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()
