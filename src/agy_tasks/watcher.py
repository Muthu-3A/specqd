"""Continuous and one-shot background task queue watcher."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from agy_tasks.locks import SingleInstanceLock
from agy_tasks.parser import TaskSpec, parse_task_file
from agy_tasks.paths import TaskPaths, resolve_tasks_dir
from agy_tasks.runners import build_command, build_worker_env

IGNORED_TASK_FILENAMES: frozenset[str] = frozenset({"readme.md"})


@dataclass
class WorkspaceInfo:
    """Metadata describing the prepared isolated workspace for a task."""

    run_dir: Path
    mode: str  # "git-worktree" or "standalone"
    repo_path: Path | None = None
    branch_name: str | None = None


@dataclass
class TaskResult:
    """Outcome of executing a single task."""

    spec: TaskSpec
    status: str  # "completed" or "failed"
    exit_code: int
    started_at: str
    finished_at: str
    duration_seconds: float
    workspace: WorkspaceInfo | None
    log_path: Path
    result_path: Path
    error: str | None = None


def configure_logging(paths: TaskPaths, verbose: bool = False) -> logging.Logger:
    """Configure watcher logger safely (including headless pythonw.exe where stdout is None)."""
    paths.logs.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("agy_tasks.watcher")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False

    # Avoid duplicate handlers if invoked multiple times in-process (e.g. tests).
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.FileHandler(paths.watcher_log, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if sys.stdout is not None:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

    return logger


def list_pending_tasks(paths: TaskPaths) -> list[Path]:
    """Return sorted pending `.md` task files in `paths.root`."""
    if not paths.root.is_dir():
        return []
    pending: list[Path] = []
    for entry in paths.root.iterdir():
        if not entry.is_file():
            continue
        if entry.name.startswith("."):
            continue
        if entry.suffix.lower() != ".md":
            continue
        if entry.name.lower() in IGNORED_TASK_FILENAMES:
            continue
        pending.append(entry)
    pending.sort(key=lambda p: (p.stat().st_mtime, p.name))
    return pending


def wait_until_file_ready(
    path: Path,
    settle_seconds: float = 0.2,
    max_wait_seconds: float = 5.0,
) -> bool:
    """Wait briefly until a task file stops changing size/mtime and is readable."""
    deadline = time.monotonic() + max_wait_seconds
    prev_sig: tuple[int, int] | None = None

    while time.monotonic() <= deadline:
        if not path.is_file():
            return False
        try:
            stat = path.stat()
            sig = (stat.st_size, stat.st_mtime_ns)
            if prev_sig is not None and sig == prev_sig:
                with path.open("rb") as fh:
                    fh.read(1)
                return True
            prev_sig = sig
        except OSError:
            prev_sig = None
        time.sleep(min(settle_seconds, 0.25))

    return path.is_file()


def recover_orphans(paths: TaskPaths, logger: logging.Logger) -> int:
    """Move any orphaned `.md` files left in `processing/` back to `root`."""
    recovered = 0
    if not paths.processing.is_dir():
        return 0

    for entry in sorted(paths.processing.iterdir()):
        if not entry.is_file() or entry.suffix.lower() != ".md":
            continue
        dest = paths.root / entry.name
        if dest.exists():
            stem = entry.stem
            suffix = entry.suffix
            counter = 1
            while dest.exists():
                dest = paths.root / f"{stem}_recovered{counter}{suffix}"
                counter += 1
        try:
            os.replace(entry, dest)
            recovered += 1
            logger.warning("Recovered orphaned task %s -> %s", entry.name, dest.name)
        except OSError as exc:
            logger.error("Failed to recover orphaned task %s: %s", entry, exc)
    return recovered


def claim_task(src: Path, paths: TaskPaths) -> Path | None:
    """Atomically move a pending task file into `processing/`."""
    paths.processing.mkdir(parents=True, exist_ok=True)
    dest = paths.processing / src.name
    if dest.exists():
        stamp = datetime.now().strftime("%H%M%S%f")
        dest = paths.processing / f"{src.stem}_{stamp}{src.suffix}"
    try:
        os.replace(src, dest)
        return dest
    except FileNotFoundError:
        return None
    except OSError:
        return None


def _ensure_unique_run_id(spec: TaskSpec, paths: TaskPaths) -> str:
    """Guarantee a unique run_id so concurrent tasks never collide on `runs/<run_id>`."""
    candidate = spec.run_id
    counter = 2
    while (paths.runs / candidate).exists() or (paths.logs / f"{candidate}.log").exists():
        candidate = f"{spec.run_id}-{counter}"
        counter += 1
    spec.run_id = candidate
    return candidate


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def prepare_workspace(spec: TaskSpec, paths: TaskPaths) -> WorkspaceInfo:
    """Prepare an isolated working directory for a task (git worktree or standalone)."""
    paths.runs.mkdir(parents=True, exist_ok=True)
    _ensure_unique_run_id(spec, paths)
    run_dir = paths.runs / spec.run_id

    if spec.repo:
        repo_path = Path(spec.repo).expanduser().resolve()
        if not repo_path.is_dir():
            raise RuntimeError(f"Configured repo directory does not exist: {repo_path}")

        check = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=repo_path)
        if check.returncode != 0 or check.stdout.strip().lower() != "true":
            raise RuntimeError(
                f"Configured repo is not a valid git repository: {repo_path} "
                f"({check.stderr.strip() or check.stdout.strip()})"
            )

        branch_name = f"task/{spec.run_id}"
        add_res = _run_git(
            ["worktree", "add", "-b", branch_name, str(run_dir), spec.base_ref],
            cwd=repo_path,
        )
        if add_res.returncode != 0:
            raise RuntimeError(
                f"git worktree add failed for {repo_path} at {spec.base_ref}: "
                f"{add_res.stderr.strip() or add_res.stdout.strip()}"
            )

        return WorkspaceInfo(
            run_dir=run_dir,
            mode="git-worktree",
            repo_path=repo_path,
            branch_name=branch_name,
        )

    run_dir.mkdir(parents=True, exist_ok=True)
    init_res = _run_git(["init", "-q"], cwd=run_dir)
    if init_res.returncode != 0:
        raise RuntimeError(
            f"git init failed in {run_dir}: {init_res.stderr.strip() or init_res.stdout.strip()}"
        )

    (run_dir / "TASK_SPEC.md").write_text(spec.raw_content, encoding="utf-8")
    return WorkspaceInfo(run_dir=run_dir, mode="standalone")


def build_worker_prompt(spec: TaskSpec, workspace: WorkspaceInfo, paths: TaskPaths) -> str:
    """Build the headless prompt passed to the worker runner."""
    if workspace.mode == "git-worktree" and workspace.repo_path and workspace.branch_name:
        isolation_desc = f"git-worktree ({workspace.repo_path} @ {workspace.branch_name})"
    else:
        isolation_desc = "standalone (isolated git-init directory)"

    return (
        f"You are an autonomous headless worker executing task `{spec.run_id}`.\n"
        f"- Task Title: {spec.title}\n"
        f"- Isolated Working Directory: {workspace.run_dir}\n"
        f"- Isolation Mode: {isolation_desc}\n"
        f"- IMPORTANT: Execute this task directly to completion. "
        f"Do NOT delegate or write new specs into `{paths.root}`.\n"
        f"- Summarize all actions taken, files created/modified, and verification results "
        f"in your final output.\n\n"
        f"## Task Specification\n\n"
        f"{spec.body}\n"
    )


def _write_result_report(
    *,
    result_path: Path,
    spec: TaskSpec,
    status: str,
    exit_code: int,
    started_at: str,
    finished_at: str,
    duration_seconds: float,
    workspace: WorkspaceInfo | None,
    log_path: Path,
    output_tail: str,
    error: str | None = None,
) -> None:
    result_path.parent.mkdir(parents=True, exist_ok=True)
    ws_dir = str(workspace.run_dir) if workspace else "(not created)"
    ws_mode = workspace.mode if workspace else "none"
    branch_line = (
        f"- **Branch:** `{workspace.branch_name}`\n"
        if workspace and workspace.branch_name
        else ""
    )
    repo_line = (
        f"- **Repository:** `{workspace.repo_path}`\n"
        if workspace and workspace.repo_path
        else ""
    )
    error_section = f"\n## Error\n\n```\n{error}\n```\n" if error else ""

    content = (
        f"# Task Result: {spec.title}\n\n"
        f"- **Run ID:** `{spec.run_id}`\n"
        f"- **Source File:** `{spec.source_name}`\n"
        f"- **Runner:** `{spec.runner}`\n"
        f"- **Status:** `{status}`\n"
        f"- **Exit Code:** `{exit_code}`\n"
        f"- **Started At:** `{started_at}`\n"
        f"- **Finished At:** `{finished_at}`\n"
        f"- **Duration:** `{duration_seconds:.2f}s`\n"
        f"- **Workspace Mode:** `{ws_mode}`\n"
        f"- **Working Directory:** `{ws_dir}`\n"
        f"{repo_line}"
        f"{branch_line}"
        f"- **Log File:** `{log_path}`\n"
        f"{error_section}\n"
        f"## Output Tail\n\n"
        f"```\n{output_tail}\n```\n"
    )
    result_path.write_text(content, encoding="utf-8")


def _tail_text(path: Path, max_chars: int = 8000) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) <= max_chars:
        return text.strip()
    return "... (truncated) ...\n" + text[-max_chars:].strip()


def execute_task(
    claimed_path: Path,
    paths: TaskPaths,
    default_runner: str = "agy",
    logger: logging.Logger | None = None,
) -> TaskResult:
    """Parse, isolate, run, log, and report a single claimed task."""
    log = logger or logging.getLogger("agy_tasks.watcher")
    started_dt = datetime.now(timezone.utc)
    started_at = started_dt.isoformat()
    start_mono = time.monotonic()

    spec = parse_task_file(claimed_path)
    if "runner" not in spec.metadata and "agent" not in spec.metadata and default_runner:
        spec.metadata["runner"] = default_runner

    workspace: WorkspaceInfo | None = None
    log_path = paths.logs / f"{spec.run_id}.log"
    exit_code = 1
    error_msg: str | None = None

    try:
        workspace = prepare_workspace(spec, paths)
        log_path = paths.logs / f"{spec.run_id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        prompt = build_worker_prompt(spec, workspace, paths)
        extra_dirs: list[Path] = [workspace.run_dir]
        cmd = build_command(spec.runner, spec, prompt, extra_dirs=extra_dirs)
        env = build_worker_env(spec, workspace.run_dir)

        log.info(
            "Starting task %s (runner=%s, mode=%s, cwd=%s)",
            spec.run_id,
            spec.runner,
            workspace.mode,
            workspace.run_dir,
        )

        with log_path.open("w", encoding="utf-8", errors="replace") as log_file:
            log_file.write(f"=== agy-tasks run {spec.run_id} ===\n")
            log_file.write(f"Title: {spec.title}\n")
            log_file.write(f"Runner: {spec.runner}\n")
            log_file.write(f"CWD: {workspace.run_dir}\n")
            log_file.write(f"Started: {started_at}\n")
            log_file.write("=" * 40 + "\n\n")
            log_file.flush()

            proc = subprocess.Popen(
                cmd,
                cwd=str(workspace.run_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            try:
                exit_code = proc.wait(timeout=spec.timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                exit_code = 124
                error_msg = f"Task timed out after {spec.timeout} seconds."
                log_file.write(f"\n\n[TIMEOUT] {error_msg}\n")
    except Exception as exc:
        exit_code = 1
        error_msg = f"{type(exc).__name__}: {exc}"
        log.exception("Task %s failed during setup/execution", spec.run_id)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8", errors="replace") as log_file:
                log_file.write(f"\n[ERROR] {error_msg}\n")
        except OSError:
            pass

    finished_at = datetime.now(timezone.utc).isoformat()
    duration = time.monotonic() - start_mono
    status = "completed" if exit_code == 0 and error_msg is None else "failed"
    dest_dir = paths.completed if status == "completed" else paths.failed
    result_path = dest_dir / f"{spec.run_id}.result.md"

    _write_result_report(
        result_path=result_path,
        spec=spec,
        status=status,
        exit_code=exit_code,
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=duration,
        workspace=workspace,
        log_path=log_path,
        output_tail=_tail_text(log_path),
        error=error_msg,
    )

    try:
        claimed_path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not remove processed spec %s: %s", claimed_path, exc)

    log.info(
        "Finished task %s -> %s (exit=%d, duration=%.2fs)",
        spec.run_id,
        status,
        exit_code,
        duration,
    )

    return TaskResult(
        spec=spec,
        status=status,
        exit_code=exit_code,
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=duration,
        workspace=workspace,
        log_path=log_path,
        result_path=result_path,
        error=error_msg,
    )


def run_watcher(
    *,
    tasks_dir: str | Path | None = None,
    concurrency: int = 2,
    poll_interval: float = 1.5,
    once: bool = False,
    default_runner: str = "agy",
    verbose: bool = False,
    settle_seconds: float = 0.2,
) -> int:
    """Run the task watcher loop (or drain once if `once=True`)."""
    paths = TaskPaths(resolve_tasks_dir(tasks_dir))
    paths.ensure_dirs()
    logger = configure_logging(paths, verbose=verbose)

    lock = SingleInstanceLock(paths.lock_file, paths.pid_file, tasks_root=paths.root)
    if not lock.acquire():
        logger.error("Another watcher instance is already running for %s", paths.root)
        return 1

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Received signal %s; shutting down watcher...", signum)
        stop_event.set()

    # Only register signal handlers from the main thread.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)

    max_workers = max(1, int(concurrency))
    logger.info(
        "Watcher started (root=%s, concurrency=%d, poll_interval=%.2fs, once=%s, default_runner=%s)",
        paths.root,
        max_workers,
        poll_interval,
        once,
        default_runner,
    )

    try:
        recover_orphans(paths, logger)
        active: dict[Future[TaskResult], Path] = {}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            while not stop_event.is_set():
                # Harvest finished futures
                done_futures = [fut for fut in list(active) if fut.done()]
                for fut in done_futures:
                    active.pop(fut, None)
                    try:
                        fut.result()
                    except Exception:
                        logger.exception("Unhandled error in task worker future")

                # Claim new pending tasks up to available worker slots
                available_slots = max_workers - len(active)
                if available_slots > 0:
                    pending = list_pending_tasks(paths)
                    for task_file in pending[:available_slots]:
                        if stop_event.is_set():
                            break
                        if not wait_until_file_ready(
                            task_file, settle_seconds=settle_seconds
                        ):
                            continue
                        claimed = claim_task(task_file, paths)
                        if claimed is None:
                            continue
                        future = executor.submit(
                            execute_task,
                            claimed,
                            paths,
                            default_runner,
                            logger,
                        )
                        active[future] = claimed

                if once:
                    if not active and not list_pending_tasks(paths):
                        break
                    time.sleep(min(poll_interval, 0.1))
                    continue

                stop_event.wait(timeout=max(0.1, poll_interval))

            # Wait for in-flight tasks before releasing lock
            for fut in list(active):
                try:
                    fut.result()
                except Exception:
                    logger.exception("Unhandled error while draining task future")
    finally:
        lock.release()
        logger.info("Watcher stopped.")
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agy_tasks.watcher",
        description="Background task queue watcher for agy-tasks.",
    )
    parser.add_argument("--tasks-dir", default=None, help="Queue directory path.")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=2,
        help="Maximum concurrent tasks (default: 2).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.5,
        help="Polling interval in seconds (default: 1.5).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Drain currently pending tasks and exit.",
    )
    parser.add_argument(
        "--default-runner",
        default="agy",
        help="Default runner when not specified in task frontmatter (default: agy).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return run_watcher(
        tasks_dir=args.tasks_dir,
        concurrency=args.concurrency,
        poll_interval=args.poll_interval,
        once=args.once,
        default_runner=args.default_runner,
        verbose=args.verbose,
    )


if __name__ == "__main__":
    sys.exit(main())
