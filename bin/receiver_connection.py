"""Connect using credentials saved by pyatv's pairing tools."""

import pyatv

try:
    from pyatv.storage.file_storage import FileStorage
except ImportError:
    FileStorage = None  # Older pyatv versions can still use unpaired playback.


async def connect_receiver(config, loop):
    if FileStorage is None:
        return await pyatv.connect(config, loop)

    storage = FileStorage.default_storage(loop)
    await storage.load()
    return await pyatv.connect(config, loop, storage=storage)
