"""Comprehensive unit tests for specqd core package and CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from specqd import __version__
from specqd.cli import main as cli_main
from specqd.locks import SingleInstanceLock, is_pid_alive, read_watcher_status
from specqd.parser import (
    TaskSpec,
    _parse_yaml_fallback,
    parse_frontmatter,
    parse_task_file,
)
from specqd.paths import TaskPaths, default_tasks_root
from specqd.runners import (
    RUNNERS,
    STRIPPED_ENV_VARS,
    build_command,
    build_worker_env,
    register_runner,
    resolve_binary,
)
from specqd.watcher import prepare_workspace, run_watcher


class TestParser(unittest.TestCase):
    def test_parse_frontmatter_scalars_quotes_and_lists(self) -> None:
        raw = """---
title: "Build: Core Package"
id: wave1-core
runner: agy
timeout: 900
ratio: 0.75
sandbox: true
disabled: false
inline_list: [alpha, "beta, two", 'gamma']
add_dirs:
  - /tmp/one
  - "/tmp/two"
---

# Ignored Heading Because Title Is Set

Body content here.
"""
        meta, body = parse_frontmatter(raw)
        self.assertEqual(meta["title"], "Build: Core Package")
        self.assertEqual(meta["id"], "wave1-core")
        self.assertEqual(meta["runner"], "agy")
        self.assertEqual(meta["timeout"], 900)
        self.assertAlmostEqual(meta["ratio"], 0.75)
        self.assertIs(meta["sandbox"], True)
        self.assertIs(meta["disabled"], False)
        self.assertEqual(meta["inline_list"], ["alpha", "beta, two", "gamma"])
        self.assertEqual(meta["add_dirs"], ["/tmp/one", "/tmp/two"])
        self.assertIn("Body content here.", body)

    def test_zero_dep_fallback_parser_directly(self) -> None:
        yaml_text = """
# Comment line
title: 'Single ''Quoted'' Title'
timeout: 1200 # trailing comment
sandbox: yes
effort: high
add_dirs:
  - ./dir_a
  - ./dir_b
tags: [one, two, 3]
"""
        parsed = _parse_yaml_fallback(yaml_text)
        self.assertEqual(parsed["title"], "Single 'Quoted' Title")
        self.assertEqual(parsed["timeout"], 1200)
        self.assertIs(parsed["sandbox"], True)
        self.assertEqual(parsed["effort"], "high")
        self.assertEqual(parsed["add_dirs"], ["./dir_a", "./dir_b"])
        self.assertEqual(parsed["tags"], ["one", "two", 3])

    def test_parse_task_file_without_frontmatter_extracts_heading_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task_path = Path(tmp) / "fix-login.md"
            task_path.write_text("# Fix Login Flow\n\nDetails go here.\n", encoding="utf-8")

            spec = parse_task_file(task_path)
            self.assertEqual(spec.title, "Fix Login Flow")
            self.assertEqual(spec.slug, "fix-login")
            self.assertEqual(spec.runner, "agy")
            self.assertEqual(spec.base_ref, "HEAD")
            self.assertEqual(spec.timeout, 1800)
            self.assertFalse(spec.sandbox)
            self.assertIsNone(spec.repo)

    def test_parse_task_file_fallback_title_to_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task_path = Path(tmp) / "plain-spec.md"
            task_path.write_text("Just plain instructions without heading.\n", encoding="utf-8")

            spec = parse_task_file(task_path)
            self.assertEqual(spec.title, "plain-spec")
            self.assertEqual(spec.source_name, "plain-spec.md")


class TestLocksAndProcesses(unittest.TestCase):
    def test_is_pid_alive_current_and_bogus(self) -> None:
        self.assertTrue(is_pid_alive(os.getpid()))
        self.assertFalse(is_pid_alive(0))
        self.assertFalse(is_pid_alive(-42))
        self.assertFalse(is_pid_alive(999_999_999))

    def test_single_instance_lock_acquire_reject_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_path = root / ".watcher.lock"
            pid_path = root / ".watcher.pid"

            lock1 = SingleInstanceLock(lock_path, pid_path, tasks_root=root)
            lock2 = SingleInstanceLock(lock_path, pid_path, tasks_root=root)

            self.assertTrue(lock1.acquire())
            try:
                status = read_watcher_status(pid_path)
                self.assertIsNotNone(status)
                assert status is not None
                self.assertEqual(status["pid"], os.getpid())
                self.assertEqual(Path(status["tasks_root"]).resolve(), root.resolve())

                # Second instance must be rejected while lock1 is held
                self.assertFalse(lock2.acquire())
            finally:
                lock1.release()

            self.assertFalse(pid_path.exists())
            self.assertIsNone(read_watcher_status(pid_path))

            # After release, another instance can acquire cleanly
            self.assertTrue(lock2.acquire())
            lock2.release()


class TestRunners(unittest.TestCase):
    def test_worker_env_strips_parent_vars_and_injects_worker_vars(self) -> None:
        spec = TaskSpec(
            source_name="demo.md",
            run_id="20261204-000000_demo",
            title="Demo",
            body="Do work",
            raw_content="Do work",
            metadata={},
        )
        base_env = {var: "secret" for var in STRIPPED_ENV_VARS}
        base_env["OPENAI_API_KEY"] = "sk-should-not-leak"
        base_env["AWS_SECRET_ACCESS_KEY"] = "aws-should-not-leak"
        base_env["EXPLICIT_ALLOWED"] = "explicit-ok"
        base_env["PATH"] = "/usr/bin"
        spec.metadata["pass_env"] = ["EXPLICIT_ALLOWED", "ANTIGRAVITY_CSRF_TOKEN"]

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            env = build_worker_env(spec, run_dir, base_env=base_env)
            for var in STRIPPED_ENV_VARS:
                self.assertNotIn(var, env)
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
            self.assertEqual(env["PATH"], "/usr/bin")
            self.assertEqual(env["EXPLICIT_ALLOWED"], "explicit-ok")
            self.assertEqual(env["GEMINI_TASK_WORKER"], "1")
            self.assertEqual(env["GEMINI_TASK_ID"], spec.run_id)
            self.assertEqual(env["GEMINI_TASK_RUN_DIR"], str(run_dir.resolve()))

    def test_resolve_binary_and_build_agy_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / ("agy.exe" if os.name == "nt" else "agy")
            fake_bin.write_text("", encoding="utf-8")
            old_env = os.environ.get("AGY_BIN")
            os.environ["AGY_BIN"] = str(fake_bin)
            try:
                resolved = resolve_binary(["agy"], env_var="AGY_BIN")
                self.assertEqual(resolved, fake_bin.resolve())

                spec = TaskSpec(
                    source_name="t.md",
                    run_id="r1",
                    title="T",
                    body="B",
                    raw_content="B",
                    metadata={
                        "sandbox": True,
                        "model": "gemini-pro",
                        "effort": "high",
                        "add_dirs": [tmp],
                    },
                )
                cmd_default = build_command("agy", spec, "hello prompt", extra_dirs=[Path(tmp)])
                self.assertEqual(cmd_default[0], str(fake_bin.resolve()))
                self.assertNotIn("--dangerously-skip-permissions", cmd_default)

                spec.metadata["skip_permissions"] = True
                cmd = build_command("agy", spec, "hello prompt", extra_dirs=[Path(tmp)])
                self.assertEqual(cmd[0], str(fake_bin.resolve()))
                self.assertIn("--dangerously-skip-permissions", cmd)
                self.assertIn("--disable-slash-commands", cmd)
                self.assertIn("--sandbox", cmd)
                self.assertIn("--model", cmd)
                self.assertIn("gemini-pro", cmd)
                self.assertIn("--effort", cmd)
                self.assertIn("high", cmd)
                self.assertEqual(cmd.count("--add-dir"), 1)
                self.assertEqual(cmd[-1], "-p=hello prompt")
            finally:
                if old_env is None:
                    os.environ.pop("AGY_BIN", None)
                else:
                    os.environ["AGY_BIN"] = old_env


class TestWatcherAndWorkspaces(unittest.TestCase):
    def _init_temp_git_repo(self, repo_dir: Path) -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(repo_dir),
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=str(repo_dir),
            check=True,
        )
        (repo_dir / "hello.txt").write_text("initial\n", encoding="utf-8")
        subprocess.run(["git", "add", "hello.txt"], cwd=str(repo_dir), check=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "initial commit"],
            cwd=str(repo_dir),
            check=True,
        )

    def test_prepare_workspace_standalone_git_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = TaskPaths(Path(tmp) / "tasks")
            paths.ensure_dirs()
            spec = TaskSpec(
                source_name="solo.md",
                run_id="20261204-120000_solo",
                title="Solo Task",
                body="Do something isolated.",
                raw_content="# Solo Task\n\nDo something isolated.\n",
                metadata={},
            )

            ws = prepare_workspace(spec, paths)
            self.assertEqual(ws.mode, "standalone")
            self.assertTrue((ws.run_dir / ".git").is_dir())
            self.assertTrue((ws.run_dir / "TASK_SPEC.md").is_file())

    def test_prepare_workspace_git_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_dir = base / "repo"
            self._init_temp_git_repo(repo_dir)

            paths = TaskPaths(base / "tasks")
            paths.ensure_dirs()
            spec = TaskSpec(
                source_name="wt.md",
                run_id="20261204-120001_wt",
                title="Worktree Task",
                body="Edit repo in worktree.",
                raw_content="---\nrepo: ...\n---\n",
                metadata={"repo": str(repo_dir), "base_ref": "HEAD"},
            )

            ws = prepare_workspace(spec, paths)
            try:
                self.assertEqual(ws.mode, "git-worktree")
                self.assertEqual(ws.branch_name, "task/20261204-120001_wt")
                self.assertTrue((ws.run_dir / "hello.txt").is_file())
                branch_check = subprocess.run(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                    cwd=str(ws.run_dir),
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(branch_check.stdout.strip(), "task/20261204-120001_wt")
            finally:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(ws.run_dir)],
                    cwd=str(repo_dir),
                    check=False,
                )

    def test_run_once_end_to_end_with_mock_runner(self) -> None:
        mock_name = "mock_test_runner"

        def _mock_builder(spec: TaskSpec, prompt: str, extra_dirs: list[Path]) -> list[str]:
            script = (
                "import os, pathlib; "
                "assert os.environ.get('GEMINI_TASK_WORKER') == '1'; "
                "pathlib.Path('worker_output.txt').write_text('done:' + os.environ['GEMINI_TASK_ID'], encoding='utf-8'); "
                "print('MOCK_RUNNER_OK')"
            )
            return [sys.executable, "-c", script]

        register_runner(mock_name, _mock_builder, description="Unit test mock runner")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tasks_root = Path(tmp) / "tasks"
                paths = TaskPaths(tasks_root)
                paths.ensure_dirs()

                task_file = paths.root / "sample-job.md"
                task_file.write_text(
                    f"---\ntitle: Sample Job\nid: sample-job\nrunner: {mock_name}\n---\n\nRun mock.\n",
                    encoding="utf-8",
                )

                rc = run_watcher(
                    tasks_dir=tasks_root,
                    concurrency=1,
                    poll_interval=0.05,
                    once=True,
                    settle_seconds=0.05,
                )
                self.assertEqual(rc, 0)
                self.assertFalse(task_file.exists())
                self.assertEqual(list(paths.processing.glob("*.md")), [])

                results = list(paths.completed.glob("*.result.md"))
                self.assertEqual(len(results), 1)
                report = results[0].read_text(encoding="utf-8")
                self.assertIn("MOCK_RUNNER_OK", report)
                self.assertIn("`completed`", report)

                logs = [p for p in paths.logs.glob("*.log") if p.name != "watcher.log"]
                self.assertEqual(len(logs), 1)
                self.assertIn("MOCK_RUNNER_OK", logs[0].read_text(encoding="utf-8"))

                run_dirs = [p for p in paths.runs.iterdir() if p.is_dir()]
                self.assertEqual(len(run_dirs), 1)
                self.assertTrue((run_dirs[0] / "worker_output.txt").is_file())
        finally:
            RUNNERS.pop(mock_name, None)


class TestCLI(unittest.TestCase):
    def test_cli_init_and_status_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tasks_dir = base / "my-tasks"
            agents_file = base / "AGENTS.md"

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "init",
                        "--tasks-dir",
                        str(tasks_dir),
                        "--write-agents-md",
                        str(agents_file),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue((tasks_dir / "README.md").is_file())
            self.assertTrue((tasks_dir / "processing").is_dir())
            self.assertTrue((tasks_dir / "completed").is_dir())
            self.assertTrue((tasks_dir / "failed").is_dir())
            self.assertTrue((tasks_dir / "runs").is_dir())
            self.assertTrue((tasks_dir / "logs").is_dir())
            self.assertTrue(agents_file.is_file())
            self.assertIn("GEMINI_TASK_WORKER=1", agents_file.read_text(encoding="utf-8"))

            # Re-init without --force must not clobber AGENTS.md
            agents_file.write_text("CUSTOM CONTENT", encoding="utf-8")
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli_main(
                    [
                        "init",
                        "--tasks-dir",
                        str(tasks_dir),
                        "--write-agents-md",
                        str(agents_file),
                    ]
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(agents_file.read_text(encoding="utf-8"), "CUSTOM CONTENT")

            # Add one pending task and check status --json
            (tasks_dir / "queued-one.md").write_text("# Queued\n", encoding="utf-8")
            status_buf = io.StringIO()
            with contextlib.redirect_stdout(status_buf):
                rc3 = cli_main(["status", "--tasks-dir", str(tasks_dir), "--json"])
            self.assertEqual(rc3, 0)

            data = json.loads(status_buf.getvalue())
            self.assertEqual(data["status"], "STOPPED")
            self.assertFalse(data["running"])
            self.assertEqual(data["counts"]["pending"], 1)
            self.assertEqual(data["counts"]["processing"], 0)
            self.assertEqual(data["counts"]["completed"], 0)
            self.assertEqual(data["counts"]["failed"], 0)

    def test_cli_service_lazy_import_message(self) -> None:
        import unittest.mock
        import specqd

        err_buf = io.StringIO()
        had_attr = hasattr(specqd, "service")
        prev_attr = getattr(specqd, "service", None)
        if had_attr:
            delattr(specqd, "service")
        try:
            with unittest.mock.patch.dict(sys.modules, {"specqd.service": None}):
                with contextlib.redirect_stderr(err_buf):
                    rc = cli_main(["service", "status"])
        finally:
            if had_attr:
                setattr(specqd, "service", prev_attr)
        self.assertEqual(rc, 1)
        self.assertIn("service", err_buf.getvalue().lower())

    def test_default_tasks_root_env_and_fallback(self) -> None:
        import unittest.mock

        with tempfile.TemporaryDirectory() as tmp:
            custom_new = Path(tmp) / "specqd-root"
            custom_legacy = Path(tmp) / "legacy-root"

            with unittest.mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SPECQD_DIR", None)
                os.environ.pop("AGY_TASKS_DIR", None)
                self.assertEqual(
                    default_tasks_root(),
                    (Path.home() / ".specqd" / "tasks").expanduser().resolve(),
                )

            with unittest.mock.patch.dict(
                os.environ,
                {"SPECQD_DIR": str(custom_new), "AGY_TASKS_DIR": str(custom_legacy)},
                clear=False,
            ):
                self.assertEqual(default_tasks_root(), custom_new.resolve())

            with unittest.mock.patch.dict(
                os.environ,
                {"AGY_TASKS_DIR": str(custom_legacy)},
                clear=False,
            ):
                os.environ.pop("SPECQD_DIR", None)
                self.assertEqual(default_tasks_root(), custom_legacy.resolve())

    def test_version_exposed(self) -> None:
        self.assertEqual(__version__, "0.1.0")


if __name__ == "__main__":
    unittest.main()
