"""Cross-platform binary resolution, runner registry, and worker environment builder."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from agy_tasks.parser import TaskSpec

STRIPPED_ENV_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_PROJECT_ID",
)

RunnerBuilder = Callable[[TaskSpec, str, list[Path]], list[str]]


@dataclass(frozen=True)
class RunnerSpec:
    """Declarative metadata for a registered agent runner."""

    name: str
    builder: RunnerBuilder
    description: str = ""


def _candidate_variants(name: str) -> list[str]:
    """Expand binary name candidates for the current operating system."""
    if os.name != "nt":
        return [name]

    lower = name.lower()
    if lower.endswith((".exe", ".cmd", ".bat")):
        return [name]
    return [f"{name}.exe", f"{name}.cmd", f"{name}.bat", name]


def resolve_binary(candidates: list[str], env_var: str | None = None) -> Path:
    """Locate an executable across env override, ~/.gemini/bin, and PATH."""
    if env_var:
        override = os.environ.get(env_var)
        if override:
            override_path = Path(override).expanduser()
            if override_path.is_file():
                return override_path.resolve()
            found_override = shutil.which(override)
            if found_override:
                return Path(found_override).resolve()
            raise FileNotFoundError(
                f"Configured binary from {env_var}={override!r} was not found."
            )

    gemini_bin = Path.home() / ".gemini" / "bin"
    expanded: list[str] = []
    for candidate in candidates:
        for variant in _candidate_variants(candidate):
            if variant not in expanded:
                expanded.append(variant)

    # 1. Check ~/.gemini/bin first
    for variant in expanded:
        local_candidate = gemini_bin / variant
        if local_candidate.is_file():
            return local_candidate.resolve()

    # 2. Check PATH via shutil.which
    for variant in expanded:
        found = shutil.which(variant)
        if found:
            return Path(found).resolve()

    raise FileNotFoundError(
        f"Could not locate runner binary (tried: {', '.join(expanded)}). "
        f"Install it on PATH or set {env_var or 'the appropriate override env var'}."
    )


def build_worker_env(
    spec: TaskSpec,
    run_dir: Path,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct a clean subprocess environment for an isolated headless worker."""
    env = dict(os.environ if base_env is None else base_env)
    for var in STRIPPED_ENV_VARS:
        env.pop(var, None)

    env["GEMINI_TASK_WORKER"] = "1"
    env["GEMINI_TASK_ID"] = spec.run_id
    env["GEMINI_TASK_RUN_DIR"] = str(Path(run_dir).resolve())
    return env


def _build_agy_command(
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path],
) -> list[str]:
    """Build the headless Antigravity (`agy`) CLI invocation."""
    binary = resolve_binary(["agy"], env_var="AGY_BIN")
    cmd: list[str] = [str(binary)]

    skip_permissions = spec.metadata.get("skip_permissions", True)
    if skip_permissions is not False:
        cmd.append("--dangerously-skip-permissions")

    disable_slash = spec.metadata.get("disable_slash_commands", True)
    if disable_slash is not False:
        cmd.append("--disable-slash-commands")

    if spec.sandbox:
        cmd.append("--sandbox")

    if spec.model:
        cmd.extend(["--model", spec.model])

    if spec.effort:
        cmd.extend(["--effort", spec.effort])

    seen_dirs: set[str] = set()
    all_dirs: list[Path] = []
    for raw_dir in spec.add_dirs:
        all_dirs.append(Path(raw_dir).expanduser().resolve())
    for extra in extra_dirs:
        all_dirs.append(Path(extra).expanduser().resolve())

    for directory in all_dirs:
        dir_str = str(directory)
        if dir_str not in seen_dirs:
            seen_dirs.add(dir_str)
            cmd.extend(["--add-dir", dir_str])

    cmd.append(f"-p={prompt}")
    return cmd


RUNNERS: dict[str, RunnerBuilder] = {
    "agy": _build_agy_command,
}

RUNNER_SPECS: dict[str, RunnerSpec] = {
    "agy": RunnerSpec(
        name="agy",
        builder=_build_agy_command,
        description="Headless Antigravity CLI worker",
    ),
}


def register_runner(name: str, builder: RunnerBuilder, description: str = "") -> None:
    """Register or override a runner adapter by name."""
    key = name.strip().lower()
    RUNNERS[key] = builder
    RUNNER_SPECS[key] = RunnerSpec(name=key, builder=builder, description=description)


def build_command(
    runner_name: str,
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path] | None = None,
) -> list[str]:
    """Dispatch command construction to the registered runner adapter."""
    key = runner_name.strip().lower()
    builder = RUNNERS.get(key)
    if builder is None:
        available = ", ".join(sorted(RUNNERS))
        raise ValueError(
            f"Unknown runner {runner_name!r}. Available runners: {available}"
        )
    return builder(spec, prompt, list(extra_dirs or []))
