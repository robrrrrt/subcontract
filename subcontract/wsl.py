"""WSL2 boundary checks for the Linux sandbox."""
import os
import re
import sys
from pathlib import Path


def version():
    if not sys.platform.startswith("linux"):
        return None
    release = os.uname().release.lower()
    if "microsoft" not in release:
        return None
    return 2 if "wsl2" in release or "microsoft-standard" in release else 1


def host_mounts(mountinfo):
    """Find Windows drives even with a custom automount root or spaces in a mount path."""
    paths = {Path("/mnt"), Path("/run/WSL"), Path("/usr/lib/wsl"), Path("/init")}
    for line in mountinfo.splitlines():
        fields, filesystem = line.split(" - ", 1)
        if filesystem.split()[0].lower() in ("9p", "drvfs", "virtiofs"):
            mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields.split()[4])
            paths.add(Path(mount))
    return sorted(p for p in paths if not paths.intersection(p.parents))


def hidden():
    if version() != 2:
        return []
    return host_mounts(Path("/proc/self/mountinfo").read_text())


def exposed(path, mounts):
    resolved = Path(path).resolve()
    return any(resolved.is_relative_to(m) for m in mounts)


def linux_path(path, mounts):
    return os.pathsep.join(p for p in path.split(os.pathsep) if p and not exposed(p, mounts))
