"""Run blocking radio HTTP requests in a subprocess that can be canceled."""

import asyncio
import sys
import urllib.request


NETWORK_TIMEOUT = 5
REQUEST_DEADLINE = 10


async def fetch_radio_url(url: str) -> bytes:
    # Socket timeouts alone cannot bound DNS or a response that trickles data.
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, __file__, url, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    ))
    try:
        process = await asyncio.shield(launch)
    except asyncio.CancelledError:
        process = await launch
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.communicate()
        raise

    response = asyncio.create_task(process.communicate())
    try:
        body, error = await asyncio.wait_for(asyncio.shield(response), REQUEST_DEADLINE)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await response
        raise

    if process.returncode != 0:
        raise OSError(error.decode(errors="replace").strip())
    return body


if __name__ == "__main__":
    try:
        with urllib.request.urlopen(sys.argv[1], timeout=NETWORK_TIMEOUT) as response:
            sys.stdout.buffer.write(response.read())
    except Exception as ex:
        sys.exit(str(ex))
