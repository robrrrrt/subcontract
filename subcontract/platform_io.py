"""Platform differences for job state, process identity and private storage."""
import os
import time

if os.name == "nt":
    import csv
    import ctypes
    import msvcrt
    import subprocess
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
else:
    import fcntl


def lock(file, blocking=True):
    """Claim the first byte of a stable lock file until its handle closes."""
    if os.name != "nt":
        fcntl.flock(file, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    file.seek(0)
    while True:
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except PermissionError as exc:
            if not blocking:
                raise BlockingIOError("lock held") from exc
            time.sleep(0.05)


def _creation_time(pid):
    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    handle = kernel.OpenProcess(0x101000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: process no longer exists
            return None
        raise PermissionError("cannot inspect process")
    try:
        if kernel.WaitForSingleObject(handle, 0) == 0:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *times):
            raise PermissionError("cannot read process creation time")
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def process_identity():
    pid = os.getpid()
    return [pid, _creation_time(pid)] if os.name == "nt" else pid


def alive(identity):
    pid, started = identity if isinstance(identity, list) else (identity, None)
    try:
        if os.name == "nt":
            created = _creation_time(pid)
            return created is not None and (started is None or started == created)
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # an inaccessible live process must keep its claim


def private_directory(path):
    """Create a new per-user directory, restricting access before any files are written."""
    try:
        path.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        if not path.is_dir():
            raise
        return
    if os.name == "nt":
        try:
            row = subprocess.check_output(["whoami.exe", "/user", "/fo", "csv", "/nh"], text=True)
            sid = next(csv.reader(row.splitlines()))[1]
            subprocess.run(["icacls.exe", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"],
                           check=True, capture_output=True)
        except Exception:
            path.rmdir()
            raise
