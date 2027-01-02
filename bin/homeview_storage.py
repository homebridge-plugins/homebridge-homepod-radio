"""Load native pyatv pairing settings for a HomeView connection."""

from pathlib import Path


async def storage_options(filename, loop):
    if filename is None:
        return {}

    # Import only for HomeView so other receivers keep the existing pyatv requirements.
    from pyatv.exceptions import SettingsError
    from pyatv.storage.file_storage import FileStorage

    # FileStorage treats a missing file as an empty store.
    try:
        if not Path(filename).is_file():
            raise OSError("not a regular file")
        storage = FileStorage(filename, loop)
        await storage.load()
    except (OSError, ValueError, SettingsError):
        raise RuntimeError(f"Could not load HomeView pairing credentials file: {filename}") from None
    return {"storage": storage}
