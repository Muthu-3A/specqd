"""Cross-platform single-instance locking and process liveness helpers."""

from __future__ import annotations

import json
import os
import platform
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Windows API constants used when os.name == "nt".
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_QUERY_INFORMATION = 0x0400
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5


def is_pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID is currently alive."""
    if not isinstance(pid, int) or pid <= 0:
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


def terminate_pid(pid: int, timeout: float = 5.0) -> bool:
    """Terminate a process cleanly across Windows and POSIX.

    Returns True if the process is no longer alive when this call returns.
    """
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
        time.sleep(0.1)

    if os.name != "nt" and is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        time.sleep(0.2)

    return not is_pid_alive(pid)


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
