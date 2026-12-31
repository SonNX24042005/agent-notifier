"""Loopback relay that shows notifications from an SSH host on the SSH client.

The SSH client machine runs ``RelayServer`` on 127.0.0.1. ``anoti ssh-setup``
adds ``RemoteForward 127.0.0.1:<port> 127.0.0.1:<port>`` for a host, so an
engine running inside an SSH session on that host reaches the client's relay
through the tunnel. The popup then appears on the client and the host stays
quiet.

The module only uses the standard library so the CLI, the engine and frozen
Windows builds can import it without extra dependencies.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shlex
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import threading
import time

IS_WINDOWS = sys.platform == "win32" or os.name == "nt"

PROTOCOL_VERSION = 1
DEFAULT_PORT = 47821
MAX_REQUEST_BYTES = 64 * 1024
CONNECT_TIMEOUT = 1.5
IO_TIMEOUT = 3.0
NO_RELAY_ENV = "AI_AGENT_NOTIFIER_NO_RELAY"
SSH_SESSION_ENV = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
# The relay outlives the desktop session that started it: a logout, or a switch
# between X11 and Wayland, leaves it holding a display that no longer exists.
# Engines it starts are given the display of the session running now instead.
SESSION_DISPLAY_ENV = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY",
                       "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP")
DISPLAY_ENV = ("DISPLAY", "WAYLAND_DISPLAY")
SHOW_ENVIRONMENT_TIMEOUT = 2.0
X11_SOCKET_DIR = "/tmp/.X11-unix"
X11_TCP_PORT_BASE = 6000
DISPLAY_PROBE_TIMEOUT = 0.3
FORWARDED_ACTIONS = ("notify", "dismiss", "capture")
URGENCIES = ("low", "normal", "critical")
EVENT_TYPES = ("question", "permission", "complete", "info", "")

AUTOSTART_DESKTOP_NAME = "ai-agent-notifier-relay.desktop"
WINDOWS_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WINDOWS_RUN_VALUE = "AIAgentNotifierRelay"

SSH_BLOCK_BEGIN = "# >>> anoti ssh relay: {host} >>>"
SSH_BLOCK_END = "# <<< anoti ssh relay: {host} <<<"
_BLOCK_BEGIN_RE = re.compile(r"^# >>> anoti ssh relay: (?P<host>\S+) >>>\s*$")
_BLOCK_END_RE = re.compile(r"^# <<< anoti ssh relay: (?P<host>\S+) <<<\s*$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
_USER_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]{0,63}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")
_LABEL_RE = re.compile(r"[^A-Za-z0-9._-]+")


# ---------------------------------------------------------------------------
# Configuration files
# ---------------------------------------------------------------------------

def config_dir():
    return os.path.join(os.path.expanduser("~"), ".config", "ai-agent-notifier")


def server_config_path():
    """Port and token of the relay on the SSH client machine."""
    return os.path.join(config_dir(), "relay.json")


def client_config_path():
    """Relay endpoints an SSH host may forward to."""
    return os.path.join(config_dir(), "relay-client.json")


def _write_private_json(path, data):
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        if not IS_WINDOWS:
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _remove_file(path):
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False


def valid_port(value):
    return isinstance(value, int) and not isinstance(value, bool) and 1024 <= value <= 65535


def valid_token(value):
    return isinstance(value, str) and bool(_TOKEN_RE.match(value))


def clean_label(value, default="host"):
    """Hostnames travel in titles and session ids, so keep them short and plain."""
    text = _LABEL_RE.sub("-", str(value or "")).strip("-.")[:64]
    return text or default


def load_server_config(create=False):
    data = _read_json(server_config_path()) or {}
    port, token = data.get("port"), data.get("token")
    if valid_port(port) and valid_token(token):
        return {"port": port, "token": token}
    if not create:
        return None
    config = {
        "port": port if valid_port(port) else DEFAULT_PORT,
        "token": secrets.token_urlsafe(32),
    }
    _write_private_json(server_config_path(), config)
    return config


def save_server_config(port, token):
    if not valid_port(port) or not valid_token(token):
        raise ValueError("invalid relay port or token")
    config = {"port": port, "token": token}
    _write_private_json(server_config_path(), config)
    return config


def remove_server_config():
    return _remove_file(server_config_path())


def load_client_endpoints():
    data = _read_json(client_config_path()) or {}
    entries = data.get("endpoints")
    endpoints = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        port, token = entry.get("port"), entry.get("token")
        if valid_port(port) and valid_token(token):
            endpoints.append({
                "port": port,
                "token": token,
                "client": clean_label(entry.get("client"), default="client"),
                "label": clean_label(entry.get("label"), default=""),
            })
    return endpoints


def register_client_endpoint(port, token, client, label=""):
    """Add or replace the endpoint of one SSH client machine on this host.

    ``label`` is the name the client uses for this host (its SSH alias); it
    prefixes relayed titles instead of a possibly long system hostname.
    """
    if not valid_port(port) or not valid_token(token):
        raise ValueError("invalid relay port or token")
    client = clean_label(client, default="client")
    endpoints = [e for e in load_client_endpoints() if e["client"] != client]
    endpoints.insert(0, {"port": port, "token": token, "client": client,
                         "label": clean_label(label, default="")})
    _write_private_json(client_config_path(), {"version": PROTOCOL_VERSION, "endpoints": endpoints})
    return client


def unregister_client_endpoint(client):
    client = clean_label(client, default="client")
    endpoints = load_client_endpoints()
    keep = [e for e in endpoints if e["client"] != client]
    if len(keep) == len(endpoints):
        return 0
    if keep:
        _write_private_json(client_config_path(), {"version": PROTOCOL_VERSION, "endpoints": keep})
    else:
        _remove_file(client_config_path())
    return len(endpoints) - len(keep)


def remove_client_config():
    return _remove_file(client_config_path())


# ---------------------------------------------------------------------------
# SSH session identity
# ---------------------------------------------------------------------------

def _run_tmux(socket_path, args):
    command = ["tmux"] + (["-S", socket_path] if socket_path else []) + list(args)
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=1.0)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def read_process_environment(pid, proc_root="/proc"):
    """Environment of one of the user's processes, or None when unreadable."""
    try:
        with open(os.path.join(proc_root, str(pid), "environ"), "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    env = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def tmux_client_ssh_connection(environ, run=None, read_env=None):
    """SSH_CONNECTION of the tmux client that used this pane's session last.

    A pane keeps the environment of whoever started the tmux server, so an
    agent in a session opened at the host's desktop has no SSH variables even
    while the user types through an SSH client. The attached clients tell
    where the user is now. Returns None when this is not tmux, nobody is
    attached or tmux cannot be asked; "" when the latest client is local.
    """
    if IS_WINDOWS:
        return None
    tmux = str(environ.get("TMUX") or "")
    pane = str(environ.get("TMUX_PANE") or "").strip()
    if not tmux or not pane:
        return None
    run = run or _run_tmux
    read_env = read_env or read_process_environment
    socket_path = tmux.split(",", 1)[0]
    session = (run(socket_path, ["display-message", "-p", "-t", pane, "#{session_id}"]) or "").strip()
    if not session:
        return None
    listing = run(socket_path, ["list-clients", "-t", session, "-F", "#{client_activity} #{client_pid}"])
    clients = []
    for line in (listing or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            clients.append((int(parts[0]), int(parts[1])))
    if not clients:
        return None
    _activity, pid = max(clients)
    env = read_env(pid)
    if env is None:
        return None
    return str(env.get("SSH_CONNECTION") or "").strip()


def tmux_socket_paths(environ=None, uid=None):
    """Sockets of every tmux server this user may run on this host."""
    if IS_WINDOWS:
        return []
    env = os.environ if environ is None else environ
    uid = os.getuid() if uid is None else uid
    directory = os.path.join(str(env.get("TMUX_TMPDIR") or "/tmp"), f"tmux-{uid}")
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    paths = []
    for name in names:
        path = os.path.join(directory, name)
        try:
            if stat.S_ISSOCK(os.stat(path).st_mode):
                paths.append(path)
        except OSError:
            continue
    return paths


def latest_tmux_client_ssh_connection(run=None, read_env=None, sockets=None):
    """SSH_CONNECTION of the tmux client used most recently on this host.

    Some agents run detached from any pane: a Claude Code background session
    lives under its daemon, without TMUX or SSH variables, while the user
    watches it through a tmux client. The client typed into last, across all
    servers and sessions, tells where the user is. Returns None when no client
    is attached or tmux cannot be asked; "" when that client is local.
    """
    if IS_WINDOWS:
        return None
    run = run or _run_tmux
    read_env = read_env or read_process_environment
    socket_paths = tmux_socket_paths() if sockets is None else sockets
    clients = []
    for socket_path in socket_paths:
        listing = run(socket_path, ["list-clients", "-F", "#{client_activity} #{client_pid}"])
        for line in (listing or "").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                clients.append((int(parts[0]), int(parts[1])))
    if not clients:
        return None
    _activity, pid = max(clients)
    env = read_env(pid)
    if env is None:
        return None
    return str(env.get("SSH_CONNECTION") or "").strip()


def relay_endpoint_reachable(endpoints=None, ping_fn=None):
    """True when an SSH client's relay answers through its RemoteForward now."""
    endpoints = load_client_endpoints() if endpoints is None else endpoints
    ping_fn = ping_fn or ping
    for endpoint in endpoints:
        reply = ping_fn(endpoint["port"], endpoint["token"])
        if isinstance(reply, dict) and reply.get("ok"):
            return True
    return False


def ssh_context(environ=None, tmux_lookup=None, latest_lookup=None, relay_check=None):
    """Whether the user reaches this process over SSH, and through which connection.

    Returns {"active", "connection", "source"}. tmux wins over the process
    environment because a long-lived pane may carry a stale or missing
    SSH_CONNECTION. A process with neither, such as a Claude Code background
    session under its daemon, follows the tmux client used last on this host;
    with no tmux client at all it relays while an SSH client's relay answers.
    """
    env = os.environ if environ is None else environ
    if str(env.get(NO_RELAY_ENV) or "").strip():
        return {"active": False, "connection": "", "source": "relay-child"}
    from_tmux = (tmux_lookup or tmux_client_ssh_connection)(env)
    if from_tmux is not None:
        return {"active": bool(from_tmux), "connection": from_tmux, "source": "tmux"}
    connection = str(env.get("SSH_CONNECTION") or "").strip()
    if connection or str(env.get("SSH_CLIENT") or "").strip():
        return {"active": True, "connection": connection, "source": "env"}
    latest = (latest_lookup or latest_tmux_client_ssh_connection)()
    if latest is not None:
        return {"active": bool(latest), "connection": latest, "source": "tmux-latest"}
    if (relay_check or relay_endpoint_reachable)():
        # An empty connection lets the client's relay find the ssh process
        # through the tunnel peer of the RemoteForward that carried it.
        return {"active": True, "connection": "", "source": "relay-port"}
    return {"active": False, "connection": "", "source": "none"}


def in_ssh_session(environ=None):
    """True when the user reaches this process over SSH, unless the relay spawned it."""
    return ssh_context(environ)["active"]


def normalize_ip(value):
    text = str(value or "").strip().lower()
    if "%" in text:
        text = text.split("%", 1)[0]
    if text.startswith("::ffff:") and "." in text:
        text = text[7:]
    return text


def parse_ssh_connection(value):
    """Parse ``client_ip client_port server_ip server_port`` from SSH_CONNECTION."""
    parts = str(value or "").split()
    if len(parts) != 4:
        return None
    try:
        client_port, server_port = int(parts[1]), int(parts[3])
    except ValueError:
        return None
    if not (0 < client_port < 65536 and 0 < server_port < 65536):
        return None
    return {
        "client_ip": normalize_ip(parts[0]),
        "client_port": client_port,
        "server_ip": normalize_ip(parts[2]),
        "server_port": server_port,
    }


def _environment_value(text):
    """Undo the quoting systemd uses for the values that need it."""
    value = text.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        try:
            parts = shlex.split(value)
        except ValueError:
            return value
        if parts:
            return parts[0]
    return value


def systemd_session_environment(environ=None, run=None):
    """Display variables the desktop session imported into its systemd user manager."""
    if IS_WINDOWS:
        return {}
    runner = run or (lambda command: subprocess.run(
        command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=SHOW_ENVIRONMENT_TIMEOUT, check=False))
    try:
        result = runner(["systemctl", "--user", "show-environment"])
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    if getattr(result, "returncode", 1) != 0:
        return {}
    output = getattr(result, "stdout", "") or ""
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    found = {}
    for line in output.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in SESSION_DISPLAY_ENV:
            found[key.strip()] = _environment_value(value)
    return found


def socket_session_environment(environ=None, runtime_dir=None, x11_dir=X11_SOCKET_DIR):
    """Display sockets open on this machine, for desktops without a systemd user manager."""
    if IS_WINDOWS:
        return {}
    env = os.environ if environ is None else environ
    found = {}
    runtime = runtime_dir or env.get("XDG_RUNTIME_DIR") or ""
    current = str(env.get("WAYLAND_DISPLAY") or "")
    if runtime and os.path.isdir(runtime):
        if current and os.path.exists(os.path.join(runtime, current)):
            found["WAYLAND_DISPLAY"] = current
        else:
            sockets = sorted(name for name in os.listdir(runtime)
                             if name.startswith("wayland-") and not name.endswith(".lock"))
            if sockets:
                found["WAYLAND_DISPLAY"] = sockets[0]
    display = str(env.get("DISPLAY") or "")
    number = display[1:].split(".")[0] if display.startswith(":") else ""
    if number.isdigit() and os.path.exists(os.path.join(x11_dir, "X" + number)):
        found["DISPLAY"] = display
    elif os.path.isdir(x11_dir):
        numbers = sorted(int(name[1:]) for name in os.listdir(x11_dir)
                         if name.startswith("X") and name[1:].isdigit())
        if numbers:
            found["DISPLAY"] = ":%d" % numbers[0]
    return found


def live_session_environment(environ=None, lookups=None):
    """Display variables of the desktop session running now; empty when none is found."""
    if IS_WINDOWS:
        return {}
    for lookup in (lookups or (systemd_session_environment, socket_session_environment)):
        try:
            found = lookup(environ) or {}
        except Exception:
            found = {}
        if any(found.get(key) for key in DISPLAY_ENV):
            return found
    return {}


def refresh_display_environment(env, lookup=None):
    """Point one environment at the display of the desktop session running now.

    Without it an engine inherits a display that died with an earlier session,
    cannot open a window and can only fall back to a plain system notification.
    """
    if IS_WINDOWS:
        return env
    live = (lookup or live_session_environment)(env) or {}
    if not any(live.get(key) for key in DISPLAY_ENV):
        return env
    for key in SESSION_DISPLAY_ENV:
        value = live.get(key)
        if value:
            env[key] = value
        elif key in DISPLAY_ENV:
            env.pop(key, None)
    return env


def tcp_x11_display(display):
    """(host, port) of an X11 display reached over TCP, such as localhost:10.0.

    Returns None for local socket displays (":0", "unix:0"), path displays and
    values that are not X11 displays.
    """
    value = str(display or "").strip()
    if not value or value.startswith(":") or value.startswith("/"):
        return None
    host, sep, rest = value.rpartition(":")
    number = rest.split(".", 1)[0]
    if not sep or not host or host == "unix" or not number.isdigit():
        return None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host, X11_TCP_PORT_BASE + int(number)


def x11_display_reachable(display, connect=None, timeout=DISPLAY_PROBE_TIMEOUT):
    """Whether a TCP X11 display still accepts connections; None when not one.

    sshd listens on localhost:6010 only while the login with X11 forwarding
    lasts, but processes started in it, such as an agent in a tmux pane,
    keep DISPLAY=localhost:10.0 after the login ends.
    """
    if IS_WINDOWS:
        return None
    target = tcp_x11_display(display)
    if target is None:
        return None
    connect = connect or socket.create_connection
    try:
        conn = connect(target, timeout)
    except (OSError, ValueError):
        return False
    try:
        conn.close()
    except OSError:
        pass
    return True


def replace_unreachable_display(env, probe=None, lookup=None):
    """Move env from a dead TCP X11 display to the desktop session running now.

    Returns True when DISPLAY changed. A display that answers, a local socket
    display, Wayland and every Windows environment are left alone, and so is
    env when no live desktop session is found.
    """
    if IS_WINDOWS:
        return False
    before = str(env.get("DISPLAY") or "")
    if (probe or x11_display_reachable)(before) is not False:
        return False
    refresh_display_environment(env, lookup=lookup)
    return str(env.get("DISPLAY") or "") != before


def relay_child_environment(environ=None):
    """Environment for engines started by the relay: never forward again, and
    always the display of the desktop session running now."""
    env = dict(os.environ if environ is None else environ)
    for key in SSH_SESSION_ENV:
        env.pop(key, None)
    env[NO_RELAY_ENV] = "1"
    return refresh_display_environment(env)


# ---------------------------------------------------------------------------
# Wire protocol
# ---------------------------------------------------------------------------

def _read_line(sock, limit=MAX_REQUEST_BYTES):
    chunks = []
    total = 0
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        newline = chunk.find(b"\n")
        if newline >= 0:
            chunks.append(chunk[:newline])
            total += newline
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            raise ValueError("relay message too large")
    if total > limit:
        raise ValueError("relay message too large")
    return b"".join(chunks)


def _encode(payload):
    data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError("relay message too large")
    return data


def exchange(port, payload, connect_timeout=CONNECT_TIMEOUT, io_timeout=IO_TIMEOUT):
    """Send one request to 127.0.0.1:port and return the decoded reply."""
    data = _encode(payload)
    with socket.create_connection(("127.0.0.1", port), timeout=connect_timeout) as sock:
        sock.settimeout(io_timeout)
        sock.sendall(data)
        raw = _read_line(sock)
    reply = json.loads(raw.decode("utf-8")) if raw else None
    if not isinstance(reply, dict):
        raise ValueError("invalid relay reply")
    return reply


def ping(port, token, connect_timeout=0.5):
    """Reply of an authenticated ping, or None when nothing answers."""
    try:
        return exchange(port, {"v": PROTOCOL_VERSION, "action": "ping", "token": token},
                        connect_timeout=connect_timeout, io_timeout=2.0)
    except (OSError, ValueError):
        return None


def request_shutdown(port, token):
    try:
        reply = exchange(port, {"v": PROTOCOL_VERSION, "action": "shutdown", "token": token},
                         connect_timeout=0.5, io_timeout=2.0)
    except (OSError, ValueError):
        return False
    return bool(reply.get("ok"))


FIELD_LIMITS = {
    "app_name": 200,
    "title": 500,
    "message": 8000,
    "questions_json": 48000,
    "project_hint": 200,
    "session_id": 200,
    "event_id": 200,
    "sound": 500,
}


def forward_fields(**values):
    """Trim engine values so one request always fits the protocol limit."""
    fields = {}
    for name, value in values.items():
        if value is None:
            continue
        if name in FIELD_LIMITS:
            fields[name] = str(value)[:FIELD_LIMITS[name]]
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            fields[name] = value
        elif isinstance(value, str):
            fields[name] = value[:200]
    return fields


def forward(action, fields, environ=None, endpoints=None, host=None, ssh_connection=None):
    """Send an engine action to the SSH client's relay; returns (ok, detail)."""
    env = os.environ if environ is None else environ
    endpoints = load_client_endpoints() if endpoints is None else endpoints
    if not endpoints:
        return False, "not-configured"
    if ssh_connection is None:
        ssh_connection = env.get("SSH_CONNECTION") or ""
    payload = {
        "v": PROTOCOL_VERSION,
        "action": action,
        "ssh_connection": str(ssh_connection)[:200],
        "fields": fields,
    }
    errors = []
    for endpoint in endpoints:
        name = endpoint.get("label") or host or socket.gethostname()
        try:
            reply = exchange(endpoint["port"], dict(payload, host=clean_label(name), token=endpoint["token"]))
        except ValueError:
            # Oversized questions must not cost the whole notification.
            if action == "notify" and fields.get("questions_json"):
                return forward(action, dict(fields, questions_json=""), env, [endpoint], host,
                               ssh_connection)
            errors.append("bad-reply")
            continue
        except OSError:
            errors.append("unreachable")
            continue
        if reply.get("ok"):
            return True, endpoint.get("client") or "client"
        errors.append(clean_label(reply.get("error"), default="rejected")[:40])
    return False, ",".join(sorted(set(errors))) or "unreachable"


# ---------------------------------------------------------------------------
# Local TCP table: which process owns the SSH connection?
# ---------------------------------------------------------------------------

def _parse_proc_address(value):
    address, _, port = value.partition(":")
    try:
        raw = bytes.fromhex(address)
        port_number = int(port, 16)
    except ValueError:
        return "", 0
    if len(raw) == 4:
        ip = socket.inet_ntop(socket.AF_INET, raw[::-1])
    elif len(raw) == 16:
        words = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
        ip = socket.inet_ntop(socket.AF_INET6, words)
    else:
        return "", 0
    return normalize_ip(ip), port_number


def parse_proc_net_tcp(text):
    """Rows of /proc/net/tcp or tcp6 with their socket inode."""
    entries = []
    for line in str(text or "").splitlines()[1:]:
        cols = line.split()
        if len(cols) < 10:
            continue
        local_ip, local_port = _parse_proc_address(cols[1])
        remote_ip, remote_port = _parse_proc_address(cols[2])
        try:
            inode = int(cols[9])
        except ValueError:
            continue
        if local_port and inode:
            entries.append({
                "local_ip": local_ip, "local_port": local_port,
                "remote_ip": remote_ip, "remote_port": remote_port,
                "inode": inode, "pid": 0,
            })
    return entries


def _linux_tcp_entries(proc_root="/proc"):
    entries = []
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(proc_root, "net", name), "r", encoding="ascii", errors="replace") as handle:
                entries.extend(parse_proc_net_tcp(handle.read()))
        except OSError:
            continue
    return entries


def linux_pids_for_inodes(inodes, proc_root="/proc"):
    """Map socket inodes to the user's processes that hold them."""
    targets = {f"socket:[{inode}]": inode for inode in inodes if inode}
    found = {}
    if not targets:
        return found
    try:
        pids = [name for name in os.listdir(proc_root) if name.isdigit()]
    except OSError:
        return found
    for pid in pids:
        fd_dir = os.path.join(proc_root, pid, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                link = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            inode = targets.get(link)
            if inode and inode not in found:
                found[inode] = int(pid)
                if len(found) == len(targets):
                    return found
    return found


_WIN_V4_ROW = struct.Struct("<I4s2s2x4s2s2xI")
_WIN_V6_ROW = struct.Struct("<16sI2s2x16sI2s2xII")


def parse_windows_tcp_table(raw, family):
    """Decode a GetExtendedTcpTable(TCP_TABLE_OWNER_PID_ALL) buffer."""
    if len(raw) < 4:
        return []
    count = struct.unpack_from("<I", raw, 0)[0]
    row = _WIN_V4_ROW if family == socket.AF_INET else _WIN_V6_ROW
    entries = []
    offset = 4
    for _ in range(count):
        if offset + row.size > len(raw):
            break
        values = row.unpack_from(raw, offset)
        offset += row.size
        if family == socket.AF_INET:
            _state, laddr, lport, raddr, rport, pid = values
            local_ip = socket.inet_ntop(socket.AF_INET, laddr)
            remote_ip = socket.inet_ntop(socket.AF_INET, raddr)
        else:
            laddr, _lscope, lport, raddr, _rscope, rport, _state, pid = values
            local_ip = socket.inet_ntop(socket.AF_INET6, laddr)
            remote_ip = socket.inet_ntop(socket.AF_INET6, raddr)
        entries.append({
            "local_ip": normalize_ip(local_ip), "local_port": int.from_bytes(lport, "big"),
            "remote_ip": normalize_ip(remote_ip), "remote_port": int.from_bytes(rport, "big"),
            "inode": 0, "pid": int(pid),
        })
    return entries


def _windows_tcp_entries():
    import ctypes
    from ctypes import wintypes

    get_table = ctypes.WinDLL("iphlpapi.dll").GetExtendedTcpTable
    table_owner_pid_all = 5
    insufficient_buffer = 122
    entries = []
    for family in (socket.AF_INET, socket.AF_INET6):
        size = wintypes.DWORD(0)
        get_table(None, ctypes.byref(size), False, family, table_owner_pid_all, 0)
        for _ in range(3):
            buffer = ctypes.create_string_buffer(max(int(size.value), 4))
            result = get_table(buffer, ctypes.byref(size), False, family, table_owner_pid_all, 0)
            if result == 0:
                entries.extend(parse_windows_tcp_table(buffer.raw[:size.value], family))
                break
            if result != insufficient_buffer:
                break
    return entries


def tcp_entries():
    try:
        return _windows_tcp_entries() if IS_WINDOWS else _linux_tcp_entries()
    except Exception:
        return []


def match_ssh_client_socket(entries, ssh_connection="", peer_port=0, relay_port=0):
    """Find the local socket of the ssh client behind a relayed request.

    SSH_CONNECTION names the exact session, so it wins when the client's
    socket still exists. Otherwise the tunnel peer identifies whichever ssh
    process owns the RemoteForward that carried the request.
    """
    session = parse_ssh_connection(ssh_connection)
    if session:
        for entry in entries:
            if (entry["local_port"] == session["client_port"]
                    and entry["remote_port"] == session["server_port"]
                    and entry["remote_ip"] == session["server_ip"]):
                return entry, "ssh-connection"
    if peer_port and relay_port:
        for entry in entries:
            if (entry["local_port"] == peer_port
                    and entry["remote_port"] == relay_port
                    and entry["remote_ip"] in ("127.0.0.1", "::1")):
                return entry, "tunnel-peer"
    return None, ""


def resolve_ssh_client_pid(ssh_connection="", peer_port=0, relay_port=0, entries=None):
    """PID of the local ssh process for a relayed request, and how it was found."""
    entries = tcp_entries() if entries is None else entries
    entry, method = match_ssh_client_socket(entries, ssh_connection, peer_port, relay_port)
    if not entry:
        return 0, ""
    pid = int(entry.get("pid") or 0)
    if not pid and entry.get("inode") and not IS_WINDOWS:
        pid = linux_pids_for_inodes([entry["inode"]]).get(entry["inode"], 0)
    return (pid, method) if pid > 1 else (0, "")


def process_tty(pid):
    """Terminal of a local ssh process, used by terminal tab matching on Linux."""
    if IS_WINDOWS or pid <= 1:
        return ""
    try:
        target = os.readlink(f"/proc/{pid}/fd/0")
    except OSError:
        return ""
    return target if target.startswith(("/dev/pts/", "/dev/tty")) else ""


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

def _text(fields, name, limit):
    value = fields.get(name)
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return str(value)[:limit]


def _number(value, default, low, high, cast=int):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(high, cast(value)))


def namespaced(host, value):
    """Keep session and event ids of different hosts apart on the client."""
    value = str(value or "").strip()
    return f"ssh:{host}:{value}" if value else ""


def build_engine_args(action, request, local_pid=0, local_tty="",
                      file_exists=os.path.isfile, local_is_windows=IS_WINDOWS):
    """Engine arguments for a relayed request, or None when it carries nothing to do."""
    fields = request.get("fields") if isinstance(request.get("fields"), dict) else {}
    host = clean_label(request.get("host"))
    session_id = namespaced(host, _text(fields, "session_id", 200))
    project_hint = _text(fields, "project_hint", 200)

    if action == "dismiss":
        if not session_id:
            return None
        return ["--dismiss", f"--session-id={session_id}", f"--project-hint={project_hint}"]

    common = [
        f"--app-name={_text(fields, 'app_name', 200) or 'AI Agent'}",
        f"--session-id={session_id}",
        f"--project-hint={project_hint}",
    ]
    if local_pid > 1:
        common.append(f"--caller-pid={local_pid}")
    if local_tty:
        common.append(f"--caller-tty={local_tty}")

    if action == "capture":
        return ["--capture-session"] + common if session_id else None
    if action != "notify":
        return None

    urgency = fields.get("urgency") if fields.get("urgency") in URGENCIES else "normal"
    event_type = fields.get("event_type") if fields.get("event_type") in EVENT_TYPES else ""
    title = _text(fields, "title", 500) or "Notification"
    args = common + [
        f"--title=[{host}] {title}",
        f"--message={_text(fields, 'message', 8000)}",
        f"--urgency={urgency}",
        f"--event-type={event_type}",
        f"--timeout={_number(fields.get('timeout'), 0, 0, 86400)}",
    ]
    questions = _text(fields, "questions_json", 48000)
    if questions:
        args.append(f"--questions-json={questions}")
    event_id = namespaced(host, _text(fields, "event_id", 200))
    if event_id:
        args.append(f"--event-id={event_id}")
    delay = _number(fields.get("auto_dismiss_delay"), 0.0, 0.0, 600.0, cast=float)
    if delay:
        args.append(f"--auto-dismiss-delay={delay}")
    if "dedupe_seconds" in fields:
        args.append(f"--dedupe-seconds={_number(fields.get('dedupe_seconds'), 2, 0, 3600)}")
    sound = _text(fields, "sound", 500)
    # A host path only helps when the same file exists here; Windows falls
    # back to the system sound for any value it cannot play.
    if sound and (file_exists(sound) or local_is_windows):
        args.append(f"--sound={sound}")
    return args


def spawn_detached(command, env=None):
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "close_fds": True,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = 0x08000000 | 0x00000200  # no window, new group
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(command, **kwargs)
    # Reap the child so a long-running relay does not collect zombies.
    threading.Thread(target=process.wait, daemon=True).start()
    return process


class _RelayHandler(socketserver.BaseRequestHandler):
    def _reply(self, payload):
        try:
            self.request.sendall(_encode(payload))
        except (OSError, ValueError):
            pass

    def handle(self):
        server = self.server
        self.request.settimeout(IO_TIMEOUT + 2)
        try:
            raw = _read_line(self.request)
            request = json.loads(raw.decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
        except (OSError, ValueError, UnicodeDecodeError):
            self._reply({"ok": False, "error": "bad-request"})
            return

        token = request.get("token")
        if not isinstance(token, str) or not hmac.compare_digest(
                token.encode("utf-8"), server.token.encode("utf-8")):
            self._reply({"ok": False, "error": "unauthorized"})
            server.log("relay-unauthorized")
            return

        action = request.get("action")
        if action == "ping":
            self._reply({"ok": True, "v": PROTOCOL_VERSION, "pid": os.getpid(), "port": server.port})
        elif action == "shutdown":
            self._reply({"ok": True})
            threading.Thread(target=server.shutdown, daemon=True).start()
        elif action in FORWARDED_ACTIONS:
            try:
                handled = server.handle_action(action, request, self.client_address)
            except Exception as exc:  # keep serving other hosts
                server.log("relay-error", action=action, error=type(exc).__name__)
                handled = False
            self._reply({"ok": True} if handled else {"ok": False, "error": "dispatch-failed"})
        else:
            self._reply({"ok": False, "error": "unknown-action"})


class RelayServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Loopback server; the bound port doubles as the single-instance lock."""

    daemon_threads = True
    # Linux refuses a second listener even with SO_REUSEADDR and only skips
    # TIME_WAIT; Windows would allow port sharing, so it uses exclusive use.
    allow_reuse_address = not IS_WINDOWS

    def __init__(self, port, token, engine_command, log=None, environ=None):
        self.port = port
        self.token = token
        self.engine_command = list(engine_command)
        self.log = log or (lambda *_args, **_kwargs: None)
        self.base_environ = dict(environ) if environ is not None else None
        super().__init__(("127.0.0.1", port), _RelayHandler)

    @property
    def child_env(self):
        """Built for every engine: the desktop session can change while the relay runs."""
        return relay_child_environment(self.base_environ)

    def server_bind(self):
        if IS_WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_action(self, action, request, client_address):
        peer_port = int(client_address[1]) if client_address and len(client_address) > 1 else 0
        pid, method = resolve_ssh_client_pid(
            ssh_connection=str(request.get("ssh_connection") or ""),
            peer_port=peer_port,
            relay_port=self.port,
        )
        args = build_engine_args(action, request, local_pid=pid, local_tty=process_tty(pid))
        self.log("relay-received", action=action, host=clean_label(request.get("host")),
                 caller=pid, method=method)
        if args is None:
            return True
        spawn_detached(self.engine_command + args, env=self.child_env)
        return True


def is_running(config=None):
    config = config or load_server_config()
    if not config:
        return None
    reply = ping(config["port"], config["token"])
    return reply if reply and reply.get("ok") else None


def wait_until(predicate, timeout=3.0, interval=0.1):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


# ---------------------------------------------------------------------------
# Autostart of the relay on the SSH client machine
# ---------------------------------------------------------------------------

def background_python(executable=None):
    """Prefer pythonw.exe on Windows so logon starts no console window."""
    executable = executable or sys.executable or "python"
    if IS_WINDOWS:
        candidate = os.path.join(os.path.dirname(executable), "pythonw.exe")
        if os.path.basename(executable).lower() == "python.exe" and os.path.isfile(candidate):
            return candidate
    return executable


def relay_command(engine_path):
    """Command that runs the relay server through the installed engine."""
    engine_path = str(engine_path)
    if engine_path.lower().endswith(".exe"):
        return [engine_path, "--relay-serve"]
    return [background_python(), engine_path, "--relay-serve"]


def linux_autostart_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "autostart", AUTOSTART_DESKTOP_NAME)


def _desktop_quote(arg):
    escaped = str(arg).replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    return f'"{escaped}"'


def render_desktop_entry(command):
    exec_line = " ".join(_desktop_quote(part) for part in command)
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=AI Agent Notifier SSH relay\n"
        "Comment=Shows notifications from agents on SSH hosts on this computer\n"
        f"Exec={exec_line}\n"
        "NoDisplay=true\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def _winreg(module=None):
    if module is not None:
        return module
    import winreg  # noqa: PLC0415 - Windows only
    return winreg


def install_autostart(command, winreg_module=None):
    if IS_WINDOWS or winreg_module is not None:
        reg = _winreg(winreg_module)
        with reg.CreateKey(reg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY) as key:
            reg.SetValueEx(key, WINDOWS_RUN_VALUE, 0, reg.REG_SZ, subprocess.list2cmdline(command))
        return f"HKCU\\{WINDOWS_RUN_KEY}\\{WINDOWS_RUN_VALUE}"
    path = linux_autostart_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(render_desktop_entry(command))
    return path


def remove_autostart(winreg_module=None):
    if IS_WINDOWS or winreg_module is not None:
        reg = _winreg(winreg_module)
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
                reg.DeleteValue(key, WINDOWS_RUN_VALUE)
            return True
        except OSError:
            return False
    return _remove_file(linux_autostart_path())


def autostart_enabled(winreg_module=None):
    if IS_WINDOWS or winreg_module is not None:
        reg = _winreg(winreg_module)
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY) as key:
                reg.QueryValueEx(key, WINDOWS_RUN_VALUE)
            return True
        except OSError:
            return False
    return os.path.isfile(linux_autostart_path())


# ---------------------------------------------------------------------------
# ~/.ssh/config management
# ---------------------------------------------------------------------------

def parse_ssh_target(target):
    """Split ``[user@]host`` and reject anything that could break ssh_config."""
    target = str(target or "").strip()
    user, sep, host = target.rpartition("@")
    if not sep:
        user, host = "", target
    if not _HOST_RE.match(host) or (user and not _USER_RE.match(user)):
        raise ValueError(f"invalid SSH host: {target!r}")
    return user, host


def ssh_config_path():
    return os.path.join(os.path.expanduser("~"), ".ssh", "config")


def render_ssh_block(host, patterns, remote_port, local_port):
    names = []
    for pattern in [host] + list(patterns or []):
        if pattern and _HOST_RE.match(pattern) and pattern not in names:
            names.append(pattern)
    return "\n".join([
        SSH_BLOCK_BEGIN.format(host=host),
        "# Added by anoti ssh-setup; remove with: anoti ssh-setup --remove " + host,
        "Host " + " ".join(names),
        f"    RemoteForward 127.0.0.1:{remote_port} 127.0.0.1:{local_port}",
        SSH_BLOCK_END.format(host=host),
    ]) + "\n"


def _split_blocks(text):
    """Yield ("text", lines) and ("block", host, lines) segments."""
    segments = []
    current = []
    block = None
    for line in str(text or "").splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if block is None:
            begin = _BLOCK_BEGIN_RE.match(stripped)
            if begin:
                if current:
                    segments.append(("text", current))
                current = [line]
                block = begin.group("host")
                continue
            current.append(line)
        else:
            current.append(line)
            end = _BLOCK_END_RE.match(stripped)
            if end and end.group("host") == block:
                segments.append(("block", block, current))
                current, block = [], None
    if block is not None:
        # An unterminated marker is left untouched as plain text.
        segments.append(("text", current))
    elif current:
        segments.append(("text", current))
    return segments


def list_ssh_blocks(text):
    return [seg[1] for seg in _split_blocks(text) if seg[0] == "block"]


def remove_ssh_blocks(text, host=None):
    """Drop anoti blocks (all, or one host's); returns (text, removed)."""
    out = []
    removed = 0
    for segment in _split_blocks(text):
        if segment[0] == "block" and (host is None or segment[1] == host):
            removed += 1
            continue
        out.extend(segment[-1])
    result = "".join(out)
    if not removed:
        return result, 0
    while "\n\n\n" in result:
        result = result.replace("\n\n\n", "\n\n")
    # Drop the blank separator upsert_ssh_block added before an appended block.
    result = result.rstrip("\n") + "\n" if result.strip() else ""
    return result, removed


def upsert_ssh_block(text, host, block):
    """Replace a host's block in place, or append it after everything else.

    RemoteForward accumulates across matching Host blocks, so appending keeps
    the user's own settings for the host in effect.
    """
    segments = _split_blocks(text)
    for index, segment in enumerate(segments):
        if segment[0] == "block" and segment[1] == host:
            segments[index] = ("block", host, [block])
            return "".join("".join(seg[-1]) for seg in segments)
    base = str(text or "")
    if base and not base.endswith("\n"):
        base += "\n"
    if base and not base.endswith("\n\n"):
        base += "\n"
    return base + block


def write_ssh_config(new_text, path=None, now=None):
    """Write ~/.ssh/config with a timestamped backup; returns the backup path."""
    path = path or ssh_config_path()
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    backup = ""
    if os.path.exists(path):
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        backup = f"{path}.anoti-backup-{stamp}"
        with open(path, "rb") as source, open(backup, "wb") as target:
            target.write(source.read())
        if not IS_WINDOWS:
            os.chmod(backup, 0o600)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
        handle.write(new_text)
    if not IS_WINDOWS:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return backup


def read_ssh_config(path=None):
    try:
        with open(path or ssh_config_path(), "r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""


def parse_ssh_g_output(text):
    """Settings printed by ``ssh -G`` as a lowercase key to value map."""
    values = {}
    for line in str(text or "").splitlines():
        key, _, value = line.strip().partition(" ")
        if key and key.lower() not in values:
            values[key.lower()] = value.strip()
    return values


# Run on the SSH host through its login shell: use the installed anoti to
# store the endpoint, wherever the PATH of a non-interactive shell misses it.
REMOTE_ANOTI_SNIPPET = (
    "sh -c 'for c in anoti \"$HOME/.local/bin/anoti\" /usr/bin/anoti; do "
    "if command -v \"$c\" >/dev/null 2>&1; then exec \"$c\" relay {action}; fi; done; "
    "echo \"anoti not found\" >&2; exit 127'"
)


def remote_anoti_command(action):
    if action not in ("register", "unregister"):
        raise ValueError("unknown remote relay action")
    return REMOTE_ANOTI_SNIPPET.format(action=action)
