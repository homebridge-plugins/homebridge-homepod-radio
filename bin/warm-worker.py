# !/usr/bin/python3
"""Resident pyatv worker for homebridge-homepod-radio (warm-connection mode).

Spawned once by the plugin when ``keepConnectionWarm`` is enabled. It imports
pyatv a single time, scans for and connects to the HomePod once, and then holds
that connection warm, reusing it for every audio-button press. This eliminates
the ~5 s per-press cost (``import pyatv`` cold start + device scan + connect)
that ``stream.py`` pays each time it is spawned fresh.

Protocol (newline-delimited JSON; one object per line):

    stdin   {"id": "<id>", "cmd": "play", "file": "<abs path>",
             "volume": <0-100>, "title": "<text>"}
            {"id": "<id>", "cmd": "ping"}

    stdout  {"event": "ready"}                       (once, after startup)
            {"id": "<id>", "ok": true}
            {"id": "<id>", "ok": false, "error": "..."}
            {"id": "<id>", "ok": false, "unavailable": true, "error": "..."}
                (connection failed before volume or playback was attempted)
            {"id": "<id>", "ok": false, "unsafe": true, "error": "..."}
                (receiver cleanup could not be confirmed; worker exits)

All human-readable logging goes to **stderr** so that stdout stays a clean
protocol channel. ``volume`` of 0 (or missing) means "do not change volume",
matching the existing ``stream.py`` semantics.
"""
import argparse
import asyncio
import json
import logging
import os
import re
import sys
from typing import Optional

try:
    import pyatv
    from pyatv.const import Protocol
    from pyatv.interface import MediaMetadata
    from homeview_storage import storage_options
    from playback_errors import FILE_PLAYBACK_ERRORS, MAX_ATTEMPTS, is_recoverable
    from playback_lifecycle import (
        ReceiverCleanupError, close_receiver, playback_input, stream_with_receiver_cleanup,
    )
    _PYATV_IMPORT_ERROR = None
except ImportError as ex:
    pyatv = None
    Protocol = None
    MediaMetadata = None
    _PYATV_IMPORT_ERROR = ex


_LOGGER = logging.getLogger("warm-worker")


def _out(obj) -> None:
    """Write one protocol message to stdout and flush immediately."""
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


class DeviceUnavailable(Exception):
    """The warm worker could not establish a connection before playback."""


class WarmConnection:
    """Owns a single, reused pyatv connection to the target device."""

    def __init__(self, identifier: str, loop: asyncio.AbstractEventLoop,
                 storage_filename: Optional[str] = None) -> None:
        self.identifier = identifier
        self.storage_filename = storage_filename
        self._storage_load = None
        self.loop = loop
        self.atv = None
        self.stopping = False

    async def _scan(self, storage):
        # Mirror stream.py: scan by 12-hex id / MAC first, then fall back to an exact name with RAOP.
        ident_regex = re.compile(r"^[0-9A-Fa-f]{12}$")
        mac_regex = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
        atvs = []
        if (len(self.identifier) == 12 and ident_regex.match(self.identifier)) or mac_regex.match(
            self.identifier
        ):
            _LOGGER.info("scanning by id/MAC: %s", self.identifier)
            atvs = await pyatv.scan(self.loop, identifier=self.identifier, timeout=5, **storage)
        if not atvs:
            _LOGGER.info("scanning by name: %s", self.identifier)
            found = await pyatv.scan(self.loop, timeout=5, **storage)
            atvs = [
                atv for atv in found
                if atv.name == self.identifier and atv.get_service(Protocol.RAOP) is not None
            ]
        if not atvs:
            raise DeviceUnavailable("device not found: %s" % self.identifier)
        return atvs[0]

    async def ensure_connected(self):
        if self.atv is not None:
            return self.atv
        # Keep the initial load result (or error) until the worker restarts.
        if self._storage_load is None:
            self._storage_load = asyncio.create_task(storage_options(self.storage_filename, self.loop))
        storage = await self._storage_load
        conf = await self._scan(storage)
        _LOGGER.info("connecting to %s", conf.address)
        self.atv = await pyatv.connect(conf, self.loop, **storage)
        _LOGGER.info("connected; holding connection warm")
        return self.atv

    async def close(self) -> None:
        if self.atv is not None:
            atv, self.atv = self.atv, None
            await close_receiver(atv)

    async def _expand(self, file_path: str):
        # Mirror stream.py m3u/m3u8 handling so warm playback matches spawn.
        if file_path.endswith(".m3u") or file_path.endswith(".m3u8"):
            folder = os.path.dirname(file_path)
            with open(file_path, "r", encoding="UTF-8") as playlist:
                lines = [ln.strip() for ln in playlist if ln.strip()]
            return [
                os.path.join(folder, ln)
                for ln in lines
                if re.match(r"^[A-Za-z0-9]", ln)
                and not re.match(r"^[A-Za-z]:\\", ln)
                and not re.match(r"^http[s]?://", ln)
            ]
        return [file_path]

    async def play(self, file_path: str, volume, title: str) -> bool:
        """Play each entry independently on the same volume-checked connection."""
        finished = False
        try:
            try:
                atv = await self.ensure_connected()
            except FILE_PLAYBACK_ERRORS as ex:
                if self.stopping or not is_recoverable(ex):
                    raise
                raise DeviceUnavailable(str(ex)) from ex

            if self.stopping:
                raise asyncio.CancelledError()
            if volume > 0:
                for attempt in range(1, MAX_ATTEMPTS + 1):
                    try:
                        await atv.audio.set_volume(float(volume))
                        if self.stopping:
                            raise asyncio.CancelledError()
                        break
                    except FILE_PLAYBACK_ERRORS as ex:
                        if self.stopping or not is_recoverable(ex):
                            raise
                        _LOGGER.error("set_volume(%s) attempt %d/%d failed: %s",
                                      volume, attempt, MAX_ATTEMPTS, ex)
                else:
                    _LOGGER.error("Playback aborted: could not set requested volume to %s", volume)
                    return False

            metadata = MediaMetadata(title=title, album=title, artist=None, artwork=None)
            songs = await self._expand(file_path)
            failed_files = 0
            for song in songs:
                for attempt in range(1, MAX_ATTEMPTS + 1):
                    _LOGGER.info("streaming %s (attempt %d/%d)", song, attempt, MAX_ATTEMPTS)
                    try:
                        await stream_with_receiver_cleanup(atv.stream.stream_file, song, metadata)
                        if self.stopping:
                            raise asyncio.CancelledError()
                        break
                    except FILE_PLAYBACK_ERRORS as ex:
                        if self.stopping or not is_recoverable(ex):
                            raise
                        _LOGGER.error("File streaming attempt %d/%d failed for %s: %s",
                                      attempt, MAX_ATTEMPTS, song, ex)
                else:
                    failed_files += 1
                    continue
                await asyncio.sleep(1)

            if failed_files:
                _LOGGER.error("File playback finished with failures: %d/%d files failed",
                              failed_files, len(songs))
                return False
            finished = True
            _LOGGER.info("finished streaming %s", file_path)
            return True
        finally:
            if not finished:
                await self.close()


async def main_async(identifier: str, storage_filename: Optional[str] = None) -> None:
    conn = WarmConnection(identifier, asyncio.get_running_loop(), storage_filename)
    try:
        async with playback_input() as reader:
            await serve(conn, reader)
    finally:
        await conn.close()


async def serve(conn: WarmConnection, reader: asyncio.StreamReader) -> None:
    # Read concurrently with warmup and playback so closing stdin can cancel
    # either. Node does not dispatch until ready and never queues a second play.
    read = asyncio.create_task(reader.readline())
    warmup = asyncio.create_task(conn.ensure_connected())
    play = None
    try:
        done, _ = await asyncio.wait({read, warmup}, return_when=asyncio.FIRST_COMPLETED)
        if read in done and (not read.result() or reader.at_eof()):
            return
        try:
            await warmup
        except Exception as ex:
            _LOGGER.warning("initial warmup failed (will retry on first play): %s", ex)
        _out({"event": "ready"})

        while True:
            waiting = {read, play} if play is not None else {read}
            done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)

            if read in done and (not read.result() or reader.at_eof()):
                _LOGGER.info("stdin closed, exiting")
                break

            if play in done:
                play.result()
                play = None

            if read in done:
                line = read.result()
                read = asyncio.create_task(reader.readline())
                try:
                    msg = json.loads(line)
                except ValueError:
                    _LOGGER.warning("ignoring non-JSON line: %s", line.strip())
                    continue
                if not isinstance(msg, dict):
                    continue

                req_id = msg.get("id")
                cmd = msg.get("cmd")
                if cmd == "ping":
                    _out({"id": req_id, "ok": True, "pong": True})
                elif cmd != "play":
                    _out({"id": req_id, "ok": False, "error": "unknown cmd: %s" % cmd})
                elif play is not None:
                    _out({"id": req_id, "ok": False, "error": "worker busy"})
                else:
                    play = asyncio.create_task(handle_play(conn, msg))
    finally:
        read.cancel()
        if not warmup.done():
            warmup.cancel()
            try:
                await warmup
            except asyncio.CancelledError:
                pass
        if play is not None:
            conn.stopping = True
            play.cancel()
            try:
                await play
            except asyncio.CancelledError:
                pass


async def handle_play(conn: WarmConnection, msg: dict) -> None:
    req_id = msg.get("id")
    file_path = msg.get("file")
    volume = msg.get("volume", 0)
    title = msg.get("title") or (os.path.basename(file_path) if file_path else "")
    if not file_path:
        _out({"id": req_id, "ok": False, "error": "missing file"})
        return
    try:
        ok = await conn.play(file_path, volume, title)
    except DeviceUnavailable as ex:
        _out({"id": req_id, "ok": False, "unavailable": True, "error": str(ex)})
    except ReceiverCleanupError as ex:
        _out({"id": req_id, "ok": False, "unsafe": True, "error": str(ex)})
        raise
    except Exception as ex:
        if conn.stopping:
            # An unsuccessful teardown must prevent a clean worker exit.
            raise
        if not is_recoverable(ex):
            _LOGGER.exception("Unexpected failure playing %s", file_path)
        _out({"id": req_id, "ok": False, "error": str(ex)})
    else:
        _out({"id": req_id, "ok": ok})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("-i", "--id", dest="id", required=True, help="device identifier")
    parser.add_argument("-v", "--verbose", action="store_true", dest="verbose")
    parser.add_argument("--storage-filename", help="HomeView pyatv pairing credentials file")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        stream=sys.stderr,
        datefmt="%Y-%m-%d %H:%M:%S",
        format="%(asctime)s %(levelname)s [%(name)s]: %(message)s",
    )

    if _PYATV_IMPORT_ERROR is not None:
        _LOGGER.warning("Import error: %s", _PYATV_IMPORT_ERROR)
        _LOGGER.error("Required dependency 'pyatv' was not found. Install it with: pip3 install pyatv")
        sys.exit(1)

    asyncio.run(main_async(args.id, args.storage_filename))


if __name__ == "__main__":
    main()
