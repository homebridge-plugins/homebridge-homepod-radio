import asyncio
import importlib.util
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from pyatv import exceptions as atv_exceptions
from pyatv.storage.file_storage import FileStorage
from pyatv.support.rtsp import RtspSession

from miniaudio import DecodeError


STREAM_PATH = Path(__file__).resolve().parents[1] / "bin" / "stream.py"
spec = importlib.util.spec_from_file_location("stream", STREAM_PATH)
stream = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(STREAM_PATH.parent), *sys.path]):
    spec.loader.exec_module(stream)


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        scan = patch.object(stream.pyatv, "scan", new_callable=AsyncMock)
        self.scan = scan.start()
        self.addCleanup(scan.stop)
        connect = patch.object(stream.pyatv, "connect", new_callable=AsyncMock)
        self.connect = connect.start()
        self.addCleanup(connect.stop)

    def receiver(self, name, *protocols):
        return SimpleNamespace(
            name=name, address="127.0.0.1",
            get_service={protocol: object() for protocol in protocols}.get,
        )

    async def connect_to(self, identifier):
        wrapper = stream.AtvWrapper(identifier, self.loop, stream._LOGGER)
        self.connect.return_value = Mock()
        return await wrapper.connect()

    async def test_identifier_discovery_and_name_fallback(self):
        for identifier in ("4a:A8:53:82:93:7c", "4aA85382937c"):
            for fallback in (False, True):
                with self.subTest(identifier=identifier, fallback=fallback):
                    self.scan.reset_mock()
                    self.connect.reset_mock()
                    receiver = self.receiver(identifier, stream.Protocol.RAOP)
                    self.scan.side_effect = [[], [receiver]] if fallback else [[receiver]]
                    await self.connect_to(identifier)
                    expected = [call(self.loop, identifier=identifier, timeout=5)]
                    if fallback:
                        expected.append(call(self.loop, timeout=5))
                    self.assertEqual(self.scan.await_args_list, expected)
                    self.connect.assert_awaited_once_with(receiver, self.loop)

    async def test_name_discovery_requires_exact_name_and_raop(self):
        name = "Living Room"
        other_name = self.receiver("living room", stream.Protocol.RAOP)
        no_raop = self.receiver(name, stream.Protocol.AirPlay)
        first_match = self.receiver(name, stream.Protocol.AirPlay, stream.Protocol.RAOP)
        duplicate = self.receiver(name, stream.Protocol.RAOP)
        self.scan.return_value = [other_name, no_raop, first_match, duplicate]
        await self.connect_to(name)
        self.scan.assert_awaited_once_with(self.loop, timeout=5)
        self.connect.assert_awaited_once_with(first_match, self.loop)

    async def test_name_discovery_rejects_devices_without_raop(self):
        name = "Living Room"
        self.scan.return_value = [self.receiver(name, stream.Protocol.AirPlay)]
        with self.assertLogs(stream._LOGGER, level="ERROR"):
            self.assertFalse(await self.connect_to(name))
        self.connect.assert_not_awaited()


    async def test_homeview_cli_loads_native_storage_for_file_radio_and_volume(self):
        identifier = "4a:A8:53:82:93:7c"
        receiver = self.receiver(identifier, stream.Protocol.RAOP, stream.Protocol.AirPlay)
        device = Mock()
        device.close.return_value = set()
        device.audio.set_volume = AsyncMock()
        self.connect.return_value = device
        with TemporaryDirectory() as folder:
            credentials = Path(folder) / "pairing credentials.json"
            credentials.write_text(
                '{"version":1,"devices":[{"protocols":{'
                '"raop":{"identifier":"4aA85382937c","credentials":"raop-credential"},'
                '"airplay":{"identifier":"4a:A8:53:82:93:7c","credentials":"airplay-credential","mrp_tunnel":"force"}'
                '}}]}',
                encoding="utf-8",
            )
            for action in (["--file", "sample.mp3"], ["--stream_url", "https://example.com/live"], []):
                with self.subTest(action=action):
                    self.scan.reset_mock(side_effect=True)
                    self.connect.reset_mock()
                    device.audio.set_volume.reset_mock()
                    # Stop radio after its pre-play volume stage, before launching ffmpeg.
                    device.audio.set_volume.side_effect = OSError("volume unavailable") if "--stream_url" in action else None
                    self.scan.side_effect = [[], [receiver]]
                    args = ["stream.py", "--id", identifier, "--storage-filename", str(credentials), "--volume", "25", *action]
                    with patch.object(sys, "argv", args), \
                            patch.object(stream.AtvStreamer, "internal_stream_file", new_callable=AsyncMock, return_value=0):
                        result = await stream.appstart(self.loop)
                    self.assertEqual(result, 1 if "--stream_url" in action else 0)
                    storage = self.connect.await_args.kwargs["storage"]
                    self.assertIsInstance(storage, FileStorage)
                    settings = storage.storage_model.devices[0].protocols
                    self.assertEqual(settings.raop.credentials, "raop-credential")
                    self.assertEqual(settings.airplay.credentials, "airplay-credential")
                    self.assertEqual(settings.airplay.mrp_tunnel.value, "force")
                    self.assertEqual(self.scan.await_args_list, [
                        call(self.loop, identifier=identifier, timeout=5, storage=storage),
                        call(self.loop, timeout=5, storage=storage),
                    ])
                    self.connect.assert_awaited_once_with(receiver, self.loop, storage=storage)
                    device.audio.set_volume.assert_any_await(25)

    async def test_invalid_homeview_storage_fails_before_discovery(self):
        with TemporaryDirectory() as folder:
            corrupt = Path(folder) / "corrupt.json"
            corrupt.write_text("invalid JSON", encoding="utf-8")
            unsupported = Path(folder) / "unsupported.json"
            unsupported.write_text('{"version":999,"devices":[]}', encoding="utf-8")
            for file in (Path(folder) / "missing.json", corrupt, unsupported, Path(folder)):
                with self.subTest(file=file):
                    args = ["stream.py", "--id", "HomeView", "--storage-filename", str(file), "--volume", "25"]
                    with patch.object(sys, "argv", args), self.assertLogs(stream._LOGGER, level="ERROR") as logs:
                        self.assertEqual(await stream.appstart(self.loop), 1)
                    self.assertIn(f"Could not load HomeView pairing credentials file: {file}", logs.output[-1])
        self.scan.assert_not_awaited()
        self.connect.assert_not_awaited()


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
                patch.object(stream.AtvStreamer, "internal_stream_file", new_callable=AsyncMock, return_value=0) as play:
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
        self.device.close.return_value = set()
        self.device.audio.set_volume = AsyncMock()
        self.connect = self.start_patch(
            patch.object(stream.pyatv, "connect", AsyncMock(return_value=self.device))
        )
        self.scan = self.start_patch(patch.object(
            stream.pyatv, "scan",
            AsyncMock(return_value=[SimpleNamespace(
                name="test-device", address="127.0.0.1", get_service=lambda _: stream.Protocol.RAOP,
            )]),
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

    def test_failed_rtsp_teardown_is_unsafe_even_when_close_succeeds(self):
        for arguments in (("--file", "sample.mp3"), ("--stream_url", "http://radio")):
            with self.subTest(arguments=arguments):
                self.device.reset_mock()
                exchange = AsyncMock(side_effect=asyncio.TimeoutError("TEARDOWN timed out"))
                rtsp = RtspSession(Mock())
                rtsp.exchange = exchange

                async def play(*args):
                    await rtsp.teardown("session")

                self.device.stream.stream_file.side_effect = play
                with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
                    self.assertEqual(self.run_operation(*arguments), 3)
                self.assertIn("Receiver did not confirm RTSP TEARDOWN", "\n".join(logs.output))
                exchange.assert_awaited_once_with("TEARDOWN", headers={"Session": "session"})
                self.device.stream.stream_file.assert_awaited_once()
                self.device.close.assert_called_once()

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
        unavailable = atv_exceptions.ConnectionLostError("receiver unavailable")
        self.check_playlist(
            [None, unavailable, unavailable, None, None],
            ["first.mp3"] + ["second.mp3"] * 3 + ["third.mp3"],
            successful_files=3,
        )

    def test_playlist_continues_after_middle_file_exhausts_attempts(self):
        self.check_playlist(
            [None, FileNotFoundError("receiver unavailable"),
             atv_exceptions.ProtocolError("receiver unavailable"),
             DecodeError("receiver unavailable"), None],
            ["first.mp3"] + ["second.mp3"] * 3 + ["third.mp3"],
            successful_files=2, failed_files=("second.mp3",),
        )

    def test_playlist_reports_multiple_failures(self):
        unavailable = atv_exceptions.ConnectionLostError("receiver unavailable")
        self.check_playlist(
            [unavailable] * 6 + [None],
            ["first.mp3"] * 3 + ["second.mp3"] * 3 + ["third.mp3"],
            successful_files=1, failed_files=("first.mp3", "second.mp3"),
        )

    def test_playlist_reports_all_failures(self):
        unavailable = atv_exceptions.ConnectionLostError("receiver unavailable")
        self.check_playlist(
            [unavailable] * 9,
            ["first.mp3"] * 3 + ["second.mp3"] * 3 + ["third.mp3"] * 3,
            successful_files=0, failed_files=("first.mp3", "second.mp3", "third.mp3"),
        )

    def test_single_file_exhaustion_returns_one(self):
        self.device.stream.stream_file.side_effect = atv_exceptions.ConnectionLostError("receiver unavailable")
        with self.assertLogs(stream._LOGGER, level="ERROR") as logs:
            self.assertEqual(self.run_operation("--file", "sample.mp3"), 1)
        self.assertEqual(
            [attempt.args[0] for attempt in self.device.stream.stream_file.await_args_list],
            ["sample.mp3"] * 3,
        )
        self.assertIn("attempt 3/3 failed for sample.mp3: receiver unavailable", logs.output[-2])
        self.assertIn("1/1 files failed", logs.output[-1])
        self.device.close.assert_called_once()

    def test_playlist_cancellation_stops_playback_and_closes_device(self):
        self.device.stream.stream_file.side_effect = [
            None, atv_exceptions.ConnectionLostError("receiver unavailable"), asyncio.CancelledError(),
        ]
        with TemporaryDirectory() as directory:
            playlist = Path(directory) / "tracks.m3u"
            playlist.write_text("first.mp3\nsecond.mp3\nthird.mp3\n", encoding="utf-8")
            with patch.object(stream.asyncio, "sleep", new_callable=AsyncMock) as sleep, \
                    self.assertLogs(stream._LOGGER, level="ERROR") as logs:
                with self.assertRaises(asyncio.CancelledError):
                    self.run_operation("--file", str(playlist))
            self.assertEqual(
                [attempt.args[0] for attempt in self.device.stream.stream_file.await_args_list],
                [str(playlist.parent / name) for name in ("first.mp3", "second.mp3", "second.mp3")],
            )
        sleep.assert_awaited_once_with(1)
        self.assertEqual(len(logs.output), 1)
        self.device.close.assert_called_once()

    def test_unexpected_file_error_stops_playlist_and_logs_traceback(self):
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped), TemporaryDirectory() as directory:
                self.device.reset_mock()
                playlist = Path(directory) / "tracks.m3u"
                playlist.write_text("first.mp3\nsecond.mp3\n", encoding="utf-8")

                async def play(*args):
                    try:
                        raise TypeError("unexpected playback bug")
                    except TypeError as ex:
                        if wrapped:
                            raise atv_exceptions.ProtocolError("streaming failed") from ex
                        raise

                self.device.stream.stream_file.side_effect = play
                with patch.object(stream.asyncio, "sleep", new_callable=AsyncMock) as sleep, \
                        self.assertLogs(stream._LOGGER, level="ERROR") as logs:
                    self.assertEqual(self.run_operation("--file", str(playlist)), 1)
                self.device.stream.stream_file.assert_awaited_once()
                self.assertEqual(self.device.stream.stream_file.await_args.args[0],
                                 str(playlist.parent / "first.mp3"))
                sleep.assert_not_awaited()
                self.device.close.assert_called_once()
                self.assertEqual(len(logs.output), 1)
                self.assertIn("Operation failed", logs.output[0])
                self.assertIn("Traceback (most recent call last)", logs.output[0])
                self.assertIn("TypeError: unexpected playback bug", logs.output[0])

    def check_playlist(self, outcomes, expected_files, *, successful_files, failed_files=()):
        self.device.stream.stream_file.side_effect = outcomes
        with TemporaryDirectory() as directory:
            playlist = Path(directory) / "tracks.m3u"
            playlist.write_text("first.mp3\nsecond.mp3\nthird.mp3\n", encoding="utf-8")
            with patch.object(stream.asyncio, "sleep", new_callable=AsyncMock) as sleep, \
                    self.assertLogs(stream._LOGGER, level="ERROR") as logs:
                self.assertEqual(self.run_operation("--file", str(playlist)), int(bool(failed_files)))
            self.assertEqual(
                [attempt.args[0] for attempt in self.device.stream.stream_file.await_args_list],
                [str(playlist.parent / name) for name in expected_files],
            )
            messages = "\n".join(logs.output)
            for filename in failed_files:
                self.assertIn(
                    f"attempt 3/3 failed for {playlist.parent / filename}: receiver unavailable",
                    messages,
                )
        self.assertEqual(sleep.await_args_list, [call(1)] * successful_files)
        self.assertEqual(messages.count("files failed"), int(bool(failed_files)))
        if failed_files:
            self.assertIn(f"{len(failed_files)}/3 files failed", logs.output[-1])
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
