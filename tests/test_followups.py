"""Server failures mid-reply, follow-up messages to the worker, and reading the worker's status."""
import datetime
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from subcontract import core, harness as H  # noqa: E402

_STATE = tempfile.TemporaryDirectory()
core.STATE = Path(_STATE.name)


def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


TEXT = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Let me design this file"}}
STOP = {"type": "message_stop"}
STREAMS = {
    "complete": sse(TEXT, STOP),
    "cut": sse(TEXT),  # the server died mid-reply: no message_stop
    "omlx_abort": sse({"type": "content_block_delta", "delta": {"type": "text_delta", "text":
                       "\n\n[Error: Request aborted: process memory limit exceeded (usage 38.3 GB)]"}}, STOP),
    "error_event": sse({"type": "error", "error": {"type": "api_error", "message": "out of memory"}}, STOP),
}


class Upstream(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["content-length"]))
        case = json.loads(self.headers["x-case"])
        if case in ("bad_request", "memory_guard", "recover"):
            self.server.requests.append(case)
            if case == "recover" and self.server.requests.count(case) == 2:
                case = "complete"
            else:
                self.send_response(400)
                self.end_headers()
                message = ("oMLX prefill memory guard rejected this prompt: Prefill would require ~31.75 GB "
                           "peak (current 23.10 GB + KV+SDPA 8.65 GB) but the prefill limit is 31.55 GB")
                self.wfile.write(json.dumps({"detail": "bad model" if case == "bad_request" else message}).encode())
                return
        if case == "silent_before_first_token":
            time.sleep(3)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        if case == "silent_mid_reply":  # a crashed or hung server: the connection stays open, nothing arrives
            self.wfile.write(sse(TEXT))
            self.wfile.flush()
            time.sleep(3)
        elif case != "silent_before_first_token":
            self.wfile.write(STREAMS[case])

    def do_GET(self):  # the model list the gateway checks after a failure
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"data": [{"id": "m"}]}')

    def log_message(self, *a):
        pass


class GatewayNoticesFailedReplies(unittest.TestCase):
    @patch.object(core, "SERVER_RETRY_WAIT", 0)
    def test_memory_guard_retries_only_the_rejected_request(self):
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        up.requests = []
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)
        cfg = core.validate({"server_retries": 1, "endpoints": {"guard": {
            "base_url": f"http://127.0.0.1:{up.server_port}", "api_key": "k", "model": "m"}}})
        gw = core.Gateway(cfg, core.endpoint(cfg))
        self.addCleanup(gw.close)

        def send(case):
            req = urllib.request.Request(gw.url + "/v1/messages", data=b'{"model":"m","stream":true}',
                                         headers={"x-api-key": gw.token, "x-case": json.dumps(case)})
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.read()

        with self.assertRaises(urllib.error.HTTPError) as error:
            send("bad_request")
        self.assertIn(b"bad model", error.exception.read())
        self.assertEqual(gw.failures, [])
        self.assertIn(b"message_stop", send("recover"))
        self.assertIsNone(gw.last_failure)
        with self.assertRaises(urllib.error.HTTPError) as error:
            send("memory_guard")
        self.assertEqual(error.exception.code, 400)
        self.assertIn(b"memory guard", error.exception.read())
        self.assertEqual(up.requests, ["bad_request", "recover", "recover", "memory_guard", "memory_guard"])
        self.assertEqual(gw.last_failure["kind"], "memory_guard")
        self.assertIn("31.75 GB", gw.last_failure["error"])
        self.assertIn("31.55 GB", gw.last_failure["error"])
        self.assertEqual(gw.limiter.snapshot()["requests_in_flight"], 0)

    def test_cases(self):
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        cfg = core.validate({"endpoints": {"t": {"base_url": "u", "api_key": "k", "model": "m"}}})
        ep = dict(cfg["endpoints"]["t"], name="followup-test", base_url=f"http://127.0.0.1:{up.server_port}",
                  api_key="REAL")
        gw = core.Gateway(cfg, ep)
        seen = {}
        try:
            for case in ("complete", "cut", "omlx_abort", "complete", "error_event"):
                req = urllib.request.Request(gw.url + "/v1/messages", data=b'{"model":"m","stream":true}',
                                             headers={"x-api-key": gw.token, "x-case": json.dumps(case)})
                urllib.request.urlopen(req).read()
                seen[case] = gw.last_failure and gw.last_failure["error"]
        finally:
            gw.close()
            up.shutdown()
            up.server_close()
        self.assertIsNone(seen["complete"])  # a later success clears the failure
        self.assertIn("before the reply was complete", seen["cut"])
        self.assertIn("process memory limit exceeded", seen["omlx_abort"])
        self.assertEqual(seen["error_event"], "out of memory")
        self.assertEqual(len(gw.failures), 3)


class GatewayNoticesSilentServer(unittest.TestCase):
    """A server that stops sending without closing the connection fails the reply after the idle or
    first-token timeout instead of holding it for the job's whole time limit."""

    def test_idle_server_reconnects_but_slow_active_request_is_not_replayed(self):
        class Delayed(Upstream):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(self.server.activity).encode())

            def do_POST(self):
                self.server.calls += 1
                if self.server.calls == 1:
                    time.sleep(0.45)
                    if self.server.activity == idle:
                        return
                super().do_POST()

        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Delayed)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)
        cfg = core.validate({"endpoints": {"slow": {"base_url": f"http://127.0.0.1:{up.server_port}",
                                                     "api_key": "k", "model": "m", "server": "omlx"}}})
        gw = core.Gateway(cfg, core.endpoint(cfg))
        self.addCleanup(gw.close)
        req = urllib.request.Request(gw.url + "/v1/messages", data=b'{"stream":true}',
                                     headers={"x-api-key": gw.token, "x-case": '"complete"'})
        idle = {"active_requests": 0, "waiting_requests": 0, "models_loading": 0}
        with patch.object(core, "ACTIVITY_INTERVAL", 0.05), patch.object(core, "SERVER_RETRY_WAIT", 0):
            for activity in (dict(idle, active_requests=1), dict(idle, waiting_requests=1),
                             dict(idle, models_loading=1), {}, idle):
                up.activity, up.calls = activity, 0
                with urllib.request.urlopen(req, timeout=3) as reply:
                    self.assertIn(b"message_stop", reply.read())
                self.assertEqual(up.calls, 2 if activity == idle else 1)
        self.assertEqual(len(gw.failures), 1)
        self.assertIn("idle", gw.failures[0]["error"])
        self.assertIsNone(gw.last_failure)

    def test_silence_then_unreachable(self):
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        cfg = core.validate({"endpoints": {"t": {"base_url": "u", "api_key": "k", "model": "m"}}})
        cfg.update(idle_timeout_seconds=1, first_token_timeout_seconds=1, ready_timeout_seconds=1)
        ep = dict(cfg["endpoints"]["t"], name="silence-test", base_url=f"http://127.0.0.1:{up.server_port}",
                  api_key="REAL")
        gw = core.Gateway(cfg, ep)
        with tempfile.TemporaryDirectory() as d:
            gw.state = Path(d) / "gateway.json"

            def call(case):
                req = urllib.request.Request(gw.url + "/v1/messages", data=b'{"model":"m","stream":true}',
                                             headers={"x-api-key": gw.token, "x-case": json.dumps(case)})
                t0 = time.time()
                try:
                    body, code = urllib.request.urlopen(req, timeout=10).read(), 200
                except urllib.error.HTTPError as e:
                    body, code = b"", e.code
                return body, code, time.time() - t0, gw.last_failure and gw.last_failure["error"]

            try:
                body, code, took, err = call("silent_mid_reply")
                self.assertLess(took, 2.5)
                self.assertIn(b"text_delta", body)  # what arrived was passed on, then the stream was cut
                self.assertNotIn(b"message_stop", body)
                self.assertIn("mid-reply", err)
                _, code, took, err = call("silent_before_first_token")
                self.assertEqual(code, 502)
                self.assertLess(took, 2.5)
                self.assertIn("before the first token", err)
                _, code, _, err = call("complete")  # the server answers its model list: the request goes through
                self.assertEqual((code, err), (200, None))
                _, _, _, err = call("cut")
                self.assertTrue(err)
                up.shutdown()
                up.server_close()
                _, code, took, err = call("complete")  # server gone: fails at once
                self.assertEqual(code, 503)
                self.assertLess(took, 2)
                self.assertIn("unreachable", err)
                state = json.loads(gw.state.read_text())
                self.assertIn("unreachable", state["last_failure"]["error"])
                self.assertEqual(len(state["failures"]), 4)
            finally:
                gw.close()


class Followups(unittest.TestCase):
    cfg = core.validate({"endpoints": {"t": {"base_url": "u", "api_key": "k", "model": "m"}}})

    def nxt(self, text="thinking aloud", failed=False, done=(), timed_out=False, code=0, left=3000):
        r = core.next_followup(text, failed, list(done), timed_out, code, left, self.cfg)
        return r and r[0]

    def test_order(self):
        self.assertEqual(self.nxt(failed=True), "server_retry")
        self.assertEqual(self.nxt(failed=True, done=["server_retry"] * 2), "continue")  # retries used up
        self.assertEqual(self.nxt(), "continue")
        self.assertEqual(self.nxt(done=["continue"]), "report")
        self.assertEqual(self.nxt(timed_out=True), "report")
        self.assertIsNone(self.nxt(done=["continue", "report"]))
        self.assertIsNone(self.nxt(text="STATUS: completed"))
        self.assertIsNone(self.nxt(code=1))
        self.assertIsNone(self.nxt(done=["continue"], left=10))

    def test_harness_exit_is_resumed_once(self):
        r = lambda done: core.next_followup("", False, done, False, 1, 3000, self.cfg, exited=True)
        self.assertEqual(r([])[0], "harness_retry")
        self.assertIsNone(r(["harness_retry"]))  # a second exit, with its non-zero code, ends the job
        self.assertEqual(core.next_followup("", False, [], True, None, 3000, self.cfg, exited=True)[0], "report")

    def test_zero_exit_cannot_bypass_harness_retry_limit(self):
        for retries in (0, 1):
            cfg = dict(self.cfg, harness_retries=retries)
            done = ["harness_retry"] * retries
            self.assertIsNone(core.next_followup("", False, done, False, 0, 3000, cfg, exited=True))

    def test_server_failure_takes_precedence_over_harness_exit(self):
        retry = core.next_followup("", True, [], False, 1, 3000, self.cfg, exited=True)
        self.assertEqual(retry[0], "server_retry")
        done = ["server_retry"] * self.cfg["server_retries"]
        self.assertIsNone(core.next_followup("", True, done, False, 1, 3000, self.cfg, exited=True))

    def test_messages_say_who_sends_them(self):
        for text in (core.FINISH, core.CONTINUE, core.SERVER_RETRY, core.HARNESS_RETRY):
            self.assertIn("not from the user", text)


class CodexAttempts(unittest.TestCase):
    def test_each_attempt_has_its_own_files_and_usage(self):
        with tempfile.TemporaryDirectory() as d:
            job, cx = Path(d), H.Codex()
            write = lambda n, events: cx.output_path(job, n).write_text("\n".join(json.dumps(e) for e in events))
            write(0, [{"type": "thread.started", "thread_id": "abc"},
                      {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}])
            (job / "last-message-0.txt").write_text("hello")
            write(1, [{"type": "item.completed", "item": {"type": "command_execution", "command": "ls"}},
                      {"type": "turn.completed", "usage": {"input_tokens": 30, "output_tokens": 5}}])
            (job / "last-message-1.txt").write_text("STATUS: completed")
            self.assertIn("last-message-2.txt", " ".join(cx.resume(job, {}, "m", [], None, "abc", "go", 2)))
            first, second = cx.result(job, 0, False), cx.result(job, 1, False)
            self.assertEqual((first["input"], first["text"]), (10, "hello"))
            self.assertEqual((second["session"], second["input"], second["text"]), ("abc", 30, "STATUS: completed"))
            self.assertEqual(cx.steps(job), ["exec: ls"])


class HarnessExitWithoutResult(unittest.TestCase):
    """Claude Code exited mid-turn and its result file is empty (issue #12): the session and this attempt's
    turns and tokens come from the transcript."""

    def test_consecutive_rejections(self):
        with tempfile.TemporaryDirectory() as d:
            job, cc = Path(d), H.ClaudeCode()
            log = job / "home/claude/projects/p/session.jsonl"
            log.parent.mkdir(parents=True)
            events = []
            for i in range(5):
                call = {"type": "tool_use", "name": "Read", "input": {f"k{i}": "private"}, "id": str(i)}
                events.append({"type": "assistant", "timestamp": "2026-12-11T03:35:52Z", "message": {
                    "id": f"turn{i}", "content": [call], "usage": {"input_tokens": 6, "output_tokens": 2}}})
                events.append({"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": str(i),
                     "content": "<tool_use_error>InputValidationError</tool_use_error>"}]}})
            log.write_text("\n".join(map(json.dumps, events)))
            stats = cc.stats(job, core.DEFAULTS)
            self.assertIn("5 consecutive", stats["stop"])
            self.assertEqual(len(stats["rejections"]), 5)
            self.assertEqual(stats["rejections"][-1], {"tool": "Read", "keys": ["k4"],
                                                      "class": "bad_arguments", "turn": "turn4"})
            self.assertNotIn("private", json.dumps(stats))
            result = cc.result(job, 0, False, started_at=0)
            self.assertEqual((result["turns"], result["input"], result["output"]), (5, 30, 10))
            (job / "worker.err").write_text("[claude-code:unrecognized_model] {}")
            self.assertTrue(cc.warnings(job))

    def test_claude_code_salvages_from_transcript(self):
        with tempfile.TemporaryDirectory() as d:
            job, cc = Path(d), H.ClaudeCode()
            log = job / "home/claude/projects/p/3ef05e2d.jsonl"
            log.parent.mkdir(parents=True)
            entry = lambda t, mid, out, block: json.dumps({"type": "assistant", "timestamp": t, "message": {
                "id": mid, "usage": {"input_tokens": 5, "cache_read_input_tokens": 100, "output_tokens": out},
                "content": [{"type": block}]}})
            log.write_text("\n".join([
                entry("2026-12-11T03:00:00.000Z", "old", 50, "text"),    # an earlier attempt
                entry("2026-12-11T03:35:52.152Z", "m1", 7, "thinking"),
                entry("2026-12-11T03:35:52.158Z", "m1", 7, "tool_use"),  # same message, next block
                entry("2026-12-11T03:36:04.488Z", "m2", 9, "tool_use"),
                json.dumps({"type": "api-request", "timestamp": "2026-12-11T03:38:04.598Z"})]))
            out = cc.output_path(job, 0)
            out.write_text("")
            start = datetime.datetime(2026, 12, 11, 3, 30, tzinfo=datetime.timezone.utc).timestamp()
            os.utime(out, (start, start))
            r = cc.result(job, 0, False)
            self.assertEqual((r["session"], r["turns"], r["input"], r["output"], r["exited"]),
                             ("3ef05e2d", 2, 210, 16, True))
            self.assertFalse(cc.result(job, 0, True)["exited"])  # killed at the time limit: not an exit
            for partial in (b'{"session_id":', b'{"result":"\xe2\x80'):
                out.write_bytes(partial)
                os.utime(out, (start + 600, start + 600))  # partial output written after both turns
                self.assertEqual(cc.result(job, 0, False, started_at=start), r)
            out.write_text(json.dumps({"session_id": "s", "result": "STATUS: completed", "num_turns": 3}))
            self.assertFalse(cc.result(job, 0, False)["exited"])

    def test_codex_without_a_final_turn_event(self):
        with tempfile.TemporaryDirectory() as d:
            job, cx = Path(d), H.Codex()
            cx.output_path(job, 0).write_text(json.dumps({"type": "thread.started", "thread_id": "abc"}))
            self.assertTrue(cx.result(job, 0, False)["exited"])
            self.assertFalse(cx.result(job, 0, True)["exited"])


class Summary(unittest.TestCase):
    def test_long_report_is_cut_with_a_pointer_and_kept_in_full(self):
        with tempfile.TemporaryDirectory() as d:
            report = Path(d) / "report.md"
            self.assertEqual(core.summarize("short", 500, report), "short")
            text = "STATUS: completed\n" + "x" * 1000
            s = core.summarize(text, 500, report)
            self.assertTrue(s.startswith(text[:500]))
            self.assertIn(f"truncated at 500 of {len(text)} characters; full report: {report}", s)
            self.assertEqual(report.read_text(), text)


class Status(unittest.TestCase):
    def test_only_real_status_lines(self):
        cases = {
            "x\nSTATUS: **completed**": "completed",
            "## STATUS: partial\nmore": "partial",
            "The report format requires STATUS: completed | partial | blocked | failed.": "unreported",
            "the honest report is STATUS: partial (or failed?)": "unreported",
            "STATUS: completed | partial | blocked | failed": "unreported",
            "STATUS: partial\n...\nSTATUS: completed": "completed",
            "nothing": "unreported",
        }
        for text, want in cases.items():
            self.assertEqual(core.parse_status(text), want, text)


if __name__ == "__main__":
    unittest.main()
