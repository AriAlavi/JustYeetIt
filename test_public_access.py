import asyncio
import multiprocessing
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import main
import network
import upnp


class TestSharedFolderBoundary(unittest.TestCase):
    def test_only_files_inside_the_folder_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "files"
            sibling = root.parent / "files2"
            root.mkdir()
            sibling.mkdir()
            (root / "ok.txt").touch()
            (sibling / "secret.txt").touch()
            with patch.object(network, "FILES_LOCATION", str(root)):
                resolve = network.Server()._resolve_file_path
                self.assertEqual(resolve("ok.txt"), str(root / "ok.txt"))
                for name in ("../files2/secret.txt", str(sibling / "secret.txt"), ""):
                    with self.subTest(name=name), self.assertRaisesRegex(
                        ValueError, "outside"
                    ):
                        resolve(name)
                with self.assertRaises(FileNotFoundError):
                    resolve("missing.txt")


class TestPublicHost(unittest.IsolatedAsyncioTestCase):
    async def test_listens_only_while_enabled(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        server = network.Server()
        server.HOST_IP, server.PORT, server.public_server = "127.0.0.2", port, None
        ours, theirs = multiprocessing.Pipe()

        async def request(host):
            ours.send(host)
            await server.answerControl(theirs)
            return ours.recv()

        self.assertEqual(await request("127.0.0.1"), ("127.0.0.1", None))
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
        self.assertEqual(await request(None), (None, None))
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
        # An address this computer does not own is reported, not raised.
        self.assertTrue((await request("192.0.2.1"))[1])

    async def test_reuses_an_address_already_hosted(self):
        for host in ("127.0.0.1", "0.0.0.0"):
            server = network.Server()
            server.HOST_IP, server.PORT, server.public_server = host, 1, None
            server.main_server = asyncio.get_running_loop().create_future()
            server.main_server.set_result(None)
            await server.setPublicHost("127.0.0.1")
            self.assertIsNone(server.public_server)

            server.main_server = asyncio.get_running_loop().create_future()
            server.main_server.set_exception(OSError("address in use"))
            with self.assertRaisesRegex(OSError, "address in use"):
                await server.setPublicHost("127.0.0.1")

    async def test_disconnect_mid_request_does_not_hang(self):
        reader = asyncio.StreamReader()
        reader.feed_data((5).to_bytes(7, "big") + b"ab")
        reader.feed_eof()
        with self.assertRaises(ConnectionResetError):
            await network.Server().recvStr(reader)


class TestSetPublicHost(unittest.TestCase):
    def test_unresponsive_server_times_out(self):
        ours, _theirs = multiprocessing.Pipe()
        with patch.object(main, "SERVER_CONTROL", ours), patch.object(
            main, "SERVER_PROCESS", Mock()
        ), patch.object(main.time, "monotonic", side_effect=[0, 1, 11]):
            with self.assertRaises(TimeoutError):
                main.setPublicHost(None)

    def test_ignores_late_answers(self):
        ours, theirs = multiprocessing.Pipe()
        theirs.send(("192.168.0.2", None))
        theirs.send((None, "failed"))
        with patch.object(main, "SERVER_CONTROL", ours):
            with self.assertRaisesRegex(OSError, "failed"):
                main.setPublicHost(None)


class TestPublicAccess(unittest.TestCase):
    def setUp(self):
        self.router = Mock(lanaddr="192.168.0.2")
        self.router.externalipaddress.return_value = "8.8.8.8"
        self.router.getspecificportmapping.return_value = None
        for patcher in (
            patch.object(upnp.miniupnpc, "UPnP", return_value=self.router),
            patch.object(main, "PUBLIC_ACCESS", None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(main, "setPublicHost")
        self.listen = patcher.start()
        self.addCleanup(patcher.stop)

    def listened(self):
        return [call.args[0] for call in self.listen.call_args_list]

    def test_open_and_close(self):
        self.assertEqual(main.openPublicAccess(), "8.8.8.8")
        self.assertEqual(main.getPublicAccess(), "8.8.8.8")
        self.assertEqual(
            self.router.addportmapping.call_args.args[:4],
            (5003, "TCP", "192.168.0.2", 5003),
        )
        main.closePublicAccess()
        self.router.deleteportmapping.assert_called_once_with(5003, "TCP")
        self.assertEqual(self.listened(), ["192.168.0.2", None])
        self.assertIsNone(main.getPublicAccess())

    def test_failed_mapping_stops_listening(self):
        self.router.addportmapping.side_effect = Exception("ConflictInMappingEntry")
        self.assertIsNone(main.openPublicAccess())
        self.assertEqual(self.listened(), ["192.168.0.2", None])
        self.assertIsNone(main.getPublicAccess())

    def test_mapping_made_despite_an_error_is_removed(self):
        self.router.addportmapping.side_effect = Exception("HTTP error")
        self.router.getspecificportmapping.return_value = (
            "192.168.0.2", 5003, "JustYeetIt", True, 0
        )
        self.assertIsNone(main.openPublicAccess())
        self.router.deleteportmapping.assert_called_once_with(5003, "TCP")

    def test_router_without_public_address(self):
        self.router.externalipaddress.return_value = "100.64.0.1"
        self.assertIsNone(main.openPublicAccess())
        self.router.addportmapping.assert_not_called()
        self.listen.assert_not_called()

    def test_failed_unmapping_stays_on_and_can_be_retried(self):
        main.openPublicAccess()
        self.router.deleteportmapping.side_effect = Exception("timeout")
        self.router.getspecificportmapping.return_value = (
            "192.168.0.2", 5003, "JustYeetIt", True, 0
        )
        self.assertEqual(main.closePublicAccess(), "8.8.8.8")
        self.assertEqual(main.getPublicAccess(), "8.8.8.8")
        self.assertEqual(self.listened()[-1], None)
        self.router.deleteportmapping.side_effect = Exception("NoSuchEntryInArray")
        self.assertIsNone(main.closePublicAccess())
        self.assertIsNone(main.getPublicAccess())

    def test_unmapping_rediscovers_a_router_that_moved(self):
        self.router.deleteportmapping.side_effect = Exception("HTTP error")
        for owner, removed in (("192.168.0.2", True), ("192.168.0.9", False)):
            with self.subTest(owner=owner):
                main.openPublicAccess()
                moved = Mock(lanaddr="192.168.0.2")
                moved.getspecificportmapping.return_value = (
                    owner, 5003, "JustYeetIt", True, 0
                )
                with patch.object(upnp.miniupnpc, "UPnP", return_value=moved):
                    self.assertIsNone(main.closePublicAccess())
                self.assertEqual(moved.deleteportmapping.called, removed)

    def test_leftover_mapping_is_removed_only_if_ours(self):
        for mapping, removed in (
            (None, False),
            (("192.168.0.2", 5003, "Other app", True, 0), False),
            (("192.168.0.9", 5003, "JustYeetIt", True, 0), False),
            (("192.168.0.2", 5003, "JustYeetIt", True, 0), True),
        ):
            with self.subTest(mapping=mapping):
                self.router.deleteportmapping.reset_mock()
                self.router.getspecificportmapping.return_value = mapping
                main.closeLeftoverPublicAccess()
                self.assertEqual(self.router.deleteportmapping.called, removed)


if __name__ == "__main__":
    unittest.main()
