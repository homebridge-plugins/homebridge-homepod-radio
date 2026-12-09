"""Receiver cleanup shared by the managed playback processes."""

from contextlib import asynccontextmanager
import asyncio
import sys

from pyatv.support.rtsp import RtspSession


class ReceiverCleanupError(Exception):
    """The receiver connection could not be cleaned up."""


async def finish_cleanup(task):
    """Let a cleanup already in progress finish when EOF cancels playback."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def stream_with_receiver_cleanup(stream_file, *args):
    """Track the RTSP acknowledgment separately from local connection close."""
    teardown = RtspSession.teardown
    failure = None

    async def checked_teardown(session, *args, **kwargs):
        nonlocal failure
        async def confirm():
            response = await teardown(session, *args, **kwargs)
            if not 200 <= response.code < 300:
                raise RuntimeError(f"RTSP TEARDOWN returned {response.code}")
            return response

        task = asyncio.create_task(confirm())
        try:
            return await finish_cleanup(task)
        except asyncio.CancelledError as ex:
            if not task.cancelled():
                raise
            failure = ReceiverCleanupError("Receiver did not confirm RTSP TEARDOWN")
            raise failure from ex
        except Exception as ex:
            failure = ReceiverCleanupError("Receiver did not confirm RTSP TEARDOWN")
            raise failure from ex

    # pyatv 0.18 uses the same exception types for streaming and TEARDOWN.
    # Each managed process runs at most one stream, so scope the hook to that call.
    RtspSession.teardown = checked_teardown
    try:
        return await stream_file(*args)
    finally:
        RtspSession.teardown = teardown
        if failure is not None:
            raise failure


async def close_receiver(atv) -> None:
    try:
        cleanup = asyncio.gather(*atv.close(), return_exceptions=True)
        try:
            results = await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            check_cleanup(await cleanup)
            raise
        check_cleanup(results)
    except ReceiverCleanupError:
        raise
    except Exception as ex:
        raise ReceiverCleanupError("Could not close receiver connection") from ex


def check_cleanup(results) -> None:
    for result in results:
        if isinstance(result, BaseException):
            raise ReceiverCleanupError("Could not close receiver connection") from result


@asynccontextmanager
async def playback_input():
    """Read the supervising process's pipe without a blocking executor thread."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.connect_read_pipe(lambda: protocol, sys.stdin)
    try:
        yield reader
    finally:
        transport.close()
