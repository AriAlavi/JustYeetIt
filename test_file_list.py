import asyncio
import json
import os
import queue
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import network
import main
import download_queue


class TestDownloadResume(unittest.IsolatedAsyncioTestCase):
    def test_premature_zero_does_not_finalize(self):
        client = network.Client("localhost", 5003)
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            network, "FILES_LOCATION", Path(tmp) / "files"
        ), patch.object(network, "INCOMPLETE_FILES_LOCATION", tmp), patch.object(
            client, "getSocket", return_value=Mock(spec=socket.socket)
        ) as connect:
            connect.return_value.recv.side_effect = [(10).to_bytes(7, "big"), bytes(7)]
            with self.assertRaisesRegex(ValueError, "zero-length chunk"):
                client.requestFile("test.bin")
            self.assertFalse((Path(tmp) / "files/test.bin").exists())

    async def test_resume_complete_chunks(self):
        await self.check_transfer([b"a" * 4096, b"b" * 4096])

    async def test_empty_file(self):
        await self.check_transfer([])
        progress = download_queue.DownloadProgress("test.bin", 0, "localhost")
        self.assertEqual(json.loads(progress.toJson())["percent"], 0)
        progress.complete = True
        self.assertEqual(json.loads(progress.toJson())["percent"], 1)

    async def check_transfer(self, chunks):
        server = network.Server()

        async def serve(reader, writer):
            try:
                self.assertEqual(await reader.readexactly(1), b"\x01")
                await server.sendFile(reader, writer)
            finally:
                writer.close()
                await writer.wait_closed()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.bin"
            source.write_bytes(b"".join(chunks))
            partial = root / "partial"
            partial.mkdir()
            for index, chunk in enumerate(chunks):
                (partial / f"test.bin.{index}").write_bytes(chunk)
            with patch.object(network, "BYTES_TO_SEND", 4096), patch.object(
                network, "FILES_LOCATION", root / "files"
            ), patch.object(network, "INCOMPLETE_FILES_LOCATION", partial), patch.object(
                server, "_resolve_file_path", return_value=source
            ):
                async with await asyncio.start_server(serve, "127.0.0.1", 0) as listener:
                    client = network.Client(*listener.sockets[0].getsockname())
                    self.assertTrue(await asyncio.to_thread(client.requestFile, "test.bin"))
            self.assertEqual((root / "files/test.bin").read_bytes(), source.read_bytes())
            self.assertEqual(list(partial.iterdir()), [])


class TestFileList(unittest.TestCase):
    def receive(self, frame):
        client = network.Client("localhost", 5003)
        peer, sock = socket.socketpair()
        with peer, sock, patch.object(client, "getSocket", return_value=sock):
            peer.sendall(frame)
            peer.shutdown(socket.SHUT_WR)
            files = client.getFileList()
            self.assertEqual(peer.recv(1), b"\x00")
            return files

    def test_round_trip(self):
        for names in ([], ["café.txt", 'a"b.txt']):
            writer = Mock(drain=AsyncMock())
            listing = [(network.FILES_LOCATION, [], names)]
            with patch("network.os.walk", return_value=listing):
                asyncio.run(network.Server().getFileList(None, writer))
            frame = b"".join(call.args[0] for call in writer.write.call_args_list)
            self.assertEqual(int.from_bytes(frame[:7], "big"), len(frame) - 7)
            self.assertEqual(json.loads(frame[7:].decode("utf-8")), names)
            if names:
                self.assertIn("café".encode("utf-8"), frame)
            self.assertEqual(self.receive(frame), names)

    def test_unsafe_names_rejected_in_lists_and_direct_downloads(self):
        client = network.Client("localhost", 5003)
        names = ("", "../outside", "Photos/../../outside", "/root", "C:/file",
                 "C:file", r"folder\file", r"\\host\share", "name:stream",
                 "folder/.. /file", "NUL.txt", "a\0b", "\ud800")
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            network, "FILES_LOCATION", str(Path(tmp) / "files")
        ), patch.object(client, "getSocket") as connect:
            for name in names:
                with self.subTest(name=name):
                    payload = json.dumps([name]).encode()
                    with self.assertRaises(ValueError):
                        self.receive(len(payload).to_bytes(7, "big") + payload)
                    with self.assertRaises(ValueError):
                        client.requestFile(name)
            connect.assert_not_called()
            self.assertFalse(Path(network.FILES_LOCATION).exists())

    def linked_root(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve() / "files"
        root.mkdir()
        outside = root.parent / "outside"
        outside.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(root / "link"))
        else:
            (root / "link").symlink_to(outside, target_is_directory=True)
        return root

    def test_nested_destination_and_link_escape(self):
        root = self.linked_root()
        self.assertEqual(network.download_path(root, "photos/a"), root / "photos/a")
        with self.assertRaises(network.DownloadPathError):
            network.download_path(root, "link/file")

    def test_reject_link_before_queueing_file_or_folder(self):
        with patch.object(main, "FILES_LOCATION", self.linked_root()), patch.object(
            main, "action_queue", create=True
        ) as actions, patch.object(main.eel, "showFileListError", create=True) as alert, patch.object(
            main, "Client"
        ) as client, patch.object(main.threading, "Thread") as thread:
            self.assertFalse(main.addToQueue("link/a", "localhost"))
            alert.assert_called_once()
            alert.reset_mock()
            client.return_value.getFileList.return_value = ["link/a", "link/b"]
            main.addFolderToQueue("link", "localhost")
            thread.call_args.kwargs["target"]()
            alert.assert_called_once()
            client.return_value.requestFileSize.assert_not_called()
            actions.put.assert_not_called()

    def test_blocked_item_releases_host_until_manual_resume(self):
        root = self.linked_root()
        actions = queue.Queue()
        with patch.object(network, "FILES_LOCATION", root), patch.object(
            download_queue, "DOWNLOAD_QUEUE_FILENAME", root.parent / "queue.pickle"
        ):
            downloads = download_queue.DownloadQueue(actions, [])
            blocked = download_queue.DownloadProgress("link/file", 10, "localhost")
            valid = download_queue.DownloadProgress("ok", 10, "localhost")
            downloads.add(blocked)
            downloads.add(valid)
            # Run the real queue loop; stop when the next transfer starts.
            original = network.Client.requestFile
            attempts = []

            def transfer(client, name, **kwargs):
                attempts.append(name)
                if name == "ok":
                    actions.put({"function": "stop", "args": ()})
                    return True
                return original(client, name, **kwargs)

            with patch.object(network.Client, "requestFile", transfer):
                worker = download_queue.Thread(target=downloads.run, daemon=True)
                worker.start()
                worker.join(timeout=3)
                if worker.is_alive():
                    downloads.interrupt.execute()
                    actions.put({"function": "stop", "args": ()})
                    worker.join(timeout=2)
                    self.fail("Blocked download stalled the queue")
            self.assertEqual(attempts, ["link/file", "ok"])
            self.assertTrue(blocked.paused)
            self.assertIn("escapes", json.loads(blocked.toJson())["path_error"])
            downloads.pause(blocked.uniqueHash())
            self.assertIsNone(blocked.path_error)
            self.assertEqual(download_queue.getToDownload(downloads.data), [blocked])

    def test_invalid_responses(self):
        for payload in (b"\x80\x04].", b"[", b"{}", b'"file"', b'["file", 1]', b"\xff"):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.receive(len(payload).to_bytes(7, "big") + payload)

    def test_truncated_responses(self):
        for frame in (b"\x00", (4).to_bytes(7, "big") + b"[]"):
            with self.assertRaises(EOFError):
                self.receive(frame)

    def test_oversized_response(self):
        with self.assertRaises(network.FileListTooLarge):
            self.receive((network.MAX_FILE_LIST_BYTES + 1).to_bytes(7, "big"))

    def test_server_signals_limit_without_sending_body(self):
        writer = Mock(drain=AsyncMock())
        with patch.object(network, "MAX_FILE_LIST_BYTES", 4), patch(
            "network.os.walk", return_value=[(network.FILES_LOCATION, [], ["abc"])]
        ):
            asyncio.run(network.Server().getFileList(None, writer))
        writer.write.assert_called_once_with(len(b'["abc"]').to_bytes(7, "big"))

    def test_size_error_is_reported_for_browsing_and_folder_queue(self):
        with patch.object(main.eel, "sleep"), patch.object(
            main.eel, "showFileListError", create=True
        ) as report, patch.object(
            network.Client, "getFileList", side_effect=network.FileListTooLarge("limit")
        ), patch.object(main.threading, "Thread") as thread:
            main.getFiles("localhost")
            report.assert_called_once_with("limit")
            report.reset_mock()
            main.addFolderToQueue("folder", "localhost")
            thread.call_args.kwargs["target"]()
            report.assert_called_once_with("limit")
