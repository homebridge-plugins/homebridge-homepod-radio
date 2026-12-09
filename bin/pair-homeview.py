"""Pair a HomeView for RAOP playback and save its credentials."""

import argparse
import asyncio
import os
import sys

import pyatv
from pyatv.const import Protocol
from pyatv.protocols.airplay.auth import hap
from pyatv.storage.file_storage import FileStorage


CLIENT_NAME = "Homebridge HomePod Radio"


async def pair_receiver(name, identifier):
    loop = asyncio.get_running_loop()
    receivers = await pyatv.scan(loop, identifier=identifier, protocol=Protocol.RAOP)
    if name is not None:
        receivers = [receiver for receiver in receivers if receiver.name == name]
    if len(receivers) != 1:
        raise ValueError("Expected one matching RAOP receiver; use --id to select it.")

    storage = FileStorage.default_storage(loop)
    await storage.load()
    pairing = await pyatv.pair(
        receivers[0], Protocol.RAOP, loop, storage=storage, name=CLIENT_NAME,
    )
    # pyatv 0.18 omits the header on HAP setup. Keep the workaround inside
    # this one-shot pairing command, including both the begin and finish calls.
    headers = hap._AIRPLAY_HEADERS
    try:
        hap._AIRPLAY_HEADERS = {**headers, "X-Apple-Client-Name": CLIENT_NAME}
        await pairing.begin()
        pin = input("Enter the four-digit PIN shown on the HomeView: ").strip()
        if len(pin) != 4 or not pin.isascii() or not pin.isdecimal():
            raise ValueError("Expected a four-digit PIN.")
        pairing.pin(pin)
        await pairing.finish()
        if not pairing.has_paired:
            raise ValueError("The receiver did not confirm pairing.")
    finally:
        hap._AIRPLAY_HEADERS = headers
        await pairing.close()

    await storage.save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--name", help="receiver name")
    target.add_argument("--id", help="RAOP identifier from atvremote scan")
    args = parser.parse_args()

    # Keep newly created credential files private to the Homebridge user.
    os.umask(0o077)
    try:
        asyncio.run(pair_receiver(args.name, args.id))
    except (Exception, KeyboardInterrupt) as error:
        print(f"Pairing failed: {error or type(error).__name__}", file=sys.stderr)
        return 1
    print("Pairing succeeded. Restart Homebridge to load the saved credentials.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
