"""Cross-platform OS boot/login service installer for agy-tasks.

Supports:
- Linux: systemd user service (~/.config/systemd/user/agy-tasks.service)
- macOS: launchd LaunchAgent (~/Library/LaunchAgents/com.agy-tasks.watcher.plist)
- Windows: Task Scheduler via schtasks (AgyTasksWatcher + .service_runner.pyw)
"""

from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from agy_tasks.paths import TaskPaths, resolve_tasks_dir

SYSTEMD_UNIT_NAME = "agy-tasks.service"
LAUNCHD_LABEL = "com.agy-tasks.watcher"
WINDOWS_TASK_NAME = "AgyTasksWatcher"
WINDOWS_RUNNER_FILENAME = ".service_runner.pyw"


def detect_platform() -> str:
    """Return normalized platform identifier: 'windows', 'macos', or 'linux'."""
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux") or os.name == "posix":
        return "linux"
    return sys.platform


def package_src_dir() -> Path:
    """Return the parent directory containing the `agy_tasks` package."""
    return Path(__file__).resolve().parent.parent


def resolve_python_executable(
    *,
    platform: str | None = None,
    prefer_windowless: bool = True,
) -> str:
    """Resolve the Python interpreter for background service execution.

    On Windows, prefers `pythonw.exe` adjacent to `sys.executable` when present
    and `prefer_windowless` is True, falling back to `sys.executable`.
    """
    target_platform = platform or detect_platform()
    exe = Path(sys.executable)
    if target_platform == "windows" and prefer_windowless:
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return str(exe)


def systemd_unit_path() -> Path:
    """Return the user systemd unit file path."""
    return Path.home() / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME


def launchd_plist_path() -> Path:
    """Return the user launchd LaunchAgent plist path."""
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def windows_runner_path(tasks_dir: Path) -> Path:
    """Return the Windows background launcher script path inside tasks_dir."""
    return Path(tasks_dir) / WINDOWS_RUNNER_FILENAME


def _systemd_quote(value: str) -> str:
    """Quote an argument for systemd ExecStart/Environment when needed."""
    if not value or any(ch.isspace() or ch in "\"'\\" for ch in value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def render_systemd_unit(
    python_exe: str | Path,
    tasks_dir: str | Path,
    concurrency: int,
    poll_interval: float,
    pythonpath: str | Path | None = None,
) -> str:
    """Render a systemd --user service unit file for the agy-tasks watcher."""
    tasks_str = str(tasks_dir)
    cmd_parts = [
        str(python_exe),
        "-m",
        "agy_tasks.watcher",
        "--tasks-dir",
        tasks_str,
        "--concurrency",
        str(int(concurrency)),
        "--poll-interval",
        str(float(poll_interval)),
    ]
    exec_start = " ".join(_systemd_quote(part) for part in cmd_parts)

    env_lines: list[str] = []
    if pythonpath:
        env_val = str(pythonpath).replace("\\", "\\\\").replace('"', '\\"')
        env_lines.append(f'Environment="PYTHONPATH={env_val}"')

    service_lines = [
        "Type=simple",
        f"WorkingDirectory={_systemd_quote(tasks_str)}",
        *env_lines,
        f"ExecStart={exec_start}",
        "Restart=always",
        "RestartSec=5",
    ]

    sections = [
        "[Unit]\n"
        "Description=agy-tasks Background Task Queue Watcher\n"
        "After=default.target",
        "[Service]\n" + "\n".join(service_lines),
        "[Install]\n"
        "WantedBy=default.target",
    ]
    return "\n\n".join(sections) + "\n"


def render_launchd_plist(
    python_exe: str | Path,
    tasks_dir: str | Path,
    concurrency: int,
    poll_interval: float,
    log_dir: str | Path,
    pythonpath: str | Path | None = None,
) -> bytes:
    """Render a macOS launchd LaunchAgent XML plist for the agy-tasks watcher."""
    log_root = Path(log_dir)
    payload: dict[str, object] = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [
            str(python_exe),
            "-m",
            "agy_tasks.watcher",
            "--tasks-dir",
            str(tasks_dir),
            "--concurrency",
            str(int(concurrency)),
            "--poll-interval",
            str(float(poll_interval)),
        ],
        "WorkingDirectory": str(tasks_dir),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_root / "launchd.stdout.log"),
        "StandardErrorPath": str(log_root / "launchd.stderr.log"),
    }
    if pythonpath:
        payload["EnvironmentVariables"] = {"PYTHONPATH": str(pythonpath)}

    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def render_windows_runner_script(
    tasks_dir: str | Path,
    concurrency: int,
    poll_interval: float,
    pythonpath: str | Path | None = None,
) -> str:
    """Render the `.service_runner.pyw` launcher script for Windows Task Scheduler."""
    lines = [
        '"""Auto-generated Windows background launcher for agy-tasks watcher."""',
        "",
        "import sys",
        "",
    ]
    if pythonpath:
        lines.extend(
            [
                f"_SRC_DIR = {str(pythonpath)!r}",
                "if _SRC_DIR not in sys.path:",
                "    sys.path.insert(0, _SRC_DIR)",
                "",
            ]
        )
    lines.extend(
        [
            "from agy_tasks.watcher import run_watcher",
            "",
            "",
            'if __name__ == "__main__":',
            "    sys.exit(",
            "        run_watcher(",
            f"            tasks_dir={str(tasks_dir)!r},",
            f"            concurrency={int(concurrency)!r},",
            f"            poll_interval={float(poll_interval)!r},",
            "        )",
            "    )",
            "",
        ]
    )
    return "\n".join(lines)


def build_windows_schtasks_create_cmd(
    pythonw_exe: str | Path,
    runner_script: str | Path,
    task_name: str = WINDOWS_TASK_NAME,
) -> list[str]:
    """Build the `schtasks /Create` command list for Windows logon startup."""
    task_run = f'"{pythonw_exe}" "{runner_script}"'
    return [
        "schtasks",
        "/Create",
        "/TN",
        task_name,
        "/SC",
        "ONLOGON",
        "/TR",
        task_run,
        "/F",
    ]


def _run_cmd(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _format_cmd_error(res: subprocess.CompletedProcess[str]) -> str:
    detail = (res.stderr or res.stdout or "").strip()
    return detail or f"exit code {res.returncode}"


# ---------------------------------------------------------------------------
# Linux (systemd --user) backend
# ---------------------------------------------------------------------------


def _linux_install(paths: TaskPaths, concurrency: int, poll_interval: float) -> int:
    paths.ensure_dirs()
    unit_file = systemd_unit_path()
    unit_file.parent.mkdir(parents=True, exist_ok=True)

    python_exe = resolve_python_executable(platform="linux", prefer_windowless=False)
    unit_content = render_systemd_unit(
        python_exe=python_exe,
        tasks_dir=paths.root,
        concurrency=concurrency,
        poll_interval=poll_interval,
        pythonpath=package_src_dir(),
    )
    unit_file.write_text(unit_content, encoding="utf-8")

    reload_res = _run_cmd(["systemctl", "--user", "daemon-reload"])
    if reload_res.returncode != 0:
        print(
            f"Failed to reload systemd user daemon: {_format_cmd_error(reload_res)}",
            file=sys.stderr,
        )
        return 1

    enable_res = _run_cmd(["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT_NAME])
    if enable_res.returncode != 0:
        print(
            f"Failed to enable/start {SYSTEMD_UNIT_NAME}: {_format_cmd_error(enable_res)}",
            file=sys.stderr,
        )
        return 1

    print(f"Installed and started systemd user service: {unit_file}")
    return 0


def _linux_uninstall() -> int:
    unit_file = systemd_unit_path()
    _run_cmd(["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT_NAME])
    unit_file.unlink(missing_ok=True)
    _run_cmd(["systemctl", "--user", "daemon-reload"])
    print(f"Uninstalled systemd user service: {SYSTEMD_UNIT_NAME}")
    return 0


def _linux_status() -> int:
    unit_file = systemd_unit_path()
    exists = unit_file.is_file()
    active_res = _run_cmd(["systemctl", "--user", "is-active", SYSTEMD_UNIT_NAME])
    state_text = (active_res.stdout or active_res.stderr or "").strip() or (
        "active" if active_res.returncode == 0 else "inactive"
    )
    install_state = "INSTALLED" if exists else "NOT INSTALLED"
    print(f"Service: {SYSTEMD_UNIT_NAME} (linux/systemd)")
    print(f"Status: {install_state} ({state_text})")
    print(f"Unit file: {unit_file}")
    return 0


# ---------------------------------------------------------------------------
# macOS (launchd) backend
# ---------------------------------------------------------------------------


def _macos_install(paths: TaskPaths, concurrency: int, poll_interval: float) -> int:
    paths.ensure_dirs()
    plist_file = launchd_plist_path()
    plist_file.parent.mkdir(parents=True, exist_ok=True)

    python_exe = resolve_python_executable(platform="macos", prefer_windowless=False)
    plist_bytes = render_launchd_plist(
        python_exe=python_exe,
        tasks_dir=paths.root,
        concurrency=concurrency,
        poll_interval=poll_interval,
        log_dir=paths.logs,
        pythonpath=package_src_dir(),
    )
    plist_file.write_bytes(plist_bytes)

    # Unload any previous agent definition quietly before loading the new one.
    _run_cmd(["launchctl", "unload", "-w", str(plist_file)])

    load_res = _run_cmd(["launchctl", "load", "-w", str(plist_file)])
    if load_res.returncode != 0:
        print(
            f"Failed to load launchd agent {LAUNCHD_LABEL}: {_format_cmd_error(load_res)}",
            file=sys.stderr,
        )
        return 1

    print(f"Installed and loaded launchd agent: {plist_file}")
    return 0


def _macos_uninstall() -> int:
    plist_file = launchd_plist_path()
    if plist_file.exists():
        _run_cmd(["launchctl", "unload", "-w", str(plist_file)])
        plist_file.unlink(missing_ok=True)
    print(f"Uninstalled launchd agent: {LAUNCHD_LABEL}")
    return 0


def _macos_status() -> int:
    plist_file = launchd_plist_path()
    exists = plist_file.is_file()
    list_res = _run_cmd(["launchctl", "list", LAUNCHD_LABEL])
    loaded = list_res.returncode == 0
    install_state = "INSTALLED" if exists else "NOT INSTALLED"
    runtime_state = "loaded" if loaded else "not loaded"
    print(f"Service: {LAUNCHD_LABEL} (macos/launchd)")
    print(f"Status: {install_state} ({runtime_state})")
    print(f"Plist file: {plist_file}")
    return 0


# ---------------------------------------------------------------------------
# Windows (Task Scheduler / schtasks) backend
# ---------------------------------------------------------------------------


def _windows_install(paths: TaskPaths, concurrency: int, poll_interval: float) -> int:
    paths.ensure_dirs()
    runner_file = windows_runner_path(paths.root)
    runner_content = render_windows_runner_script(
        tasks_dir=paths.root,
        concurrency=concurrency,
        poll_interval=poll_interval,
        pythonpath=package_src_dir(),
    )
    runner_file.write_text(runner_content, encoding="utf-8")

    pythonw_exe = resolve_python_executable(platform="windows", prefer_windowless=True)
    cmd = build_windows_schtasks_create_cmd(
        pythonw_exe=pythonw_exe,
        runner_script=runner_file,
        task_name=WINDOWS_TASK_NAME,
    )
    res = _run_cmd(cmd)
    if res.returncode != 0:
        print(
            f"Failed to register Windows scheduled task {WINDOWS_TASK_NAME}: "
            f"{_format_cmd_error(res)}",
            file=sys.stderr,
        )
        return 1

    print(f"Installed Windows scheduled task: {WINDOWS_TASK_NAME}")
    print(f"Runner script: {runner_file}")
    return 0


def _windows_uninstall(paths: TaskPaths) -> int:
    _run_cmd(["schtasks", "/Delete", "/TN", WINDOWS_TASK_NAME, "/F"])
    runner_file = windows_runner_path(paths.root)
    runner_file.unlink(missing_ok=True)
    print(f"Uninstalled Windows scheduled task: {WINDOWS_TASK_NAME}")
    return 0


def _windows_status(paths: TaskPaths) -> int:
    res = _run_cmd(["schtasks", "/Query", "/TN", WINDOWS_TASK_NAME])
    state = "INSTALLED" if res.returncode == 0 else "NOT INSTALLED"
    runner_file = windows_runner_path(paths.root)
    print(f"Service: {WINDOWS_TASK_NAME} (windows/schtasks)")
    print(f"Status: {state}")
    print(f"Runner script: {runner_file}")
    return 0


# ---------------------------------------------------------------------------
# Public CLI entrypoint
# ---------------------------------------------------------------------------


def handle_service_command(args: argparse.Namespace) -> int:
    """Dispatch `agy-tasks service <install|uninstall|status>` for the host OS."""
    action = getattr(args, "service_action", None)
    tasks_dir = getattr(args, "tasks_dir", None)
    concurrency = int(getattr(args, "concurrency", 2))
    poll_interval = float(getattr(args, "poll_interval", 1.5))

    paths = TaskPaths(resolve_tasks_dir(tasks_dir))
    platform = detect_platform()

    if platform == "linux":
        if action == "install":
            return _linux_install(paths, concurrency, poll_interval)
        if action == "uninstall":
            return _linux_uninstall()
        if action == "status":
            return _linux_status()
    elif platform == "macos":
        if action == "install":
            return _macos_install(paths, concurrency, poll_interval)
        if action == "uninstall":
            return _macos_uninstall()
        if action == "status":
            return _macos_status()
    elif platform == "windows":
        if action == "install":
            return _windows_install(paths, concurrency, poll_interval)
        if action == "uninstall":
            return _windows_uninstall(paths)
        if action == "status":
            return _windows_status(paths)
    else:
        print(f"Unsupported platform for OS service management: {platform}", file=sys.stderr)
        return 1

    print(f"Unsupported service action: {action}", file=sys.stderr)
    return 1
