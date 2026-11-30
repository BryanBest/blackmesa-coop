#!/usr/bin/env python3
"""Black Mesa Co-op container manager and web UI.

Runs /opt/scripts/start.sh (install/update + srcds) as a child process on a
pseudo-terminal, and serves a small web UI next to it:

  * the server console (live output, send commands)
  * status, players and map from a Source A2S query
  * start / stop / restart the server without restarting the container
  * editing server.cfg, mapcycle.txt, admins and the SourceCoop config
  * autosave controls

The container's own stdin/stdout are still connected to the console, so
`docker attach` and `docker logs` work as before.

Only the Python standard library is used.
"""

import base64
import hmac
import json
import os
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:  # Unix only; falls back to plain pipes elsewhere (local testing).
    import fcntl
    import pty
    import termios
except ImportError:  # pragma: no cover
    pty = None

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------


def env(name, default=""):
    return os.environ.get(name, default)


def env_true(name, default="false"):
    return env(name, default).strip().lower() in ("1", "true", "yes", "on")


DATA_DIR = env("DATA_DIR", "/serverdata")
SERVER_DIR = os.path.join(DATA_DIR, "server")
GAME_DIR = os.path.join(SERVER_DIR, "bms")
VERSIONS_DIR = os.path.join(DATA_DIR, ".versions")
SAVE_DIR = os.path.join(GAME_DIR, "addons/sourcemod/data/srccoop/savedata")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

START_CMD = env("WEBUI_START_CMD", "/opt/scripts/start.sh")
WEBUI_PORT = int(env("WEBUI_PORT", "27080") or 27080)
WEBUI_PASSWORD = env("WEBUI_PASSWORD")
GAME_PORT = int(env("PORT", "27015") or 27015)
LOG_LINES = 3000

# Files the web UI may read and write: id -> (path relative to DATA_DIR, label, editable)
FILES = {
    "server.cfg": ("server/bms/cfg/server.cfg", "Server config", True),
    "mapcycle.txt": ("server/bms/cfg/mapcycle.txt", "Map cycle", True),
    "admins_simple.ini": ("server/bms/addons/sourcemod/configs/admins_simple.ini", "SourceMod admins", True),
    "srccoop.cfg": ("server/bms/cfg/sourcemod/srccoop.cfg", "SourceCoop settings", True),
    "autoexec.cfg": ("server/bms/cfg/autoexec.cfg", "Autoexec", True),
    "docker.cfg": ("server/bms/cfg/docker.cfg", "docker.cfg (generated, read-only)", False),
}
MAX_FILE_BYTES = 512 * 1024

# Container variables shown on the dashboard (passwords are masked).
SHOWN_SETTINGS = [
    "SERVER_NAME", "SERVER_PASSWORD", "RCON_PASSWORD", "MAXPLAYERS", "START_MAP", "PORT",
    "UPDATE_ON_START", "VALIDATE", "SOURCECOOP_VERSION", "SOURCEMOD_URL", "METAMOD_BRANCH",
    "INSTALL_ACCELERATOR", "DELETE_TEXTURE_VPKS", "AUTOSAVE", "RESUME_PROGRESS",
    "AUTOSAVE_INTERVAL", "READYUP", "READYUP_TIMEOUT", "READYUP_IDLE_RELOAD", "EXTRA_ARGS",
]
SECRET_SETTINGS = {"SERVER_PASSWORD", "RCON_PASSWORD"}

MAP_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][A-Za-z0-9]|[\x00-\x08\x0b-\x1f\x7f]")


def say(msg):
    """Manager messages go to the container log and the web console."""
    LOG.add("[webui] " + msg)
    _write_stdout(("[webui] " + msg + "\r\n").encode())


_stdout_lock = threading.Lock()


def _write_stdout(data):
    with _stdout_lock:
        try:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        except (OSError, ValueError):
            pass


# --------------------------------------------------------------------------
# Console log ring buffer
# --------------------------------------------------------------------------


class ConsoleLog:
    def __init__(self, size):
        self.lines = deque(maxlen=size)
        self.seq = 0
        self.cond = threading.Condition()
        self._partial = ""

    def add(self, line):
        with self.cond:
            self.seq += 1
            self.lines.append((self.seq, time.time(), line))
            self.cond.notify_all()

    def feed(self, text):
        """Add raw console output, splitting it into clean lines."""
        text = self._partial + text.replace("\r\n", "\n")
        parts = text.split("\n")
        self._partial = parts.pop()
        # A carriage return alone redraws the line (progress bars): keep the last part.
        for part in parts:
            self.add(ANSI_RE.sub("", part.split("\r")[-1]).rstrip())
        if len(self._partial) > 4096:
            self.add(ANSI_RE.sub("", self._partial))
            self._partial = ""

    def since(self, after, wait=0.0):
        with self.cond:
            if self.seq <= after and wait > 0:
                self.cond.wait(timeout=wait)
            first = self.lines[0][0] if self.lines else self.seq + 1
            out = [{"id": s, "t": t, "text": l} for s, t, l in self.lines if s > after]
            return {"seq": self.seq, "first": first, "lines": out}


LOG = ConsoleLog(LOG_LINES)

# --------------------------------------------------------------------------
# Server process supervisor
# --------------------------------------------------------------------------


class Server:
    """Runs start.sh in a pty and restarts it when it exits unexpectedly."""

    def __init__(self):
        self.lock = threading.RLock()
        self.proc = None
        self.master_fd = None   # pty master (or the stdin pipe on non-Unix)
        self.state = "stopped"  # stopped | starting | running | stopping | crashed
        self.started_at = None
        self.want_running = True
        self.quick_next = False
        self.recent_crashes = []
        self.last_exit = None
        self.srcds_seen = False
        self.shutdown = False

    # -- process start ---------------------------------------------------
    def _spawn(self, quick):
        child_env = dict(os.environ)
        if quick:
            child_env["QUICK_START"] = "true"
        cmd = shlex.split(START_CMD)

        if pty is not None:
            master, slave = pty.openpty()
            # Wide terminal so console lines do not wrap.
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 220, 0, 0))

            def make_ctty():
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)

            proc = subprocess.Popen(
                cmd, stdin=slave, stdout=slave, stderr=slave, env=child_env,
                start_new_session=True, preexec_fn=make_ctty, close_fds=True,
            )
            os.close(slave)
            self.master_fd = master
            reader = lambda: os.read(master, 65536)
        else:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=child_env, bufsize=0,
            )
            self.master_fd = proc.stdin
            reader = lambda: proc.stdout.read(65536)  # unbuffered: returns what is available

        self.proc = proc
        self.started_at = time.time()
        self.srcds_seen = False
        self.state = "starting"
        threading.Thread(target=self._pump, args=(proc, reader), daemon=True).start()

    def _pump(self, proc, reader):
        while True:
            try:
                data = reader()
            except OSError:
                data = b""
            if not data:
                break
            _write_stdout(data)
            text = data.decode("utf-8", "replace")
            LOG.feed(text)
            if not self.srcds_seen and ("Starting srcds" in text or "VAC secure mode" in text):
                self.srcds_seen = True
            if self.state == "starting" and "VAC secure mode" in text:
                self.state = "running"
        proc.wait()
        with self.lock:
            if self.master_fd is not None and pty is not None:
                try:
                    os.close(self.master_fd)
                except OSError:
                    pass
            self.master_fd = None
            self.last_exit = {"code": proc.returncode, "at": time.time(),
                              "ran": round(time.time() - (self.started_at or time.time()))}
            self.proc = None
            self.started_at = None
            if self.shutdown:
                self.state = "stopped"
                return
            if not self.want_running:
                self.state = "stopped"
                say("Server stopped.")
                return
            # Unexpected exit: restart with a back-off, give up after repeated quick failures.
            now = time.time()
            if self.last_exit["ran"] < 120:
                self.recent_crashes.append(now)
            self.recent_crashes = [t for t in self.recent_crashes if now - t < 900]
            if len(self.recent_crashes) >= 3:
                self.state = "crashed"
                self.want_running = False
                say("The server exited %d times in a row shortly after starting (exit code %s). "
                    "Not restarting automatically - check the console, then press Start."
                    % (len(self.recent_crashes), proc.returncode))
                return
            delay = 5 * len(self.recent_crashes) or 5
            self.state = "crashed"
            say("Server exited (code %s). Restarting in %ds..." % (proc.returncode, delay))
        threading.Thread(target=self._delayed_start, args=(delay,), daemon=True).start()

    def _delayed_start(self, delay):
        time.sleep(delay)
        with self.lock:
            if self.want_running and self.proc is None and not self.shutdown:
                self._spawn(quick=False)

    # -- public controls -------------------------------------------------
    def start(self, quick=False):
        with self.lock:
            if self.proc is not None:
                return False
            self.want_running = True
            self.recent_crashes = []
            say("Starting server%s..." % (" (skipping update checks)" if quick else ""))
            self._spawn(quick)
            return True

    def stop(self, wait=True, timeout=25, term_timeout=8):
        with self.lock:
            proc = self.proc
            self.want_running = False
            if proc is None:
                self.state = "stopped"
                return False
            self.state = "stopping"
        say("Stopping server...")
        if self.srcds_seen:
            if env_true("AUTOSAVE", "true"):
                self.send("sc_autosave_now")
                time.sleep(1.0)
            self.send("quit")
        else:
            self._signal(proc, signal.SIGTERM)
        if wait:
            deadline = time.time() + timeout
            while proc.poll() is None and time.time() < deadline:
                time.sleep(0.2)
            if proc.poll() is None:
                self._signal(proc, signal.SIGTERM)
                deadline = time.time() + term_timeout
                while proc.poll() is None and time.time() < deadline:
                    time.sleep(0.2)
            if proc.poll() is None:
                self._signal(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
                proc.wait()
            # Let the pump thread record the exit.
            for _ in range(50):
                if self.proc is None:
                    break
                time.sleep(0.1)
        return True

    def restart(self, quick=False):
        def run():
            self.stop(wait=True)
            self.start(quick=quick)
        threading.Thread(target=run, daemon=True).start()

    @staticmethod
    def _signal(proc, sig):
        try:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, sig)
            else:
                proc.send_signal(sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def send(self, command):
        """Type a line into the server console."""
        command = command.replace("\r", " ").replace("\n", " ").strip()
        if not command:
            return False
        with self.lock:
            fd = self.master_fd
            if fd is None:
                return False
            try:
                if pty is not None:
                    os.write(fd, (command + "\r").encode())
                else:
                    fd.write((command + "\n").encode())
                    fd.flush()
            except OSError:
                return False
        return True

    def write_raw(self, data):
        with self.lock:
            fd = self.master_fd
            if fd is None:
                return
            try:
                if pty is not None:
                    os.write(fd, data)
                else:
                    fd.write(data.replace(b"\r", b"\n"))
                    fd.flush()
            except OSError:
                pass

    def info(self):
        with self.lock:
            return {
                "state": self.state,
                "pid": self.proc.pid if self.proc else None,
                "started_at": self.started_at,
                "game_running": bool(self.proc) and self.srcds_seen,
                "last_exit": self.last_exit,
            }


SERVER = Server()


def forward_stdin():
    """Pass the container's own console (docker attach) through to the server."""
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, ValueError, OSError):
        return
    if pty is not None and os.isatty(fd):
        # Let the server's pty do echo and line editing (and Ctrl+C), not ours.
        try:
            attrs = termios.tcgetattr(fd)
            attrs[0] &= ~(termios.ICRNL | termios.IXON)
            attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG | termios.IEXTEN)
            attrs[6][termios.VMIN] = 1
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except termios.error:
            pass
    while True:
        try:
            data = os.read(fd, 4096)
        except OSError:
            return
        if not data:
            return  # no stdin attached
        SERVER.write_raw(data)


# --------------------------------------------------------------------------
# Source A2S query (status, map, players)
# --------------------------------------------------------------------------


QUERY = {"host": None, "error": None}


def _query_hosts():
    """Addresses to try: the last one that answered, loopback, then the container's own IPs."""
    hosts = [QUERY["host"], "127.0.0.1"]
    try:
        hosts += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    seen, out = set(), []
    for h in hosts:
        if h and h not in seen:
            seen.add(h)
            out.append(h)
    return out


def _a2s_host(host, request, timeout):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    want = b"I" if request[4:5] == b"T" else b"D"
    try:
        sock.sendto(request, (host, GAME_PORT))
        for _ in range(4):
            data, _ = sock.recvfrom(65535)
            if data[:4] == b"\xfe\xff\xff\xff":
                raise ValueError("split-packet reply (not supported)")
            if data[:4] != b"\xff\xff\xff\xff":
                raise ValueError("invalid reply header %r" % data[:5])
            kind = data[4:5]
            if kind == b"A":  # challenge: repeat the request with it
                challenge = data[5:9]
                request = request + challenge if want == b"I" else request[:5] + challenge
                sock.sendto(request, (host, GAME_PORT))
                continue
            if kind == want:
                return data[4:]
            raise ValueError("unexpected reply type %r" % kind)
        raise ValueError("too many challenges")
    finally:
        sock.close()


def _a2s(request, timeout=1.5):
    errors = []
    for host in _query_hosts():
        try:
            data = _a2s_host(host, request, timeout)
            QUERY["host"] = host
            return data
        except socket.timeout:
            errors.append("%s: no reply" % host)
        except (OSError, ValueError) as e:
            errors.append("%s: %s" % (host, e))
        timeout = 0.7  # keep the fallbacks quick
    raise ValueError("; ".join(errors))


def _cstr(data, pos):
    end = data.index(b"\x00", pos)
    return data[pos:end].decode("utf-8", "replace"), end + 1


def parse_info(data):
    if data[:1] != b"I":
        raise ValueError("not an A2S_INFO reply")
    pos = 2
    name, pos = _cstr(data, pos)
    mapname, pos = _cstr(data, pos)
    folder, pos = _cstr(data, pos)
    game, pos = _cstr(data, pos)
    pos += 2  # app id
    players, maxplayers, bots = data[pos], data[pos + 1], data[pos + 2]
    pos += 3
    pos += 2  # server type, environment
    visibility, vac = data[pos], data[pos + 1]
    pos += 2
    version, pos = _cstr(data, pos)
    return {"name": name, "map": mapname, "folder": folder, "game": game,
            "players": players, "max_players": maxplayers, "bots": bots,
            "password": bool(visibility), "vac": bool(vac), "version": version}


def parse_players(data):
    if data[:1] != b"D":
        raise ValueError("not an A2S_PLAYER reply")
    count = data[1]
    pos = 2
    out = []
    for _ in range(count):
        pos += 1  # index
        name, pos = _cstr(data, pos)
        score, duration = struct.unpack_from("<lf", data, pos)
        pos += 8
        if name:
            out.append({"name": name, "score": score, "time": round(duration)})
    return out


def query_server():
    try:
        info = parse_info(_a2s(b"\xff\xff\xff\xffTSource Engine Query\x00"))
        QUERY["error"] = None
    except (OSError, ValueError, IndexError, struct.error) as e:
        QUERY["error"] = str(e) or e.__class__.__name__
        return None, []
    players = []
    try:
        players = parse_players(_a2s(b"\xff\xff\xff\xffU\xff\xff\xff\xff"))
    except (OSError, ValueError, IndexError, struct.error):
        pass
    return info, players


# --------------------------------------------------------------------------
# Data helpers
# --------------------------------------------------------------------------


def read_text(path, limit=MAX_FILE_BYTES):
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", "replace")
    except OSError:
        return None


def versions():
    out = {}
    for name in ("metamod", "sourcemod", "sourcecoop", "accelerator"):
        v = read_text(os.path.join(VERSIONS_DIR, name))
        out[name] = v.strip() if v else None
    return out


def autosave_info():
    saved = read_text(os.path.join(SAVE_DIR, "autosave_map.txt"))
    players_dir = os.path.join(SAVE_DIR, "players")
    try:
        names = [n for n in os.listdir(players_dir) if n.endswith(".txt")]
    except OSError:
        names = []
    updated = None
    for p in [os.path.join(SAVE_DIR, "autosave_map.txt"), os.path.join(SAVE_DIR, "autosave.txt")]:
        try:
            updated = max(updated or 0, os.path.getmtime(p))
        except OSError:
            pass
    return {
        "enabled": env_true("AUTOSAVE", "true"),
        "resume": env_true("RESUME_PROGRESS", "true"),
        "map": saved.strip().splitlines()[0] if saved and saved.strip() else None,
        "players_saved": len(names),
        "updated": updated,
    }


def reset_autosave_files():
    for name in ("autosave_map.txt", "autosave.txt"):
        try:
            os.remove(os.path.join(SAVE_DIR, name))
        except OSError:
            pass
    players_dir = os.path.join(SAVE_DIR, "players")
    try:
        for n in os.listdir(players_dir):
            p = os.path.join(players_dir, n)
            if os.path.isfile(p):
                os.remove(p)
    except OSError:
        pass


def list_maps():
    cycle = []
    text = read_text(os.path.join(GAME_DIR, "cfg/mapcycle.txt"))
    if text:
        for line in text.splitlines():
            line = line.split("//")[0].strip()
            if MAP_RE.match(line):
                cycle.append(line)
    found = set()
    dirs = [os.path.join(GAME_DIR, "maps")]
    custom = os.path.join(GAME_DIR, "custom")
    try:
        for n in os.listdir(custom):
            dirs.append(os.path.join(custom, n, "maps"))
    except OSError:
        pass
    for d in dirs:
        try:
            for n in os.listdir(d):
                if n.endswith(".bsp") and MAP_RE.match(n[:-4]):
                    found.add(n[:-4])
        except OSError:
            pass
    return {"cycle": cycle, "installed": sorted(found)}


def disk_info():
    try:
        u = shutil.disk_usage(DATA_DIR)
        return {"total": u.total, "used": u.used, "free": u.free}
    except OSError:
        return None


def settings():
    out = []
    for k in SHOWN_SETTINGS:
        v = env(k)
        if k in SECRET_SETTINGS:
            v = "(set)" if v else "(empty)"
        out.append({"name": k, "value": v})
    return out


def status():
    srv = SERVER.info()
    info, players = query_server() if srv["pid"] else (None, [])
    if srv["state"] == "starting" and info:
        SERVER.state = srv["state"] = "running"
    return {
        "server": srv,
        "query": info,
        "query_error": QUERY["error"] if srv["pid"] else None,
        "query_host": QUERY["host"],
        "players": players,
        "versions": versions(),
        "autosave": autosave_info(),
        "disk": disk_info(),
        "installed": os.path.exists(os.path.join(SERVER_DIR, "srcds_run")),
        "game_port": GAME_PORT,
        "auth": bool(WEBUI_PASSWORD),
        "now": time.time(),
    }


def clean_arg(text, maxlen=128):
    """Make text safe to put inside a quoted console argument."""
    text = re.sub(r'[\r\n";]', "", str(text))
    return text[:maxlen].strip()


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require_running():
    if SERVER.master_fd is None or not SERVER.info()["game_running"]:
        raise ApiError(HTTPStatus.CONFLICT, "The game server is not running.")


def api_post(path, body):
    if path == "/api/command":
        require_running()
        cmd = str(body.get("command", ""))[:512]
        if not SERVER.send(cmd):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Empty command.")
        return {"ok": True}

    if path == "/api/server/start":
        if not SERVER.start(quick=bool(body.get("quick"))):
            raise ApiError(HTTPStatus.CONFLICT, "The server is already running.")
        return {"ok": True}
    if path == "/api/server/stop":
        threading.Thread(target=SERVER.stop, daemon=True).start()
        return {"ok": True}
    if path == "/api/server/restart":
        SERVER.restart(quick=bool(body.get("quick")))
        return {"ok": True}

    if path == "/api/map":
        require_running()
        m = str(body.get("map", ""))
        if not MAP_RE.match(m):
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid map name.")
        SERVER.send("changelevel " + m)
        return {"ok": True}
    if path == "/api/say":
        require_running()
        msg = clean_arg(body.get("message", ""), 200)
        if not msg:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Empty message.")
        SERVER.send('say "%s"' % msg)
        return {"ok": True}
    if path == "/api/kick":
        require_running()
        name = clean_arg(body.get("name", ""))
        reason = clean_arg(body.get("reason", "") or "Kicked by admin")
        if not name:
            raise ApiError(HTTPStatus.BAD_REQUEST, "No player name.")
        SERVER.send('sm_kick "%s" "%s"' % (name, reason))
        return {"ok": True}

    if path == "/api/autosave/save":
        require_running()
        SERVER.send("sc_autosave_now")
        return {"ok": True}
    if path == "/api/autosave/reset":
        if SERVER.info()["game_running"]:
            SERVER.send("sc_autosave_reset")
        else:
            reset_autosave_files()
            say("Autosave data deleted.")
        return {"ok": True}

    if path == "/api/file":
        fid = str(body.get("id", ""))
        if fid not in FILES or not FILES[fid][2]:
            raise ApiError(HTTPStatus.BAD_REQUEST, "This file cannot be edited.")
        content = str(body.get("content", ""))
        data = content.replace("\r\n", "\n").encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "File is too large.")
        path_ = os.path.join(DATA_DIR, FILES[fid][0])
        if not os.path.isdir(os.path.dirname(path_)):
            raise ApiError(HTTPStatus.CONFLICT, "The folder for this file does not exist yet. Start the server once first.")
        tmp = path_ + ".webui.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path_)
        say("Saved %s." % FILES[fid][0])
        return {"ok": True}

    raise ApiError(HTTPStatus.NOT_FOUND, "Unknown endpoint.")


def api_get(path, query):
    if path == "/api/status":
        return status()
    if path == "/api/logs":
        after = int(query.get("after", ["0"])[0] or 0)
        wait = min(float(query.get("wait", ["0"])[0] or 0), 25.0)
        return LOG.since(after, wait)
    if path == "/api/maps":
        return list_maps()
    if path == "/api/settings":
        return {"settings": settings()}
    if path == "/api/files":
        out = []
        for fid, (rel, label, editable) in FILES.items():
            p = os.path.join(DATA_DIR, rel)
            out.append({"id": fid, "path": rel, "label": label, "editable": editable,
                        "exists": os.path.isfile(p)})
        return {"files": out}
    if path == "/api/file":
        fid = query.get("id", [""])[0]
        if fid not in FILES:
            raise ApiError(HTTPStatus.NOT_FOUND, "Unknown file.")
        rel, label, editable = FILES[fid]
        text = read_text(os.path.join(DATA_DIR, rel))
        return {"id": fid, "path": rel, "editable": editable, "exists": text is not None,
                "content": text or ""}
    raise ApiError(HTTPStatus.NOT_FOUND, "Unknown endpoint.")


STATIC_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}


class Handler(BaseHTTPRequestHandler):
    server_version = "BlackMesaCoopWebUI"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the console clean
        pass

    def _authorized(self):
        if not WEBUI_PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(header[6:]).decode("utf-8", "replace").partition(":")
            except ValueError:
                return False
            return hmac.compare_digest(pw.encode(), WEBUI_PASSWORD.encode())
        return False

    def _send(self, status_, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status_)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _deny(self):
        self._send(HTTPStatus.UNAUTHORIZED, {"error": "Password required."},
                   extra={"WWW-Authenticate": 'Basic realm="Black Mesa Co-op", charset="UTF-8"'})

    def do_GET(self):
        if not self._authorized():
            return self._deny()
        url = urlparse(self.path)
        if url.path.startswith("/api/"):
            try:
                return self._send(HTTPStatus.OK, api_get(url.path, parse_qs(url.query)))
            except ApiError as e:
                return self._send(e.status, {"error": str(e)})
            except Exception as e:  # pragma: no cover
                return self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
        name = "index.html" if url.path in ("/", "/index.html") else url.path.lstrip("/")
        if "/" in name or name.startswith(".") or os.path.splitext(name)[1] not in STATIC_TYPES:
            return self._send(HTTPStatus.NOT_FOUND, "Not found", "text/plain")
        try:
            with open(os.path.join(STATIC_DIR, name), "rb") as f:
                data = f.read()
        except OSError:
            return self._send(HTTPStatus.NOT_FOUND, "Not found", "text/plain")
        self._send(HTTPStatus.OK, data, STATIC_TYPES[os.path.splitext(name)[1]])

    do_HEAD = do_GET

    def do_POST(self):
        if not self._authorized():
            return self._deny()
        # Blocks cross-site form posts: browsers cannot add this header without CORS approval.
        if self.headers.get("X-Requested-With") != "webui":
            return self._send(HTTPStatus.FORBIDDEN, {"error": "Missing request header."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_FILE_BYTES * 2:
                raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request too large.")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid JSON.")
            if not isinstance(body, dict):
                raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid JSON.")
            self._send(HTTPStatus.OK, api_post(urlparse(self.path).path, body))
        except ApiError as e:
            self._send(e.status, {"error": str(e)})
        except Exception as e:  # pragma: no cover
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def main():
    httpd = ThreadingHTTPServer(("0.0.0.0", WEBUI_PORT), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    say("Web UI listening on port %d%s." % (
        WEBUI_PORT, "" if WEBUI_PASSWORD else " (no password set - anyone on your network can use it)"))

    stop_event = threading.Event()

    def on_term(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    threading.Thread(target=forward_stdin, daemon=True).start()
    SERVER.start()

    while not stop_event.wait(1.0):
        pass
    say("Container stopping...")
    SERVER.shutdown = True
    # Docker (and Unraid) kill the container 10 s after asking it to stop.
    SERVER.stop(wait=True, timeout=5, term_timeout=3)
    httpd.shutdown()


if __name__ == "__main__":
    main()
