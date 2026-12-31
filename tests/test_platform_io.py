"""Exercise locks in different processes, including an abrupt owner exit."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from subcontract import cli, core, platform_io


class StateLocks(unittest.TestCase):
    def test_contended_slot_and_crash_cleanup(self):
        script = """
import json, sys
from subcontract import core, platform_io
cfg = dict(core.DEFAULTS, max_concurrent=1)
slot = core.take_slot(cfg)
limiter = core.limiter(cfg, {"name": "fixture"})
limiter.acquire("child")
print(json.dumps(platform_io.process_identity()), flush=True)
sys.stdin.readline()
"""
        with tempfile.TemporaryDirectory() as d, patch.object(core, "STATE", Path(d)):
            cfg = dict(core.DEFAULTS, max_concurrent=1)
            with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  env=dict(os.environ, SUBCONTRACT_STATE=d)) as child:
                try:
                    identity = json.loads(child.stdout.readline())
                    self.assertTrue(platform_io.alive(identity))
                    self.assertEqual(core.busy_slots(cfg), 1)
                    with self.assertRaises(core.Problem):
                        core.take_slot(cfg)
                    lim = core.limiter(cfg, {"name": "fixture"})
                    self.assertEqual(lim.snapshot()["requests_in_flight"], 1)
                finally:
                    child.kill()
                    child.wait(timeout=10)
            self.assertFalse(platform_io.alive(identity))
            self.assertEqual(lim.snapshot()["requests_in_flight"], 0)
            core.take_slot(cfg).close()

    def test_native_execution_gated_before_probe(self):
        cfg = core.validate({"endpoints": {"local": {"base_url": "http://localhost", "api_key": "k", "model": "m"}}})
        with patch.object(core.sys, "platform", "win32"), patch.object(core, "probe") as probe:
            for name, argv in (("ready", []), ("run", ["--task", "inspect"])):
                args = cli.parser().parse_args([name, *argv])
                with self.assertRaisesRegex(core.Problem, "Windows sandbox"):
                    getattr(cli, "cmd_" + name)(cfg, args)
            probe.assert_not_called()
