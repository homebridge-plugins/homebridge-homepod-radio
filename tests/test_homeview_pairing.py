import asyncio
from copy import deepcopy
import importlib.util
from ipaddress import IPv4Address
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import pyatv
from pyatv.auth.hap_tlv8 import TlvValue, write_tlv
from pyatv.conf import AppleTV, ManualService
from pyatv.const import Protocol
from pyatv.protocols.airplay import auth, pairing as airplay_pairing
from pyatv.protocols.airplay.auth import hap
from pyatv.storage.file_storage import FileStorage


BIN = Path(__file__).resolve().parents[1] / "bin"


def load_script(filename):
    spec = importlib.util.spec_from_file_location(filename, BIN / f"{filename}.py")
    script = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(BIN), *sys.path]):
        spec.loader.exec_module(script)
    return script


pairing = load_script("pair-homeview")
stream = load_script("stream")
worker = load_script("warm-worker")


class HomeViewPairingTests(unittest.IsolatedAsyncioTestCase):
    async def test_hap_requests_and_saved_raop_credentials_for_both_playback_paths(self):
        loop = asyncio.get_running_loop()
        receiver = AppleTV(IPv4Address("127.0.0.1"), "Bedroom")
        receiver.add_service(ManualService(
            "AABBCCDDEEFF", Protocol.RAOP, 7000, {"ft": "0x4A7FDE55,0x3C177BDE"},
        ))
        initial_headers = hap._AIRPLAY_HEADERS
        credentials = "aa:bb:cc:dd"

        def reply(data):
            return SimpleNamespace(body=write_tlv(data))

        http = Mock()
        http.post = AsyncMock(side_effect=[
            None,
            reply({TlvValue.Salt: b"salt", TlvValue.PublicKey: b"key"}),
            None,
            reply({TlvValue.EncryptedData: b"confirmation"}),
        ])
        srp = Mock()
        srp.step2.return_value = (b"public key", b"proof")
        srp.step3.return_value = b"encrypted proof"
        srp.step4.return_value = credentials

        with TemporaryDirectory() as folder:
            filename = str(Path(folder) / ".pyatv.conf")
            with patch.object(FileStorage, "default_storage", side_effect=lambda loop: FileStorage(filename, loop)), \
                    patch.object(pyatv, "scan", AsyncMock(return_value=[receiver])), \
                    patch.object(airplay_pairing, "http_connect", AsyncMock(return_value=http)), \
                    patch.object(auth, "SRPAuthHandler", return_value=srp), \
                    patch("builtins.input", return_value="0123"):
                await pairing.pair_receiver("Bedroom", None)

                device = Mock()
                with patch.object(pyatv, "connect", AsyncMock(return_value=device)) as connect:
                    self.assertTrue(await stream.AtvWrapper("Bedroom", loop, Mock()).connect())
                    self.assertIs(await worker.WarmConnection("Bedroom", loop).ensure_connected(), device)

                self.assertEqual(connect.await_count, 2)
                for call in connect.await_args_list:
                    config = call.args[0]
                    storage = call.kwargs["storage"]
                    config = deepcopy(config)
                    config.apply(await storage.get_settings(config))
                    self.assertEqual(config.get_service(Protocol.RAOP).credentials, credentials)

        self.assertEqual([request.args[0] for request in http.post.await_args_list],
                         ["/pair-pin-start", "/pair-setup", "/pair-setup", "/pair-setup"])
        for request in http.post.await_args_list:
            self.assertEqual(request.kwargs["headers"]["X-Apple-Client-Name"], pairing.CLIENT_NAME)
        srp.step1.assert_called_once_with("0123")
        self.assertIs(hap._AIRPLAY_HEADERS, initial_headers)
        http.close.assert_called_once()

    async def test_failed_pairing_restores_headers_and_does_not_save(self):
        initial_headers = hap._AIRPLAY_HEADERS
        session = Mock(begin=AsyncMock(side_effect=RuntimeError("receiver unavailable")),
                       close=AsyncMock())
        storage = Mock(load=AsyncMock(), save=AsyncMock())
        with patch.object(pyatv, "scan", AsyncMock(return_value=[Mock()])), \
                patch.object(pyatv, "pair", AsyncMock(return_value=session)), \
                patch.object(FileStorage, "default_storage", return_value=storage):
            with self.assertRaisesRegex(RuntimeError, "receiver unavailable"):
                await pairing.pair_receiver(None, "AABBCCDDEEFF")
        storage.save.assert_not_awaited()
        session.close.assert_awaited_once()
        self.assertIs(hap._AIRPLAY_HEADERS, initial_headers)
