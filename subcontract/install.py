"""Per-user setup after the package is installed: the skill for Claude Code and Codex, a short pointer to the
skill in Codex's global AGENTS.md, and a starter config. `uninstall` removes the first two."""
import re
import shutil
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent
SKILL = PKG / "skill"
EXAMPLE = PKG / "config.example.toml"
HOME = Path.home()
SKILL_LINKS = [HOME / ".claude/skills/subcontract", HOME / ".agents/skills/subcontract"]
CODEX_AGENTS = HOME / ".codex/AGENTS.md"
CONFIG = HOME / ".config/subcontract/config.toml"
BEGIN, END = "<!-- subcontract:begin -->", "<!-- subcontract:end -->"


def executable():
    found = shutil.which("subcontract")
    if found:
        return found
    argv0 = Path(sys.argv[0]).resolve()
    return "subcontract" if argv0.name == "__main__.py" else str(argv0)


def block(exe):
    return f"""{BEGIN}
For substantial, bounded work with a checkable result (a fix or feature slice with tests, a test file, a
read-only inspection), consider delegating to a local model worker with the subcontract skill
(~/.agents/skills/subcontract/SKILL.md). Run `{exe} ready` first, outside your sandbox;
if it fails, do the work yourself. Keep small, ambiguous or owner-level work, and final review, yourself.
Never delegate when SUBCONTRACT_ACTIVE=1.
{END}"""


def strip_block(text):
    return re.sub(re.escape(BEGIN) + r".*?" + re.escape(END), "", text, flags=re.S).strip()


def write_codex(new, text, dry):
    state = "ok" if new == text else "update"
    print(f"{state}: {CODEX_AGENTS} (subcontract block)")
    if state == "update" and not dry:
        CODEX_AGENTS.write_text(new)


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
    if CODEX_AGENTS.parent.is_dir():
        text = CODEX_AGENTS.read_text() if CODEX_AGENTS.exists() else ""
        rest = strip_block(text)
        write_codex((rest + "\n\n" if rest else "") + block(executable()) + "\n", text, dry)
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
    if CODEX_AGENTS.exists():
        text = CODEX_AGENTS.read_text()
        rest = strip_block(text)
        write_codex(rest + "\n" if rest else "", text, dry)
    print(f"kept: {CONFIG} and ~/.local/state/subcontract (delete them yourself if unwanted)")
    return 0
