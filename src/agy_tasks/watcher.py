"""Continuous and one-shot background task queue watcher."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from agy_tasks.locks import ChildProcessJob, SingleInstanceLock, is_pid_alive, kill_process_tree
from agy_tasks.parser import TaskSpec, generate_run_id, parse_task_file, slugify
from agy_tasks.paths import TaskPaths, resolve_tasks_dir
from agy_tasks.runners import build_invocation, build_worker_env

IGNORED_TASK_FILENAMES: frozenset[str] = frozenset({"readme.md"})
IGNORED_TASK_SUFFIXES: tuple[str, ...] = (".tmp.md", ".partial.md", ".result.md")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_CREATE_NEW_PROCESS_GROUP = (
    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) if os.name == "nt" else 0
)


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
    status: str  # "completed", "failed", or "cancelled"
    exit_code: int
    started_at: str
    finished_at: str
    duration_seconds: float
    workspace: WorkspaceInfo | None
    log_path: Path
    result_path: Path | None
    error: str | None = None


class ActiveWorkerRegistry:
    """Thread-safe tracker of active worker subprocesses and optional Windows Job Object."""

    def __init__(self, job: ChildProcessJob | None = None) -> None:
        self._lock = threading.Lock()
        self._procs: dict[int, subprocess.Popen[Any]] = {}
        self._job = job

    def register(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._procs[proc.pid] = proc
            if self._job is not None:
                self._job.assign(proc.pid)

    def unregister(self, pid: int) -> None:
        with self._lock:
            self._procs.pop(pid, None)

    def terminate_all(self, logger: logging.Logger | None = None) -> None:
        with self._lock:
            pids = list(self._procs.keys())
        for pid in pids:
            if logger is not None:
                logger.info("Stopping active worker process tree (PID %d)...", pid)
            kill_process_tree(pid, timeout=5.0)


def is_ignored_task_filename(name: str) -> bool:
    """Return True if a filename in the queue root should NOT be claimed as a task."""
    if not name or name.startswith((".", "_")):
        return True
    lower = name.lower()
    if lower in IGNORED_TASK_FILENAMES:
        return True
    if lower.endswith(IGNORED_TASK_SUFFIXES):
        return True
    return not lower.endswith(".md")


def configure_logging(paths: TaskPaths, verbose: bool = False) -> logging.Logger:
    """Configure watcher logger safely (including headless pythonw.exe where stdout is None)."""
    paths.logs.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("agy_tasks.watcher")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False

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
        if is_ignored_task_filename(entry.name):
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


def _worker_lease_path(claimed_path: Path) -> Path:
    return claimed_path.with_name(claimed_path.name + ".worker.json")


def _write_worker_lease(claimed_path: Path, pid: int, run_id: str, started_at: str) -> Path:
    lease_path = _worker_lease_path(claimed_path)
    payload = {
        "pid": pid,
        "run_id": run_id,
        "claimed_file": claimed_path.name,
        "started_at": started_at,
    }
    tmp = lease_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, lease_path)
    return lease_path


def cleanup_orphaned_workers(paths: TaskPaths, logger: logging.Logger | None = None) -> int:
    """Terminate any leftover worker process trees recorded in `processing/*.worker.json`."""
    if not paths.processing.is_dir():
        return 0

    terminated = 0
    for lease_file in sorted(paths.processing.glob("*.worker.json")):
        if not lease_file.is_file():
            continue
        pid: int | None = None
        try:
            data = json.loads(lease_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("pid"), int):
                pid = int(data["pid"])
        except (OSError, json.JSONDecodeError, ValueError):
            pid = None

        if pid is not None and is_pid_alive(pid):
            if logger is not None:
                logger.warning("Terminating orphaned worker process tree (PID %d)...", pid)
            if kill_process_tree(pid, timeout=5.0):
                terminated += 1
                lease_file.unlink(missing_ok=True)
            else:
                if logger is not None:
                    logger.error(
                        "Orphaned worker PID %d is still alive; keeping lease %s",
                        pid,
                        lease_file.name,
                    )
        else:
            lease_file.unlink(missing_ok=True)

    return terminated


def recover_orphans(paths: TaskPaths, logger: logging.Logger) -> int:
    """Terminate any lingering worker processes first, then move orphaned specs back to `root`."""
    if not paths.processing.is_dir():
        return 0

    cleanup_orphaned_workers(paths, logger=logger)

    recovered = 0
    for entry in sorted(paths.processing.iterdir()):
        if not entry.is_file() or entry.suffix.lower() != ".md":
            continue

        # Never re-queue a spec whose previous worker is still alive!
        lease_file = _worker_lease_path(entry)
        if lease_file.is_file():
            try:
                lease_data = json.loads(lease_file.read_text(encoding="utf-8"))
                lease_pid = lease_data.get("pid")
                if isinstance(lease_pid, int) and is_pid_alive(lease_pid):
                    logger.warning(
                        "Skipping recovery of %s because worker PID %d is still running.",
                        entry.name,
                        lease_pid,
                    )
                    continue
            except (OSError, json.JSONDecodeError, ValueError):
                pass
            lease_file.unlink(missing_ok=True)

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
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_CREATE_NO_WINDOW,
        check=False,
    )


def _cleanup_cancelled_workspace(workspace: WorkspaceInfo | None) -> None:
    """Best-effort cleanup of an interrupted task's workspace before re-queuing."""
    if workspace is None:
        return
    if workspace.mode == "git-worktree" and workspace.repo_path:
        _run_git(["worktree", "remove", "--force", str(workspace.run_dir)], cwd=workspace.repo_path)
        if workspace.branch_name:
            _run_git(["branch", "-D", workspace.branch_name], cwd=workspace.repo_path)
    elif workspace.run_dir.is_dir():
        shutil.rmtree(workspace.run_dir, ignore_errors=True)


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


def _archive_processed_spec(claimed_path: Path, dest_dir: Path, run_id: str) -> None:
    """Move a finished/failed task file from `processing/` into `completed/` or `failed/`."""
    if not claimed_path.exists():
        return
    dest_dir.mkdir(parents=True, exist_ok=True)
    archived = dest_dir / f"{run_id}.md"
    try:
        os.replace(claimed_path, archived)
    except OSError:
        claimed_path.unlink(missing_ok=True)


def _requeue_cancelled_spec(claimed_path: Path, paths: TaskPaths, original_name: str) -> None:
    """Return a cleanly cancelled task back to `paths.root` AFTER its worker tree has exited."""
    if not claimed_path.exists():
        return
    dest = paths.root / original_name
    counter = 1
    while dest.exists():
        stem = Path(original_name).stem
        suffix = Path(original_name).suffix or ".md"
        dest = paths.root / f"{stem}_requeued{counter}{suffix}"
        counter += 1
    try:
        os.replace(claimed_path, dest)
    except OSError:
        pass


def execute_task(
    claimed_path: Path,
    paths: TaskPaths,
    default_runner: str = "agy",
    logger: logging.Logger | None = None,
    *,
    default_skip_permissions: bool = False,
    stop_event: threading.Event | None = None,
    worker_registry: ActiveWorkerRegistry | None = None,
) -> TaskResult:
    """Parse, isolate, run, log, and report a single claimed task."""
    log = logger or logging.getLogger("agy_tasks.watcher")
    started_dt = datetime.now(timezone.utc)
    started_at = started_dt.isoformat()
    start_mono = time.monotonic()

    fallback_slug = slugify(claimed_path.stem)
    spec = TaskSpec(
        source_name=claimed_path.name,
        run_id=generate_run_id(fallback_slug),
        title=claimed_path.stem,
        body="",
        raw_content="",
        metadata={"runner": default_runner},
    )

    workspace: WorkspaceInfo | None = None
    log_path = paths.logs / f"{spec.run_id}.log"
    prompt_file: Path | None = None
    stdin_file: Path | None = None
    lease_file: Path | None = None
    exit_code = 1
    error_msg: str | None = None
    cancelled_by_stop = False

    try:
        # Parse inside `try:` so corrupt/undecodable specs fail cleanly to `failed/`
        # instead of getting stuck in `processing/` across restarts.
        spec = parse_task_file(claimed_path)
        if "runner" not in spec.metadata and "agent" not in spec.metadata and default_runner:
            spec.metadata["runner"] = default_runner
        if "skip_permissions" not in spec.metadata and default_skip_permissions:
            spec.metadata["skip_permissions"] = True

        workspace = prepare_workspace(spec, paths)
        log_path = paths.logs / f"{spec.run_id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        prompt = build_worker_prompt(spec, workspace, paths)
        prompt_file = paths.logs / f"{spec.run_id}.prompt.md"
        prompt_file.write_text(prompt, encoding="utf-8")

        extra_dirs: list[Path] = [workspace.run_dir]
        invocation = build_invocation(
            spec.runner,
            spec,
            prompt,
            extra_dirs=extra_dirs,
            prompt_file=prompt_file,
        )
        env = build_worker_env(spec, workspace.run_dir)

        if invocation.stdin_text is not None:
            stdin_file = paths.logs / f"{spec.run_id}.stdin"
            stdin_file.write_text(invocation.stdin_text, encoding="utf-8")

        log.info(
            "Starting task %s (runner=%s, mode=%s, cwd=%s)",
            spec.run_id,
            spec.runner,
            workspace.mode,
            workspace.run_dir,
        )

        popen_kwargs: dict[str, Any] = {
            "cwd": str(workspace.run_dir),
            "env": env,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        with log_path.open("w", encoding="utf-8", errors="replace") as log_file:
            log_file.write(f"=== agy-tasks run {spec.run_id} ===\n")
            log_file.write(f"Title: {spec.title}\n")
            log_file.write(f"Runner: {spec.runner}\n")
            log_file.write(f"CWD: {workspace.run_dir}\n")
            log_file.write(f"Started: {started_at}\n")
            log_file.write("=" * 40 + "\n\n")
            log_file.flush()

            stdin_fh = stdin_file.open("rb") if stdin_file is not None else None
            try:
                proc = subprocess.Popen(
                    invocation.argv,
                    stdin=stdin_fh if stdin_fh is not None else subprocess.DEVNULL,
                    stdout=log_file,
                    **popen_kwargs,
                )
            finally:
                if stdin_fh is not None:
                    stdin_fh.close()

            lease_file = _write_worker_lease(claimed_path, proc.pid, spec.run_id, started_at)
            if worker_registry is not None:
                worker_registry.register(proc)

            try:
                deadline = time.monotonic() + spec.timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        kill_process_tree(proc.pid, timeout=5.0)
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        exit_code = 124
                        error_msg = f"Task timed out after {spec.timeout} seconds."
                        log_file.write(f"\n\n[TIMEOUT] {error_msg}\n")
                        break

                    if stop_event is not None and stop_event.is_set():
                        cancelled_by_stop = True
                        kill_process_tree(proc.pid, timeout=5.0)
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        exit_code = 130
                        log_file.write("\n\n[STOPPED] Watcher shutdown requested; worker stopped.\n")
                        break

                    try:
                        exit_code = proc.wait(timeout=min(0.2, remaining))
                        if stop_event is not None and stop_event.is_set() and exit_code != 0:
                            cancelled_by_stop = True
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if worker_registry is not None:
                    worker_registry.unregister(proc.pid)
                if lease_file is not None:
                    lease_file.unlink(missing_ok=True)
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
    finally:
        if stdin_file is not None:
            stdin_file.unlink(missing_ok=True)
        if prompt_file is not None:
            prompt_file.unlink(missing_ok=True)

    finished_at = datetime.now(timezone.utc).isoformat()
    duration = time.monotonic() - start_mono

    if cancelled_by_stop:
        _cleanup_cancelled_workspace(workspace)
        _requeue_cancelled_spec(claimed_path, paths, spec.source_name)
        log.info(
            "Task %s stopped cleanly on watcher shutdown and returned to queue.",
            spec.run_id,
        )
        return TaskResult(
            spec=spec,
            status="cancelled",
            exit_code=exit_code,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration,
            workspace=workspace,
            log_path=log_path,
            result_path=None,
            error="Cancelled due to watcher shutdown",
        )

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

    _archive_processed_spec(claimed_path, dest_dir, spec.run_id)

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
    default_skip_permissions: bool = False,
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

    # Clear any stale graceful-stop sentinel left from an earlier stop call.
    paths.stop_file.unlink(missing_ok=True)

    stop_event = threading.Event()
    job = ChildProcessJob()
    job.open()
    registry = ActiveWorkerRegistry(job=job)

    def _request_shutdown(reason: str) -> None:
        if not stop_event.is_set():
            logger.info("Shutdown requested (%s); stopping active workers...", reason)
            stop_event.set()
            registry.terminate_all(logger=logger)

    def _handle_signal(signum: int, _frame: object) -> None:
        _request_shutdown(f"signal {signum}")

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
                if paths.stop_file.exists():
                    _request_shutdown("stop sentinel file")
                    break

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
                if available_slots > 0 and not stop_event.is_set():
                    pending = list_pending_tasks(paths)
                    for task_file in pending[:available_slots]:
                        if stop_event.is_set() or paths.stop_file.exists():
                            _request_shutdown("stop sentinel file")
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
                            default_skip_permissions=default_skip_permissions,
                            stop_event=stop_event,
                            worker_registry=registry,
                        )
                        active[future] = claimed

                if once:
                    if not active and not list_pending_tasks(paths):
                        break
                    time.sleep(min(poll_interval, 0.1))
                    continue

                # Sleep in short slices so `.watcher.stop` is noticed within <=200ms on Windows
                wait_remaining = max(0.1, poll_interval)
                while wait_remaining > 0 and not stop_event.is_set():
                    if paths.stop_file.exists():
                        _request_shutdown("stop sentinel file")
                        break
                    step = min(0.2, wait_remaining)
                    stop_event.wait(timeout=step)
                    wait_remaining -= step

            registry.terminate_all(logger=logger)
            for fut in list(active):
                try:
                    fut.result()
                except Exception:
                    logger.exception("Unhandled error while draining task future")
    finally:
        paths.stop_file.unlink(missing_ok=True)
        job.close()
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
        "--skip-permissions",
        action="store_true",
        help="Opt in to skipping runner permission prompts when not set in task frontmatter.",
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
        default_skip_permissions=args.skip_permissions,
        verbose=args.verbose,
    )


if __name__ == "__main__":
    sys.exit(main())
