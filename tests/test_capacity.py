import http.client
import http.server
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from subcontract import capacity, core  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class LimiterLogic(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.lim = capacity.Limiter(Path(self.dir.name), "e", 8, clock=self.clock, probe_seconds=600)

    def tearDown(self):
        self.dir.cleanup()

    def queued_round(self, served, queued):
        """`served` requests generate; `queued` wait for a first token until two of them end."""
        for i in range(served + queued):
            self.lim.acquire(f"r{i}")
        for i in range(served):
            self.lim.response(f"r{i}", True)
            self.lim.first_token(f"r{i}")
        self.clock.t += 10
        for i in range(served):
            self.lim.release(f"r{i}")
        for i in range(served, served + queued):
            self.lim.response(f"r{i}", True)
            self.lim.first_token(f"r{i}")
        for i in range(served, served + queued):
            self.lim.release(f"r{i}")

    def test_lowers_to_what_the_server_held(self):
        self.queued_round(served=3, queued=1)  # one observation is not enough
        self.assertEqual(self.lim.snapshot()["request_limit"], 8)
        self.queued_round(served=3, queued=2)
        self.assertEqual(self.lim.snapshot()["request_limit"], 3)

    def test_no_handoff_no_change(self):
        for i in range(4):
            self.lim.acquire(f"r{i}")
            self.lim.response(f"r{i}", True)
        self.clock.t += 30  # long prefill, but nothing ended just before the first tokens
        for i in range(4):
            self.lim.first_token(f"r{i}")
        self.clock.t += 10
        for i in range(4):
            self.lim.release(f"r{i}")
        self.assertEqual(self.lim.snapshot()["request_limit"], 8)

    def test_overload_status_lowers_at_once(self):
        for i in range(3):
            self.lim.acquire(f"r{i}")
        self.lim.release("r2", 429)
        self.assertEqual(self.lim.snapshot()["request_limit"], 2)

    def test_waiting_job_gets_next_slot_even_if_previous_owner_polls_first(self):
        self.lim.pinned = 1
        self.lim.acquire("first")
        with self.lim._state() as s:
            s["waiting"]["older"] = capacity.process_identity()
        self.lim.release("first")
        with patch.object(capacity.time, "sleep") as poll:
            self.assertFalse(self.lim.acquire("new", cancelled=lambda: poll.called))
        self.assertTrue(self.lim.acquire("older"))
        self.assertEqual(self.lim.snapshot()["requests_waiting"], 0)

    def test_pinned_never_moves(self):
        lim = capacity.Limiter(Path(self.dir.name), "p", 8, pinned=5, clock=self.clock)
        for i in range(3):
            lim.acquire(f"r{i}")
        lim.release("r2", 503)
        self.assertEqual(lim.snapshot(), {"request_limit": 5, "requests_in_flight": 2, "requests_waiting": 0,
                                          "adaptive": False})

    def test_probes_upward_under_sustained_demand(self):
        self.lim.release("x", 429)  # no-op: nothing in flight
        with self.lim._state() as s:
            s["limit"], s["changed"] = 2, self.clock.t
        self.lim.acquire("a")
        self.lim.acquire("b")
        with self.lim._state() as s:
            s["waiting"]["c"], s["demand_since"] = capacity.process_identity(), self.clock.t
        self.clock.t += 601
        self.lim.acquire("c")  # demand above the limit for the probe period: one more is tried
        self.assertEqual(self.lim.snapshot()["request_limit"], 3)

    def test_probes_speed_up_until_a_drop(self):
        """Server raised from 4 to 8 slots: caught up in 600 + 300 + 150 s, not 4 x 600 s."""
        with self.lim._state() as s:
            s["limit"], s["changed"] = 4, self.clock.t

        def demand_for(seconds):
            with self.lim._state() as s:
                s["demand_since"] = self.clock.t
            self.clock.t += seconds
            with self.lim._state() as s:
                self.lim._maybe_raise(s)
                return s["limit"]

        self.assertEqual(demand_for(599), 4)
        self.assertEqual(demand_for(600), 5)
        self.assertEqual(demand_for(300), 7)
        self.assertEqual(demand_for(150), 8)  # capped at the ceiling
        self.lim.release("x", 429)            # nothing in flight: drops to 1, which resets the pace
        with self.lim._state() as s:
            self.assertEqual((s["limit"], s["probe"], s["step"]), (1, 600, 1))


class Overlap(unittest.TestCase):
    def test_peak(self):
        spans = [[0, 10], [1, 10], [2, 5], [6, 12]]
        self.assertEqual(capacity.peak_overlap(spans, 0, 9), 3)
        self.assertEqual(capacity.peak_overlap(spans, 5, 9), 3)
        self.assertEqual(capacity.peak_overlap(spans, 10, 11), 1)


class FakeServer:
    """Streams like an Anthropic server that generates `capacity` requests at once: the stream preamble
    goes out at once, the first delta only when a generation slot is free."""

    def __init__(self, capacity_, gen_seconds):
        sem = threading.Semaphore(capacity_)

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'event: message_start\ndata: {"type":"message_start"}\n\n')
                self.wfile.flush()
                with sem:
                    for _ in range(3):
                        self.wfile.write(b'event: content_block_delta\ndata: {"delta":{"text":"x"}}\n\n')
                        self.wfile.flush()
                        time.sleep(gen_seconds / 3)
                self.wfile.write(b'event: message_stop\ndata: {}\n\n')

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class GatewayLearnsCapacity(unittest.TestCase):
    def test_end_to_end(self):
        old = (core.STATE, capacity.MIN_WAIT, capacity.HANDOFF)
        capacity.MIN_WAIT, capacity.HANDOFF = 0.3, 0.3
        up = FakeServer(2, 0.9)
        with tempfile.TemporaryDirectory() as state:
            core.STATE = Path(state)
            try:
                cfg = core.validate({"endpoints": {"fake": {"base_url": up.url, "api_key": "k", "model": "m"}}})
                gw = core.Gateway(cfg, cfg["endpoints"]["fake"])
                g = urllib.parse.urlsplit(gw.url)

                def call():
                    c = http.client.HTTPConnection(g.netloc, timeout=30)
                    c.request("POST", "/v1/messages", body=json.dumps({"stream": True}),
                              headers={"x-api-key": gw.token, "content-type": "application/json"})
                    c.getresponse().read()

                for _ in range(2):
                    ts = [threading.Thread(target=call) for _ in range(4)]
                    for t in ts:
                        t.start()
                        time.sleep(0.02)
                    for t in ts:
                        t.join()
                snap = gw.limiter.snapshot()
                self.assertEqual(snap["request_limit"], 2)
                self.assertGreater(gw.limiter.waited, 0)
                # With the limit learned, the next round queues in the gateway, not at the server.
                t0 = time.time()
                ts = [threading.Thread(target=call) for _ in range(4)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
                self.assertEqual(gw.limiter.snapshot()["request_limit"], 2)
                self.assertLess(time.time() - t0, 3.5)
                gw.close()
            finally:
                core.STATE, capacity.MIN_WAIT, capacity.HANDOFF = old
                up.close()


if __name__ == "__main__":
    unittest.main()
