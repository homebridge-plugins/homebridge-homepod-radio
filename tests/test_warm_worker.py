import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from pyatv.exceptions import ConnectionLostError, ProtocolError
from pyatv.support.rtsp import RtspSession


WORKER_PATH = Path(__file__).resolve().parents[1] / "bin" / "warm-worker.py"
spec = importlib.util.spec_from_file_location("warm_worker", WORKER_PATH)
worker = importlib.util.module_from_spec(spec)
with patch.object(sys, "path", [str(WORKER_PATH.parent), *sys.path]):
    spec.loader.exec_module(worker)


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        scan = patch.object(worker.pyatv, "scan", new_callable=AsyncMock)
        self.scan = scan.start()
        self.addCleanup(scan.stop)
        connect = patch.object(worker.pyatv, "connect", new_callable=AsyncMock)
        self.connect = connect.start()
        self.addCleanup(connect.stop)

    def receiver(self, name, *protocols):
        return SimpleNamespace(
            name=name, address="127.0.0.1",
            get_service={protocol: object() for protocol in protocols}.get,
        )

    async def connect_to(self, identifier):
        return await worker.WarmConnection(identifier, self.loop).ensure_connected()

    async def test_identifier_discovery_and_name_fallback(self):
        for identifier in ("4a:A8:53:82:93:7c", "4aA85382937c"):
            for fallback in (False, True):
                with self.subTest(identifier=identifier, fallback=fallback):
                    self.scan.reset_mock()
                    self.connect.reset_mock()
                    receiver = self.receiver(identifier, worker.Protocol.RAOP)
                    self.scan.side_effect = [[], [receiver]] if fallback else [[receiver]]
                    await self.connect_to(identifier)
                    expected = [call(self.loop, identifier=identifier, timeout=5)]
                    if fallback:
                        expected.append(call(self.loop, timeout=5))
                    self.assertEqual(self.scan.await_args_list, expected)
                    self.connect.assert_awaited_once_with(receiver, self.loop)

    async def test_name_discovery_requires_exact_name_and_raop(self):
        name = "Living Room"
        other_name = self.receiver("living room", worker.Protocol.RAOP)
        no_raop = self.receiver(name, worker.Protocol.AirPlay)
        first_match = self.receiver(name, worker.Protocol.AirPlay, worker.Protocol.RAOP)
        duplicate = self.receiver(name, worker.Protocol.RAOP)
        self.scan.return_value = [other_name, no_raop, first_match, duplicate]
        await self.connect_to(name)
        self.scan.assert_awaited_once_with(self.loop, timeout=5)
        self.connect.assert_awaited_once_with(first_match, self.loop)

    async def test_name_discovery_rejects_devices_without_raop(self):
        name = "Living Room"
        self.scan.return_value = [self.receiver(name, worker.Protocol.AirPlay)]
        with self.assertRaises(worker.DeviceUnavailable):
            await self.connect_to(name)
        self.connect.assert_not_awaited()


    async def test_homeview_reconnect_reuses_initial_storage_after_file_changes(self):
        name = "Living Room HomeView"
        first_receiver = self.receiver(name, worker.Protocol.RAOP)
        rediscovered_receiver = self.receiver(name, worker.Protocol.RAOP)
        rediscovered_receiver.address = "127.0.0.2"
        self.scan.side_effect = [[first_receiver], [rediscovered_receiver]]
        first_device, reconnected_device = Mock(), Mock()
        first_device.close.return_value = set()
        reconnected_device.close.return_value = set()
        self.connect.side_effect = [first_device, reconnected_device]
        with TemporaryDirectory() as folder:
            file = Path(folder) / "pairing.json"

            def write_credentials(credential):
                file.write_text(json.dumps({
                    "version": 1,
                    "devices": [{"protocols": {"raop": {"credentials": credential}}}],
                }), encoding="utf-8")

            write_credentials("first-credential")
            connection = worker.WarmConnection(name, self.loop, str(file))
            self.assertIs(await connection.ensure_connected(), first_device)
            self.assertIs(await connection.ensure_connected(), first_device)
            storage = self.connect.await_args.kwargs["storage"]
            self.scan.assert_awaited_once_with(self.loop, timeout=5, storage=storage)
            self.connect.assert_awaited_once_with(first_receiver, self.loop, storage=storage)
            await connection.close()

            write_credentials("updated-credential")
            self.assertIs(await connection.ensure_connected(), reconnected_device)
            self.assertIs(self.scan.await_args.kwargs["storage"], storage)
            self.assertIs(self.connect.await_args.kwargs["storage"], storage)
            self.assertEqual(storage.storage_model.devices[0].protocols.raop.credentials, "first-credential")
            self.assertEqual(self.scan.await_count, 2)
            self.assertEqual(self.connect.await_count, 2)
            self.connect.assert_awaited_with(rediscovered_receiver, self.loop, storage=storage)
            await connection.close()

    async def test_missing_homeview_storage_reports_configuration_error(self):
        with TemporaryDirectory() as folder:
            file = Path(folder) / "missing.json"
            connection = worker.WarmConnection("HomeView", self.loop, str(file))
            with patch.object(worker, "_out") as reply, self.assertLogs(worker._LOGGER, level="ERROR"):
                await worker.handle_play(connection, {"id": "1", "file": "sample.mp3", "volume": 25})
            self.assertEqual(reply.call_args.args[0], {
                "id": "1", "ok": False,
                "error": f"Could not load HomeView pairing credentials file: {file}",
            })
            file.write_text('{"version":1,"devices":[]}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Could not load HomeView pairing credentials file"):
                await connection.ensure_connected()
        self.scan.assert_not_awaited()
        self.connect.assert_not_awaited()


class WarmWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.device = Mock()
        self.device.close.return_value = set()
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

    async def test_failed_rtsp_teardown_reports_unsafe_even_when_close_succeeds(self):
        rtsp = RtspSession(Mock())
        rtsp.exchange = AsyncMock(return_value=SimpleNamespace(code=500))

        async def play(*args):
            await rtsp.teardown("session")

        self.device.stream.stream_file.side_effect = play
        with patch.object(worker, "_out") as reply:
            with self.assertRaisesRegex(worker.ReceiverCleanupError, "RTSP TEARDOWN"):
                await worker.handle_play(self.conn, {"id": "1", "file": "sample.mp3"})
        reply.assert_called_once_with({
            "id": "1", "ok": False, "unsafe": True,
            "error": "Receiver did not confirm RTSP TEARDOWN",
        })
        self.device.stream.stream_file.assert_awaited_once()
        self.device.close.assert_called_once()

    async def test_cancel_during_rtsp_teardown_waits_for_failed_acknowledgment(self):
        async def exchange(*args, **kwargs):
            started.set()
            await answer.wait()
            return SimpleNamespace(code=500)

        started, answer = asyncio.Event(), asyncio.Event()
        rtsp = RtspSession(Mock())
        rtsp.exchange = exchange

        async def play(*args):
            await rtsp.teardown("session")

        self.device.stream.stream_file.side_effect = play
        playback = asyncio.create_task(self.conn.play("sample.mp3", 0, "title"))
        await asyncio.wait_for(started.wait(), 1)
        playback.cancel()
        answer.set()
        with self.assertRaisesRegex(worker.ReceiverCleanupError, "RTSP TEARDOWN"):
            await asyncio.wait_for(playback, 1)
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
                        patch.object(worker, "_out") as reply, \
                        self.assertLogs(worker._LOGGER, level="ERROR") as logs:
                    await worker.handle_play(self.conn, json.loads(request))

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
        with patch.object(self.conn, "_scan", scan), patch.object(worker, "_out") as reply:
            await worker.handle_play(self.conn, json.loads(request))
        self.assertEqual(reply.call_args.args[0], {
            "id": "1", "ok": False, "unavailable": True, "error": "network unavailable",
        })
        self.device.audio.set_volume.assert_not_awaited()
        self.device.stream.stream_file.assert_not_awaited()

    async def test_cancellation_aborts_playlist_without_reply_and_closes_connection(self):
        reader = asyncio.StreamReader()
        active = asyncio.Event()
        cleanup_started = asyncio.Event()
        allow_cleanup = asyncio.Event()

        async def stream(*args):
            active.set()
            await asyncio.Future()

        async def finish_close():
            cleanup_started.set()
            await allow_cleanup.wait()

        self.device.stream.stream_file.side_effect = stream
        self.device.close.side_effect = lambda: {asyncio.create_task(finish_close())}

        with patch.object(self.conn, "_expand", AsyncMock(return_value=["first.mp3", "last.mp3"])), \
                patch.object(worker, "_out") as reply:
            serve = asyncio.create_task(worker.serve(self.conn, reader))
            reader.feed_data(b'{"id":"1","cmd":"play","file":"list.m3u"}\n')
            await asyncio.wait_for(active.wait(), 1)
            reader.feed_eof()
            await asyncio.wait_for(cleanup_started.wait(), 1)
            self.assertFalse(serve.done())
            allow_cleanup.set()
            await asyncio.wait_for(serve, 1)

        self.device.stream.stream_file.assert_awaited_once()
        self.device.close.assert_called_once()
        reply.assert_called_once_with({"event": "ready"})

    async def test_cleanup_failure_prevents_clean_worker_exit(self):
        reader = asyncio.StreamReader()
        active = asyncio.Event()

        async def stream(*args):
            active.set()
            await asyncio.Future()

        async def finish_close():
            raise OSError("receiver teardown failed")

        self.device.stream.stream_file.side_effect = stream
        self.device.close.side_effect = lambda: {asyncio.create_task(finish_close())}
        with patch.object(worker, "_out") as reply:
            serve = asyncio.create_task(worker.serve(self.conn, reader))
            reader.feed_data(b'{"id":"1","cmd":"play","file":"sample.mp3"}\n')
            await asyncio.wait_for(active.wait(), 1)
            reader.feed_eof()
            with self.assertRaises(worker.ReceiverCleanupError):
                await asyncio.wait_for(serve, 1)
        self.assertEqual(reply.call_args_list, [
            call({"event": "ready"}),
            call({"id": "1", "ok": False, "unsafe": True,
                  "error": "Could not close receiver connection"}),
        ])

    async def test_managed_processes_exit_after_stream_and_receiver_cleanup(self):
        # Exercise the real stdin pipe, Python runner, and exit status with a
        # fake receiver that records the order of its async cleanup.
        program = """
import asyncio
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

script, *args = sys.argv[1:]
sys.path.insert(0, str(Path(script).parent))
import pyatv
from pyatv.const import Protocol

async def scan(*args, **kwargs):
    return [SimpleNamespace(name="test-device", address="127.0.0.1", get_service=lambda _: Protocol.RAOP)]

async def stream(*args):
    print("TEST_ACTIVE", file=sys.stderr, flush=True)
    try:
        await asyncio.Future()
    finally:
        await asyncio.sleep(0.05)
        print("TEST_STREAM_CLEAN", file=sys.stderr, flush=True)

async def close():
    await asyncio.sleep(0.05)
    print("TEST_RECEIVER_CLEAN", file=sys.stderr, flush=True)

async def connect(*args, **kwargs):
    return SimpleNamespace(stream=SimpleNamespace(stream_file=stream),
                           push_updater=SimpleNamespace(start=lambda: None),
                           close=lambda: {asyncio.create_task(close())})

pyatv.scan = scan
pyatv.connect = connect
sys.argv = [script, "--id", "test-device", *args]
runpy.run_path(script, run_name="__main__")
"""
        for warm in (True, False):
            with self.subTest(mode="warm" if warm else "cold"):
                script = WORKER_PATH if warm else WORKER_PATH.with_name("stream.py")
                args = [] if warm else ["--file", "sample.mp3"]
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", program, str(script), *args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env={**os.environ, "HOMEPOD_RADIO_MANAGED_PLAYBACK": "1"},
                )
                try:
                    if warm:
                        self.assertEqual(json.loads(await asyncio.wait_for(proc.stdout.readline(), 5)),
                                         {"event": "ready"})
                        proc.stdin.write(b'{"id":"1","cmd":"play","file":"sample.mp3"}\n')
                        await proc.stdin.drain()
                    while True:
                        line = await asyncio.wait_for(proc.stderr.readline(), 5)
                        if not line:
                            self.fail(f"Python exited before playback: {await proc.stdout.read()!r}")
                        if line.strip() == b"TEST_ACTIVE":
                            break
                    stdout, stderr = await asyncio.wait_for(proc.communicate(b""), 5)
                    self.assertEqual(proc.returncode, 0, (stdout, stderr))
                    self.assertEqual([line for line in stderr.splitlines() if line.startswith(b"TEST_")],
                                     [b"TEST_STREAM_CLEAN", b"TEST_RECEIVER_CLEAN"])
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.communicate()
