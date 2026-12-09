"""Receiver cleanup shared by the managed playback processes."""

from contextlib import asynccontextmanager
import asyncio
import sys


class ReceiverCleanupError(Exception):
    """The receiver connection could not be cleaned up."""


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
