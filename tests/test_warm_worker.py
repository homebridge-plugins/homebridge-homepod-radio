import asyncio
import importlib.util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from pyatv.exceptions import ConnectionLostError, ProtocolError


WORKER_PATH = Path(__file__).resolve().parents[1] / "bin" / "warm-worker.py"
spec = importlib.util.spec_from_file_location("warm_worker", WORKER_PATH)
worker = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(WORKER_PATH.parent), *sys.path]):
    spec.loader.exec_module(worker)


class WarmWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.device = Mock()
        self.device.audio.set_volume = AsyncMock()
        self.device.stream.stream_file = AsyncMock()
        self.conn = worker.WarmConnection("test-device", asyncio.get_running_loop())
        self.conn.atv = self.device

    async def test_volume_exhaustion_aborts_and_closes(self):
        self.device.audio.set_volume.side_effect = ConnectionLostError("volume unavailable")
        with self.assertLogs(worker._LOGGER, level="ERROR") as logs:
            self.assertFalse(await self.conn.play("sample.mp3", 25, "title"))
        self.assertIn("Playback aborted", logs.output[-1])
        self.assertEqual(self.device.audio.set_volume.await_args_list, [call(25.0)] * 3)
        self.device.stream.stream_file.assert_not_awaited()
        self.device.close.assert_called_once()

    async def test_third_volume_attempt_precedes_first_file(self):
        failure = TimeoutError("volume timeout")
        self.device.audio.set_volume.side_effect = [failure, failure, None]

        async def play(*args):
            self.assertEqual(self.device.audio.set_volume.await_count, 3)

        self.device.stream.stream_file.side_effect = play
        with self.assertLogs(worker._LOGGER, level="ERROR"), \
                patch.object(worker.asyncio, "sleep", new_callable=AsyncMock):
            self.assertTrue(await self.conn.play("sample.mp3", 25, "title"))
        self.device.close.assert_not_called()

    async def test_partial_playlist_failure_skips_exhausted_entry_without_replaying(self):
        failure = ConnectionLostError("receiver unavailable")
        self.device.stream.stream_file.side_effect = [None, failure, failure, failure, failure, None]
        with TemporaryDirectory() as folder:
            playlist = Path(folder) / "list.m3u"
            playlist.write_text("first.mp3\nbroken.mp3\nlast.mp3\n")
            with self.assertLogs(worker._LOGGER, level="ERROR") as logs, \
                    patch.object(worker.asyncio, "sleep", new_callable=AsyncMock) as sleep:
                self.assertFalse(await self.conn.play(str(playlist), 0, "title"))

        files = [Path(entry.args[0]).name for entry in self.device.stream.stream_file.await_args_list]
        self.assertEqual(files, ["first.mp3", "broken.mp3", "broken.mp3", "broken.mp3", "last.mp3", "last.mp3"])
        self.assertEqual(sleep.await_args_list, [call(1), call(1)])
        self.assertIn("1/3 files failed", logs.output[-1])
        self.device.audio.set_volume.assert_not_awaited()
        self.device.close.assert_called_once()

    async def test_unexpected_errors_keep_traceback_and_abort_playlist(self):
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                self.device.reset_mock()
                self.conn.atv = self.device

                async def play(*args):
                    try:
                        raise TypeError("unexpected playback error")
                    except TypeError as ex:
                        if wrapped:
                            raise ProtocolError("pyatv wrapper") from ex
                        raise

                self.device.stream.stream_file.side_effect = play
                request = json.dumps({"id": "1", "cmd": "play", "file": "list.m3u"})
                with patch.object(self.conn, "_expand", AsyncMock(return_value=["first.mp3", "last.mp3"])), \
                        patch.object(worker, "_read_line", AsyncMock(side_effect=[request, ""])), \
                        patch.object(worker, "_out") as reply, \
                        self.assertLogs(worker._LOGGER, level="ERROR") as logs:
                    await worker.serve(self.conn, self.conn.loop)

                self.assertIn("Traceback (most recent call last)", logs.output[-1])
                self.assertIn("TypeError: unexpected playback error", logs.output[-1])
                if wrapped:
                    self.assertIn("ProtocolError: pyatv wrapper", logs.output[-1])
                self.device.stream.stream_file.assert_awaited_once()
                self.assertFalse(reply.call_args.args[0]["ok"])
                self.assertNotIn("unavailable", reply.call_args.args[0])
                self.device.close.assert_called_once()

    async def test_connection_failure_reports_pre_playback_unavailability(self):
        scan = AsyncMock(side_effect=OSError("network unavailable"))
        self.conn.atv = None
        request = json.dumps({"id": "1", "cmd": "play", "file": "sample.mp3", "volume": 25})
        with patch.object(self.conn, "_scan", scan), \
                patch.object(worker, "_read_line", AsyncMock(side_effect=[request, ""])), \
                patch.object(worker, "_out") as reply:
            await worker.serve(self.conn, self.conn.loop)
        self.assertEqual(reply.call_args.args[0], {
            "id": "1", "ok": False, "unavailable": True, "error": "network unavailable",
        })
        self.device.audio.set_volume.assert_not_awaited()
        self.device.stream.stream_file.assert_not_awaited()

    async def test_cancellation_aborts_playlist_without_reply_and_closes_connection(self):
        self.device.stream.stream_file.side_effect = asyncio.CancelledError
        request = json.dumps({"id": "1", "cmd": "play", "file": "list.m3u"})
        with patch.object(worker, "WarmConnection", return_value=self.conn), \
                patch.object(self.conn, "_expand", AsyncMock(return_value=["first.mp3", "last.mp3"])), \
                patch.object(worker, "_read_line", AsyncMock(return_value=request)), \
                patch.object(worker, "_out") as reply:
            with self.assertRaises(asyncio.CancelledError):
                await worker.main_async("test-device")

        self.device.stream.stream_file.assert_awaited_once()
        self.device.close.assert_called_once()
        reply.assert_called_once_with({"event": "ready"})
