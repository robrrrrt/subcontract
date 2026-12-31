"""Native Windows isolation feasibility probe. Production launches remain gated in sandbox_tool."""
import ctypes
import os
import subprocess
import threading
import uuid
from ctypes import wintypes as w
from pathlib import Path

_spawn_lock = threading.Lock()


class StartupInfo(ctypes.Structure):
    _fields_ = [
        ("size", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        ("position_and_flags", w.DWORD * 8), ("show", w.WORD), ("reserved_size", w.WORD),
        ("reserved_data", w.LPVOID), ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
        ("attributes", w.LPVOID),
    ]


class ProcessInfo(ctypes.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class SecurityCapabilities(ctypes.Structure):
    _fields_ = [("sid", w.LPVOID), ("capabilities", w.LPVOID), ("count", w.DWORD), ("reserved", w.DWORD)]


class JobLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", w.DWORD),
        ("min_working_set", ctypes.c_size_t), ("max_working_set", ctypes.c_size_t),
        ("active_processes", w.DWORD), ("affinity", ctypes.c_size_t),
        ("priority", w.DWORD), ("scheduling", w.DWORD), ("io_counters", ctypes.c_uint64 * 6),
        ("memory_limits", ctypes.c_size_t * 4),
    ]


def api(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = result
    return function


if os.name == "nt":
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    profile = ctypes.WinDLL("userenv", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    ptr = w.LPVOID
    size = ctypes.c_size_t
    create_profile = api(profile, "CreateAppContainerProfile", w.LONG, w.LPCWSTR, w.LPCWSTR, w.LPCWSTR,
                         ptr, w.DWORD, ptr)
    delete_profile = api(profile, "DeleteAppContainerProfile", w.LONG, w.LPCWSTR)
    sid_string = api(security, "ConvertSidToStringSidW", w.BOOL, ptr, ptr)
    free_sid = api(security, "FreeSid", ptr, ptr)
    local_free = api(kernel, "LocalFree", ptr, ptr)
    create_job = api(kernel, "CreateJobObjectW", w.HANDLE, ptr, w.LPCWSTR)
    set_limits = api(kernel, "SetInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, ptr, w.DWORD)
    close = api(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    initialize = api(kernel, "InitializeProcThreadAttributeList", w.BOOL, ptr, w.DWORD, w.DWORD, ptr)
    update = api(kernel, "UpdateProcThreadAttribute", w.BOOL, ptr, w.DWORD, size, ptr, size, ptr, ptr)
    release = api(kernel, "DeleteProcThreadAttributeList", None, ptr)
    start = api(kernel, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, ptr, ptr, w.BOOL, w.DWORD,
                ptr, w.LPCWSTR, ptr, ptr)
    wait = api(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
    exit_code = api(kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, ptr)
    terminate = api(kernel, "TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)


def checked(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


class Probe:
    """Use a unique zero-capability AppContainer and a kill-on-close Job Object per fixture."""
    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve()
        self.name = "Subcontract.Probe." + uuid.uuid4().hex
        self.sid = w.LPVOID()
        self.job = None

    def __enter__(self):
        # Only grant access to a fresh, disposable directory.
        self.workspace.mkdir()
        result = create_profile(self.name, self.name, self.name, None, 0, ctypes.byref(self.sid))
        if result:
            raise OSError(f"CreateAppContainerProfile failed: 0x{result & 0xffffffff:08x}")
        try:
            text = w.LPWSTR()
            checked(sid_string(self.sid, ctypes.byref(text)))
            try:
                grant = f"*{text.value}:(OI)(CI)M"
            finally:
                local_free(text)
            for args in (["/grant", grant], ["/setintegritylevel", "(OI)(CI)L"]):
                subprocess.run(["icacls.exe", str(self.workspace), *args], check=True, capture_output=True)
            self.job = checked(create_job(None, None))
            limits = JobLimits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            checked(set_limits(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        except BaseException:
            self.close()
            raise
        return self

    def launch(self, argv, channel=None):
        """Assign the job and package SID atomically. Only the optional job channel is inherited."""
        count = ctypes.c_size_t()
        entries = 3 if channel else 2
        initialize(None, entries, 0, ctypes.byref(count))
        attributes = ctypes.create_string_buffer(count.value)
        checked(initialize(attributes, entries, 0, ctypes.byref(count)))
        try:
            caps = SecurityCapabilities(sid=self.sid)
            jobs = (w.HANDLE * 1)(self.job)
            # PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES and PROC_THREAD_ATTRIBUTE_JOB_LIST
            for key, value in ((0x20009, caps), (0x2000D, jobs)):
                checked(update(attributes, 0, key, ctypes.byref(value), ctypes.sizeof(value), None, None))
            if channel:
                handles = (w.HANDLE * 1)(channel.fileno())
                checked(update(attributes, 0, 0x20002, handles, ctypes.sizeof(handles), None, None))
            startup = StartupInfo(size=ctypes.sizeof(StartupInfo), attributes=ctypes.addressof(attributes))
            process = ProcessInfo()
            command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            system = os.environ["SystemRoot"]
            # CreateProcessW resolves the package profile under LOCALAPPDATA.
            env = {"LOCALAPPDATA": os.environ["LOCALAPPDATA"], "SYSTEMROOT": system,
                   "PATH": system + r"\System32", "TEMP": str(self.workspace),
                   "TMP": str(self.workspace), "USERPROFILE": str(self.workspace)}
            block = ctypes.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in sorted(env.items())) + "\0")
            # CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
            with _spawn_lock:
                if channel:
                    os.set_handle_inheritable(channel.fileno(), True)
                try:
                    checked(start(argv[0], command, None, None, bool(channel), 0x08080400, block, str(self.workspace),
                                  ctypes.byref(startup), ctypes.byref(process)))
                finally:
                    if channel:
                        os.set_handle_inheritable(channel.fileno(), False)
            close(process.thread)
            return process.process
        finally:
            release(attributes)

    def run(self, argv, timeout=15):
        process = self.launch(argv)
        try:
            result = wait(process, timeout * 1000)
            if result == 258:
                checked(terminate(self.job, 1))
                raise subprocess.TimeoutExpired(argv, timeout)
            if result:
                raise ctypes.WinError(ctypes.get_last_error())
            code = w.DWORD()
            checked(exit_code(process, ctypes.byref(code)))
            return code.value
        finally:
            close(process)

    def close(self):
        if self.job:
            close(self.job)
            self.job = None
        if self.sid.value:
            free_sid(self.sid)
            self.sid = w.LPVOID()
            result = delete_profile(self.name)
            if result:
                raise OSError(f"DeleteAppContainerProfile failed: 0x{result & 0xffffffff:08x}")

    def __exit__(self, *exc):
        self.close()
