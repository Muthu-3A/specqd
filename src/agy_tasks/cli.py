"""Cross-platform CLI for managing the agy-tasks background queue."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from agy_tasks import __version__
from agy_tasks.locks import is_pid_alive, kill_process_tree, read_watcher_status
from agy_tasks.paths import TaskPaths, resolve_tasks_dir
from agy_tasks.runners import STRIPPED_ENV_VARS
from agy_tasks.templates import render_dispatcher_agents_md, render_tasks_readme_md
from agy_tasks.watcher import cleanup_orphaned_workers, list_pending_tasks, run_watcher


def _count_processing_files(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    return sum(
        1
        for entry in directory.iterdir()
        if entry.is_file()
        and not entry.name.startswith((".", "_"))
        and entry.suffix.lower() == ".md"
    )


def _count_result_files(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    return sum(
        1
        for entry in directory.iterdir()
        if entry.is_file()
        and not entry.name.startswith(".")
        and entry.name.lower().endswith(".result.md")
    )


def _queue_counts(paths: TaskPaths) -> dict[str, int]:
    return {
        "pending": len(list_pending_tasks(paths)),
        "processing": _count_processing_files(paths.processing),
        "completed": _count_result_files(paths.completed),
        "failed": _count_result_files(paths.failed),
    }


def _select_detached_python() -> str:
    """Return pythonw.exe on Windows when available, otherwise sys.executable."""
    exe = Path(sys.executable)
    if os.name == "nt":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return str(exe)


def _package_source_root() -> Path:
    """Return the parent directory containing the `agy_tasks` package (e.g. `src/`)."""
    return Path(__file__).resolve().parent.parent


def _build_daemon_env() -> dict[str, str]:
    env = dict(os.environ)
    for var in STRIPPED_ENV_VARS:
        env.pop(var, None)
    src_root = str(_package_source_root())
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    if src_root not in parts:
        parts.insert(0, src_root)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _spawn_detached_watcher(
    paths: TaskPaths,
    concurrency: int,
    poll_interval: float,
    default_runner: str = "agy",
    skip_permissions: bool = False,
    verbose: bool = False,
) -> subprocess.Popen[bytes]:
    python_bin = _select_detached_python()
    cmd = [
        python_bin,
        "-m",
        "agy_tasks.watcher",
        "--tasks-dir",
        str(paths.root),
        "--concurrency",
        str(concurrency),
        "--poll-interval",
        str(poll_interval),
        "--default-runner",
        default_runner,
    ]
    if skip_permissions:
        cmd.append("--skip-permissions")
    if verbose:
        cmd.append("--verbose")

    env = _build_daemon_env()
    popen_kwargs: dict[str, Any] = {
        "cwd": str(paths.root),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }

    if os.name == "nt":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        detached_process = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        create_new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = create_no_window | detached_process | create_new_group
    else:
        popen_kwargs["start_new_session"] = True

    return subprocess.Popen(cmd, **popen_kwargs)


def _cmd_init(args: argparse.Namespace) -> int:
    paths = TaskPaths(resolve_tasks_dir(args.tasks_dir))
    paths.ensure_dirs()

    if not paths.readme_file.exists() or args.force:
        paths.readme_file.write_text(render_tasks_readme_md(paths.root), encoding="utf-8")
        print(f"Wrote {paths.readme_file}")
    else:
        print(f"Kept existing {paths.readme_file} (use --force to overwrite)")

    if args.write_agents_md is not None:
        if args.write_agents_md == "":
            agents_path = (Path.home() / ".gemini" / "AGENTS.md").resolve()
        else:
            agents_path = Path(args.write_agents_md).expanduser().resolve()

        if agents_path.exists() and not args.force:
            print(f"Kept existing {agents_path} (use --force to overwrite)")
        else:
            agents_path.parent.mkdir(parents=True, exist_ok=True)
            agents_path.write_text(
                render_dispatcher_agents_md(Path.home(), paths.root),
                encoding="utf-8",
            )
            print(f"Wrote {agents_path}")

    print(f"Initialized agy-tasks queue at {paths.root}")
    return 0


def _cmd_start(args: argparse.Namespace) -> int:
    paths = TaskPaths(resolve_tasks_dir(args.tasks_dir))
    paths.ensure_dirs()

    existing = read_watcher_status(paths.pid_file)
    if existing is not None:
        print(
            f"Watcher is already RUNNING (PID {existing['pid']}) for {paths.root}\n"
            f"Log: {paths.watcher_log}"
        )
        return 0

    if args.foreground:
        return run_watcher(
            tasks_dir=paths.root,
            concurrency=args.concurrency,
            poll_interval=args.poll_interval,
            once=False,
            default_runner=args.default_runner,
            default_skip_permissions=args.skip_permissions,
            verbose=args.verbose,
        )

    proc = _spawn_detached_watcher(
        paths=paths,
        concurrency=args.concurrency,
        poll_interval=args.poll_interval,
        default_runner=args.default_runner,
        skip_permissions=args.skip_permissions,
        verbose=args.verbose,
    )

    deadline = time.monotonic() + 5.0
    status: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        status = read_watcher_status(paths.pid_file)
        if status is not None:
            break
        if proc.poll() is not None:
            break
        time.sleep(0.1)

    if status is not None:
        # Intentionally detached daemon: mark Popen returncode so Popen.__del__
        # does not emit a spurious ResourceWarning when `_cmd_start` returns.
        proc.returncode = 0
        print(
            f"Watcher started (PID {status['pid']})\n"
            f"Tasks dir: {paths.root}\n"
            f"Log: {paths.watcher_log}"
        )
        return 0

    print(
        f"Failed to confirm watcher startup (check log: {paths.watcher_log})",
        file=sys.stderr,
    )
    return 1


def _cmd_stop(args: argparse.Namespace) -> int:
    paths = TaskPaths(resolve_tasks_dir(args.tasks_dir))
    status = read_watcher_status(paths.pid_file)
    if status is None:
        cleanup_orphaned_workers(paths)
        paths.stop_file.unlink(missing_ok=True)
        if paths.pid_file.exists():
            paths.pid_file.unlink(missing_ok=True)
            print(f"Watcher is STOPPED (cleaned stale {paths.pid_file})")
        else:
            print("Watcher is already STOPPED.")
        return 0

    pid = int(status["pid"])
    paths.ensure_dirs()

    # 1. Request cooperative shutdown via `.watcher.stop` (works cleanly on Windows
    #    pythonw.exe as well as POSIX) and send SIGTERM on POSIX.
    try:
        paths.stop_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError:
        pass

    if os.name != "nt":
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    grace_deadline = time.monotonic() + 10.0
    while time.monotonic() < grace_deadline:
        if not is_pid_alive(pid):
            break
        time.sleep(0.1)

    # 2. Fall back to process-tree kill if the watcher did not exit gracefully in time.
    stopped = not is_pid_alive(pid) or kill_process_tree(pid, timeout=5.0)

    # 3. Ensure any orphaned worker subprocesses recorded in processing/*.worker.json
    #    are also terminated before returning so `restart` never runs duplicate tasks.
    cleanup_orphaned_workers(paths)
    paths.stop_file.unlink(missing_ok=True)

    if stopped:
        paths.pid_file.unlink(missing_ok=True)
        print(f"Stopped watcher (PID {pid}).")
        return 0

    print(f"Failed to stop watcher (PID {pid}).", file=sys.stderr)
    return 1


def _cmd_restart(args: argparse.Namespace) -> int:
    stop_rc = _cmd_stop(args)
    if stop_rc != 0:
        return stop_rc
    return _cmd_start(args)


def _cmd_status(args: argparse.Namespace) -> int:
    paths = TaskPaths(resolve_tasks_dir(args.tasks_dir))
    watcher = read_watcher_status(paths.pid_file)
    counts = _queue_counts(paths)
    running = watcher is not None

    payload: dict[str, Any] = {
        "status": "RUNNING" if running else "STOPPED",
        "running": running,
        "tasks_dir": str(paths.root),
        "log_file": str(paths.watcher_log),
        "watcher": watcher,
        "counts": counts,
    }

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    state = payload["status"]
    pid_info = f" (PID {watcher['pid']})" if watcher else ""
    print(f"Watcher: {state}{pid_info}")
    print(f"Tasks dir: {paths.root}")
    print(f"Log file: {paths.watcher_log}")
    print(
        "Queue: "
        f"pending={counts['pending']} "
        f"processing={counts['processing']} "
        f"completed={counts['completed']} "
        f"failed={counts['failed']}"
    )
    return 0


def _cmd_logs(args: argparse.Namespace) -> int:
    paths = TaskPaths(resolve_tasks_dir(args.tasks_dir))
    if not paths.watcher_log.is_file():
        print(f"No watcher log found at {paths.watcher_log}")
        return 0

    lines = paths.watcher_log.read_text(encoding="utf-8", errors="replace").splitlines()
    n = max(1, int(args.lines))
    for line in lines[-n:]:
        print(line)
    return 0


def _cmd_run_once(args: argparse.Namespace) -> int:
    return run_watcher(
        tasks_dir=args.tasks_dir,
        concurrency=args.concurrency,
        poll_interval=0.1,
        once=True,
        default_runner=args.default_runner,
        default_skip_permissions=args.skip_permissions,
        verbose=args.verbose,
    )


def _cmd_service(args: argparse.Namespace) -> int:
    try:
        from agy_tasks import service  # type: ignore[attr-defined]
    except ImportError:
        print(
            "OS service management (`agy_tasks.service`) is not yet installed in this build.",
            file=sys.stderr,
        )
        return 1

    handler = getattr(service, "handle_service_command", None)
    if not callable(handler):
        print(
            "OS service module does not expose `handle_service_command(args)`.",
            file=sys.stderr,
        )
        return 1

    return int(handler(args))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-tasks",
        description="Cross-platform background task queue watcher and CLI.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = subparsers.add_parser("init", help="Initialize queue directories and README.")
    p_init.add_argument("--tasks-dir", default=None, help="Queue directory path.")
    p_init.add_argument(
        "--write-agents-md",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Write dispatcher AGENTS.md (defaults to ~/.gemini/AGENTS.md).",
    )
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing README.md / AGENTS.md files.",
    )
    p_init.set_defaults(func=_cmd_init)

    # start
    p_start = subparsers.add_parser("start", help="Start the background watcher daemon.")
    p_start.add_argument("--tasks-dir", default=None, help="Queue directory path.")
    p_start.add_argument("--concurrency", type=int, default=2, help="Max concurrent tasks.")
    p_start.add_argument(
        "--poll-interval", type=float, default=1.5, help="Poll interval in seconds."
    )
    p_start.add_argument(
        "--default-runner", default="agy", help="Default runner for tasks without one."
    )
    p_start.add_argument(
        "--skip-permissions",
        action="store_true",
        help="Opt in to skipping runner permission prompts when not set in task frontmatter.",
    )
    p_start.add_argument(
        "--foreground",
        action="store_true",
        help="Run the watcher in the foreground instead of detaching.",
    )
    p_start.add_argument("--verbose", action="store_true", help="Enable verbose logging.")
    p_start.set_defaults(func=_cmd_start)

    # stop
    p_stop = subparsers.add_parser("stop", help="Stop the running background watcher.")
    p_stop.add_argument("--tasks-dir", default=None, help="Queue directory path.")
    p_stop.set_defaults(func=_cmd_stop)

    # restart
    p_restart = subparsers.add_parser("restart", help="Restart the background watcher.")
    p_restart.add_argument("--tasks-dir", default=None, help="Queue directory path.")
    p_restart.add_argument("--concurrency", type=int, default=2, help="Max concurrent tasks.")
    p_restart.add_argument(
        "--poll-interval", type=float, default=1.5, help="Poll interval in seconds."
    )
    p_restart.add_argument(
        "--default-runner", default="agy", help="Default runner for tasks without one."
    )
    p_restart.add_argument(
        "--skip-permissions",
        action="store_true",
        help="Opt in to skipping runner permission prompts when not set in task frontmatter.",
    )
    p_restart.add_argument("--foreground", action="store_true", help=argparse.SUPPRESS)
    p_restart.add_argument("--verbose", action="store_true", help="Enable verbose logging.")
    p_restart.set_defaults(func=_cmd_restart)

    # status
    p_status = subparsers.add_parser("status", help="Show daemon status and queue counts.")
    p_status.add_argument("--tasks-dir", default=None, help="Queue directory path.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.set_defaults(func=_cmd_status)

    # logs
    p_logs = subparsers.add_parser("logs", help="Tail watcher.log.")
    p_logs.add_argument("--tasks-dir", default=None, help="Queue directory path.")
    p_logs.add_argument(
        "-n",
        "--lines",
        type=int,
        default=50,
        help="Number of trailing lines to show (default: 50).",
    )
    p_logs.set_defaults(func=_cmd_logs)

    # run-once
    p_once = subparsers.add_parser(
        "run-once", help="Drain currently pending tasks in foreground and exit."
    )
    p_once.add_argument("--tasks-dir", default=None, help="Queue directory path.")
    p_once.add_argument("--concurrency", type=int, default=2, help="Max concurrent tasks.")
    p_once.add_argument(
        "--default-runner", default="agy", help="Default runner for tasks without one."
    )
    p_once.add_argument(
        "--skip-permissions",
        action="store_true",
        help="Opt in to skipping runner permission prompts when not set in task frontmatter.",
    )
    p_once.add_argument("--verbose", action="store_true", help="Enable verbose logging.")
    p_once.set_defaults(func=_cmd_run_once)

    # service
    p_service = subparsers.add_parser(
        "service", help="Install, uninstall, or inspect OS background service."
    )
    p_service.add_argument(
        "service_action",
        choices=("install", "uninstall", "status"),
        help="Service management action.",
    )
    p_service.add_argument("--tasks-dir", default=None, help="Queue directory path.")
    p_service.add_argument("--concurrency", type=int, default=2, help="Max concurrent tasks.")
    p_service.add_argument(
        "--poll-interval", type=float, default=1.5, help="Poll interval in seconds."
    )
    p_service.set_defaults(func=_cmd_service)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
