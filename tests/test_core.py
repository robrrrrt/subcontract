import http.server
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import threading
import unittest
from unittest import mock
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from subcontract import cli, core, harness as H  # noqa: E402

_STATE = tempfile.TemporaryDirectory()
core.STATE = Path(_STATE.name)  # gateways create limiter state; keep tests out of the real state folder


def config(**over):
    data = {"endpoints": {"local": {"base_url": "http://h:8000/v1", "api_key": "k", "model": "m",
                                  "apis": ["anthropic", "responses"]}}}
    data.update(over)
    return core.validate(data)


class Config(unittest.TestCase):
    def test_defaults_and_endpoint(self):
        cfg = config()
        self.assertEqual(cfg["endpoint"], "local")
        self.assertEqual(cfg["endpoints"]["local"]["base_url"], "http://h:8000")
        self.assertEqual((cfg["effort"], cfg["endpoints"]["local"]["sampling"]), ("high", {}))

    def test_brief_threshold(self):
        with self.assertRaises(core.Problem):
            config(brief_warn_words=-1)
        for limit, warn in [(0, False), (2, False), (1, True)]:
            with mock.patch.object(core, "load_config", return_value=config(brief_warn_words=limit)), \
                    mock.patch("builtins.print") as output:
                self.assertEqual(cli.main(["run", "--dry-run", "--task", "one  two"]), 0)
                counts = json.loads(output.call_args_list[-2].args[0])
                self.assertEqual(counts["brief_words"], 2)
                self.assertEqual(bool(counts["warnings"]), warn)

    def test_co_author(self):
        cfg = config()
        ep = cfg["endpoints"]["local"]
        self.assertEqual(core.co_author(cfg, ep, ep["model"]),
                         f"Co-Authored-By: {ep['model']} <367519190+subcontract-worker@users.noreply.github.com>")
        cfg["co_author_email"] = "1+worker@users.noreply.github.com"
        self.assertEqual(core.co_author(cfg, ep, "other-model"),
                         "Co-Authored-By: other-model <1+worker@users.noreply.github.com>")
        named = {**ep, "co_author": "Qwen 4 <q@example.org>"}
        self.assertEqual(core.co_author(cfg, named, ep["model"]), "Co-Authored-By: Qwen 4 <q@example.org>")
        self.assertIn("other-model", core.co_author(cfg, named, "other-model"))  # --model overrides the name
        base = {"base_url": "http://h", "api_key": "k", "model": "m"}
        for bad in ({"endpoints": {"e": {**base, "co_author": "Qwen 4"}}},
                    {"co_author_email": "Qwen <q@x.org>", "endpoints": {"e": base}}):
            with self.assertRaises(core.Problem):
                core.validate(bad)

    def test_rejections(self):
        for over, msg in [({"effort": "huge"}, "effort"), ({"temperature": 0.6}, "per endpoint"),
                          ({"endpoints": {"x": {"base_url": "u", "api_key": "k", "model": "m", "top_k": 2.5}}}, "top_k"),
                          ({"harness": "cursor"}, "harness"), ({"timeout_seconds": 5}, "timeout"),
                          ({"endpoints": {}}, "endpoints"), ({"endpoint": "nope"}, "not defined"),
                          ({"endpoints": {"x": {"base_url": "u", "api_key": "k", "model": "m", "apis": ["grpc"]}}}, "apis")]:
            with self.subTest(over=over), self.assertRaisesRegex(core.Problem, msg):
                config(**over)

    def test_api_key_env(self):
        os.environ["SC_TEST_KEY"] = "secret"
        cfg = config(endpoints={"e": {"base_url": "u", "api_key_env": "SC_TEST_KEY", "model": "m"}})
        self.assertEqual(cfg["endpoints"]["e"]["api_key"], "secret")
        self.assertEqual(cfg["endpoints"]["e"]["apis"], ["anthropic"])


class ProjectDefaults(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.cwd = self.root / "sub"
        self.cwd.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.user = Path(tmp.name) / "user.toml"
        self.user.write_text('max_concurrent=4\n[endpoints.local]\nbase_url="http://localhost"\n'
                             'api_key="k"\nmodel="m"\n')
        self.shared = self.root / ".subcontract/config.toml"
        self.shared.parent.mkdir()

    def test_precedence_and_sources(self):
        self.assertEqual(core.load_config(self.user, self.cwd), core.load_config(self.user))
        self.shared.write_text('effort="low"\nmax_concurrent=2\nlink=[".cache"]\ncheck=["make test"]\n')
        local = self.shared.with_name("config.local.toml")
        local.write_text('effort="medium"\nmodel="other"\n')
        args = cli.parser().parse_args(["run", "--cwd", str(self.cwd), "--check", "make fast", "--model", "chosen"])
        with mock.patch.object(core, "CONFIG_PATH", self.user):
            cfg = cli.job_config(args)
        self.assertEqual((cfg["effort"], cfg["max_concurrent"]), ("medium", 2))
        self.assertEqual((args.model, args.check, args.link), ("chosen", ["make fast"], [".cache"]))
        self.assertEqual(cfg["sources"]["effort"], str(local))
        self.assertEqual(cfg["sources"]["link"], str(self.shared))
        self.assertEqual(cfg["sources"]["model"], "--model")

    def test_refuses_wider_trust_and_invalid_defaults(self):
        (self.root / "outside").symlink_to(self.root.parent, target_is_directory=True)
        for data in ('endpoints={}', 'base_url="x"', 'api_key="x"', 'api_key_env="x"', 'writable_paths=[]',
                     'hide_paths=[]', 'network=true', 'harness="codex"', 'other=1', 'endpoint="unknown"',
                     'max_concurrent=5', 'timeout_seconds=0', 'kind="oops"', 'link=["../file"]',
                     'link=["outside/file"]', 'check=["cd ../.."]', 'check=["cat /etc/hosts"]'):
            self.shared.write_text(data)
            with self.subTest(data=data), self.assertRaises(core.Problem):
                core.load_config(self.user, self.cwd)


class EndpointFallback(unittest.TestCase):
    def setUp(self):
        self.endpoints = {name: {"base_url": "http://localhost", "api_key": "k", "model": name}
                          for name in ("one", "two")}

    def test_order_validation(self):
        for bad in ([], ["one", "unknown"], [1], ["one", "one"], ""):
            with self.subTest(bad=bad), self.assertRaises(core.Problem):
                config(endpoint=bad, endpoints=self.endpoints)
        cfg = config(endpoint=["two", "one"], endpoints=self.endpoints)
        self.assertEqual(cfg["endpoint"], "two")
        self.assertEqual(cfg["endpoint_order"], ["two", "one"])

    @mock.patch.object(core, "probe")
    def test_ready_uses_first_available_and_forced_endpoint_bypasses_order(self, probe):
        cfg = config(endpoint=["one", "two"], endpoints=self.endpoints)
        probe.side_effect = [core.Problem("offline"), {"model": "two"}]
        with mock.patch.object(cli, "emit") as emit, mock.patch.object(H.ClaudeCode, "version", return_value="v"):
            cli.cmd_ready(cfg, cli.parser().parse_args(["ready"]))
            out = emit.call_args.args[0]
        self.assertEqual(out["endpoint"], "two")
        self.assertEqual(out["skipped"], [{"endpoint": "one", "reason": "offline"}])
        probe.reset_mock()
        probe.side_effect = core.Problem("offline")
        with self.assertRaisesRegex(core.Problem, "offline"):
            core.select_endpoint(cfg, "one")
        probe.assert_called_once_with(cfg, cfg["endpoints"]["one"], "one")

    @mock.patch.object(core, "probe", return_value={})
    def test_busy_endpoint_skipped_and_model_forwarded(self, probe):
        cfg = config(endpoint=["one", "two"], endpoints=self.endpoints, max_requests=1)
        lim = core.limiter(cfg, core.endpoint(cfg))
        lim.acquire("busy")
        self.addCleanup(lim.release, "busy")
        ep, info = core.select_endpoint(cfg, model="override")
        self.assertEqual(ep["name"], "two")
        self.assertEqual(info["skipped"][0]["reason"], "no-free-slot")
        self.assertEqual([call.args[2] for call in probe.call_args_list], ["override", "override"])

    @mock.patch.object(core, "probe", side_effect=lambda *args: {})
    def test_ready_counts_jobs_between_requests_on_their_own_endpoint(self, probe):
        cfg = config(endpoint=["one", "two"], endpoints=self.endpoints, max_requests=1)
        with core.take_slot(cfg) as slot:
            slot.write("one")
            slot.flush()
            args = cli.parser().parse_args(["ready", "--endpoint", "one"])
            with mock.patch.object(cli, "emit") as emit, mock.patch.object(H.ClaudeCode, "version", return_value="v"):
                cli.cmd_ready(cfg, args)
                self.assertEqual(emit.call_args.args[0]["free_slots"], 0)
            self.assertEqual(core.select_endpoint(cfg)[0]["name"], "two")
        self.assertEqual(core.select_endpoint(cfg)[0]["name"], "one")

    @mock.patch.object(core, "probe")
    def test_cold_model_needs_room_beside_busy_model(self, probe):
        cfg = config(endpoint=["one", "two"], endpoints=self.endpoints)
        cold = {"model": "A", "loaded": ["B"], "queue": 1, "server_admin": {
            "model_loaded": False, "memory_free_gb": -6.2, "model_size_gb": 18.9, "memory_available_gb": 12.7}}
        probe.side_effect = lambda cfg, ep, model: dict(cold) if ep["name"] == "one" else {}
        args = cli.parser().parse_args(["ready", "--endpoint", "one", "--model", "A"])
        with mock.patch.object(cli, "emit") as emit, mock.patch.object(H.ClaudeCode, "version", return_value="v"):
            self.assertEqual(cli.cmd_ready(cfg, args), 2)
            out = emit.call_args.args[0]
            self.assertFalse(out["ready"] or out["model_fits"] or out["free_slots"])
            self.assertIn("18.9 GB", out["error"])
        self.assertEqual(core.select_endpoint(cfg, model="A", preload=True)[0]["name"], "two")
        cold["queue"] = 0
        self.assertEqual(core.select_endpoint(cfg, model="A")[0]["name"], "one")
        with core.take_slot(cfg) as slot:
            slot.write("one\nB")
            slot.flush()
            with self.assertRaisesRegex(core.Problem, "B"):
                core.select_endpoint(cfg, "one", "A", preload=True)
            cold["server_admin"]["model_loaded"] = True
            self.assertEqual(core.select_endpoint(cfg, "one", model="A")[0]["name"], "one")

    @mock.patch.object(core.server_omlx, "preload", side_effect=RuntimeError("HTTP 507: insufficient memory"))
    @mock.patch.object(core, "probe")
    def test_run_skips_failed_preload_before_starting_worker(self, probe, preload):
        self.endpoints["one"].update(server="omlx", server_admin=True)
        cfg = config(endpoint=["one", "two"], endpoints=self.endpoints)
        cold = {"server_admin": {"model_loaded": False, "load_estimate_seconds": 30}}
        probe.side_effect = [cold, {}, cold]
        ep, info = core.select_endpoint(cfg, preload=True)
        self.assertEqual(ep["name"], "two")
        self.assertIn("507", info["skipped"][0]["reason"])
        with self.assertRaisesRegex(core.Problem, "507"):
            core.select_endpoint(cfg, "one", preload=True)
        self.assertEqual(preload.call_count, 2)


class Selection(unittest.TestCase):
    def test_auto_matches_parent(self):
        cfg, ep = config(), config()["endpoints"]["local"]
        self.assertEqual(H.select(cfg, ep, environ={"CLAUDECODE": "1"})[0].name, "claude-code")
        self.assertEqual(H.select(cfg, ep, environ={"CODEX_THREAD_ID": "t"})[0].name, "codex")
        self.assertEqual(H.select(cfg, ep, environ={})[1], "fallback")

    def test_auto_falls_back_to_compatible_api(self):
        cfg = config(endpoints={"o": {"base_url": "u", "api_key": "k", "model": "m", "apis": ["responses"]}})
        h, why = H.select(cfg, cfg["endpoints"]["o"], environ={"CLAUDECODE": "1"})
        self.assertEqual((h.name, why), ("codex", "fallback"))

    def test_explicit_incompatible(self):
        cfg = config(endpoints={"o": {"base_url": "u", "api_key": "k", "model": "m", "apis": ["responses"]}})
        with self.assertRaisesRegex(core.Problem, "anthropic"):
            H.select(cfg, cfg["endpoints"]["o"], "claude-code")


class Prompts(unittest.TestCase):
    def test_rule_inlining_follows_the_harness(self):
        with tempfile.TemporaryDirectory() as d:
            outer = Path(d)
            (outer / "AGENTS.md").write_text("OUTER RULE")
            repo = outer / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / "AGENTS.md").write_text("REPO AGENTS")
            cfg = config()
            claude = core.compose_system(H.HARNESSES["claude-code"], "change", repo, cfg)
            codex = core.compose_system(H.HARNESSES["codex"], "change", repo, cfg)
            self.assertIn("OUTER RULE", claude)
            self.assertIn("OUTER RULE", codex)
            self.assertIn("REPO AGENTS", claude)       # no CLAUDE.md beside it, so Claude Code wouldn't load it
            self.assertNotIn("REPO AGENTS", codex)     # Codex loads AGENTS.md itself
            self.assertIn("network is blocked: only your model server is reachable.", claude)
            cc = H.HARNESSES["claude-code"]
            text = core.compose_system(cc, "inspect", repo, cfg, web=["web_search", "web_fetch"])
            self.assertIn("reachable, plus the web tools.", text)
            self.assertIn("web_search and web_fetch", text)
            self.assertIn("search query", text)
            text = core.compose_system(cc, "inspect", repo, cfg, network=True)
            self.assertIn("local network", text)
            self.assertNotIn("network is blocked", text)
            self.assertIn("apply_patch", codex)

    def test_status(self):
        self.assertEqual(core.parse_status("x\nSTATUS: **completed**"), "completed")
        self.assertEqual(core.parse_status("nothing"), "unreported")


class Upstream(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        Upstream.seen.append((self.path, self.headers.get("x-api-key"), body))
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


class GatewayTests(unittest.TestCase):
    def test_token_swap_and_sampling(self):
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        cfg = config()
        ep = {"name": "t", "base_url": f"http://127.0.0.1:{up.server_port}", "api_key": "REAL",
              "sampling": {"temperature": 0.6, "top_p": 0.95, "top_k": 20}}
        gw = core.Gateway(cfg, ep)
        try:
            for path in ("/v1/messages", "/v1/responses"):
                req = urllib.request.Request(gw.url + path, data=json.dumps({"model": "m", "temperature": 1}).encode(),
                                             headers={"x-api-key": gw.token, "content-type": "application/json"})
                self.assertEqual(json.load(urllib.request.urlopen(req)), {"ok": True})
            bad = urllib.request.Request(gw.url + "/v1/messages", data=b"{}", headers={"x-api-key": "wrong"})
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(bad)
        finally:
            gw.close()
            up.shutdown()
            up.server_close()
        self.assertEqual([s[0] for s in Upstream.seen], ["/v1/messages", "/v1/responses"])
        for _, key, body in Upstream.seen:
            self.assertEqual(key, "REAL")
            self.assertEqual((body["temperature"], body["top_p"], body["top_k"]), (0.6, 0.95, 20))

    def test_sampling_off(self):
        self.assertEqual(core.apply_sampling(b'{"a":1}', config()["endpoints"]["local"]), b'{"a":1}')
        ep = core.validate({"endpoints": {"e": {"base_url": "u", "api_key": "k", "model": "m", "top_k": 20}}})["endpoints"]["e"]
        self.assertEqual(json.loads(core.apply_sampling(b'{"temperature":1}', ep)), {"temperature": 1, "top_k": 20})


class Codex(unittest.TestCase):
    def test_config_and_result(self):
        cfg = config(effort="max")

        class Gw:
            url, token = "http://127.0.0.1:9", "t"
        with tempfile.TemporaryDirectory() as d:
            job = Path(d)
            text = H.Codex().config_toml(job, cfg, "m", 1000, Gw, Path("/x"))
            self.assertIn('model_reasoning_effort = "xhigh"', text)
            self.assertIn('base_url = "http://127.0.0.1:9/v1"', text)
            self.assertIn("model_auto_compact_token_limit = 800", text)
            conf = tomllib.loads(text)  # no subagents, in the form Codex 0.171+ expects (no deprecated flag)
            self.assertEqual(conf["agents"], {"enabled": False})
            self.assertFalse(conf["features"]["multi_agent_v2"])
            self.assertNotIn("multi_agent", conf["features"])
            # both harnesses' idle timers outlast whichever gateway timeout is longer
            for first, idle, want in ((1200, 300, 1260), (60, 300, 360)):
                c = dict(cfg, first_token_timeout_seconds=first, idle_timeout_seconds=idle)
                conf = tomllib.loads(H.Codex().config_toml(job, c, "m", 1000, Gw, Path("/x")))
                self.assertEqual(conf["model_providers"]["subcontract"]["stream_idle_timeout_ms"], want * 1000)
                env = H.ClaudeCode().env(job, c, "m", 1000, Gw)
                self.assertEqual(env["CLAUDE_STREAM_IDLE_TIMEOUT_MS"], str(want * 1000))
                self.assertEqual(env["CLAUDE_STREAM_FIRST_BYTE_TIMEOUT_MS"], str((first + 60) * 1000))
            events = [{"type": "thread.started", "thread_id": "abc"},
                      {"type": "item.completed", "item": {"type": "command_execution", "command": "ls"}},
                      {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}]
            (job / "worker.jsonl").write_text("\n".join(json.dumps(e) for e in events))
            (job / "last-message-0.txt").write_text("STATUS: completed")
            r = H.Codex().result(job, 0, False)
            self.assertEqual((r["session"], r["input"], r["output"], r["text"]), ("abc", 10, 2, "STATUS: completed"))
            self.assertEqual(H.Codex().stats(job)["tool_calls"], 1)
            self.assertEqual(H.Codex().steps(job), ["exec: ls"])


class SnapshotAndApply(unittest.TestCase):
    def test_handoff_reuses_original_dirty_base(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(core, "STATE", Path(d)):
            top = Path(d) / "project"
            top.mkdir()
            core.git("init", "-q", cwd=top)
            file = top / "file"
            file.write_text("base\n")
            core.git("add", ".", cwd=top)
            core.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base", cwd=top)
            file.write_text("dirty\n")
            (top / "extra").write_text("untracked")
            original = core.STATE / "jobs/first"
            original.mkdir(parents=True)
            _, src = core.snapshot(original, top, [], config())
            meta = {"root": str(top), "cwd": str(top), "baseline": core.git("rev-parse", "HEAD", cwd=src).strip()}
            (original / "job.json").write_text(json.dumps(meta))
            (src / "file").write_text("bad\n")
            core.collect_changes(original, src, [src])
            with self.assertRaisesRegex(core.Problem, "finished"):
                core.previous_job("first")
            (original / "result.json").write_text("{}")
            (src / "file").write_text("later check output")
            (top / "extra").write_text("newer")
            for fresh, expected in [(True, "dirty\n"), (False, "bad\n")]:
                job = original.parent / str(fresh)
                job.mkdir()
                _, child = core.follow_snapshot(job, *core.previous_job("first"), fresh, [])
                self.assertEqual((child / "file").read_text(), expected)
                self.assertEqual((child / "extra").read_text(), "untracked")
                self.assertEqual(file.read_text(), "dirty\n")
                self.assertEqual((job / "previous.patch").exists(), not fresh)
            original.rename(original.parent / "moved")
            (child / "file").write_text("correct\n")
            changes, violations, _ = core.collect_changes(job, child, [child])
            (job / "job.json").write_text(json.dumps(meta))
            (job / "result.json").write_text(json.dumps({"scope_violations": violations, "changed": changes}))
            core.apply_patch(job)
            self.assertEqual(file.read_text(), "correct\n")

    def test_handoff_flags_and_prompt(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(core, "STATE", Path(d)):
            path = Path(d)
            for flags in [["--fresh"], ["--defect", "x"], ["--evidence", "y"]]:
                with self.assertRaisesRegex(core.Problem, "require --after"):
                    cli.job_config(cli.parser().parse_args(["run", *flags]))
            prior = path / "jobs/first"
            (prior / "src/.git").mkdir(parents=True)
            (prior / "job.json").write_text(json.dumps({"root": d, "cwd": d}))
            (prior / "result.json").write_text("{}")
            (path / "note").write_text("wrong output")
            (path / "log").write_text("expected 42")
            opts = ["run", "--after", "first", "--fresh", "--defect", str(path / "note"),
                    "--evidence", str(path / "log"), "--dry-run", "--task", "try again"]
            with mock.patch.object(core, "load_config", return_value=config()), mock.patch("builtins.print") as output:
                self.assertEqual(cli.main(opts), 0)
                prompt = output.call_args_list[1].args[0]
                self.assertIn("discarded", prompt)
                self.assertIn("wrong output", prompt)
                self.assertIn("evidence/0-log", prompt)
                self.assertFalse((path / "evidence").exists())

    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as state:
            old = core.STATE
            core.STATE = Path(state)
            try:
                repo = Path(d) / "repo"
                repo.mkdir()
                run = lambda *a: subprocess.run(a, cwd=repo, check=True, capture_output=True)
                run("git", "init", "-q")
                (repo / "a.txt").write_text("one\n")
                run("git", "add", "-A")
                run("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
                (repo / "new.txt").write_text("untracked\n")
                job = core.STATE / "jobs" / "j1"
                job.mkdir(parents=True)
                top, src = core.snapshot(job, repo, [], config())
                self.assertTrue((src / "new.txt").exists())
                (src / "a.txt").write_text("two\n")
                (src / "outside.txt").write_text("x\n")
                changed, violations, _ = core.collect_changes(job, src, [(src / "a.txt").resolve()])
                self.assertEqual(sorted(c["path"] for c in changed), ["a.txt", "outside.txt"])
                self.assertEqual(violations, ["outside.txt"])
                (job / "job.json").write_text(json.dumps({"root": str(top)}))
                (job / "result.json").write_text(json.dumps({"scope_violations": violations, "changed": changed}))
                with self.assertRaisesRegex(core.Problem, "outside"):
                    core.apply_patch(job)
                core.apply_patch(job, force=True)
                self.assertEqual((repo / "a.txt").read_text(), "two\n")
            finally:
                core.STATE = old


class Sandbox(unittest.TestCase):
    def test_hidden_paths(self):
        """The bubblewrap form, on any platform; test_sandbox.Seatbelt covers the macOS profile."""
        with tempfile.TemporaryDirectory() as d:
            secret_dir = Path(d) / "secret"
            secret_dir.mkdir()
            (secret_dir / "key").write_text("x")
            secret_file = Path(d) / "token"
            secret_file.write_text("y")
            real_which = core.shutil.which
            with mock.patch.object(core.sys, "platform", "linux"), \
                    mock.patch.object(core.shutil, "which", lambda n: "/usr/bin/bwrap" if n == "bwrap" else real_which(n)):
                argv = core.sandbox_argv(Path(d) / "job", Path(d), config(hide_paths=[str(secret_dir), str(secret_file)]))
            self.assertIn(["--tmpfs", str(secret_dir)], [argv[i:i + 2] for i in range(len(argv))])
            self.assertIn(["/dev/null", str(secret_file)], [argv[i:i + 2] for i in range(len(argv))])


class JobLookup(unittest.TestCase):
    def test_exact_label_before_substrings(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(core, "STATE", Path(td)):
            jobs = Path(td) / "jobs"
            first = jobs / "20260101-123456-task-fix"
            first.mkdir(parents=True)
            (jobs / (first.name + "2")).mkdir()
            self.assertEqual(core.job_dir("task-fix"), first)
            self.assertEqual(core.job_dir("fix2").name, first.name + "2")
            (jobs / "20260102-123456-task-fix").mkdir()
            with self.assertRaisesRegex(core.Problem, "ambiguous.*20260101.*20260102"):
                core.job_dir("task-fix")
            self.assertEqual(core.job_dir(first.name), first)
            for invalid in ("..", "*", ""):
                with self.assertRaisesRegex(core.Problem, "not found"):
                    core.job_dir(invalid)


if __name__ == "__main__":
    unittest.main()
