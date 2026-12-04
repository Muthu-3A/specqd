"""Unit tests for cross-platform OS boot service installer (`agy_tasks.service`)."""

from __future__ import annotations

import argparse
import contextlib
import io
import plistlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agy_tasks.cli import main as cli_main
from agy_tasks.service import (
    LAUNCHD_LABEL,
    SYSTEMD_UNIT_NAME,
    WINDOWS_RUNNER_FILENAME,
    WINDOWS_TASK_NAME,
    build_windows_schtasks_create_cmd,
    detect_platform,
    handle_service_command,
    render_launchd_plist,
    render_systemd_unit,
    render_windows_runner_script,
)


def _completed(
    args: list[str] | None = None,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=args or [],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _make_args(
    action: str,
    tasks_dir: Path | str,
    concurrency: int = 2,
    poll_interval: float = 1.5,
) -> argparse.Namespace:
    return argparse.Namespace(
        service_action=action,
        tasks_dir=str(tasks_dir),
        concurrency=concurrency,
        poll_interval=poll_interval,
    )


class TestDetectPlatform(unittest.TestCase):
    def test_detect_windows(self) -> None:
        with mock.patch("agy_tasks.service.os.name", "nt"):
            self.assertEqual(detect_platform(), "windows")

    def test_detect_macos(self) -> None:
        with (
            mock.patch("agy_tasks.service.os.name", "posix"),
            mock.patch("agy_tasks.service.sys.platform", "darwin"),
        ):
            self.assertEqual(detect_platform(), "macos")

    def test_detect_linux(self) -> None:
        with (
            mock.patch("agy_tasks.service.os.name", "posix"),
            mock.patch("agy_tasks.service.sys.platform", "linux"),
        ):
            self.assertEqual(detect_platform(), "linux")


class TestRenderHelpers(unittest.TestCase):
    def test_render_systemd_unit(self) -> None:
        unit = render_systemd_unit(
            python_exe="/usr/bin/python3",
            tasks_dir="/home/alice/.gemini/tasks",
            concurrency=4,
            poll_interval=2.0,
            pythonpath="/opt/agy-tasks/src",
        )
        self.assertIn("[Unit]", unit)
        self.assertIn("[Service]", unit)
        self.assertIn("[Install]", unit)
        self.assertIn("ExecStart=", unit)
        self.assertIn("Restart=always", unit)
        self.assertIn("--tasks-dir /home/alice/.gemini/tasks", unit)
        self.assertIn("--concurrency 4", unit)
        self.assertIn("--poll-interval 2.0", unit)
        self.assertIn('Environment="PYTHONPATH=/opt/agy-tasks/src"', unit)
        self.assertIn("WantedBy=default.target", unit)

    def test_render_systemd_unit_quotes_spaces_and_omits_optional_pythonpath(self) -> None:
        unit = render_systemd_unit(
            python_exe="/opt/my python/python3",
            tasks_dir="/home/alice/my tasks",
            concurrency=2,
            poll_interval=1.5,
            pythonpath=None,
        )
        self.assertIn('"/opt/my python/python3"', unit)
        self.assertIn('"/home/alice/my tasks"', unit)
        self.assertNotIn("PYTHONPATH", unit)

    def test_render_launchd_plist(self) -> None:
        raw = render_launchd_plist(
            python_exe="/usr/local/bin/python3",
            tasks_dir="/Users/alice/.gemini/tasks",
            concurrency=3,
            poll_interval=2.5,
            log_dir="/Users/alice/.gemini/tasks/logs",
            pythonpath="/Users/alice/src/agy-tasks/src",
        )
        self.assertIsInstance(raw, bytes)
        data = plistlib.loads(raw)
        self.assertEqual(data["Label"], LAUNCHD_LABEL)
        self.assertTrue(data["RunAtLoad"])
        self.assertTrue(data["KeepAlive"])
        self.assertEqual(
            data["ProgramArguments"],
            [
                "/usr/local/bin/python3",
                "-m",
                "agy_tasks.watcher",
                "--tasks-dir",
                "/Users/alice/.gemini/tasks",
                "--concurrency",
                "3",
                "--poll-interval",
                "2.5",
            ],
        )
        self.assertEqual(data["WorkingDirectory"], "/Users/alice/.gemini/tasks")
        self.assertTrue(data["StandardOutPath"].endswith("launchd.stdout.log"))
        self.assertTrue(data["StandardErrorPath"].endswith("launchd.stderr.log"))
        self.assertEqual(
            data["EnvironmentVariables"],
            {"PYTHONPATH": "/Users/alice/src/agy-tasks/src"},
        )

    def test_render_windows_runner_script_and_schtasks_cmd(self) -> None:
        script = render_windows_runner_script(
            tasks_dir=r"C:\Users\alice\.gemini\tasks",
            concurrency=3,
            poll_interval=1.25,
            pythonpath=r"C:\dev\agy-tasks\src",
        )
        # Ensure generated script is syntactically valid Python
        compile(script, WINDOWS_RUNNER_FILENAME, "exec")
        self.assertIn("sys.path.insert(0, _SRC_DIR)", script)
        self.assertIn("from agy_tasks.watcher import run_watcher", script)
        self.assertIn("concurrency=3", script)
        self.assertIn("poll_interval=1.25", script)

        cmd = build_windows_schtasks_create_cmd(
            pythonw_exe=r"C:\Python312\pythonw.exe",
            runner_script=r"C:\Users\alice\.gemini\tasks\.service_runner.pyw",
        )
        self.assertEqual(
            cmd,
            [
                "schtasks",
                "/Create",
                "/TN",
                WINDOWS_TASK_NAME,
                "/SC",
                "ONLOGON",
                "/TR",
                r'"C:\Python312\pythonw.exe" "C:\Users\alice\.gemini\tasks\.service_runner.pyw"',
                "/F",
            ],
        )


class TestHandleServiceCommand(unittest.TestCase):
    def test_linux_install_status_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            tasks_dir = Path(tmp) / "tasks"
            fake_home.mkdir()
            unit_file = fake_home / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME

            with (
                mock.patch("agy_tasks.service.detect_platform", return_value="linux"),
                mock.patch("agy_tasks.service.Path.home", return_value=fake_home),
                mock.patch("subprocess.run") as mock_run,
            ):
                # install
                mock_run.return_value = _completed(returncode=0)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(_make_args("install", tasks_dir, concurrency=3))
                self.assertEqual(rc, 0)
                self.assertTrue(unit_file.is_file())
                unit_text = unit_file.read_text(encoding="utf-8")
                self.assertIn("ExecStart=", unit_text)
                self.assertIn("--concurrency 3", unit_text)
                called_cmds = [call.args[0] for call in mock_run.call_args_list]
                self.assertEqual(
                    called_cmds,
                    [
                        ["systemctl", "--user", "daemon-reload"],
                        ["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT_NAME],
                    ],
                )

                # status
                mock_run.reset_mock()
                mock_run.return_value = _completed(returncode=0, stdout="active\n")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(_make_args("status", tasks_dir))
                self.assertEqual(rc, 0)
                self.assertIn("INSTALLED", out.getvalue())
                self.assertIn("active", out.getvalue())
                mock_run.assert_called_once()
                self.assertEqual(
                    mock_run.call_args.args[0],
                    ["systemctl", "--user", "is-active", SYSTEMD_UNIT_NAME],
                )

                # uninstall (even if disable returns non-zero when already inactive)
                mock_run.reset_mock()
                mock_run.side_effect = [
                    _completed(returncode=1, stderr="not active"),
                    _completed(returncode=0),
                ]
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(_make_args("uninstall", tasks_dir))
                self.assertEqual(rc, 0)
                self.assertFalse(unit_file.exists())
                called_cmds = [call.args[0] for call in mock_run.call_args_list]
                self.assertEqual(
                    called_cmds,
                    [
                        ["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT_NAME],
                        ["systemctl", "--user", "daemon-reload"],
                    ],
                )

    def test_macos_install_status_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            tasks_dir = Path(tmp) / "tasks"
            fake_home.mkdir()
            plist_file = fake_home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

            with (
                mock.patch("agy_tasks.service.detect_platform", return_value="macos"),
                mock.patch("agy_tasks.service.Path.home", return_value=fake_home),
                mock.patch("subprocess.run") as mock_run,
            ):
                # install
                mock_run.side_effect = [
                    _completed(returncode=1),  # quiet unload of non-existent previous agent
                    _completed(returncode=0),  # launchctl load -w
                ]
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(
                        _make_args("install", tasks_dir, concurrency=4, poll_interval=2.0)
                    )
                self.assertEqual(rc, 0)
                self.assertTrue(plist_file.is_file())
                parsed = plistlib.loads(plist_file.read_bytes())
                self.assertEqual(parsed["Label"], LAUNCHD_LABEL)
                self.assertTrue(parsed["RunAtLoad"])
                self.assertTrue(parsed["KeepAlive"])
                called_cmds = [call.args[0] for call in mock_run.call_args_list]
                self.assertEqual(
                    called_cmds,
                    [
                        ["launchctl", "unload", "-w", str(plist_file)],
                        ["launchctl", "load", "-w", str(plist_file)],
                    ],
                )

                # status
                mock_run.reset_mock()
                mock_run.side_effect = None
                mock_run.return_value = _completed(returncode=0, stdout="{\n}\n")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(_make_args("status", tasks_dir))
                self.assertEqual(rc, 0)
                self.assertIn("INSTALLED", out.getvalue())
                self.assertIn("loaded", out.getvalue())
                self.assertEqual(
                    mock_run.call_args.args[0],
                    ["launchctl", "list", LAUNCHD_LABEL],
                )

                # uninstall
                mock_run.reset_mock()
                mock_run.return_value = _completed(returncode=0)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(_make_args("uninstall", tasks_dir))
                self.assertEqual(rc, 0)
                self.assertFalse(plist_file.exists())
                mock_run.assert_called_once()
                self.assertEqual(
                    mock_run.call_args.args[0],
                    ["launchctl", "unload", "-w", str(plist_file)],
                )

    def test_windows_install_status_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tasks_dir = Path(tmp) / "tasks"
            runner_file = tasks_dir.resolve() / WINDOWS_RUNNER_FILENAME

            with (
                mock.patch("agy_tasks.service.detect_platform", return_value="windows"),
                mock.patch("subprocess.run") as mock_run,
            ):
                # install
                mock_run.return_value = _completed(returncode=0, stdout="SUCCESS")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(
                        _make_args("install", tasks_dir, concurrency=2, poll_interval=1.5)
                    )
                self.assertEqual(rc, 0)
                self.assertTrue(runner_file.is_file())
                script_text = runner_file.read_text(encoding="utf-8")
                compile(script_text, str(runner_file), "exec")
                self.assertIn("run_watcher", script_text)

                mock_run.assert_called_once()
                create_cmd = mock_run.call_args.args[0]
                self.assertEqual(create_cmd[:6], ["schtasks", "/Create", "/TN", WINDOWS_TASK_NAME, "/SC", "ONLOGON"])
                self.assertEqual(create_cmd[6], "/TR")
                self.assertIn(str(runner_file), create_cmd[7])
                self.assertEqual(create_cmd[8], "/F")

                # status (installed)
                mock_run.reset_mock()
                mock_run.return_value = _completed(returncode=0, stdout="TaskName: AgyTasksWatcher")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(_make_args("status", tasks_dir))
                self.assertEqual(rc, 0)
                self.assertIn("INSTALLED", out.getvalue())
                self.assertNotIn("NOT INSTALLED", out.getvalue())
                self.assertEqual(
                    mock_run.call_args.args[0],
                    ["schtasks", "/Query", "/TN", WINDOWS_TASK_NAME],
                )

                # uninstall
                mock_run.reset_mock()
                mock_run.return_value = _completed(returncode=1, stderr="ERROR: The system cannot find the file specified.")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(_make_args("uninstall", tasks_dir))
                self.assertEqual(rc, 0)
                self.assertFalse(runner_file.exists())
                self.assertEqual(
                    mock_run.call_args.args[0],
                    ["schtasks", "/Delete", "/TN", WINDOWS_TASK_NAME, "/F"],
                )

                # status (not installed)
                mock_run.reset_mock()
                mock_run.return_value = _completed(returncode=1)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = handle_service_command(_make_args("status", tasks_dir))
                self.assertEqual(rc, 0)
                self.assertIn("NOT INSTALLED", out.getvalue())

    def test_cli_service_status_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tasks_dir = Path(tmp) / "tasks"
            with (
                mock.patch("agy_tasks.service.detect_platform", return_value="windows"),
                mock.patch("subprocess.run", return_value=_completed(returncode=1)),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli_main(["service", "status", "--tasks-dir", str(tasks_dir)])
            self.assertEqual(rc, 0)
            self.assertIn("NOT INSTALLED", out.getvalue())


if __name__ == "__main__":
    unittest.main()
