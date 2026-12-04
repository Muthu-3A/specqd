"""Cross-platform binary resolution, runner registry, and sanitized worker environment builder."""

from __future__ import annotations

import os
import re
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

# Minimal OS/runtime environment allowlist forwarded to workers by default.
# API keys, tokens, cloud credentials, and arbitrary user shell secrets are NEVER
# forwarded unless explicitly listed in a task's `pass_env` frontmatter.
SAFE_ENV_VARS: frozenset[str] = frozenset(
    {
        # POSIX & cross-platform essentials
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "COLORTERM",
        "NO_COLOR",
        "TZ",
        "TMPDIR",
        "TMP",
        "TEMP",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        # TLS / CA bundle paths
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        # Windows system essentials (matched case-insensitively)
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "OS",
        "USERNAME",
    }
)

STDIN_PROMPT_INSTRUCTION = "Execute the complete task specification provided on stdin."
MAX_INLINE_PROMPT_CHARS = 20_000
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CMD_META_CHARS = frozenset("&|<>^%")

RunnerBuilder = Callable[[TaskSpec, str, list[Path]], list[str]]


@dataclass(frozen=True)
class RunnerInvocation:
    """Complete subprocess command and optional stdin payload for a worker run."""

    argv: list[str]
    stdin_text: str | None = None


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


def _is_windows_batch_shim(binary: Path) -> bool:
    return os.name == "nt" and binary.suffix.lower() in (".cmd", ".bat")


def _validate_cli_value(label: str, value: str, *, batch_shim: bool = False) -> str:
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError(f"Invalid {label}: control characters and newlines are not allowed.")
    if batch_shim and any(ch in _CMD_META_CHARS for ch in value):
        raise ValueError(
            f"Invalid {label} for Windows .cmd/.bat runner: cmd.exe metacharacters "
            f"({''.join(sorted(_CMD_META_CHARS))}) are not allowed."
        )
    return value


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
    """Construct a minimal, secret-scrubbed subprocess environment for an isolated worker.

    Only safe OS/system environment variables (`SAFE_ENV_VARS`) are inherited by default.
    Additional variables must be explicitly opted into via `pass_env` in task frontmatter,
    and parent Antigravity IDE session variables (`STRIPPED_ENV_VARS`) are always blocked.
    """
    source = os.environ if base_env is None else base_env
    stripped_upper = {name.upper() for name in STRIPPED_ENV_VARS}

    env: dict[str, str] = {}
    upper_to_source_key: dict[str, str] = {}

    for key, value in source.items():
        key_upper = key.upper()
        upper_to_source_key.setdefault(key_upper, key)
        if key_upper in stripped_upper:
            continue
        if key_upper in SAFE_ENV_VARS:
            env[key] = value

    for requested in spec.pass_env:
        if not _ENV_NAME_RE.match(requested):
            raise ValueError(f"Invalid environment variable name in pass_env: {requested!r}")
        if requested.upper() in stripped_upper:
            continue
        if requested in source:
            env[requested] = source[requested]
        elif os.name == "nt" and requested.upper() in upper_to_source_key:
            orig_key = upper_to_source_key[requested.upper()]
            env[orig_key] = source[orig_key]

    env["GEMINI_TASK_WORKER"] = "1"
    env["GEMINI_TASK_ID"] = spec.run_id
    env["GEMINI_TASK_RUN_DIR"] = str(Path(run_dir).resolve())
    return env


def _deduplicate_dirs(spec: TaskSpec, extra_dirs: list[Path], *, batch_shim: bool = False) -> list[str]:
    """Expand, resolve, and deduplicate additional directories preserving order."""
    seen_dirs: set[str] = set()
    result: list[str] = []
    for raw_dir in spec.add_dirs:
        dir_str = _validate_cli_value(
            "add_dirs entry",
            str(Path(raw_dir).expanduser().resolve()),
            batch_shim=batch_shim,
        )
        if dir_str not in seen_dirs:
            seen_dirs.add(dir_str)
            result.append(dir_str)
    for extra in extra_dirs:
        dir_str = _validate_cli_value(
            "extra_dirs entry",
            str(Path(extra).expanduser().resolve()),
            batch_shim=batch_shim,
        )
        if dir_str not in seen_dirs:
            seen_dirs.add(dir_str)
            result.append(dir_str)
    return result


def _build_agy_invocation(
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path],
    prompt_file: Path | None = None,
) -> RunnerInvocation:
    """Build the headless Antigravity (`agy`) CLI invocation."""
    binary = resolve_binary(["agy"], env_var="AGY_BIN")
    batch_shim = _is_windows_batch_shim(binary)
    cmd: list[str] = [str(binary)]

    if spec.skip_permissions:
        cmd.append("--dangerously-skip-permissions")

    if spec.disable_slash_commands:
        cmd.append("--disable-slash-commands")

    if spec.sandbox:
        cmd.append("--sandbox")

    if spec.model:
        cmd.extend(["--model", _validate_cli_value("model", spec.model, batch_shim=batch_shim)])

    if spec.effort:
        cmd.extend(["--effort", _validate_cli_value("effort", spec.effort, batch_shim=batch_shim)])

    dirs_to_add = list(extra_dirs)
    needs_file_prompt = (
        batch_shim and ("\n" in prompt or "\r" in prompt)
    ) or len(prompt) > MAX_INLINE_PROMPT_CHARS

    if needs_file_prompt and prompt_file is not None:
        resolved_pf = Path(prompt_file).expanduser().resolve()
        dirs_to_add.append(resolved_pf.parent)
        prompt_arg = (
            f"Read the complete task specification from {resolved_pf} and execute all instructions in it."
        )
        _validate_cli_value("prompt_file", prompt_arg, batch_shim=batch_shim)
    else:
        if batch_shim:
            _validate_cli_value("prompt", prompt, batch_shim=True)
        prompt_arg = prompt

    for dir_str in _deduplicate_dirs(spec, dirs_to_add, batch_shim=batch_shim):
        cmd.extend(["--add-dir", dir_str])

    cmd.append(f"-p={prompt_arg}")
    return RunnerInvocation(argv=cmd, stdin_text=None)


def _build_claude_invocation(
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path],
    _prompt_file: Path | None = None,
) -> RunnerInvocation:
    """Build the headless Claude Code (`claude`) CLI invocation using stdin for prompt safety."""
    binary = resolve_binary(["claude"], env_var="CLAUDE_BIN")
    batch_shim = _is_windows_batch_shim(binary)
    cmd: list[str] = [str(binary), "-p", STDIN_PROMPT_INSTRUCTION]

    if spec.skip_permissions:
        cmd.append("--dangerously-skip-permissions")

    if spec.model:
        cmd.extend(["--model", _validate_cli_value("model", spec.model, batch_shim=batch_shim)])

    if spec.effort:
        cmd.extend(["--effort", _validate_cli_value("effort", spec.effort, batch_shim=batch_shim)])

    for dir_str in _deduplicate_dirs(spec, extra_dirs, batch_shim=batch_shim):
        cmd.extend(["--add-dir", dir_str])

    return RunnerInvocation(argv=cmd, stdin_text=prompt)


def _build_codex_invocation(
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path],
    _prompt_file: Path | None = None,
) -> RunnerInvocation:
    """Build the headless OpenAI Codex (`codex exec -`) invocation reading prompt from stdin."""
    binary = resolve_binary(["codex"], env_var="CODEX_BIN")
    batch_shim = _is_windows_batch_shim(binary)
    cmd: list[str] = [str(binary), "exec"]

    if spec.sandbox:
        cmd.extend(["--sandbox", "workspace-write"])
    elif spec.skip_permissions:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")

    if spec.model:
        cmd.extend(["--model", _validate_cli_value("model", spec.model, batch_shim=batch_shim)])

    for dir_str in _deduplicate_dirs(spec, extra_dirs, batch_shim=batch_shim):
        cmd.extend(["--add-dir", dir_str])

    cmd.append("-")
    return RunnerInvocation(argv=cmd, stdin_text=prompt)


def _build_gemini_invocation(
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path],
    _prompt_file: Path | None = None,
) -> RunnerInvocation:
    """Build the headless Gemini CLI (`gemini`) invocation delivering the spec via stdin."""
    binary = resolve_binary(["gemini"], env_var="GEMINI_BIN")
    batch_shim = _is_windows_batch_shim(binary)
    cmd: list[str] = [str(binary)]

    if spec.skip_permissions:
        cmd.append("--yolo")

    if spec.sandbox:
        cmd.append("--sandbox")

    if spec.model:
        cmd.extend(["--model", _validate_cli_value("model", spec.model, batch_shim=batch_shim)])

    for dir_str in _deduplicate_dirs(spec, extra_dirs, batch_shim=batch_shim):
        cmd.extend(["--include-directories", dir_str])

    cmd.extend(["-p", STDIN_PROMPT_INSTRUCTION])
    return RunnerInvocation(argv=cmd, stdin_text=prompt)


def _build_agy_command(spec: TaskSpec, prompt: str, extra_dirs: list[Path]) -> list[str]:
    return _build_agy_invocation(spec, prompt, extra_dirs).argv


def _build_claude_command(spec: TaskSpec, prompt: str, extra_dirs: list[Path]) -> list[str]:
    return _build_claude_invocation(spec, prompt, extra_dirs).argv


def _build_codex_command(spec: TaskSpec, prompt: str, extra_dirs: list[Path]) -> list[str]:
    return _build_codex_invocation(spec, prompt, extra_dirs).argv


def _build_gemini_command(spec: TaskSpec, prompt: str, extra_dirs: list[Path]) -> list[str]:
    return _build_gemini_invocation(spec, prompt, extra_dirs).argv


_INVOCATION_BUILDERS: dict[
    str, Callable[[TaskSpec, str, list[Path], Path | None], RunnerInvocation]
] = {
    "agy": _build_agy_invocation,
    "claude": _build_claude_invocation,
    "codex": _build_codex_invocation,
    "gemini": _build_gemini_invocation,
}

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
    """Register or override a custom runner adapter by name."""
    key = name.strip().lower()
    RUNNERS[key] = builder
    _INVOCATION_BUILDERS.pop(key, None)
    RUNNER_SPECS[key] = RunnerSpec(name=key, builder=builder, description=description)


def build_invocation(
    runner_name: str,
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path] | None = None,
    prompt_file: Path | None = None,
) -> RunnerInvocation:
    """Build both argv and optional stdin payload for a runner execution."""
    key = runner_name.strip().lower()
    dirs = list(extra_dirs or [])

    inv_builder = _INVOCATION_BUILDERS.get(key)
    if inv_builder is not None and RUNNERS.get(key) in (
        _build_agy_command,
        _build_claude_command,
        _build_codex_command,
        _build_gemini_command,
    ):
        return inv_builder(spec, prompt, dirs, prompt_file)

    builder = RUNNERS.get(key)
    if builder is None:
        available = ", ".join(sorted(RUNNERS))
        raise ValueError(
            f"Unknown runner {runner_name!r}. Available runners: {available}"
        )
    argv = builder(spec, prompt, dirs)
    return RunnerInvocation(argv=argv, stdin_text=None)


def build_command(
    runner_name: str,
    spec: TaskSpec,
    prompt: str,
    extra_dirs: list[Path] | None = None,
) -> list[str]:
    """Dispatch command construction to the registered runner adapter."""
    return build_invocation(runner_name, spec, prompt, extra_dirs=extra_dirs).argv
