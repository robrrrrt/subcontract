"""Per-user setup after the package is installed: the skill for Claude Code and Codex (both list installed
skills to the model themselves) and a starter config. `uninstall` removes the skill links."""
import hashlib
import os
from pathlib import Path

from .platform_io import private_directory

PKG = Path(__file__).resolve().parent
SKILL = PKG / "skill"
EXAMPLE = PKG / "config.example.toml"
HOME = Path.home()
SKILL_LINKS = [HOME / ".claude/skills/subcontract", HOME / ".agents/skills/subcontract"]
CONFIG = Path(os.environ.get("SUBCONTRACT_CONFIG", HOME / ".config/subcontract/config.toml"))


def managed_skill(directory, remove=False, dry=False):
    """Windows installs a copy with a digest so a user edit is never overwritten."""
    skill = directory / "SKILL.md"
    marker = directory / ".subcontract-sha256"
    if directory.is_symlink() or marker.is_symlink() or skill.is_symlink():
        raise SystemExit(f"refusing a symlink in {directory}")
    if directory.exists() and not marker.is_file():
        if remove:
            return
        raise SystemExit(f"{directory} is not managed by subcontract")
    if skill.exists() and hashlib.sha256(skill.read_bytes()).hexdigest() != marker.read_text().strip():
        print(f"kept edited skill: {skill}")
        return
    print(f"{'remove' if remove else 'copy'}: {skill}")
    if dry:
        return
    if remove:
        skill.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
        return
    directory.mkdir(parents=True, exist_ok=True)
    data = (SKILL / "SKILL.md").read_bytes()
    skill.write_bytes(data)
    marker.write_text(hashlib.sha256(data).hexdigest())


def install(dry=False):
    for link in SKILL_LINKS:
        if os.name == "nt":
            managed_skill(link, dry=dry)
            continue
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
            private_directory(CONFIG.parent)
            with CONFIG.open("xb") as output:
                if os.name != "nt":
                    CONFIG.chmod(0o600)
                output.write(EXAMPLE.read_bytes())
    return 0


def uninstall(dry=False):
    for link in SKILL_LINKS:
        if os.name == "nt":
            managed_skill(link, remove=True, dry=dry)
            continue
        if link.is_symlink() and link.resolve() == SKILL:
            print(f"remove: {link}")
            if not dry:
                link.unlink()
    print(f"kept: {CONFIG} and ~/.local/state/subcontract (delete them yourself if unwanted)")
    return 0
