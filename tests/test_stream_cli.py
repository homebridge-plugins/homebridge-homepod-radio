import asyncio
import importlib.util
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch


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


class StreamOperationTests(unittest.TestCase):
    def setUp(self):
        self.device = Mock()
        self.device.audio.set_volume = AsyncMock()
        self.connect = self.start_patch(
            patch.object(stream.pyatv, "connect", AsyncMock(return_value=self.device))
        )
        self.scan = self.start_patch(patch.object(
            stream.pyatv, "scan",
            AsyncMock(return_value=[SimpleNamespace(name="test-device", address="127.0.0.1")]),
        ))
        self.device.stream.stream_file = AsyncMock()
        self.ffmpeg = Mock(returncode=0)
        self.ffmpeg.stdout.at_eof.return_value = True
        self.ffmpeg.wait = AsyncMock(return_value=0)
        self.ffmpeg.communicate = AsyncMock()
        self.spawn = self.start_patch(
            patch.object(stream.asp, "create_subprocess_exec", AsyncMock(return_value=self.ffmpeg))
        )

    def start_patch(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def run_operation(self, *arguments):
        with patch.object(sys, "argv", ["stream.py", "--id", "test-device", *arguments]):
            return stream.main()

    def test_playback_succeeds_after_requested_volume_succeeds_on_third_attempt(self):
        for arguments in (("--stream_url", "http://radio"), ("--file", "sample.mp3")):
            with self.subTest(arguments=arguments):
                self.device.reset_mock()
                unavailable = RuntimeError("volume unavailable")
                self.device.audio.set_volume.side_effect = [unavailable, unavailable, None]

                async def play(*args):
                    self.assertEqual(self.device.audio.set_volume.await_args_list, [call(20)] * 3)

                self.device.stream.stream_file.side_effect = play
                with self.assertLogs(stream._LOGGER, level="ERROR"):
                    self.assertEqual(self.run_operation(*arguments, "--volume", "20"), 0)
                self.device.stream.stream_file.assert_awaited_once()
                self.device.close.assert_called_once()

    def test_playback_aborts_when_requested_volume_retries_are_exhausted(self):
        for arguments in (("--stream_url", "http://radio"), ("--file", "sample.mp3")):
            with self.subTest(arguments=arguments):
                self.device.reset_mock()
                self.device.audio.set_volume.side_effect = RuntimeError("volume unavailable")
                with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
                    self.assertEqual(self.run_operation(*arguments, "--volume", "20"), 1)
                messages = "\n".join(logs.output)
                self.assertIn("ATV set volume attempt 3/3 failed: volume unavailable", messages)
                self.assertIn("Playback aborted: could not set requested volume to 20", messages)
                self.assertEqual(self.device.audio.set_volume.await_args_list, [call(20)] * 3)
                self.device.stream.stream_file.assert_not_awaited()
                self.spawn.assert_not_awaited()
                self.device.close.assert_called_once()

    def test_zero_volume_leaves_device_volume_unchanged(self):
        self.assertEqual(self.run_operation("--stream_url", "http://radio", "--volume", "0"), 0)
        self.device.audio.set_volume.assert_not_awaited()
        self.device.stream.stream_file.assert_awaited_once()

    def test_radio_connection_failure(self):
        self.scan.return_value = []
        with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(self.run_operation("--stream_url", "http://radio"), 1)
        self.assertIn("Could not connect to ATV id: test-device", "\n".join(logs.output))
        self.spawn.assert_not_awaited()

    def test_playlist_retries_only_the_current_file_and_advances_on_success(self):
        self.check_playlist_retries(later_file_succeeds=True)

    def test_playlist_stops_when_current_file_exhausts_attempts(self):
        self.check_playlist_retries(later_file_succeeds=False)

    def check_playlist_retries(self, *, later_file_succeeds):
        unavailable = RuntimeError("receiver unavailable")
        outcomes = [None, unavailable, unavailable]
        outcomes.extend([None, None] if later_file_succeeds else [unavailable])
        self.device.stream.stream_file.side_effect = outcomes

        with TemporaryDirectory() as directory:
            playlist = Path(directory) / "tracks.m3u"
            playlist.write_text("first.mp3\nsecond.mp3\nthird.mp3\n", encoding="utf-8")
            with patch.object(stream.asyncio, "sleep", new_callable=AsyncMock) as sleep, \
                    self.assertLogs(stream._LOGGER, level="ERROR") as logs:
                self.assertEqual(
                    self.run_operation("--file", str(playlist)), 0 if later_file_succeeds else 1,
                )
            expected_files = ["first.mp3"] + ["second.mp3"] * 3
            if later_file_succeeds:
                expected_files.append("third.mp3")
            self.assertEqual(
                [attempt.args[0] for attempt in self.device.stream.stream_file.await_args_list],
                [str(Path(directory) / filename) for filename in expected_files],
            )
        self.assertEqual(sleep.await_args_list, [call(1)] * (3 if later_file_succeeds else 1))
        last_failure = 2 if later_file_succeeds else 3
        self.assertIn(f"ATV file streaming attempt {last_failure}/3 failed", "\n".join(logs.output))
        self.device.close.assert_called_once()

    def test_radio_succeeds_on_third_attempt(self):
        unavailable = RuntimeError("receiver unavailable")
        self.device.stream.stream_file.side_effect = [unavailable, unavailable, None]
        with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(self.run_operation("--stream_url", "http://radio"), 0)
        self.assertIn("ATV radio streaming attempt 2/3 failed", "\n".join(logs.output))
        self.assertEqual(self.device.stream.stream_file.await_count, 3)
        self.spawn.assert_awaited_once()
        self.ffmpeg.communicate.assert_awaited_once()
        self.device.close.assert_called_once()

    def test_radio_exhausts_stream_retries(self):
        self.device.stream.stream_file.side_effect = RuntimeError("receiver unavailable")
        with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(self.run_operation("--stream_url", "http://radio"), 1)
        self.assertIn("ATV radio streaming attempt 3/3 failed: receiver unavailable", "\n".join(logs.output))
        self.assertEqual(self.device.stream.stream_file.await_count, 3)
        self.device.close.assert_called_once()

    def test_radio_timeouts_are_failures_without_local_retry(self):
        for error in (TimeoutError("read timed out"), TimeoutError("TEARDOWN timed out")):
            with self.subTest(error=error), self.assertLogs(stream._LOGGER, level="ERROR") as logs:
                self.device.stream.stream_file.reset_mock()
                self.device.close.reset_mock()
                self.device.stream.stream_file.side_effect = error
                self.assertEqual(self.run_operation("--stream_url", "http://radio"), 1)
                self.assertIn(str(error), "\n".join(logs.output))
                self.device.stream.stream_file.assert_awaited_once()
                self.device.close.assert_called_once()

    def test_radio_ffmpeg_failure_after_playback_reaches_eof(self):
        self.ffmpeg.wait.return_value = 3
        with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(self.run_operation("--stream_url", "http://radio"), 1)
        self.assertIn("ffmpeg exited with status 3", "\n".join(logs.output))

    def test_radio_ffmpeg_start_failure_closes_device(self):
        self.spawn.side_effect = FileNotFoundError("ffmpeg not found")
        with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(self.run_operation("--stream_url", "http://radio"), 1)
        self.assertIn("ffmpeg not found", "\n".join(logs.output))
        self.device.close.assert_called_once()

    def test_standalone_volume_succeeds_on_last_attempt(self):
        unavailable = RuntimeError("volume unavailable")
        self.device.audio.set_volume.side_effect = [unavailable, unavailable, None]
        with self.assertLogs(stream._LOGGER, level="ERROR"):
            self.assertEqual(self.run_operation("--volume", "20"), 0)
        self.assertEqual(self.device.audio.set_volume.await_args_list, [call(20)] * 3)
        self.device.close.assert_called_once()

    def test_standalone_volume_connection_failure_skips_volume(self):
        self.scan.return_value = []
        with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(self.run_operation("--volume", "20"), 1)
        self.assertIn("Could not connect to ATV id: test-device", "\n".join(logs.output))
        self.device.audio.set_volume.assert_not_awaited()

    def test_standalone_volume_connection_exception(self):
        self.connect.side_effect = RuntimeError("connection refused")
        with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(self.run_operation("--volume", "20"), 1)
        self.assertIn("connection refused", "\n".join(logs.output))
        self.device.audio.set_volume.assert_not_awaited()

    def test_standalone_volume_exhausts_retries(self):
        self.device.audio.set_volume.side_effect = RuntimeError("volume unavailable")
        with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(self.run_operation("--volume", "20"), 1)
        self.assertIn("ATV set volume attempt 3/3 failed: volume unavailable", "\n".join(logs.output))
        self.assertEqual(self.device.audio.set_volume.await_args_list, [call(20)] * 3)
        self.device.close.assert_called_once()

    def test_radio_cancellation_cleans_up_and_propagates(self):
        async def cancel_radio():
            started = asyncio.Event()

            async def play(*args):
                started.set()
                await asyncio.Future()

            self.device.stream.stream_file.side_effect = play
            self.ffmpeg.returncode = None
            task = asyncio.create_task(stream.appstart(asyncio.get_running_loop()))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        with patch.object(sys, "argv", ["stream.py", "--id", "test-device", "--stream_url", "http://radio"]):
            asyncio.run(cancel_radio())
        self.ffmpeg.kill.assert_called_once()
        self.ffmpeg.communicate.assert_awaited_once()
        self.device.close.assert_called_once()

    def test_keyboard_interrupt_exits_successfully(self):
        with patch.object(stream, "appstart", AsyncMock(side_effect=KeyboardInterrupt)):
            self.assertEqual(stream.main(), 0)
