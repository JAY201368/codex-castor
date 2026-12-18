"""Windows Job Objects, process probing, terminal handles, and Shell Links."""

import ctypes as ct
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from ctypes import wintypes as wt
from pathlib import Path


def kernel_function(name, result, *parameters):
    function = getattr(kernel, name)
    function.restype = result
    function.argtypes = parameters
    return function


if os.name == "nt":
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    create_job = kernel_function("CreateJobObjectW", wt.HANDLE, wt.LPVOID, wt.LPCWSTR)
    open_job = kernel_function("OpenJobObjectW", wt.HANDLE, wt.DWORD, wt.BOOL, wt.LPCWSTR)
    set_job_info = kernel_function("SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD)
    query_job_info = kernel_function("QueryInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int,
                                    wt.LPVOID, wt.DWORD, ct.POINTER(wt.DWORD))
    assign_job = kernel_function("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
    terminate_job = kernel_function("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
    open_process = kernel_function("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    is_process_in_job = kernel_function("IsProcessInJob", wt.BOOL, wt.HANDLE, wt.HANDLE, ct.POINTER(wt.BOOL))
    wait_for_handle = kernel_function("WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
    close_handle = kernel_function("CloseHandle", wt.BOOL, wt.HANDLE)
    peek_pipe = kernel_function("PeekNamedPipe", wt.BOOL, wt.HANDLE, wt.LPVOID, wt.DWORD,
                                wt.LPVOID, ct.POINTER(wt.DWORD), wt.LPVOID)
    get_console_mode = kernel_function("GetConsoleMode", wt.BOOL, wt.HANDLE, ct.POINTER(wt.DWORD))
    set_console_mode = kernel_function("SetConsoleMode", wt.BOOL, wt.HANDLE, wt.DWORD)

JOB_OBJECT_QUERY = 0x0004
JOB_OBJECT_TERMINATE = 0x0008
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
WAIT_TIMEOUT = 258
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
JOB_PREFIX = "Local\\CodexCastor-"
CANCEL_EXIT_CODE = 0xC0D30001


class GUID(ct.Structure):
    _fields_ = [("Data1", ct.c_uint32), ("Data2", ct.c_uint16),
                ("Data3", ct.c_uint16), ("Data4", ct.c_ubyte * 8)]


def _guid(text):
    return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


CLSID_SHELL_LINK = _guid("{00021401-0000-0000-C000-000000000046}")
IID_ISHELL_LINK_W = _guid("{000214F9-0000-0000-C000-000000000046}")
IID_IPERSIST_FILE = _guid("{0000010b-0000-0000-C000-000000000046}")
COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
RPC_E_CHANGED_MODE = -2147417850
STGM_READ = 0x0
SLGP_RAWPATH = 0x4
FOLDERID_PROGRAMS = _guid("{A77F5D77-2E2B-44C3-A6A2-ABA601054A51}")
FOLDERID_COMMON_PROGRAMS = _guid("{0139D44E-6AFE-49F2-8690-3DAFCAE6FFB8}")
FOLDERID_DESKTOP = _guid("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}")
FOLDERID_PUBLIC_DESKTOP = _guid("{C4AA340D-F20F-4863-AFEF-F87EF2E6BA25}")

if os.name == "nt":
    ole32 = ct.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = (ct.c_void_p, wt.DWORD)
    ole32.CoInitializeEx.restype = ct.c_long
    ole32.CoUninitialize.argtypes = ()
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = (ct.POINTER(GUID), ct.c_void_p, wt.DWORD,
                                       ct.POINTER(GUID), ct.POINTER(ct.c_void_p))
    ole32.CoCreateInstance.restype = ct.c_long
    ole32.CoTaskMemFree.argtypes = (ct.c_void_p,)
    ole32.CoTaskMemFree.restype = None

    shell32 = ct.WinDLL("shell32")
    shell32.SHGetKnownFolderPath.argtypes = (ct.POINTER(GUID), wt.DWORD, wt.HANDLE,
                                            ct.POINTER(ct.c_void_p))
    shell32.SHGetKnownFolderPath.restype = ct.c_long


def _check_hresult(method, hr):
    if hr < 0:
        raise OSError(f"{method} failed with HRESULT 0x{hr & 0xFFFFFFFF:08X}")


@contextmanager
def _com_initialized():
    if os.name != "nt":
        raise OSError("Shell Link COM requires Windows")
    hr = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    if hr == RPC_E_CHANGED_MODE:
        # COM is already initialized with a different apartment model.
        yield
        return
    if hr not in (0, 1):
        raise OSError(f"CoInitializeEx failed with HRESULT 0x{hr & 0xFFFFFFFF:08X}")
    try:
        yield
    finally:
        ole32.CoUninitialize()


def _com_method(interface, index, result, *parameters):
    vtable = ct.cast(interface, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    return ct.WINFUNCTYPE(result, ct.c_void_p, *parameters)(vtable[index])


def _com_call(interface, index, name, parameters, *args):
    method = _com_method(interface, index, ct.c_long, *parameters)
    _check_hresult(name, method(interface, *args))


@contextmanager
def _shell_link():
    """Acquire IShellLinkW and IPersistFile in the current COM apartment."""
    with _com_initialized():
        shell_link = ct.c_void_p()
        try:
            _check_hresult("CoCreateInstance", ole32.CoCreateInstance(
                ct.byref(CLSID_SHELL_LINK), None, CLSCTX_INPROC_SERVER,
                ct.byref(IID_ISHELL_LINK_W), ct.byref(shell_link)))
            persist_file = ct.c_void_p()
            try:
                _com_call(shell_link, 0, "QueryInterface", (ct.POINTER(GUID), ct.POINTER(ct.c_void_p)),
                          ct.byref(IID_IPERSIST_FILE), ct.byref(persist_file))
                yield shell_link, persist_file
            finally:
                if persist_file:
                    _com_method(persist_file, 2, ct.c_ulong)(persist_file)
        finally:
            if shell_link:
                _com_method(shell_link, 2, ct.c_ulong)(shell_link)


def create_shortcut(shortcut_path, target_path, *, arguments="", working_directory=None,
                    icon_path=None, icon_index=0, description=""):
    """Save a .lnk using the native UTF-16 Shell Link interface."""
    with _shell_link() as (shell_link, persist_file):
        _com_call(shell_link, 20, "SetPath", (ct.c_wchar_p,), os.fspath(target_path))
        _com_call(shell_link, 11, "SetArguments", (ct.c_wchar_p,), arguments)
        if working_directory is not None:
            _com_call(shell_link, 9, "SetWorkingDirectory", (ct.c_wchar_p,), os.fspath(working_directory))
        if icon_path is not None:
            _com_call(shell_link, 17, "SetIconLocation", (ct.c_wchar_p, ct.c_int),
                      os.fspath(icon_path), icon_index)
        _com_call(shell_link, 7, "SetDescription", (ct.c_wchar_p,), description)
        _com_call(persist_file, 6, "Save", (ct.c_wchar_p, wt.BOOL),
                  os.path.abspath(str(shortcut_path)), True)


def _shortcut_text(shell_link, index, name, size):
    buffer = ct.create_unicode_buffer(size)
    _com_call(shell_link, index, name, (ct.c_wchar_p, ct.c_int), buffer, len(buffer))
    return buffer.value


def read_shortcut(shortcut_path) -> dict:
    """Read a .lnk without resolving or launching its target."""
    with _shell_link() as (shell_link, persist_file):
        _com_call(persist_file, 5, "Load", (ct.c_wchar_p, wt.DWORD),
                  os.path.abspath(str(shortcut_path)), STGM_READ)
        target = ct.create_unicode_buffer(32768)
        get_path_parameters = (ct.c_wchar_p, ct.c_int, ct.c_void_p, wt.DWORD)
        _com_call(shell_link, 3, "GetPath", get_path_parameters, target, len(target), None, SLGP_RAWPATH)
        if not target.value:
            _com_call(shell_link, 3, "GetPath", get_path_parameters, target, len(target), None, 0)
        icon = ct.create_unicode_buffer(32768)
        icon_index = ct.c_int()
        _com_call(shell_link, 16, "GetIconLocation", (ct.c_wchar_p, ct.c_int, ct.POINTER(ct.c_int)),
                  icon, len(icon), ct.byref(icon_index))
        return {
            "target_path": target.value,
            "arguments": _shortcut_text(shell_link, 10, "GetArguments", 4096),
            "working_directory": _shortcut_text(shell_link, 8, "GetWorkingDirectory", 32768),
            "icon_path": icon.value,
            "icon_index": int(icon_index.value),
            "description": _shortcut_text(shell_link, 6, "GetDescription", 4096),
        }


def _known_folder_path(folder_id):
    path = ct.c_void_p()
    try:
        _check_hresult("SHGetKnownFolderPath", shell32.SHGetKnownFolderPath(
            ct.byref(folder_id), 0, None, ct.byref(path)))
        return Path(ct.wstring_at(path))
    finally:
        ole32.CoTaskMemFree(path)


def shortcut_search_dirs() -> list[Path]:
    """Find existing Start Menu and Desktop folders, including redirected folders."""
    if os.name != "nt":
        raise OSError("Windows known folders require Windows")
    directories = []
    for folder_id, variable, relative in (
        (FOLDERID_PROGRAMS, "APPDATA", "Microsoft/Windows/Start Menu/Programs"),
        (FOLDERID_COMMON_PROGRAMS, "ProgramData", "Microsoft/Windows/Start Menu/Programs"),
        (FOLDERID_DESKTOP, "USERPROFILE", "Desktop"),
        (FOLDERID_PUBLIC_DESKTOP, "PUBLIC", "Desktop"),
    ):
        try:
            path = _known_folder_path(folder_id)
        except OSError:
            root = os.environ.get(variable)
            if not root:
                continue
            path = Path(root) / relative
        try:
            if path.is_dir():
                path = path.resolve()
                if path not in directories:
                    directories.append(path)
        except (OSError, RuntimeError):
            continue
    return directories


class BasicLimitInformation(ct.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ct.c_longlong), ("PerJobUserTimeLimit", ct.c_longlong),
        ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ct.c_size_t), ("MaximumWorkingSetSize", ct.c_size_t),
        ("ActiveProcessLimit", wt.DWORD), ("Affinity", ct.c_size_t), ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class BasicAccountingInformation(ct.Structure):
    _fields_ = [
        ("TotalUserTime", ct.c_longlong), ("TotalKernelTime", ct.c_longlong),
        ("ThisPeriodTotalUserTime", ct.c_longlong), ("ThisPeriodTotalKernelTime", ct.c_longlong),
        ("TotalPageFaultCount", wt.DWORD), ("TotalProcesses", wt.DWORD),
        ("ActiveProcesses", wt.DWORD), ("TotalTerminatedProcesses", wt.DWORD),
    ]


class ExtendedLimitInformation(ct.Structure):
    _fields_ = [
        ("BasicLimitInformation", BasicLimitInformation), ("IoCounters", ct.c_ulonglong * 6),
        ("ProcessMemoryLimit", ct.c_size_t), ("JobMemoryLimit", ct.c_size_t),
        ("PeakProcessMemoryUsed", ct.c_size_t), ("PeakJobMemoryUsed", ct.c_size_t),
    ]


class Job:
    def __init__(self):
        self.name = JOB_PREFIX + uuid.uuid4().hex
        self.lock = threading.Lock()
        self.handle = create_job(None, self.name)
        if not self.handle:
            raise ct.WinError(ct.get_last_error())
        info = ExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not set_job_info(self.handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ct.byref(info), ct.sizeof(info)):
            error = ct.get_last_error()
            self.close()
            raise ct.WinError(error)

    def assign(self, pid):
        process = open_process(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        if not process:
            raise ct.WinError(ct.get_last_error())
        try:
            if not assign_job(self.handle, process):
                raise ct.WinError(ct.get_last_error())
        finally:
            close_handle(process)

    def terminate(self):
        with self.lock:
            return bool(self.handle and terminate_job(self.handle, CANCEL_EXIT_CODE))

    def wait_until_empty(self, timeout):
        """Wait for descendants as well as the launcher to exit before releasing the job."""
        deadline = time.monotonic() + timeout
        info = BasicAccountingInformation()
        while True:
            if not query_job_info(self.handle, JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                                  ct.byref(info), ct.sizeof(info), None):
                raise ct.WinError(ct.get_last_error())
            if info.ActiveProcesses == 0:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Windows Job Object still has active processes")
            time.sleep(0.01)

    def close(self):
        with self.lock:
            if self.handle:
                close_handle(self.handle)
                self.handle = None


def launch_in_job(command, *, input_path=None, keep_job_open=False, **options):
    """Assign the launcher before opening its gate. With keep_job_open, the caller closes the job."""
    job = Job()
    process = None
    try:
        launcher = [sys.executable, str(Path(__file__).absolute()), str(input_path or ""), *command]
        process = subprocess.Popen(launcher, stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW, **options)
        job.assign(process.pid)
        process.castor_job = job
        process.stdin.write(b"1")
        process.stdin.flush()
        if input_path is not None:
            process.stdin.close()
    except BaseException:
        job.close()
        if process is not None:
            process.kill()
            process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        raise

    def release_job():
        process.wait()
        job.close()

    if not keep_job_open:
        threading.Thread(target=release_job, daemon=True).start()
    return process


def valid_job_name(name):
    return isinstance(name, str) and re.fullmatch(re.escape(JOB_PREFIX) + r"[0-9a-f]{32}", name)


def member(process, job):
    in_job = wt.BOOL()
    return bool(is_process_in_job(process, job, ct.byref(in_job)) and in_job.value)


def process_alive(pid, job_name=None, *, strict=False):
    """In strict mode a failed probe must not be mistaken for a confirmed exit."""
    if pid > 0xFFFFFFFF:
        return False
    job = None
    if job_name is not None:
        if not valid_job_name(job_name):
            return False
        job = open_job(JOB_OBJECT_QUERY, False, job_name)
        if not job:
            return False
    process = open_process(SYNCHRONIZE | (PROCESS_QUERY_LIMITED_INFORMATION if job else 0), False, pid)
    try:
        if not process:
            error = ct.get_last_error()
            if strict and error != ERROR_INVALID_PARAMETER:  # No process for this PID.
                raise ct.WinError(error)
            return not job and error == ERROR_ACCESS_DENIED
        result = wait_for_handle(process, 0)
        if strict and result not in (0, WAIT_TIMEOUT):
            raise ct.WinError(ct.get_last_error())
        return result == WAIT_TIMEOUT and (not job or member(process, job))
    finally:
        if process:
            close_handle(process)
        if job:
            close_handle(job)


def terminate_recorded_job(pid, job_name):
    # Never act on a bare or recycled PID. Verify membership with handles held open.
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF or not valid_job_name(job_name):
        return False
    job = open_job(JOB_OBJECT_QUERY | JOB_OBJECT_TERMINATE, False, job_name)
    if not job:
        return False
    process = open_process(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    try:
        return bool(process and wait_for_handle(process, 0) == WAIT_TIMEOUT and member(process, job)
                    and terminate_job(job, CANCEL_EXIT_CODE))
    finally:
        if process:
            close_handle(process)
        close_handle(job)


def pipe_bytes_available(handle):
    available = wt.DWORD()
    if not peek_pipe(handle, None, 0, None, ct.byref(available), None):
        error = ct.get_last_error()
        if error not in (109, 232, 233):  # A closed or disconnected pipe has no more input.
            raise ct.WinError(error)
    return available.value


def enable_virtual_terminal(handle):
    mode = wt.DWORD()
    return bool(get_console_mode(handle, ct.byref(mode)) and set_console_mode(handle, mode.value | 0x0004))


def launch_worker():
    import msvcrt

    msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
    if os.read(sys.stdin.fileno(), 1) != b"1":
        return 1
    input_path, *command = sys.argv[1:]
    options = {"stdout": sys.stdout, "stderr": sys.stderr, "creationflags": subprocess.CREATE_NO_WINDOW}
    if input_path:
        with open(input_path, "rb") as prompt:
            return subprocess.call(command, stdin=prompt, **options)
    return subprocess.call(command, stdin=sys.stdin, **options)


if __name__ == "__main__":
    sys.exit(launch_worker())
