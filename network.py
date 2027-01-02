import socket
import time
import sys
import asyncio
import json
import re
import os
from pathlib import Path, PureWindowsPath
import eel
from signal import SIGINT, SIGTERM
import functools
from collections import OrderedDict
from statistics import mean

BYTES_TO_SEND = 1024 * 1024 * 128  # 128 megabytes
FILES_LOCATION = "files"
MAX_FILE_LIST_BYTES = 16 * 1024 * 1024
INCOMPLETE_FILES_LOCATION = "incomplete"


class DownloadPathError(ValueError):
    pass


class FileListTooLarge(ValueError):
    pass


def validate_file_name(name):
    if not isinstance(name, str) or any(c in name for c in ("\\", ":", "\0")):
        raise ValueError("Invalid file name")
    name.encode("utf-8")
    for part in name.split("/"):
        if not part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved():
            raise ValueError("Invalid path component")


def download_path(directory, name):
    try:
        validate_file_name(name)
        root = Path(directory).resolve()
        target = root / name
        # Resolve existing symlinks and Windows junctions before writing.
        parents = target.resolve().parents
    except (ValueError, RuntimeError, OSError) as error:
        raise DownloadPathError("Cannot verify the download path") from error
    if root not in parents:
        raise DownloadPathError("Download path escapes its directory")
    return target


class BufferInstance:
    def __init__(self, size):
        self.size = size
        self.attempts = []

    def mean(self) -> float:
        if len(self.attempts) == 0:
            return 0
        return mean(self.attempts)

    def add(self, time: float):
        self.attempts.append(time)

    def __str__(self):
        return "{} size with {} time, in {}".format(
            self.size, self.mean(), len(self.attempts)
        )

    def __repr__(self):
        return str(self)


class BufferSize:
    MAX_SIZE = 256 * 1024

    def __init__(self, initial=1024):
        assert initial % 1024 == 0
        self.size = min(initial, self.MAX_SIZE)
        self.history = []
        self.history_dict = {}
        self.tries = 0
        self.calibrations_made = 0
        self.MAX_CALIBRATION_ACCURACY = 128

    def addHistory(self, time):
        if self.calibrations_made >= self.MAX_CALIBRATION_ACCURACY:
            return
        if not self.size in self.history_dict.keys():
            self.history_dict[self.size] = BufferInstance(self.size)
            self.history.append(self.history_dict[self.size])
        self.history_dict[self.size].add(time)
        self.tries += 1

    def getSize(self):
        if self.tries < 3 or self.calibrations_made >= self.MAX_CALIBRATION_ACCURACY:
            return self.size
        else:
            self.tries = 0
            self.history.sort(key=lambda x: x.mean() / x.size)
            if len(self.history) == 1:
                self.size = self.size * 2
            else:
                if self.history[0].size == self.size:
                    if self.history[0].size >= max(x.size for x in self.history):
                        self.size = self.size * 2
                    else:
                        self.size = (self.history[1].size + self.history[0].size) // 2
                elif self.history[1].size == self.size:
                    self.size = (self.history[1].size + self.history[0].size) // 2
                else:
                    self.size = self.history[0].size
            self.size = min(self.size, self.MAX_SIZE)
        self.calibrations_made += 1
        return self.size

    def __str__(self):
        return str(self.size)

    def __repr__(self):
        return str(self)


class ConnectionQ:
    def __init__(self, shared_reference):
        self.conns = {}
        self.shared_reference = shared_reference

    def add(self, ip):
        self.conns[ip] = time.time()
        self.shared_reference[0] = len(self.conns.keys())

    def remove(self, ip):
        try:
            del self.conns[ip]
        except:
            pass

    def purge(self):
        now = time.time()
        to_remove = []
        for ip, last in self.conns.items():
            if now - last > 60 * 10:
                to_remove.append(ip)
        for ip in to_remove:
            del self.conns[ip]
        self.shared_reference[0] = len(self.conns.keys())

    async def run(self):
        while True:
            await asyncio.sleep(1)
            self.purge()


class Server:
    async def sendInt(self, w, givenInt: int):
        assert givenInt >= 0
        data_length_in_bytes = givenInt.to_bytes(
            7, byteorder="big"
        )  # Please don't use files larger than 1 Pentabyte, thank you
        w.write(data_length_in_bytes)
        await w.drain()

    async def recvInt(self, r) -> int:
        data_length_in_bytes = await r.read(7)
        return int.from_bytes(data_length_in_bytes, byteorder="big")

    async def recvStr(self, r) -> str:
        data_length = await self.getDataLength(r)
        BYTES_PER_TICK = 1024
        bytes_got = 0
        chunks = []
        while bytes_got < data_length:
            bytes_to_get = min(BYTES_PER_TICK, data_length - bytes_got)
            current = await r.read(bytes_to_get)
            if not current:
                raise ConnectionResetError("Client disconnected mid-request")
            chunks.append(current)
            bytes_got += len(current)
        return (b"".join(chunks)).decode()

    async def sendDataLength(self, w, data):
        await self.sendInt(w, len(data))

    async def getDataLength(self, r):
        assert isinstance(r, asyncio.StreamReader)
        return await self.recvInt(r)

    async def sendBool(self, w, givenBool):
        assert isinstance(givenBool, bool)
        if givenBool:
            data = "\x01"
        else:
            data = "\x00"
        w.write(data)
        await w.drain()

    async def getFileList(self, r, w):
        files = []
        for root, dirs, filenames in os.walk(FILES_LOCATION):
            for file in filenames:
                full_path = os.path.join(root, file)
                rel_path = os.path.relpath(full_path, FILES_LOCATION).replace("\\", "/")
                try:
                    validate_file_name(rel_path)
                except ValueError:
                    continue  # Only advertise names the client can represent.
                files.append(rel_path)
        payload = json.dumps(files, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        await self.sendDataLength(w, payload)
        # An oversized length signals an error. The client closes immediately.
        if len(payload) > MAX_FILE_LIST_BYTES:
            return
        w.write(payload)
        await w.drain()

    def _resolve_file_path(self, file_name):
        files_root = os.path.abspath(FILES_LOCATION)
        file_path = os.path.abspath(
            os.path.join(FILES_LOCATION, file_name.replace("/", os.sep))
        )
        if not file_path.startswith(files_root + os.sep):
            raise ValueError("Requested path is outside the shared folder")
        if not os.path.isfile(file_path):
            raise FileNotFoundError("Requested file does not exist")
        return file_path

    async def sendFile(self, r, w):
        assert isinstance(w, asyncio.StreamWriter)
        file_name = await self.recvStr(r)
        file_path = self._resolve_file_path(file_name)
        starting_byte = await self.recvInt(r)
        file_length = os.stat(file_path).st_size
        bytes_remain = file_length - starting_byte
        if bytes_remain > BYTES_TO_SEND:
            bytes_remain = BYTES_TO_SEND

        await self.sendInt(w, file_length)
        await self.sendInt(w, bytes_remain)
        if bytes_remain == 0:
            return

        with open(file_path, "rb") as file:
            file.seek(starting_byte)
            w.write(file.read(bytes_remain))
        await w.drain()

    async def sendFileSize(self, r, w):
        file_name = await self.recvStr(r)
        file_path = self._resolve_file_path(file_name)
        file_length = os.stat(file_path).st_size
        await self.sendInt(w, file_length)

    BYTE_MAP = {
        b"\x00": getFileList,
        b"\x01": sendFile,
        b"\x02": sendFileSize,
    }

    async def _handle_client(self, r, w):
        assert isinstance(r, asyncio.StreamReader)
        assert isinstance(w, asyncio.StreamWriter)
        try:
            func = self.BYTE_MAP[await r.read(1)]
            ip = r._transport.get_extra_info("peername")[0]
            self.connection_q.add(ip)
            await func(self, r, w)
        except ConnectionResetError:
            pass

    async def killServer(self):

        while True:
            eel.sleep(60)

    async def setPublicHost(self, host_ip):
        """Also listen on host_ip, or stop doing so when it is None."""
        if self.public_server:
            self.public_server.close()
            self.public_server = None
        if host_ip and self.HOST_IP in (host_ip, "0.0.0.0"):
            await self.main_server  # Raises if the original bind failed.
        elif host_ip:
            self.public_server = await asyncio.start_server(
                self._handle_client, host_ip, self.PORT
            )

    async def answerControl(self, control):
        host_ip = control.recv()
        try:
            await self.setPublicHost(host_ip)
            control.send((host_ip, None))
        except OSError as error:
            control.send((host_ip, str(error)))

    async def run(self, host_ip, port, kill, USER_COUNT, control):
        from download_queue import Interrupt

        self.HOST_IP = host_ip
        self.PORT = port
        self.public_server = None
        self.interrupt = kill
        self.connection_q = ConnectionQ(USER_COUNT)
        print("Ready to receive connections on {}:{}".format(self.HOST_IP, self.PORT))
        self.main_server = asyncio.ensure_future(
            asyncio.start_server(self._handle_client, self.HOST_IP, self.PORT)
        )
        user_count_task = asyncio.ensure_future(self.connection_q.run())
        while self.interrupt.empty():
            if control.poll():
                await self.answerControl(control)
            await asyncio.sleep(0)
        self.main_server.cancel()
        user_count_task.cancel()
        print("Shutting down server...")
        sys.exit(1)


def checkCorrectFile(base_file, checking_file) -> bool:
    assert isinstance(base_file, str)
    assert isinstance(checking_file, str)
    if checking_file[: len(base_file)] != base_file:  # bob.txt vs knob.txt
        return False
    if "." in base_file:
        if (
            checking_file.count(".") != base_file.count(".") + 1
        ):  # bob.png vs bob.1 , .bob.png vs .bob.1
            return False
        checking_extension = checking_file.split(".")[-2]
        base_extension = base_file.split(".")[-1]
        if checking_extension != base_extension:  # bob.png vs bob.jpg
            return False
    else:
        if checking_file.count(".") != 1:  # bob vs bob.png.1
            return False

    if "." != checking_file[len(base_file) : len(base_file) + 1]:  # bob.png vs bobb.png
        return False

    return True


class Client:
    def __init__(self, ip, port):
        self.ip = ip
        self.port = port
        self.buffer = BufferSize(1024)

    def getSocket(self) -> socket.socket:
        s = socket.socket()
        s.connect((self.ip, self.port))
        return s

    def sendInt(self, s, givenInt: int):
        data_length_in_bytes = givenInt.to_bytes(
            7, byteorder="big"
        )  # Please don't use files larger than 1 Pentabyte, thank you
        s.send(data_length_in_bytes)

    @staticmethod
    def _recv_exact(s, size):
        data = bytearray()
        while len(data) < size:
            chunk = s.recv(min(size - len(data), 65536))
            if not chunk:
                raise EOFError("Connection closed before response was complete")
            data.extend(chunk)
        return data

    def recvInt(self, s):
        int_in_bytes = self._recv_exact(s, 7)
        return int.from_bytes(int_in_bytes, byteorder="big")

    def sendDataLength(self, s, data):
        assert isinstance(s, socket.socket)
        self.sendInt(s, len(data))

    def recvBool(self, s) -> bool:
        assert isinstance(s, socket.socket)
        given_bool = s.recv(1)
        if given_bool == b"x\00":
            return False
        elif given_bool == b"x\01":
            return True
        else:
            raise Exception("{} is not a valid boolean".format(given_bool))

    def sendStr(self, s, givenString: str):
        as_bytes = givenString.encode()
        self.sendDataLength(s, as_bytes)
        s.send(as_bytes)

    def clearCorruptedTempFiles(self, flat_name):
        print("Clearing corrupted temp files for {}".format(flat_name))
        for file_name in os.listdir(INCOMPLETE_FILES_LOCATION):
            if checkCorrectFile(flat_name, file_name):
                try:
                    os.remove(os.path.join(INCOMPLETE_FILES_LOCATION, file_name))
                except OSError as e:
                    print(
                        "Failed to remove corrupted temp file {}: {}".format(
                            file_name, e
                        )
                    )

    def getDataLength(self, s) -> int:
        assert isinstance(s, socket.socket)
        return self.recvInt(s)

    def getFileList(self):
        with self.getSocket() as s:
            s.sendall(b"\x00")
            size = self.getDataLength(s)
            if size > MAX_FILE_LIST_BYTES:
                raise FileListTooLarge(
                    f"The host's file list exceeds the {MAX_FILE_LIST_BYTES // 1048576} MiB limit. "
                    "Ask the host to share fewer files."
                )
            payload = self._recv_exact(s, size)

        files = json.loads(payload.decode("utf-8"))
        if not isinstance(files, list):
            raise ValueError("Expected a JSON array of file names")
        for path in files:
            validate_file_name(path)
        return files

    def getTempFiles(self, file_name):
        assert isinstance(file_name, str)
        temp_files = []
        for current_file_name in os.listdir(INCOMPLETE_FILES_LOCATION):
            if checkCorrectFile(file_name, current_file_name):
                temp_files.append(
                    str(download_path(INCOMPLETE_FILES_LOCATION, current_file_name))
                )
        if len(temp_files) == 0:
            return []
        temp_files.sort(key=lambda x: int(x.split(".")[-1]))
        last = temp_files.pop()
        if os.stat(last).st_size == BYTES_TO_SEND:
            temp_files.append(last)
        if not all(
            os.stat(file_path).st_size == BYTES_TO_SEND for file_path in temp_files
        ):
            print(
                "Files for {} corrupted! Clearing and restarting download.".format(
                    file_name
                )
            )
            self.clearCorruptedTempFiles(file_name)
            return []

        return temp_files

    def requestFile(self, file_name, **kwargs):
        from download_queue import DownloadProgress

        assert isinstance(file_name, str)
        progress = kwargs.get("progress", None)
        interrupt = kwargs.get("interrupt", None)
        action_queue = kwargs.get("action_queue", None)
        if progress:
            assert isinstance(progress, DownloadProgress)
            assert progress and interrupt and action_queue
        destination = download_path(FILES_LOCATION, file_name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        flat_name = file_name.replace("/", "_")
        temp_files = self.getTempFiles(flat_name)
        if temp_files:
            starting_byte = (len(temp_files)) * BYTES_TO_SEND
        else:
            starting_byte = 0

        file_length = None
        while (not file_length or starting_byte < file_length) and (
            not progress or not progress.paused
        ):
            temp_file_name = download_path(
                INCOMPLETE_FILES_LOCATION, f"{flat_name}.{len(temp_files)}"
            )
            s = self.getSocket()
            s.send(b"\x01")
            self.sendStr(s, file_name)
            self.sendInt(s, starting_byte)
            file_length = self.recvInt(s)
            to_recieve_length = self.recvInt(s)
            if to_recieve_length == 0:
                s.close()
                # Only an explicit zero at EOF confirms all chunks are present.
                if starting_byte != file_length:
                    raise ValueError("Unexpected zero-length chunk before file completion")
                break
            overall_download_length = starting_byte
            bytes_recieved = 0
            file = open(temp_file_name, "wb")
            i = 0
            new_buffer_size_start = (self.buffer.getSize() // 1024) * 1024
            self.buffer = BufferSize(new_buffer_size_start)
            last_called_download_speed_tracker = time.time()
            total_bytes_download_speed_tracker = 0
            while bytes_recieved < to_recieve_length:
                time_before = time.time()
                buffer_size = self.buffer.getSize()
                data = s.recv(buffer_size)
                self.buffer.addHistory(time.time() - time_before)
                i += 1
                if i % 1000 == 0:
                    if progress:
                        download_speed = total_bytes_download_speed_tracker / (
                            time.time() - last_called_download_speed_tracker + 0.0001
                        )
                        last_called_download_speed_tracker = time.time()
                        total_bytes_download_speed_tracker = 0
                        progress.setDownloaded(
                            overall_download_length + bytes_recieved, download_speed
                        )
                bytes_recieved += len(data)
                total_bytes_download_speed_tracker += len(data)
                file.write(data)
                if interrupt and interrupt.interrupt:
                    from download_queue import INTERRUPTED_SENTINEL

                    raise Exception(INTERRUPTED_SENTINEL)
            starting_byte += bytes_recieved

            file.close()
            temp_files.append(temp_file_name)
            s.close()
        if progress and progress.paused:
            return False
        master_file = open(download_path(FILES_LOCATION, file_name), "wb")
        for temp_file in temp_files:
            file = open(temp_file, "rb")
            master_file.write(file.read())
            file.close()
        master_file.close()
        for temp_file in temp_files:
            os.remove(temp_file)
        if progress:
            action_queue.put({"function": "complete", "args": (progress.uniqueHash(),)})
        return True

    def requestFileSize(self, file_name):
        validate_file_name(file_name)
        s = self.getSocket()
        s.send(b"\x02")
        self.sendStr(s, file_name)
        return self.recvInt(s)


def server(host_ip, port, kill, USER_COUNT, control):
    server = Server()
    event_loop = asyncio.get_event_loop()
    try:
        # Also ends, with an error, when the app is killed and its queues vanish.
        event_loop.run_until_complete(
            server.run(host_ip, port, kill, USER_COUNT, control)
        )
    except:
        sys.exit(1)


def client(host_ip, port):
    client = Client(host_ip, port)
    file_list = client.getFileList()
    file_to_get = file_list[0]
    client.requestFile(file_to_get)


def setup():
    if not os.path.isdir(FILES_LOCATION):
        os.mkdir(FILES_LOCATION)
    if not os.path.isdir(INCOMPLETE_FILES_LOCATION):
        os.mkdir(INCOMPLETE_FILES_LOCATION)
