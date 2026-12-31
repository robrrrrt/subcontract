"""Ollama admin API against a local HTTP fixture."""
import http.server
import json
import threading
import unittest

from subcontract import core


class Ollama(unittest.TestCase):
    def setUp(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, data):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_GET(self):
                if self.path == "/v1/models":
                    self.reply({"data": [{"id": "test:latest"}]})
                elif self.path == "/api/ps":
                    self.reply({"models": self.server.loaded})
                else:
                    self.send_error(404)

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.server.posts.append((self.path, data, self.headers["Authorization"]))
                if self.path == "/api/show":
                    self.reply({"parameters": "temperature 0.7\ntop_p 0.9\ntop_k 40\nnum_ctx 32768",
                                "model_info": {"general.architecture": "test", "test.context_length": 65536}})
                elif self.path == "/api/generate":
                    self.reply({"done": True})
                else:
                    self.send_error(404)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.loaded, self.server.posts = [], []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cfg = core.validate({"endpoints": {"local": {"server": "ollama", "server_admin": True,
            "base_url": f"http://127.0.0.1:{self.server.server_port}", "api_key": "k", "model": "test:latest"}}})
        self.ep = core.endpoint(self.cfg)

    def test_ready_never_loads_and_run_can_preload(self):
        info = core.probe(self.cfg, self.ep, "test:latest")
        admin = info["server_admin"]
        self.assertFalse(admin["model_loaded"])
        self.assertEqual(admin["model_context_window"], 32768)
        self.assertEqual(admin["model_sampling"], {"temperature": 0.7, "top_p": 0.9, "top_k": 40})
        self.assertIsNone(core.server_max(info))
        self.assertEqual(self.server.posts, [("/api/show", {"model": "test:latest"}, "Bearer k")])
        core.SERVERS["ollama"].preload(self.ep, "test:latest", 3)
        self.assertEqual(self.server.posts[-1], ("/api/generate", {"model": "test:latest", "stream": False}, "Bearer k"))

    def test_running_context_takes_precedence(self):
        self.server.loaded = [{"model": "test:latest", "context_length": 16384, "size_vram": 1 << 30}]
        info = core.probe(self.cfg, self.ep, "test:latest")
        self.assertTrue(info["server_admin"]["model_loaded"])
        self.assertEqual(info["server_admin"]["model_context_window"], 16384)
        self.assertTrue(info["suggestions"])
