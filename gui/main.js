async function loadHosts() {
    func = eel.getHosts();
    hosts = await func();
    host_parent = document.getElementById("hosts")
    while (host_parent.firstChild) {
        host_parent.removeChild(host_parent.lastChild);
    }
    for (var i = 0; i < hosts.length; i++) {
        var host = hosts[i];
        host_elem = document.createElement("div");
        host_elem.classList.add('host');
        if (loadingFiles) host_elem.classList.add("disabled");
        host_elem.innerText = host;
        host_elem.id = host;
        host_parent.appendChild(host_elem);
    }
}


function intToByteLengthString(byte_length) {
    const BYTE = 1;
    const KILOBYTE = 1028;
    const MEGABYTE = 1000 * KILOBYTE;
    const GIGABYTE = 1000 * MEGABYTE;
    const PENTABYTE = 1000 * GIGABYTE;
    byte_length_list = [PENTABYTE, GIGABYTE, MEGABYTE, KILOBYTE, BYTE]
    byte_abbrv = ["PB", "GB", "MB", "KB", "B"]

    if (byte_length == 0) {
        return "0 B"
    }
    for (var i = 0; i < byte_length_list.length; i++) {
        var name = byte_abbrv[i];
        var base_size = byte_length_list[i];
        if (byte_length > base_size * 3) {
            return String((byte_length / base_size).toFixed(1)) + " " + name;
        }
    }

}

async function getUserCount() {
    func = eel.users_connected();
    return await func();
}

function intToTimeString(givenInt) {
    const SECOND = 1;
    const MINUTE = 60 * SECOND;
    const HOUR = 60 * MINUTE;
    const DAY = 24 * HOUR;
    const WEEK = 7 * DAY;

    if (givenInt < 0) {
        return "Time to complete: Infinite"
    }
    if (givenInt == 0) {
        return ""
    }

    const NAMES = ["Week", "Day", "Hour", "Minute", "Second"];
    const DENOMINATIONS = [WEEK, DAY, HOUR, MINUTE, SECOND];
    var times = []
    for (var i = 0; i < NAMES.length; i++) {
        var name = NAMES[i];
        var denomination = DENOMINATIONS[i];
        if (givenInt > denomination) {
            count = Math.floor(givenInt / denomination);
            givenInt = givenInt % denomination;
            if (count > 1) {
                name = name + "s";
            }
            times.push(String(count) + " " + name)
        }
        if (times.length == 2) {
            return "Time to complete: " + times[0] + ", " + times[1];
        }
    }
    if (times.length == 1) {
        return "Time to complete: " + times[0];
    }
    return "Time to complete: " + times[0] + ", " + times[1];
}

async function addHost() {
    IP = document.getElementById("addIP").value;
    await eel.addHost(IP);
    loadHosts();
}
async function removeHost(IP) {
    await eel.removeHost(IP)
    loadHosts();
}

const IPV4 = /^((25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$/;

// What the user has chosen. The server follows it through applyHosting().
const hostChoice = { enabled: false, mode: "custom", customIP: "" };
// What the server is doing. mode is null while it is not hosting.
// Unknown until the first syncHosting(), which enables the switch.
let hosting = null;
let applyingHosting = false;
let hostingChanges = 0;
let requestedHosting = null;
let queuedStop = null;
let connectedUsers = 0;

function wantedHosting() {
    if (hostChoice.enabled && hostChoice.mode == "public") return { mode: "public", ip: null };
    if (hostChoice.enabled && hostChoice.customIP) return { mode: "custom", ip: hostChoice.customIP };
    return { mode: null, ip: null };
}

function sameHosting(a, b) {
    // The public address is detected, so only the mode matters.
    return a.mode == b.mode && (a.mode != "custom" || a.ip == b.ip);
}

function renderHosting() {
    if (!hosting) return;
    const { enabled, mode } = hostChoice;
    const isPublic = mode == "public";
    const changing = applyingHosting || hosting.changing;
    const live = !changing && hosting.mode != null;
    const publicIP = live && hosting.mode == "public" ? hosting.ip : null;

    document.getElementById("hostEnabled").setAttribute("aria-checked", enabled);
    document.getElementById("hostEnabledText").innerText = enabled ? "Enabled" : "Disabled";
    document.getElementById("hostDisabled").hidden = enabled;
    document.getElementById("hostSettings").hidden = !enabled;
    document.getElementById("hostFooter").hidden = !enabled;

    document.getElementById("customMode").setAttribute("aria-pressed", !isPublic);
    document.getElementById("publicMode").setAttribute("aria-pressed", isPublic);
    document.getElementById("hostAddressLabel").innerText = isPublic ? "Public IPv4" : "Custom IPv4";
    document.getElementById("hostIP").hidden = isPublic;
    const output = document.getElementById("publicIP");
    output.hidden = !isPublic;
    const address = publicIP || "Detecting\u2026";
    // Rewriting the same text would clear the user's selection.
    if (output.innerText != address) output.innerText = address;
    output.classList.toggle("pending", !publicIP);
    document.getElementById("copyPublicIP").hidden = !publicIP;

    let status = "Not hosting";
    if (changing) {
        status = wantedHosting().mode ? "Starting\u2026" : "Stopping\u2026";
    } else if (live) {
        status = connectedUsers + " connected user" + (connectedUsers == 1 ? "" : "s");
    }
    document.getElementById("hostStatus").innerText = status;
}

// Choices made while the server is changing are picked up once it is done.
async function applyHosting() {
    if (applyingHosting) {
        // Queue the stop now, so that it happens even if the page reloads.
        if (!queuedStop && !sameHosting(wantedHosting(), requestedHosting)) {
            queuedStop = eel.setHosting(null)();
        }
        return;
    }
    applyingHosting = true;
    hostingChanges++;
    let error = null;
    try {
        while (!sameHosting(wantedHosting(), hosting)) {
            const wanted = requestedHosting = wantedHosting();
            renderHosting();
            let result = await eel.setHosting(wanted.mode, wanted.ip)();
            const superseded = queuedStop != null;
            if (superseded) {
                result = await queuedStop;
                queuedStop = null;
            }
            hosting = { mode: result.mode, ip: result.ip };
            error = result.error;
            if (!superseded && !sameHosting(wanted, hosting) && sameHosting(wanted, wantedHosting())) {
                // Leave a custom address on screen so it can be corrected.
                if (wanted.mode == "public") {
                    hostChoice.enabled = false;
                } else {
                    hostChoice.customIP = "";
                    document.getElementById("hostIP").setAttribute("aria-invalid", true);
                }
            }
        }
    } finally {
        applyingHosting = false;
        queuedStop = null;
        renderHosting();
    }
    if (error) await showHostingError(error);
}

async function showHostingError(error) {
    // Let the panel repaint before the alert blocks the page.
    await sleep(50);
    alert((hosting.mode ? "Hosting, but there was a problem.\n" : "Not hosting.\n") + error);
}

function toggleHosting() {
    hostChoice.enabled = !hostChoice.enabled;
    renderHosting();
    applyHosting();
}

function setHostMode(mode) {
    hostChoice.mode = mode;
    renderHosting();
    if (mode == "custom") document.getElementById("hostIP").focus();
    applyHosting();
}

function commitHostIP() {
    const input = document.getElementById("hostIP");
    const ip = input.value.trim();
    const valid = IPV4.test(ip);
    if (ip && !valid) input.setAttribute("aria-invalid", true);
    hostChoice.customIP = valid ? ip : "";
    applyHosting();
}

async function copyPublicIP() {
    try {
        await navigator.clipboard.writeText(hosting.ip);
    } catch {
        alert("Could not copy the address. Select it to copy it yourself.");
        return;
    }
    const showCopied = (copied) => {
        document.getElementById("copyIcon").style.display = copied ? "none" : "";
        document.getElementById("copiedIcon").style.display = copied ? "" : "none";
    };
    showCopied(true);
    await sleep(1600);
    showCopied(false);
}

// Follows changes made elsewhere: by another page, before a reload, or by the
// server stopping on its own.
async function syncHosting() {
    const before = hostingChanges;
    const current = await eel.getHosting()();
    if (applyingHosting || before != hostingChanges) return;
    const previous = hosting || { mode: null, ip: null, changing: false };
    hosting = current;
    document.getElementById("hostEnabled").disabled = false;
    if (current.mode != previous.mode || current.ip != previous.ip) {
        hostChoice.enabled = current.mode != null;
        if (current.mode) hostChoice.mode = current.mode;
        if (current.mode == "custom") {
            hostChoice.customIP = current.ip;
            document.getElementById("hostIP").value = current.ip;
            document.getElementById("hostIP").removeAttribute("aria-invalid");
        }
    }
    renderHosting();
    const wasActive = previous.mode || previous.changing;
    if (wasActive && !current.mode && !current.changing && current.error) {
        await showHostingError(current.error);
    }
}

function clearFiles() {
    files_parent = document.getElementById("files");
    while (files_parent.firstChild) {
        files_parent.removeChild(files_parent.lastChild);
    }
}

function toggleFolder(folderPath) {
    const escaped = CSS.escape(folderPath);
    const children = document.querySelector(`.folder-children[data-folder="${escaped}"]`);
    const toggle = document.querySelector(`.folder[data-folder="${escaped}"] .folder-toggle`);
    if (!children || !toggle) return;
    const isOpen = children.style.display !== "none";
    children.style.display = isOpen ? "none" : "block";
    toggle.classList.toggle("open", !isOpen);
}

function buildTree(paths) {
    const root = { folders: {}, files: [] };
    for (const path of paths) {
        const parts = path.split("/");
        let node = root;
        for (let i = 0; i < parts.length - 1; i++) {
            if (!node.folders[parts[i]])
                node.folders[parts[i]] = { folders: {}, files: [] };
            node = node.folders[parts[i]];
        }
        node.files.push(path);
    }
    return root;
}

function renderTree(node, parentElem, depth, pathPrefix) {
    for (const [name, subtree] of Object.entries(node.folders)) {
        const fullPrefix = pathPrefix ? pathPrefix + "/" + name : name;
        const indent = depth * 20;

        const folder_elem = document.createElement("div");
        folder_elem.classList.add("folder");
        folder_elem.dataset.folder = fullPrefix;
        folder_elem.style.marginLeft = indent + "px";
        folder_elem.style.width = "calc(100% - " + (indent + 12) + "px)";

        const icon_elem = document.createElement("span");
        icon_elem.classList.add("folder-icon");
        icon_elem.textContent = "\uD83D\uDCC1";

        const name_elem = document.createElement("span");
        name_elem.classList.add("folder-name");
        name_elem.textContent = name;
        name_elem.title = fullPrefix;

        const toggle_elem = document.createElement("span");
        toggle_elem.classList.add("folder-toggle");
        toggle_elem.textContent = "\u25BA";

        folder_elem.appendChild(icon_elem);
        folder_elem.appendChild(name_elem);
        folder_elem.appendChild(toggle_elem);
        parentElem.appendChild(folder_elem);

        const children_elem = document.createElement("div");
        children_elem.classList.add("folder-children");
        children_elem.dataset.folder = fullPrefix;
        children_elem.style.display = "none";

        renderTree(subtree, children_elem, depth + 1, fullPrefix);
        parentElem.appendChild(children_elem);
    }

    const indent = depth * 20;
    for (const filePath of node.files) {
        const fileName = filePath.split("/").pop();
        const file_elem = document.createElement("div");
        file_elem.id = filePath;
        file_elem.classList.add("file");
        file_elem.innerText = fileName;
        file_elem.title = filePath;
        file_elem.style.marginLeft = indent + "px";
        file_elem.style.width = "calc(100% - " + (indent + 12) + "px)";
        parentElem.appendChild(file_elem);
    }
}

let loadingFiles = false;

eel.expose(showFileListError);
function showFileListError(message) {
    alert(message);
}

async function getFiles(ip) {
    loadingFiles = true;
    try {
        const files = await eel.getFiles(ip)();
        const tree = buildTree(files);
        renderTree(tree, document.getElementById("files"), 0, "");
        return files;
    } finally {
        loadingFiles = false;
        for (const elem of document.getElementsByClassName("host")) {
            elem.classList.remove("disabled");
        }
    }
}

async function addFolderToQueue(folder_name, ip) {
    await eel.addFolderToQueue(folder_name, ip, 5003)();
}

async function getQueue() {
    unparsedList = await eel.getQueue()();
    parsedList = [];
    for (let x of unparsedList) {
        parsedList.push(JSON.parse(x))
    }
    return parsedList;
}

async function addToQueue(file_name, ip) {
    await eel.addToQueue(file_name, ip, 5003)();
}

async function refreshQueue() {
    q_parent = document.getElementById("queue");
    queue_objs = await getQueue();
    while (q_parent.firstChild) {
        q_parent.removeChild(q_parent.lastChild);
    }
    for (let q_json of queue_objs) {
        q_elem = document.createElement("div");
        q_elem.classList.add("queue_item");
        q_elem.id = q_json['hash'];
        q_text_elem = document.createElement('div');
        q_text_elem.innerText = q_json['filename'];
        q_text_elem.title = q_json['filename'];
        q_text_elem.classList.add("q_text_elem");
        q_server_elem = document.createElement("div");
        q_server_elem.innerText = q_json['ip'];
        q_server_elem.classList.add("q_server_elem");


        q_elem_top = document.createElement("div");
        q_elem_bottom = document.createElement("div");
        progress_elem = document.createElement("div");
        progress_elem.classList.add("progress");
        q_elem_top.appendChild(q_text_elem);

        q_elem_top.classList.add("q_top");
        q_elem_bottom.appendChild(q_server_elem)
        q_elem_bottom.appendChild(progress_elem);
        q_elem.appendChild(q_elem_top);
        q_elem.appendChild(q_elem_bottom);
        q_parent.appendChild(q_elem);

        remove_elem = document.createElement("div");
        remove_elem.innerText = "✘";
        remove_elem.classList.add("remove");
        q_elem_top.appendChild(remove_elem);
        var downloaded = q_json["downloaded"];
        var speed = q_json['speed'];
        var color = '#790d0d';
        if (q_json['complete'] == true) {
            color = '#002D2D';
            downloaded = q_json["filesize"];
            speed = 0
        } else {
            if (q_json['paused']) {
                pause_or_resume = document.createElement("div");
                pause_or_resume.innerText = "⏵︎";
                pause_or_resume.classList.add("pause");
            } else {
                pause_or_resume = document.createElement("div");
                pause_or_resume.innerText = "❚❚";
                pause_or_resume.classList.add("pause");
            }
            q_elem_top.appendChild(pause_or_resume)
        }
        var progress = new ProgressBar.Line('#' + q_json['hash'] + ' .progress', {
            color: color,
            easing: 'easeInOut'
        });
        progress.set(q_json["percent"]);


        q_elem_data = document.createElement("div");
        file_progress = document.createElement("div");
        file_progress.innerText = intToByteLengthString(downloaded) + "/" + intToByteLengthString(q_json["filesize"]);
        download_speed = document.createElement("div");
        download_speed.innerText = "Speed: " + intToByteLengthString(speed) + "/s"
        q_elem_data.appendChild(file_progress);
        q_elem_data.appendChild(download_speed);
        q_elem_data.classList.add("q_data")


        q_elem_time = document.createElement('div');
        if (q_json.path_error) q_elem_time.style.whiteSpace = "normal";
        q_elem_time.innerText = q_json.path_error
            ? "Blocked: " + q_json.path_error + ". Fix the path and resume."
            : intToTimeString(q_json['remains']);

        q_elem.appendChild(q_elem_data);
        q_elem.appendChild(q_elem_time);
    }
}
function sleep(time) {
    return new Promise((resolve) => setTimeout(resolve, time));
}
async function refreshQueueForever() {
    while (true) {
        await refreshQueue();
        await sleep(1000);
    }
}

async function pauseQueueAlternate(uniqueHash) {
    await eel.pauseQueueAlternate(uniqueHash)();
}

async function removeQueue(uniqueHash) {
    await eel.removeFromQueue(uniqueHash)();
}

async function updateHosting() {
    while (true) {
        await syncHosting();
        try {
            connectedUsers = await getUserCount();
        } catch (error) {
            console.error(error);  // Keep following the server's state.
        }
        await sleep(1000);
    }

}
