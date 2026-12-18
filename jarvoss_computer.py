#!/usr/bin/env python3
"""Jarvoss Computer. Run: python jarvoss_computer.py https://jarvoss.example /approved/workbooks."""
import argparse
import queue
import threading
import getpass
from itertools import islice
import json
import os
from pathlib import Path
import re
import stat
import hashlib
import struct
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


APPLICATIONS = {
    "gimp": {"linux": "/usr/bin/gimp", "darwin": "/Applications/GIMP.app/Contents/MacOS/gimp"},
    "inkscape": {"linux": "/usr/bin/inkscape", "darwin": "/Applications/Inkscape.app/Contents/MacOS/inkscape"},
    "blender": {"linux": "/usr/bin/blender", "darwin": "/Applications/Blender.app/Contents/MacOS/Blender"},
    "libreoffice": {"linux": "/usr/bin/libreoffice", "darwin": "/Applications/LibreOffice.app/Contents/MacOS/soffice"},
}
OPEN_TYPES = {
    "gimp": {".png", ".jpg", ".jpeg", ".webp"}, "inkscape": {".png", ".jpg"}, "blender": set(), "libreoffice": {".xlsx", ".csv", ".txt", ".ods", ".odt", ".fodt", ".docx"},
    # The 10 bundled craft apps (apps/desktop/editors.js EDITORS): native GUI builds, staged from apps/office-suite/release-candidates.json's "gui" entries. Same ids as the CLI/MCP adapters; a different concern (open a window, not drive it headlessly).
    "wordcraft": {".docx", ".odt", ".fodt", ".txt", ".md"}, "gridcraft": {".xlsx", ".csv", ".ods"}, "deckcraft": {".pptx", ".odp"}, "pdfcraft": {".pdf"},
    "photocraft": {".png", ".jpg", ".jpeg", ".webp", ".tiff"}, "lightcraft": {".png", ".jpg", ".jpeg", ".webp", ".tiff", ".raw"}, "filmcraft": {".mp4", ".mov", ".webm", ".mkv"},
    "vectorcraft": {".svg", ".ai", ".eps"}, "effectcraft": {".svg", ".png", ".mp4"}, "designcraft": {".svg", ".pdf", ".indd"},
}
WRITE_TYPES = {".txt", ".csv", ".fodt"}   # .csv opens in LibreOffice Calc, .fodt (flat OpenDocument text) opens in Writer
FODT_HEAD = ('<?xml version="1.0" encoding="UTF-8"?>\n<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
             'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.2" office:mimetype="application/vnd.oasis.opendocument.text">'
             "<office:body><office:text>")


def writer_document(text):
    """Plain text as a LibreOffice Writer document: one paragraph per line, every character escaped."""
    from xml.sax.saxutils import escape
    return (FODT_HEAD + "".join("<text:p>" + escape(line) + "</text:p>" for line in text.split("\n")) + "</office:text></office:body></office:document>").encode("utf-8")


def approved_file(root, file, exists=True):
    if not isinstance(file, str) or any(part in {"", ".", ".."} for part in file.split("/")) or any(c in file for c in "\\:\x00"):
        raise ValueError("Use a relative file path")
    target = (root / file).resolve(strict=exists)
    if root not in target.parents or (exists and not target.is_file()):
        raise ValueError("File is outside the approved folder")
    return target


def installed(allowed, bundled_apps=None):
    """Which approved apps are really usable here. A bundled craft app (bundled_apps: id -> absolute executable path, from Jarvoss Desktop staging its own GUI builds) takes precedence over APPLICATIONS'
    fixed system paths; an id in neither mapping is simply not installed, never a lookup error."""
    bundled_apps = bundled_apps or {}
    result = {}
    for app in allowed:
        raw = bundled_apps.get(app)
        if raw is None and app in APPLICATIONS:
            raw = APPLICATIONS[app].get(sys.platform)
            if not raw and sys.platform == "win32" and app == "libreoffice":
                raw = r"C:\Program Files\LibreOffice\program\soffice.exe"
        if raw and Path(raw).is_file() and os.access(raw, os.X_OK):
            result[app] = raw
    return result


EDITORS = ("wordcraft", "gridcraft", "deckcraft", "pdfcraft", "photocraft", "filmcraft", "vectorcraft", "lightcraft", "effectcraft", "designcraft")
EDITOR_TIMEOUT = 120
MAX_TEXT = 8000


def editor_command(app, env=None):
    """The native editor's MCP program, configured the same way the Jarvoss server does (<ID>_MCP_COMMAND and <ID>_MCP_ARGS). None when unconfigured."""
    env = os.environ if env is None else env
    command = env.get(app.upper() + "_MCP_COMMAND")
    if not command:
        return None
    raw = env.get(app.upper() + "_MCP_ARGS", "").strip()
    try:
        args = json.loads(raw) if raw.startswith("[") else raw.split()
    except json.JSONDecodeError:
        return None
    return [command] + [str(a) for a in args]


def trusted_program(path):
    """A program Jarvoss may run: a real executable file that other users cannot replace (not group- or world-writable, in a folder they cannot write to)."""
    try:
        real = Path(path).resolve(strict=True)
        info = real.stat()
        parent = real.parent.stat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or not os.access(real, os.X_OK):
        return False
    return os.name != "posix" or not (info.st_mode & 0o022 or parent.st_mode & 0o002)


def unsafe_path_text(text):
    """Strings that name a place outside the approved folder (absolute, home, drive, URL-file, or a .. segment) are refused wherever they appear in an editor's arguments."""
    return bool(text.startswith(("/", "~", "file:")) or "\\" in text or re.match(r"^[A-Za-z]:", text) or any(part == ".." for part in text.split("/")))


def is_link(path):
    """A symlink, or a Windows directory junction: Python does not call a junction a symlink, anyone can create one, and it leads outside the folder just the same."""
    if path.is_symlink():
        return True
    tag = getattr(os.lstat(path), "st_reparse_tag", 0)   # Windows only; cloud-file placeholders use other tags and stay allowed
    return bool(tag) and tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def root_has_symlink(root):
    """True if anything inside the approved folder is a symlink. Editor tool arguments are an arbitrary, editor-defined schema (not just a "file" key), so there is no reliable way to resolve every string that might name a path before handing it to the editor's own process. A relative path that looks safe by its text can still lead outside the approved folder through a symlink the editor's filesystem access then follows, so the folder must not contain one at all."""
    for base, dirs, files in os.walk(root):
        for name in list(dirs) + files:
            if is_link(Path(base) / name):
                return True
    return False


def check_editor_arguments(value, depth=0):
    if depth > 8:
        raise ValueError("The editor arguments are nested too deeply")
    if isinstance(value, str):
        if unsafe_path_text(value) or "\x00" in value:
            raise ValueError("Editor arguments may only name files inside the approved folder")
    elif isinstance(value, dict):
        for key, item in value.items():
            check_editor_arguments(str(key), depth + 1)
            check_editor_arguments(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            check_editor_arguments(item, depth + 1)
    elif not (value is None or isinstance(value, (bool, int, float))):
        raise ValueError("Unsupported editor argument")


def runnable(command):
    """Windows has no shebang lines, so a program that is a Python script is started with this interpreter."""
    if os.name == "nt" and str(command[0]).lower().endswith(".py"):
        return [sys.executable, *command]
    return list(command)


class McpEditor:
    """One stdio MCP session with a native editor: a real initialize / tools list / tools call handshake, confined to the approved folder, then the process is stopped."""

    def __init__(self, command, root, timeout=EDITOR_TIMEOUT):
        env = {key: os.environ[key] for key in ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "APPDATA") if key in os.environ}
        env["BADGR_OFFICE_WORKSPACE"] = str(root)   # the editor's own workspace is the approved folder
        self.timeout = timeout
        self.lines = queue.Queue()
        self.process = subprocess.Popen(runnable(command), cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True)
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def request(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                raise ValueError("The editor did not answer in time") from None
            if line is None:
                raise ValueError("The editor stopped before answering")
            try:
                reply = json.loads(line)
            except json.JSONDecodeError:
                continue
            if reply.get("id") == self.next_id:
                if "error" in reply:
                    raise ValueError("The editor refused the request")
                return reply.get("result") or {}

    def start(self):
        self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "jarvoss-computer", "version": "1"}})
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.process.stdin.flush()
        return self

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def editor_status(app, root, env=None):
    """Whether an editor really answers MCP here, and what it can do. Installed is never assumed from a file existing."""
    command = editor_command(app, env)
    if not command:
        return {"id": app, "configured": False, "trusted": False, "handshake": False, "tools": []}
    if not trusted_program(command[0]):
        return {"id": app, "configured": True, "trusted": False, "handshake": False, "tools": []}
    try:
        with McpEditor(command, root, timeout=20) as editor:
            editor.start()
            tools = [str(t.get("name")) for t in editor.request("tools/list").get("tools", []) if isinstance(t, dict)][:100]
        return {"id": app, "configured": True, "trusted": True, "handshake": True, "tools": tools}
    except (ValueError, OSError):
        return {"id": app, "configured": True, "trusted": True, "handshake": False, "tools": []}


# Freefall (MIT, github.com/walidboulanouar/freefall) is the desktop-control backend. Jarvoss drives its own `freefall mcp` stdio server (configured like an editor:
# FREEFALL_MCP_COMMAND and FREEFALL_MCP_ARGS); Freefall's app does the capture, accessibility and input work behind its own safety gate. Nothing is re-implemented here.
# This layer adds only what Jarvoss owns: an allow-list of tools and modes, an expiring application-scoped authorization, a call budget, and receipts that never carry a frame.
FREEFALL_READ_TOOLS = ("task_status", "tasks")
FREEFALL_TOOLS = ("observe", "run_task", "act", "point", "stop", "set_mode")
FREEFALL_MODES = ("dry-run", "background", "guide")   # "drive" moves the user's own pointer; only the Freefall app can grant that consent, and this runner needs --allow-freefall-drive too
FREEFALL_MAX_SECONDS = 3600                           # an authorization may not reach further than an hour ahead
FREEFALL_MAX_CALLS = 200                              # per authorization
_freefall_calls = {}


def freefall_arguments(tool, arguments, drive=False):
    """Defence in depth: the same shape the server validated, checked again on this computer. Returns the exact arguments to send to Freefall."""
    if not isinstance(arguments, dict):
        raise ValueError("Freefall arguments must be an object")
    allowed_modes = FREEFALL_MODES + (("drive",) if drive else ())
    if tool == "task_status":
        if set(arguments) != {"id"} or not isinstance(arguments["id"], int) or isinstance(arguments["id"], bool) or arguments["id"] < 0:
            raise ValueError("Use a numeric task id")
        return {"id": arguments["id"]}
    if tool in {"tasks", "observe", "stop"}:
        if arguments:
            raise ValueError("That Freefall tool takes no arguments")
        return {}
    if tool == "run_task":
        text, mode = arguments.get("text"), arguments.get("mode", "dry-run")
        if set(arguments) - {"text", "mode"} or not isinstance(text, str) or not 1 <= len(text) <= 500 or "\x00" in text or mode not in allowed_modes:
            raise ValueError("Use a short task and an allowed mode")
        return {"text": text, "mode": mode}
    if tool == "set_mode":
        if set(arguments) != {"mode"} or arguments["mode"] not in allowed_modes:
            raise ValueError("Use an allowed mode")
        return {"mode": arguments["mode"]}
    if tool == "act":
        lines = arguments.get("lines")
        if set(arguments) != {"lines"} or not isinstance(lines, list) or not 1 <= len(lines) <= 10 or any(not isinstance(l, str) or not 1 <= len(l) <= 200 or re.search(r"[\x00-\x1f]", l) for l in lines):
            raise ValueError("Send between 1 and 10 short command lines")
        return {"lines": lines}
    if tool == "point":
        text = arguments.get("instruction")
        if set(arguments) != {"instruction"} or not isinstance(text, str) or not 1 <= len(text) <= 200 or re.search(r"[\x00-\x1f]", text):
            raise ValueError("Use one short pointing instruction")
        return {"instruction": text}
    raise ValueError("That Freefall tool is not available")


def freefall_authorize(authorization, apps, now):
    """An explicit, expiring, application-scoped control session: the application must be one this computer allows, and the window of time must be open and short."""
    if not isinstance(authorization, dict) or set(authorization) != {"application", "expires_at"}:
        raise ValueError("Control needs an authorization naming one application and an expiry")
    app, expires = authorization["application"], authorization["expires_at"]
    if app not in apps:
        raise ValueError("That application is not authorized for control on this computer")
    if not isinstance(expires, int) or isinstance(expires, bool) or expires <= now or expires > now + FREEFALL_MAX_SECONDS:
        raise ValueError("The control authorization has expired or is too long")
    key = (app, expires)
    if _freefall_calls.get(key, 0) >= FREEFALL_MAX_CALLS:
        raise ValueError("The control session's call budget is used up")
    _freefall_calls[key] = _freefall_calls.get(key, 0) + 1
    for old in [k for k in _freefall_calls if k[1] < now]:
        _freefall_calls.pop(old, None)




def _freefall_reply(result):
    """(text, structured value, frame) from one Freefall MCP result. Text may be JSON; structured content may wrap a list as {"result": [...]}."""
    parts = [c for c in result.get("content", []) if isinstance(c, dict)]
    text = "\n".join(c.get("text", "") for c in parts if c.get("type") == "text")[:MAX_TEXT]
    value = result.get("structuredContent")
    if isinstance(value, dict) and set(value) == {"result"}:
        value = value["result"]
    if value is None:
        try:
            value = json.loads(text)
        except ValueError:
            value = None
    frames = [c for c in parts if c.get("type") == "image" and isinstance(c.get("data"), str)]
    frame = {"base64_bytes": len(frames[0]["data"]), "sha256": hashlib.sha256(frames[0]["data"].encode()).hexdigest(), "stored": False} if frames else None
    return text, value, frame


def _freefall_call(freefall, tool, arguments):
    result = freefall.request("tools/call", {"name": "freefall_" + tool, "arguments": arguments})
    if result.get("isError"):
        raise ValueError("Freefall reported an error")
    return _freefall_reply(result)


def freefall_bound(freefall, application):
    """The authorization names an application; Freefall's own live session must be bound to exactly that application, capturing only its windows. Nothing the caller sent is trusted for this."""
    try:
        text, value, frame = _freefall_call(freefall, "observe", {})
    except ValueError:
        raise ValueError("Freefall's active session could not be confirmed for that application") from None
    if not isinstance(value, dict) or value.get("target_app") != application or value.get("capture") != "app":
        raise ValueError("Freefall's active session is not bound to the authorized application")
    return text, value, frame


def run_freefall(root, tool, arguments, env=None, application=None, expires_at=None, now=None, run=None):
    """Controls Freefall's MCP server for one call. Every call except stop first proves Freefall's real session is bound to the authorized application. Receipts carry
    `verified` only for an outcome Freefall itself confirmed: the observation, the task reaching done, every command line confirmed, the mode applied. Frames are reduced to a size and digest."""
    command = editor_command("freefall", env)
    if not command or not trusted_program(command[0]):
        raise ValueError("Freefall is not installed or is not a trusted program")
    with McpEditor(command, root) as freefall:
        freefall.start()
        names = {t.get("name") for t in freefall.request("tools/list").get("tools", []) if isinstance(t, dict)}
        if "freefall_" + tool not in names or (tool != "stop" and "freefall_observe" not in names):
            raise ValueError("Freefall has no such tool")
        data = {"tool": tool, "verified": False}
        if tool != "stop":
            if application is None:
                raise ValueError("Control needs an authorized application")
            text, session, frame = freefall_bound(freefall, application)
            data.update(application=application, bound=True, mode=session.get("mode"), simulated=session.get("mode") == "dry-run")
        try:
            if tool == "observe":
                data.update(text=text, verified=True)
                if frame:
                    data["frame"] = frame
            elif tool == "run_task":
                _freefall_run_task(freefall, arguments, application, data, expires_at, time.time() if now is None else now, run)
            elif tool == "set_mode":
                _freefall_call(freefall, "set_mode", arguments)
                _, after, _ = freefall_bound(freefall, application)
                data.update(mode=after.get("mode"), simulated=after.get("mode") == "dry-run", verified=after.get("mode") == arguments["mode"])
            elif tool == "act":
                _, confirmed, _ = _freefall_call(freefall, "act", arguments)
                lines = confirmed if isinstance(confirmed, list) else []
                data.update(requested=len(arguments["lines"]), confirmed=len(lines), text="\n".join(str(l) for l in lines)[:MAX_TEXT])
                data["verified"] = len(lines) == len(arguments["lines"]) and all(isinstance(l, str) and re.search(r"\((ok|ok, simulated)\)$", l) for l in lines)   # a refused, denied, skipped or errored line is text in the same list
                freefall_bound(freefall, application)   # the session is still on that application afterwards
            elif tool == "point":
                _, confirmed, _ = _freefall_call(freefall, "point", arguments)
                lines = confirmed if isinstance(confirmed, list) else []
                data.update(requested=1, confirmed=len(lines), text="\n".join(str(l) for l in lines)[:MAX_TEXT], verified=len(lines) == 1 and isinstance(lines[0], str) and re.search(r"\(pointer (done|pressed)\b", lines[0]) is not None)
            elif tool == "stop":
                _, stopped, _ = _freefall_call(freefall, "stop", {})
                data["verified"] = isinstance(stopped, dict) and stopped.get("stopped") is True
                if data["verified"]:
                    for task in list(_freefall_active):
                        _freefall_finish(task, "stopped", "stopped_by_request", False)
        except ValueError as error:
            if str(error).startswith(("Freefall's active session", "Control needs")):
                raise
            return {"ok": False, "error": "Freefall reported an error", "data": {**data, "verified": False}}
    return {"ok": True, "data": data}


def read_freefall(root, tool, arguments, env=None):
    """A status read of Freefall's tasks: no screen, no input, no frame. It reports what Freefall says and claims nothing is verified."""
    command = editor_command("freefall", env)
    if not command or not trusted_program(command[0]):
        raise ValueError("Freefall is not installed or is not a trusted program")
    with McpEditor(command, root) as freefall:
        freefall.start()
        if "freefall_" + tool not in {t.get("name") for t in freefall.request("tools/list").get("tools", []) if isinstance(t, dict)}:
            raise ValueError("Freefall has no such tool")
        try:
            text, value, _ = _freefall_call(freefall, tool, arguments)
        except ValueError:
            return {"ok": False, "error": "Freefall reported an error"}
    data = {"tool": tool, "text": text, "verified": False}
    if isinstance(value, (dict, list)):
        data["structured"] = value
    if tool == "task_status":
        with _freefall_lock:
            ended, active = _freefall_ended.get(arguments["id"]), arguments["id"] in _freefall_active
        data["watched"] = active
        with _freefall_lock:
            stopping = (_freefall_active.get(arguments["id"]) or {}).get("stopping")
        if stopping:
            data["stopping"] = stopping
        if ended:
            data.update(ended=ended["state"], reason=ended["reason"])
            # Completed and still bound to the authorized application at the end: the only status that is a verified outcome.
            data["verified"] = ended["state"] == "done" and ended["bound"] is True and isinstance(value, dict) and value.get("state") == "done"
    return {"ok": True, "data": data}


def _freefall_run_task(freefall, arguments, application, data, expires_at, now, run=None):
    """Start one task and hand it to the watchdog. The call returns as soon as Freefall has the task, so the runner stays free to hear a cancel, a revoke or an expiry.
    `verified` here means: Freefall started the task and its live session is bound to the authorized application. Completion is verified later, by freefall_status."""
    _, started, _ = _freefall_call(freefall, "run_task", arguments)
    task = started.get("task_id") if isinstance(started, dict) else None
    if not isinstance(task, int) or isinstance(task, bool):
        raise ValueError("Freefall did not start a task")
    until = expires_at if isinstance(expires_at, int) else int(now) + FREEFALL_MAX_SECONDS
    freefall_watch_add(task, application, min(until, int(now) + FREEFALL_MAX_SECONDS), run)
    data.update(task_id=task, state="running", watched=True, verified=True, expires_at=until)


# ---- The watchdog: what keeps an authorized task inside its authorization while it runs -----------------------------------------------------------------
# One entry per running task. Every tick checks the clock (expiry), then Freefall's own session (still bound to the same application?) and the task's state. Anything that
# no longer holds stops the task through Freefall's own stop. The server can also ask for a stop (cancel, revoke) in its poll reply; so can a lost pairing.
_freefall_active = {}          # task id -> {"application", "expires_at", "run", "checked"}
_freefall_ended = {}           # task id -> {"state", "reason", "bound", "ended_at"}
_freefall_lock = threading.Lock()
FREEFALL_WATCH_SECONDS = 1.0
FREEFALL_ENDED_KEEP = 200


def freefall_watch_add(task, application, expires_at, run=None):
    with _freefall_lock:
        _freefall_active[task] = {"application": application, "expires_at": expires_at, "run": run, "stopping": None}
        _freefall_ended.pop(task, None)


def freefall_active_runs():
    with _freefall_lock:
        return sorted({v["run"] for v in _freefall_active.values() if v["run"]})


def _freefall_finish(task, state, reason, bound):
    with _freefall_lock:
        _freefall_active.pop(task, None)
        _freefall_ended[task] = {"state": state, "reason": reason, "bound": bound, "ended_at": time.time()}
        for old in sorted(_freefall_ended, key=lambda t: _freefall_ended[t]["ended_at"])[:-FREEFALL_ENDED_KEEP]:
            _freefall_ended.pop(old, None)


def _freefall_try_stop(root, env):
    """One attempt to stop Freefall's task through its own stop. True only when Freefall confirms it."""
    command = editor_command("freefall", env)
    try:
        if command and trusted_program(command[0]):
            with McpEditor(command, root, timeout=15) as freefall:
                freefall.start()
                _, value, _ = _freefall_call(freefall, "stop", {})
                return isinstance(value, dict) and value.get("stopped") is True
    except (ValueError, OSError):
        pass
    return False


def freefall_stop_all(root, env, reason, runs=None, attempts=1):
    """Orders every watched task (or those of the named runs) to stop, and records why. A task leaves supervision only when Freefall CONFIRMS the stop: until then it stays
    watched in a `stopping` state and the watchdog retries every second. Returns how many were ordered to stop."""
    with _freefall_lock:
        tasks = [t for t, v in _freefall_active.items() if runs is None or v["run"] in runs]
        for t in tasks:
            _freefall_active[t]["stopping"] = _freefall_active[t]["stopping"] or reason
    if not tasks:
        return 0
    for _ in range(max(1, attempts)):
        if _freefall_try_stop(root, env):
            for task in tasks:
                with _freefall_lock:
                    why = _freefall_active.get(task, {}).get("stopping") or reason
                _freefall_finish(task, "stopped", why, False)
            break
    return len(tasks)


def freefall_drain(root, env, reason, pause=time.sleep, between=None):
    """Used when this computer is about to stop taking work (a rejected pairing): orders every task to stop and does not return until Freefall has confirmed each stop.
    A task is never left running unsupervised; if Freefall cannot confirm, this keeps retrying (the watchdog's own expiry ordering continues meanwhile)."""
    freefall_stop_all(root, env, reason)
    while freefall_active_runs() or _freefall_active_any():
        if between:
            between()
        freefall_watch_once(root, env)
        if _freefall_active_any():
            pause(FREEFALL_WATCH_SECONDS)


def _freefall_active_any():
    with _freefall_lock:
        return bool(_freefall_active)


def freefall_watch_once(root, env, now=None):
    """One watchdog pass over every active task. Tasks already being stopped are retried first; expiry needs no call to Freefall; binding and state do."""
    clock = time.time() if now is None else now
    with _freefall_lock:
        for task, v in _freefall_active.items():
            if not v["stopping"] and clock >= v["expires_at"]:
                v["stopping"] = "authorization_expired"
        stopping = [t for t, v in _freefall_active.items() if v["stopping"]]
    if stopping:
        if _freefall_try_stop(root, env):
            for task in stopping:
                with _freefall_lock:
                    why = _freefall_active.get(task, {}).get("stopping") or "stopped"
                _freefall_finish(task, "stopped", why, False)
    with _freefall_lock:
        items = [(t, v) for t, v in _freefall_active.items() if not v["stopping"]]
    if not items:
        return
    command = editor_command("freefall", env)
    if not command or not trusted_program(command[0]):
        freefall_stop_all(root, env, "freefall_unavailable")
        return
    try:
        with McpEditor(command, root, timeout=15) as freefall:
            freefall.start()
            for task, entry in items:
                try:
                    freefall_bound(freefall, entry["application"])
                except ValueError:
                    with _freefall_lock:
                        entry["stopping"] = "binding_changed"
                    try:
                        _, value, _ = _freefall_call(freefall, "stop", {})
                        if isinstance(value, dict) and value.get("stopped") is True:
                            _freefall_finish(task, "stopped", "binding_changed", False)
                    except ValueError:
                        pass   # still `stopping`: retried next pass
                    continue
                _, status, _ = _freefall_call(freefall, "task_status", {"id": task})
                state = status.get("state") if isinstance(status, dict) else None
                if state in ("done", "stopped"):
                    try:
                        freefall_bound(freefall, entry["application"])
                        bound = True
                    except ValueError:
                        bound = False
                    _freefall_finish(task, state, None if bound else "binding_changed", bound)
    except (ValueError, OSError):
        freefall_stop_all(root, env, "watchdog_unavailable")   # a task nobody can watch is ordered to stop, and stays watched until that is confirmed


def freefall_final_receipt(task, started):
    """The completion receipt for a deferred run_task step, or None while the task is still running or being stopped."""
    with _freefall_lock:
        ended = _freefall_ended.get(task)
    if ended is None:
        return None
    done = ended["state"] == "done" and ended["bound"] is True
    data = {k: v for k, v in started.items() if k not in ("watched", "frame")}
    data.update(state=ended["state"], verified=done, bound=ended["bound"] is True)
    if ended["reason"]:
        data["reason"] = ended["reason"]
    return {"ok": True, "data": data}


def freefall_watchdog(root, env):
    while True:
        try:
            freefall_watch_once(root, env)
        except Exception:   # the watchdog never dies: a pass that failed is retried a second later
            pass
        time.sleep(FREEFALL_WATCH_SECONDS)


def call_freefall(root, args, freefall, env=None, now=None, run=None):
    tool = args.get("tool")
    if not isinstance(tool, str) or tool not in FREEFALL_TOOLS or args.get("approved") is not True or set(args) - {"tool", "arguments", "authorization", "approved"}:
        raise ValueError("The Freefall call is not approved or is malformed")
    cleaned = freefall_arguments(tool, args.get("arguments", {}), freefall.get("drive", False))
    clock = time.time() if now is None else now
    authorization = args.get("authorization")
    if tool != "stop":   # stopping is always allowed: an interruption never waits for authorization
        freefall_authorize(authorization, freefall.get("apps", ()), clock)
    return run_freefall(root, tool, cleaned, env, application=authorization["application"] if tool != "stop" else None, expires_at=authorization["expires_at"] if tool != "stop" else None, now=clock, run=run)


# ---- One authorized window, streamed to Immersive ------------------------------------------------------------------------------------------------------
# Only while a person has authorized ONE application in Jarvoss (and this computer allows it with --allow-stream-app) the runner captures that application's own
# window (never the desktop), downsizes it to a small JPEG and posts it. Nothing is saved to disk. If the window cannot be found or isolated, nothing is sent.
STREAM_MAX_BYTES = 40000
STREAM_INTERVAL = 1.0


def find_window(application, run=None):
    """The id of the largest viewable window whose title or class names `application` (X11). None when there is no such window: fail closed."""
    run = run or run_tool
    if not sys.platform.startswith("linux"):
        raise ValueError("Window streaming is not supported on this platform")
    wanted = application.lower()
    best = None
    for line in run(["xwininfo", "-root", "-tree"]).splitlines():
        match = re.match(r'\s*(0x[0-9a-f]+) (?:"(.*?)"|\(has no name\)): \((.*?)\)\s+(\d+)x(\d+)\+', line)
        if not match:
            continue
        ident, title, klass, width, height = match.group(1), match.group(2) or "", match.group(3), int(match.group(4)), int(match.group(5))
        if wanted not in title.lower() and wanted not in klass.lower():
            continue
        if width < 50 or height < 50 or "IsViewable" not in run(["xwininfo", "-id", ident]):
            continue
        if best is None or width * height > best[1]:
            best = (ident, width * height)
    return best[0] if best else None


def window_frame(application, run=None, capture=None):
    """One JPEG (bytes) of that application's window, or None. The picture is taken from the window itself, so another window stacked over it is not captured."""
    ident = find_window(application, run)
    if not ident:
        return None
    capture = capture or (lambda command: subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True).stdout)
    for quality in (60, 45, 30):
        data = capture(["import", "-window", ident, "-resize", "960x960>", "-quality", str(quality), "jpeg:-"])
        if data[:3] == b"\xff\xd8\xff" and len(data) <= STREAM_MAX_BYTES:
            return data
    return None


def stream_windows(request, apps, stop=None, sleep=time.sleep, clock=time.time, capture=window_frame):
    """Poll the authorization, and while it is open and names an application this computer allows, post a frame of that window. Ends when `stop` says so."""
    seq = 0
    last = None
    while not (stop and stop()):
        wait = 3.0
        try:
            granted = (request({"action": "stream_status"}) or {}).get("stream")
            if granted and granted.get("application") in apps and granted.get("expires_at", 0) / 1000 > clock():
                wait = STREAM_INTERVAL
                seq = max(seq, int(granted.get("last_seq", 0))) + 1
                data = capture(granted["application"])
                if data is not None:
                    import base64
                    sent = request({"action": "frame", "application": granted["application"], "seq": seq, "captured_at": int(clock() * 1000), "jpeg_b64": base64.b64encode(data).decode("ascii")}) or {}
                    last = sent.get("reason") or last
        except (ValueError, OSError, subprocess.SubprocessError, URLError, HTTPError, json.JSONDecodeError):
            pass   # a failed capture or a dropped connection simply sends nothing
        sleep(wait)
    return last


def snapshot(root):
    """Size and modification time of files in the approved folder (two levels), so the receipt can name exactly what an editor changed."""
    found = {}
    for base, dirs, files in os.walk(root):
        depth = len(Path(base).relative_to(root).parts)
        dirs[:] = [d for d in dirs if not d.startswith(".")] if depth < 1 else []
        for name in files:
            if name.startswith("."):
                continue
            path = Path(base) / name
            try:
                if not path.is_symlink():
                    info = path.stat()
                    found[path.relative_to(root).as_posix()] = (info.st_size, info.st_mtime_ns)
            except OSError:
                continue
        if len(found) > 2000:
            break
    return found


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def call_editor(root, args, allowed, env=None):
    app, tool, arguments = args.get("application"), args.get("tool"), args.get("arguments", {})
    if app not in EDITORS or app not in allowed:
        raise ValueError("That editor is not approved on this computer")
    if args.get("approved") is not True or not isinstance(tool, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,99}", tool) or not isinstance(arguments, dict):
        raise ValueError("The editor call is not approved or is malformed")
    check_editor_arguments(arguments)
    if root_has_symlink(root):
        raise ValueError("The approved folder contains a symlink; editor calls are refused until it is removed")
    command = editor_command(app, env)
    if not command or not trusted_program(command[0]):
        raise ValueError("The editor is not installed or is not a trusted program")
    before = snapshot(root)
    with McpEditor(command, root) as editor:
        editor.start()
        if tool not in {t.get("name") for t in editor.request("tools/list").get("tools", []) if isinstance(t, dict)}:
            raise ValueError("The editor has no such tool")
        result = editor.request("tools/call", {"name": tool, "arguments": arguments})
    text = "\n".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict) and c.get("type") == "text")[:MAX_TEXT]
    after = snapshot(root)
    files = []
    for name in sorted(after):
        if before.get(name) != after[name]:
            files.append({"file": name, "change": "created" if name not in before else "modified", "bytes": after[name][0], "sha256": file_digest(root / name)})
    if result.get("isError"):
        return {"ok": False, "error": "The editor reported an error"}
    data = {"application": app, "tool": tool, "text": text, "files": files[:50], "verified": True}
    if isinstance(result.get("structuredContent"), (dict, list)):
        data["structured"] = result["structuredContent"]
    return {"ok": True, "data": data}


MAX_CAPTURE = (1920, 1080)
MAX_ACTIONS = 10
KEYS = {"enter", "tab", "escape", "backspace", "up", "down", "left", "right", "ctrl+a", "ctrl+c", "ctrl+v", "ctrl+s", "ctrl+z"}
XDOTOOL_KEYS = {"enter": "Return", "tab": "Tab", "escape": "Escape", "backspace": "BackSpace", "up": "Up", "down": "Down", "left": "Left", "right": "Right"}
MAC_KEY_CODES = {"enter": 36, "tab": 48, "escape": 53, "backspace": 51, "left": 123, "right": 124, "down": 125, "up": 126}
WINDOWS_KEYS = {"enter": "{ENTER}", "tab": "{TAB}", "escape": "{ESC}", "backspace": "{BACKSPACE}", "up": "{UP}", "down": "{DOWN}", "left": "{LEFT}", "right": "{RIGHT}"}
POWERSHELL = ["powershell", "-NoProfile", "-NonInteractive", "-Command"]


def run_tool(command, **options):
    env = {key: val for key, val in os.environ.items() if key in {
        "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY",
        "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "TEMP", "TMP",
    }}
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, timeout=15, check=True, text=True, **options).stdout


def screen_size():
    if sys.platform.startswith("linux"):
        width, height = run_tool(["xdotool", "getdisplaygeometry"]).split()
    elif sys.platform == "darwin":
        width, height = run_tool(["osascript", "-e", 'tell application "Finder" to get bounds of window of desktop']).replace(" ", "").split(",")[2:4]
    elif sys.platform == "win32":
        width, height = run_tool(POWERSHELL + ["Add-Type -AssemblyName System.Windows.Forms; $b=[Windows.Forms.SystemInformation]::PrimaryMonitorSize; \"$($b.Width) $($b.Height)\""]).split()
    else:
        raise ValueError("Desktop control is not supported on this platform")
    return int(width), int(height)


def png_size(path):
    with path.open("rb") as stream:
        head = stream.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("The screen capture was not a PNG image")
    return struct.unpack(">II", head[16:24])


def capture_screen(root, args):
    """Save one PNG of the screen (or one bounded region) inside the approved folder and return a verifiable receipt."""
    width, height = screen_size()
    region = args.get("region")
    if region is not None:
        x, y, w, h = (region.get(key) for key in ("x", "y", "width", "height"))
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (x, y, w, h)) or x < 0 or y < 0 or w < 1 or h < 1 \
                or w > MAX_CAPTURE[0] or h > MAX_CAPTURE[1] or x + w > width or y + h > height:
            raise ValueError("The capture region is outside the screen or too large")
    elif width > MAX_CAPTURE[0] or height > MAX_CAPTURE[1]:
        raise ValueError("Choose a capture region: the screen is larger than the capture limit")
    name = "capture-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".png"
    target = approved_file(root, name, exists=False)
    if sys.platform.startswith("linux"):
        run_tool(["import", "-window", "root"] + (["-crop", f"{w}x{h}+{x}+{y}", "+repage"] if region else []) + [str(target)])
    elif sys.platform == "darwin":
        run_tool(["screencapture", "-x"] + (["-R", f"{x},{y},{w},{h}"] if region else []) + [str(target)])
    elif sys.platform == "win32":
        left, top, cw, ch = (x, y, w, h) if region else (0, 0, width, height)
        script = ("Add-Type -AssemblyName System.Drawing; $b=New-Object Drawing.Bitmap %d,%d; $g=[Drawing.Graphics]::FromImage($b); "
                  "$g.CopyFromScreen(%d,%d,0,0,$b.Size); $b.Save('%s',[Drawing.Imaging.ImageFormat]::Png)") % (cw, ch, left, top, str(target).replace("'", "''"))
        run_tool(POWERSHELL + [script])
    else:
        raise ValueError("Desktop control is not supported on this platform")
    size = png_size(target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    return {"ok": True, "data": {"file": name, "width": size[0], "height": size[1], "bytes": target.stat().st_size, "sha256": digest, "verified": size == ((w, h) if region else (width, height))}}


def one_input(action, width, height):
    kind = action.get("type")
    if kind == "click":
        x, y, button = action.get("x"), action.get("y"), action.get("button", "left")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (x, y)) or not (0 <= x < width and 0 <= y < height) or button not in {"left", "right"}:
            raise ValueError("The click is outside the screen")
        if sys.platform.startswith("linux"):
            run_tool(["xdotool", "mousemove", str(x), str(y), "click", "1" if button == "left" else "3"])
        elif sys.platform == "darwin":
            if button != "left":
                raise ValueError("Right click is not supported on this platform")
            run_tool(["osascript", "-e", f'tell application "System Events" to click at {{{x}, {y}}}'])
        else:
            down, up = (0x2, 0x4) if button == "left" else (0x8, 0x10)
            run_tool(POWERSHELL + ["Add-Type -TypeDefinition 'using System.Runtime.InteropServices; public class M { [DllImport(\"user32.dll\")] public static extern bool SetCursorPos(int x,int y); [DllImport(\"user32.dll\")] public static extern void mouse_event(int f,int x,int y,int d,int e); }'; "
                                   f"[M]::SetCursorPos({x},{y}); [M]::mouse_event({down},0,0,0,0); [M]::mouse_event({up},0,0,0,0)"])
    elif kind == "type":
        text = action.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= 200 or not text.isprintable():
            raise ValueError("Typed text must be 1 to 200 printable characters")
        if sys.platform.startswith("linux"):
            run_tool(["xdotool", "type", "--delay", "20", "--", text])
        elif sys.platform == "darwin":
            run_tool(["osascript", "-e", 'tell application "System Events" to keystroke "' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'])
        else:
            run_tool(POWERSHELL + ["Add-Type -AssemblyName System.Windows.Forms; [Windows.Forms.SendKeys]::SendWait('" + re.sub(r"([+^%~(){}\[\]])", r"{\1}", text).replace("'", "''") + "')"])
    elif kind == "key":
        key = action.get("key")
        if key not in KEYS:
            raise ValueError("That key is not allowed")
        if sys.platform.startswith("linux"):
            run_tool(["xdotool", "key", XDOTOOL_KEYS.get(key, key)])
        elif sys.platform == "darwin":
            if key in MAC_KEY_CODES:
                run_tool(["osascript", "-e", f'tell application "System Events" to key code {MAC_KEY_CODES[key]}'])
            else:
                run_tool(["osascript", "-e", f'tell application "System Events" to keystroke "{key[-1]}" using command down'])
        else:
            run_tool(POWERSHELL + ["Add-Type -AssemblyName System.Windows.Forms; [Windows.Forms.SendKeys]::SendWait('" + (WINDOWS_KEYS.get(key) or "^" + key[-1]) + "')"])
    else:
        raise ValueError("Unsupported input action")
    return kind


def send_input(args):
    """Perform a short, validated list of clicks, typed text and allowed keys. No shell, no arbitrary key chords."""
    actions = args.get("actions")
    if not isinstance(actions, list) or not 1 <= len(actions) <= MAX_ACTIONS:
        raise ValueError(f"Send between 1 and {MAX_ACTIONS} input actions")
    width, height = screen_size()
    for action in actions:  # validate everything before performing anything
        if not isinstance(action, dict):
            raise ValueError("Unsupported input action")
        if action.get("type") == "click":
            x, y = action.get("x"), action.get("y")
            if not all(isinstance(v, int) and not isinstance(v, bool) for v in (x, y)) or not (0 <= x < width and 0 <= y < height):
                raise ValueError("The click is outside the screen")
    done = []
    for action in actions:
        done.append(one_input(action, width, height))
        time.sleep(0.1)
    return {"ok": True, "data": {"performed": done, "count": len(done), "screen": {"width": width, "height": height}}}


def execute(root, job, allowed=(), desktop=(), editors=(), editor_env=None, bundled_apps=None, freefall=None):
    # macOS temporary folders can use /var aliases. Compare canonical paths at this boundary.
    root = root.resolve(strict=True)
    tool = job["tool"]
    args = job["arguments"]
    if tool == "list_apps":
        found = installed(allowed, bundled_apps)
        return {"ok": True, "data": {"apps": [{"id": app, "available": app in found, "actions": ["launch_app"] + (["open_file"] if OPEN_TYPES[app] else [])} for app in allowed]}}
    if tool == "get_status":
        return {"ok": True, "data": {"online": True, "platform": sys.platform, "apps": sorted(installed(allowed, bundled_apps)), "desktop": sorted(desktop), "freefall": sorted((freefall or {}).get("apps", ()))}}
    if tool == "list_editors":
        return {"ok": True, "data": {"editors": [editor_status(app, root, editor_env) for app in EDITORS if app in editors]}}
    if tool == "call_editor":
        return call_editor(root, args, editors, editor_env)
    if tool == "freefall_status":
        if not (freefall or {}).get("apps"):
            raise ValueError("This computer has not allowed Freefall control")
        name = args.get("tool", "tasks")
        if name not in FREEFALL_READ_TOOLS:
            raise ValueError("That Freefall tool is not a status read")
        return read_freefall(root, name, freefall_arguments(name, args.get("arguments", {})), editor_env)
    if tool == "call_freefall":
        if not (freefall or {}).get("apps"):
            raise ValueError("This computer has not allowed Freefall control")
        return call_freefall(root, args, freefall, editor_env, run=job.get("run_id"))
    if tool in {"capture_screen", "send_input"}:
        needed = "screen" if tool == "capture_screen" else "input"
        if args.get("approved") is not True or needed not in desktop:
            raise ValueError("This computer has not allowed " + needed + " control or the action is not approved")
        return capture_screen(root, args) if tool == "capture_screen" else send_input(args)
    if tool in {"launch_app", "open_file"}:
        app = args.get("application")
        executable = installed(allowed, bundled_apps).get(app)
        if not executable or args.get("approved") is not True:
            raise ValueError("The installed application is unavailable or not approved")
        command = [executable]
        if tool == "open_file":
            target = approved_file(root, args["file"])
            if target.suffix.lower() not in OPEN_TYPES[app]:
                raise ValueError("Unsupported file type for this application")
            command.append(str(target))
        env = {key: val for key, val in os.environ.items() if key in {
            "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "DISPLAY", "WAYLAND_DISPLAY",
            "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA",
        }}
        process = subprocess.Popen(runnable(command), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        try:
            exit_code = process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return {"ok": True, "data": {"application": app, "pid": process.pid, "process_running": True, "file": args.get("file")}}
        return {"ok": exit_code == 0, "data": {"application": app, "exit_code": exit_code, "file": args.get("file")}}
    if tool == "list_files":
        entries = list(islice(root.iterdir(), 1001))
        files = sorted(p.name for p in entries if p.is_file() and not p.is_symlink() and not p.name.startswith(".") and p.suffix.lower() in {".txt", ".csv", ".xlsx", ".fodt", ".ods", ".odt", ".docx", ".png", ".jpg"})
        return {"ok": True, "data": {"files": files[:100], "truncated": len(files) > 100 or len(entries) > 1000}}
    if tool in {"read_file", "write_file"}:
        target = approved_file(root, args["file"], exists=tool == "read_file")
        if target.suffix.lower() not in (WRITE_TYPES if tool == "write_file" else {".txt", ".csv"}):
            raise ValueError("Use a supported text file")
        if tool == "read_file":
            with target.open("rb") as stream:
                text = stream.read(20001)
            if len(text) > 20000:
                raise ValueError("The file exceeded the read limit")
            return {"ok": True, "data": {"file": args["file"], "text": text.decode("utf-8")}}
        if args.get("approved") is not True:
            raise ValueError("File creation requires approval")
        text = args["text"].encode("utf-8")
        if len(text) > 20000:
            raise ValueError("The file exceeded the write limit")
        if target.suffix.lower() == ".fodt":
            text = writer_document(args["text"])
        with target.open("xb") as stream:
            stream.write(text)
        return {"ok": True, "data": {"file": args["file"], "verified": target.read_bytes() == text}}
    if tool not in {"inspect_workbook", "edit_workbook"}:
        raise ValueError("Unsupported spreadsheet tool")
    file = args["file"]
    if not isinstance(file, str) or any(part in {"", ".", ".."} for part in file.split("/")) or any(c in file for c in "\\:\x00"):
        raise ValueError("Use a relative workbook path")
    target = (root / file).resolve(strict=True)
    if root not in target.parents or target.suffix.lower() != ".xlsx" or not target.is_file():
        raise ValueError("Workbook is outside the approved folder or unsupported")
    if tool == "inspect_workbook":
        addresses = args.get("range", "A1:J20").replace("$", "").upper().split(":")
        def coordinate(address):
            match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", address)
            if not match:
                raise ValueError("Invalid workbook range")
            col = 0
            for char in match[1]:
                col = col * 26 + ord(char) - ord("A") + 1
            return col, int(match[2])
        first, last = coordinate(addresses[0]), coordinate(addresses[-1])
        if len(addresses) > 2 or first[0] > last[0] or first[1] > last[1] or (last[0] - first[0] + 1) * (last[1] - first[1] + 1) > 250:
            raise ValueError("Workbook range exceeds 250 cells")
    if tool == "edit_workbook" and args.get("approved") is not True:
        raise ValueError("The spreadsheet edit requires approval")
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "APPDATA") if key in os.environ}   # APPDATA: where Windows keeps per-user Python packages (openpyxl)
    env["BADGR_OFFICE_WORKSPACE"] = str(root)
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}},
    ]
    reply = subprocess.run(
        [sys.executable, str(Path(os.environ["JARVOSS_SUITE_DIR"] if os.environ.get("JARVOSS_SUITE_DIR") else Path(__file__).resolve().parents[1] / "office-suite") / "mcp" / "xlsx_mcp_server.py")],   # Jarvoss Desktop stages the suite beside the runner and says where
        input="".join(json.dumps(item) + "\n" for item in requests),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env, timeout=30, check=True,
    )
    result = next(item for item in map(json.loads, reply.stdout.splitlines()) if item.get("id") == 2)["result"]
    if result.get("isError"):
        # One failure is worth naming: the file changed after the person reviewed it. Everything else stays generic.
        text = " ".join(item.get("text", "") for item in result.get("content", []) if isinstance(item, dict))
        stale = "changed since it was reviewed" in text
        return {"ok": False, "error": "The workbook changed since it was reviewed, so it was not edited" if stale else "The spreadsheet tool could not complete the operation"}
    return {"ok": True, "data": json.loads(result["content"][0]["text"])}


_verified = {"at": 0.0, "ids": []}


def verified_editors(allowed, root):
    """Editors that answered a real MCP handshake, re-checked at most every five minutes (each check starts the editor)."""
    if allowed and time.monotonic() - _verified["at"] > 300:
        _verified["ids"] = sorted(app for app in allowed if editor_status(app, root)["handshake"])
        _verified["at"] = time.monotonic()
    return _verified["ids"]


def main():
    parser = argparse.ArgumentParser(description="Pair Jarvoss Computer with an approved workbook folder")
    parser.add_argument("cloud", help="HTTPS origin of Jarvoss Cloud")
    parser.add_argument("folder", type=Path, help="Folder Jarvoss may use")
    parser.add_argument("--allow-app", action="append", choices=sorted(set(APPLICATIONS) | set(EDITORS)), default=[], help="Let approved tasks launch or open files in this application: a system app (configured above) or a bundled craft app's GUI build (configured by JARVOSS_BUNDLED_APPS)")
    parser.add_argument("--allow-editor", action="append", choices=EDITORS, default=[], help="Let approved tasks use this native editor's MCP tools (configured with <ID>_MCP_COMMAND)")
    parser.add_argument("--allow-screen", action="store_true", help="Let approved tasks save screen captures into the folder")
    parser.add_argument("--allow-input", action="store_true", help="Let approved tasks send bounded mouse and keyboard input")
    parser.add_argument("--allow-freefall-app", action="append", default=[], metavar="APP", help="Let approved tasks control this application through Freefall (FREEFALL_MCP_COMMAND names its `mcp` program); control is always time-limited")
    parser.add_argument("--allow-freefall-drive", action="store_true", help="Also allow Freefall's drive mode, which uses the user's own pointer (Freefall's app must grant its own consent)")
    parser.add_argument("--allow-stream-app", action="append", default=[], metavar="APP", help="Let a person in Jarvoss show this one application's own window on their Immersive displays, for a limited time (Linux/X11 today)")
    parser.add_argument("--credential-file", type=Path, help="Read the pairing credential from a private file")
    parser.add_argument("--speech", action="store_true", help="Also serve local speech (speech.py) on 127.0.0.1:8765; models load only when used")
    parser.add_argument("--speech-origin", action="append", default=[], help="A Jarvoss page allowed to use local speech (the cloud origin is always allowed)")
    settings = parser.parse_args()
    origin = urlsplit(settings.cloud)
    if origin.scheme != "https" or not origin.hostname or origin.username or origin.password or origin.query or origin.fragment or origin.path not in {"", "/"}:
        parser.error("Use the HTTPS origin of Jarvoss Cloud")
    root = settings.folder.resolve(strict=True)
    if not root.is_dir() or root == root.parent:
        parser.error("Choose an approved workbook folder")
    try:
        if settings.credential_file:
            with settings.credential_file.open(encoding="utf-8") as stream:
                credential = os.fstat(stream.fileno())
                if not stat.S_ISREG(credential.st_mode) or (os.name == "posix" and credential.st_mode & 0o077):
                    parser.error("The credential file must be private (owner access only)")
                token = stream.read(128).strip()
        else:
            token = getpass.getpass("Pairing credential: ").strip()
    except (OSError, UnicodeError):
        parser.error("Could not read the pairing credential file")
    if not re.fullmatch(r"[a-f0-9-]{36}\.[a-f0-9]{64}", token):
        parser.error("Invalid pairing credential")
    desktop = {name for name, on in (("screen", settings.allow_screen), ("input", settings.allow_input)) if on}
    endpoint = settings.cloud.rstrip("/") + "/api/connections/computer"
    opener = build_opener(NoRedirect())

    def request(body):
        data = json.dumps(body, allow_nan=False).encode()
        req = Request(endpoint, data, {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with opener.open(req, timeout=15) as response:
            return json.loads(response.read(64000))

    if settings.speech:
        import threading
        import speech as local_speech   # lives next to this file; loads no model until a request needs one
        server = local_speech.serve(allowed=[settings.cloud, *settings.speech_origin])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"Local speech is on http://127.0.0.1:{local_speech.DEFAULT_PORT}.", flush=True)
    # Jarvoss Desktop stages its own bundled craft-app GUI builds and reports where each one landed on this computer, the same way it already reports <ID>_MCP_COMMAND for the CLI/MCP adapters.
    # A damaged or foreign value is simply ignored, never trusted: a bundled app is still gated by --allow-app like any other.
    bundled_apps = {}
    try:
        parsed = json.loads(os.environ.get("JARVOSS_BUNDLED_APPS", "").strip() or "{}")
        if isinstance(parsed, dict):
            bundled_apps = {k: v for k, v in parsed.items() if k in EDITORS and isinstance(v, str)}
    except json.JSONDecodeError:
        pass
    freefall = {"apps": frozenset(a for a in settings.allow_freefall_app if re.fullmatch(r"[A-Za-z0-9._ -]{1,60}", a)), "drive": settings.allow_freefall_drive}
    stream_apps = frozenset(a for a in settings.allow_stream_app if re.fullmatch(r"[A-Za-z0-9._ -]{1,60}", a))
    if stream_apps:
        if not sys.platform.startswith("linux"):
            parser.error("Window streaming is not supported on this platform yet")
        threading.Thread(target=stream_windows, args=(request, stream_apps), daemon=True).start()
    editor_env_for_poll = None
    if freefall["apps"]:
        threading.Thread(target=freefall_watchdog, args=(root, editor_env_for_poll), daemon=True).start()
    pending = None
    deferred = None
    if freefall["apps"]:
        _freefall_try_stop(root, editor_env_for_poll)   # a task left by an earlier run of this program is nobody's to supervise: stop it before taking new work
    print("Jarvoss Computer is polling for approved operations.", flush=True)
    while True:
        try:
            if pending:
                request(pending)
                pending = None
            active = freefall_active_runs()
            reply = request({"action": "poll", "apps": sorted(installed(settings.allow_app, bundled_apps)), "editors": verified_editors(settings.allow_editor, root), "freefall_runs": active})
            if reply.get("freefall_stop") is True:   # the whole control session was revoked in Jarvoss
                freefall_stop_all(root, editor_env_for_poll, "revoked")
            elif isinstance(reply.get("freefall_stop"), list):   # these runs were cancelled
                freefall_stop_all(root, editor_env_for_poll, "cancelled", runs={r for r in reply["freefall_stop"] if isinstance(r, str)})
            job = reply.get("job")
            if deferred:   # a started Freefall task holds its workflow step open until the task reaches a terminal, verified outcome
                final = freefall_final_receipt(deferred["task"], deferred["started"])
                if final:
                    pending = {"action": "result", "run_id": deferred["run_id"], "step_id": deferred["step_id"], "result": final}
                    deferred = None
                    continue
            if job:
                try:
                    result = execute(root, job, settings.allow_app, desktop, settings.allow_editor, bundled_apps=bundled_apps, freefall=freefall)
                    if len(json.dumps(result, allow_nan=False).encode()) > 54000:
                        result = {"ok": False, "error": "The spreadsheet receipt exceeded the size limit"}
                except (ValueError, OSError, KeyError, StopIteration, AttributeError, subprocess.SubprocessError):
                    result = {"ok": False, "error": "The workbook or operation was unavailable or forbidden"}
                if job.get("tool") == "call_freefall" and result.get("ok") and result.get("data", {}).get("tool") == "run_task" and result["data"].get("watched"):
                    deferred = {"run_id": job["run_id"], "step_id": job["step_id"], "task": result["data"]["task_id"], "started": result["data"]}
                    continue
                pending = {"action": "result", "run_id": job["run_id"], "step_id": job["step_id"], "result": result}
                continue
        except HTTPError as error:
            if error.code in {401, 403}:
                freefall_drain(root, editor_env_for_poll, "pairing_revoked")   # a revoked pairing never leaves a task running: exit only once Freefall has confirmed every stop
                print("Pairing rejected. Pair this computer again in Connections.", file=sys.stderr)
                raise SystemExit(77) from None
            if 300 <= error.code < 500:
                raise SystemExit(f"Jarvoss Cloud rejected the computer request (HTTP {error.code}).") from None
        except (URLError, TimeoutError, json.JSONDecodeError):
            pass
        time.sleep(1 if freefall_active_runs() else 5)   # while a task runs, a cancel or a revoke is heard within a second


if __name__ == "__main__":
    main()
