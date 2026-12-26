from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

import backlight


class BacklightTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.device = self.root / "10-0045"
        self.device.mkdir()
        self.power = self.device / "bl_power"
        self.power.write_text("0")
        (self.device / "brightness").write_text("123")
        (self.device / "max_brightness").write_text("255")
        self.config = self.root / "config" / "backlight"
        for mock in (
            patch.multiple(backlight, DEVICE=self.device, POWER=self.power, CONFIG=self.config),
            patch("backlight.signal"), patch("builtins.print"),
            patch("backlight.os.getuid", return_value=1000, create=True),
            patch.object(Path, "home", return_value=self.root),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        runner = patch("backlight.subprocess.run")
        self.run = runner.start()
        self.addCleanup(runner.stop)

    def test_overnight_restart_and_early_wake_leave_brightness_alone(self):
        for hour, power in [(21, "0"), (22, "4"), (23, "4"), (0, "4"), (6, "4"), (7, "4"), (8, "0")]:
            if hour == 7:
                self.power.write_text("0")
            backlight.apply_schedule(self.root, hour)
            self.assertEqual(backlight.read_power(), power)
        self.assertEqual((self.device / "brightness").read_text(), "123")
        self.run.assert_not_called()

    def test_failed_wake_retries_and_manual_off_is_respected(self):
        backlight.apply_schedule(self.root, 2)
        with patch("backlight.set_power", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                backlight.apply_schedule(self.root, 8)
        backlight.apply_schedule(self.root, 9)
        self.assertEqual(backlight.read_power(), "0")
        self.power.write_text("4")
        backlight.apply_schedule(self.root, 10)
        self.assertEqual(backlight.read_power(), "4")
        backlight.apply_schedule(self.root, 10, wake=True)
        self.assertEqual(backlight.read_power(), "0")

    @patch("backlight.time.sleep", side_effect=KeyboardInterrupt)
    def test_interrupted_test_restores_original(self, sleep):
        with self.assertRaises(KeyboardInterrupt):
            backlight.test_panel()
        sleep.assert_called_once_with(5)
        self.assertEqual(backlight.read_power(), "0")

    @patch("builtins.input", return_value="no")
    @patch("backlight.time.sleep")
    def test_decline_leaves_no_installation(self, sleep, prompt):
        sleep.side_effect = lambda seconds: self.assertEqual(backlight.read_power(), "4")
        backlight.setup()
        sleep.assert_called_once_with(5)
        self.assertEqual(backlight.read_power(), "0")
        self.run.assert_not_called()
        self.assertFalse(self.config.exists())

    @patch("builtins.input", return_value="yes")
    @patch("backlight.time.sleep")
    def test_enable_after_confirmation(self, sleep, prompt):
        backlight.setup()
        self.assertEqual(self.config.read_text().strip(), "10-0045")
        self.assertTrue((self.root / ".config/systemd/user/flighttracker-display.timer").exists())
        rule = self.run.call_args_list[0].kwargs["input"]
        self.assertIn('KERNEL=="10-0045"', rule)
        self.assertIn(f"chown 1000 {self.power}", rule)
        self.run.assert_called_with(["systemctl", "--user", "enable", "--now",
                                     "flighttracker-display.timer"], check=True)

    @patch("backlight.os.access", return_value=False)
    @patch("backlight.time.sleep")
    def test_privileged_writes_only_target_panel_power(self, sleep, access):
        def sudo(command, **kwargs):
            if "tee" in command:
                self.assertEqual(command, ["sudo", "-n", "tee", str(self.power)])
                self.power.write_text(kwargs["input"])
        self.run.side_effect = sudo
        backlight.test_panel()
        self.assertEqual(self.run.call_args_list[0], call(["sudo", "-v"], check=True))
        self.assertEqual([c.kwargs["input"] for c in self.run.call_args_list[1:]], ["4\n", "0\n"])
        self.assertEqual(backlight.read_power(), "0")

    def test_rejected_power_write_does_not_offer_install(self):
        self.run.side_effect = subprocess.CalledProcessError(1, "sudo")
        with patch("backlight.os.access", return_value=False), patch("builtins.input") as prompt:
            with self.assertRaises(subprocess.CalledProcessError):
                backlight.setup()
        prompt.assert_not_called()
        self.assertFalse(self.config.exists())
