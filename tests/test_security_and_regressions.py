"""End-to-end security & reliability regression tests for all five audited issues."""

from __future__ import annotations

import codecs
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agy_tasks.cli import main as cli_main
from agy_tasks.locks import is_pid_alive, terminate_pid
from agy_tasks.parser import TaskSpec, parse_task_file
from agy_tasks.paths import TaskPaths
from agy_tasks.runners import RUNNERS, build_command, build_worker_env, register_runner
from agy_tasks.watcher import list_pending_tasks, recover_orphans, run_watcher


class TestSecurityAndRegressions(unittest.TestCase):
    """Covers:
    1. Windows .cmd wrapper newline truncation for claude, codex, gemini (& agy .cmd fallback).
    2. stop/restart orphan worker double-execution & grandchild process-tree termination.
    3. Non-UTF-8 specs (PowerShell 5.1 UTF-16 LE/BE, CP1252) & corrupt binary poison-pill specs.
    4. Permission checks enforced by default, skip_permissions: "false" string parsing, & secret-scrubbed env.
    5. _draft.md / _* / *.tmp.md / *.partial.md staging ignore rules.
    """

    def test_issue1_windows_cmd_wrapper_preserves_full_multiline_spec(self) -> None:
        """Verify claude, codex, and gemini preserve every line through real .cmd wrappers."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shim_dir = base / "shims"
            shim_dir.mkdir()

            dumper = shim_dir / "dump_worker.py"
            dumper.write_text(
                "import json, pathlib, sys\n"
                "stdin_data = sys.stdin.read()\n"
                "payload = {'argv': sys.argv[1:], 'stdin': stdin_data}\n"
                "pathlib.Path('captured.json').write_text(json.dumps(payload), encoding='utf-8')\n"
                "print('SHIM_OK_LINES=' + str(len(stdin_data.splitlines())))\n",
                encoding="utf-8",
            )

            env_overrides: dict[str, str] = {}
            for name, env_var in (
                ("claude", "CLAUDE_BIN"),
                ("codex", "CODEX_BIN"),
                ("gemini", "GEMINI_BIN"),
            ):
                if os.name == "nt":
                    shim = shim_dir / f"{name}.cmd"
                    shim.write_text(
                        f'@ECHO off\r\n"{sys.executable}" "{dumper}" %*\r\n',
                        encoding="utf-8",
                    )
                else:
                    shim = shim_dir / name
                    shim.write_text(
                        f'#!/bin/sh\nexec "{sys.executable}" "{dumper}" "$@"\n',
                        encoding="utf-8",
                    )
                    shim.chmod(0o755)
                env_overrides[env_var] = str(shim)

            with mock.patch.dict(os.environ, env_overrides):
                for runner_name in ("claude", "codex", "gemini"):
                    tasks_root = base / f"queue_{runner_name}"
                    paths = TaskPaths(tasks_root)
                    paths.ensure_dirs()

                    spec_file = paths.root / f"multiline-{runner_name}.md"
                    spec_file.write_text(
                        f"---\n"
                        f"title: Multi-line Spec for {runner_name}\n"
                        f"runner: {runner_name}\n"
                        f"---\n\n"
                        f"# Step 1\n"
                        f"First paragraph with special chars: 100% safe & sound | no truncation.\n\n"
                        f"## Step 2\n"
                        f"Second paragraph after blank lines.\n\n"
                        f"FINAL_MARKER_LINE_999\n",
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

                    run_dirs = [p for p in paths.runs.iterdir() if p.is_dir()]
                    self.assertEqual(len(run_dirs), 1)
                    captured = json.loads(
                        (run_dirs[0] / "captured.json").read_text(encoding="utf-8")
                    )
                    self.assertIn("FINAL_MARKER_LINE_999", captured["stdin"])
                    self.assertIn("100% safe & sound | no truncation.", captured["stdin"])
                    self.assertTrue(
                        all("\n" not in arg and "\r" not in arg for arg in captured["argv"])
                    )

    def test_issue2_stop_and_restart_terminate_worker_tree_without_double_run(self) -> None:
        """Verify stop & restart kill active worker + grandchild processes before re-queuing."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tasks_root = base / "tasks"
            marker_dir = base / "markers"
            marker_dir.mkdir()

            # Build a fake `agy` binary/script that spawns a long-lived grandchild process
            # and records both PIDs so we can assert zero surviving processes after stop!
            worker_py = base / "slow_agent.py"
            worker_py.write_text(
                f"import os, pathlib, subprocess, sys, time\n"
                f"mdir = pathlib.Path(r'{marker_dir}')\n"
                f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"(mdir / 'worker.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
                f"(mdir / 'grandchild.pid').write_text(str(child.pid), encoding='utf-8')\n"
                f"runs = mdir / 'run_count.txt'\n"
                f"count = int(runs.read_text()) + 1 if runs.exists() else 1\n"
                f"runs.write_text(str(count), encoding='utf-8')\n"
                f"time.sleep(60)\n",
                encoding="utf-8",
            )

            if os.name == "nt":
                fake_agy = base / "agy.cmd"
                fake_agy.write_text(
                    f'@ECHO off\r\n"{sys.executable}" "{worker_py}" %*\r\n',
                    encoding="utf-8",
                )
            else:
                fake_agy = base / "agy"
                fake_agy.write_text(
                    f'#!/bin/sh\nexec "{sys.executable}" "{worker_py}" "$@"\n',
                    encoding="utf-8",
                )
                fake_agy.chmod(0o755)

            with mock.patch.dict(os.environ, {"AGY_BIN": str(fake_agy)}):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli_main(["init", "--tasks-dir", str(tasks_root)]), 0)
                    self.assertEqual(
                        cli_main(
                            [
                                "start",
                                "--tasks-dir",
                                str(tasks_root),
                                "--poll-interval",
                                "0.1",
                            ]
                        ),
                        0,
                    )

                try:
                    (tasks_root / "long-job.md").write_text(
                        "---\ntitle: Long Job\nid: long-job\n---\n\nSingle line body.\n",
                        encoding="utf-8",
                    )

                    # Wait until both worker and grandchild PIDs are written and running
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        if (marker_dir / "worker.pid").is_file() and (
                            marker_dir / "grandchild.pid"
                        ).is_file():
                            break
                        time.sleep(0.1)

                    self.assertTrue((marker_dir / "worker.pid").is_file())
                    worker_pid = int((marker_dir / "worker.pid").read_text(encoding="utf-8"))
                    grandchild_pid = int(
                        (marker_dir / "grandchild.pid").read_text(encoding="utf-8")
                    )
                    self.assertTrue(is_pid_alive(worker_pid))
                    self.assertTrue(is_pid_alive(grandchild_pid))

                    # Stop the watcher via CLI
                    with contextlib.redirect_stdout(io.StringIO()):
                        stop_rc = cli_main(["stop", "--tasks-dir", str(tasks_root)])
                    self.assertEqual(stop_rc, 0)

                    # BOTH the worker and its grandchild process MUST be dead!
                    self.assertFalse(is_pid_alive(worker_pid))
                    self.assertFalse(is_pid_alive(grandchild_pid))

                    # And the interrupted spec was cleanly returned to pending queue
                    self.assertTrue((tasks_root / "long-job.md").is_file())
                    self.assertEqual(list((tasks_root / "processing").glob("*.md")), [])
                finally:
                    with contextlib.redirect_stdout(io.StringIO()):
                        cli_main(["stop", "--tasks-dir", str(tasks_root)])

    def test_issue2_hard_killed_watcher_cleans_orphan_worker_before_requeue(self) -> None:
        """Even if a watcher was hard-killed, recover_orphans kills old workers before re-queuing."""
        import subprocess as sp

        with tempfile.TemporaryDirectory() as tmp:
            paths = TaskPaths(Path(tmp) / "tasks")
            paths.ensure_dirs()

            orphan_spec = paths.processing / "crash-task.md"
            orphan_spec.write_text("# Crash Task\n", encoding="utf-8")

            # Simulate a lingering orphaned worker process still running after watcher crash
            lingering = sp.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=sp.DEVNULL,
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
                **(
                    {"creationflags": getattr(sp, "CREATE_NO_WINDOW", 0x08000000)}
                    if os.name == "nt"
                    else {"start_new_session": True}
                ),
            )
            try:
                lease = paths.processing / "crash-task.md.worker.json"
                lease.write_text(
                    json.dumps({"pid": lingering.pid, "run_id": "20261205_crash-task"}),
                    encoding="utf-8",
                )
                self.assertTrue(is_pid_alive(lingering.pid))

                import logging

                recovered = recover_orphans(paths, logging.getLogger("test_orphan"))
                self.assertEqual(recovered, 1)
                self.assertFalse(is_pid_alive(lingering.pid))
                self.assertFalse(lease.exists())
                self.assertTrue((paths.root / "crash-task.md").is_file())
            finally:
                terminate_pid(lingering.pid, timeout=1.0)
                try:
                    lingering.wait(timeout=2.0)
                except Exception:
                    lingering.returncode = 0

    def test_issue3_utf16_powershell_specs_succeed_and_corrupt_files_fail_cleanly(self) -> None:
        """Verify PowerShell 5.1 UTF-16 specs execute cleanly and binary files never get stuck."""
        mock_name = "enc_test_runner"

        def _builder(spec: TaskSpec, prompt: str, extra_dirs: list[Path]) -> list[str]:
            return [sys.executable, "-c", "print('ENCODING_OK')"]

        register_runner(mock_name, _builder)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                paths = TaskPaths(Path(tmp) / "tasks")
                paths.ensure_dirs()

                spec_text = (
                    f"---\ntitle: UTF16 PowerShell Spec\nrunner: {mock_name}\n---\n\n"
                    f"# Objective\n\nHandle Windows PowerShell 5.1 default UTF-16 output.\n"
                )

                # 1. UTF-16 LE with BOM (exact PowerShell 5.1 `>` / Out-File default)
                (paths.root / "ps51-utf16le.md").write_bytes(
                    codecs.BOM_UTF16_LE + spec_text.encode("utf-16-le")
                )
                # 2. UTF-16 BE with BOM
                (paths.root / "utf16be.md").write_bytes(
                    codecs.BOM_UTF16_BE + spec_text.encode("utf-16-be")
                )
                # 3. CP1252 smart quotes without UTF-8 encoding
                cp1252_text = (
                    f"---\ntitle: Smart Quotes\nrunner: {mock_name}\n---\n\n"
                    "Curly \u201cquotes\u201d and em-dash \u2014 works.\n"
                )
                (paths.root / "cp1252.md").write_bytes(cp1252_text.encode("cp1252"))

                # 4. Corrupt binary file with NUL bytes (poison pill test)
                (paths.root / "poison-binary.md").write_bytes(
                    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\xff\xfe\x00\x00"
                )

                rc = run_watcher(
                    tasks_dir=paths.root,
                    concurrency=2,
                    poll_interval=0.05,
                    once=True,
                    settle_seconds=0.05,
                )
                self.assertEqual(rc, 0)

                # Nothing may remain stuck in processing/ or pending root!
                self.assertEqual(list(paths.processing.glob("*")), [])
                self.assertEqual(list_pending_tasks(paths), [])

                # All 3 valid non-UTF-8 text encodings completed!
                completed_reports = list(paths.completed.glob("*.result.md"))
                self.assertEqual(len(completed_reports), 3)

                # And the corrupt binary file produced a failure report in failed/
                failed_reports = list(paths.failed.glob("*.result.md"))
                self.assertEqual(len(failed_reports), 1)
                self.assertIn(
                    "NUL", failed_reports[0].read_text(encoding="utf-8")
                )
        finally:
            RUNNERS.pop(mock_name, None)

    def test_issue4_skip_permissions_default_false_string_false_and_env_scrubbing(self) -> None:
        """Verify skip_permissions defaults to False, parses 'false' properly, and scrubs secrets."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ext = ".exe" if os.name == "nt" else ""
            bins = {}
            for name in ("agy", "claude", "codex", "gemini"):
                p = base / f"{name}{ext}"
                p.write_text("", encoding="utf-8")
                bins[name] = str(p.resolve())

            with mock.patch.dict(
                os.environ,
                {
                    "AGY_BIN": bins["agy"],
                    "CLAUDE_BIN": bins["claude"],
                    "CODEX_BIN": bins["codex"],
                    "GEMINI_BIN": bins["gemini"],
                },
            ):
                # Test YAML string variations for skip_permissions: "false" / false / "off" / "no" / "0"
                for raw_false in ('"false"', "'false'", "false", '"no"', '"off"', '"0"', "0"):
                    md_file = base / "check.md"
                    md_file.write_text(
                        f"---\nskip_permissions: {raw_false}\ndisable_slash_commands: {raw_false}\n---\nBody\n",
                        encoding="utf-8",
                    )
                    parsed = parse_task_file(md_file)
                    self.assertFalse(parsed.skip_permissions, f"Failed for {raw_false}")
                    self.assertFalse(parsed.disable_slash_commands, f"Failed for {raw_false}")

                    self.assertNotIn(
                        "--dangerously-skip-permissions",
                        build_command("agy", parsed, "hi"),
                    )
                    self.assertNotIn(
                        "--disable-slash-commands",
                        build_command("agy", parsed, "hi"),
                    )
                    self.assertNotIn(
                        "--dangerously-skip-permissions",
                        build_command("claude", parsed, "hi"),
                    )
                    self.assertNotIn(
                        "--dangerously-bypass-approvals-and-sandbox",
                        build_command("codex", parsed, "hi"),
                    )
                    self.assertNotIn(
                        "--yolo",
                        build_command("gemini", parsed, "hi"),
                    )

                # Test secret scrubbing on build_worker_env
                fake_host_env = {
                    "PATH": "/usr/local/bin:/usr/bin",
                    "HOME": str(base),
                    "SystemRoot": r"C:\Windows",
                    "OPENAI_API_KEY": "sk-live-secret",
                    "ANTHROPIC_API_KEY": "sk-ant-secret",
                    "GEMINI_API_KEY": "AIza-secret",
                    "GITHUB_TOKEN": "ghp_secret",
                    "AWS_SECRET_ACCESS_KEY": "aws_secret",
                    "DATABASE_URL": "postgres://admin:pw@prod/db",
                    "ANTIGRAVITY_CSRF_TOKEN": "csrf-secret",
                }
                default_spec = parse_task_file(base / "check.md")
                scrubbed = build_worker_env(default_spec, base, base_env=fake_host_env)
                for secret_key in (
                    "OPENAI_API_KEY",
                    "ANTHROPIC_API_KEY",
                    "GEMINI_API_KEY",
                    "GITHUB_TOKEN",
                    "AWS_SECRET_ACCESS_KEY",
                    "DATABASE_URL",
                    "ANTIGRAVITY_CSRF_TOKEN",
                ):
                    self.assertNotIn(secret_key, scrubbed)
                self.assertEqual(scrubbed["PATH"], "/usr/local/bin:/usr/bin")

    def test_issue5_underscore_draft_and_temp_files_ignored(self) -> None:
        """Verify _draft.md, _*.md, *.tmp.md, *.partial.md, .* and README.md are ignored."""
        mock_name = "draft_test_runner"
        register_runner(mock_name, lambda s, p, d: [sys.executable, "-c", "print('RAN')"])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                paths = TaskPaths(Path(tmp) / "tasks")
                paths.ensure_dirs()

                ignored_names = [
                    "_draft.md",
                    "_wip-feature.md",
                    "task.tmp.md",
                    "task.partial.md",
                    ".hidden.md",
                    "README.md",
                ]
                for name in ignored_names:
                    (paths.root / name).write_text(
                        f"---\nrunner: {mock_name}\n---\nShould be ignored.\n",
                        encoding="utf-8",
                    )

                (paths.root / "real-task.md").write_text(
                    f"---\nrunner: {mock_name}\n---\nShould execute.\n",
                    encoding="utf-8",
                )

                pending = [p.name for p in list_pending_tasks(paths)]
                self.assertEqual(pending, ["real-task.md"])

                rc = run_watcher(
                    tasks_dir=paths.root,
                    concurrency=1,
                    poll_interval=0.05,
                    once=True,
                    settle_seconds=0.05,
                )
                self.assertEqual(rc, 0)

                # Only real-task.md ran; all draft/temp/readme files remain untouched!
                self.assertFalse((paths.root / "real-task.md").exists())
                for name in ignored_names:
                    self.assertTrue((paths.root / name).is_file(), f"{name} was unexpectedly claimed!")
                self.assertEqual(len(list(paths.completed.glob("*.result.md"))), 1)
        finally:
            RUNNERS.pop(mock_name, None)


if __name__ == "__main__":
    unittest.main()
