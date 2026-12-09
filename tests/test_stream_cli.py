import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, patch


STREAM_PATH = Path(__file__).resolve().parents[1] / "bin" / "stream.py"
spec = importlib.util.spec_from_file_location("stream", STREAM_PATH)
stream = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stream)


class StreamCliTests(unittest.TestCase):
    def run_cli(self, *arguments):
        return subprocess.run(
            [sys.executable, str(STREAM_PATH), *arguments],
            capture_output=True,
            text=True,
        )

    def test_help_exits_with_zero(self):
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout)

    def test_invalid_argument_exits_with_two(self):
        result = self.run_cli("--id", "test-device", "--unknown")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("unrecognized arguments: --unknown", result.stderr)

    def test_missing_required_argument_exits_with_two(self):
        result = self.run_cli("--file", "sample.mp3")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("the following arguments are required: -i/--id", result.stderr)

    def test_no_action_exits_with_two(self):
        result = self.run_cli("--id", "test-device")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Nothing to do", result.stdout)

    def test_file_success_returns_zero(self):
        arguments = ["stream.py", "--id", "test-device", "--file", "sample.mp3"]
        with patch.object(sys, "argv", arguments), \
                patch.object(stream.AtvWrapper, "connect", AsyncMock(return_value=True)), \
                patch.object(stream.AtvWrapper, "close") as close, \
                patch.object(stream.AtvStreamer, "internal_stream_file", new_callable=AsyncMock) as play:
            self.assertEqual(stream.main(), 0)
            play.assert_awaited_once()
            close.assert_called_once()

    def test_file_connection_failure_returns_one(self):
        arguments = ["stream.py", "--id", "test-device", "--file", "sample.mp3"]
        with patch.object(sys, "argv", arguments), \
                patch.object(stream.AtvWrapper, "connect", AsyncMock(return_value=False)), \
                patch.object(stream.AtvStreamer, "internal_stream_file", new_callable=AsyncMock) as play, \
                self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(stream.main(), 1)
            self.assertIn("Could not connect to ATV id: test-device", logs.output[0])
            play.assert_not_awaited()
