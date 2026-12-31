"""Harness-neutral core: configuration, endpoints, slots, snapshots, sandbox, gateway, checks and patches."""
import http.client
import http.server
import json
import os
import re
import secrets
import select
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import host_mcp, server_ollama, server_omlx, wsl
from .capacity import Limiter
from .network import Proxy
from .platform_io import lock, private_directory

HOME = Path.home()
CONFIG_PATH = Path(os.environ.get("SUBCONTRACT_CONFIG", HOME / ".config/subcontract/config.toml"))
STATE = Path(os.environ.get("SUBCONTRACT_STATE", HOME / ".local/state/subcontract"))
PKG = Path(__file__).resolve().parent
PROMPTS = PKG / "prompts"
ACTIVE_ENV = "SUBCONTRACT_ACTIVE"
EFFORTS = ("", "low", "medium", "high", "xhigh", "max")
APIS = ("anthropic", "responses")
HARNESS_CHOICES = ("auto", "claude-code", "codex")

DEFAULTS = {
    "harness": "auto", "fallback_harness": "claude-code", "endpoint": None,
    "timeout_seconds": 1800, "check_timeout_seconds": 900, "max_concurrent": 8, "context_tokens": 131072,
    "ready_timeout_seconds": 3, "max_queue": 2, "max_requests": 0, "capacity_probe_seconds": 300, "snapshot_max_mb": 500, "summary_max_chars": 6000,
    "writable_paths": [], "instructions_max_chars": 8000, "report_grace_seconds": 600,
    "interface_stop_identical": 3, "interface_stop_consecutive": 5, "continue_nudges": 1, "server_retries": 2, "harness_retries": 1,
    "first_token_timeout_seconds": 1200, "idle_timeout_seconds": 300,
    "effort": "high", "network": False, "co_author_email": "",
    "hide_paths": ["~/.ssh", "~/.gnupg", "~/.aws", "~/.config", "~/.codex", "~/.claude", "~/.claude.json",
                   "~/.netrc", "~/.git-credentials", "~/.npmrc", "~/.docker", "~/.local/state/subcontract"],
}
RANGES = {"timeout_seconds": (60, 14400), "check_timeout_seconds": (10, 7200), "max_concurrent": (1, 8),
          "context_tokens": (16384, 1048576), "ready_timeout_seconds": (1, 30), "max_queue": (0, 64),
          "max_requests": (0, 64), "capacity_probe_seconds": (60, 7200),
          "snapshot_max_mb": (1, 20000), "summary_max_chars": (500, 100000), "report_grace_seconds": (0, 1800),
          "interface_stop_identical": (0, 100), "interface_stop_consecutive": (0, 100),
          "continue_nudges": (0, 3), "server_retries": (0, 5), "harness_retries": (0, 3),
          "first_token_timeout_seconds": (60, 7200), "idle_timeout_seconds": (30, 3600),
          "instructions_max_chars": (0, 200000)}
# Model servers with an adapter for their own admin API (server_admin = true). An adapter module provides
# server_info(ep, model, timeout), preload(ep, model, timeout) and suggestions(cfg, ep, info); see server_omlx.py.
SERVERS = {"omlx": server_omlx, "ollama": server_ollama}
CO_AUTHOR = re.compile(r"[^<>\n]+ <[^<>\s]+@[^<>\s]+>")
CO_AUTHOR_EMAIL = "367519190+subcontract-worker@users.noreply.github.com"  # GitHub account subcontract-worker


def co_author(cfg, ep, model):
    """The worker's Co-Authored-By trailer, offered to the parent; whether to use it is the parent's call.
    The endpoint's co_author when the job uses its model, else the model id with co_author_email."""
    if ep["co_author"] and model == ep["model"]:
        return f"Co-Authored-By: {ep['co_author']}"
    return f"Co-Authored-By: {model} <{cfg['co_author_email'] or CO_AUTHOR_EMAIL}>"
SAMPLING = {"temperature": (0.0, 2.0, float), "top_p": (0.0, 1.0, float), "top_k": (1, 1000, int)}  # per endpoint


class Problem(Exception):
    pass


# ---------------------------------------------------------------- configuration

def validate(data):
    cfg = {**DEFAULTS, **{k: v for k, v in data.items() if k != "endpoints"}}
    try:
        host_mcp.validate(cfg.get("mcp", {}))
    except ValueError as e:
        raise Problem(str(e)) from e
    for key, (lo, hi) in RANGES.items():
        if not isinstance(cfg[key], int) or isinstance(cfg[key], bool) or not lo <= cfg[key] <= hi:
            raise Problem(f"config {key} must be an integer in {lo}..{hi}")
    if cfg["co_author_email"] and not (isinstance(cfg["co_author_email"], str)
                                       and re.fullmatch(r"[^<>\s]+@[^<>\s]+", cfg["co_author_email"])):
        raise Problem("config co_author_email must be an email address")
    if not isinstance(cfg["network"], bool):
        raise Problem("config network must be true or false")
    if cfg["effort"] not in EFFORTS:
        raise Problem(f"config effort must be one of {', '.join(repr(e) for e in EFFORTS)}")
    for stale in ("sampling_override", *SAMPLING):
        if stale in data:
            raise Problem(f"config {stale}: sampling is set per endpoint now ([endpoints.NAME] {', '.join(SAMPLING)})")
    if cfg["harness"] not in HARNESS_CHOICES or cfg["fallback_harness"] not in HARNESS_CHOICES[1:]:
        raise Problem(f"config harness must be one of {HARNESS_CHOICES}; fallback_harness one of {HARNESS_CHOICES[1:]}")
    endpoints = data.get("endpoints") or {}
    if not endpoints:
        raise Problem("config needs at least one [endpoints.NAME] table")
    cfg["endpoints"] = {}
    for name, ep in endpoints.items():
        ep = dict(ep)
        for key in ("base_url", "model"):
            if not ep.get(key):
                raise Problem(f"endpoint {name}: '{key}' is required")
        if ep.get("api_key_env"):
            ep["api_key"] = os.environ.get(ep["api_key_env"], "")
        if not ep.get("api_key"):
            raise Problem(f"endpoint {name}: set api_key or an exported api_key_env")
        ep["apis"] = list(ep.get("apis") or ["anthropic"])
        bad = [a for a in ep["apis"] if a not in APIS]
        if bad:
            raise Problem(f"endpoint {name}: unknown apis {bad}; known: {APIS}")
        ep["base_url"] = ep["base_url"].rstrip("/").removesuffix("/v1")
        ep["name"] = name
        for key, (lo, hi, kind) in SAMPLING.items():
            v = ep.get(key)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                                  or (kind is int and not isinstance(v, int)) or not lo <= v <= hi):
                raise Problem(f"endpoint {name}: {key} must be {'an integer' if kind is int else 'a number'} in {lo}..{hi}")
        ep["sampling"] = {k: ep[k] for k in SAMPLING if ep.get(k) is not None}
        if "web_search" in ep:
            raise Problem(f"endpoint {name}: web_search is now `web` (the server's /v1/web search and fetch)")
        for flag in ("web", "server_admin"):
            ep[flag] = ep.get(flag, False)
            if not isinstance(ep[flag], bool):
                raise Problem(f"endpoint {name}: {flag} must be true or false")
        ep["co_author"] = ep.get("co_author", "")
        if ep["co_author"] and not (isinstance(ep["co_author"], str) and CO_AUTHOR.fullmatch(ep["co_author"])):
            raise Problem(f'endpoint {name}: co_author must look like "Name <email>"')
        ep["server"] = ep.get("server", "")
        if ep["server"] and ep["server"] not in SERVERS:
            raise Problem(f"endpoint {name}: server must be one of {', '.join(SERVERS)} (or left out)")
        if ep["server_admin"] and not ep["server"]:
            raise Problem(f"endpoint {name}: server_admin needs server = one of {', '.join(SERVERS)}")
        cfg["endpoints"][name] = ep
    set_endpoint_order(cfg, data.get("endpoint", next(iter(endpoints))))
    cfg["writable_paths"] = [str(Path(p).expanduser()) for p in cfg["writable_paths"]]
    cfg["hide_paths"] = [str(Path(p).expanduser()) for p in cfg["hide_paths"]]
    return cfg


def set_endpoint_order(cfg, value):
    names = value if isinstance(value, list) else [value]
    if not names or not all(isinstance(name, str) and name for name in names):
        raise Problem("config endpoint must be a name or a nonempty list of names")
    if len(set(names)) != len(names):
        raise Problem("config endpoint contains duplicate names")
    for name in names:
        if name not in cfg["endpoints"]:
            raise Problem(f"config endpoint '{name}' is not defined")
    cfg["endpoint_order"] = names
    cfg["endpoint"] = names[0]


PROJECT_KEYS = {"endpoint", "model", "timeout_seconds", "check_timeout_seconds", "max_concurrent",
                "effort", "link", "check", "kind"}


def project_defaults(path, root, cwd):
    """Read only job defaults. Repository files cannot supply credentials or sandbox permissions."""
    if not path.resolve().is_relative_to(root) or not path.is_file():
        raise Problem(f"{path} must be a regular file inside the project")
    values = tomllib.loads(path.read_text())
    refused = values.keys() - PROJECT_KEYS
    if refused:
        raise Problem(f"{path}: forbidden project settings: {', '.join(sorted(refused))}")
    if "kind" in values and values["kind"] not in KINDS:
        raise Problem(f"{path}: unknown kind")
    if "model" in values and (not isinstance(values["model"], str) or not values["model"].strip()):
        raise Problem(f"{path}: model must be a nonempty id")
    for key in ("link", "check"):
        items = values.get(key, [])
        if not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
            raise Problem(f"{path}: {key} must be a list of nonempty strings")
        for item in items:
            if key == "check" and re.search(r"[;&|<>`$\n]", item):
                raise Problem(f"{path}: use a simple check command or a project script")
            words = shlex.split(item) if key == "check" else [item]
            base = cwd if key == "check" else root
            for word in words:
                value = word.partition("=")[2] if "=" in word and key == "check" else word
                p = Path(value)
                if (p.is_absolute() or ".." in p.parts or value.startswith("~") or "\n" in value
                        or not (base / p).resolve().is_relative_to(root)):
                    raise Problem(f"{path}: {key} paths must stay inside the project")
    return values


def load_config(path=None, cwd=None):
    path = Path(path or CONFIG_PATH)
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise Problem(f"missing config {path}; run `subcontract install` to create it")
    cfg = validate(data)
    sources = {key: str(path) for key in data.keys() & PROJECT_KEYS}
    cfg["sources"] = sources
    if cwd is None:
        return cfg
    cwd = Path(cwd).resolve()
    if not cwd.is_dir():
        raise Problem(f"cwd {cwd} is not a directory")
    root = repo_root(cwd).resolve()
    for name in ("config.toml", "config.local.toml"):
        project = root / ".subcontract" / name
        if not project.exists():
            continue
        try:
            values = project_defaults(project, root, cwd)
        except (ValueError, OSError, RuntimeError) as e:
            raise Problem(f"{project}: {e}") from e
        merged = validate({**data, **values})
        if merged["max_concurrent"] > cfg["max_concurrent"]:
            raise Problem(f"{project}: max_concurrent may only be lowered")
        sources.update(dict.fromkeys(values, str(project)))
        data.update(values)
        cfg = merged
    cfg["sources"] = sources
    return cfg


def endpoint(cfg, name=None):
    name = name or cfg["endpoint"]
    if name not in cfg["endpoints"]:
        raise Problem(f"unknown endpoint '{name}'; defined: {', '.join(cfg['endpoints'])}")
    return cfg["endpoints"][name]


def select_endpoint(cfg, name=None, model=None, compatible=None):
    """Probe once per candidate. A single or forced endpoint can still queue at the gateway."""
    names = [name] if name else cfg["endpoint_order"]
    skipped = []
    for candidate in names:
        ep = endpoint(cfg, candidate)
        try:
            if compatible:
                compatible(ep)
            info = probe(cfg, ep, model or ep["model"])
            cap = limiter(cfg, ep, server_max(info)).snapshot()
            if len(names) > 1 and cap["requests_in_flight"] + cap["requests_waiting"] >= cap["request_limit"]:
                raise Problem("no-free-slot")
        except Problem as exc:
            if len(names) == 1:
                raise
            reason = "model-missing" if "not offered" in str(exc) else str(exc)
            skipped.append({"endpoint": candidate, "reason": reason})
            continue
        info.update(cap, endpoint=candidate, skipped=skipped)
        return ep, info
    raise Problem("no available endpoint: " + ", ".join(f"{s['endpoint']} ({s['reason']})" for s in skipped))


def emit(value):
    print(json.dumps(value, indent=2))


def git(*args, cwd, check=True, binary=False, **kw):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, **kw)
    if check and r.returncode:
        raise Problem(f"git {' '.join(args)} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout if binary else r.stdout.decode("utf-8", errors="surrogateescape")


# ---------------------------------------------------------------- readiness and slots

def http_json(ep, path, timeout):
    req = urllib.request.Request(ep["base_url"] + path, headers={
        "x-api-key": ep["api_key"], "Authorization": "Bearer " + ep["api_key"]})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def probe(cfg, ep, model):
    """Check the server without loading a model or sending inference."""
    t = cfg["ready_timeout_seconds"]
    out = {"endpoint": ep["name"], "server": ep["base_url"], "model": model}
    try:
        models = {m["id"]: m for m in http_json(ep, "/v1/models", t).get("data", [])}
    except urllib.error.HTTPError as e:
        raise Problem("authentication failed" if e.code in (401, 403) else f"/v1/models returned HTTP {e.code}")
    except (OSError, ValueError, http.client.HTTPException, KeyError, TypeError, AttributeError) as e:
        raise Problem(f"server unreachable: {getattr(e, 'reason', e)}")
    if model not in models:
        raise Problem(f"model '{model}' not offered; available: {', '.join(sorted(models))}")
    out["context_tokens"] = models[model].get("max_model_len")
    try:  # oMLX extension; other servers simply lack it
        s = http_json(ep, "/api/status", t)
        out.update(loaded=s.get("loaded_models"), queue=s.get("active_requests", 0) + s.get("waiting_requests", 0))
        out["own_jobs"] = busy_slots(cfg)
        foreign = out["queue"] - out["own_jobs"]
        if foreign > cfg["max_queue"]:
            raise Problem(f"server busy: {foreign} other requests active or waiting (max_queue {cfg['max_queue']})")
    except (OSError, ValueError, http.client.HTTPException, TypeError, AttributeError):
        pass
    if ep["server_admin"]:  # opt-in: read the server's own settings through its admin API (server_<name>.py)
        adapter = SERVERS[ep["server"]]
        info = adapter.server_info(ep, model, max(t, 10))
        out["server_admin"] = info
        out["suggestions"] = [info["error"]] if "error" in info else adapter.suggestions(cfg, ep, info)
    return out


def slot_path(i):
    return STATE / f"slot-{i}.lock"


def busy_slots(cfg):
    n = 0
    for i in range(cfg["max_concurrent"]):
        if not slot_path(i).exists():
            continue
        with slot_path(i).open("a") as f:
            try:
                lock(f, blocking=False)
            except BlockingIOError:
                n += 1
    return n


def take_slot(cfg):
    private_directory(STATE)
    for i in range(cfg["max_concurrent"]):
        f = slot_path(i).open("a")
        try:
            lock(f, blocking=False)
            return f
        except BlockingIOError:
            f.close()
    raise Problem(f"all {cfg['max_concurrent']} worker slot(s) busy")


# ---------------------------------------------------------------- prompts

KINDS = sorted(f.stem.removeprefix("kind-") for f in PROMPTS.glob("kind-*.md"))
WRITING_KINDS = {"change", "tests"}
# Follow-up messages sent by resuming the worker's session. They say who sends them: workers otherwise take
# them for the user, and have read a report request as an order not to finish their work.
FROM_TOOL = "[subcontract] This message comes from the subcontract tool that runs you, not from the user. "
FINISH = (FROM_TOOL + "Your time limit has been reached. Stop working and write your final report now from what "
          "you have done and verified, starting with the STATUS: line. Report unfinished work as partial.")
CONTINUE = (FROM_TOOL + "Your turn ended before the task was finished and without the final report. Continue the "
            "task now with your next tool call. When it is done, end with the report, starting with the STATUS: "
            "line.")
SERVER_RETRY = (FROM_TOOL + "The model server failed while producing your last reply, so that reply was cut off "
                "and is lost. Nothing is wrong with your work. Continue the task from where you were.")
HARNESS_RETRY = (FROM_TOOL + "The program running you stopped unexpectedly before your turn ended, so your last "
                 "reply may be lost. Nothing is wrong with your work. Continue the task from where you were.")
SERVER_RETRY_WAIT = 15   # seconds before resuming after a server failure, so the server can free memory
NET_ON = ("Network access is allowed where the task needs it, such as services on the local network that the task "
          "names. Never send project code, file contents, internal names or credentials to outside services.")
NET_OFF = "The network is blocked: only your model server is reachable{web}."
NET_OFF_WEB = ", plus the web tools"
WEB_ON = ("Use {web_tools} for public documentation and reference pages when they help. Never put project code, "
          "file contents, internal names, paths, hostnames or credentials into a URL or search query.")


def project_rules(cwd, names=("CLAUDE.md", "AGENTS.md")):
    """Instruction files from cwd up to /, outermost first, with @imports inlined: [(path, text)]."""
    seen, parts = set(), []
    for d in [cwd, *cwd.parents]:
        for name in names:
            p = d / name
            if not p.is_file() or p.resolve() in seen:
                continue
            seen.add(p.resolve())
            lines, source = [], p
            raw = [l for l in p.read_text(errors="replace").splitlines() if l.strip()]
            if len(raw) == 1 and re.fullmatch(r"@(\S+)", raw[0].strip()):
                source = d / raw[0].strip()[1:]  # a pure import wrapper: name the imported file
            for line in p.read_text(errors="replace").splitlines():
                m = re.fullmatch(r"@(\S+)", line.strip())
                target = (d / m.group(1)) if m else None
                if target and target.is_file():
                    if target.resolve() not in seen:
                        seen.add(target.resolve())
                        lines.append(target.read_text(errors="replace"))
                else:
                    lines.append(line)
            text = "\n".join(lines).strip()
            if text:
                parts.append((source, text))
    return list(reversed(parts))


def repo_root(cwd):
    top = git("rev-parse", "--show-toplevel", cwd=cwd, check=False).strip()
    return Path(top) if top else cwd


def tool_list(tools):
    return ", ".join(tools[:-1]) + " and " + tools[-1] if len(tools) > 1 else tools[0]


def compose_system(harness, kind, cwd, cfg, web=(), network=False):
    """Small core + one task-kind module + the project rules the harness won't find in the snapshot.

    Each harness loads its own instruction files (`harness.rule_files`) inside the snapshot. Files above
    the snapshot root, and in-repo files in a directory without a native one, are inlined here, capped."""
    core = (PROMPTS / "core.md").read_text().strip()
    web_text = NET_ON if network else NET_OFF.replace("{web}", NET_OFF_WEB if web else "")
    if web:
        web_text += " " + WEB_ON.replace("{web_tools}", tool_list(list(web)))
    core = core.replace("{tools}", harness.tool_text(web)).replace("{web}", web_text)
    parts = [core, (PROMPTS / f"kind-{kind}.md").read_text().strip()]
    root = repo_root(cwd).resolve()
    rules = [(path, text) for path, text in project_rules(cwd)
             if not path.resolve().is_relative_to(root)
             or not any((path.parent / n).is_file() for n in harness.rule_files)]
    note = ("# Project rules\nFollow the project's coding rules (CLAUDE.md/AGENTS.md) in the code you write. Ignore their "
            "instructions about committing, pushing, status files, journals or other repositories: the parent handles those.")
    limit = cfg["instructions_max_chars"]
    if rules and limit:
        body = "\n\n".join(f"## {path}\n{text}" for path, text in rules)
        if len(body) > limit:
            body = body[:limit] + "\n[truncated; read the files above for the rest]"
        note += "\n\n" + body
    elif rules:
        note += " More rules are in: " + ", ".join(str(path) for path, _ in rules)
    parts.append(note)
    return "\n\n".join(parts) + "\n"


def build_prompt(task, writes, checks, rel):
    scope = ("You may modify only these paths (relative to your working directory): " + ", ".join(writes)
             if writes else "This is a READ-ONLY task: do not modify any files.")
    lines = [task.strip(), "", "## Assignment limits", scope]
    if rel != Path("."):
        lines.append(f"Your working directory is {rel} inside a private snapshot of the repository.")
    if checks:
        lines.append("The parent will independently run these checks afterwards; run them yourself first:")
        lines += [f"- `{c}`" for c in checks]
    return "\n".join(lines)


def next_followup(text, server_failed, followups, timed_out, code, left, cfg, exited=False):
    """What to send the worker after an attempt ends: (cause, message, seconds) or None to finish.
    A reply the server cut off is retried, and so is a harness that exited mid-turn without its result;
    a turn that ended early without the report is told to continue; only after the time limit, or once
    continuing is used up, is the report requested, and only once."""
    if server_failed and followups.count("server_retry") < cfg["server_retries"] and not timed_out and left > 60:
        return "server_retry", SERVER_RETRY, left
    if exited and not timed_out:
        # A failed server request owns its retry budget. An exit is never a normal end of turn,
        # even when the harness returned zero.
        if server_failed or followups.count("harness_retry") >= cfg["harness_retries"] or left <= 60:
            return None
        return "harness_retry", HARNESS_RETRY, left
    if parse_status(text) != "unreported" or "report" in followups:
        return None
    if timed_out:
        return ("report", FINISH, cfg["report_grace_seconds"]) if cfg["report_grace_seconds"] > 0 else None
    if code:
        return None
    if followups.count("continue") < cfg["continue_nudges"] and left > 120:
        return "continue", CONTINUE, left
    return ("report", FINISH, min(left, 600)) if left > 30 else None


def summarize(text, cap, report):
    """Write the worker's full report to `report` and return it for the result, cut to `cap` characters with
    a note saying where the rest is."""
    report.write_text(text)
    if len(text) <= cap:
        return text
    return text[:cap] + f"\n[truncated at {cap} of {len(text)} characters; full report: {report}]"


STATUS_LINE = re.compile(r"^[ \t>#*_-]*STATUS:[ \t*_]*(completed|partial|blocked|failed)\b(?![ \t*_]*\|)",
                         re.I | re.M)


def parse_status(text):
    """The last `STATUS: <value>` line. Only at the start of a line, and not the format template
    ("STATUS: completed | partial | ..."): workers quote both while thinking aloud."""
    found = STATUS_LINE.findall(text or "")
    return found[-1].lower() if found else "unreported"


# ---------------------------------------------------------------- snapshot and sandbox

def check_tree(root, max_mb):
    """Stop at the configured non-Git size bound and never follow directory links."""
    size = 0
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for item in entries:
                info = item.stat(follow_symlinks=False)
                if os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise Problem(f"Windows snapshots cannot include links or junctions: {item.path}")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(item.path)
                else:
                    size += info.st_size
                    if size > max_mb * 1024 * 1024:
                        raise Problem(f"{root} is over snapshot_max_mb {max_mb}")


def windows_snapshot(top, src):
    """Build a self-contained Git baseline without sharing objects or following reparse points."""
    files = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=top)
    src.mkdir()
    for name in filter(None, files.split("\0")):
        path = top / name
        reserved = os.path.isreserved(name) if hasattr(os.path, "isreserved") else Path(name).is_reserved()
        if not path.is_relative_to(top) or ".." in Path(name).parts or reserved:
            raise Problem(f"unsupported Windows snapshot path {name!r}")
        current = top
        for component in Path(name).parts:
            current /= component
            try:
                info = current.lstat()
            except FileNotFoundError:  # tracked file deleted in the working tree
                break
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise Problem(f"Windows snapshots cannot include links or junctions: {name}")
        else:
            if not path.is_file():
                raise Problem(f"unsupported Windows snapshot entry {name!r}")
            dest = src / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
    git("init", "-q", cwd=src)
    git("config", "core.autocrlf", "false", cwd=src)


def snapshot(job, cwd, links, cfg):
    """Copy the working state (including uncommitted and untracked files) into job/src."""
    src = job / "src"
    top = git("rev-parse", "--show-toplevel", cwd=cwd, check=False).strip()
    if os.name == "nt" and (links or cwd.drive.startswith("\\\\")):
        raise Problem("Windows snapshots require a local checkout without --link")
    if top and os.name == "nt":
        top = Path(top)
        windows_snapshot(top, src)
    elif top:
        top = Path(top)
        base = git("stash", "create", cwd=top).strip() or git("rev-parse", "HEAD", cwd=top).strip()
        git("clone", "-q", "--shared", "--no-checkout", str(top), str(src), cwd=job)
        git("checkout", "-q", "--detach", base, cwd=src)
        untracked = git("ls-files", "-z", "--others", "--exclude-standard", cwd=top).split("\0")
        for rel in filter(None, untracked):
            dest = src / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(top / rel, dest, follow_symlinks=False)
    else:
        top = cwd
        check_tree(cwd, cfg["snapshot_max_mb"])
        shutil.copytree(cwd, src, symlinks=True)
        git("init", "-q", cwd=src)
        git("config", "core.autocrlf", "false", cwd=src)
    exclude = src / ".git/info/exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    for rel in links:
        target = (top / rel).resolve()
        dest = src / rel
        if (Path(rel).is_absolute() or ".." in Path(rel).parts or not target.is_relative_to(top.resolve())
                or not dest.parent.resolve().is_relative_to(src.resolve())):
            raise Problem(f"--link {rel}: path must stay inside the repository")
        if not target.exists():
            raise Problem(f"--link {rel}: {target} does not exist")
        if dest.exists() or dest.is_symlink():
            raise Problem(f"--link {rel}: already present in the snapshot")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.symlink_to(target)
        with exclude.open("a") as f:
            f.write("/" + rel.strip("/") + "\n")
    ident = ["-c", "user.name=subcontract", "-c", "user.email=worker@localhost"]
    git("add", "-A", cwd=src)
    git(*ident, "commit", "-q", "--allow-empty", "--no-verify", "-m", "baseline", cwd=src)
    return top, src


def wsl_boundary(cfg, cwd):
    """Reject Windows-backed paths and verify the namespace before contacting a model server."""
    if wsl.version() is None:
        return
    if wsl.version() == 1:
        raise Problem("WSL1 cannot run workers; use WSL2 with a Linux checkout")
    try:
        mounts = wsl.hidden()
        for path in [repo_root(Path(cwd).resolve()), STATE, *cfg["writable_paths"]]:
            if wsl.exposed(path, mounts) or any(m.is_relative_to(Path(path).resolve()) for m in mounts):
                raise Problem("WSL2 requires Linux paths for checkout, state and writable_paths; use your Linux home")
        check = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--unshare-net", "--unshare-pid",
                                "--", "/bin/true"], capture_output=True, timeout=10)
        if check.returncode:
            raise Problem("WSL2 bubblewrap probe failed; enable unprivileged user namespaces in the distribution")
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired) as exc:
        raise Problem(f"cannot verify WSL2 isolation: {exc}") from exc


def sandbox_tool():
    """The sandbox this platform uses, or a Problem saying what is missing."""
    if sys.platform == "darwin":
        if not Path(SANDBOX_EXEC).exists():
            raise Problem(f"{SANDBOX_EXEC} not found")
        return "seatbelt"
    if sys.platform.startswith("linux"):
        if not shutil.which("bwrap"):
            raise Problem("bubblewrap (bwrap) not installed")
        return "bwrap"
    if sys.platform == "win32":
        raise Problem("native Windows sandbox unavailable: use a Linux checkout in WSL2")
    raise Problem(f"unsupported platform {sys.platform}: subcontract needs Linux or macOS")


def exposed_dirs(cfg, binary):
    """A harness installed inside a hidden path (Codex's standalone install lives in ~/.codex/packages) must
    stay runnable: return its install folder (the folder above bin/) to show read-only, never a whole hidden
    path."""
    found = shutil.which(binary) if binary else None
    if not found:
        return []
    real = Path(found).resolve()
    for h in cfg["hide_paths"]:
        h = Path(h).resolve()
        if real.is_relative_to(h):
            d = real.parent.parent if real.parent.name == "bin" else real.parent
            return [str(d)] if d != h and d.is_relative_to(h) else []
    return []


def harness_command(cfg, binary):
    """The command to start the harness with: its resolved real path when it is installed inside a hidden
    path, since the symlinks leading there (~/.local/bin/codex -> ~/.codex/...) are hidden too."""
    return str(Path(shutil.which(binary)).resolve()) if exposed_dirs(cfg, binary) else binary


def sandbox_argv(job, cwd_in_src, cfg, root=None, binary=None, network=True, gateway=None):
    """Host read-only, credential locations hidden, the job folder writable. The process starts in
    `cwd_in_src` (run_limited's cwd). `binary` is the harness command, kept runnable if it is installed inside
    a hidden path. With `network` off nothing outside is reachable except `gateway` (the job's Gateway), on
    its own 127.0.0.1 port: on macOS by Seatbelt rules, on Linux through an empty network namespace and
    netforward.py, which carries that port to the gateway's Unix socket."""
    expose = exposed_dirs(cfg, binary)
    if sandbox_tool() == "seatbelt":
        port = gateway.port if gateway and gateway.proxy else None
        return seatbelt_argv(job, cfg, expose, network, port)
    argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    mounts = wsl.hidden()
    for p in [*cfg["hide_paths"], *map(str, mounts)]:
        if Path(p).is_dir():
            argv += ["--tmpfs", p]
        elif Path(p).exists():
            argv += ["--ro-bind", "/dev/null", p]
    for d in expose:
        if wsl.exposed(d, mounts):
            raise Problem("install a Linux harness inside WSL2")
        argv += ["--ro-bind", d, d]
    if root and Path(root).resolve().is_relative_to("/tmp"):  # the snapshot borrows its git objects
        argv += ["--ro-bind", str(root), str(root)]
    argv += ["--bind", str(job), str(job)]
    for p in cfg["writable_paths"]:
        if Path(p).exists():
            argv += ["--bind", p, p]
    argv += ["--unshare-pid", "--unshare-ipc", "--die-with-parent", "--chdir", str(cwd_in_src)]
    if network:
        return argv
    argv.append("--unshare-net")
    if gateway:
        argv += [sys.executable, "-I", str(PKG / "netforward.py"), "--port", str(gateway.port),
                 "--socket", gateway.listen_unix(job / "gateway.sock"), "--"]
    return argv


SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def seatbelt_profile(job, cfg, expose=(), network=True, port=None):
    """macOS Seatbelt profile and its parameters: writes only to the job folder, writable_paths, the per-user
    Darwin temp folder and terminal devices; hide_paths unreadable. Paths are passed as -D parameters, so
    they need no quoting inside the profile."""
    params, writable, hidden = {"JOB": str(Path(job).resolve())}, ['(subpath (param "JOB"))'], []
    for i, p in enumerate(q for q in cfg["writable_paths"] if Path(q).exists()):
        params[f"W{i}"] = str(Path(p).resolve())
        writable.append(f'(subpath (param "W{i}"))')
    for i, p in enumerate(q for q in cfg["hide_paths"] if Path(q).exists()):
        params[f"H{i}"] = str(Path(p).resolve())
        hidden.append(f'(subpath (param "H{i}"))')
    readable = []
    for i, d in enumerate(expose):
        params[f"R{i}"] = d
        readable.append(f'(subpath (param "R{i}"))')
    profile = "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        *(["(deny file-read* file-write* " + " ".join(hidden) + ")"] if hidden else []),
        # later rules win: the job folder sits inside a hidden path (the state folder)
        "(allow file-read* file-write* " + " ".join(writable) + ")",
        *(["(allow file-read* " + " ".join(readable) + ")"] if readable else []),
        '(allow file-write* (subpath "/private/var/folders") (literal "/dev/null") (literal "/dev/zero")'
        ' (literal "/dev/dtracehelper") (regex #"^/dev/tty") (regex #"^/dev/fd/"))',
        # network off: the host only (the gateway, local test servers) and local Unix sockets
        *([] if network else ['(deny network-outbound)',
                              f'(allow network-outbound (remote ip "localhost:{port or "*"}") (remote unix-socket))']),
    ])
    return profile, params


def seatbelt_argv(job, cfg, expose=(), network=True, port=None):
    profile, params = seatbelt_profile(job, cfg, expose, network, port)
    argv = [SANDBOX_EXEC, "-p", profile]
    for k, v in params.items():
        argv += ["-D", f"{k}={v}"]
    return argv


def base_env(job, extra):
    """A small allowlisted environment: nothing from the parent's credentials or agent variables."""
    env = {k: os.environ[k] for k in ("PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM", "SHELL") if k in os.environ}
    if wsl.version() == 2:
        env["PATH"] = wsl.linux_path(env.get("PATH", ""), wsl.hidden())
        env["SHELL"] = "/bin/bash"
    tmp = job / "home/tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env.update(HOME=str(HOME), TMPDIR=str(tmp), PYTHONDONTWRITEBYTECODE="1", **{ACTIVE_ENV: "1"})
    env.update(extra)
    return env


def stop_group(p):
    import signal
    if os.name == "nt":
        subprocess.run(["taskkill.exe", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        p.wait(timeout=10)
        return
    os.killpg(p.pid, signal.SIGTERM)
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()


def run_limited(argv, env, cwd, timeout, stdout, stderr, watch=None, extra=None):
    """Run with a deadline. `watch()` is polled every 2 s; a non-empty return stops the run. `extra()` gives
    seconds added to the deadline (time spent waiting for server capacity, capped at `timeout`).
    Returns (exit code or None, timed_out, stop reason or None)."""
    p = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                         start_new_session=True)
    start, timeout = time.time(), max(1, timeout)
    base = extra() if extra else 0
    while True:
        deadline = start + timeout + (min(timeout, extra() - base) if extra else 0)
        try:
            return p.wait(timeout=max(0.1, min(2, deadline - time.time()))), False, None
        except subprocess.TimeoutExpired:
            pass
        if time.time() >= deadline:
            stop_group(p)
            return None, True, None
        reason = watch() if watch else None
        if reason:
            stop_group(p)
            return None, False, reason


# ---------------------------------------------------------------- gateway

ACTIVITY_INTERVAL = 30  # seconds between independent checks before the first token


class FirstTokenWatch:
    """Interrupt a blocked HTTP read only when oMLX repeatedly reports an idle server."""
    def __init__(self, ep, timeout, sock):
        self.done = threading.Event()
        self.lost = False
        threading.Thread(target=self.watch, args=(ep, timeout, sock), daemon=True).start()

    def watch(self, ep, timeout, sock):
        was_idle = False
        while not self.done.wait(ACTIVITY_INTERVAL):
            try:
                status = http_json(ep, "/api/status", timeout)
            except (OSError, ValueError, http.client.HTTPException):
                return  # preserve the normal timeout if activity cannot be verified
            if not isinstance(status, dict) or self.done.is_set():
                return
            idle = (status.get("active_requests") == 0 and status.get("waiting_requests") == 0
                    and not status.get("models_loading"))
            if idle and was_idle:
                self.lost = True
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            was_idle = idle


class Gateway:
    """Local relay between the sandboxed harness and the model server. It applies the configured sampling
    on Anthropic Messages and OpenAI Responses requests, and
    keeps the real API key out of the sandbox: the harness gets a one-job token instead. Model requests pass
    through the endpoint's shared adaptive limiter (capacity.py), so jobs wait here, not in the server's queue."""

    HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "host", "x-api-key", "authorization"}
    SAMPLED = {"/v1/messages", "/v1/responses"}
    # A streamed reply ends with message_stop (Anthropic) or a final response.* event (Responses). An error
    # event, or a stream that just stops, means the server failed mid-reply, e.g. out of memory; harnesses
    # then often treat the cut-off text as a normal end of turn.
    STREAM_END = re.compile(rb"message_stop|response\.(?:completed|incomplete)")
    # oMLX ends an aborted reply normally but appends "\n\n[Error: <reason>]" to its text (JSON-escaped here).
    STREAM_ERROR = re.compile(rb"(?m)^event: ?error\b|\"type\": ?\"response\.failed\"|\\n\\n\[Error: ")
    ERROR_MESSAGE = re.compile(rb'\[Error: ((?:[^"\\\]]|\\.){1,300})|"message": ?"((?:[^"\\]|\\.){1,300})"')

    def __init__(self, cfg, ep, known=None, allow_hosts=()):
        self.token = secrets.token_hex(24)
        self.cfg, self.ep = cfg, ep
        self.limiter = limiter(cfg, ep, known)
        self.web = []       # web searches and fetches relayed for the worker (the web MCP bridge)
        self.mcp = {}
        self.mcp_calls = []
        self.unix = None
        self.lock = threading.Lock()
        self.failures = []  # model replies the server failed or cut off: {"at", "error"}
        self.last_failure = None  # the most recent model call's failure, None once a call succeeds
        self.waiting = {}  # request id to time it joined the slot queue
        self.upstream = set()  # open connections to the model server, cut by close()
        self.state = None   # job folder file that mirrors the failures, for `progress` while the job runs
        self.closing = threading.Event()
        up = urllib.parse.urlsplit(ep["base_url"])
        gw = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def relay(self, method):
                if method == "CONNECT" or self.path.startswith(("http://", "https://")):
                    if gw.proxy:
                        gw.proxy.handle(self)
                    else:
                        self.send_error(403)
                    return
                if method not in ("POST", "GET"):
                    self.send_error(405)
                    return
                if self.headers.get("x-api-key") != gw.token and self.headers.get("Authorization") != "Bearer " + gw.token:
                    self.send_error(403)
                    return
                body = self.rfile.read(int(self.headers.get("content-length") or 0)) if method == "POST" else None
                path = urllib.parse.urlsplit(self.path).path
                if path.startswith("/mcp/"):
                    self.host_tool(path[5:], body)
                    return
                model_call = method == "POST" and path in Gateway.SAMPLED
                if method == "POST" and path in ("/v1/web/search", "/v1/web/fetch"):
                    try:
                        arg = json.loads(body or b"{}")
                        item = f"{path.rsplit('/', 1)[1]}: {arg.get('query') or arg.get('url')}"
                    except (ValueError, AttributeError):
                        item = path
                    if item not in gw.web:
                        gw.web.append(item)
                if body and model_call:
                    body = apply_sampling(body, ep)
                # After a failure, a server that doesn't answer a quick check (crashed, hung, restarting) fails
                # the request at once rather than holding it for the first-token timeout; the job's server
                # retries then resume the worker once it is back.
                if model_call and gw.last_failure and not gw.reachable():
                    gw.record("model server unreachable")
                    try:
                        self.send_error(503, "model server unreachable")
                    except OSError:
                        pass
                    return
                for attempt in range(cfg["server_retries"] + 1):
                    if not self.forward(method, body, model_call, attempt < cfg["server_retries"]):
                        return
                    # Release the slot before backing off, so other jobs can finish.
                    if gw.closing.wait(SERVER_RETRY_WAIT) or peer_closed(self.connection):
                        return

            def forward(self, method, body, model_call, can_retry):
                """Return True only for a request safe to repeat before responding to the client."""
                rid, status = secrets.token_hex(8), 0
                # A request whose harness hung up (killed at a timeout) while it waited for capacity is dropped
                # rather than sent: the server would generate a reply nobody reads.
                if model_call and not gw.acquire(rid, self.connection):
                    return
                headers = {k: v for k, v in self.headers.items() if k.lower() not in Gateway.HOP}
                headers.update({"x-api-key": ep["api_key"], "Authorization": "Bearer " + ep["api_key"]})
                if model_call:
                    headers["Accept-Encoding"] = "identity"
                conn_cls = http.client.HTTPSConnection if up.scheme == "https" else http.client.HTTPConnection
                # Until the reply's first token the server may be loading the model or reading a long prompt;
                # after it, a silent connection means the server stalled or died without closing it.
                conn = conn_cls(up.netloc, timeout=min(30, cfg["first_token_timeout_seconds"]))
                sock, started, generating = None, False, False
                watch = None
                try:
                    conn.connect()
                    sock = conn.sock  # kept: http.client drops conn.sock once a reply that closes is underway
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                    sock.settimeout(cfg["first_token_timeout_seconds"])
                    with gw.lock:
                        if gw.closing.is_set():
                            return
                        gw.upstream.add(sock)
                    conn.request(method, up.path.rstrip("/") + self.path, body=body, headers=headers)
                    if model_call and ep.get("server") == "omlx":
                        watch = FirstTokenWatch(ep, cfg["ready_timeout_seconds"], sock)
                    resp = conn.getresponse()
                    status = resp.status
                    prefix = b""
                    guard = None
                    if model_call and status == 400:
                        prefix = resp.read(8192)
                        guard = server_omlx.memory_guard(prefix)
                        if guard:
                            gw.record(guard, kind="memory_guard")
                            status = 503  # reduce the adaptive limit
                            if can_retry:
                                return True
                    streaming = "event-stream" in (resp.getheader("content-type") or "")
                    if model_call:
                        gw.limiter.response(rid, streaming)
                    watching = model_call and streaming
                    self.send_response(resp.status)
                    for k, v in resp.getheaders():
                        if k.lower() not in Gateway.HOP:
                            self.send_header(k, v)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    started = True
                    tail, ended, error, client_gone = b"", False, None, False
                    while chunk := prefix or resp.read1(65536):
                        prefix = b""
                        if not generating and b"delta" in tail + chunk:  # first generated content, in either API
                            generating = True
                            sock.settimeout(cfg["idle_timeout_seconds"])
                            if watching:
                                gw.limiter.first_token(rid)
                                watching = False
                        if watch and (generating or not streaming):
                            watch.done.set()
                        if model_call and streaming:
                            scan = tail + chunk
                            ended = ended or bool(Gateway.STREAM_END.search(scan))
                            if error is None and Gateway.STREAM_ERROR.search(scan):
                                m = Gateway.ERROR_MESSAGE.search(scan)
                                error = (m.group(1) or m.group(2)).decode(errors="replace") if m \
                                    else "error event in the stream"
                            tail = scan[-512:]
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except OSError:  # the harness hung up (cancelled or killed): not the server's fault
                            client_gone = True
                            break
                    if watch and watch.lost:
                        raise ConnectionError("server idle before the first token")
                    if model_call and not guard:
                        if status == 429 or status >= 500:
                            error = error or f"HTTP {status}"
                        elif streaming and not ended and not client_gone and status < 400:
                            error = error or "the stream ended before the reply was complete"
                        gw.record(error)
                        if error:
                            status = 503  # the server ran out of something (memory, slots): lower the limit
                except (OSError, http.client.HTTPException) as e:
                    if watch and watch.lost:
                        e = "server idle before the first token"
                    if isinstance(e, TimeoutError):
                        wait = cfg["idle_timeout_seconds" if generating else "first_token_timeout_seconds"]
                        e = f"no data for {wait} s " + ("mid-reply" if generating else "before the first token")
                    if model_call:
                        gw.record(f"model server: {e}")
                        status = 503
                        if watch and watch.lost and not started and can_retry:
                            return True
                    try:  # once the reply has begun, closing the connection cuts the stream; the harness sees that
                        if not started:
                            self.send_error(502, f"model server: {e}")
                    except OSError:
                        pass
                finally:
                    if watch:
                        watch.done.set()
                    with gw.lock:
                        gw.upstream.discard(sock)
                    conn.close()
                    if model_call:
                        gw.limiter.release(rid, status)

            def host_tool(self, name, body):
                session = gw.mcp.get(name)
                if not session or not body:
                    self.send_error(403)
                    return
                try:
                    msg = json.loads(body)
                    tool = msg.get("name")
                    if msg.get("method") == "tools/list":
                        result = {"tools": list(session.tools.values())}
                    elif msg.get("method") == "tools/call" and tool in session.tools:
                        args = msg.get("arguments", {})
                        if not isinstance(args, dict):
                            raise ValueError("invalid arguments")
                        call = {"server": name, "tool": tool, "ok": False}
                        gw.mcp_calls.append(call)
                        result = session.request("tools/call", {"name": tool, "arguments": args})
                        call["ok"] = not result.get("isError")
                    else:
                        self.send_error(403)
                        return
                except (OSError, ValueError, TypeError, AttributeError):
                    self.send_error(502, "MCP request failed")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

            def do_POST(self):
                self.relay("POST")

            def do_GET(self):
                self.relay("GET")

            def do_CONNECT(self):
                self.relay(self.command)

            do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_CONNECT

        self.handler = Handler
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.proxy = Proxy(allow_hosts, self.port) if allow_hosts else None
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def acquire(self, rid, client):
        def queued(start):
            with self.lock:
                self.waiting[rid] = start
                self.save_state()

        try:
            return self.limiter.acquire(rid, lambda: self.closing.is_set() or peer_closed(client), queued)
        finally:
            with self.lock:
                if self.waiting.pop(rid, None) is not None:
                    self.save_state()

    def save_state(self):
        """Publish a consistent progress snapshot while holding the gateway lock."""
        if self.state:
            try:
                tmp = self.state.with_suffix(".tmp")
                tmp.write_text(json.dumps({"last_failure": self.last_failure, "failures": self.failures,
                                           "waiting_since": min(self.waiting.values(), default=None)}))
                tmp.replace(self.state)
            except OSError:
                pass

    def record(self, error, kind=None):
        with self.lock:
            if not error and not self.last_failure:
                return
            self.last_failure = {"at": time.strftime("%H:%M:%S"), "error": error} if error else None
            if error:
                if kind:
                    self.last_failure["kind"] = kind
                self.failures = (self.failures + [self.last_failure])[-20:]
            self.save_state()

    def reachable(self):
        """Whether the server answers its model list within the readiness timeout."""
        try:
            http_json(self.ep, "/v1/models", self.cfg["ready_timeout_seconds"])
            return True
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return False

    def listen_unix(self, path):
        """Also serve on a Unix socket (for a sandbox without network); returns its path."""
        if self.unix is None:
            import socketserver
            path = Path(path)
            path.unlink(missing_ok=True)

            class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
                daemon_threads = True

            class Handler(self.handler):
                def address_string(self):
                    return "unix"

            self.unix = Server(str(path), Handler)
            threading.Thread(target=self.unix.serve_forever, daemon=True).start()
        return self.unix.server_address

    def close(self):
        """Stop serving and cut any request still open to the model server: the job is over, so its reply has
        no reader, and servers that stop generating when the client disconnects (oMLX does) free the slot."""
        self.closing.set()
        for session in self.mcp.values():
            session.close()
        with self.lock:
            open_now = list(self.upstream)
        for sock in open_now:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for server in (self.server, self.unix):
            if server:
                server.shutdown()
                server.server_close()


def server_max(info):
    """The server's own limit on parallel requests, when its admin API reports one (server_admin)."""
    return (info or {}).get("server_admin", {}).get("max_requests") or None


def peer_closed(sock):
    """True if the peer closed this socket (readable with nothing to read)."""
    try:
        if not select.select([sock], [], [], 0)[0]:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def limiter(cfg, ep, known=None):
    ceiling = min(cfg["max_concurrent"], known) if known else cfg["max_concurrent"]
    return Limiter(STATE, ep["name"], ceiling, cfg["max_requests"], cfg["capacity_probe_seconds"], known=known)


def apply_sampling(body, ep):
    """Set the endpoint's configured sampling values; anything not configured is left as the client sent it."""
    if not ep.get("sampling"):
        return body
    try:
        data = json.loads(body)
    except ValueError:
        return body
    if not isinstance(data, dict):
        return body
    data.update(ep["sampling"])
    return json.dumps(data).encode()


# ---------------------------------------------------------------- results

def run_checks(job, cwd_in_src, checks, cfg, env, root, network=True, gateway=None):
    results = []
    for i, check in enumerate(checks):
        log = job / f"check-{i}.log"
        with log.open("w") as out:
            shell = ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"] if os.name == "nt" else ["bash", "-c"]
            argv = sandbox_argv(job, cwd_in_src, cfg, root, network=network, gateway=gateway) + shell + [check]
            t0 = time.time()
            code, timed_out, _ = run_limited(argv, env, cwd_in_src, cfg["check_timeout_seconds"], out, subprocess.STDOUT)
        tail = log.read_text(errors="replace")[-1500:]
        results.append({"command": check, "exit": code, "timed_out": timed_out,
                        "seconds": round(time.time() - t0, 1), "log": str(log), "tail": tail if code else ""})
    return results


def collect_changes(job, src, writes_abs):
    ident = ["-c", "user.name=subcontract", "-c", "user.email=worker@localhost"]
    git("add", "-A", cwd=src)
    patch = git("diff", "--cached", "--binary", "HEAD", cwd=src, binary=True)
    (job / "changes.patch").write_bytes(patch)
    # Report both sides of a rename for scope checking, even when the patch stores it as one operation.
    names = git("diff", "--cached", "--no-renames", "--name-status", "-z", "HEAD", cwd=src).split("\0")
    changed = [{"status": status, "path": path} for status, path in zip(names[::2], names[1::2])]
    git(*ident, "reset", "-q", cwd=src)
    allowed = [Path(w).resolve() for w in writes_abs]
    violations = []
    for change in changed:
        path = (src / change["path"]).resolve()
        if not any(path.is_relative_to(w) for w in allowed):
            violations.append(change["path"])
    return changed, violations, len(patch)


def job_dir(jid):
    job = STATE / "jobs" / jid
    if not job.is_dir():
        matches = sorted((STATE / "jobs").glob(f"*{jid}*"))
        if len(matches) != 1:
            raise Problem(f"job '{jid}' not found" if not matches else f"job '{jid}' is ambiguous")
        job = matches[0]
    return job


def apply_patch(job, force=False):
    meta = json.loads((job / "job.json").read_text())
    result = json.loads((job / "result.json").read_text())
    if result["scope_violations"] and not force:
        raise Problem(f"patch touches paths outside --write: {result['scope_violations']}; pass --force to apply anyway")
    patch = job / "changes.patch"
    if not patch.stat().st_size:
        raise Problem("the job produced no changes")
    root = meta["root"]
    base = ["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn"]
    r = subprocess.run(base + ["--check", str(patch)], cwd=root, capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise Problem("patch no longer applies cleanly:\n" + r.stderr.strip())
    subprocess.run(base + [str(patch)], cwd=root, check=True)
    return {"applied": job.name, "root": root, "files": [c["path"] for c in result["changed"]]}
