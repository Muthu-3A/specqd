"""Unit tests for multi-agent CLI runners in agy_tasks.runners."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agy_tasks.parser import TaskSpec
from agy_tasks.runners import RUNNERS, RUNNER_SPECS, RunnerSpec, build_command, list_runners


def _make_spec(**metadata: object) -> TaskSpec:
    return TaskSpec(
        source_name="task.md",
        run_id="20261204-233715_task",
        title="Sample Task",
        body="Do work",
        raw_content="Do work",
        metadata=dict(metadata),
    )


class TestMultiAgentRunners(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        ext = ".exe" if os.name == "nt" else ""

        self.bins: dict[str, Path] = {}
        for name in ("agy", "claude", "codex", "gemini"):
            binary = self.tmp_path / f"{name}{ext}"
            binary.write_text("", encoding="utf-8")
            self.bins[name] = binary.resolve()

        self.dir_a = (self.tmp_path / "dir_a").resolve()
        self.dir_b = (self.tmp_path / "dir_b").resolve()
        self.dir_a.mkdir()
        self.dir_b.mkdir()

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "AGY_BIN": str(self.bins["agy"]),
                "CLAUDE_BIN": str(self.bins["claude"]),
                "CODEX_BIN": str(self.bins["codex"]),
                "GEMINI_BIN": str(self.bins["gemini"]),
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_list_runners_includes_all_four_sorted(self) -> None:
        runners = list_runners()
        self.assertTrue(all(isinstance(r, RunnerSpec) for r in runners))
        names = [r.name for r in runners]
        self.assertEqual(names, sorted(names))
        for expected in ("agy", "claude", "codex", "gemini"):
            self.assertIn(expected, names)
            self.assertIn(expected, RUNNERS)
            self.assertIn(expected, RUNNER_SPECS)
            self.assertTrue(RUNNER_SPECS[expected].description)

    def test_agy_runner_flags(self) -> None:
        # Default permissions and minimal metadata
        default_cmd = build_command("agy", _make_spec(), "run default")
        self.assertEqual(
            default_cmd,
            [
                str(self.bins["agy"]),
                "--dangerously-skip-permissions",
                "--disable-slash-commands",
                "-p=run default",
            ],
        )

        # Full options with skip_permissions: False and deduplicated dirs
        spec = _make_spec(
            skip_permissions=False,
            sandbox=True,
            model="gemini-2.5-pro",
            effort="high",
            add_dirs=[str(self.dir_a), str(self.dir_a)],
        )
        cmd = build_command(
            "agy",
            spec,
            "full prompt",
            extra_dirs=[self.dir_a, self.dir_b],
        )
        self.assertEqual(
            cmd,
            [
                str(self.bins["agy"]),
                "--disable-slash-commands",
                "--sandbox",
                "--model",
                "gemini-2.5-pro",
                "--effort",
                "high",
                "--add-dir",
                str(self.dir_a),
                "--add-dir",
                str(self.dir_b),
                "-p=full prompt",
            ],
        )

    def test_claude_runner_flags(self) -> None:
        # Default permissions
        default_cmd = build_command("claude", _make_spec(), "fix bug")
        self.assertEqual(
            default_cmd,
            [
                str(self.bins["claude"]),
                "-p",
                "fix bug",
                "--dangerously-skip-permissions",
            ],
        )

        # Full options with skip_permissions: False, model, effort, sandbox, dedup dirs
        spec = _make_spec(
            skip_permissions=False,
            sandbox=True,
            model="claude-sonnet-4-5",
            effort="high",
            add_dirs=[str(self.dir_a), str(self.dir_b)],
        )
        cmd = build_command(
            "claude",
            spec,
            "implement feature",
            extra_dirs=[self.dir_b, self.dir_a],
        )
        self.assertEqual(
            cmd,
            [
                str(self.bins["claude"]),
                "-p",
                "implement feature",
                "--model",
                "claude-sonnet-4-5",
                "--effort",
                "high",
                "--add-dir",
                str(self.dir_a),
                "--add-dir",
                str(self.dir_b),
            ],
        )

    def test_codex_runner_flags(self) -> None:
        # Default permissions (no sandbox -> bypass approvals and sandbox)
        default_cmd = build_command("codex", _make_spec(), "-leading-dash prompt")
        self.assertEqual(
            default_cmd,
            [
                str(self.bins["codex"]),
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--",
                "-leading-dash prompt",
            ],
        )

        # skip_permissions: False without sandbox omits bypass flag
        no_skip_cmd = build_command(
            "codex",
            _make_spec(skip_permissions=False),
            "safe prompt",
        )
        self.assertEqual(
            no_skip_cmd,
            [
                str(self.bins["codex"]),
                "exec",
                "--",
                "safe prompt",
            ],
        )

        # sandbox: True selects workspace-write instead of bypass flag
        spec = _make_spec(
            sandbox=True,
            model="o3",
            effort="medium",
            add_dirs=[str(self.dir_a)],
        )
        cmd = build_command(
            "codex",
            spec,
            "sandboxed prompt",
            extra_dirs=[self.dir_a, self.dir_b],
        )
        self.assertEqual(
            cmd,
            [
                str(self.bins["codex"]),
                "exec",
                "--sandbox",
                "workspace-write",
                "--model",
                "o3",
                "--add-dir",
                str(self.dir_a),
                "--add-dir",
                str(self.dir_b),
                "--",
                "sandboxed prompt",
            ],
        )

    def test_gemini_runner_flags(self) -> None:
        # Default permissions (--yolo)
        default_cmd = build_command("gemini", _make_spec(), "analyze repo")
        self.assertEqual(
            default_cmd,
            [
                str(self.bins["gemini"]),
                "--yolo",
                "-p",
                "analyze repo",
            ],
        )

        # Full options with skip_permissions: False, sandbox, model, effort, dedup dirs
        spec = _make_spec(
            skip_permissions=False,
            sandbox=True,
            model="gemini-2.5-pro",
            effort="high",
            add_dirs=[str(self.dir_a)],
        )
        cmd = build_command(
            "gemini",
            spec,
            "build feature",
            extra_dirs=[self.dir_a, self.dir_b],
        )
        self.assertEqual(
            cmd,
            [
                str(self.bins["gemini"]),
                "--sandbox",
                "--model",
                "gemini-2.5-pro",
                "--include-directories",
                str(self.dir_a),
                "--include-directories",
                str(self.dir_b),
                "-p",
                "build feature",
            ],
        )

    def test_unknown_runner_raises_value_error_listing_all_runners(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            build_command("nonexistent", _make_spec(), "hello")

        message = str(ctx.exception)
        self.assertIn("nonexistent", message)
        for runner_name in ("agy", "claude", "codex", "gemini"):
            self.assertIn(runner_name, message)


if __name__ == "__main__":
    unittest.main()
