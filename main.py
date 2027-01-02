from network import *
from hosts import *
from download_queue import *
import eel
import gevent
import multiprocessing
import threading
import ctypes
import ipaddress
import sys
import os
import time
import upnp

SERVER_KILL = None
USERS_CONNECTED = None
SERVER_PROCESS = None
MANAGER = None
PORT = 5003
# mode is "custom" or "public" while hosting.
NOT_HOSTING = {"mode": None, "ip": None, "changing": False, "error": None}
HOSTING = NOT_HOSTING
OPENED_ROUTER = None  # The router on which this app has, or may have, opened the port
OPENED_FOR_CERTAIN = False  # If not, the port may belong to another computer
HOSTING_LOCK = threading.Lock()
CLOSING = False  # Set when the app closes, so that no new server starts


def startServer(ip):
    """Return once the server is listening, or raise if it cannot."""
    global SERVER_PROCESS
    if CLOSING:
        raise OSError("The app is closing")
    status, server_end = multiprocessing.Pipe()
    process = multiprocessing.Process(
        target=server,
        args=(ip, PORT, SERVER_KILL, USERS_CONNECTED, server_end),
    )
    SERVER_PROCESS = process
    process.start()
    try:
        if CLOSING:
            # The app may have tried to stop this process before it had started.
            SERVER_PROCESS = process
            raise OSError("The app is closing")
        deadline = time.monotonic() + 30
        while not status.poll(0.5):
            if not process.is_alive():
                raise OSError("The server stopped unexpectedly")
            if time.monotonic() > deadline:
                raise TimeoutError("The server did not respond")
        try:
            error = status.recv()
        except EOFError:
            raise OSError("The server stopped unexpectedly")
        if error:
            raise OSError(error)
    except Exception:
        stopServer()
        raise


def stopServer():
    global SERVER_PROCESS
    process, SERVER_PROCESS = SERVER_PROCESS, None
    if not process:
        return
    if process.is_alive():
        process.terminate()
        process.join(timeout=3)
        if process.is_alive():
            process.kill()
            process.join()
    try:
        USERS_CONNECTED[0] = 0
    except Exception as e:  # The process that holds the count may be gone too.
        print("Could not reset the user count: {}".format(e))


def closePublicPort():
    global OPENED_ROUTER
    if not OPENED_ROUTER:
        return
    close = upnp.close_port if OPENED_FOR_CERTAIN else upnp.close_own_port
    try:
        close(OPENED_ROUTER, PORT)
    except Exception:
        # The router may have moved since, for example by restarting.
        upnp.close_own_port(upnp.find_router(), PORT, OPENED_FOR_CERTAIN)
    OPENED_ROUTER = None


def closeLeftoverPort():
    """Close a port left open by an earlier run that did not exit cleanly."""
    try:
        router = upnp.find_router()  # Slow, so do not make other changes wait.
        with HOSTING_LOCK:
            if not OPENED_ROUTER:
                upnp.close_own_port(router, PORT)
    except Exception as e:
        print("Could not check for a leftover port mapping: {}".format(e))


def hostCustom(ip):
    startServer(ip)
    threading.Thread(target=closeLeftoverPort, daemon=True).start()
    return ip


def hostPublic():
    global OPENED_ROUTER
    global OPENED_FOR_CERTAIN
    router = upnp.find_router()
    public_ip = upnp.get_public_ip(router)
    startServer(router.lanaddr)
    try:
        upnp.open_port(router, PORT)
    except Exception as error:
        stopServer()
        # The router may have opened the port even though it reported an error.
        try:
            upnp.close_own_port(router, PORT)
        except Exception:
            OPENED_ROUTER, OPENED_FOR_CERTAIN = router, False
            raise OSError(
                "{}. Port {} may still be open on the router".format(error, PORT)
            )
        raise
    OPENED_ROUTER, OPENED_FOR_CERTAIN = router, True
    return public_ip


def changeHosting(mode, ip):
    global HOSTING
    with HOSTING_LOCK:
        HOSTING = {"mode": mode, "ip": ip, "changing": True, "error": None}
        host, error = None, None
        try:
            stopServer()
            try:
                closePublicPort()
            except Exception as e:
                error = "Port {} may still be open on the router: {}".format(PORT, e)
            if mode == "custom":
                ip = str(ipaddress.IPv4Address(ip))
                # A port that is still open would expose this server publicly.
                if OPENED_ROUTER and ip in (OPENED_ROUTER.lanaddr, "0.0.0.0"):
                    raise OSError(error)
                host = hostCustom(ip)
            elif mode == "public":
                host = hostPublic()
                error = None
            process = SERVER_PROCESS
            if host and not process:
                # Closing the app stops the server without waiting for this change.
                host = None
                raise OSError("The app is closing")
        except Exception as e:
            error = str(e) or type(e).__name__
        if error:
            print("Hosting error: {}".format(error))
        HOSTING = {**NOT_HOSTING, "error": error}
        if host:
            HOSTING.update(mode=mode, ip=host)
            threading.Thread(target=watchServer, args=(process,), daemon=True).start()
        return HOSTING


def watchServer(process):
    """Update the state if the server ends without being asked to."""
    global HOSTING
    process.join()
    with HOSTING_LOCK:
        if process is not SERVER_PROCESS:
            return  # It was stopped or replaced.
        HOSTING = {**NOT_HOSTING, "changing": True}  # Closing the port can be slow.
        error = "The server stopped unexpectedly"
        stopServer()
        try:
            closePublicPort()
        except Exception as e:
            error += ". Port {} may still be open on the router: {}".format(PORT, e)
        print("Hosting error: {}".format(error))
        HOSTING = {**NOT_HOSTING, "error": error}


@eel.expose
def setHosting(mode, ip=None):
    """Host in the given mode, or stop if it is None. Replaces any current hosting."""
    # This can take seconds, so keep it off the thread that serves the UI.
    return gevent.get_hub().threadpool.apply(changeHosting, (mode, ip))


@eel.expose
def getHosting():
    """Return the current hosting, or the requested one while it is changing."""
    return HOSTING


@eel.expose
def users_connected():
    global USERS_CONNECTED
    return USERS_CONNECTED[0]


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
    global SERVER_KILL
    global USERS_CONNECTED
    global MANAGER
    global CLOSING
    print("Starting setup...")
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
        CLOSING = True
        stopServer()
        if p.is_alive():
            p.terminate()
            p.join(timeout=3)
            if p.is_alive():
                p.kill()
                p.join()
        # After the server is gone, so a slow router cannot keep it running.
        changeHosting(None, None)
        MANAGER.shutdown()
        print("Execution complete")


if __name__ == "__main__":
    main()
