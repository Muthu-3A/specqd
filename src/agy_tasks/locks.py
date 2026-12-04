"""Cross-platform single-instance locking, process-tree termination, and Job Objects."""

from __future__ import annotations

import json
import os
import platform
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Windows API constants used when os.name == "nt".
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_SYNCHRONIZE = 0x00100000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_CREATE_NO_WINDOW = 0x08000000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


def is_pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID is currently alive."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False

    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == _ERROR_ACCESS_DENIED:
                return True
            handle = kernel32.OpenProcess(_PROCESS_QUERY_INFORMATION, False, pid)
            if not handle:
                return ctypes.get_last_error() == _ERROR_ACCESS_DENIED

        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def kill_process_tree(pid: int, timeout: float = 5.0) -> bool:
    """Terminate a process AND all of its descendant child processes across Windows and POSIX.

    Workers are spawned with `start_new_session=True` on POSIX (making `pid` its own
    process-group ID) and `CREATE_NEW_PROCESS_GROUP` on Windows (killed recursively via
    `taskkill /T /F` with `TerminateProcess` fallback).
    """
    if not is_pid_alive(pid):
        return True

    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=max(2.0, timeout),
                creationflags=_CREATE_NO_WINDOW,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

        if is_pid_alive(pid):
            terminate_pid(pid, timeout=1.0)
    else:
        # Signal the entire process group first (since workers use start_new_session=True),
        # falling back to the individual PID if not a group leader.
        sent_group = False
        if hasattr(os, "killpg"):
            try:
                os.killpg(pid, signal.SIGTERM)
                sent_group = True
            except ProcessLookupError:
                return True
            except OSError:
                sent_group = False

        if not sent_group:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                return True
            except OSError:
                pass

        grace_deadline = time.monotonic() + min(max(timeout * 0.6, 0.2), 3.0)
        while time.monotonic() < grace_deadline:
            if not is_pid_alive(pid):
                return True
            time.sleep(0.05)

        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if hasattr(os, "killpg"):
            try:
                os.killpg(pid, sigkill)
            except OSError:
                pass
        try:
            os.kill(pid, sigkill)
        except OSError:
            pass

    deadline = time.monotonic() + max(timeout * 0.4, 0.2)
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.05)

    return not is_pid_alive(pid)


def terminate_pid(pid: int, timeout: float = 5.0) -> bool:
    """Terminate a process (and on Windows/POSIX, wait up to `timeout` seconds for exit)."""
    if not is_pid_alive(pid):
        return True

    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(_PROCESS_TERMINATE | _SYNCHRONIZE, False, pid)
        if handle:
            try:
                kernel32.TerminateProcess(handle, 0)
            finally:
                kernel32.CloseHandle(handle)
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except OSError:
            pass

    deadline = time.monotonic() + max(timeout, 0.1)
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.05)

    if os.name != "nt" and is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        time.sleep(0.2)

    return not is_pid_alive(pid)


class ChildProcessJob:
    """Windows Job Object configured with KILL_ON_JOB_CLOSE so hard-killing the watcher
    automatically terminates all assigned worker processes. No-op on POSIX."""

    def __init__(self) -> None:
        self._handle: int | None = None

    def open(self) -> None:
        if os.name != "nt" or self._handle is not None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_ulonglong),
                    ("WriteOperationCount", ctypes.c_ulonglong),
                    ("OtherOperationCount", ctypes.c_ulonglong),
                    ("ReadTransferCount", ctypes.c_ulonglong),
                    ("WriteTransferCount", ctypes.c_ulonglong),
                    ("OtherTransferCount", ctypes.c_ulonglong),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = (
                _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_BREAKAWAY_OK
            )
            ok = kernel32.SetInformationJobObject(
                job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(job)
                return

            self._handle = int(job)
        except Exception:
            self._handle = None

    def assign(self, pid: int) -> bool:
        if os.name != "nt" or self._handle is None:
            return False
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            proc_handle = kernel32.OpenProcess(
                _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid)
            )
            if not proc_handle:
                return False
            try:
                return bool(kernel32.AssignProcessToJobObject(self._handle, proc_handle))
            finally:
                kernel32.CloseHandle(proc_handle)
        except Exception:
            return False

    def close(self) -> None:
        if os.name != "nt" or self._handle is None:
            self._handle = None
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(self._handle)
        except Exception:
            pass
        finally:
            self._handle = None


def read_watcher_status(pid_path: Path) -> dict[str, Any] | None:
    """Return watcher PID metadata if and only if the recorded PID is alive."""
    if not pid_path.is_file():
        return None
    try:
        data = json.loads(pid_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return None
    if not is_pid_alive(pid):
        return None
    return data


class SingleInstanceLock:
    """Non-blocking cross-platform file lock with JSON PID metadata."""

    def __init__(
        self,
        lock_path: Path,
        pid_path: Path,
        tasks_root: Path | None = None,
    ) -> None:
        self.lock_path = Path(lock_path)
        self.pid_path = Path(pid_path)
        self.tasks_root = Path(tasks_root) if tasks_root is not None else self.lock_path.parent
        self._fd: int | None = None
        self._acquired: bool = False

    @property
    def acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> bool:
        """Attempt to acquire the lock without blocking. Returns True on success."""
        if self._acquired:
            return True

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.pid_path.parent.mkdir(parents=True, exist_ok=True)

        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError:
                    os.close(fd)
                    return False
            else:
                import fcntl

                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    os.close(fd)
                    return False
        except BaseException:
            os.close(fd)
            raise

        self._fd = fd
        self._acquired = True
        self._write_pid_metadata()
        return True

    def _write_pid_metadata(self) -> None:
        payload = {
            "pid": os.getpid(),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "python": sys.executable,
            "tasks_root": str(self.tasks_root.resolve()),
            "platform": platform.platform(),
        }
        tmp_path = self.pid_path.with_suffix(self.pid_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, self.pid_path)

    def release(self) -> None:
        """Release the lock and remove PID metadata if owned by this instance."""
        if not self._acquired:
            return

        try:
            if self.pid_path.is_file():
                try:
                    existing = json.loads(self.pid_path.read_text(encoding="utf-8"))
                    if isinstance(existing, dict) and existing.get("pid") == os.getpid():
                        self.pid_path.unlink(missing_ok=True)
                except (OSError, json.JSONDecodeError, ValueError):
                    self.pid_path.unlink(missing_ok=True)
        finally:
            fd = self._fd
            self._fd = None
            self._acquired = False
            if fd is not None:
                try:
                    if os.name == "nt":
                        import msvcrt

                        try:
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
                    else:
                        import fcntl

                        try:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                finally:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def __enter__(self) -> SingleInstanceLock:
        if not self.acquire():
            raise RuntimeError(f"Another watcher instance already holds lock: {self.lock_path}")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()
