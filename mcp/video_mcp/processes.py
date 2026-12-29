
"""Time-bounded processes used to inspect, download and convert local media."""

import ctypes
import os
import signal
import subprocess

MEDIA_COMMAND_TIMEOUT = 900


class MediaCommandTimeout(TimeoutError):
    pass


def run_media_command(argv, *, text=True, timeout=MEDIA_COMMAND_TIMEOUT, **options):
    """Capture FFmpeg or yt-dlp output and stop owned subprocesses on timeout."""
    if text:
        options.setdefault("encoding", "utf-8")
        options.setdefault("errors", "replace")
    try:
        if os.name == "nt":
            return _run_windows(argv, text, timeout, options)
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=text, start_new_session=True, **options) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise
            return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    except subprocess.TimeoutExpired as exc:
        raise MediaCommandTimeout(f"Media command did not finish within {timeout:g} seconds.") from exc


def _run_windows(argv, text, timeout, options):
    import win32api
    import win32job

    # Attach before the process or its launcher can spawn its own workers.
    flags = options.pop("creationflags", 0) | 4  # CREATE_SUSPENDED
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=flags, text=text, **options) as process:
            try:
                handle = win32api.OpenProcess(0x901, False, process.pid)
                try:
                    win32job.AssignProcessToJobObject(job, handle)
                    resume = ctypes.WinDLL("ntdll").NtResumeProcess
                    resume.argtypes = [ctypes.c_void_p]
                    resume.restype = ctypes.c_long
                    if resume(int(handle)) < 0:
                        raise OSError("Could not resume the supervised media process.")
                finally:
                    handle.Close()
                stdout, stderr = process.communicate(timeout=timeout)
            except BaseException:
                if process.poll() is None:
                    process.kill()
                win32job.TerminateJobObject(job, 1)
                raise
            return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    finally:
        kernel.CloseHandle(job)
