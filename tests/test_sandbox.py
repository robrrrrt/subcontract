import tempfile
import unittest
from pathlib import Path
from unittest import mock

from subcontract import core


class Seatbelt(unittest.TestCase):
    def test_profile_hides_paths_but_keeps_the_job_inside_them(self):
        with tempfile.TemporaryDirectory() as d:
            state, secret, cache = Path(d, "state"), Path(d, "secret"), Path(d, "cache")
            job = state / "jobs/x"
            for p in (job, secret, cache):
                p.mkdir(parents=True)
            cfg = {"hide_paths": [str(secret), str(state), str(Path(d, "missing"))], "writable_paths": [str(cache)]}
            profile, params = core.seatbelt_profile(job, cfg)
            lines = profile.splitlines()
            hide = next(i for i, l in enumerate(lines) if l.startswith("(deny file-read*"))
            allow = next(i for i, l in enumerate(lines) if l.startswith("(allow file-read* file-write*"))
            self.assertLess(hide, allow)  # last matching rule wins, so the job folder stays usable
            self.assertEqual(params["JOB"], str(job.resolve()))
            self.assertEqual(sorted(k for k in params if k.startswith("H")), ["H0", "H1"])
            self.assertEqual(params["W0"], str(cache.resolve()))
            self.assertNotIn(d, profile)  # paths go in as parameters, never inline
            with mock.patch.object(core.sys, "platform", "darwin"), \
                    mock.patch.object(core, "SANDBOX_EXEC", "/bin/sh"):
                argv = core.sandbox_argv(job, job, cfg)
            self.assertEqual(argv[:2], ["/bin/sh", "-p"])
            self.assertIn(f"JOB={job.resolve()}", argv)

    def test_harness_installed_in_a_hidden_path_stays_runnable(self):
        with tempfile.TemporaryDirectory() as d:
            hidden = Path(d, "home/.codex")
            pkg = hidden / "packages/standalone/1.0"
            (pkg / "bin").mkdir(parents=True)
            exe = pkg / "bin/codex"
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
            cfg = {"hide_paths": [str(hidden)], "writable_paths": []}
            with mock.patch.object(core.shutil, "which", return_value=str(exe)):
                self.assertEqual(core.exposed_dirs(cfg, "codex"), [str(pkg.resolve())])
            with mock.patch.object(core.shutil, "which", return_value="/usr/bin/true"):
                self.assertEqual(core.exposed_dirs(cfg, "true"), [])
            profile, params = core.seatbelt_profile(Path(d, "job"), cfg, [str(pkg)])
            lines = profile.splitlines()
            self.assertGreater(next(i for i, l in enumerate(lines) if '(param "R0")' in l),
                               next(i for i, l in enumerate(lines) if '(param "H0")' in l))

    def test_unsupported_platform(self):
        with mock.patch.object(core.sys, "platform", "win32"):
            with self.assertRaises(core.Problem):
                core.sandbox_tool()


if __name__ == "__main__":
    unittest.main()
