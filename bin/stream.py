# !/usr/bin/python3

import argparse
import io
import traceback
import sys
import logging
import json
import asyncio
import asyncio.subprocess as asp
import re
import os
import pyatv

from asyncio.streams import StreamReader
from io import BufferedReader, BufferedReader
from datetime import datetime
from functools import partial
from typing import Optional

from urllib.parse import urlparse

from pyatv.const import Protocol
from pyatv.interface import PushListener, DeviceListener, AppleTV
from pyatv.interface import MediaMetadata
from pyatv.scripts import (
    log_current_version,
)

from homeview_storage import storage_options
from playback_errors import FILE_PLAYBACK_ERRORS, MAX_ATTEMPTS as _MAX_ATTEMPTS, is_recoverable
from playback_lifecycle import (
    ReceiverCleanupError, close_receiver, finish_cleanup, playback_input,
    stream_with_receiver_cleanup,
)
from radio_fetch import fetch_radio_url


_LOGGER = logging.getLogger(__name__)


def is_valid_url(url) -> bool:
    try:
        result = urlparse(url)
        return all([result.scheme, result.netloc])
    except:
        return False


class StreamMetadata:
    """Stream Metadata"""

    title: str
    album: str
    artist: str
    artwork_url: str
    ready: bool

    def __init__(self,
                 title: str,
                 album: str,
                 artist: str,
                 artwork_url: str,
                 ready: str
                 ) -> None:
        self.title = title
        self.album = album
        self.artist = artist
        self.artwork_url = artwork_url
        self.ready = ready


class StreamConfig:
    """Stream Configuration"""

    title: str
    album: str
    stream_url:  str
    metadata_url: str
    artwork_url: str
    stream_timeout: int
    volume: int

    def __init__(self,
                 title: str,
                 album: str,
                 stream_url: str,
                 metadata_url: str,
                 artwork_url: str,
                 stream_timeout: int,
                 volume: int
                 ) -> None:
        self.title = title
        self.album = album
        self.stream_url = stream_url
        self.metadata_url = metadata_url
        self.artwork_url = artwork_url
        self.stream_timeout = stream_timeout
        self.volume = volume

    def toJSON(self) -> str:
        return json.dumps(self.__dict__)


class StreamReaderListener (StreamReader):
    """Stream Reader with heartbeat"""

    def __init__(self, reader: StreamReader, heartbeat) -> None:
        super().__init__(2048)
        self.reader = reader
        self.heartbeat = heartbeat

    async def read(self, n: int = -1) -> bytes:
        self.heartbeat()
        data = await self.reader.read(n)
        return data


class PushUpdatePrinter(PushListener):
    """Internal listener for push updates."""

    @staticmethod
    def playstatus_update(_, playstatus):
        """Print what is currently playing when it changes."""
        _LOGGER.debug(f"PLAY_STATUS: {str(playstatus)}")

    @staticmethod
    def playstatus_error(_, exception):
        """Inform about an error and restart push updates."""
        _LOGGER.error(f"An error occurred (restarting): {exception}")


class DeviceUpdatePrinter(DeviceListener):
    """Internal listener for generic device updates."""

    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger

    def connection_lost(self, exception):
        """Call when unexpectedly being disconnected from device."""
        self.logger.error("Connection lost, stack trace below:")

    def connection_closed(self):
        """Call when connection was (intentionally) closed."""
        self.logger.info("Connection was closed properly")


class AtvWrapper:
    """Internal ATV API wrapper"""

    def __init__(
        self, atv_identifier: str, loop: asyncio.AbstractEventLoop, logger: logging.Logger,
        storage_filename: Optional[str] = None,
    ) -> None:
        self.atv = None
        self.raop_stream = None
        self.atv_identifier = atv_identifier
        self.storage_filename = storage_filename
        self.loop = loop
        self.logger = logger

    async def close(self) -> None:
        if self.atv is not None:
            atv, self.atv = self.atv, None
            await close_receiver(atv)

    async def connect(self) -> bool:
        # Scanning by Protocol does not return all the identifiers
        # Scanning by Protocol.RAOP does not return '4A:A8:53:82:93:7C' identifier or MAC address
        # Scanning by Protocol.AirPlay does not return '4AA85382937C' identifier

        self.logger.debug("* Discovering device on network...")

        storage = await storage_options(self.storage_filename, self.loop)
        atvs = []

        # If atv_identifier format is '4AA85382937C' or '4A:A8:53:82:93:7C' scan by identifier
        ident_regex = re.compile(r"^[0-9A-Fa-f]{12}$")
        mac_regex = re.compile(r"^[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}$")
        if (
            (len(self.atv_identifier) == 12 and ident_regex.match(self.atv_identifier)) or
            mac_regex.match(self.atv_identifier)
        ):
            self.logger.info(f"Scanning by MAC: {self.atv_identifier}")
            atvs = await pyatv.scan(self.loop, identifier=self.atv_identifier, timeout=5, **storage)

        # Fall back to an exact name match on a device that advertises RAOP.
        if not atvs:
            self.logger.info(f"scanning by name: {self.atv_identifier}")
            found = await pyatv.scan(self.loop, timeout=5, **storage)
            atvs = [
                atv for atv in found
                if atv.name == self.atv_identifier and atv.get_service(Protocol.RAOP) is not None
            ]

        if not atvs:
            self.logger.error("* No Device found")
            return False

        conf = atvs[0]

        self.logger.info(f"* Connecting to {conf.address}")
        self.atv = await pyatv.connect(conf, self.loop, **storage)

        push_listener = PushUpdatePrinter()
        device_listener = DeviceUpdatePrinter(self.logger)

        self.atv.listener = device_listener
        self.atv.push_updater.listener = push_listener
        self.atv.push_updater.start()
        return True

    async def set_volume(self, volume: int) -> bool:
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                await self.atv.audio.set_volume(volume)
                return True
            except Exception as ex:
                self.logger.error(
                    f"ATV set volume attempt {attempt}/{_MAX_ATTEMPTS} failed: {ex}")
        return False

    async def update_artwork(self, artwork, artwork_type: str) -> bool:
        pass

    async def stream_buffer(self, stream: io.BufferedReader, metadata: MediaMetadata) -> None:
        await stream_with_receiver_cleanup(self.atv.stream.stream_file, stream, metadata)

    async def stream_file(self, file: str, metadata: MediaMetadata) -> None:
        await stream_with_receiver_cleanup(self.atv.stream.stream_file, file, metadata)


class AtvStreamer:

    def __init__(
        self, atv_identifier: str, loop: asyncio.AbstractEventLoop, logger: logging.Logger,
        storage_filename: Optional[str] = None,
    ) -> None:
        self.atv = AtvWrapper(atv_identifier, loop, logger, storage_filename)
        self.loop = loop
        self.logger = logger
        self.streaming_finished = False
        self.stopping = False
        self.last_seen_stream = datetime.now()

    def stream_heartbeat(self) -> None:
        self.last_seen_stream = datetime.now()

    async def set_volume(self, volume: int, connect_atv: bool = False) -> bool:
        try:
            if connect_atv and not await self.atv.connect():
                self.logger.error(
                    f"* Could not connect to ATV id: {self.atv.atv_identifier}")
                return False
            return await self.atv.set_volume(volume)
        finally:
            if connect_atv:
                await self.atv.close()

    async def prepare_playback_volume(self, volume: int) -> bool:
        if volume <= 0 or await self.set_volume(volume):
            return True
        self.logger.error("Playback aborted: could not set requested volume to %s", volume)
        return False

    async def stream_url(self, stream_config: StreamConfig) -> int:
        ffmpeg_proc = None
        tasks = []
        done = set()
        try:
            if not await self.atv.connect():
                self.logger.error(
                    f"* Could not connect to ATV id: {self.atv.atv_identifier}")
                return 1

            if not await self.prepare_playback_volume(stream_config.volume):
                return 1

            launch = asyncio.create_task(asp.create_subprocess_exec(
                'ffmpeg',
                '-nostdin',
                '-rtbufsize', '25M',
                '-i', stream_config.stream_url,
                '-f', 'mp3',
                '-',
                stdin=asp.DEVNULL, stdout=asp.PIPE, stderr=None,
            ))
            try:
                ffmpeg_proc = await asyncio.shield(launch)
            except asyncio.CancelledError:
                # Retain ownership if EOF arrives while ffmpeg is spawning.
                ffmpeg_proc = await launch
                raise
            self.logger.info(
                f"* Starting to stream url: {stream_config.stream_url}")

            metadata = await self.prepare_metadata(stream_config)
            reader = StreamReaderListener(ffmpeg_proc.stdout, self.stream_heartbeat)
            monitor = asyncio.create_task(
                self.stream_monitor(int(stream_config.stream_timeout)))
            metadata_updates = asyncio.create_task(self.refresh_metadata(stream_config))
            playback = asyncio.create_task(self.internal_stream_url(metadata, reader))
            tasks = [monitor, metadata_updates, playback]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                if task in done and not task.cancelled():
                    task.result()
            for task in done:
                if task.cancelled():
                    task.result()
            if playback not in done:
                raise RuntimeError("radio monitor or metadata polling stopped during playback")

            # The monitor and metadata poller run for the lifetime of playback.
            # A completed playback can reach EOF even when ffmpeg failed.
            if ffmpeg_proc.stdout.at_eof() or ffmpeg_proc.returncode is not None:
                returncode = await ffmpeg_proc.wait()
                if returncode != 0:
                    self.logger.error(f"ffmpeg exited with status {returncode}")
                    return 1
            await asyncio.sleep(1)
            return 0
        except ReceiverCleanupError:
            raise
        except Exception:
            if self.stopping:
                raise
            self.logger.exception("streaming error")
            return 1
        finally:
            self.streaming_finished = True
            await finish_cleanup(asyncio.create_task(self.close_radio(tasks, done, ffmpeg_proc)))

    async def close_radio(self, tasks, done, ffmpeg_proc) -> None:
        for task in tasks:
            if not task.done():
                task.cancel()
        try:
            # Close the producer before waiting for pyatv to finish with its input.
            if ffmpeg_proc is not None and ffmpeg_proc.returncode is None:
                try:
                    ffmpeg_proc.kill()
                except ProcessLookupError:
                    pass
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, ReceiverCleanupError):
                    raise result
            for task in tasks:
                if task not in done and not task.cancelled():
                    task.result()
        finally:
            try:
                if ffmpeg_proc is not None:
                    await ffmpeg_proc.communicate()
            finally:
                await self.atv.close()

    async def prepare_metadata(self, stream_config: StreamConfig) -> MediaMetadata:
        artwork = await self.get_artwork(stream_config.artwork_url)
        return MediaMetadata(title=stream_config.title,
                             album=stream_config.album,
                             artist=None,
                             artwork=artwork)

    async def stream_monitor(self, stream_timeout: int):
        while True:
            if self.streaming_finished:
                self.logger.info(
                    f"STREAM_FINISHED: {self.streaming_finished}")
                return

            last_seen_sec = (datetime.now() - self.last_seen_stream).seconds
            self.logger.debug(
                f"STREAM_LAST_SEEN: {last_seen_sec}sec time:{self.last_seen_stream} timeout:{stream_timeout}")
            if last_seen_sec > stream_timeout and not self.streaming_finished:
                raise TimeoutError("stream timeout")

            # update playback progress
            # await self.atv.update_playback_progress()

            await asyncio.sleep(2)

    async def get_artwork(self, artwork_url: str) -> bytes:
        if not artwork_url:
            self.logger.info(f"METADATA get artwork skipped: empty artwork")
            return None

        try:
            return await fetch_radio_url(artwork_url)
        except Exception as ex:
            self.logger.error(f"METADATA GET ARTWORK error: {ex}")
            return None

    async def update_artwork(self, artwork_url: str) -> bool:
        artwork = await self.get_artwork(artwork_url)
        if artwork is None:
            return False

        artwork_type = None
        if artwork_url.endswith('.jpg') or artwork_url.endswith('.jpeg'):
            artwork_type = "image/jpeg"
        elif artwork_url.endswith('.png'):
            artwork_type = "image/png"

        if artwork_type is None:
            self.logger.info(
                f"METADATA unsupported artwork type: {artwork_url}")
            return False

        self.logger.info(f"METADATA updated artwork from url: {artwork_url}")
        return await self.atv.update_artwork(artwork, artwork_type)

    async def refresh_metadata(self, stream_config: StreamConfig) -> None:
        self.logger.info(f"METADATA update: {stream_config.toJSON()}")
        if not is_valid_url(stream_config.metadata_url):
            self.logger.warning(f"METADATA invalid metadata url provided")

        metadata_updated = False
        while True:
            stream_metadata = await fetch_stream_metadata(stream_config)
            self.logger.info(
                f"METADATA fetch: ({stream_metadata.title}, {stream_metadata.album}, {stream_metadata.artwork_url}, {stream_metadata.ready})")
            await asyncio.sleep(5)

    async def internal_stream_url(self, metadata: MediaMetadata, reader: BufferedReader) -> None:
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                await self.atv.stream_buffer(reader, metadata)
                return
            except (TimeoutError, ReceiverCleanupError):
                raise
            except Exception as ex:
                if self.stopping:
                    raise
                self.logger.error(
                    f"ATV radio streaming attempt {attempt}/{_MAX_ATTEMPTS} failed: {ex}")
                if attempt == _MAX_ATTEMPTS:
                    raise

    async def stream_file(self, file_path: str, stream_config: StreamConfig) -> int:
        try:
            if not await self.atv.connect():
                self.logger.error(
                    f"* Could not connect to ATV id: {self.atv.atv_identifier}")
                return 1

            if not await self.prepare_playback_volume(stream_config.volume):
                return 1
            self.logger.info(f"* Starting to stream {file_path} ",)
            metadata = await self.prepare_metadata(stream_config)
            return await self.internal_stream_file(file_path, metadata)
        finally:
            await self.atv.close()

    async def internal_stream_file(self, file_path: str, metadata: MediaMetadata) -> int:
        if file_path.endswith((".m3u", ".m3u8")):
            audio_folder = os.path.dirname(file_path)
            with open(file_path, 'r', encoding='UTF-8') as playlist_file:
                song_files = await self.filter_filenames(audio_folder, list(playlist_file))
        else:
            song_files = [file_path]

        failed_files = 0
        for song_path in song_files:
            for attempt in range(1, _MAX_ATTEMPTS + 1):
                self.logger.info(f"Playing {song_path} (attempt {attempt}/{_MAX_ATTEMPTS})")
                try:
                    await self.atv.stream_file(song_path, metadata)
                    if self.stopping:
                        raise asyncio.CancelledError()
                    break
                except FILE_PLAYBACK_ERRORS as ex:
                    if self.stopping or not is_recoverable(ex):
                        raise
                    self.logger.error(
                        f"ATV file streaming attempt {attempt}/{_MAX_ATTEMPTS} failed for {song_path}: {ex}")
            else:
                failed_files += 1
                continue
            await asyncio.sleep(1)

        if failed_files:
            self.logger.error(
                f"File playback finished with failures: {failed_files}/{len(song_files)} files failed")
            return 1
        return 0

    async def filter_filenames(self, audio_folder, filenames = []):
        filtered_filenames = [
            audio_folder + '/' + filename.strip()
            for filename in filenames
            if re.match(r'^[A-Za-z0-9]', filename.strip()) and      # file path starts with letter or number
                not re.match(r'^[A-Za-z]:\\', filename.strip()) and # file does not start with "x:"
                not re.match(r'^http[s]?://', filename.strip())     # file does not start with "http"
        ]
        return filtered_filenames


async def fetch_stream_metadata(stream_config: StreamConfig) -> StreamMetadata:
    title = stream_config.title
    album = stream_config.album
    artwork_url = stream_config.artwork_url
    success = False

    if not is_valid_url(stream_config.metadata_url):
        return StreamMetadata(title, album, album, artwork_url, success)

    try:
        data = json.loads(await fetch_radio_url(stream_config.metadata_url))
        _LOGGER.debug(f"METADATA: {data[0]}")

        current_song = data[0]

        if 'song' in current_song:
            title = current_song['song']
            success = True

        if 'singer' in current_song:
            album = current_song['singer']
            success = True

        if 'cover' in current_song:
            artwork_url = current_song['cover']
            success = True

        return StreamMetadata(title, album, album, artwork_url, success)
    except Exception as ex:
        _LOGGER.error(f"METADATA error: {ex}")
        traceback.print_exception(*sys.exc_info())
        return StreamMetadata(title, album, album, artwork_url, success)


async def cli_handler(loop) -> int:
    """Application starts here."""

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "-i",
        "--id",
        help="device identifier",
        dest="id",
        default=None,
        required=True
    )

    parser.add_argument(
        "-t",
        "--title",
        help="stream title",
        dest="title",
        default=None,
        required=False
    )

    parser.add_argument(
        "-a",
        "--album",
        help="stream album",
        dest="album",
        default=None,
        required=False
    )

    parser.add_argument(
        "-u",
        "--stream_url",
        help="stream url",
        dest="stream_url",
        default=None,
        required=False
    )

    parser.add_argument(
        "-o",
        "--stream_timeout",
        help="stream timeout",
        dest="stream_timeout",
        default=5,
        required=False
    )

    parser.add_argument(
        "-m",
        "--stream_metadata",
        help="stream metadata",
        dest="stream_metadata",
        default=None,
        required=False
    )

    parser.add_argument(
        "-f",
        "--file",
        help="file to stream",
        dest="file_path",
        default=None,
        required=False
    )

    parser.add_argument(
        "-w",
        "--stream_artwork",
        help="stream artwork",
        dest="stream_artwork",
        default=None,
        required=False
    )

    parser.add_argument(
        "-l",
        "--volume",
        help="stream volume",
        dest="volume",
        default=None,
        required=False
    )

    parser.add_argument(
        "-v",
        "--verbose",
        help="increase output verbosity",
        action="store_true",
        dest="verbose",
    )

    parser.add_argument("--storage-filename", help="HomeView pyatv pairing credentials file")
    args = parser.parse_args()

    loglevel = logging.INFO
    if args.verbose:
        loglevel = logging.DEBUG

    logging.basicConfig(
        level=loglevel,
        stream=sys.stdout,
        datefmt="%Y-%m-%d %H:%M:%S",
        format="%(asctime)s %(levelname)s [%(name)s]: %(message)s",
    )
    logging.getLogger("requests").setLevel(logging.WARNING)

    log_current_version()

    stream_config = StreamConfig(args.title,
                                 args.album,
                                 args.stream_url,
                                 args.stream_metadata,
                                 args.stream_artwork,
                                 args.stream_timeout,
                                 int(args.volume) if args.volume else 0)

    atvStreamer = AtvStreamer(args.id, loop, _LOGGER, args.storage_filename)

    if args.file_path is not None:
        play = partial(atvStreamer.stream_file, args.file_path, stream_config)
    elif stream_config.stream_url is not None:
        play = partial(atvStreamer.stream_url, stream_config)
    elif stream_config.volume > 0:
        return 0 if await atvStreamer.set_volume(stream_config.volume, True) else 1
    else:
        _LOGGER.error("Nothing to do")
        return 2

    if os.environ.get("HOMEPOD_RADIO_MANAGED_PLAYBACK") != "1":
        return await play()

    async with playback_input() as reader:
        eof = asyncio.create_task(reader.read())
        task = asyncio.create_task(play())
        try:
            done, _ = await asyncio.wait({eof, task}, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return task.result()
            atvStreamer.stopping = True
            task.cancel()
            try:
                return await task
            except asyncio.CancelledError:
                return 0
            except Exception as ex:
                raise ReceiverCleanupError("Could not finish playback shutdown") from ex
        finally:
            eof.cancel()


async def appstart(loop) -> int:
    """Start the asyncio event loop and runs the application."""
    try:
        return await cli_handler(loop)
    except ReceiverCleanupError:
        _LOGGER.exception("Receiver cleanup failed")
        return 3
    except Exception:
        _LOGGER.exception("Operation failed")
        return 1


def main() -> int:
    """Application start here."""
    # asyncio.get_event_loop() no longer creates a loop on Python 3.14.
    async def _start() -> int:
        return await appstart(asyncio.get_running_loop())

    try:
        return asyncio.run(_start())
    except KeyboardInterrupt:
        _LOGGER.info("Stopped by user")
        return 3 if os.environ.get("HOMEPOD_RADIO_MANAGED_PLAYBACK") == "1" else 0


if __name__ == "__main__":
    sys.exit(main())
