import http.client
import http.server
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from subcontract import capacity, cli, core, server_omlx as omlx  # noqa: E402

GB = 1 << 30


class FakeOmlx:
    """Answers the oMLX routes subcontract reads, for the main key only on /admin."""

    def __init__(self, loaded=False, max_requests=4, settings=None):
        self.loads = []
        fake = self
        model = {"id": "m", "loaded": loaded, "pinned": False, "max_context_window": 65536,
                 "resident_estimated_size": 20 * GB}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.startswith("/admin") and self.headers.get("Authorization") != "Bearer main":
                    return self.reply(401, {"detail": "Admin authentication required"})
                routes = {
                    "/v1/models/status": {"final_ceiling": 40 * GB, "current_model_memory": 20 * GB if loaded else 0,
                                          "load_seconds_per_gb_estimate": 0.5, "models": [model]},
                    "/admin/api/global-settings": {"scheduler": {"max_concurrent_requests": max_requests}},
                    "/admin/api/models": {"models": [{"id": "m", "settings": settings or {}}]},
                }
                self.reply(200, routes[self.path]) if self.path in routes else self.reply(404, {})

            def do_POST(self):
                fake.loads.append(self.path)
                self.reply(200, {"status": "ok"})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def config(url, key="main", **top):
    return core.validate({**top, "endpoints": {"o": {"base_url": url, "api_key": key, "model": "m",
                                                      "server": "omlx", "server_admin": True,
                                                      "temperature": 0.6}}})


class ServerInfo(unittest.TestCase):
    def test_reads_limits_sampling_and_memory(self):
        srv = FakeOmlx(settings={"temperature": 1.0, "top_p": 0.95, "top_k": 20, "ttl_seconds": 300,
                                 "force_sampling": True})
        try:
            cfg = config(srv.url, max_concurrent=8)
            ep = cfg["endpoints"]["o"]
            info = omlx.server_info(ep, "m", 5)
            self.assertEqual(info["max_requests"], 4)
            self.assertEqual(info["model_sampling"], {"temperature": 1.0, "top_p": 0.95, "top_k": 20})
            self.assertFalse(info["model_loaded"])
            self.assertEqual(info["memory_free_gb"], 20.0)
            self.assertTrue(info["fits_beside_loaded"])
            self.assertEqual(info["memory_available_gb"], 40.0)
            self.assertEqual(info["model_size_gb"], 20.0)
            self.assertEqual(info["load_estimate_seconds"], 10)
            advice = " ".join(omlx.suggestions(cfg, ep, info))
            for part in ("at most 4 requests", "65536 tokens", "forces the model's own sampling",
                         "after 300 s idle"):
                self.assertIn(part, advice)
            self.assertNotIn("memory ceiling", advice)  # 20 GB is plenty for 4 contexts
            self.assertGreater(omlx.preload(ep, "m", 5), -1)
            self.assertEqual(srv.loads, ["/v1/models/m/load"])
        finally:
            srv.close()

    def test_sub_key_is_reported(self):
        srv = FakeOmlx()
        try:
            cfg = config(srv.url, key="sub")
            self.assertIn("main API key", omlx.server_info(cfg["endpoints"]["o"], "m", 5)["error"])
        finally:
            srv.close()

    def test_config_checks(self):
        base = {"base_url": "http://x", "api_key": "k", "model": "m"}
        for bad in ({"server": "omlx", "server_admin": "yes"}, {"server": "nope"}, {"server_admin": True}):
            with self.assertRaises(core.Problem):
                core.validate({"endpoints": {"o": {**base, **bad}}})


class KnownServerLimit(unittest.TestCase):
    def test_caps_and_restarts_when_the_server_changes(self):
        with tempfile.TemporaryDirectory() as d:
            lim = capacity.Limiter(Path(d), "e", 4, known=4)
            self.assertEqual(lim.snapshot()["request_limit"], 4)
            with lim._state() as s:  # learned lower, e.g. another client was busy
                s["limit"] = 2
            self.assertEqual(capacity.Limiter(Path(d), "e", 4, known=4).snapshot()["request_limit"], 2)
            # The owner raised oMLX's limit: start again from the new value (capped by max_concurrent 8).
            self.assertEqual(capacity.Limiter(Path(d), "e", 8, known=8).snapshot()["request_limit"], 8)


class SlowServer:
    """Streams slowly and records whether each client stayed until the end."""

    def __init__(self):
        self.started, self.finished = [], []
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                fake.started.append(time.time())
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                try:
                    for _ in range(40):
                        self.wfile.write(b'event: content_block_delta\ndata: {"delta":{"text":"x"}}\n\n')
                        self.wfile.flush()
                        time.sleep(0.1)
                    self.wfile.write(b'event: message_stop\ndata: {}\n\n')
                    fake.finished.append(True)
                except OSError:
                    fake.finished.append(False)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class OrphanedRequests(unittest.TestCase):
    def setUp(self):
        self.old = core.STATE
        self.dir = tempfile.TemporaryDirectory()
        core.STATE = Path(self.dir.name)
        self.up = SlowServer()
        cfg = core.validate({"max_requests": 1, "endpoints": {"s": {"base_url": self.up.url, "api_key": "k",
                                                                     "model": "m"}}})
        self.gw = core.Gateway(cfg, cfg["endpoints"]["s"])
        self.addr = urllib.parse.urlsplit(self.gw.url)

    def tearDown(self):
        self.gw.close()
        self.up.close()
        core.STATE = self.old
        self.dir.cleanup()

    def send(self):
        s = socket.create_connection((self.addr.hostname, self.addr.port))
        body = b'{"stream": true}'
        s.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: " + self.gw.token.encode()
                  + b"\r\ncontent-length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        return s

    def test_waiting_request_of_a_gone_client_is_dropped(self):
        job = core.STATE / "jobs" / "queued"
        job.mkdir(parents=True)
        (job / "job.json").write_text('{"harness":"claude-code"}')
        self.gw.state = job / "gateway.json"
        first = self.send()
        time.sleep(0.3)
        second = self.send()  # waits behind the first (limit 1)
        time.sleep(0.3)
        with patch.object(cli, "emit") as emit:
            cli.cmd_progress({}, cli.parser().parse_args(["progress", "queued"]))
            progress = emit.call_args.args[0]
            self.assertEqual(progress["steps"], 0)
            self.assertGreater(progress["request_wait_seconds"], 0)
        second.close()
        first.close()  # frees the place; the dropped second must not reach the server
        time.sleep(1.5)
        self.assertEqual(len(self.up.started), 1)
        self.assertEqual(self.gw.limiter.snapshot()["requests_waiting"], 0)
        self.assertIsNone(json.loads(self.gw.state.read_text())["waiting_since"])

    def test_close_cuts_the_open_reply(self):
        conn = self.send()
        time.sleep(0.5)
        self.gw.close()
        time.sleep(0.5)
        self.assertEqual(self.up.finished, [False])
        conn.close()


if __name__ == "__main__":
    unittest.main()
