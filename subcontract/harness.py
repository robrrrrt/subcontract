"""Worker harness adapters. Each knows how to launch its agent CLI headless against the job gateway,
resume it for a report, and read its transcript. Everything else lives in core."""
import datetime
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from .core import STATE, Problem, harness_command, run_limited
from .platform_io import private_directory

INTERFACE_ERRORS = {"No such tool available": "unknown_tool", "InputValidationError": "bad_arguments"}


def jsonl(path):
    if not path or not Path(path).exists():
        return
    for line in Path(path).read_text(errors="replace").splitlines():
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue



def stream_ms(cfg):
    """A harness stream timer that may cover both the wait for the first token and silence mid-reply: a minute
    past the longer of the gateway's two timeouts, so the gateway cuts a silent reply first and records why."""
    return (max(cfg["first_token_timeout_seconds"], cfg["idle_timeout_seconds"]) + 60) * 1000

class Harness:
    name = ""
    api = ""             # endpoint API style it needs: "anthropic" or "responses"
    tools = []
    web_tools = []       # web tools the harness runs itself (they need the worker's network)
    rule_files = ()      # instruction files the harness loads itself from the project
    parent_env = ()      # environment variables that show the parent agent is this harness

    def command(self, cfg, args):
        """Use the native executable or the npm package entry point without cmd.exe parsing."""
        if os.name != "nt":
            return [harness_command(cfg, self.binary), *args]
        found = shutil.which(self.binary + ".exe") or shutil.which(self.binary + ".cmd")
        if not found:
            raise Problem(f"{self.binary} CLI not on PATH")
        if found.lower().endswith(".exe"):
            return [found, *args]
        package = Path(found).parent / "node_modules" / self.npm_package
        try:
            entry = json.loads((package / "package.json").read_text(encoding="utf-8"))["bin"]
            script = package / (entry[self.binary] if isinstance(entry, dict) else entry)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Problem(f"cannot resolve npm shim for {self.binary}") from exc
        node = shutil.which("node.exe")
        if not node or not script.is_file():
            raise Problem(f"missing Node.js or entry point for {self.binary}")
        return [node, str(script), *args]

    def tool_text(self, web):
        raise NotImplementedError

    def add_mcp(self, job, servers):
        """Register MCP servers ({name: {command, args, env}}) in the job's private harness config."""
        raise NotImplementedError

    def version(self):
        try:
            return subprocess.run(self.command({"hide_paths": []}, ["--version"]), capture_output=True,
                                  text=True, timeout=30).stdout.strip()
        except FileNotFoundError:
            raise Problem(f"{self.binary} CLI not on PATH")

    def verify(self, cfg, force=False):
        return {"harness": self.name, "version": self.version(), "ok": True}


# ---------------------------------------------------------------- Claude Code

class ClaudeCode(Harness):
    npm_package = "@anthropic-ai/claude-code"
    name, binary, api = "claude-code", "claude", "anthropic"
    # Claude Code's standard coding set. WebSearch is left out: it needs a server-side search that local model servers lack (it returns no results).
    tools = ["Agent", "Bash", "Edit", "Glob", "Grep", "Read", "Write"]
    web_tools = ["WebFetch"]
    ignored_declared = {"DeferredToolPlaceholder"}
    rule_files = ("CLAUDE.md",)
    parent_env = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")

    def add_mcp(self, job, servers):
        (job / "mcp.json").write_text(json.dumps({"mcpServers": {
            n: {"type": "stdio", "command": v["command"], "args": v["args"], "env": v.get("env", {})}
            for n, v in servers.items()}}, indent=2))

    def mcp_args(self, job):
        return ["--mcp-config", str(job / "mcp.json")] if (job / "mcp.json").exists() else []

    def tool_text(self, web):
        tools = self.tools + list(web)
        return (", ".join(tools[:-1]) + " and " + tools[-1] + ". Search with targeted Grep/Glob queries. "
                "Subagents share your model server; use them only for genuinely independent reading")

    def argv(self, cfg, model, tools, *extra):
        """Not --bare: the standard system prompt, tools and CLAUDE.md loading. Only the
        job's own (empty) user settings load, never project settings or hooks from the snapshot."""
        argv = [self.binary, "-p", "--output-format", "json", "--setting-sources", "user",
                "--tools", ",".join(tools), "--permission-mode", "bypassPermissions", "--model", model,
                "--strict-mcp-config"]  # MCP servers only from --mcp-config, never the project's .mcp.json
        if cfg["effort"]:
            argv += ["--effort", cfg["effort"]]
        return argv + list(extra)

    def env(self, job, cfg, model, context, gateway):
        home = job / "home"
        env = {"ANTHROPIC_BASE_URL": gateway.url, "ANTHROPIC_API_KEY": gateway.token, "ANTHROPIC_MODEL": model,
               "ANTHROPIC_DEFAULT_OPUS_MODEL": model, "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
               "ANTHROPIC_DEFAULT_HAIKU_MODEL": model, "CLAUDE_CODE_SUBAGENT_MODEL": model,
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
               "API_TIMEOUT_MS": str(cfg["timeout_seconds"] * 1000), "CLAUDE_CONFIG_DIR": str(home / "claude"),
               # the gateway detects a silent server (first_token_timeout_seconds, idle_timeout_seconds) and
               # records why; Claude Code's own stream timers wait a minute longer so the gateway acts first.
               # Its idle timer may already run before the first token (a server can send message_start or
               # pings first, then read a long prompt), so it outlasts the longer of the gateway's two.
               "CLAUDE_STREAM_FIRST_BYTE_TIMEOUT_MS": str((cfg["first_token_timeout_seconds"] + 60) * 1000),
               "CLAUDE_STREAM_IDLE_TIMEOUT_MS": str(stream_ms(cfg)),
               # its Bash tool otherwise works in /tmp/claude-<uid>, which the macOS sandbox doesn't let it write
               "CLAUDE_CODE_TMPDIR": str(home / "tmp")}
        if context:
            env.update(CLAUDE_CODE_AUTO_COMPACT_WINDOW=str(int(context * 0.8)), CLAUDE_CODE_MAX_CONTEXT_TOKENS=str(context))
        return env

    def launch(self, job, cfg, model, web, system_file, prompt):
        tools = self.tools + list(web)
        return self.argv(cfg, model, tools, *self.mcp_args(job), "--append-system-prompt-file", str(system_file),
                         prompt)

    def resume(self, job, cfg, model, web, system_file, session, text, attempt=1):
        tools = self.tools + list(web)
        return self.argv(cfg, model, tools, *self.mcp_args(job), "--append-system-prompt-file", str(system_file),
                         "--resume", session, text)

    def output_path(self, job, attempt):
        return job / ("worker.json" if attempt == 0 else f"attempt-{attempt}.json")

    def result(self, job, attempt, timed_out, started_at=None):
        out = self.output_path(job, attempt)
        try:
            wr = json.loads(out.read_text() or "{}")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            wr = {}
        if not wr.get("session_id"):
            # Killed at the time limit, or exited without writing its result: the session transcript survives,
            # and gives the session to resume and this attempt's turns and usage (entries since it started).
            log = self.transcript(job)
            if started_at is None:
                started_at = out.stat().st_mtime if out.exists() else 0
            turns, usage = self.transcript_usage(log, started_at)
            return {"text": "", "session": log.stem if log else None, "is_error": False, "turns": turns,
                    **usage, "exited": not timed_out}
        usage = wr.get("usage") or {}
        return {"text": wr.get("result") or "", "session": wr.get("session_id"), "is_error": bool(wr.get("is_error")),
                "turns": wr.get("num_turns") or 0,
                "input": usage.get("input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
                + usage.get("cache_creation_input_tokens", 0), "output": usage.get("output_tokens") or 0,
                "exited": False}

    @staticmethod
    def transcript_usage(log, since):
        """Model turns and token usage in a session transcript from `since` (epoch seconds) on. Entries repeat
        per content block, so each message id counts once."""
        seen = {}
        for d in jsonl(log):
            m = d.get("message") or {}
            if d.get("type") != "assistant" or not m.get("id") or m["id"] in seen:
                continue
            try:
                at = datetime.datetime.fromisoformat(d.get("timestamp", "").replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if at >= since:
                seen[m["id"]] = m.get("usage") or {}
        return len(seen), {
            "input": sum(u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                         + u.get("cache_creation_input_tokens", 0) for u in seen.values()),
            "output": sum(u.get("output_tokens", 0) for u in seen.values())}

    def transcript(self, job):
        logs = sorted((job / "home/claude/projects").glob("*/*.jsonl"), key=lambda f: f.stat().st_mtime)
        return logs[-1] if logs else None

    def tool_uses(self, job):
        for d in jsonl(self.transcript(job)):
            for b in (d.get("message") or {}).get("content") or []:
                if isinstance(b, dict):
                    yield d, b

    def stats(self, job, cfg=None):
        """Tool-call metrics from the session transcript, plus the interface-loop verdict."""
        calls, results, done = {}, [], set()
        for d, b in self.tool_uses(job):
            if b.get("type") == "tool_use" and b.get("id") not in calls:
                # transcripts repeat entries; the first copy carries the model turn (message id)
                calls[b.get("id")] = (b.get("name"), tuple(sorted((b.get("input") or {}).keys())),
                                      (d.get("message") or {}).get("id") or b.get("id"))
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls and b["tool_use_id"] not in done:
                done.add(b["tool_use_id"])
                text = str(b.get("content"))
                cls = next((c for k, c in INTERFACE_ERRORS.items() if k in text), None) \
                    if "tool_use_error" in text else None
                results.append((calls[b["tool_use_id"]], cls))
        return interface_stats(results, cfg)

    def web_requests(self, job):
        out = []
        for _, b in self.tool_uses(job):
            if b.get("type") == "tool_use" and b.get("name") in self.web_tools:
                item = f"{b['name']}: {(b.get('input') or {}).get('url')}"
                if item not in out:
                    out.append(item)
        return out

    def steps(self, job):
        steps = []
        for d, b in self.tool_uses(job):
            if d.get("type") != "assistant":
                continue
            if b.get("type") == "tool_use":
                arg = b["input"].get("command") or b["input"].get("file_path") or b["input"].get("pattern") or ""
                steps.append(f"{b['name']}: {str(arg)[:150]}".replace("\n", " "))
            elif b.get("type") == "text" and b.get("text", "").strip():
                steps.append("text: " + b["text"].strip()[:150].replace("\n", " "))
        return steps

    def verify(self, cfg, force=False):
        """Check (once per version and launch arguments) that Claude Code declares exactly our tools."""
        cache = STATE / "claude-tools-check.json"
        sets = {"base": self.tools, "web": self.tools + self.web_tools}
        key = {"claude": self.version(), "expected": sets, "argv": self.argv(cfg, "m", [])}
        try:
            old = json.loads(cache.read_text())
        except (OSError, json.JSONDecodeError):
            old = {}
        if not force and old.get("key") == key and old.get("ok"):
            return old
        declared = {n: self.declared_tools(t, cfg) for n, t in sets.items()}
        result = {"harness": self.name, "key": key, "declared": declared,
                  "ok": all(sorted(declared[n]) == sorted(t) for n, t in sets.items()),
                  "checked": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        private_directory(STATE)
        cache.write_text(json.dumps(result, indent=2))
        if not result["ok"]:
            raise Problem(f"Claude Code {key['claude']} declares {declared}, but subcontract expects {sets}")
        return result

    def declared_tools(self, tools, cfg, timeout=90):
        """Launch Claude Code as a job does, against a local endpoint that only records the first request."""
        import http.server
        import tempfile
        import threading
        seen = []

        class Capture(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                try:
                    data = json.loads(body)
                except json.JSONDecodeError:
                    data = {}
                if "tools" in data and not seen:
                    seen.append([t.get("name") for t in data["tools"]])
                self.send_response(400)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"type":"error","error":{"type":"invalid_request_error","message":"capture only"}}')

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Capture)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "CLAUDECODE"))}
                env.update(ANTHROPIC_BASE_URL=f"http://127.0.0.1:{server.server_port}", ANTHROPIC_API_KEY="capture",
                           ANTHROPIC_MODEL="capture-model", CLAUDE_CONFIG_DIR=tmp,
                           CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1", SUBCONTRACT_ACTIVE="1")
                with open(os.devnull, "w") as null:
                    command = self.command(cfg, self.argv(cfg, "capture-model", tools, "x")[1:])
                    p = subprocess.Popen(command, env=env, cwd=tmp,
                                         stdin=subprocess.DEVNULL, stdout=null, stderr=null, start_new_session=True)
                    end = time.time() + timeout
                    while not seen and p.poll() is None and time.time() < end:
                        time.sleep(0.2)
                    if p.poll() is None:
                        from .core import stop_group
                        stop_group(p)
        finally:
            server.shutdown()
        if not seen:
            raise Problem("tools check: Claude Code sent no request with tools[]")
        return [t for t in seen[0] if t not in self.ignored_declared]


# ---------------------------------------------------------------- Codex CLI

class Codex(Harness):
    npm_package = "@openai/codex"
    name, binary, api = "codex", "codex", "responses"
    tools = ["exec_command", "write_stdin", "apply_patch"]
    web_tools = []       # Codex's web search is an OpenAI server tool; local servers can't provide it
    rule_files = ("AGENTS.md", "AGENTS.override.md")
    parent_env = ("CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_MANAGED_BY_NPM")
    efforts = {"max": "xhigh"}

    def tool_text(self, web):
        return "exec_command (shell; prefer rg for search), write_stdin and apply_patch"

    def config_toml(self, job, cfg, model, context, gateway, cwd):
        q = json.dumps
        lines = ['model_provider = "subcontract"', "model = " + q(model), 'approval_policy = "never"',
                 # the outer bubblewrap sandbox confines the filesystem; Codex's own would nest inside it
                 'sandbox_mode = "danger-full-access"', 'web_search = "disabled"',
                 "check_for_update_on_startup = false", "skills.include_instructions = false"]
        if cfg["effort"]:
            lines.append("model_reasoning_effort = " + q(self.efforts.get(cfg["effort"], cfg["effort"])))
        if context:
            lines += [f"model_context_window = {context}", f"model_auto_compact_token_limit = {int(context * 0.8)}"]
        # No subagents: each would be another request on the same server. [agents] enabled = false removes
        # the multi_agent V1 tools (the [features] flag for them is deprecated since Codex 0.171); V2's
        # collaboration tool ignores it and is turned off by its own feature flag.
        lines += ["[features]", "apps = false", "plugins = false", "multi_agent_v2 = false", "goals = false",
                  "[agents]", "enabled = false",
                  "[analytics]", "enabled = false",
                  "[model_providers.subcontract]", 'name = "subcontract"', 'wire_api = "responses"',
                  "base_url = " + q(gateway.url + "/v1"), 'env_key = "SUBCONTRACT_TOKEN"',
                  "requires_openai_auth = false", "supports_websockets = false", "request_max_retries = 2",
                  "stream_max_retries = 2", # Codex's one idle timer covers both the wait for the first token and silence mid-reply, so it
                  # outlasts the longer of the gateway's two: the gateway acts first and records why
                  f"stream_idle_timeout_ms = {stream_ms(cfg)}",
                  # untrusted: project .codex config in the snapshot is not imported; AGENTS.md still loads
                  "[projects." + q(str(cwd)) + "]", 'trust_level = "untrusted"']
        return "\n".join(lines) + "\n"

    def env(self, job, cfg, model, context, gateway):
        return {"CODEX_HOME": str(job / "home/codex"), "SUBCONTRACT_TOKEN": gateway.token}

    def add_mcp(self, job, servers):
        q = json.dumps
        lines = []
        for n, v in servers.items():
            env = ", ".join(f"{k} = {q(x)}" for k, x in v.get("env", {}).items())
            lines += [f"[mcp_servers.{n}]", "command = " + q(v["command"]), "args = " + q(v["args"]),
                      "env = { " + env + " }", "startup_timeout_sec = 20", "tool_timeout_sec = 180"]
        with (job / "home/codex/config.toml").open("a") as f:
            f.write("\n".join(lines) + "\n")

    def prepare(self, job, cfg, model, context, gateway, cwd, system):
        home = job / "home/codex"
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.toml").write_text(self.config_toml(job, cfg, model, context, gateway, cwd))
        (home / "AGENTS.md").write_text(system)  # Codex's global instructions slot; base instructions stay

    def launch(self, job, cfg, model, web, system_file, prompt):
        return [self.binary, "exec", "--json", "--skip-git-repo-check", "-o", str(job / "last-message-0.txt"), prompt]

    def resume(self, job, cfg, model, web, system_file, session, text, attempt=1):
        return [self.binary, "exec", "resume", "--json", "--skip-git-repo-check",
                "-o", str(job / f"last-message-{attempt}.txt"), session, text]

    def output_path(self, job, attempt):
        return job / ("worker.jsonl" if attempt == 0 else f"attempt-{attempt}.jsonl")

    def result(self, job, attempt, timed_out, started_at=None):
        """This attempt's text, usage and turns; the session id comes from the first attempt."""
        session, usage_in, usage_out, turns, error, ended = None, 0, 0, 0, None, False
        for n in range(attempt + 1):
            for e in jsonl(self.output_path(job, n)):
                t = e.get("type")
                if t == "thread.started":
                    session = session or e.get("thread_id")
                elif n != attempt:
                    continue
                elif t == "turn.completed":
                    turns += 1
                    ended = True
                    u = e.get("usage") or {}
                    usage_in += u.get("input_tokens", 0)
                    usage_out += u.get("output_tokens", 0)
                elif t in ("turn.failed", "error") and n == attempt:
                    error = str(e.get("error") or e.get("message") or e)[:500]
                    ended = True
        msg = job / f"last-message-{attempt}.txt"
        text = msg.read_text(errors="replace") if msg.exists() else ""
        if not text and error:
            text = "API Error: " + error
        # no final turn event: Codex exited (or was killed) mid-turn
        return {"text": text, "session": session, "is_error": bool(error and not text), "turns": turns,
                "input": usage_in, "output": usage_out, "exited": not ended and not timed_out}

    def items(self, job):
        n = 0
        while n == 0 or self.output_path(job, n).exists():
            for e in jsonl(self.output_path(job, n)):
                if e.get("type") == "item.completed":
                    yield e.get("item") or {}
            n += 1

    def stats(self, job, cfg=None):
        results = []
        for it in self.items(job):
            if it.get("type") in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
                results.append(((it.get("type"), (), it.get("id")), None))
        return interface_stats(results, cfg)

    def web_requests(self, job):
        return []

    def steps(self, job):
        steps = []
        for it in self.items(job):
            t = it.get("type")
            if t == "command_execution":
                steps.append(f"exec: {str(it.get('command'))[:150]}".replace("\n", " "))
            elif t == "file_change":
                steps.append("edit: " + ", ".join(c.get("path", "") for c in it.get("changes") or [])[:150])
            elif t == "agent_message" and (it.get("text") or "").strip():
                steps.append("text: " + it["text"].strip()[:150].replace("\n", " "))
        return steps

    def transcript(self, job):
        p = self.output_path(job, 0)
        return p if p.exists() else None


def interface_stats(results, cfg):
    st = {"tool_calls": len(results), "interface_rejections": sum(1 for _, c in results if c),
          "first_call_valid": (results[0][1] is None) if results else None, "recoveries": 0,
          "max_identical_rejections": 0, "max_consecutive_rejections": 0}
    identical, consecutive, stop, counted = {}, 0, None, set()
    for (name, keys, turn), cls in results:
        if cls is None:
            if consecutive:
                st["recoveries"] += 1
            identical, consecutive = {}, 0
            continue
        fp = (name, keys, cls)
        if (turn, fp) not in counted:  # identical parallel calls in one turn count once
            counted.add((turn, fp))
            identical[fp] = identical.get(fp, 0) + 1
        consecutive += 1
        st["max_identical_rejections"] = max(st["max_identical_rejections"], identical[fp])
        st["max_consecutive_rejections"] = max(st["max_consecutive_rejections"], consecutive)
        if cfg and not stop:
            if cfg["interface_stop_identical"] and identical[fp] >= cfg["interface_stop_identical"]:
                stop = f"interface loop: {name}({', '.join(keys)}) rejected {identical[fp]}x ({cls})"
            elif cfg["interface_stop_consecutive"] and consecutive >= cfg["interface_stop_consecutive"]:
                stop = f"interface loop: {consecutive} consecutive tool-interface rejections"
    st["valid_call_rate"] = round(1 - st["interface_rejections"] / len(results), 3) if results else None
    st["stop"] = stop
    return st


HARNESSES = {h.name: h for h in (ClaudeCode(), Codex())}


def parent_harness(environ=None):
    """The harness the calling agent runs in, from its environment, or None."""
    environ = os.environ if environ is None else environ
    for h in HARNESSES.values():
        if any(environ.get(k) for k in h.parent_env):
            return h.name
    return None


def select(cfg, ep, requested=None, environ=None):
    """Pick the worker harness: an explicit choice, else the configured one, else match the parent, else the
    fallback. The endpoint must speak the harness's API; with "auto" a compatible one is chosen instead."""
    choice = requested or cfg["harness"]
    if choice != "auto":
        h = HARNESSES[choice]
        if h.api not in ep["apis"]:
            raise Problem(f"endpoint {ep['name']} doesn't offer the {h.api} API that {h.name} needs")
        return h, "requested" if requested else "configured"
    parent = parent_harness(environ)
    order = [n for n in (parent, cfg["fallback_harness"], *HARNESSES) if n]
    for i, name in enumerate(dict.fromkeys(order)):
        if HARNESSES[name].api in ep["apis"]:
            reason = "matches parent" if name == parent else "fallback"
            return HARNESSES[name], reason
    raise Problem(f"endpoint {ep['name']} offers {ep['apis']}; no harness can use it")
