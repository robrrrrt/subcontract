import http.server
import http.client
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from subcontract import core, host_mcp, network, web_mcp_bridge as bridge  # noqa: E402

_STATE = tempfile.TemporaryDirectory()
core.STATE = Path(_STATE.name)


class FakeWebServer:
    """Stands in for a model server's /v1/web endpoints; records the keys it was sent."""

    def __init__(self):
        seen = self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                seen.append((self.path, self.headers.get("Authorization"), body))
                if self.path == "/v1/web/search":
                    out = {"ok": True, "results": [{"title": "Doc", "url": "https://x.test/doc", "snippet": "hi"}]}
                elif self.path == "/v1/web/fetch":
                    out = {"ok": True, "url": body["url"], "content": "# Page", "truncated": True}
                else:
                    self.send_error(404)
                    return
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def rpc(b, *messages):
    out = io.StringIO()
    bridge.serve(b, io.StringIO("".join(json.dumps(m) + "\n" for m in messages)), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


class Bridge(unittest.TestCase):
    def setUp(self):
        self.server = FakeWebServer()

    def tearDown(self):
        self.server.close()

    def test_mcp_session(self):
        b = bridge.Bridge(self.server.url, "tok")
        init, listed, search, fetch, bad = rpc(
            b,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "web_search", "arguments": {"query": "tomllib"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "web_fetch", "arguments": {"url": "https://x.test/doc"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "web_fetch", "arguments": {"url": "file:///etc/passwd"}}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual([t["name"] for t in listed["result"]["tools"]], ["web_search", "web_fetch"])
        self.assertIn("https://x.test/doc", search["result"]["content"][0]["text"])
        self.assertEqual(fetch["result"]["content"][0]["text"], "# Page\n\n[truncated]")
        self.assertTrue(bad["result"]["isError"])
        self.assertEqual(self.server.seen[0][:2], ("/v1/web/search", "Bearer tok"))

    def test_server_without_web_endpoints(self):
        b = bridge.Bridge(self.server.url + "/nope", "")
        text, err = b.call("web_search", {"query": "x"})
        self.assertTrue(err)
        self.assertIn("no web endpoints", text)


class GatewayAndNetwork(unittest.TestCase):
    def setUp(self):
        self.server = FakeWebServer()
        cfg = core.validate({"endpoints": {"local": {"base_url": self.server.url, "api_key": "real-key",
                                                      "model": "m"}}})
        self.cfg, self.gw = cfg, core.Gateway(cfg, cfg["endpoints"]["local"])
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.gw.close()
        self.server.close()
        self.tmp.cleanup()

    def test_gateway_records_web_use_and_swaps_the_key(self):
        text, err = bridge.Bridge(self.gw.url, self.gw.token).call("web_search", {"query": "tomllib"})
        self.assertFalse(err)
        self.assertEqual(self.gw.web, ["search: tomllib"])
        self.assertEqual(self.server.seen[0][1], "Bearer real-key")

    def test_host_mcp_grants_only_selected_tools(self):
        program = """
import json, os, sys
for line in sys.stdin:
    msg = json.loads(line)
    if 'id' not in msg:
        continue
    if msg['method'] == 'initialize':
        result = {}
    elif msg['method'] == 'tools/list':
        result = {'tools': [{'name': 'lookup'}, {'name': 'write'}]}
    else:
        text = 'found' if os.environ['TEST_HOST_VALUE'] == 'fixture' else 'missing'
        result = {'content': [{'type': 'text', 'text': text}]}
    print(json.dumps({'id': msg['id'], 'result': result}), flush=True)
"""
        spec = {"command": sys.executable, "args": ["-I", "-c", program],
                "env_vars": ["TEST_HOST_VALUE"], "tools": ["lookup", "write"]}
        with self.assertRaises(ValueError):
            host_mcp.select({"docs": spec}, ["docs:delete"])
        allowed = host_mcp.select({"docs": spec}, ["docs:lookup"])
        with mock.patch.dict("os.environ", TEST_HOST_VALUE="fixture"):
            session = host_mcp.Session(spec, allowed["docs"])
        self.gw.mcp["docs"] = session
        b = bridge.Bridge(self.gw.url, self.gw.token, host_mcp="docs")
        listed, found, denied = rpc(b, {"id": 1, "method": "tools/list"},
                                    {"id": 2, "method": "tools/call", "params": {"name": "lookup"}},
                                    {"id": 3, "method": "tools/call", "params": {"name": "write"}})
        self.assertEqual(listed["result"]["tools"], [{"name": "lookup"}])
        self.assertEqual(found["result"]["content"][0]["text"], "found")
        self.assertIn("error", denied)
        self.assertEqual(self.gw.mcp_calls, [{"server": "docs", "tool": "lookup", "ok": True}])
        self.assertEqual(self.server.seen, [])

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bwrap"), "needs bubblewrap")
    def test_linux_network_off_reaches_only_the_gateway(self):
        job = Path(self.tmp.name)
        cfg = dict(self.cfg, hide_paths=[], writable_paths=[])
        probe = ("import sys, urllib.request as u\n"
                 "def get(url):\n"
                 "    try:\n"
                 "        u.urlopen(url, timeout=3)\n"
                 "        return 'open'\n"
                 "    except u.HTTPError as e:\n"
                 "        return f'http {e.code}'\n"
                 "    except Exception:\n"
                 "        return 'blocked'\n"
                 "print(get(sys.argv[1]), get(sys.argv[2]))\n")
        argv = core.sandbox_argv(job, job, cfg, network=False, gateway=self.gw)
        r = subprocess.run(argv + [sys.executable, "-c", probe, self.gw.url + "/v1/models", self.server.url],
                           cwd=job, capture_output=True, text=True, timeout=60)
        # the gateway answers (403: no job token sent); the model server itself is out of reach
        self.assertEqual(r.stdout.split(), ["http", "403", "blocked"], r.stderr)

    def test_seatbelt_network_rules(self):
        cfg = dict(self.cfg, hide_paths=[], writable_paths=[])
        off, _ = core.seatbelt_profile(Path(self.tmp.name), cfg, network=False)
        on, _ = core.seatbelt_profile(Path(self.tmp.name), cfg, network=True)
        self.assertIn("(deny network-outbound)", off)
        self.assertIn('(remote ip "localhost:*")', off)
        self.assertNotIn("network-outbound", on)
        restricted, _ = core.seatbelt_profile(Path(self.tmp.name), cfg, network=False, port=4321)
        self.assertIn('localhost:4321', restricted)
        self.assertNotIn("localhost:*", restricted)

    def test_proxy_grants_and_connect(self):
        port = self.server.server.server_port
        proxy = self.gw.proxy = network.Proxy([f"localhost:{port}", "192.0.2.0/24:443", "[::1]:8080"], self.gw.port)
        self.assertTrue(proxy.permits("192.0.2.42", 443))
        self.assertFalse(proxy.permits("192.0.2.42", 80))
        self.assertTrue(proxy.permits("::1", 8080))
        self.assertFalse(proxy.permits("localhost.example", port))
        for value in ("*", "example.org:0", "192.0.2.0/33", "http://example.org"):
            with self.assertRaises(ValueError):
                network.rule(value)
        client = http.client.HTTPConnection("127.0.0.1", self.gw.port, timeout=5)
        self.addCleanup(client.close)
        client.set_tunnel("localhost", port, {"Proxy-Authorization": proxy.auth})
        client.request("POST", "/v1/web/search", body=b"{}")
        self.assertTrue(json.loads(client.getresponse().read())["ok"])
        self.assertIsNone(self.server.seen[0][1])

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bwrap"), "needs bubblewrap")
    def test_proxy_in_worker_and_checks(self):
        job = Path(self.tmp.name)
        port = self.server.server.server_port
        proxy = self.gw.proxy = network.Proxy([f"localhost:{port}"], self.gw.port)
        env = core.base_env(job, proxy.environment())
        cfg = dict(self.cfg, hide_paths=[], writable_paths=[])
        script = job / "request.py"
        script.write_text(f"""
import urllib.request as u
assert u.urlopen("http://localhost:{port}/v1/web/search", b"{{}}", timeout=3).status == 200
try:
    u.urlopen("http://localhost:1", timeout=3)
except u.HTTPError as error:
    assert error.code == 403
else:
    raise AssertionError("ungranted port")
""")
        argv = core.sandbox_argv(job, job, cfg, network=False, gateway=self.gw)
        subprocess.run(argv + [sys.executable, str(script)], env=env, timeout=20, check=True)
        check = core.run_checks(job, job, [f"{sys.executable} {script}"], cfg, env, None, False, self.gw)[0]
        self.assertEqual(check["exit"], 0, check["tail"])
        self.assertEqual(len(self.server.seen), 2)


if __name__ == "__main__":
    unittest.main()
