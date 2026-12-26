from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

import display_schedule as display


class DisplayScheduleTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.runtime = Path(temp.name)
        self.socket = self.runtime / "wayland-1"
        self.socket.touch()
        self.panel = "DSI-2"
        sockets = patch.object(Path, "is_socket", return_value=True)
        sockets.start()
        self.addCleanup(sockets.stop)
        command = patch.object(display, "wlopm")
        self.wlopm = command.start()
        self.addCleanup(command.stop)
        self.wlopm.return_value = "HDMI-A-1 on\nDSI-2 on\n"

    def test_full_local_day_and_retry_until_wake_is_confirmed(self):
        display.apply_schedule(self.runtime, 21)
        self.wlopm.assert_not_called()
        display.apply_schedule(self.runtime, 22)
        self.wlopm.assert_called_with(self.socket, "--off", self.panel)
        self.wlopm.return_value = "DSI-2 off\n"
        for hour in (23, 0, 6, 7):
            display.apply_schedule(self.runtime, hour)
            self.wlopm.assert_called_with(self.socket)
        for hour in (8, 9):
            display.apply_schedule(self.runtime, hour)
            self.wlopm.assert_called_with(self.socket, "--on", self.panel)
        self.wlopm.return_value = "DSI-2 on\n"
        display.apply_schedule(self.runtime, 10)
        self.wlopm.reset_mock()
        display.apply_schedule(self.runtime, 12)
        self.wlopm.assert_not_called()

    def test_night_startup_and_panel_waking_early(self):
        for hour in (1, 3, 7):
            display.apply_schedule(self.runtime, hour)
            self.wlopm.assert_called_with(self.socket, "--off", self.panel)

    def test_stale_off_report_cannot_skip_night_or_force_wakes_all_day(self):
        self.wlopm.return_value = "DSI-1 off"
        display.apply_schedule(self.runtime, 22)
        self.wlopm.assert_called_with(self.socket, "--off", "DSI-1")
        display.apply_schedule(self.runtime, 0)
        self.wlopm.assert_called_with(self.socket)
        for _ in range(3):
            display.apply_schedule(self.runtime, 8)
            self.wlopm.assert_called_with(self.socket, "--on", "DSI-1")
        self.wlopm.reset_mock()
        display.apply_schedule(self.runtime, 9)
        self.wlopm.assert_not_called()
        display.apply_schedule(self.runtime, 9, wake=True)
        self.wlopm.assert_called_with(self.socket, "--on", "DSI-1")

    def test_prefers_active_panel_and_wakes_same_connector(self):
        self.wlopm.return_value = "DSI-1 off\nDSI-2 on"
        display.apply_schedule(self.runtime, 23)
        self.wlopm.assert_called_with(self.socket, "--off", "DSI-2")
        self.wlopm.return_value = "DSI-1 on\nDSI-2 off"
        display.apply_schedule(self.runtime, 8)
        self.wlopm.assert_called_with(self.socket, "--on", "DSI-2")

    def test_failed_off_is_retried_even_when_status_is_off(self):
        self.wlopm.side_effect = ["DSI-1 off", subprocess.CalledProcessError(1, "wlopm"),
                                  "DSI-1 off", ""]
        with self.assertRaises(subprocess.CalledProcessError):
            display.apply_schedule(self.runtime, 23)
        display.apply_schedule(self.runtime, 23)
        self.wlopm.assert_called_with(self.socket, "--off", "DSI-1")

    @patch("display_schedule.time.monotonic", return_value=10)
    @patch("builtins.print")
    @patch("display_schedule.time.sleep")
    def test_stale_off_report_still_runs_full_test(self, sleep, _print, _clock):
        self.wlopm.return_value = "DSI-1 off"
        display.test_panel(self.runtime)
        actions = [c for c in self.wlopm.call_args_list if len(c.args) > 1]
        self.assertEqual(actions, [call(self.socket, option, "DSI-1")
                                   for option in ("--on", "--off", "--on")])
        self.assertIn(call(5), sleep.call_args_list)

    def test_skips_broken_socket_and_ignores_other_outputs(self):
        stale = self.runtime / "wayland-0"
        stale.touch()
        self.wlopm.side_effect = [subprocess.TimeoutExpired("wlopm", 5), "HDMI-A-1 on\nNOOP-1 on"]
        with self.assertRaisesRegex(RuntimeError, "No DSI"):
            display.apply_schedule(self.runtime, 23)
        self.assertEqual(self.wlopm.call_args_list, [call(stale), call(self.socket)])

    @patch("display_schedule.time.monotonic", return_value=10)
    @patch("builtins.print")
    @patch("display_schedule.time.sleep", side_effect=KeyboardInterrupt)
    def test_interrupted_test_still_wakes_panel(self, sleep, _print, _clock):
        with self.assertRaises(KeyboardInterrupt):
            display.test_panel(self.runtime)
        sleep.assert_called_once_with(5)
        self.assertEqual(self.wlopm.call_args_list, [
            call(self.socket), call(self.socket), call(self.socket, "--off", self.panel),
            call(self.socket), call(self.socket, "--on", self.panel),
        ])


class DisplayCommandTest(unittest.TestCase):
    @patch("display_schedule.subprocess.run")
    def test_compositor_error_is_detected_even_with_zero_exit_status(self, run):
        run.return_value = subprocess.CompletedProcess(["wlopm"], 0, "", "ERROR: Setting power mode failed")
        with self.assertRaisesRegex(RuntimeError, "Setting power mode failed"):
            display.wlopm(Path("/run/user/1000/wayland-0"), "--off", "DSI-1")

    @patch("display_schedule.subprocess.run")
    def test_command_targets_discovered_socket(self, run):
        run.return_value = subprocess.CompletedProcess(["wlopm"], 0, "", "")
        socket = Path("/run/user/1000/wayland-1")
        display.wlopm(socket, "--on", "DSI-2")
        self.assertEqual(run.call_args.args[0], ["wlopm", "--on", "DSI-2"])
        self.assertEqual(run.call_args.kwargs["env"]["WAYLAND_DISPLAY"], str(socket))
        self.assertTrue(run.call_args.kwargs["check"])
