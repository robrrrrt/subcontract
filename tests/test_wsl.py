"""WSL2 boundary checks, including a live namespace test when run under WSL2."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from subcontract import core, wsl


class WSL(unittest.TestCase):
    def test_custom_mount_paths_and_interop(self):
        mounts = wsl.host_mounts("1 2 0:1 / /mnt/c rw - 9p C: rw\n"
                                 "3 4 0:1 / /win\\040drive rw - drvfs D: rw\n"
                                 "5 6 0:2 / /home rw - ext4 root rw")
        self.assertIn(Path("/win drive"), mounts)
        self.assertIn(Path("/init"), mounts)
        self.assertIn(Path("/run/WSL"), mounts)
        self.assertNotIn(Path("/home"), mounts)
        with patch.object(wsl, "version", return_value=2), patch.object(wsl, "hidden", return_value=mounts), \
                patch.dict(os.environ, PATH="/usr/bin:/mnt/c/Windows:/win drive/bin", WSL_INTEROP="canary"), \
                tempfile.TemporaryDirectory() as d:
            env = core.base_env(Path(d), {})
            self.assertEqual(env["PATH"], "/usr/bin")
            self.assertNotIn("WSL_INTEROP", env)

    @patch.object(wsl, "version", return_value=2)
    def test_reject_windows_checkout_and_missing_namespace(self, version):
        with tempfile.TemporaryDirectory() as d, patch.object(wsl, "hidden", return_value=[Path(d)]):
            with self.assertRaisesRegex(core.Problem, "Linux paths"):
                core.wsl_boundary(core.DEFAULTS, d)
        with patch.object(wsl, "hidden", return_value=[]), patch.object(core, "repo_root", return_value=Path.cwd()), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            with self.assertRaisesRegex(core.Problem, "user namespaces"):
                core.wsl_boundary(core.DEFAULTS, ".")

    @unittest.skipUnless(wsl.version() == 2, "requires a real WSL2 distribution")
    def test_live_windows_boundary(self):
        core.wsl_boundary(core.DEFAULTS, Path.cwd())
        canaries = list(Path("/mnt/c/Users").glob("*/subcontract-fixture.txt"))
        if os.environ.get("SUBCONTRACT_REQUIRE_CANARY"):
            self.assertTrue(canaries)
        with tempfile.TemporaryDirectory() as d:
            job = Path(d)
            env = core.base_env(job, {})
            argv = core.sandbox_argv(job, job, core.DEFAULTS, network=False)
            probe = ('test ! -x /init && test ! -e /mnt/c/Windows && test ! -e /run/WSL/interop '
                     '&& ! compgen -G "/mnt/c/Users/*/subcontract-fixture.txt" '
                     '&& ! command -v cmd.exe && test -z "$WSL_INTEROP" && touch wrote')
            subprocess.run(argv + ["bash", "-c", probe], cwd=job, env=env, check=True, timeout=15)
            self.assertTrue((job / "wrote").exists())
            result = core.run_checks(job, job, [probe], core.DEFAULTS, env, None, network=False)
            self.assertEqual(result[0]["exit"], 0, result[0]["tail"])
