import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from subcontract import install


class InstallRoundTrip(unittest.TestCase):
    def test_install_is_idempotent_and_uninstall_removes_the_links(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            links = [home / ".claude/skills/subcontract", home / ".agents/skills/subcontract"]
            with mock.patch.multiple(install, SKILL_LINKS=links,
                                     CONFIG=home / ".config/subcontract/config.toml"), \
                    mock.patch("builtins.print"):
                install.install()
                install.install()
                self.assertTrue(all((l / "SKILL.md").is_file() for l in links))
                if os.name != "nt":
                    self.assertEqual((home / ".config/subcontract/config.toml").stat().st_mode & 0o777, 0o600)
                install.uninstall()
            self.assertFalse(any(l.exists() or l.is_symlink() for l in links))
            self.assertTrue((home / ".config/subcontract/config.toml").exists())

    def test_managed_copy_preserves_edits(self):
        with tempfile.TemporaryDirectory() as d, mock.patch("builtins.print"):
            directory = Path(d) / "skill"
            install.managed_skill(directory)
            (directory / "SKILL.md").write_text("personal")
            install.managed_skill(directory)
            install.managed_skill(directory, remove=True)
            self.assertEqual((directory / "SKILL.md").read_text(), "personal")


if __name__ == "__main__":
    unittest.main()
