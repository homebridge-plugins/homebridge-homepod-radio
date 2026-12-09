"""Stand in for pyatv while exercising real Python and FFmpeg child lifetimes."""

import asyncio
import sys
from types import ModuleType, SimpleNamespace


def module(name, **attributes):
    result = ModuleType(name)
    vars(result).update(attributes)
    sys.modules[name] = result
    return result


async def scan(*args, **kwargs):
    return [SimpleNamespace(name="Living Room", address="127.0.0.1", get_service=lambda _: Protocol.RAOP)]


async def stream_file(source, *args):
    if isinstance(source, str):
        print("TEST_FILE_PLAYED", flush=True)
    else:
        await asyncio.Future()


async def close():
    print("TEST_RECEIVER_CLEAN", flush=True)


async def connect(*args, **kwargs):
    return SimpleNamespace(
        stream=SimpleNamespace(stream_file=stream_file),
        push_updater=SimpleNamespace(start=lambda: None),
        close=lambda: {asyncio.create_task(close())},
    )


errors = module("pyatv.exceptions", **{
    name: type(name, (Exception,), {}) for name in (
        "ConnectionFailedError", "ConnectionLostError", "OperationTimeoutError", "ProtocolError",
    )
})
module("pyatv", exceptions=errors, scan=scan, connect=connect)
Protocol = SimpleNamespace(RAOP=1)
module("pyatv.const", Protocol=Protocol)
module("pyatv.interface", AppleTV=object, DeviceListener=object, PushListener=object,
       MediaMetadata=SimpleNamespace)
module("pyatv.scripts", log_current_version=lambda: None)
module("pyatv.support.rtsp", RtspSession=type("RtspSession", (), {"teardown": None}))
module("miniaudio", DecodeError=type("DecodeError", (Exception,), {}))
