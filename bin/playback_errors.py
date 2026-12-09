"""Recoverable errors shared by cold and warm file playback."""

import asyncio

from miniaudio import DecodeError
from pyatv import exceptions as atv_exceptions


MAX_ATTEMPTS = 3
FILE_PLAYBACK_ERRORS = (
    OSError,
    asyncio.TimeoutError,
    DecodeError,
    atv_exceptions.ConnectionFailedError,
    atv_exceptions.ConnectionLostError,
    atv_exceptions.OperationTimeoutError,
    atv_exceptions.ProtocolError,
)


def is_recoverable(error: Exception) -> bool:
    # pyatv wraps unexpected send_audio errors in ProtocolError.
    while isinstance(error, atv_exceptions.ProtocolError) and error.__cause__ is not None:
        error = error.__cause__
    return isinstance(error, FILE_PLAYBACK_ERRORS)
