"""Disposable AppContainer checks. Never pass a user checkout to this probe."""
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

from subcontract import windows_isolation as win


@unittest.skipUnless(os.name == "nt", "requires native Windows")
class AppContainer(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.system = Path(os.environ["SystemRoot"]) / "System32"
        self.box = self.enterContext(win.Probe(self.root / "job"))

    def command(self, script):
        return [str(self.system / "cmd.exe"), "/d", "/c", script]

    def test_workspace_and_private_files(self):
        (self.root / "secret").write_text("canary")
        self.assertEqual(self.box.run(self.command("echo hello>result")), 0)
        self.assertEqual((self.box.workspace / "result").read_text().strip(), "hello")
        self.assertNotEqual(self.box.run(self.command("type ..\\secret>copy")), 0)
        self.assertNotEqual(self.box.run(self.command("echo changed>..\\secret")), 0)
        self.assertEqual((self.root / "secret").read_text(), "canary")
        with win.Probe(self.root / "other") as other:
            self.assertNotEqual(other.run(self.command("type ..\\job\\result>copy")), 0)

    def test_network_denied(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(0.3)
            curl = str(self.system / "curl.exe")
            self.assertEqual(self.box.run([curl, "--version"]), 0)
            result = self.box.run([curl, "--max-time", "2", f"http://127.0.0.1:{listener.getsockname()[1]}/"])
            self.assertNotEqual(result, 0)
            with self.assertRaises(TimeoutError):
                listener.accept()

    def test_timeout_and_shutdown(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.box.run(self.command("for /L %i in (1,1,99999999) do @rem waiting"), timeout=1)
        process = self.box.launch(self.command("for /L %i in (1,1,99999999) do @rem waiting"))
        try:
            self.assertEqual(win.wait(process, 100), 258)
            self.box.close()
            self.assertEqual(win.wait(process, 5000), 0)
        finally:
            win.close(process)
