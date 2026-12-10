"""Per-user setup after the package is installed: the skill for Claude Code and Codex (both list installed
skills to the model themselves) and a starter config. `uninstall` removes the skill links."""
from pathlib import Path

PKG = Path(__file__).resolve().parent
SKILL = PKG / "skill"
EXAMPLE = PKG / "config.example.toml"
HOME = Path.home()
SKILL_LINKS = [HOME / ".claude/skills/subcontract", HOME / ".agents/skills/subcontract"]
CONFIG = HOME / ".config/subcontract/config.toml"


def install(dry=False):
    for link in SKILL_LINKS:
        state = "ok" if link.is_symlink() and link.resolve() == SKILL else "link"
        print(f"{state}: {link} -> {SKILL}")
        if state == "link" and not dry:
            if link.exists() and not link.is_symlink():
                raise SystemExit(f"{link} exists and is not a symlink; move it away first")
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink():
                link.unlink()
            link.symlink_to(SKILL)
    if CONFIG.exists():
        print(f"ok: {CONFIG}")
    else:
        print(f"create: {CONFIG} (from the example; set your endpoint, model and api_key)")
        if not dry:
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
            CONFIG.write_text(EXAMPLE.read_text())
            CONFIG.chmod(0o600)
    return 0


def uninstall(dry=False):
    for link in SKILL_LINKS:
        if link.is_symlink() and link.resolve() == SKILL:
            print(f"remove: {link}")
            if not dry:
                link.unlink()
    print(f"kept: {CONFIG} and ~/.local/state/subcontract (delete them yourself if unwanted)")
    return 0
