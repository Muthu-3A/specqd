"""Filesystem path layout for the specqd queue."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def default_tasks_root() -> Path:
    """Return the default tasks directory, honoring SPECQD_DIR (or legacy AGY_TASKS_DIR)."""
    env_dir = os.environ.get("SPECQD_DIR") or os.environ.get("AGY_TASKS_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".specqd" / "tasks").expanduser().resolve()


def resolve_tasks_dir(tasks_dir: str | Path | None = None) -> Path:
    """Resolve an explicit tasks_dir override or fall back to default_tasks_root()."""
    if tasks_dir is None:
        return default_tasks_root()
    return Path(tasks_dir).expanduser().resolve()


@dataclass(frozen=True)
class TaskPaths:
    """Canonical directory and control-file paths for a specqd queue."""

    root: Path = field(default_factory=default_tasks_root)

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", Path(self.root).expanduser().resolve())

    @property
    def processing(self) -> Path:
        return self.root / "processing"

    @property
    def completed(self) -> Path:
        return self.root / "completed"

    @property
    def failed(self) -> Path:
        return self.root / "failed"

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def lock_file(self) -> Path:
        return self.root / ".watcher.lock"

    @property
    def pid_file(self) -> Path:
        return self.root / ".watcher.pid"

    @property
    def stop_file(self) -> Path:
        return self.root / ".watcher.stop"

    @property
    def watcher_log(self) -> Path:
        return self.logs / "watcher.log"

    @property
    def readme_file(self) -> Path:
        return self.root / "README.md"

    def ensure_dirs(self) -> None:
        """Create the queue root and all required subdirectories."""
        for directory in (
            self.root,
            self.processing,
            self.completed,
            self.failed,
            self.runs,
            self.logs,
        ):
            directory.mkdir(parents=True, exist_ok=True)
