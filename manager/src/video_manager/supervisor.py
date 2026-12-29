"""Run a single service in the lifetime of its Windows scheduled task."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import socket
import subprocess
from ctypes import wintypes

from .config import Config
from .events import emit, log_child


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit), ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class WindowsJob:
    """Closing the job ends all child processes even if Task Scheduler kills the worker."""

    def __enter__(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel = kernel
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _JobLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.get_last_error()
            kernel.CloseHandle(self.handle)
            raise ctypes.WinError(error)
        return self

    def attach(self, pid: int) -> None:
        # Attach before the venv launcher can spawn its underlying Python process.
        process = self.kernel.OpenProcess(0x901, False, pid)  # TERMINATE | SET_QUOTA | SUSPEND_RESUME
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.kernel.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
            resume = ctypes.WinDLL("ntdll").NtResumeProcess
            resume.argtypes = [wintypes.HANDLE]
            resume.restype = wintypes.LONG
            status = resume(process)
            if status < 0:
                raise OSError(f"NtResumeProcess failed ({status})")
        finally:
            self.kernel.CloseHandle(process)

    @contextmanager
    def start(self, arguments, **options):
        with subprocess.Popen(arguments, creationflags=subprocess.CREATE_NO_WINDOW | 0x4, **options) as child:
            try:
                self.attach(child.pid)
                yield child
            except BaseException:
                if child.poll() is None:
                    child.kill()
                self.terminate()
                raise

    def __exit__(self, *_):
        self.kernel.CloseHandle(self.handle)

    def terminate(self) -> None:
        self.kernel.TerminateJobObject(self.handle, 1)


def is_listening(port: int) -> bool:
    with socket.socket() as connection:
        connection.settimeout(0.8)
        return connection.connect_ex(("127.0.0.1", port)) == 0


def supervise(config: Config, component: str) -> int:
    port = config.port if component == "mcp" else config.tunnel_metrics_port
    if is_listening(port):
        field = "port" if component == "mcp" else "tunnel_metrics_port"
        emit(config.data_dir, component, f"端口 {port} 已被占用，未启动。请检查临时进程或 manager.json 的 {field}。")
        return 1
    try:
        command = config.command(component)
        work_dir = config.project if component == "mcp" else config.config_file.parent
        with WindowsJob() as job, job.start(
            command, cwd=work_dir, env=config.child_environment(), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace",
        ) as child:
            emit(config.data_dir, component, f"进程已启动（PID {child.pid}）")
            for line in child.stdout:
                log_child(config.data_dir, component, line)
            result = child.wait()
        emit(config.data_dir, component, f"进程退出（状态码 {result}）")
    except (OSError, ValueError) as exc:
        emit(config.data_dir, component, f"启动失败（{type(exc).__name__}，系统码 {getattr(exc, 'winerror', None)}）")
    # A scheduled worker stays alive until intentionally stopped by Task Scheduler.
    return 1
