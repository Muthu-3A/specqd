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


def _deduplicate_dirs(spec: TaskSpec, extra_dirs: list[Path]) -> list[str]:
    """Expand, resolve, and deduplicate additional directories preserving order."""
    seen_dirs: set[str] = set()
    result: list[str] = []
    for raw_dir in spec.add_dirs:
        dir_str = str(Path(raw_dir).expanduser().resolve())
        if dir_str not in seen_dirs:
            seen_dirs.add(dir_str)
            result.append(dir_str)
    for extra in extra_dirs:
        dir_str = str(Path(extra).expanduser().resolve())
        if dir_str not in seen_dirs:
            seen_dirs.add(dir_str)
            result.append(dir_str)
    return result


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

    for dir_str in _deduplicate_dirs(spec, extra_dirs):
        cmd.extend(["--add-dir", dir_str])

    cmd.append(f"-p={prompt}")
    return cmd


def _build_claude_command(
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path],
) -> list[str]:
    """Build the headless Claude Code (`claude`) CLI invocation."""
    binary = resolve_binary(["claude"], env_var="CLAUDE_BIN")
    cmd: list[str] = [str(binary), "-p", prompt]

    if spec.metadata.get("skip_permissions", True) is not False:
        cmd.append("--dangerously-skip-permissions")

    if spec.model:
        cmd.extend(["--model", spec.model])

    if spec.effort:
        cmd.extend(["--effort", spec.effort])

    for dir_str in _deduplicate_dirs(spec, extra_dirs):
        cmd.extend(["--add-dir", dir_str])

    return cmd


def _build_codex_command(
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path],
) -> list[str]:
    """Build the headless OpenAI Codex (`codex exec`) CLI invocation."""
    binary = resolve_binary(["codex"], env_var="CODEX_BIN")
    cmd: list[str] = [str(binary), "exec"]

    if spec.sandbox:
        cmd.extend(["--sandbox", "workspace-write"])
    elif spec.metadata.get("skip_permissions", True) is not False:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")

    if spec.model:
        cmd.extend(["--model", spec.model])

    for dir_str in _deduplicate_dirs(spec, extra_dirs):
        cmd.extend(["--add-dir", dir_str])

    cmd.extend(["--", prompt])
    return cmd


def _build_gemini_command(
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path],
) -> list[str]:
    """Build the headless Gemini CLI (`gemini`) invocation."""
    binary = resolve_binary(["gemini"], env_var="GEMINI_BIN")
    cmd: list[str] = [str(binary)]

    if spec.metadata.get("skip_permissions", True) is not False:
        cmd.append("--yolo")

    if spec.sandbox:
        cmd.append("--sandbox")

    if spec.model:
        cmd.extend(["--model", spec.model])

    for dir_str in _deduplicate_dirs(spec, extra_dirs):
        cmd.extend(["--include-directories", dir_str])

    cmd.extend(["-p", prompt])
    return cmd


RUNNERS: dict[str, RunnerBuilder] = {
    "agy": _build_agy_command,
    "claude": _build_claude_command,
    "codex": _build_codex_command,
    "gemini": _build_gemini_command,
}

RUNNER_SPECS: dict[str, RunnerSpec] = {
    "agy": RunnerSpec(
        name="agy",
        builder=_build_agy_command,
        description="Headless Antigravity CLI worker",
    ),
    "claude": RunnerSpec(
        name="claude",
        builder=_build_claude_command,
        description="Headless Claude Code CLI worker",
    ),
    "codex": RunnerSpec(
        name="codex",
        builder=_build_codex_command,
        description="Headless OpenAI Codex CLI worker",
    ),
    "gemini": RunnerSpec(
        name="gemini",
        builder=_build_gemini_command,
        description="Headless Gemini CLI worker",
    ),
}


def list_runners() -> list[RunnerSpec]:
    """Return all registered runner specifications sorted by name."""
    return [RUNNER_SPECS[name] for name in sorted(RUNNER_SPECS) if name in RUNNERS]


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
