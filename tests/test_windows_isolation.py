"""Disposable AppContainer checks. Never pass a user checkout to this probe."""
import os
import multiprocessing
import shutil
import socket
import subprocess
import sys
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

    def test_job_channel_and_private_loopback(self):
        # Give the fixture its own runtime, never grant access to the user's Python installation.
        runtime = self.box.workspace / "python"
        runtime.mkdir()
        base = Path(sys.base_prefix)
        for pattern in ("python.exe", "python*.dll", "vcruntime*.dll"):
            for file in base.glob(pattern):
                shutil.copyfile(file, runtime / file.name)
        shutil.copytree(base / "Lib", runtime / "Lib", ignore=shutil.ignore_patterns("site-packages", "test", "__pycache__"))
        shutil.copytree(base / "DLLs", runtime / "DLLs")
        script = self.box.workspace / "relay.py"
        script.write_text("""
import socket, subprocess, sys
from multiprocessing.connection import PipeConnection
with PipeConnection(int(sys.argv[1])) as pipe, socket.socket() as server:
    pipe.send_bytes(b'ready')
    server.bind(('127.0.0.1', 0))
    server.settimeout(8)
    server.listen()
    url = 'http://127.0.0.1:%s/v1/models' % server.getsockname()[1]
    child = subprocess.Popen(['curl.exe', '-fsS', '--max-time', '6', url], stdout=subprocess.PIPE)
    client, _ = server.accept()
    with client:
        pipe.send_bytes(client.recv(8192))
        client.sendall(pipe.recv_bytes(8192))
    pipe.send_bytes(child.communicate(timeout=8)[0])
""")
        parent, child = multiprocessing.Pipe()
        with parent, child:
            process = self.box.launch([str(runtime / "python.exe"), "-I", str(script), str(child.fileno())], child)
            try:
                child.close()
                self.assertTrue(parent.poll(12), "relay never started")
                self.assertEqual(parent.recv_bytes(128), b"ready")
                self.assertTrue(parent.poll(12), "sandboxed client could not reach its local adapter")
                self.assertTrue(parent.recv_bytes(8192).startswith(b"GET /v1/models "))
                parent.send_bytes(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\nfixture")
                self.assertTrue(parent.poll(12))
                self.assertEqual(parent.recv_bytes(128), b"fixture")
                self.assertEqual(win.wait(process, 5000), 0)
            finally:
                win.close(process)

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
