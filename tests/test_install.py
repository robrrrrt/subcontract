import tempfile
import unittest
from pathlib import Path
from unittest import mock

from subcontract import install


class InstallRoundTrip(unittest.TestCase):
    def test_install_is_idempotent_and_uninstall_keeps_other_text(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / ".codex").mkdir()
            agents = home / ".codex/AGENTS.md"
            agents.write_text("Own rules.\n")
            links = [home / ".claude/skills/subcontract", home / ".agents/skills/subcontract"]
            with mock.patch.multiple(install, SKILL_LINKS=links, CODEX_AGENTS=agents,
                                     CONFIG=home / ".config/subcontract/config.toml"), \
                    mock.patch("builtins.print"):
                install.install()
                first = agents.read_text()
                install.install()
                self.assertEqual(agents.read_text(), first)
                self.assertTrue(all((l / "SKILL.md").is_file() for l in links))
                self.assertEqual((home / ".config/subcontract/config.toml").stat().st_mode & 0o777, 0o600)
                install.uninstall()
            self.assertEqual(agents.read_text(), "Own rules.\n")
            self.assertFalse(any(l.is_symlink() for l in links))
            self.assertTrue((home / ".config/subcontract/config.toml").exists())


if __name__ == "__main__":
    unittest.main()
