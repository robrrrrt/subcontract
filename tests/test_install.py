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
                self.assertEqual((home / ".config/subcontract/config.toml").stat().st_mode & 0o777, 0o600)
                install.uninstall()
            self.assertFalse(any(l.is_symlink() for l in links))
            self.assertTrue((home / ".config/subcontract/config.toml").exists())


if __name__ == "__main__":
    unittest.main()
