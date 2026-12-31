"""subcontract: hand a bounded job to a sandboxed agent harness running on a model endpoint of your choice.

The worker (Claude Code or Codex CLI) edits a private snapshot inside the OS sandbox (Seatbelt on macOS,
bubblewrap on Linux); the host is read-only to it. The parent reviews the returned patch and applies it with `apply`.
Setup: `subcontract install`. Configuration: ~/.config/subcontract/config.toml."""
import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, core, harness as H, host_mcp, network as network_rules
from .core import Problem, emit


def job_config(args):
    if args.cmd == "run":
        if args.after:
            args.previous, args.previous_meta = core.previous_job(args.after)
            original = args.previous_meta["cwd"]
            if args.cwd and Path(args.cwd).resolve() != Path(original):
                raise Problem("--after requires the original working directory")
            args.cwd = original
        elif args.fresh or args.defect or args.evidence:
            raise Problem("--fresh, --defect and --evidence require --after")
        args.cwd = args.cwd or "."
    cfg = core.load_config(cwd=args.cwd)
    for key, flag in (("endpoint", "endpoint"), ("model", "model"), ("timeout_seconds", "timeout"),
                      ("link", "link"), ("check", "check"), ("kind", "kind")):
        if not hasattr(args, flag):
            continue
        if getattr(args, flag) is not None:
            cfg["sources"][key] = "--" + flag
        elif key != "endpoint":
            setattr(args, flag, cfg.get(key, [] if key in ("link", "check") else None))
    return cfg


def cmd_ready(cfg, args):
    sandbox = core.sandbox_tool()
    ep, out = core.select_endpoint(cfg, args.endpoint, args.model, lambda ep: H.select(cfg, ep, args.harness))
    h, why = H.select(cfg, ep, args.harness)
    out.update(harness=h.name, harness_reason=why, harness_version=h.version(), sandbox=sandbox,
               config_sources=cfg.get("sources", {}))
    if out.get("model_fits") is False:
        emit(dict(out, ready=False, free_slots=0))
        return 2
    core.take_slot(cfg).close()
    used = max(out["endpoint_jobs"], out["requests_in_flight"] + out["requests_waiting"])
    available = out["request_limit"] - used
    out["free_slots"] = max(0, min(cfg["max_concurrent"] - core.busy_slots(cfg), available))
    out["ready"] = True
    emit(out)


def cmd_check(cfg, args):
    names = [args.harness] if args.harness and args.harness != "auto" else list(H.HARNESSES)
    emit([H.HARNESSES[n].verify(cfg, force=True) for n in names])


def cmd_run(cfg, args):
    if os.environ.get(core.ACTIVE_ENV) == "1":
        raise Problem("refusing to start a worker from inside a worker")
    task = args.task or sys.stdin.read()
    if not task.strip():
        raise Problem("empty task: pass it on stdin or with --task")
    try:
        allowed = host_mcp.select(cfg.get("mcp", {}), args.mcp)
        for item in args.allow_host:
            network_rules.rule(item)
    except ValueError as e:
        raise Problem(str(e)) from e
    timeout = args.timeout or cfg["timeout_seconds"]
    if not core.RANGES["timeout_seconds"][0] <= timeout <= core.RANGES["timeout_seconds"][1]:
        raise Problem("--timeout must be within 60..14400 seconds")
    cwd = Path(args.cwd).resolve()
    if not cwd.is_dir():
        raise Problem(f"cwd {cwd} is not a directory")
    kind = args.kind or ("change" if args.write else "inspect")
    if kind in core.WRITING_KINDS and not args.write:
        raise Problem(f"--kind {kind} needs at least one --write path")
    if kind not in core.WRITING_KINDS and args.write:
        raise Problem(f"--kind {kind} is read-only; drop --write or use change/tests")
    with contextlib.nullcontext() if args.dry_run else core.take_slot(cfg) as slot:
        return run_job(cfg, args, task, allowed, cwd, kind, timeout, slot)


def handoff(args, job=None):
    if not args.after:
        return ""
    lines = ["", "", "## Previous attempt", f"Job {args.previous.name}"]
    if args.fresh:
        lines.append("The previous attempt was discarded. Start from the original baseline.")
    elif (args.previous / "changes.patch").is_file() and (args.previous / "changes.patch").stat().st_size:
        diff = job / "previous.patch" if job else args.previous / "changes.patch"
        lines.append(f"The previous attempt is applied. Review its diff in {diff}.")
    else:
        lines.append("The previous attempt produced no patch.")
    try:
        if args.defect:
            defect = Path(args.defect).read_text()
            if job:
                (job / "defect.txt").write_text(defect)
            lines.extend(["Defect reported by the parent:", defect])
        for i, path in enumerate(args.evidence):
            source = Path(path)
            if not source.is_file():
                raise Problem(f"--evidence needs a file: {source}")
            dest = Path("evidence") / f"{i}-{source.name}"
            if job:
                dest = job / dest
                dest.parent.mkdir(exist_ok=True)
                shutil.copyfile(source, dest)
            lines.append(f"Evidence: {dest}")
    except (OSError, UnicodeError) as exc:
        raise Problem(f"cannot prepare handoff: {exc}") from exc
    return "\n".join(lines)


def run_job(cfg, args, task, allowed, cwd, kind, timeout, slot):
    words = len(task.split())
    limit = cfg["brief_warn_words"]
    advisory = []
    if limit and words > limit:
        advisory.append(f"long_brief: {words} words exceeds brief_warn_words ({limit})")
    network = args.network or (cfg["network"] and not args.allow_host)

    def compatible(ep):
        h, why = H.select(cfg, ep, args.harness)
        if args.web and not ep["web"] and not (h.web_tools and network):
            raise Problem(f"endpoint {ep['name']} needs web = true or a web-capable harness with --network")
        return h, why

    if args.dry_run:
        ep = core.endpoint(cfg, args.endpoint)
    else:
        ep, info = core.select_endpoint(cfg, args.endpoint, args.model, compatible, preload=True)
        slot.write(ep["name"] + "\n" + (args.model or ep["model"]))
        slot.flush()
    h, why = compatible(ep)
    bridge = args.web and ep["web"]
    native = list(h.web_tools) if args.web and not bridge else []
    web_names = ["web_search", "web_fetch"] if bridge else native
    model = args.model or ep["model"]
    system = core.compose_system(h, kind, cwd, cfg, web_names, network)
    if args.allow_host:
        system += "\nUse the HTTP(S) proxy for these additional destinations: " + ", ".join(args.allow_host) + ".\n"
    if allowed:
        system += "\nHost MCP tools available for this task: " + ", ".join(args.mcp) + ".\n"
    if args.dry_run:
        user = core.build_prompt(task + handoff(args), args.write, args.check, Path("."))
        print(f"[harness {h.name} ({why}), endpoint {ep['name']}, model {model}]")
        print(system + "\n----- user prompt -----\n" + user)
        print(json.dumps({"brief_words": words, "warnings": advisory}), file=sys.stderr)
        print(f"----- {len(system)} + {len(user)} chars (~{(len(system) + len(user)) // 4} tokens) -----", file=sys.stderr)
        return 0
    h.verify(cfg)
    server = info.get("server_admin") or {}
    if server and "error" not in server:
        if not server["force_sampling"]:  # the model's sampling on the server fills what the endpoint leaves unset
            ep = dict(ep, sampling={**server["model_sampling"], **ep["sampling"]})
    load_seconds = info.get("model_load_seconds")
    gateway = core.Gateway(cfg, ep, core.server_max(info), args.allow_host)
    jid = time.strftime("%Y%m%d-%H%M%S") + "-" + re.sub(r"[^A-Za-z0-9_.-]+", "-", args.id or "job")[:40]
    job = core.STATE / "jobs" / jid
    label = jid
    suffix = 1
    while True:
        try:
            job.mkdir(parents=True)
            break
        except FileExistsError:
            suffix += 1
            jid = f"{label}-{suffix}"
            job = core.STATE / "jobs" / jid
    gateway.state = job / "gateway.json"
    meta = {"id": jid, "cwd": str(cwd), "harness": h.name, "harness_reason": why, "endpoint": ep["name"],
            "model": model, "skipped": info["skipped"], "config_sources": cfg.get("sources", {}),
            "kind": kind, "write": args.write, "checks": args.check, "links": args.link,
            "web": web_names, "mcp": args.mcp, "network": network, "allow_hosts": args.allow_host,
            "effort": cfg["effort"], "timeout": timeout,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "server": ep["base_url"]}
    lineage = {"follows": args.previous.name if args.after else None,
               "step": "fresh" if args.fresh else "fix" if args.after else "first",
               "defect": str(job / "defect.txt") if args.defect else None}
    meta.update(lineage)
    try:
        (job / "task.txt").write_text(task)
        task += handoff(args, job)
        with (core.STATE / "snapshot.lock").open("w") as lk:  # git stash create races on one repo
            fcntl.flock(lk, fcntl.LOCK_EX)
            if args.after:
                top, src = core.follow_snapshot(job, args.previous, args.previous_meta, args.fresh, args.link)
            else:
                top, src = core.snapshot(job, cwd, args.link, cfg)
        inherited = (job / "previous.patch").read_bytes() if (job / "previous.patch").exists() else None
        meta["baseline"] = core.git("rev-parse", "HEAD", cwd=src).strip()
        rel = cwd.relative_to(top)
        cwd_in_src = src / rel
        if not cwd_in_src.is_dir() or not cwd_in_src.resolve().is_relative_to(src.resolve()):
            raise Problem("working directory missing or outside the snapshot")
        meta.update(root=str(top), snapshot=str(src), worker_cwd=str(cwd_in_src))
        (job / "job.json").write_text(json.dumps(meta, indent=2))
        writes_abs = [(cwd_in_src / w).resolve() for w in args.write]
        for w in writes_abs:
            if src.resolve() not in [w, *w.parents]:
                raise Problem(f"--write {w} is outside the repository")
        context = min(info.get("context_tokens") or cfg["context_tokens"], cfg["context_tokens"])
        if server.get("model_context_window"):
            context = min(context, server["model_context_window"])
        env = core.base_env(job, h.env(job, cfg, model, context, gateway))
        if gateway.proxy:
            env.update(gateway.proxy.environment())
        system_file = job / "system-prompt.txt"
        system_file.write_text(system)
        if hasattr(h, "prepare"):
            h.prepare(job, cfg, model, context, gateway, cwd_in_src, system)
        bridges = {}
        for name in (["web"] if bridge else []) + list(allowed):
            options = ["-I", str(core.PKG / "web_mcp_bridge.py"), "--base-url", gateway.url,
                       "--token-env", "SUBCONTRACT_WEB_TOKEN", "--timeout", "130"]
            if name in allowed:
                try:
                    gateway.mcp[name] = host_mcp.Session(cfg["mcp"][name], allowed[name])
                except (OSError, ValueError, KeyError, TypeError) as e:
                    raise Problem(f"cannot start MCP server {name}: {e}") from e
                options += ["--host-mcp", name]
            bridges[name] = {"command": sys.executable, "args": options, "env": {"SUBCONTRACT_WEB_TOKEN": gateway.token}}
        if bridges:
            h.add_mcp(job, bridges)
        sandbox = core.sandbox_argv(job, cwd_in_src, cfg, top, h.binary, network, gateway)
        exe = core.harness_command(cfg, h.binary)
        boxed = lambda cmd: sandbox + ([exe] + cmd[1:] if cmd[0] == h.binary else cmd)  # noqa: E731
        t0 = time.time()
        results, followups = [], []

        def attempt(n, cmd, limit):
            with h.output_path(job, n).open("w") as out, (job / "worker.err").open("a" if n else "w") as err:
                started_at = time.time()
                code, timed_out, stopped = core.run_limited(
                    boxed(cmd), env, cwd_in_src, limit, out, err,
                    watch=lambda: h.stats(job, cfg)["stop"], extra=lambda: gateway.limiter.waited)
            result = h.result(job, n, timed_out, started_at=started_at)
            result["exit_code"] = code
            results.append(result)
            return code, timed_out, stopped

        code, timed_out, stopped = attempt(0, h.launch(job, cfg, model, native, system_file,
                                                       core.build_prompt(task, args.write, args.check, rel)), timeout)
        ever_timed_out = timed_out
        while not stopped and results[-1]["session"]:
            if (gateway.last_failure or {}).get("kind") == "memory_guard":
                break  # the gateway already retried the rejected request
            left = timeout + min(timeout, gateway.limiter.waited) - (time.time() - t0)
            nxt = core.next_followup(results[-1]["text"], bool(gateway.last_failure), followups, timed_out, code,
                                     left, cfg, results[-1]["exited"])
            if not nxt:
                break
            cause, text, limit = nxt
            if cause == "server_retry":
                time.sleep(core.SERVER_RETRY_WAIT)
            n = len(results)
            followups.append(cause)
            code, timed_out, stopped = attempt(n, h.resume(job, cfg, model, native, system_file,
                                                           results[-1]["session"], text, n), limit)
            ever_timed_out = ever_timed_out or timed_out
        # attempts whose harness exited mid-turn without its result (a stopped attempt was killed by us)
        exits = [{"attempt": i, "exit_code": r["exit_code"]} for i, r in enumerate(results)
                 if r["exited"] and not (stopped and i == len(results) - 1)]
        harness_exited = bool(exits) and exits[-1]["attempt"] == len(results) - 1
        wr = dict(results[-1])
        wr["text"] = next((r["text"] for r in reversed(results) if r["text"]), "")
        for k in ("input", "output", "turns"):
            wr[k] = sum(r[k] for r in results)
        seconds = round(time.time() - t0, 1)
        changed, violations, patch_bytes = core.collect_changes(job, src, writes_abs)
        checks = core.run_checks(job, cwd_in_src, args.check, cfg, env, top, network,
                                 gateway if gateway.proxy else None) if args.check else []
        text = wr["text"]
        reported = core.parse_status(text)
        failure = gateway.last_failure or {}
        server_failed = reported == "unreported" and (
            failure or re.search(r"API Error: (5\d\d|Connection)|\[Error: ", text[-2000:]))
        if stopped:
            status = "interface_loop"
        elif server_failed:
            status = failure.get("kind", "server_error")
        elif harness_exited and reported == "unreported":
            status = "harness_exit"
        elif timed_out:
            status = "timed_out" if reported == "unreported" else "timed_out+" + reported
        else:
            status = "error" if (code or wr["is_error"]) and reported == "unreported" else reported
        if stopped:
            stop_cause = "interface_loop"
        elif server_failed:
            stop_cause = status
        elif harness_exited and reported == "unreported":
            stop_cause = "harness_exit"
        elif ever_timed_out:
            stop_cause = "timeout"
        elif reported == "unreported":
            stop_cause = "end_turn_without_report"
        else:
            stop_cause = "report_requested" if "report" in followups else "reported"
        warnings = []
        if status == "memory_guard":
            warnings.append(f"memory_guard: {failure['error']}. Retry alone or lower context_tokens.")
        if kind in core.WRITING_KINDS:
            if not changed:
                warnings.append("no_changes: a change task produced no changes; its checks ran on the unchanged tree")
            elif inherited is not None and (job / "changes.patch").read_bytes() == inherited:
                warnings.append("no_changes: the worker left the inherited patch unchanged")
        blocking_warning = bool(warnings)
        warnings.extend(advisory)
        warnings.extend(h.warnings(job))
        transcript = h.transcript(job)
        stats = {k: v for k, v in h.stats(job).items() if k != "stop"}
        result = {**lineage, "job": jid, "harness": h.name, "endpoint": ep["name"], "kind": kind, "status": status,
                  "model": model, "skipped": info["skipped"], "seconds": seconds,
                  "config_sources": meta["config_sources"],
                  "capacity_wait_seconds": round(gateway.limiter.waited, 1), "turns": wr["turns"], "stop_cause": stop_cause,
                  "followups": followups, "report_requested": "report" in followups,
                  "server_failures": gateway.failures,
                  "mcp_calls": gateway.mcp_calls,
                  "exit_code": results[-1]["exit_code"], "harness_exits": exits,
                  "transcript": str(transcript) if transcript else None,
                  "stopped": stopped, "tool_stats": stats, "tokens": {"input": wr["input"], "output": wr["output"]},
                  "network": network, "allow_hosts": args.allow_host,
                  "web": (gateway.web + h.web_requests(job)) if args.web else None,
                  "sampling": ep["sampling"] or None, "model_load_seconds": load_seconds,
                  "co_author": core.co_author(cfg, ep, model) if changed else None,
                  "changed": changed, "scope_violations": violations,
                  "checks": checks, "checks_passed": all(c["exit"] == 0 for c in checks) if checks else None,
                  "patch": str(job / "changes.patch"), "patch_bytes": patch_bytes,
                  "brief_words": words, "warnings": warnings, "report": str(job / "report.md"),
                  "summary": core.summarize(text, cfg["summary_max_chars"], job / "report.md")}
        if not text and code:
            result["error_tail"] = (job / "worker.err").read_text(errors="replace")[-1500:]
        (job / "result.json").write_text(json.dumps(result, indent=2))
        emit(result)
        return 0 if status == "completed" and not violations and not blocking_warning \
            and result["checks_passed"] is not False else 1
    finally:
        gateway.close()


def job_harness(job):
    return H.HARNESSES[json.loads((job / "job.json").read_text()).get("harness", "claude-code")]


def cmd_show(cfg, args):
    job = core.job_dir(args.job)
    if args.diff:
        sys.stdout.write((job / "changes.patch").read_text())
    else:
        emit(json.loads((job / "result.json").read_text()) if (job / "result.json").exists()
             else {"job": job.name, "status": "running or interrupted", **json.loads((job / "job.json").read_text())})


def cmd_progress(cfg, args):
    """Recent steps from a job's transcript (works while it runs)."""
    job = core.job_dir(args.job)
    h = job_harness(job)
    log = h.transcript(job)
    steps = h.steps(job) if log else []
    out = {"job": job.name, "harness": h.name, "finished": (job / "result.json").exists(), "steps": len(steps),
           "last_activity_seconds_ago": round(time.time() - log.stat().st_mtime) if log else None,
           "recent": steps[-args.last:], "request_wait_seconds": None}
    try:  # written by the job's gateway when a model reply fails; last_failure is None once one succeeds
        gw = json.loads((job / "gateway.json").read_text())
        out.update(server_failures=gw["failures"][-5:], server_failing=gw["last_failure"])
        if not out["finished"] and gw.get("waiting_since") is not None:
            out["request_wait_seconds"] = round(max(0, time.time() - gw["waiting_since"]), 1)
    except (OSError, ValueError, KeyError):
        pass
    emit(out)


def cmd_apply(cfg, args):
    emit(core.apply_patch(core.job_dir(args.job), args.force))


def cmd_list(cfg, args):
    rows = []
    jobs = core.STATE / "jobs"
    for job in sorted(jobs.glob("*")) if jobs.exists() else []:
        r = json.loads((job / "result.json").read_text()) if (job / "result.json").exists() else {}
        if not r and (job / "job.json").exists():
            r = json.loads((job / "job.json").read_text())
        rows.append({"job": job.name, "harness": r.get("harness"), "status": r.get("status", "running or interrupted"),
                     "model": r.get("model"), "step": r.get("step", "first"), "follows": r.get("follows"),
                     "patch_bytes": r.get("patch_bytes"), "seconds": r.get("seconds"), "changed": len(r.get("changed", []))})
    emit(rows)


def cmd_clean(cfg, args):
    jobs = sorted((core.STATE / "jobs").glob("*")) if args.all else [core.job_dir(args.job)]
    for job in jobs:
        shutil.rmtree(job)
    emit({"removed": [j.name for j in jobs]})


def parser():
    ap = argparse.ArgumentParser(prog="subcontract", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"subcontract {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    harness_help = "worker harness: auto (match the parent agent), claude-code or codex"
    p = sub.add_parser("ready", help="check endpoint, model, harness and a free slot; loads nothing")
    p.add_argument("--cwd", default=".", help="directory for project settings")
    p.add_argument("--model")
    p.add_argument("--endpoint")
    p.add_argument("--harness", choices=core.HARNESS_CHOICES, help=harness_help)
    p = sub.add_parser("run", help="run one task (stdin) in a sandboxed snapshot; prints result JSON")
    p.add_argument("--cwd", help="working directory (default: original job with --after, otherwise current)")
    p.add_argument("--after", metavar="JOB", help="start with a finished job's baseline and patch")
    p.add_argument("--fresh", action="store_true", help="discard the previous patch with --after")
    p.add_argument("--defect", metavar="FILE", help="read the parent's defect statement for --after")
    p.add_argument("--evidence", action="append", default=[], metavar="FILE",
                   help="copy an evidence file into the follow-up job, outside the patch (repeatable)")
    p.add_argument("--write", action="append", default=[], metavar="PATH",
                   help="path (relative to --cwd) the worker may change; repeat; none = read-only")
    p.add_argument("--check", action="append", metavar="CMD",
                   help="shell command run in the sandbox after the worker; repeat")
    p.add_argument("--link", action="append", metavar="PATH",
                   help="ignored repo path (relative to repo root) to expose read-only, e.g. .cache")
    p.add_argument("--timeout", type=int, help="seconds for the worker (default from config)")
    p.add_argument("--model")
    p.add_argument("--endpoint")
    p.add_argument("--harness", choices=core.HARNESS_CHOICES, help=harness_help)
    p.add_argument("--web", action="store_true",
                   help="give the worker web search and fetch (from the endpoint when it has web = true, else the "
                        "harness's own fetch, which needs --network); queries and URLs are listed in the result")
    access = p.add_mutually_exclusive_group()
    access.add_argument("--allow-host", action="append", default=[], metavar="HOST[:PORT]",
                        help="allow a name, IP or CIDR through the job HTTP(S) proxy; repeat for more")
    access.add_argument("--network", action="store_true",
                   help="let the worker and checks use the network (e.g. LAN services); default from config "
                        "network, normally off: only the model server (and --web tools) are reachable")
    p.add_argument("--id", help="short label for the job id")
    p.add_argument("--mcp", action="append", default=[], metavar="SERVER:TOOL",
                   help="grant one configured host MCP tool to this job; repeat for more")
    p.add_argument("--task", help="task text instead of stdin")
    p.add_argument("--kind", choices=core.KINDS, help="worker prompt module; default: change with --write, else inspect")
    p.add_argument("--dry-run", action="store_true", help="print the composed prompts and their size; run nothing")
    p = sub.add_parser("show", help="print a job's result, or its patch with --diff")
    p.add_argument("job")
    p.add_argument("--diff", action="store_true")
    p = sub.add_parser("progress", help="show a running job's recent steps")
    p.add_argument("job")
    p.add_argument("--last", type=int, default=8)
    p = sub.add_parser("apply", help="apply a job's patch to the original location")
    p.add_argument("job")
    p.add_argument("--force", action="store_true", help="apply despite scope violations")
    sub.add_parser("list", help="list jobs")
    p = sub.add_parser("install", help="set up the skill for Claude Code and Codex and a starter config; rerun after upgrading")
    p.add_argument("--dry-run", action="store_true", help="show what it would do")
    p = sub.add_parser("uninstall", help="remove the skill links; keeps config and jobs")
    p.add_argument("--dry-run", action="store_true", help="show what it would do")
    p = sub.add_parser("check-harness", help="verify the harness CLIs (and Claude Code's declared tools)")
    p.add_argument("--harness", choices=core.HARNESS_CHOICES)
    p = sub.add_parser("clean", help="delete a job's snapshot and records")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("job", nargs="?")
    g.add_argument("--all", action="store_true")
    return ap


def main(argv=None):
    args = parser().parse_args(argv)
    if args.cmd in ("install", "uninstall"):
        from . import install
        return getattr(install, args.cmd)(args.dry_run)
    try:
        cfg = job_config(args) if args.cmd in ("run", "ready") else core.load_config()
        return {"ready": cmd_ready, "run": cmd_run, "show": cmd_show, "progress": cmd_progress, "apply": cmd_apply,
                "list": cmd_list, "clean": cmd_clean, "check-harness": cmd_check}[args.cmd](cfg, args) or 0
    except Problem as e:
        emit({"ready": False, "error": str(e)} if args.cmd == "ready" else {"error": str(e)})
        return 2
