import asyncio
import multiprocessing
import socket
import tempfile
import unittest
from pathlib import Path
from threading import Thread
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


class TestServer(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_mid_request_does_not_hang(self):
        reader = asyncio.StreamReader()
        reader.feed_data((5).to_bytes(7, "big") + b"ab")
        reader.feed_eof()
        with self.assertRaises(ConnectionResetError):
            await network.Server().recvStr(reader)


class TestServerProcess(unittest.TestCase):
    def setUp(self):
        manager = multiprocessing.Manager()
        self.addCleanup(manager.shutdown)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        for name, value in (
            ("PORT", self.port),
            ("SERVER_KILL", manager.Queue()),
            ("USERS_CONNECTED", manager.list([3])),
            ("SERVER_PROCESS", None),
        ):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(main.stopServer)

    def test_listens_until_stopped_and_can_restart(self):
        for _ in range(2):
            main.startServer("127.0.0.1")
            socket.create_connection(("127.0.0.1", self.port), timeout=5).close()
            main.stopServer()
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.assertEqual(main.USERS_CONNECTED[0], 0)

    def test_address_of_another_computer_is_reported(self):
        with self.assertRaises(OSError):
            main.startServer("192.0.2.1")
        self.assertIsNone(main.SERVER_PROCESS)


class TestHosting(unittest.TestCase):
    OURS = ("192.168.0.2", 5003, "JustYeetIt", True, 0)

    def setUp(self):
        self.router = Mock(lanaddr="192.168.0.2")
        self.router.externalipaddress.return_value = "8.8.8.8"
        self.router.getspecificportmapping.return_value = None
        for patcher in (
            patch.object(upnp.miniupnpc, "UPnP", return_value=self.router),
            patch.object(main, "HOSTING", main.NOT_HOSTING),
            patch.object(main, "OPENED_ROUTER", None),
            patch.object(main, "OPENED_FOR_CERTAIN", False),
            patch.object(main.threading, "Thread"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("startServer", "stopServer"):
            patcher = patch.object(main, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def host(self, mode, ip=None):
        result = main.changeHosting(mode, ip)
        self.assertEqual(
            main.getHosting(), {"mode": result["mode"], "ip": result["ip"]}
        )
        return result["mode"], result["ip"], result["error"]

    def fail_to_close_port(self):
        self.router.deleteportmapping.side_effect = Exception("timeout")
        self.router.getspecificportmapping.return_value = self.OURS

    def test_public(self):
        self.assertEqual(self.host("public"), ("public", "8.8.8.8", None))
        self.startServer.assert_called_once_with("192.168.0.2")
        self.assertEqual(
            self.router.addportmapping.call_args.args[:4],
            (5003, "TCP", "192.168.0.2", 5003),
        )
        self.stopServer.reset_mock()
        self.assertEqual(self.host(None), (None, None, None))
        self.stopServer.assert_called_once_with()
        self.router.deleteportmapping.assert_called_once_with(5003, "TCP")

    def test_custom_does_not_open_a_port(self):
        self.assertEqual(self.host("custom", "10.0.0.5"), ("custom", "10.0.0.5", None))
        self.startServer.assert_called_once_with("10.0.0.5")
        self.router.addportmapping.assert_not_called()

    def test_switching_to_custom_closes_the_port(self):
        self.host("public")
        self.assertEqual(
            self.host("custom", "192.168.0.2"), ("custom", "192.168.0.2", None)
        )
        self.router.deleteportmapping.assert_called_once_with(5003, "TCP")

    def test_custom_failures(self):
        mode, _, error = self.host("custom", "300.1.1.1")
        self.assertIsNone(mode)
        self.assertTrue(error)
        self.startServer.assert_not_called()
        self.startServer.side_effect = OSError("address in use")
        self.assertEqual(
            self.host("custom", "10.0.0.5"), (None, None, "address in use")
        )

    def test_failed_mapping_stops_the_server(self):
        self.router.addportmapping.side_effect = Exception("ConflictInMappingEntry")
        self.stopServer.reset_mock()
        self.assertEqual(
            self.host("public"), (None, None, "ConflictInMappingEntry")
        )
        self.assertEqual(self.stopServer.call_count, 2)
        self.router.deleteportmapping.assert_not_called()

    def test_mapping_made_despite_an_error_is_removed(self):
        self.router.addportmapping.side_effect = Exception("HTTP error")
        self.router.getspecificportmapping.return_value = self.OURS
        self.assertEqual(self.host("public"), (None, None, "HTTP error"))
        self.router.deleteportmapping.assert_called_once_with(5003, "TCP")

    def test_failed_mapping_that_cannot_be_removed_blocks_custom(self):
        self.router.addportmapping.side_effect = Exception("HTTP error")
        self.fail_to_close_port()
        mode, _, error = self.host("public")
        self.assertIsNone(mode)
        self.assertIn("HTTP error", error)
        self.assertIn("still be open", error)
        self.startServer.reset_mock()
        self.assertIsNone(self.host("custom", "192.168.0.2")[0])
        self.startServer.assert_not_called()

    def test_router_that_stops_responding_is_not_trusted(self):
        # miniupnpc returns None both for no mapping and for a failed request.
        def lose_router(*_):
            self.router.externalipaddress.side_effect = Exception("timeout")
            raise Exception("HTTP error")

        self.router.addportmapping.side_effect = lose_router
        self.assertIn("still be open", self.host("public")[2])
        self.startServer.reset_mock()
        self.assertIsNone(self.host("custom", "192.168.0.2")[0])
        self.startServer.assert_not_called()
        # Once it responds again, only a mapping of ours is removed.
        self.router.externalipaddress.side_effect = None
        self.router.getspecificportmapping.return_value = (
            "192.168.0.9", 5003, "Other app", True, 0
        )
        self.assertEqual(self.host(None), (None, None, None))
        self.router.deleteportmapping.assert_not_called()

    def test_failed_close_and_lookup_keep_the_router(self):
        self.host("public")
        self.router.deleteportmapping.side_effect = Exception("timeout")
        self.router.externalipaddress.side_effect = Exception("timeout")
        self.assertIn("still be open", self.host(None)[2])
        self.assertIs(main.OPENED_ROUTER, self.router)

    def test_empty_lookup_does_not_prove_an_opened_port_closed(self):
        self.host("public")
        self.startServer.reset_mock()
        self.router.deleteportmapping.side_effect = Exception("ActionFailed")
        mode, _, error = self.host("custom", "192.168.0.2")
        self.assertIsNone(mode)
        self.assertIn("still be open", error)
        self.startServer.assert_not_called()
        self.router.deleteportmapping.side_effect = Exception("NoSuchEntryInArray")
        self.assertEqual(self.host("custom", "192.168.0.2")[0], "custom")

    def test_state_is_not_reported_mid_change(self):
        answers = []
        reader = Thread(target=lambda: answers.append(main.settledHosting()))

        def open_port(*_):
            reader.start()
            reader.join(0.2)
            self.assertEqual(answers, [])

        self.router.addportmapping.side_effect = open_port
        self.host("public")
        reader.join(5)
        self.assertEqual(answers, [{"mode": "public", "ip": "8.8.8.8"}])

    def test_router_without_public_address(self):
        self.router.externalipaddress.return_value = "100.64.0.1"
        self.assertIsNone(self.host("public")[0])
        self.router.addportmapping.assert_not_called()
        self.startServer.assert_not_called()

    def test_port_that_stays_open_is_reported_and_retried(self):
        self.host("public")
        self.fail_to_close_port()
        mode, _, error = self.host(None)
        self.assertIsNone(mode)
        self.assertIn("still be open", error)
        self.router.deleteportmapping.side_effect = Exception("NoSuchEntryInArray")
        self.assertEqual(self.host(None), (None, None, None))
        self.assertIsNone(main.OPENED_ROUTER)

    def test_custom_is_never_exposed_by_a_port_that_stays_open(self):
        self.host("public")
        self.fail_to_close_port()
        self.startServer.reset_mock()
        for ip in ("192.168.0.2", "0.0.0.0"):
            self.assertIsNone(self.host("custom", ip)[0])
        self.startServer.assert_not_called()
        mode, _, error = self.host("custom", "10.0.0.5")
        self.assertEqual(mode, "custom")
        self.assertIn("still be open", error)

    def test_closing_rediscovers_a_router_that_moved(self):
        self.router.deleteportmapping.side_effect = Exception("HTTP error")
        for owner, removed in (("192.168.0.2", True), ("192.168.0.9", False)):
            with self.subTest(owner=owner):
                self.host("public")
                moved = Mock(lanaddr="192.168.0.2")
                moved.getspecificportmapping.return_value = (
                    owner, 5003, "JustYeetIt", True, 0
                )
                with patch.object(upnp.miniupnpc, "UPnP", return_value=moved):
                    self.assertEqual(self.host(None), (None, None, None))
                self.assertEqual(moved.deleteportmapping.called, removed)

    def test_leftover_mapping_is_removed_only_if_ours(self):
        for mapping, removed in (
            (None, False),
            (("192.168.0.2", 5003, "Other app", True, 0), False),
            (("192.168.0.9", 5003, "JustYeetIt", True, 0), False),
            (self.OURS, True),
        ):
            with self.subTest(mapping=mapping):
                self.router.deleteportmapping.reset_mock()
                self.router.getspecificportmapping.return_value = mapping
                main.closeLeftoverPort()
                self.assertEqual(self.router.deleteportmapping.called, removed)


if __name__ == "__main__":
    unittest.main()
