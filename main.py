from network import *
from hosts import *
from download_queue import *
import eel
import multiprocessing
import threading
import ctypes
import sys
import os

SERVER_KILL = None
USERS_CONNECTED = None
SERVER_PROCESS = None
MANAGER = None


@eel.expose
def hostServer(server_ip):
    global hosting
    global SERVER_KILL
    global USERS_CONNECTED
    global SERVER_PROCESS
    try:
        # server(server_ip, 5003)
        SERVER_PROCESS = multiprocessing.Process(
            target=server, args=(server_ip, 5003, SERVER_KILL, USERS_CONNECTED)
        )
        hosting = True
        SERVER_PROCESS.start()
        return True
    except Exception as e:
        print(e)
        return False


@eel.expose
def users_connected():
    global USERS_CONNECTED
    return USERS_CONNECTED[0]


@eel.expose
def checkHosting():
    global hosting
    return hosting


@eel.expose
def getFiles(ip):
    client = Client(ip, 5003)
    eel.sleep(0.5)
    try:
        return client.getFileList()
    except FileListTooLarge as error:
        eel.showFileListError(str(error))
        return []
    except:
        return []


@eel.expose
def getQueue():
    return [x.toJson() for x in generate_hash_lists()]


@eel.expose
def addToQueue(file_name, ip, port=5003):
    try:
        download_path(FILES_LOCATION, file_name)
    except DownloadPathError as error:
        eel.showFileListError(f"Cannot queue {file_name}. {error}.")
        return False
    client = Client(ip, port)
    filesize = client.requestFileSize(file_name)
    progress = DownloadProgress(file_name, filesize, ip, port)

    call = {
        "function": "add",
        "args": (progress,),
    }
    action_queue.put(call)
    return True


@eel.expose
def addFolderToQueue(folder_name, ip, port=5003):
    def _enqueue():
        client = Client(ip, port)
        try:
            all_files = client.getFileList()
        except FileListTooLarge as error:
            eel.showFileListError(str(error))
            return
        except:
            return
        folder_prefix = folder_name + "/"
        folder_files = [f for f in all_files if f.startswith(folder_prefix)]
        blocked = 0
        for file_name in folder_files:
            try:
                download_path(FILES_LOCATION, file_name)
                filesize = client.requestFileSize(file_name)
            except DownloadPathError:
                blocked += 1
                continue
            except Exception:
                continue
            progress = DownloadProgress(file_name, filesize, ip, port)
            action_queue.put({"function": "add", "args": (progress,)})
        if blocked:
            eel.showFileListError(
                f"Skipped {blocked} unsafe download path(s) in {folder_name}. "
                "Check for links outside the download folder."
            )

    threading.Thread(target=_enqueue, daemon=True).start()
    return True


@eel.expose
def removeFromQueue(uniqueHash):
    call = {
        "function": "remove",
        "args": (uniqueHash,),
    }
    action_queue.put(call)


@eel.expose
def pauseQueueAlternate(uniqueHash):
    print("Click pause toggle")
    call = {
        "function": "pause",
        "args": (uniqueHash,),
    }
    action_queue.put(call)
    return True


def runDownloadQueue(action_queue, shared_list):
    dq = DownloadQueue(action_queue, shared_list)
    dq.run()


def main():
    multiprocessing.freeze_support()
    global DOWNLOAD_QUEUE
    global generate_hash_lists
    global action_queue
    global hosting
    global SERVER_KILL
    global USERS_CONNECTED
    global SERVER_PROCESS
    global MANAGER
    print("Starting setup...")
    hosting = False
    setup()
    print("Setup complete")
    print("Starting queues...")
    MANAGER = multiprocessing.Manager()
    action_queue = MANAGER.Queue()
    shared_list = MANAGER.list()
    SERVER_KILL = MANAGER.Queue()
    USERS_CONNECTED = MANAGER.list()
    USERS_CONNECTED.append(0)
    action_queue.put({"function": "kill_reference", "args": (SERVER_KILL,)})
    print("Queues complete")
    DOWNLOAD_QUEUE = DownloadQueue(action_queue, shared_list)
    generate_hash_lists = DownloadQueue.HashListGenerator(shared_list)
    print("Starting eel...")
    gui_path = (
        os.path.join(sys._MEIPASS, "gui") if getattr(sys, "frozen", False) else "gui"
    )
    eel.init(gui_path)
    eel.start("main.html", block=False, port=0)
    print("Eel complete")
    print("Starting other process...")
    p = multiprocessing.Process(
        target=runDownloadQueue, args=(action_queue, shared_list), daemon=True
    )
    p.start()
    print("Process complete")
    print("Now useable")
    try:
        while True:
            eel.sleep(120)
    finally:
        action_queue.put({"function": "stop", "args": ()})
        if SERVER_PROCESS and SERVER_PROCESS.is_alive():
            SERVER_PROCESS.terminate()
            SERVER_PROCESS.join(timeout=3)
            if SERVER_PROCESS.is_alive():
                SERVER_PROCESS.kill()
                SERVER_PROCESS.join()
        if p.is_alive():
            p.terminate()
            p.join(timeout=3)
            if p.is_alive():
                p.kill()
                p.join()
        MANAGER.shutdown()
        print("Execution complete")


if __name__ == "__main__":
    main()
