#!/usr/bin/env python3
"""
Multi-Monitor Desktop Notifier & Window Focuser for AI Coding Agents
(Claude Code, Codex, Google Antigravity, etc.)

Renders lightweight dark-themed desktop notification banners across connected monitors.
When clicked (or when clicking "Đến cửa sổ ứng dụng"), it automatically focuses and
brings to front the exact application window (VS Code or Terminal) that triggered the notification.
Cross-platform support for Linux (X11 / GNOME / GTK3) and Windows 10/11 (Win32 / Tkinter / Toast).
"""

import argparse
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ENGINE_DIR = str(Path(__file__).resolve().parent)
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

IS_WINDOWS = sys.platform == "win32" or os.name == "nt"

import ctypes

if IS_WINDOWS:
    from ctypes import wintypes
    PYTHON3 = sys.executable or "python"
else:
    PYTHON3 = sys.executable or "/usr/bin/python3"


def get_runtime_dir():
    """Returns a secure, user-private runtime directory for PID, state, and lock files.
    On Linux: Prefers $AI_AGENT_NOTIFIER_RUNTIME_DIR, then $XDG_RUNTIME_DIR/ai-agent-notifier,
    falling back to /tmp/ai-agent-notifier-<uid> with 0700 permissions.
    On Windows: Uses $LOCALAPPDATA/ai-agent-notifier/runtime or user temp directory.
    """
    env_override = os.environ.get("AI_AGENT_NOTIFIER_RUNTIME_DIR")
    if env_override:
        os.makedirs(env_override, mode=0o700, exist_ok=True)
        return env_override

    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or os.path.expanduser("~\\AppData\\Local")
        runtime_dir = os.path.join(base, "ai-agent-notifier", "runtime")
    else:
        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
        if xdg_runtime and os.path.isdir(xdg_runtime):
            runtime_dir = os.path.join(xdg_runtime, "ai-agent-notifier")
        else:
            uid = os.getuid() if hasattr(os, "getuid") else 1000
            runtime_dir = os.path.join(tempfile.gettempdir(), f"ai-agent-notifier-{uid}")

    try:
        os.makedirs(runtime_dir, mode=0o700, exist_ok=True)
        if not IS_WINDOWS and os.path.exists(runtime_dir):
            try:
                os.chmod(runtime_dir, 0o700)
            except Exception:
                pass
    except Exception:
        pass
    return runtime_dir


RUNTIME_DIR = get_runtime_dir()
TEMP_DIR = RUNTIME_DIR
PID_FILE = os.path.join(RUNTIME_DIR, "ai_agent_notifier.pid")
SESSION_CACHE_FILE = os.path.join(RUNTIME_DIR, "ai_agent_notifier_sessions.json")
SESSION_LOCK_FILE = os.path.join(RUNTIME_DIR, "ai_agent_notifier_sessions.lock")
DEDUPE_CACHE_FILE = os.path.join(RUNTIME_DIR, "ai_agent_notifier_dedupe.json")
DEDUPE_LOCK_FILE = os.path.join(RUNTIME_DIR, "ai_agent_notifier_dedupe.lock")
QUEUE_CACHE_FILE = os.path.join(RUNTIME_DIR, "ai_agent_notifier_queue.json")
QUEUE_LOCK_FILE = os.path.join(RUNTIME_DIR, "ai_agent_notifier_queue.lock")
CONFIG_FILE = os.path.expanduser("~/.config/ai-agent-notifier/config.json")
FOCUS_MAX_ENTRIES = 64
FOCUS_MAX_AGE = 86400  # 24 hours
WINDOW_QUERY_TIMEOUT = 0.75

# The SSH relay must know whether this process had a display of its own
# before the defaults below point it at this host's desktop.
ORIGINAL_DISPLAY = os.environ.get("DISPLAY", "")

try:
    from notifier_backends import relay as ssh_relay
except Exception:  # keep notifications working if the module is missing
    ssh_relay = None

# An agent started in an SSH login with X11 forwarding keeps
# DISPLAY=localhost:10.0 after the login ends, for example in a tmux session
# attached again at this host's desk. GTK cannot open that display and the
# popup would only fall back to a plain system notification, so the engine
# draws on the desktop session running now. ORIGINAL_DISPLAY keeps the
# inherited value for SSH routing.
DISPLAY_REPLACED = False
if not IS_WINDOWS and ssh_relay is not None and hasattr(ssh_relay, "replace_unreachable_display"):
    try:
        DISPLAY_REPLACED = bool(ssh_relay.replace_unreachable_display(os.environ))
    except Exception:
        DISPLAY_REPLACED = False

# Ensure ~/.local/bin, DISPLAY, and XAUTHORITY are available in background hook processes on Linux
if not IS_WINDOWS:
    _extra_bins = [
        str(Path(__file__).resolve().parent),
        os.path.expanduser("~/.local/bin"),
    ]
    _cur_path = os.environ.get("PATH", "")
    _path_parts = [p for p in _cur_path.split(os.pathsep) if p]
    for _b in reversed(_extra_bins):
        if _b and _b not in _path_parts and os.path.isdir(_b):
            _path_parts.insert(0, _b)
    os.environ["PATH"] = os.pathsep.join(_path_parts)

    if not os.environ.get("DISPLAY"):
        for disp in [":1", ":0"]:
            if os.path.exists(f"/tmp/.X11-unix/X{disp.lstrip(':')}"):
                os.environ["DISPLAY"] = disp
                break
        else:
            if not os.environ.get("WAYLAND_DISPLAY"):
                os.environ["DISPLAY"] = ":1"

    if not os.environ.get("XDG_RUNTIME_DIR"):
        try:
            os.environ["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
        except AttributeError:
            pass

    if not os.environ.get("XAUTHORITY"):
        try:
            uid = os.getuid()
            _disp_now = str(os.environ.get("DISPLAY") or "").strip().lower()
            _is_forwarded_disp = not DISPLAY_REPLACED and (
                _disp_now.startswith("localhost:")
                or bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT"))
            )
            _xauth_candidates = (
                [
                    os.path.expanduser("~/.Xauthority"),
                    f"/run/user/{uid}/.Xauthority",
                    f"/run/user/{uid}/gdm/Xauthority",
                ]
                if _is_forwarded_disp
                else [
                    f"/run/user/{uid}/gdm/Xauthority",
                    os.path.expanduser("~/.Xauthority"),
                    f"/run/user/{uid}/.Xauthority",
                ]
            )
            for xauth_path in _xauth_candidates:
                if os.path.exists(xauth_path):
                    os.environ["XAUTHORITY"] = xauth_path
                    break
        except AttributeError:
            pass


def is_remote_x11_session(environ=None):
    """Returns True when connected to a forwarded SSH or remote X11 display."""
    if IS_WINDOWS:
        return False
    env = os.environ if environ is None else environ
    disp = str(env.get("DISPLAY") or "").strip().lower()
    if disp.startswith("localhost:") or (disp and not disp.startswith(":") and not disp.startswith("/")):
        return True
    if (env.get("SSH_CONNECTION") or env.get("SSH_CLIENT")) and not env.get("WAYLAND_DISPLAY"):
        if not disp.startswith(":"):
            return True
    return False


_SSH_CONTEXT = None


def current_ssh_context():
    """SSH identity of this engine run, computed once (tmux may be queried)."""
    global _SSH_CONTEXT
    if _SSH_CONTEXT is None:
        if ssh_relay is None:
            _SSH_CONTEXT = {"active": False, "connection": "", "source": "none"}
        else:
            _SSH_CONTEXT = ssh_relay.ssh_context()
    return _SSH_CONTEXT


def ssh_relay_session():
    """True when the user reaches this agent over SSH, unless the relay started this engine."""
    return current_ssh_context()["active"]


def ssh_has_forwarded_display(display=None):
    """X11 forwarding (DISPLAY=localhost:10.0) already draws on the SSH client."""
    if IS_WINDOWS:
        return False
    disp = str(ORIGINAL_DISPLAY if display is None else display).strip().lower()
    return bool(disp) and not disp.startswith(":") and not disp.startswith("/")


def ssh_remote_display_allowed():
    """Opt-in ("ssh": {"remote_display": true}) for drawing on this host during SSH logins."""
    config = safe_load_json(CONFIG_FILE, default={})
    ssh_config = config.get("ssh") if isinstance(config, dict) else None
    return isinstance(ssh_config, dict) and ssh_config.get("remote_display") is True


def ssh_relay_fields(action, args, message=""):
    if action == "notify":
        return ssh_relay.forward_fields(
            app_name=args.app_name,
            title=args.title,
            message=message,
            questions_json=args.questions_json,
            urgency=args.urgency,
            event_type=args.event_type,
            timeout=args.timeout,
            sound=args.sound,
            session_id=args.session_id,
            project_hint=args.project_hint,
            event_id=args.event_id,
            auto_dismiss_delay=args.auto_dismiss_delay,
            dedupe_seconds=args.dedupe_seconds,
        )
    return ssh_relay.forward_fields(
        app_name=args.app_name,
        session_id=args.session_id,
        project_hint=args.project_hint,
    )


def route_ssh_session(action, args, message=""):
    """Decide where an action from an SSH login goes.

    Returns "relayed" when the SSH client's relay accepted it, "local" when
    this host handles it as before (not an SSH login, X11 forwarding, or the
    remote_display opt-in), and "skip" when nothing may appear on this host.
    """
    if not ssh_relay_session():
        return "local"
    context = current_ssh_context()
    ok, detail = ssh_relay.forward(action, ssh_relay_fields(action, args, message),
                                   ssh_connection=context["connection"])
    record_notification_trace("ssh-relay", action=action, ok=ok, detail=detail,
                              source=context["source"], session=args.session_id)
    if ok:
        return "relayed"
    if ssh_has_forwarded_display() or ssh_remote_display_allowed():
        return "local"
    return "skip"


def relay_engine_command():
    """How the relay starts this engine to show a relayed notification."""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [PYTHON3, os.path.abspath(__file__)]


def run_relay_server():
    """Serve relayed notifications on 127.0.0.1 until stopped."""
    if ssh_relay is None:
        print("Thiếu module notifier_backends.relay.", file=sys.stderr)
        return 1
    config = ssh_relay.load_server_config(create=True)
    try:
        server = ssh_relay.RelayServer(
            config["port"],
            config["token"],
            relay_engine_command(),
            log=record_notification_trace,
        )
    except OSError as exc:
        if ssh_relay.is_running(config):
            print("SSH relay đang chạy.")
            return 0
        print(f"Không mở được cổng relay 127.0.0.1:{config['port']}: {exc}", file=sys.stderr)
        return 1
    record_notification_trace("relay-start", port=config["port"])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        record_notification_trace("relay-stop", port=config["port"])
    return 0


def fast_x11_snapshot(max_age=0.12):
    if IS_WINDOWS or is_wayland_session() or not os.environ.get("DISPLAY"):
        return None
    try:
        from notifier_backends.linux.x11.window_system import query_snapshot
        return query_snapshot(max_age=max_age)
    except Exception:
        return None


def fast_x11_active_window():
    if IS_WINDOWS or is_wayland_session() or not os.environ.get("DISPLAY"):
        return None
    try:
        from notifier_backends.linux.x11.window_system import query_active_window
        return query_active_window()
    except Exception:
        return None


def _title_has_truncated_project_prefix(text, hint):
    if not hint or not text:
        return False
    for prefix in re.findall(r"(?:^|[\s/\\—|()\[\]:])([^\s/\\—|()\[\]:]{4,})(?:\.\.\.|…)", text):
        if len(hint) > len(prefix) and hint.startswith(prefix):
            return True
    return False


def title_matches_project_hint(title, project_hint):
    """Matches project_hint against a window title without colliding on user@host prefixes."""
    hint = str(project_hint or "").strip().lower()
    raw_title = str(title or "").strip().lower()
    if not hint or not raw_title:
        return False

    home_path = os.path.expanduser("~").rstrip("/").lower()
    home_base = os.path.basename(home_path)

    prompt_match = re.search(r"([a-z0-9_.-]+@[a-z0-9_.-]+)\s*:\s*(.+)$", raw_title)
    if prompt_match:
        cwd_part = prompt_match.group(2).strip()
        if hint == home_base:
            return cwd_part in ("~", home_path) or cwd_part.startswith("~ ") or cwd_part.endswith(f"/{hint}")
        segments = [seg for seg in re.split(r"[/\\\s—\-|()\[\]:]+", cwd_part) if seg]
        if hint in segments or cwd_part.endswith(f"/{hint}") or cwd_part == hint:
            return True
        return _title_has_truncated_project_prefix(cwd_part, hint)

    segments = [seg for seg in re.split(r"[/\\\s—\-|()\[\]:]+", raw_title) if seg]
    if hint in segments or hint in raw_title:
        return True
    return _title_has_truncated_project_prefix(raw_title, hint)


def find_remote_ssh_windows(managed_windows, project_hint=""):
    """Resolves local SSH client terminal/IDE windows displaying this remote host."""
    if not is_remote_x11_session() or not managed_windows:
        return []
    import socket
    remote_host = socket.gethostname().strip().lower()
    short_host = remote_host.split(".")[0] if remote_host else ""
    remote_user = str(os.environ.get("USER") or os.environ.get("LOGNAME") or "").strip().lower()

    markers = []
    if remote_user and short_host and short_host != "localhost":
        markers.append(f"{remote_user}@{short_host}")
    if short_host and short_host not in ("localhost", "localhost.localdomain"):
        markers.append(short_host)
    if not markers:
        return []

    candidates = []
    for wid, name, wpid in managed_windows:
        low_name = str(name or "").lower()
        if any(m in low_name for m in markers):
            candidates.append((wid, name, wpid))

    if len(candidates) <= 1:
        return candidates

    if project_hint:
        narrowed = [item for item in candidates if title_matches_project_hint(item[1], project_hint)]
        if len(narrowed) == 1:
            return narrowed

    return candidates


# ---------------------------------------------------------------------------
# Windows-specific Win32 Structures and Helpers
# ---------------------------------------------------------------------------
if IS_WINDOWS:
    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    # ctypes defaults to C int, which truncates pointer-sized Win32 handles.
    for dll, name, result, arguments in [
        (ctypes.windll.kernel32, "CreateToolhelp32Snapshot", wintypes.HANDLE, [wintypes.DWORD, wintypes.DWORD]),
        (ctypes.windll.kernel32, "Process32FirstW", wintypes.BOOL, [wintypes.HANDLE, ctypes.c_void_p]),
        (ctypes.windll.kernel32, "Process32NextW", wintypes.BOOL, [wintypes.HANDLE, ctypes.c_void_p]),
        (ctypes.windll.kernel32, "CloseHandle", wintypes.BOOL, [wintypes.HANDLE]),
        (ctypes.windll.user32, "GetForegroundWindow", wintypes.HWND, []),
        (ctypes.windll.user32, "GetWindowThreadProcessId", wintypes.DWORD, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]),
        (ctypes.windll.user32, "GetWindowTextLengthW", ctypes.c_int, [wintypes.HWND]),
        (ctypes.windll.user32, "GetWindowTextW", ctypes.c_int, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]),
        (ctypes.windll.user32, "GetClassNameW", ctypes.c_int, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]),
        (ctypes.windll.user32, "ShowWindow", wintypes.BOOL, [wintypes.HWND, ctypes.c_int]),
        (ctypes.windll.user32, "SetActiveWindow", wintypes.HWND, [wintypes.HWND]),
        (ctypes.windll.user32, "SwitchToThisWindow", None, [wintypes.HWND, wintypes.BOOL]),
        (ctypes.windll.user32, "GetPropW", wintypes.HANDLE, [wintypes.HWND, wintypes.LPCWSTR]),
        (ctypes.windll.user32, "SetPropW", wintypes.BOOL, [wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE]),
    ]:
        function = getattr(dll, name)
        function.restype, function.argtypes = result, arguments
    for name in ("IsWindow", "IsWindowVisible", "IsIconic", "BringWindowToTop", "SetForegroundWindow"):
        function = getattr(ctypes.windll.user32, name)
        function.restype, function.argtypes = wintypes.BOOL, [wintypes.HWND]

    def get_windows_process_tree():
        """Returns a dict mapping {pid: (parent_pid, exe_name)} via Toolhelp snapshot."""
        tree = {}
        try:
            hSnapshot = ctypes.windll.kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
            if hSnapshot == ctypes.c_void_p(-1).value or not hSnapshot:
                return tree
            try:
                pe = PROCESSENTRY32()
                pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
                if ctypes.windll.kernel32.Process32FirstW(hSnapshot, ctypes.byref(pe)):
                    while True:
                        tree[pe.th32ProcessID] = (pe.th32ParentProcessID, pe.szExeFile)
                        if not ctypes.windll.kernel32.Process32NextW(hSnapshot, ctypes.byref(pe)):
                            break
            finally:
                ctypes.windll.kernel32.CloseHandle(hSnapshot)
        except Exception:
            pass
        return tree

    def get_windows_monitors():
        """Enumerates connected display coordinates on Windows."""
        monitors = []
        try:
            def monitor_enum_proc(hMonitor, hdcMonitor, lprcMonitor, dwData):
                mi = MONITORINFO()
                mi.cbSize = ctypes.sizeof(MONITORINFO)
                if ctypes.windll.user32.GetMonitorInfoW(hMonitor, ctypes.byref(mi)):
                    rc = mi.rcMonitor
                    monitors.append({
                        "x": int(rc.left),
                        "y": int(rc.top),
                        "width": int(rc.right - rc.left),
                        "height": int(rc.bottom - rc.top),
                        "is_primary": bool(mi.dwFlags & 1),
                    })
                return True

            MonitorEnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(RECT), wintypes.LPARAM)
            ctypes.windll.user32.EnumDisplayMonitors(None, None, MonitorEnumProc(monitor_enum_proc), 0)
        except Exception:
            pass
        return monitors
else:
    def get_windows_process_tree():
        """POSIX fallback for get_windows_process_tree."""
        return {}

    def get_windows_monitors():
        """POSIX fallback for get_windows_monitors."""
        return []


# ---------------------------------------------------------------------------
# Developer Window Identification Sets
# ---------------------------------------------------------------------------
DEVELOPER_CLASSES = {
    # Terminals
    "gnome-terminal", "gnome-terminal-server", "org.gnome.terminal", "tilix", "alacritty", "kitty",
    "wezterm", "xfce4-terminal", "konsole", "terminator", "xterm", "uxterm",
    "urxvt", "rxvt", "foot", "contour", "ptyxis", "hyper", "tabby", "rio",
    "cascadia_hosting_window_class", "consolewindowclass", "mintty",
    # IDEs & Editors
    "code", "vscodium", "cursor", "windsurf", "antigravity", "zed",
    "chatgpt", "codex",
    # Claude desktop hosts Claude Code sessions; its X11 class is
    # "com.anthropic.claude" and its title is often just "Claude".
    "claude",
    "pycharm", "pycharm-community", "idea", "idea-ce", "clion", "webstorm",
    "goland", "phpstorm", "rider", "rubymine", "datagrip", "fleet",
    "sublime_text", "subl", "gedit", "kate", "emacs", "neovim", "gvim",
    "chrome_widgetwin_1", "sunawtframe",
}

EXCLUDED_CLASSES = {
    # File managers
    "nemo", "nautilus", "dolphin", "thunar", "pcmanfm", "caja", "krusader", "doublecmd", "cabinetwclass",
    # System / Window frames / Desktop
    "mutter-x11-frames", "desktop_window", "desktop", "gala-other", "cinnamon", "progman", "workerw", "shell_traywnd",
    # PDF & Document viewers
    "okular", "evince", "atril", "xreader", "zathura", "acroread", "libreoffice",
    # Media & Browsers & Chat
    "spotify", "vlc", "mpv", "discord", "slack", "telegram-desktop",
}

WIN_DEVELOPER_EXES = [
    "code.exe", "code - insiders.exe", "cursor.exe", "windsurf.exe", "windowsterminal.exe",
    "cmd.exe", "powershell.exe", "pwsh.exe", "alacritty.exe", "wezterm-gui.exe",
    "idea64.exe", "pycharm64.exe", "clion64.exe", "webstorm64.exe", "rider64.exe",
    "goland64.exe", "mintty.exe", "conemu64.exe", "conemu.exe", "antigravity.exe",
    "chatgpt.exe", "codex.exe",
]


# ---------------------------------------------------------------------------
# Process-Safe File Locking & Atomic JSON Operations
# ---------------------------------------------------------------------------
import contextlib

@contextlib.contextmanager
def file_lock(lock_path, timeout=1.0):
    """Cross-platform inter-process file lock using flock on Linux and spin-mkdir on Windows."""
    start_time = time.monotonic()
    fd = None
    acquired = False
    lock_dir = lock_path + ".dirlock"
    try:
        if IS_WINDOWS:
            while time.monotonic() - start_time < timeout:
                try:
                    os.mkdir(lock_dir)
                    acquired = True
                    break
                except OSError:
                    time.sleep(0.02)
        else:
            import fcntl
            try:
                flags = os.O_CREAT | os.O_RDWR
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                fd = os.open(lock_path, flags, 0o600)
                while time.monotonic() - start_time < timeout:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except (BlockingIOError, OSError):
                        time.sleep(0.02)
            except Exception:
                acquired = False

    except Exception:
        acquired = False
    # Exceptions from the protected operation must propagate, not cause a second yield.
    try:
        yield acquired
    finally:
        if IS_WINDOWS:
            if acquired:
                try:
                    os.rmdir(lock_dir)
                except OSError:
                    pass
        elif fd is not None:
            try:
                if acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def atomic_write_json(file_path, data):
    """Atomically writes dictionary/list data to a JSON file via a temporary file and rename."""
    tmp_path = f"{file_path}.tmp.{os.getpid()}_{int(time.time()*1000)}"
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(tmp_path, flags, 0o600)
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)
        return True
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        return False


def safe_load_json(file_path, default=None):
    """Safely reads JSON data from file, resetting gracefully on missing or corrupted file."""
    if default is None:
        default = {}
    if not os.path.exists(file_path):
        return default
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if not content:
                return default
            return json.loads(content)
    except Exception:
        return default


def get_notification_settings():
    """Return the enabled state and the last mute generation, with legacy defaults."""
    config = safe_load_json(CONFIG_FILE)
    settings = config.get("notifications", {}) if isinstance(config, dict) else {}
    if not isinstance(settings, dict):
        settings = {}
    generation = settings.get("mute_generation", 0)
    if not isinstance(generation, int) or isinstance(generation, bool):
        generation = 0
    return settings.get("enabled", True) is not False, generation


def notifications_enabled():
    return get_notification_settings()[0]


def notification_was_muted(settings):
    """Also close an older popup when off and on were issued between UI polls."""
    enabled, generation = get_notification_settings()
    return not enabled or generation != settings[1]


def configure_notifications(action):
    """Persist a global switch without replacing webhook or other user settings."""
    if action == "status":
        return notifications_enabled()
    if action not in ("on", "off", "toggle"):
        raise ValueError("Unknown notification setting")

    os.makedirs(os.path.dirname(CONFIG_FILE), mode=0o700, exist_ok=True)
    with file_lock(CONFIG_FILE + ".lock", timeout=1.5) as acquired:
        if not acquired:
            raise TimeoutError("Could not acquire the notification settings lock")
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as config_file:
                config = json.load(config_file)
        except FileNotFoundError:
            config = {}
        if not isinstance(config, dict):
            raise ValueError("Notification configuration must be a JSON object")
        settings = config.get("notifications", {})
        if not isinstance(settings, dict):
            raise ValueError("Notification settings must be a JSON object")
        enabled = settings.get("enabled", True) is not False
        enabled = not enabled if action == "toggle" else action == "on"
        settings = dict(settings)
        settings["enabled"] = enabled
        if not enabled:
            generation = settings.get("mute_generation", 0)
            if not isinstance(generation, int) or isinstance(generation, bool):
                generation = 0
            settings["mute_generation"] = generation + 1
        config["notifications"] = settings

        # Serialize muting with popup claims and queue insertion. Preserve the
        # identities for manual focus, but prevent automatic replay on enable.
        with file_lock(QUEUE_LOCK_FILE, timeout=1.5) as queue_acquired:
            if not queue_acquired:
                raise TimeoutError("Could not acquire the notification queue lock")
            if not atomic_write_json(CONFIG_FILE, config):
                raise OSError("Could not save notification settings")
            if not enabled:
                queue = safe_load_json(QUEUE_CACHE_FILE)
                if isinstance(queue, dict) and queue:
                    for item in queue.values():
                        if isinstance(item, dict):
                            item["dismissed"] = True
                    if not atomic_write_json(QUEUE_CACHE_FILE, queue):
                        raise OSError("Notifications are off, but the pending queue could not be muted")
    return enabled


def normalize_title(title):
    """Normalizes window title by stripping leading non-alphanumeric icons/spinners and whitespace."""
    if not title:
        return ""
    s = str(title).strip().lower()
    s = re.sub(r"^[^\w\s]+", "", s).strip()
    return " ".join(s.split())


def titles_compatible(expected, current):
    """Checks if expected title fingerprint matches current window title."""
    exp = normalize_title(expected)
    cur = normalize_title(current)
    if not exp or not cur:
        return True
    return exp == cur or exp in cur or cur in exp


def prune_sessions(sessions, now=None, max_entries=FOCUS_MAX_ENTRIES, max_age=FOCUS_MAX_AGE):
    """Prunes expired sessions (>24h) and caps total count to max_entries (keeps newest)."""
    if now is None:
        now = time.time()
    valid = {}
    for sid, entry in sessions.items():
        if isinstance(entry, dict):
            if now - entry.get("updated_at", 0) < max_age:
                valid[str(sid)] = entry
        elif isinstance(entry, str) and entry.strip():
            valid[str(sid)] = {"window_id": entry.strip(), "updated_at": now, "precision": "window", "schema_version": 2}

    if len(valid) <= max_entries:
        return valid

    # Sort descending by updated_at
    sorted_items = sorted(valid.items(), key=lambda item: item[1].get("updated_at", 0), reverse=True)
    return dict(sorted_items[:max_entries])


# ---------------------------------------------------------------------------
# Session Cache & Window Identity Store (Schema v3)
# ---------------------------------------------------------------------------
def get_x11_window_token(window_id, create=False):
    """Read a per-window nonce; it disappears when the X window is destroyed."""
    wid = str(window_id or "").strip()
    if IS_WINDOWS or is_wayland_session() or not wid.isdigit():
        return ""
    snap = fast_x11_snapshot(max_age=0.05)
    if snap is not None:
        win_info = snap.get("windows", {}).get(wid)
        if win_info is None:
            return ""
        tok = win_info.get("token") or ""
        if tok:
            return tok
        if create:
            try:
                import uuid
                from notifier_backends.linux.x11.window_system import set_window_token
                new_tok = uuid.uuid4().hex
                if set_window_token(wid, new_tok):
                    win_info["token"] = new_tok
                    return new_tok
            except Exception:
                pass
    atom = "_AI_AGENT_NOTIFIER_WINDOW_TOKEN"
    try:
        result = subprocess.run(["xprop", "-id", wid, atom], capture_output=True,
                                text=True, timeout=WINDOW_QUERY_TIMEOUT, check=False)
        if result.returncode != 0:
            return ""
        match = re.search(r'"([0-9a-f]{32})"', result.stdout)
        if match:
            return match.group(1)
        if create:
            import uuid
            token = uuid.uuid4().hex
            result = subprocess.run(["xprop", "-id", wid, "-f", atom, "8s", "-set", atom, token],
                                    capture_output=True, text=True, timeout=WINDOW_QUERY_TIMEOUT, check=False)
            return token if result.returncode == 0 else ""
    except Exception:
        pass
    return ""


def get_windows_window_token(window_id, create=False):
    """Identify a window lifetime independently of its mutable terminal title.

    The property holds an integer, not an allocation. Windows drops the property
    when the window is destroyed. Access denial keeps conservative validation.
    Creation is serialized by the session-cache lock in save_session_window.
    """
    if not IS_WINDOWS:
        return ""
    try:
        import secrets
        hwnd = int(window_id)
        user32 = ctypes.windll.user32
        name = "AiAgentNotifier.WindowIdentity.v1"
        token = user32.GetPropW(hwnd, name)
        if not token and create:
            token = secrets.randbits(ctypes.sizeof(ctypes.c_void_p) * 8 - 1) or 1
            if not user32.SetPropW(hwnd, name, token):
                return ""
        return str(token) if token else ""
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


def _cached_entry_window_pid(info):
    schema_version = int(info.get("schema_version", 0) or 0)
    has_explicit_window_pid = "window_pid" in info
    cached_window_pid = int(info.get("window_pid", 0) or 0)
    if not has_explicit_window_pid:
        if not (schema_version <= 2 and info.get("app_hint")):
            cached_window_pid = int(info.get("pid", 0) or 0)
    return cached_window_pid


def _is_cached_session_entry_alive(existing):
    """Returns True only if a cached session window still exists and matches its owner/token."""
    if not isinstance(existing, dict):
        return False
    existing_wid = str(existing.get("window_id") or "").strip()
    if not existing_wid:
        return False
    if existing_wid.startswith("gnome:"):
        return True
    if not is_developer_window(existing_wid):
        return False

    cached_window_pid = _cached_entry_window_pid(existing)
    if cached_window_pid > 0:
        cur_pid = get_window_pid(existing_wid)
        if cur_pid > 0 and cur_pid != cached_window_pid:
            return False

    windows_token = existing.get("windows_window_token")
    if windows_token and get_windows_window_token(existing_wid) != windows_token:
        return False

    x11_token = existing.get("x11_window_token")
    if x11_token and get_x11_window_token(existing_wid) != x11_token:
        return False

    return True


def save_session_window(session_id, window_id, project_hint="", pid=0, precision="window", app_hint="", title_fingerprint=""):
    """Caches target window identity for a session ID with lock, atomic write, and cache protection."""
    if not session_id or not window_id:
        return False
    wid_str = str(window_id).strip()
    if not is_developer_window(wid_str):
        return False

    caller_pid = int(pid or 0)
    window_pid = get_window_pid(wid_str)

    fingerprint = str(title_fingerprint or "").strip()
    if not fingerprint:
        fingerprint = normalize_title(find_window_title(wid_str))

    with file_lock(SESSION_LOCK_FILE, timeout=1.0):
        sessions = safe_load_json(SESSION_CACHE_FILE, default={})
        existing = sessions.get(str(session_id))
        resolved_project_hint = str(project_hint or "").strip()
        if existing and isinstance(existing, dict) and _is_cached_session_entry_alive(existing):
            # Cache protection: do not overwrite live high-precision cache with lower or sibling targets
            existing_prec = existing.get("precision", "window")
            existing_wid = str(existing.get("window_id") or "").strip()
            existing_is_gnome = existing_wid.startswith("gnome:")
            new_is_gnome = wid_str.startswith("gnome:")
            both_gnome_tokens = existing_is_gnome and new_is_gnome
            same_gnome_instance = (
                both_gnome_tokens
                and existing_wid.rsplit(":", 1)[0] == wid_str.rsplit(":", 1)[0]
            )
            if existing_prec == "authoritative" and precision != "authoritative":
                return False
            if existing_prec == "authoritative" and existing_wid != wid_str:
                if same_gnome_instance:
                    return False
                if not existing_is_gnome and not new_is_gnome:
                    existing_window_pid = _cached_entry_window_pid(existing)
                    cross_host_authoritative_rebind = (
                        precision == "authoritative"
                        and existing_window_pid > 0
                        and window_pid > 0
                        and existing_window_pid != window_pid
                    )
                    if not cross_host_authoritative_rebind:
                        return False
            if existing_prec in ("window", "authoritative") and precision not in ("window", "authoritative"):
                return False
            if existing_wid == wid_str and fingerprint:
                existing_hint = str(existing.get("project_hint") or "").strip()
                new_hint_matches = bool(
                    resolved_project_hint
                    and (
                        title_matches_project_hint(fingerprint, resolved_project_hint)
                        or resolved_project_hint.lower() in fingerprint.lower()
                    )
                )
                existing_hint_matches = bool(
                    existing_hint
                    and (
                        title_matches_project_hint(fingerprint, existing_hint)
                        or existing_hint.lower() in fingerprint.lower()
                    )
                )
                if not new_hint_matches and existing_hint_matches:
                    resolved_project_hint = existing_hint

        dec_wid = wid_str
        try:
            if wid_str.startswith(("0x", "0X")):
                dec_wid = str(int(wid_str, 16))
            elif wid_str.isdigit():
                dec_wid = str(int(wid_str))
        except Exception:
            pass

        # Serialize creation across sessions in different tabs of one window.
        # Only verified captures can bypass mutable title/project hints.
        x11_token = get_x11_window_token(wid_str, create=True) if precision == "authoritative" else ""
        windows_token = get_windows_window_token(wid_str, create=True) if precision == "authoritative" else ""
        sessions[str(session_id)] = {
            "schema_version": 5 if windows_token else 4 if x11_token else 3,
            "windows_window_token": windows_token,
            "x11_window_token": x11_token,
            "session_id": str(session_id),
            "window_id": wid_str,
            "window_id_dec": dec_wid,
            "project_hint": resolved_project_hint,
            # Keep pid as the window owner for readers predating schema v3.
            "pid": int(window_pid or caller_pid),
            "window_pid": int(window_pid or 0),
            "caller_pid": caller_pid,
            "app_hint": str(app_hint or "").strip(),
            "title_fingerprint": fingerprint,
            "precision": precision,
            "backend": (
                "windows" if IS_WINDOWS
                else "gnome-wayland" if wid_str.startswith("gnome:")
                else "x11"
            ),
            "captured_at": time.time(),
            "updated_at": time.time(),
        }
        sessions = prune_sessions(sessions)
        return atomic_write_json(SESSION_CACHE_FILE, sessions)


def get_session_window_info(session_id):
    """Retrieves cached identity metadata dictionary for a session ID."""
    if not session_id or not os.path.exists(SESSION_CACHE_FILE):
        return None
    with file_lock(SESSION_LOCK_FILE, timeout=0.5):
        sessions = safe_load_json(SESSION_CACHE_FILE, default={})
        entry = sessions.get(str(session_id))
        if isinstance(entry, dict):
            return entry
        elif isinstance(entry, str) and entry.strip():
            return {"window_id": entry.strip(), "precision": "window", "schema_version": 3}
    return None


def get_session_window(session_id):
    """Retrieves and validates cached window ID for a session.

    Performs stale handle, PID reuse, and fingerprint validation to avoid misfocusing
    reused or closed window IDs.
    """
    info = get_session_window_info(session_id)
    if not info or (info.get("backend") == "x11" and _is_codex_daemon(info.get("caller_pid"))):
        return ""
    wid = info.get("window_id", "")
    if not wid or not is_valid_toplevel_window(wid):
        return ""
    if not is_developer_window(wid):
        return ""

    # Stale handle / PID verification
    schema_version = int(info.get("schema_version", 0) or 0)
    has_explicit_window_pid = "window_pid" in info
    cached_window_pid = int(info.get("window_pid", 0) or 0)
    if not has_explicit_window_pid:
        # Schema v2 capture entries stored the short-lived hook caller in pid.
        # app_hint was only attached by capture mode, so do not mistake that PID
        # for the owner of an otherwise verified X11 window.
        if not (schema_version <= 2 and info.get("app_hint")):
            cached_window_pid = int(info.get("pid", 0) or 0)
    if cached_window_pid > 0:
        cur_pid = get_window_pid(wid)
        if cur_pid > 0 and cur_pid != cached_window_pid:
            # PID mismatch: window ID reused by OS for another process
            return ""

    windows_token = info.get("windows_window_token")
    if windows_token:
        return wid if get_windows_window_token(wid) == windows_token else ""

    x11_token = info.get("x11_window_token")
    if x11_token:
        # Terminal titles change during agent turns. The X property identifies
        # this particular window even if its numeric ID is later reused.
        return wid if get_x11_window_token(wid) == x11_token else ""

    # Legacy and heuristic entries still require title verification.
    cur_title = ""
    cached_fingerprint = info.get("title_fingerprint", "")
    if cached_fingerprint:
        cur_title = find_window_title(wid)
        if cur_title and not titles_compatible(cached_fingerprint, cur_title):
            return ""

    cached_hint = (info.get("project_hint") or "").strip().lower()
    if cached_hint:
        title = cur_title or find_window_title(wid)
        hint_matched_capture = (
            not cached_fingerprint
            or title_matches_project_hint(cached_fingerprint, cached_hint)
            or cached_hint in cached_fingerprint.lower()
        )
        if hint_matched_capture and title and not title_matches_project_hint(title, cached_hint) and cached_hint not in title.lower():
            if not (is_remote_x11_session() and find_remote_ssh_windows([(wid, title, 0)], cached_hint)):
                return ""

    return wid


def is_duplicate_notification(app_name, title, message, dedupe_seconds=2, source_identity=""):
    """Checks and sets deduplication state to prevent notification spam with process-safe lock."""
    if dedupe_seconds <= 0:
        return False
    import hashlib
    # Include the resolved source identity so equal messages from two windows do
    # not suppress each other.
    key_raw = f"{source_identity}|{app_name}|{title}|{message}"
    key = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()
    now = time.time()
    with file_lock(DEDUPE_LOCK_FILE, timeout=1.0):
        dedupe_data = safe_load_json(DEDUPE_CACHE_FILE, default={})
        # Prune expired keys (older than 60s)
        dedupe_data = {k: v for k, v in dedupe_data.items() if isinstance(v, (int, float)) and now - v < 60}
        last_time = dedupe_data.get(key, 0)
        if now - last_time < dedupe_seconds:
            return True
        dedupe_data[key] = now
        atomic_write_json(DEDUPE_CACHE_FILE, dedupe_data)
        return False


def load_notification_queue():
    """Loads all pending notifications currently waiting in queue."""
    if not os.path.exists(QUEUE_CACHE_FILE):
        return {}
    with file_lock(QUEUE_LOCK_FILE, timeout=1.0):
        queue = safe_load_json(QUEUE_CACHE_FILE, default={})
        # Pending items persist until their source window is focused or the user
        # explicitly closes them.
        active_queue = {k: v for k, v in queue.items() if isinstance(v, dict)}
        return active_queue


def record_notification_trace(stage, **identity):
    """Keep a bounded local identity trace without message bodies or prompts."""
    path = os.path.join(RUNTIME_DIR, "notification_trace.json")
    try:
        with file_lock(path + ".lock", timeout=0.2) as acquired:
            if not acquired:
                return
            events = safe_load_json(path, default=[])
            if not isinstance(events, list):
                events = []
            events.append({"time": time.time(), "pid": os.getpid(), "stage": stage, **identity})
            atomic_write_json(path, events[-200:])
    except Exception:
        pass


def is_duplicate_event(event_id):
    """Accept a completed agent turn once, even after its popup was closed."""
    if not event_id:
        return False
    path = os.path.join(RUNTIME_DIR, "notification_events.json")
    now = time.time()
    with file_lock(path + ".lock", timeout=1.0) as acquired:
        if not acquired:
            raise TimeoutError("Could not acquire notification event lock")
        events = safe_load_json(path, default={})
        events = {k: v for k, v in events.items()
                  if isinstance(v, (int, float)) and now - v < 86400}
        if event_id in events:
            return True
        events[event_id] = now
        events = dict(sorted(events.items(), key=lambda pair: pair[1])[-1024:])
        atomic_write_json(path, events)
        return False


def get_next_generation():
    """Generates a strictly increasing generation ID for notifications."""
    gen_file = os.path.join(RUNTIME_DIR, "ai_agent_notifier_generation.txt")
    lock_file = os.path.join(RUNTIME_DIR, "ai_agent_notifier_generation.lock")
    with file_lock(lock_file, timeout=1.0):
        try:
            if os.path.exists(gen_file):
                with open(gen_file, "r") as f:
                    val = int(f.read().strip() or "0")
            else:
                val = 0
        except Exception:
            val = 0
        val += 1
        try:
            with open(gen_file, "w") as f:
                f.write(str(val))
        except Exception:
            pass
        return val


def save_to_queue(key, notif_item):
    """Saves or updates a pending notification item in the persistent queue atomically, coalescing duplicates."""
    if not key or not notif_item:
        return
    with file_lock(QUEUE_LOCK_FILE, timeout=1.5) as acquired:
        if not acquired or not notifications_enabled():
            return 0
        queue = safe_load_json(QUEUE_CACHE_FILE, default={})
        active_queue = {}
        target_sess = str(notif_item.get("session_id") or "").strip()
        target_window = str(notif_item.get("target_window_id") or "").strip()
        for k, v in queue.items():
            if isinstance(v, dict):
                existing_window = str(v.get("target_window_id") or "").strip()
                if existing_window == "wayland:gnome-terminal":
                    existing_window = ""
                existing_session = str(v.get("session_id") or "").strip()
                # A resolved window replaces the earlier unresolved entry for
                # the same session; otherwise it would reappear beneath it.
                same_window = target_window and existing_window == target_window
                same_unresolved_session = (
                    not existing_window
                    and target_sess
                    and existing_session == target_sess
                )
                if (same_window or same_unresolved_session) and k != key:
                    continue
                active_queue[k] = v

        if "generation" not in notif_item:
            notif_item["generation"] = get_next_generation()
        if "status" not in notif_item:
            notif_item["status"] = "queued"

        active_queue[key] = notif_item
        atomic_write_json(QUEUE_CACHE_FILE, active_queue)
        return int(notif_item.get("generation", 0) or 0)


def is_current_queue_generation(key, generation, require_newest=False):
    """Checks that a popup still represents the current queue generation."""
    if not key:
        return False
    queue = load_notification_queue()
    current = queue.get(key)
    if not isinstance(current, dict):
        return False
    if int(current.get("generation", 0) or 0) != int(generation or 0):
        return False
    if require_newest:
        current_order = (
            int(current.get("generation", 0) or 0),
            float(current.get("created_at", 0) or 0),
        )
        for item in queue.values():
            if not isinstance(item, dict) or item.get("dismissed", False):
                continue
            item_order = (
                int(item.get("generation", 0) or 0),
                float(item.get("created_at", 0) or 0),
            )
            if item_order > current_order:
                return False
    return True


def claim_popup(key, generation):
    """Atomically lets only the newest pending generation own the overlay."""
    if not key:
        return False
    with file_lock(QUEUE_LOCK_FILE, timeout=1.5) as acquired:
        if not acquired or not notifications_enabled():
            return False
        queue = safe_load_json(QUEUE_CACHE_FILE, default={})
        current = queue.get(key)
        if not isinstance(current, dict) or current.get("dismissed", False):
            return False
        current_generation = int(current.get("generation", 0) or 0)
        if current_generation != int(generation or 0):
            return False
        current_order = (
            current_generation,
            float(current.get("created_at", 0) or 0),
        )
        for item in queue.values():
            if not isinstance(item, dict) or item.get("dismissed", False):
                continue
            item_order = (
                int(item.get("generation", 0) or 0),
                float(item.get("created_at", 0) or 0),
            )
            if item_order > current_order:
                return False

        # Claim and replacement happen under the queue transaction. A stale
        # process therefore cannot kill a newer popup after losing the race.
        kill_previous_instance()
        return True


def remove_from_queue(key, generation=None):
    """Removes a resolved notification unless a newer generation replaced it."""
    if not key:
        return
    with file_lock(QUEUE_LOCK_FILE, timeout=1.5) as acquired:
        if not acquired:
            raise TimeoutError("Could not acquire the notification queue lock")
        queue = safe_load_json(QUEUE_CACHE_FILE, default={})
        current = queue.get(key)
        generation_matches = (
            generation is None
            or not isinstance(current, dict)
            or int(current.get("generation", 0) or 0) == int(generation)
        )
        if key in queue and generation_matches:
            del queue[key]
            if not atomic_write_json(QUEUE_CACHE_FILE, queue):
                raise OSError("Could not persist the dismissed notification")


def complete_popup_dismissal(queue_key, generation):
    """Persist a closed popup after the UI loop exits, then restore the stack."""
    for attempt in range(3):
        try:
            remove_from_queue(queue_key, generation=generation)
            pop_next_notification_async(exclude_key=queue_key)
            return True
        except TimeoutError as exc:
            if attempt == 2:
                print(f"Could not finish closing notification: {exc}", file=sys.stderr)
        except Exception as exc:
            print(f"Could not finish closing notification: {exc}", file=sys.stderr)
            return False
    return False


def remove_notifications_for_active_window(active_window_id):
    """Resolves every pending item belonging to the exact active window."""
    active = str(active_window_id or "").strip()
    if not active:
        return set()
    resolved_keys = set()
    for key, item in load_notification_queue().items():
        if not isinstance(item, dict):
            continue
        target = str(item.get("target_window_id") or "").strip()
        if not target and item.get("session_id"):
            target = str(get_session_window(item.get("session_id")) or "").strip()
        if target != active:
            continue
        remove_from_queue(key, generation=item.get("generation"))
        resolved_keys.add(key)
    return resolved_keys


def dismiss_source_notifications(session_id="", window_id="", caller_pid=0, project_hint=""):
    """Dismiss a source by its stored identity without killing another window's popup."""
    target = str(window_id or get_session_window(session_id) or "").strip()
    fallback_key = get_queue_key(session_id, window_id, caller_pid, project_hint)
    with file_lock(QUEUE_LOCK_FILE, timeout=1.5):
        queue = safe_load_json(QUEUE_CACHE_FILE, default={})
        pending = {k: v for k, v in queue.items() if isinstance(v, dict)}
        newest = max(pending, key=lambda k: int(pending[k].get("generation", 0) or 0), default=None)
        removed = {
            key for key, item in pending.items()
            if (session_id and item.get("session_id") == session_id)
            or (target and item.get("target_window_id") == target)
            or key == fallback_key
        }
        for key in removed:
            queue.pop(key, None)
        atomic_write_json(QUEUE_CACHE_FILE, queue)
        if newest in removed:
            kill_previous_instance()
    if newest in removed:
        pop_next_notification_async()
    return removed


def mark_queue_item_dismissed(key):
    """Marks a notification as dismissed from screen so it is not re-popped automatically, but remains accessible for focus."""
    if not key:
        return
    with file_lock(QUEUE_LOCK_FILE, timeout=1.5):
        queue = safe_load_json(QUEUE_CACHE_FILE, default={})
        if key in queue and isinstance(queue[key], dict):
            queue[key]["dismissed"] = True
            atomic_write_json(QUEUE_CACHE_FILE, queue)


def pop_next_notification_async(exclude_key=""):
    """Launches the newest pending window notification without consuming it."""
    with file_lock(QUEUE_LOCK_FILE, timeout=1.5) as acquired:
        if not acquired or not notifications_enabled():
            return
        queue = safe_load_json(QUEUE_CACHE_FILE, default={})
        pending = []
        for k, v in list(queue.items()):
            if isinstance(v, dict):
                if not v.get("dismissed", False) and k != exclude_key:
                    pending.append((v.get("created_at", 0), k, v))
        pending.sort(
            key=lambda x: (int(x[2].get("generation", 0) or 0), x[0]),
            reverse=True,
        )

        if not pending:
            atomic_write_json(QUEUE_CACHE_FILE, queue)
            return

        _, next_key, item = pending[0]
        # The visible item stays pending until its exact window becomes active,
        # the user focuses it successfully, or the user explicitly closes it.
        atomic_write_json(QUEUE_CACHE_FILE, queue)

        app_name = item.get("app_name", "AI Agent")
        title = item.get("title", "Thông báo")
        message = item.get("message", "")
        questions_json = item.get("questions_json", "")
        urgency = item.get("urgency", "normal")
        event_type = item.get("event_type", "info")
        sound = item.get("sound", "")
        target_wid = item.get("target_window_id", "")
        caller_pid = item.get("caller_pid", 0)
        project_hint = item.get("project_hint", "")
        session_id = item.get("session_id", "")
        timeout = item.get("timeout", 0)
        generation = int(item.get("generation", 0) or 0)

        cmd = [
            PYTHON3,
            __file__,
            f"--app-name={app_name}",
            f"--title={title}",
            f"--message={message}",
            f"--urgency={urgency}",
            f"--event-type={event_type}",
            f"--window-id={target_wid}",
            f"--caller-pid={caller_pid}",
            f"--project-hint={project_hint}",
            f"--session-id={session_id}",
            f"--timeout={timeout}",
            f"--generation={generation}",
            f"--queue-key={next_key}",
            "--from-queue",
        ]
        if sound:
            cmd.append(f"--sound={sound}")
        if questions_json:
            cmd.append(f"--questions-json={questions_json}")

        try:
            creationflags = 0x08000000 if IS_WINDOWS else 0
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                creationflags=creationflags,
            )
        except Exception:
            pass


def dispatch_webhooks_async(app_name, title, message):
    """Dispatches webhooks asynchronously to external channels if configured."""
    if not notifications_enabled() or not os.path.exists(CONFIG_FILE):
        return
    try:
        with open(CONFIG_FILE, "r") as f:
            cfg = json.load(f)
        webhooks = cfg.get("webhooks", {})
        if not webhooks or not isinstance(webhooks, dict):
            return

        import threading
        import urllib.parse
        import urllib.request

        def send_all():
            payload_text = f"[{app_name}] {title}\n{message}"
            for name, url in webhooks.items():
                if not notifications_enabled():
                    return
                if not url or not str(url).startswith("http"):
                    continue
                try:
                    headers = {"Content-Type": "application/json"}
                    if "feishu" in name.lower() or "lark" in name.lower():
                        data = json.dumps({"msg_type": "text", "content": {"text": payload_text}}).encode()
                    elif "dingtalk" in name.lower():
                        data = json.dumps({"msgtype": "text", "text": {"content": payload_text}}).encode()
                    elif "slack" in name.lower() or "discord" in name.lower():
                        data = json.dumps({"text": payload_text}).encode()
                    elif "bark" in name.lower():
                        req = urllib.request.Request(f"{url.rstrip('/')}/{urllib.parse.quote(title)}/{urllib.parse.quote(message)}")
                        urllib.request.urlopen(req, timeout=3)
                        continue
                    elif "ntfy" in name.lower():
                        req = urllib.request.Request(url, data=message.encode("utf-8"), headers={"Title": title, "Priority": "urgent"})
                        urllib.request.urlopen(req, timeout=3)
                        continue
                    else:
                        data = json.dumps({"title": title, "message": message, "app": app_name}).encode()
                    req = urllib.request.Request(url, data=data, headers=headers)
                    urllib.request.urlopen(req, timeout=3)
                except Exception:
                    pass

        threading.Thread(target=send_all, daemon=True).start()
    except Exception:
        pass


def kill_previous_instance():
    """Ensure new notification replaces any active popup to prevent stacking, verifying process identity."""
    if os.path.exists(PID_FILE):
        try:
            with open(PID_FILE, "r") as f:
                content = f.read().strip()
                old_pid = int(content) if content.isdigit() else 0
            if old_pid != os.getpid() and old_pid > 1:
                try:
                    if IS_WINDOWS:
                        tree = get_windows_process_tree()
                        if old_pid in tree:
                            exe_name = tree[old_pid][1].lower()
                            if "python" in exe_name:
                                os.kill(old_pid, signal.SIGTERM)
                    else:
                        cmdline_path = f"/proc/{old_pid}/cmdline"
                        if os.path.exists(cmdline_path):
                            with open(cmdline_path, "rb") as cf:
                                cmdline = cf.read().decode(errors="ignore")
                            if "multi-desktop-notify" in cmdline:
                                os.kill(old_pid, signal.SIGTERM)
                except OSError:
                    pass
        except Exception:
            pass
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(PID_FILE, flags, 0o600)
        with open(fd, "w") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass


def clean_text(value, limit=300):
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def play_sound_async(sound_path=""):
    """Plays notification sound asynchronously on Windows or Linux."""
    if not notifications_enabled():
        return
    if IS_WINDOWS:
        try:
            import winsound
            import threading
            def play_win():
                if not notifications_enabled():
                    return
                try:
                    if sound_path and os.path.isfile(sound_path) and sound_path.lower().endswith(".wav"):
                        winsound.PlaySound(sound_path, winsound.SND_FILENAME | winsound.SND_ASYNC)
                    else:
                        winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass
            threading.Thread(target=play_win, daemon=True).start()
            return
        except Exception:
            pass

    if not sound_path or not os.path.isfile(sound_path):
        return

    players = ["/usr/bin/paplay", "/usr/bin/pw-play", "/usr/bin/canberra-gtk-play", "/usr/bin/aplay"]
    for player in players:
        if os.access(player, os.X_OK):
            try:
                cmd = [player, sound_path] if player != "/usr/bin/canberra-gtk-play" else [player, "-f", sound_path]
                subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except Exception:
                pass


def send_windows_toast_async(app_name, title, message):
    """Sends a native Windows 10/11 Toast notification via PowerShell in the background."""
    if not IS_WINDOWS or not notifications_enabled():
        return

    import threading
    def worker():
        if not notifications_enabled():
            return
        try:
            ps_title = title.replace("`", "``").replace('"', '`"').replace("$", "`$")
            ps_msg = message.replace("`", "``").replace('"', '`"').replace("$", "`$")
            ps_app = app_name.replace("`", "``").replace('"', '`"').replace("$", "`$")

            ps_code = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$textNodes = $template.GetElementsByTagName("text")
$textNodes.Item(0).AppendChild($template.CreateTextNode("{ps_app}: {ps_title}")) > $null
$textNodes.Item(1).AppendChild($template.CreateTextNode("{ps_msg}")) > $null
$toast = [Windows.UI.Notifications.ToastNotification]::new($template)
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("AI Agent Notifier")
$notifier.Show($toast)
"""
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            creationflags = 0x08000000  # CREATE_NO_WINDOW

            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_code],
                startupinfo=startupinfo,
                creationflags=creationflags,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5
            )
        except Exception:
            pass

    t = threading.Thread(target=worker, daemon=True)
    t.start()


def fallback_summary(app_name, title):
    """Summary for a plain system notification.

    notify-send carries the agent name in --app-name, so repeating it in the
    text would read as "[Claude Code] Claude Code: ...". Tags already in the
    title, such as the [host] the SSH relay adds, are kept.
    """
    text = " ".join(str(title or "").split())
    name = " ".join(str(app_name or "").split())
    if not name:
        return text or "Notification"
    tags = ""
    while text.startswith("["):
        end = text.find("]")
        if end < 0:
            break
        tags += text[:end + 1] + " "
        text = text[end + 1:].lstrip()
    if text.lower().startswith(name.lower()):
        rest = text[len(name):].lstrip(" :-\u2013\u2014")
        if rest:
            text = rest
    return (tags + text).strip() or name


def send_fallback_notify(app_name, title, message, urgency="normal", timeout=0):
    """Fallback standard desktop notification using notify-send (Linux) or Toast (Windows)."""
    if not notifications_enabled():
        return
    if IS_WINDOWS:
        send_windows_toast_async(app_name, title, message)
        return
    try:
        cmd = ["notify-send", fallback_summary(app_name, title), message,
               "-u", urgency, "-a", str(app_name or "AI Agent")]
        if timeout > 0:
            cmd.extend(["-t", str(timeout * 1000)])
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Cross-Platform Window Management & Inspection
# ---------------------------------------------------------------------------
def is_valid_toplevel_window(wid):
    """Checks if WID is a valid managed top-level window."""
    if not wid:
        return False
    wid_str = str(wid).strip()
    if wid_str.startswith("gnome:"):
        return True
    if not wid_str.isdigit():
        return False

    if IS_WINDOWS:
        try:
            hwnd = int(wid_str)
            return bool(ctypes.windll.user32.IsWindow(hwnd) and ctypes.windll.user32.IsWindowVisible(hwnd))
        except Exception:
            return False

    snap = fast_x11_snapshot()
    if snap is not None:
        return wid_str in snap.get("windows", {})

    try:
        out = subprocess.check_output(
            ["xprop", "-id", wid_str, "_NET_WM_STATE"],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        ).decode()
        return "_NET_WM_STATE" in out and "not found" not in out
    except Exception:
        return False


def find_window_title(wid):
    """Returns the lowercased window title for a window ID."""
    if not wid:
        return ""
    wid_str = str(wid).strip()
    if not wid_str.isdigit():
        return ""

    if IS_WINDOWS:
        try:
            hwnd = int(wid_str)
            length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
            if length == 0:
                return ""
            buf = ctypes.create_unicode_buffer(length + 1)
            ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
            return buf.value.strip().lower()
        except Exception:
            return ""

    snap = fast_x11_snapshot()
    if snap is not None:
        info = snap.get("windows", {}).get(wid_str)
        return str((info or {}).get("title") or "").strip().lower()

    try:
        return subprocess.check_output(
            ["xdotool", "getwindowname", wid_str],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        ).decode().strip().lower()
    except Exception:
        from notifier_backends.linux.x11.window_system import get_window_title
        return get_window_title(wid_str, timeout=WINDOW_QUERY_TIMEOUT).strip().lower()


def get_process_ancestors(pid):
    """Traverses process tree upwards and returns set of ancestor process IDs."""
    ancestors = set()
    curr = int(pid or 0)
    if curr <= 0:
        return ancestors
    visited = set()

    if IS_WINDOWS:
        tree = get_windows_process_tree()
        while curr in tree and curr not in visited and curr > 0:
            visited.add(curr)
            ancestors.add(curr)
            ppid, _ = tree[curr]
            if ppid == curr or ppid <= 0:
                break
            curr = ppid
        return ancestors

    while curr > 1 and curr not in visited:
        visited.add(curr)
        ancestors.add(curr)
        try:
            with open(f"/proc/{curr}/stat", "r") as f:
                content = f.read()
                comm_end = content.rfind(")")
                if comm_end != -1:
                    rest = content[comm_end + 1:].split()
                    curr = int(rest[1])
                else:
                    break
        except Exception:
            break
    return ancestors


def get_window_pid(wid):
    """Returns the process ID owning the given window ID, or 0 if unavailable."""
    if not wid or not str(wid).strip().isdigit():
        return 0
    wid_str = str(wid).strip()
    if IS_WINDOWS:
        try:
            hwnd = int(wid_str)
            pid = wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return int(pid.value or 0)
        except Exception:
            return 0
    snap = fast_x11_snapshot()
    if snap is not None:
        info = snap.get("windows", {}).get(wid_str)
        return int((info or {}).get("pid") or 0)
    try:
        wpid_str = subprocess.check_output(
            ["xdotool", "getwindowpid", wid_str],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        ).decode().strip()
        if wpid_str.isdigit():
            return int(wpid_str)
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["xprop", "-id", wid_str, "_NET_WM_PID"],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        ).decode()
        if "=" in out:
            val = out.split("=")[1].strip()
            if val.isdigit():
                return int(val)
    except Exception:
        pass
    return 0


def is_pid_in_ancestry(target_pid, start_pid=0):
    """Checks whether target_pid exists in the ancestor process chain of start_pid."""
    t_pid = int(target_pid or 0)
    s_pid = int(start_pid or 0)
    if t_pid <= 1 or s_pid <= 1:
        return False
    if t_pid == s_pid:
        return True
    ancestors = get_process_ancestors(s_pid)
    return t_pid in ancestors


def is_gnome_terminal_in_ancestry(start_pid):
    """Checks if gnome-terminal-server exists in the ancestor process chain of start_pid."""
    curr = int(start_pid or 0)
    if curr <= 1 or IS_WINDOWS:
        return False
    visited = set()
    while curr > 1 and curr not in visited:
        visited.add(curr)
        try:
            with open(f"/proc/{curr}/comm", "r") as f:
                comm = f.read().strip().lower()
                if "gnome-terminal" in comm:
                    return True
        except Exception:
            pass
        try:
            with open(f"/proc/{curr}/cmdline", "r") as f:
                cmdline = f.read().lower()
                if "gnome-terminal" in cmdline:
                    return True
        except Exception:
            pass
        try:
            with open(f"/proc/{curr}/stat", "r") as f:
                curr = int(f.read().split()[3])
        except Exception:
            break
    return False


def activate_gnome_terminal_via_dbus():
    """Activates and raises GNOME Terminal via D-Bus session bus on GNOME Wayland."""
    try:
        res = subprocess.run(
            [
                "gdbus", "call", "--session",
                "--dest", "org.gnome.Terminal",
                "--object-path", "/org/gnome/Terminal",
                "--method", "org.gtk.Application.Activate",
                "{}"
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            check=False
        )
        return res.returncode == 0
    except Exception:
        return False


def call_gnome_window_adapter(method_name, arguments, timeout=1.0):
    """Calls the GNOME Shell window adapter and returns its completed process."""
    if IS_WINDOWS or not is_wayland_session():
        return None
    try:
        return subprocess.run(
            [
                "gdbus", "call", "--session",
                "--dest", "io.github.sonnx24042005.AiAgentNotifier",
                "--object-path", "/io/github/sonnx24042005/AiAgentNotifier",
                "--method", f"io.github.sonnx24042005.AiAgentNotifier.{method_name}",
                *arguments,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception:
        return None


def capture_wayland_active_window(caller_pid=0, project_hint="", app_hint=""):
    """Captures the focused GNOME Wayland window as a compositor-stable token."""
    result = call_gnome_window_adapter(
        "CaptureActiveWindow",
        [
            str(max(int(caller_pid or 0), 0)),
            str(project_hint or "")[:300],
            str(app_hint or "")[:100],
        ],
    )
    if result is None or result.returncode != 0:
        return ""
    match = re.search(r"['\"](gnome:[A-Za-z0-9-]+:\d+)['\"]", result.stdout or "")
    return match.group(1) if match else ""


def get_window_wm_class(wid):
    """Returns the window class tuple (instance, class_name) in lowercase."""
    if not wid or not str(wid).strip().isdigit():
        return ("", "")

    if IS_WINDOWS:
        try:
            hwnd = int(str(wid).strip())
            class_buf = ctypes.create_unicode_buffer(256)
            ctypes.windll.user32.GetClassNameW(hwnd, class_buf, 256)
            cls_name = class_buf.value.strip().lower()
            return (cls_name, cls_name)
        except Exception:
            return ("", "")

    snap = fast_x11_snapshot()
    if snap is not None:
        info = snap.get("windows", {}).get(str(wid).strip())
        if info:
            wm_cls = info.get("wm_class") or ["", ""]
            if len(wm_cls) >= 2:
                return (str(wm_cls[0]).lower(), str(wm_cls[1]).lower())
            if len(wm_cls) == 1:
                return (str(wm_cls[0]).lower(), str(wm_cls[0]).lower())
        return ("", "")

    try:
        out = subprocess.check_output(
            ["xprop", "-id", str(wid).strip(), "WM_CLASS"],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        ).decode()
        matches = re.findall(r'"([^"]*)"', out)
        if len(matches) >= 2:
            return (matches[0].lower(), matches[1].lower())
        elif len(matches) == 1:
            return (matches[0].lower(), matches[0].lower())
    except Exception:
        pass
    return ("", "")


def is_developer_window(wid):
    """Checks whether a window belongs to a known developer host (IDE, editor, or terminal)."""
    if str(wid).strip().startswith("gnome:"):
        return True
    if not is_valid_toplevel_window(wid):
        return False

    inst, cls = get_window_wm_class(wid)
    if inst or cls:
        if any(ex in inst or ex in cls for ex in EXCLUDED_CLASSES):
            return False
        if any(dev in inst or dev in cls for dev in DEVELOPER_CLASSES):
            return True

    title = find_window_title(wid)
    if any(app in title for app in ["visual studio code", "code", "terminal", "powershell", "alacritty", "kitty", "tmux", "bash", "zsh", "cursor", "windsurf"]):
        return True

    if IS_WINDOWS:
        try:
            hwnd = int(str(wid).strip())
            pid = wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            tree = get_windows_process_tree()
            exe = tree.get(pid.value, (0, ""))[1].lower()
            if any(dev_exe in exe for dev_exe in WIN_DEVELOPER_EXES):
                return True
        except Exception:
            pass

    return False


def get_all_managed_windows():
    """Enumerates all top-level developer application windows."""
    results = []
    if IS_WINDOWS:
        try:
            tree = get_windows_process_tree()
            def enum_proc(hwnd, lParam):
                if not ctypes.windll.user32.IsWindowVisible(hwnd):
                    return True
                length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
                if length == 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if not title:
                    return True

                pid = wintypes.DWORD()
                ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                wpid = pid.value

                class_buf = ctypes.create_unicode_buffer(256)
                ctypes.windll.user32.GetClassNameW(hwnd, class_buf, 256)
                cls_name = class_buf.value.strip().lower()

                exe_name = tree.get(wpid, (0, ""))[1].lower()

                is_dev = False
                if any(dev_exe in exe_name for dev_exe in WIN_DEVELOPER_EXES):
                    is_dev = True
                elif any(dev_cls in cls_name for dev_cls in DEVELOPER_CLASSES):
                    is_dev = True
                elif any(app in title.lower() for app in ["visual studio code", "code", "terminal", "powershell", "alacritty", "cursor"]):
                    is_dev = True

                if is_dev:
                    results.append((str(hwnd), title, wpid))
                return True

            EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
            ctypes.windll.user32.EnumWindows(EnumWindowsProc(enum_proc), 0)
        except Exception:
            pass
        return results

    snap = fast_x11_snapshot()
    if snap is not None:
        for wid_str, info in snap.get("windows", {}).items():
            title = str(info.get("title") or "").strip()
            if not title:
                continue
            inst_cls = info.get("wm_class") or ["", ""]
            inst = str(inst_cls[0] if len(inst_cls) > 0 else "").lower()
            cls = str(inst_cls[1] if len(inst_cls) > 1 else inst).lower()
            is_dev = False
            if inst or cls:
                if any(ex in inst or ex in cls for ex in EXCLUDED_CLASSES):
                    continue
                if any(dev in inst or dev in cls for dev in DEVELOPER_CLASSES):
                    is_dev = True
            if not is_dev:
                low_t = title.lower()
                if any(app in low_t for app in ["visual studio code", "code", "terminal", "powershell", "alacritty", "kitty", "tmux", "bash", "zsh", "cursor", "windsurf"]):
                    is_dev = True
            if is_dev:
                results.append((wid_str, title, int(info.get("pid") or 0)))
        return results

    try:
        out = subprocess.check_output(
            ["xdotool", "search", "--onlyvisible", ""],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        ).decode()
        window_ids = out.splitlines()
    except Exception:
        from notifier_backends.linux.x11.window_system import get_client_windows
        window_ids = get_client_windows(timeout=WINDOW_QUERY_TIMEOUT)
    for wid in window_ids:
        wid = wid.strip()
        if not wid or not is_valid_toplevel_window(wid) or not is_developer_window(wid):
            continue
        name = find_window_title(wid)
        if name:
            results.append((wid, name, get_window_pid(wid)))
    return results


def find_windows_console_window(caller_pid):
    """Resolve the agent's console owner, including delegated Windows Terminal.

    AttachConsole changes process console state, so perform it only in a short
    lived helper. Never detach the notifier or hook from its own console.
    """
    if not IS_WINDOWS or int(caller_pid or 0) <= 1:
        return ""
    tree = get_windows_process_tree()
    candidates = []
    pid = int(caller_pid)
    visited = set()
    # Skip hook launchers: they may own a transient PowerShell console.
    while pid in tree and pid not in visited:
        visited.add(pid)
        parent, exe = tree[pid]
        if exe.lower() in ("codex.exe", "agy.exe", "claude.exe"):
            candidates.append(pid)
        pid = parent
    if not candidates:
        return ""
    source = r'''
import ctypes, json, sys
from ctypes import wintypes
k, u = ctypes.windll.kernel32, ctypes.windll.user32
k.GetConsoleWindow.restype = wintypes.HWND
k.AttachConsole.argtypes = [wintypes.DWORD]
u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
u.GetAncestor.restype = wintypes.HWND
u.IsWindowVisible.argtypes = [wintypes.HWND]
result = ""
for pid in json.loads(sys.argv[1]):
    k.FreeConsole()
    if not k.AttachConsole(pid):
        continue
    try:
        console = k.GetConsoleWindow()
        owner = u.GetAncestor(console, 3) if console else 0
        if owner and u.IsWindowVisible(owner):
            result = str(owner)
            break
    finally:
        k.FreeConsole()
print(result)
'''
    try:
        result = subprocess.run(
            [PYTHON3, "-c", source, json.dumps(candidates)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            creationflags=0x08000000, timeout=2, check=False,
        )
        wid = result.stdout.strip()
        if result.returncode == 0 and wid.isdigit() and is_valid_toplevel_window(wid) and is_developer_window(wid):
            return wid
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _read_proc_environ(pid):
    """Linux: returns the environment of a process owned by this user."""
    try:
        with open(f"/proc/{int(pid)}/environ", "rb") as f:
            raw = f.read()
    except (OSError, ValueError):
        return {}
    env = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _get_parent_pid(pid):
    try:
        with open(f"/proc/{int(pid)}/stat", "r") as f:
            content = f.read()
        return int(content[content.rfind(")") + 2:].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def _tmux_cmd(socket_path, *args, timeout=1.0):
    try:
        res = subprocess.run(
            ["tmux", "-S", socket_path, *args],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
    except Exception:
        return None
    if res.returncode != 0:
        return None
    return res.stdout


def _is_codex_daemon(pid):
    """A shared app-server inherits the first terminal's tmux environment."""
    if not pid or not sys.platform.startswith("linux"):
        return False
    try:
        proc = Path("/proc") / str(int(pid))
        if (proc / "comm").read_text().strip() != "codex":
            return False
        args = (proc / "cmdline").read_bytes().split(b"\0")
        return args[1:2] == [b"app-server"] and b"--managed-daemon" in args
    except (OSError, ValueError):
        return False


def _codex_terminal_pid(project_hint, session_id, active_wid=""):
    """Resolve a shared daemon's hook to a foreground Codex client on this desktop."""
    candidates = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != os.getuid() or (proc / "comm").read_text().strip() != "codex":
                continue
            fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            # Only foreground process groups with a controlling terminal.
            if fields[4] == "0" or fields[2] != fields[5]:
                continue
            if project_hint and (proc / "cwd").readlink().name != project_hint:
                continue
            candidates.append(int(proc.name))
        except (OSError, ValueError, IndexError):
            continue
    if len(candidates) == 1:
        return candidates[0]
    if active_wid and candidates:
        owner = get_window_pid(active_wid)
        matches = []
        for pid in candidates:
            context = get_tmux_context(pid)
            if context:
                if find_tmux_client_window(context, preferred_wid=active_wid) == active_wid:
                    matches.append(pid)
            elif owner in get_process_ancestors(pid):
                matches.append(pid)
        if len(matches) == 1:
            return matches[0]
    cached = get_session_window_info(session_id) or {}
    previous = cached.get("caller_pid")
    return previous if previous in candidates else 0


def get_tmux_context(caller_pid):
    """Linux: describes the tmux pane hosting caller_pid, or None outside tmux.

    Agents started inside tmux descend from the tmux server, not from the
    terminal window showing them, so the PID tree alone never reaches a window.
    """
    if IS_WINDOWS or _is_codex_daemon(caller_pid):
        return None
    curr = int(caller_pid or 0)
    visited = set()
    socket_path = pane = ""
    while curr > 1 and curr not in visited and len(visited) < 64:
        visited.add(curr)
        env = _read_proc_environ(curr)
        if env.get("TMUX") and env.get("TMUX_PANE"):
            socket_path = env["TMUX"].split(",", 1)[0]
            pane = env["TMUX_PANE"]
            break
        curr = _get_parent_pid(curr)
    if not socket_path or not pane or not os.path.exists(socket_path):
        return None
    out = _tmux_cmd(socket_path, "display-message", "-p", "-t", pane, "#{session_name}")
    if out is None or not out.strip():
        return None
    session = out.strip()
    clients = []
    out = _tmux_cmd(socket_path, "list-clients", "-t", session, "-F", "#{client_pid} #{client_activity}") or ""
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0].isdigit():
            activity = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            clients.append((int(parts[0]), activity))
    clients.sort(key=lambda c: c[1], reverse=True)
    return {"socket": socket_path, "pane": pane, "session": session, "clients": [c[0] for c in clients]}


def find_tmux_client_window(tmux_ctx, managed_windows=None, preferred_wid=""):
    """Linux X11: the window of the most recently active local client attached to the agent's tmux session."""
    if not tmux_ctx or not tmux_ctx.get("clients"):
        return ""
    if managed_windows is None:
        managed_windows = get_all_managed_windows()
    for client_pid in tmux_ctx["clients"]:
        # The terminal hosting the client is its nearest ancestor owning a
        # window; farther ancestors may be the terminal that launched it.
        curr, visited = client_pid, set()
        while curr > 1 and curr not in visited and len(visited) < 64:
            visited.add(curr)
            matches = [(wid, name) for wid, name, wpid in managed_windows if wpid == curr]
            if len(matches) == 1:
                return matches[0][0]
            if matches:
                # Editors can host multiple terminals under one GUI process.
                # A session named "fp" must never match "fps".
                session = re.escape(tmux_ctx["session"])
                titled = [wid for wid, name in matches
                          if re.search(rf"(?<![\w.-]){session}(?![\w.-])", str(name))]
                if len(titled) == 1:
                    return titled[0]
                try:
                    project = Path(f"/proc/{client_pid}/cwd").readlink().name
                except OSError:
                    project = ""
                by_project = [wid for wid, name in matches
                              if project and re.search(rf"(?<![\w.-]){re.escape(project)}(?![\w.-])",
                                                       str(name), re.IGNORECASE)]
                if len(by_project) == 1:
                    return by_project[0]
                if any(wid == preferred_wid for wid, _ in matches):
                    return preferred_wid
                break
            curr = _get_parent_pid(curr)
    return ""


def select_tmux_pane(tmux_ctx):
    """Shows the agent's pane in its tmux session before focusing the terminal."""
    if not tmux_ctx:
        return
    _tmux_cmd(tmux_ctx["socket"], "select-window", "-t", tmux_ctx["pane"])
    _tmux_cmd(tmux_ctx["socket"], "select-pane", "-t", tmux_ctx["pane"])


def open_terminal_for_tmux(tmux_ctx, wait_timeout=4.0):
    """Opens a terminal attached to a detached tmux session; returns its window ID or ""."""
    if not tmux_ctx:
        return ""
    select_tmux_pane(tmux_ctx)
    attach = ["tmux", "-S", tmux_ctx["socket"], "attach-session", "-t", tmux_ctx["session"]]
    candidates = []
    preferred = str(os.environ.get("ANOTI_TERMINAL") or "").strip()
    if preferred:
        candidates.append([preferred, "-e", *attach])
    candidates += [
        ["wezterm", "start", "--always-new-process", "--", *attach],
        ["gnome-terminal", "--", *attach],
        ["x-terminal-emulator", "-e", *attach],
    ]
    known = {c for c in tmux_ctx.get("clients", [])}
    for cmd in candidates:
        try:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except (OSError, ValueError):
            continue
        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            time.sleep(0.15)
            ctx = get_tmux_context_for_session(tmux_ctx)
            new_clients = [c for c in ctx.get("clients", []) if c not in known] if ctx else []
            if new_clients:
                wid = find_tmux_client_window(dict(ctx, clients=new_clients))
                if wid:
                    return wid
        return ""
    return ""


def get_tmux_context_for_session(tmux_ctx):
    out = _tmux_cmd(tmux_ctx["socket"], "list-clients", "-t", tmux_ctx["session"], "-F", "#{client_pid}") or ""
    return dict(tmux_ctx, clients=[int(x) for x in out.split() if x.isdigit()])


def find_target_window(window_id_arg="", caller_pid=None, project_hint="", caller_tty="", terminal_screen="", session_id=""):
    """Finds the exact window ID for the application (VS Code or Terminal)
    that triggered the notification based on verified identity.
    """
    # Agents inside tmux: the attached client's terminal is the only correct
    # window; a cached or explicit window may belong to an earlier attachment.
    if not IS_WINDOWS and not is_wayland_session() and not is_remote_x11_session():
        tmux_ctx = get_tmux_context(caller_pid)
        if tmux_ctx:
            preferred = get_session_window(session_id) or str(window_id_arg or "")
            wid = find_tmux_client_window(tmux_ctx, preferred_wid=preferred)
            if wid and session_id:
                save_session_window(session_id, wid, project_hint, int(caller_pid or 0), precision="window")
            return wid

    # A live console ownership chain identifies the exact Terminal window even
    # when its shared UI process is not an ancestor of a delegated cmd.exe.
    console_wid = find_windows_console_window(caller_pid)
    if console_wid:
        if session_id:
            save_session_window(session_id, console_wid, project_hint, caller_pid,
                                precision="authoritative")
        return console_wid

    # 0. Tier 0: Check validated session cache if session_id is provided
    if session_id:
        cached_wid = get_session_window(session_id)
        if cached_wid and is_developer_window(cached_wid):
            return cached_wid

    project_hint = (project_hint or "").strip().lower()
    managed_windows = get_all_managed_windows()
    c_pid = int(caller_pid or 0)

    # 0.5. Remote SSH X11 session: match the local SSH terminal/IDE window hosting this remote host
    if is_remote_x11_session():
        ssh_windows = find_remote_ssh_windows(managed_windows, project_hint=project_hint)
        if len(ssh_windows) == 1:
            wid = ssh_windows[0][0]
            if session_id:
                save_session_window(session_id, wid, project_hint, c_pid, precision="authoritative")
            return wid
        if len(ssh_windows) > 1 and window_id_arg and str(window_id_arg).strip().isdigit():
            wid_arg_str = str(window_id_arg).strip()
            if any(w[0] == wid_arg_str for w in ssh_windows):
                if session_id:
                    save_session_window(session_id, wid_arg_str, project_hint, c_pid, precision="authoritative")
                return wid_arg_str
        if window_id_arg and str(window_id_arg).strip().isdigit():
            wid_arg_str = str(window_id_arg).strip()
            if is_valid_toplevel_window(wid_arg_str) and is_developer_window(wid_arg_str):
                if session_id:
                    save_session_window(session_id, wid_arg_str, project_hint, c_pid, precision="window")
                return wid_arg_str
        # Fall through to Tier 2 (project_hint title matching) while skipping Tier 1 local PID tree

    # 1. Tier 1: Match by PID tree + project_hint
    if c_pid > 1 and not is_remote_x11_session():
        pid_tree = get_process_ancestors(c_pid)
        tree_windows = [(wid, name, wpid) for wid, name, wpid in managed_windows if wpid in pid_tree and is_developer_window(wid)]
        if len(tree_windows) == 1:
            wid = tree_windows[0][0]
            if session_id:
                save_session_window(session_id, wid, project_hint, c_pid, precision="window")
            return wid
        elif len(tree_windows) > 1:
            if project_hint:
                smart_matched = [w for w in tree_windows if title_matches_project_hint(w[1], project_hint)]
                if len(smart_matched) == 1:
                    wid = smart_matched[0][0]
                    if session_id:
                        save_session_window(session_id, wid, project_hint, c_pid, precision="window")
                    return wid
                hint_matched = [w for w in tree_windows if project_hint in w[1].lower()]
                if len(hint_matched) == 1:
                    wid = hint_matched[0][0]
                    if session_id:
                        save_session_window(session_id, wid, project_hint, c_pid, precision="window")
                    return wid
            # Multiple windows in same PID tree and no unique project hint: Ambiguous!
            # If explicit window_id_arg is valid and belongs to tree_windows, use it
            if window_id_arg and str(window_id_arg).strip().isdigit():
                wid_arg_str = str(window_id_arg).strip()
                if any(w[0] == wid_arg_str for w in tree_windows):
                    if session_id:
                        save_session_window(session_id, wid_arg_str, project_hint, c_pid, precision="window")
                    return wid_arg_str
            # Do NOT guess tree_windows[0][0]
            return ""

    # 2. Tier 2: Match project_hint in window title across open developer windows
    if project_hint:
        smart_hint = [(wid, name, wpid) for wid, name, wpid in managed_windows if title_matches_project_hint(name, project_hint)]
        if len(smart_hint) == 1:
            wid = smart_hint[0][0]
            if session_id:
                save_session_window(session_id, wid, project_hint, c_pid, precision="app")
            return wid
        matching_hint = [(wid, name, wpid) for wid, name, wpid in managed_windows if project_hint in name.lower()]
        if len(matching_hint) == 1:
            wid = matching_hint[0][0]
            if session_id:
                save_session_window(session_id, wid, project_hint, c_pid, precision="app")
            return wid
        elif len(matching_hint) > 1:
            # Multiple developer windows match project_hint: Ambiguous! Do not guess
            pass

    # 3. Tier 3: Explicit window_id_arg if valid
    if window_id_arg and str(window_id_arg).strip().isdigit():
        wid = str(window_id_arg).strip()
        if is_valid_toplevel_window(wid) and is_developer_window(wid):
            if c_pid > 1:
                wpid = get_window_pid(wid)
                if wpid > 1 and not is_pid_in_ancestry(wpid, c_pid):
                    # Belongs to a different process outside agent ancestry
                    pass
                else:
                    if session_id:
                        save_session_window(session_id, wid, project_hint, c_pid, precision="window")
                    return wid
            else:
                if session_id:
                    save_session_window(session_id, wid, project_hint, c_pid, precision="app")
                return wid

    # A shared terminal server PID does not identify one of its windows.
    # Native Wayland windows must use the token captured by the compositor.
    return ""


def get_current_active_window():
    """Returns the currently active window ID in decimal format, or empty string."""
    if IS_WINDOWS:
        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if hwnd and ctypes.windll.user32.IsWindow(hwnd):
                return str(hwnd)
        except Exception:
            pass
        return ""

    fast_act = fast_x11_active_window()
    if fast_act is not None:
        return fast_act

    try:
        res = subprocess.check_output(
            ["xdotool", "getactivewindow"],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        )
        wid = res.decode().strip()
        if wid.isdigit():
            return wid
    except Exception:
        pass

    try:
        out = subprocess.check_output(
            ["xprop", "-root", "_NET_ACTIVE_WINDOW"],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        ).decode()
        if "_NET_ACTIVE_WINDOW(WINDOW)" in out and "#" in out:
            hex_val = out.split("#")[-1].strip().split()[0]
            if hex_val.startswith("0x") and hex_val != "0x0":
                return str(int(hex_val, 16))
    except Exception:
        pass

    return ""


def is_wayland_session(environ=None):
    """Returns whether the current Linux desktop session uses Wayland."""
    if IS_WINDOWS:
        return False
    if environ is None:
        environ = os.environ
    return bool(
        environ.get("WAYLAND_DISPLAY")
        or str(environ.get("XDG_SESSION_TYPE", "")).strip().lower() == "wayland"
    )


def get_wayland_active_windows():
    """Returns active top-level windows exposed by AT-SPI on a Wayland session.

    ``None`` means the accessibility API is unavailable. An empty list means the
    API was queried successfully but did not report an active window.
    """
    if not is_wayland_session():
        return None

    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi

        desktop = Atspi.get_desktop(0)
        active_windows = []
        app_count = min(max(desktop.get_child_count(), 0), 128)
        for app_index in range(app_count):
            try:
                app = desktop.get_child_at_index(app_index)
                app_name = str(app.get_name() or "").strip()
                app_pid = int(app.get_process_id() or 0)
                window_count = min(max(app.get_child_count(), 0), 64)
            except Exception:
                continue

            for window_index in range(window_count):
                try:
                    window = app.get_child_at_index(window_index)
                    states = window.get_state_set()
                    if not states.contains(Atspi.StateType.ACTIVE):
                        continue
                    active_windows.append({
                        "app_name": app_name,
                        "pid": app_pid,
                        "title": str(window.get_name() or "").strip(),
                    })
                except Exception:
                    continue
        return active_windows
    except Exception:
        return None


def find_controlling_tty(start_pid):
    """Finds the controlling /dev/pts/* device by traversing the process ancestor chain on Linux."""
    if IS_WINDOWS or not start_pid or int(start_pid) <= 1:
        return None
    pid = int(start_pid)
    seen = set()
    while pid > 1 and pid not in seen and len(seen) < 15:
        seen.add(pid)
        try:
            for fd_num in (0, 1, 2):
                fd_path = f"/proc/{pid}/fd/{fd_num}"
                if os.path.exists(fd_path):
                    target = os.path.realpath(fd_path)
                    if target.startswith("/dev/pts/"):
                        return target

            with open(f"/proc/{pid}/stat", "r") as f:
                content = f.read()
                comm_end = content.rfind(")")
                if comm_end != -1:
                    rest = content[comm_end + 1:].split()
                    pid = int(rest[1])  # ppid
                else:
                    break
        except Exception:
            break
    return None


def is_terminal_session_active(pid):
    """Checks whether pid or an ancestor owns the terminal foreground process group."""
    if IS_WINDOWS or not pid or int(pid) <= 1:
        return False
    current_pid = int(pid)
    seen = set()
    while current_pid > 1 and current_pid not in seen and len(seen) < 15:
        seen.add(current_pid)
        try:
            with open(f"/proc/{current_pid}/stat", "r") as f:
                content = f.read()
            comm_end = content.rfind(")")
            if comm_end == -1:
                break
            fields = content[comm_end + 1:].split()
            parent_pid = int(fields[1])
            process_group = int(fields[2])
            tty_nr = int(fields[4])
            foreground_group = int(fields[5])
            if tty_nr > 0 and process_group > 0 and process_group == foreground_group:
                return True
            current_pid = parent_pid
        except Exception:
            break
    return False


def has_recent_terminal_activity(pid, max_age=30.0):
    """Returns whether the caller terminal has recent I/O and a foreground process group."""
    if not is_terminal_session_active(pid):
        return False
    tty_dev = find_controlling_tty(pid)
    if not tty_dev or not os.path.exists(tty_dev):
        return False
    try:
        tty_stat = os.stat(tty_dev)
        now = time.time()
        return (now - tty_stat.st_atime <= max_age) or (now - tty_stat.st_mtime <= max_age)
    except Exception:
        return False


def is_developer_app_name(app_name):
    """Checks an AT-SPI application name against known developer hosts."""
    normalized = str(app_name or "").strip().lower().replace("_", "-")
    if not normalized:
        return False
    return any(
        dev_class.replace("_", "-") in normalized
        or normalized in dev_class.replace("_", "-")
        for dev_class in DEVELOPER_CLASSES
    )


def wayland_window_matches_target(window_info, target_wid="", caller_pid=0, project_hint="", session_id="", app_hint=""):
    """Matches an active AT-SPI window to the notification source identity."""
    if not isinstance(window_info, dict):
        return False

    app_name = str(window_info.get("app_name") or "").strip().lower()
    title = str(window_info.get("title") or "").strip().lower()
    active_pid = int(window_info.get("pid") or 0)
    hint = str(project_hint or "").strip().lower()

    if str(target_wid or "").strip() == "wayland:gnome-terminal":
        return False

    session_info = get_session_window_info(session_id) if session_id else None
    if isinstance(session_info, dict):
        title_fingerprint = str(session_info.get("title_fingerprint") or "").strip()
        app_hint = str(session_info.get("app_hint") or "").strip().lower()
        if title_fingerprint and title and titles_compatible(title_fingerprint, title):
            return is_developer_app_name(app_name)
        if app_hint and app_hint in app_name and (not hint or hint in title):
            return True

    source_app = str(app_hint or "").strip().lower()
    if source_app == "antigravity" and "antigravity" in app_name:
        return True
    if source_app == "codex" and any(name in app_name for name in ("chatgpt", "codex")):
        return True

    caller = int(caller_pid or 0)
    if caller > 1 and active_pid > 1 and is_pid_in_ancestry(active_pid, caller):
        return not hint or hint in title

    return bool(hint and hint in title and is_developer_app_name(app_name))


def is_target_window_active(active_wid, target_wid="", caller_pid=0, project_hint="", session_id="", wayland_windows=None, app_hint=""):
    """Checks if active_wid corresponds to the target application window that triggered the notification."""
    # 1. Direct match with active_wid if active_wid is available (X11 / Windows)
    if active_wid:
        def to_dec_str(val):
            s = str(val or "").strip()
            if not s:
                return ""
            try:
                if s.startswith(("0x", "0X")):
                    return str(int(s, 16))
                if s.isdigit():
                    return str(int(s))
            except Exception:
                pass
            return s

        active_wid_str = to_dec_str(active_wid)
        target_wid_str = to_dec_str(target_wid)

        if target_wid_str and active_wid_str and active_wid_str == target_wid_str:
            return True

        # A concrete window handle is authoritative. Do not accept another
        # window merely because it belongs to the same process or application.
        if target_wid_str:
            return False

        if session_id:
            cached_wid = to_dec_str(get_session_window(session_id))
            if cached_wid and cached_wid == active_wid_str:
                return True
            if cached_wid:
                return False

        c_pid = int(caller_pid or 0)
        if c_pid > 1 and active_wid_str:
            wpid = get_window_pid(active_wid_str)
            if wpid > 1 and is_pid_in_ancestry(wpid, c_pid):
                if project_hint:
                    title = find_window_title(active_wid_str)
                    if project_hint.lower() in title.lower() or is_developer_window(active_wid_str):
                        return True
                else:
                    if is_developer_window(active_wid_str):
                        return True

    # 2. Native Wayland: use AT-SPI because X11's _NET_ACTIVE_WINDOW is unavailable.
    if is_wayland_session():
        detected_windows = get_wayland_active_windows() if wayland_windows is None else wayland_windows
        if detected_windows is not None:
            return any(
                wayland_window_matches_target(
                    window_info,
                    target_wid=target_wid,
                    caller_pid=caller_pid,
                    project_hint=project_hint,
                    session_id=session_id,
                    app_hint=app_hint,
                )
                for window_info in detected_windows
            )

        # AT-SPI can be disabled on minimal desktops. Preserve the existing
        # terminal heuristic, but require both recent I/O and a foreground group.
        if caller_pid and int(caller_pid) > 1:
            return has_recent_terminal_activity(int(caller_pid))

    return False


def update_auto_dismiss_state(active_since, is_active, delay, now=None):
    """Updates the continuous-focus timer and reports whether dismissal is due."""
    current_time = time.monotonic() if now is None else float(now)
    if not is_active:
        return None, False
    if delay <= 0:
        return current_time, True
    if active_since is None:
        return current_time, False
    return active_since, (current_time - active_since) >= delay


def probe_wayland_target_window_activity(target_window_id="", caller_pid=0, project_hint="", session_id="", app_hint=""):
    """Returns native Wayland focus state, or None when the Shell adapter is unavailable."""
    if IS_WINDOWS or not is_wayland_session():
        return None

    session_info = get_session_window_info(session_id) if session_id else None
    title_fingerprint = ""
    if isinstance(session_info, dict):
        title_fingerprint = str(session_info.get("title_fingerprint") or "").strip()
        if not app_hint:
            app_hint = str(session_info.get("app_hint") or "").strip()

    exact_token = str(target_window_id or "").strip()
    if not exact_token and isinstance(session_info, dict):
        exact_token = str(session_info.get("window_id") or "").strip()
    if exact_token.startswith("gnome:"):
        exact_result = call_gnome_window_adapter(
            "IsWindowActiveById",
            [exact_token],
            timeout=0.75,
        )
        if exact_result is None or exact_result.returncode != 0:
            # An exact compositor token must never degrade to application-name
            # or title heuristics, which can match a sibling window.
            return False
        output = exact_result.stdout.lower()
        if "true" in output:
            return True
        if "false" in output:
            return False
        return False

    try:
        result = subprocess.run(
            [
                "gdbus", "call", "--session",
                "--dest", "io.github.sonnx24042005.AiAgentNotifier",
                "--object-path", "/io/github/sonnx24042005/AiAgentNotifier",
                "--method", "io.github.sonnx24042005.AiAgentNotifier.IsWindowActive",
                str(max(int(caller_pid or 0), 0)),
                str(project_hint or "")[:300],
                title_fingerprint[:500],
                str(app_hint or "")[:100],
            ],
            capture_output=True,
            text=True,
            timeout=0.75,
            check=False,
        )
    except Exception:
        return None

    if result.returncode != 0:
        return None
    output = result.stdout.lower()
    if "true" in output:
        return True
    if "false" in output:
        return False
    return None


_PROBE_RESOLVE_COOLDOWN_LOCK = threading.Lock()
_PROBE_RESOLVE_LAST_TRY = {}


def probe_target_window_activity(target_window_id="", caller_pid=0, project_hint="", session_id="", app_hint=""):
    """Resolves the target and checks its active state outside the UI thread."""
    resolved_target = str(target_window_id or "").strip()
    probe_key = f"{session_id}|{caller_pid}|{project_hint}"

    def _can_retry_full_resolve():
        now_m = time.monotonic()
        with _PROBE_RESOLVE_COOLDOWN_LOCK:
            last_t = _PROBE_RESOLVE_LAST_TRY.get(probe_key, 0.0)
            if now_m - last_t < 3.0:
                return False
            _PROBE_RESOLVE_LAST_TRY[probe_key] = now_m
            return True

    if str(app_hint).lower() == "codex":
        resolved_target = resolved_target or get_session_window(session_id)
        if not resolved_target and _can_retry_full_resolve():
            resolved_target = find_target_window(caller_pid=caller_pid,
                project_hint=project_hint, session_id=session_id)
        if not resolved_target:
            # A shared terminal PID cannot distinguish sibling windows. Wait
            # for UserPromptSubmit capture instead of falsely dismissing either.
            return "", False
    if is_wayland_session():
        active_token = capture_wayland_active_window(
            caller_pid=caller_pid,
            project_hint=project_hint,
            app_hint=app_hint,
        )
        if active_token:
            remove_notifications_for_active_window(active_token)
            if str(resolved_target or "").strip().startswith("gnome:"):
                return resolved_target, active_token == str(resolved_target).strip()

    compositor_result = probe_wayland_target_window_activity(
        target_window_id=resolved_target,
        caller_pid=caller_pid,
        project_hint=project_hint,
        session_id=session_id,
        app_hint=app_hint,
    )
    if compositor_result is not None:
        return resolved_target, compositor_result

    if not resolved_target or not is_valid_toplevel_window(resolved_target):
        if session_id and not resolved_target:
            resolved_target = get_session_window(session_id)
        if (not resolved_target or not is_valid_toplevel_window(resolved_target)) and _can_retry_full_resolve():
            resolved_target = find_target_window(
                window_id_arg="",
                caller_pid=caller_pid,
                project_hint=project_hint,
                session_id=session_id,
            )

    active_wid = get_current_active_window()
    if active_wid:
        remove_notifications_for_active_window(active_wid)
    if not resolved_target and is_remote_x11_session():
        return "", False
    target_is_active = is_target_window_active(
        active_wid,
        target_wid=resolved_target,
        caller_pid=0 if is_remote_x11_session() else caller_pid,
        project_hint=project_hint,
        session_id=session_id,
        app_hint=app_hint,
    )
    return resolved_target, target_is_active


class AsyncWindowActivityProbe:
    """Runs at most one potentially blocking window activity probe at a time."""

    def __init__(self, probe_func=None):
        self._probe_func = probe_func or probe_target_window_activity
        self._lock = threading.Lock()
        self._running = False
        self._result = None

    def request(self, target_window_id="", caller_pid=0, project_hint="", session_id="", app_hint=""):
        """Starts a daemon probe unless one is running or awaiting consumption."""
        with self._lock:
            if self._running or self._result is not None:
                return False
            self._running = True

        worker = threading.Thread(
            target=self._run,
            args=(target_window_id, caller_pid, project_hint, session_id, app_hint),
            daemon=True,
            name="notifier-window-activity",
        )
        worker.start()
        return True

    def _run(self, target_window_id, caller_pid, project_hint, session_id, app_hint):
        try:
            result = self._probe_func(
                target_window_id=target_window_id,
                caller_pid=caller_pid,
                project_hint=project_hint,
                session_id=session_id,
                app_hint=app_hint,
            )
        except Exception:
            result = (target_window_id, False)

        with self._lock:
            self._result = result
            self._running = False

    def take_result(self):
        """Returns and clears the latest completed result without blocking."""
        with self._lock:
            result = self._result
            self._result = None
            return result


def focus_target_window_async_task(target_window_id="", caller_pid=0, project_hint="", session_id="", app_hint=""):
    """Resolves and focuses a target without calling GDK from the worker thread."""
    return focus_notification_target(
        target_window_id=target_window_id,
        caller_pid=caller_pid,
        project_hint=project_hint,
        session_id=session_id,
        app_hint=app_hint,
        allow_gdk=False,
    )


def focus_notification_target(target_window_id="", caller_pid=0, project_hint="", session_id="", allow_gdk=False, app_hint=""):
    """Focuses through the Wayland adapter first, then resolves an X11 fallback."""
    resolved_target = target_window_id

    if not IS_WINDOWS and not is_wayland_session() and not is_remote_x11_session():
        # Pending notifications created before the daemon was disambiguated.
        if _is_codex_daemon(caller_pid):
            caller_pid = _codex_terminal_pid(project_hint, session_id)
            resolved_target = ""
        tmux_ctx = get_tmux_context(caller_pid)
        if tmux_ctx:
            wid = find_tmux_client_window(tmux_ctx, preferred_wid=get_session_window(session_id))
            if wid:
                select_tmux_pane(tmux_ctx)
            elif not tmux_ctx["clients"]:
                # Detached session: reattach it in a new terminal window.
                wid = open_terminal_for_tmux(tmux_ctx)
            if not wid:
                return "", False
            if session_id:
                save_session_window(session_id, wid, project_hint, int(caller_pid or 0), precision="window")
            focused = focus_target_window(
                wid,
                caller_pid=caller_pid,
                project_hint=project_hint,
                session_id=session_id,
                app_hint=app_hint,
                allow_gdk=allow_gdk,
            )
            return wid, focused

    if is_wayland_session():
        focused = focus_target_window(
            resolved_target,
            caller_pid=caller_pid,
            project_hint=project_hint,
            session_id=session_id,
            app_hint=app_hint,
            allow_gdk=allow_gdk,
        )
        if focused:
            return resolved_target, True
        if resolved_target and is_valid_toplevel_window(resolved_target):
            return resolved_target, False

    if not resolved_target or not is_valid_toplevel_window(resolved_target):
        resolved_target = find_target_window(
            window_id_arg="",
            caller_pid=caller_pid,
            project_hint=project_hint,
            session_id=session_id,
        )

    focused = focus_target_window(
        resolved_target,
        caller_pid=caller_pid,
        project_hint=project_hint,
        session_id=session_id,
        app_hint=app_hint,
        allow_gdk=allow_gdk,
    )
    return resolved_target, focused


class AsyncWindowFocusRequest(AsyncWindowActivityProbe):
    """Single-flight background request used by popup focus controls."""

    def __init__(self, focus_func=None):
        super().__init__(probe_func=focus_func or focus_target_window_async_task)


FOCUS_BUTTON_LABEL = "Đến cửa sổ (Alt+Q)"
FOCUS_BUTTON_PENDING_LABEL = "Đang chuyển..."
FOCUS_FAILURE_FEEDBACK_MS = 2000


def focus_failure_label(resolved_target=""):
    """Returns the transient focus button label shown after a failed request.

    An empty target means no unique source window could be identified; a
    non-empty one means the window was found but the activation was refused.
    """
    if str(resolved_target or "").strip():
        return "Không chuyển được cửa sổ"
    return "Không tìm thấy cửa sổ"


def get_queue_key(session_id="", window_id="", caller_pid=0, project_hint=""):
    """Generates a stable key for a window/session to track pending notifications."""
    # Window identity comes first: several agents or sessions in one window
    # share one latest notification, while separate windows remain independent.
    if window_id and str(window_id).strip():
        w = str(window_id).strip()
        return w if w.startswith("win_") else f"win_{w}"
    if session_id and str(session_id).strip():
        s = str(session_id).strip()
        return s if s.startswith("sess_") else f"sess_{s}"
    if caller_pid and int(caller_pid) > 0:
        return f"pid_{caller_pid}"
    if project_hint and str(project_hint).strip():
        return f"proj_{str(project_hint).strip()}"
    return "default_target"


def get_window_workspace(wid):
    """Linux X11: Returns the workspace where the window resides."""
    if IS_WINDOWS or not wid:
        return None
    wid_str = str(wid).strip()
    if not wid_str.isdigit():
        return None

    snap = fast_x11_snapshot()
    if snap is not None:
        info = snap.get("windows", {}).get(wid_str)
        if info is not None and info.get("desktop") is not None:
            return int(info["desktop"])

    try:
        out = subprocess.check_output(
            ["xdotool", "get_desktop_for_window", wid_str],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        ).decode().strip()
        if out.lstrip("-").isdigit():
            return int(out)
    except Exception:
        pass

    try:
        out = subprocess.check_output(
            ["xprop", "-id", wid_str, "_NET_WM_DESKTOP"],
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        ).decode()
        if "=" in out:
            val = out.split("=")[1].strip()
            if val.isdigit():
                desk = int(val)
                if desk == 4294967295 or desk == 0xFFFFFFFF:
                    return -1
                return desk
    except Exception:
        pass
    return None


def switch_to_window_workspace(wid):
    """Linux X11: Switches virtual desktop to the workspace containing the window."""
    if IS_WINDOWS or not wid:
        return False
    wid_str = str(wid).strip()
    if not wid_str.isdigit():
        return False

    target_desk = get_window_workspace(wid_str)
    if target_desk == -1:
        return True

    try:
        subprocess.run(
            ["xdotool", "set_desktop_to_window", wid_str],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=WINDOW_QUERY_TIMEOUT,
        )
    except Exception:
        pass

    if target_desk is not None and target_desk >= 0:
        try:
            subprocess.run(
                ["xdotool", "set_desktop", str(target_desk)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=WINDOW_QUERY_TIMEOUT,
            )
        except Exception:
            pass
        try:
            subprocess.run(
                ["wmctrl", "-s", str(target_desk)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=WINDOW_QUERY_TIMEOUT,
            )
        except Exception:
            pass
    return True


def focus_wayland_target_window(target_window_id="", caller_pid=0, project_hint="", session_id="", verify_timeout=0.8, app_hint=""):
    """Requests exact native Wayland activation through the GNOME Shell adapter."""
    if IS_WINDOWS or not is_wayland_session():
        return False

    session_info = get_session_window_info(session_id) if session_id else None
    title_fingerprint = ""
    if isinstance(session_info, dict):
        title_fingerprint = str(session_info.get("title_fingerprint") or "").strip()
        if not app_hint:
            app_hint = str(session_info.get("app_hint") or "").strip()

    exact_token = str(target_window_id or "").strip()
    if not exact_token and isinstance(session_info, dict):
        exact_token = str(session_info.get("window_id") or "").strip()
    if exact_token.startswith("gnome:"):
        exact_result = call_gnome_window_adapter("FocusWindowById", [exact_token])
        return bool(
            exact_result is not None
            and exact_result.returncode == 0
            and "true" in exact_result.stdout.lower()
        )

    def call_adapter(method_name, arguments):
        return call_gnome_window_adapter(method_name, arguments)

    result = call_adapter(
        "FocusWindowV2",
        [
            str(max(int(caller_pid or 0), 0)),
            str(project_hint or "")[:300],
            title_fingerprint[:500],
            str(app_hint or "")[:100],
        ],
    )
    if result is not None and result.returncode == 0 and "true" in result.stdout.lower():
        return True

    # Runtime v1 remains loaded until the next GNOME Wayland login. Its three-
    # argument method can still focus a unique PID-related Antigravity window.
    legacy_result = call_adapter(
        "FocusWindow",
        [
            str(max(int(caller_pid or 0), 0)),
            "",
            "",
        ],
    )
    if legacy_result is None:
        return False
    return legacy_result.returncode == 0 and "true" in legacy_result.stdout.lower()


def focus_target_window(window_id="", verify_timeout=0.4, caller_pid=0, project_hint="", session_id="", allow_gdk=True, app_hint=""):
    """Activates and brings to front the specified target window ID.
    Returns True if focus activation was successfully verified, False otherwise.
    """
    wid_str = str(window_id or "").strip()

    if wid_str == "wayland:gnome-terminal":
        return False

    if is_wayland_session() and focus_wayland_target_window(
        target_window_id=wid_str,
        caller_pid=caller_pid,
        project_hint=project_hint,
        session_id=session_id,
        verify_timeout=max(verify_timeout, 0.8),
        app_hint=app_hint,
    ):
        return True

    if wid_str == "wayland:gnome-terminal":
        return False

    if not wid_str:
        return False

    if not wid_str.isdigit():
        return False

    if IS_WINDOWS:
        try:
            hwnd = int(wid_str)
            if not ctypes.windll.user32.IsWindow(hwnd):
                return False

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32

            # Restore if minimized (SW_RESTORE = 9)
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)
            else:
                user32.ShowWindow(hwnd, 5)  # SW_SHOW

            # AttachThreadInput trick to bypass Windows foreground lock
            fg_hwnd = user32.GetForegroundWindow()
            fg_thread = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            target_thread = user32.GetWindowThreadProcessId(hwnd, None)
            cur_thread = kernel32.GetCurrentThreadId()

            attached_fg = False
            attached_cur = False
            if fg_thread != target_thread and fg_thread != 0:
                attached_fg = bool(user32.AttachThreadInput(fg_thread, target_thread, True))
            if cur_thread != target_thread:
                attached_cur = bool(user32.AttachThreadInput(cur_thread, target_thread, True))

            user32.BringWindowToTop(hwnd)
            if hasattr(user32, "SwitchToThisWindow"):
                try:
                    user32.SwitchToThisWindow(hwnd, True)
                except Exception:
                    pass
            user32.SetForegroundWindow(hwnd)
            user32.SetActiveWindow(hwnd)

            if attached_fg:
                user32.AttachThreadInput(fg_thread, target_thread, False)
            if attached_cur:
                user32.AttachThreadInput(cur_thread, target_thread, False)

            # Verification loop
            t_limit = time.monotonic() + verify_timeout
            while time.monotonic() < t_limit:
                if user32.GetForegroundWindow() == hwnd:
                    return True
                time.sleep(0.04)
            return user32.GetForegroundWindow() == hwnd
        except Exception:
            return False

    # Linux implementation
    wid_int = int(wid_str)
    if not is_valid_toplevel_window(wid_str):
        return False

    effective_timeout = max(verify_timeout, 0.85 if is_remote_x11_session() else 0.5)
    target_desk = get_window_workspace(wid_str)
    from notifier_backends.linux.x11.window_system import request_activation

    if request_activation(wid_str, desktop=target_desk):
        quick_deadline = time.monotonic() + (0.25 if is_remote_x11_session() else 0.12)
        while time.monotonic() < quick_deadline:
            act = get_current_active_window()
            if act and str(act).strip() == wid_str:
                return True
            time.sleep(0.03)

    if not is_remote_x11_session():
        switch_to_window_workspace(wid_str)
        time.sleep(0.03)

    if allow_gdk:
        try:
            import gi
            gi.require_version("Gdk", "3.0")
            gi.require_version("GdkX11", "3.0")
            from gi.repository import Gdk, GdkX11
            display = Gdk.Display.get_default()
            if display and isinstance(display, GdkX11.X11Display):
                gdk_win = GdkX11.X11Window.foreign_new_for_display(display, wid_int)
                if gdk_win:
                    gdk_win.focus(Gdk.CURRENT_TIME)
                    gdk_win.show()
        except Exception:
            pass

    if not is_remote_x11_session():
        try:
            subprocess.run(
                ["wmctrl", "-i", "-a", wid_str],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=WINDOW_QUERY_TIMEOUT,
            )
        except Exception:
            pass

        try:
            subprocess.run(
                ["xdotool", "windowactivate", "--sync", wid_str],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=WINDOW_QUERY_TIMEOUT,
            )
            subprocess.run(
                ["xdotool", "windowraise", wid_str],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=WINDOW_QUERY_TIMEOUT,
            )
            subprocess.run(
                ["xdotool", "windowfocus", "--sync", wid_str],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=WINDOW_QUERY_TIMEOUT,
            )
        except Exception:
            pass
    else:
        request_activation(wid_str, desktop=target_desk)

    # Verification loop
    t_limit = time.monotonic() + effective_timeout
    while time.monotonic() < t_limit:
        act = get_current_active_window()
        if act and str(act).strip() == wid_str:
            return True
        time.sleep(0.04)

    act_final = get_current_active_window()
    if act_final:
        return str(act_final).strip() == wid_str
    return False


def focus_active_or_queued_notification():
    """Focuses the newest pending notification's exact source window."""
    queue = load_notification_queue()
    if queue:
        pending = []
        for k, v in queue.items():
            if isinstance(v, dict):
                pending.append((v.get("created_at", 0), k, v))
        pending.sort(
            key=lambda x: (int(x[2].get("generation", 0) or 0), x[0]),
            reverse=True,
        )

        for _, k, item in pending:
            caller_pid = item.get("caller_pid", 0)
            project_hint = item.get("project_hint", "")
            session_id = item.get("session_id", "")
            wid, focused = focus_notification_target(
                target_window_id=item.get("target_window_id", ""),
                caller_pid=caller_pid,
                project_hint=project_hint,
                session_id=session_id,
                app_hint=item.get("app_name", ""),
                allow_gdk=False,
            )
            if focused:
                kill_previous_instance()
                remove_from_queue(k, generation=item.get("generation"))
                pop_next_notification_async(exclude_key=k)
                return 0
            # Focus failed: preserve the queue item and try the next one.
        if pending:
            return 1

    # Fallback if queue is empty: check session cache
    if os.path.exists(SESSION_CACHE_FILE):
        try:
            with file_lock(SESSION_LOCK_FILE, timeout=0.5):
                sessions = safe_load_json(SESSION_CACHE_FILE, default={})
            valid_sessions = []
            for sid, sinfo in sessions.items():
                if isinstance(sinfo, dict) and sinfo.get("window_id"):
                    valid_sessions.append((sinfo.get("updated_at", 0), sid, sinfo))
            valid_sessions.sort(key=lambda x: x[0], reverse=True)
            for _, sid, sinfo in valid_sessions:
                local_x11 = sys.platform.startswith("linux") and sinfo.get("backend") == "x11"
                if local_x11 and _is_codex_daemon(sinfo.get("caller_pid")):
                    continue
                if local_x11 and sinfo.get("app_hint") == "Codex":
                    wid = get_session_window(sid)
                    if not wid:
                        continue
                    _, focused = focus_notification_target(
                        wid, sinfo.get("caller_pid", 0), sinfo.get("project_hint", ""),
                        sid, app_hint="Codex",
                    )
                    if focused:
                        kill_previous_instance()
                        return 0
                    continue
                if focus_target_window(
                    sinfo.get("window_id", ""),
                    caller_pid=sinfo.get("caller_pid", sinfo.get("pid", 0)),
                    project_hint=sinfo.get("project_hint", ""),
                    session_id=sid,
                    app_hint=sinfo.get("app_hint", ""),
                ):
                    kill_previous_instance()
                    return 0
        except Exception:
            pass

    # Never focus random developer windows when ambiguous
    return 1


def extract_summary_from_payload(questions_json_raw, fallback_message):
    """Extracts clean text summary from payload if questions JSON is provided."""
    data = None
    if isinstance(questions_json_raw, str) and questions_json_raw.strip():
        try:
            data = json.loads(questions_json_raw)
        except Exception:
            data = None
    elif isinstance(questions_json_raw, (dict, list)):
        data = questions_json_raw

    if not data:
        return fallback_message

    q_list = []
    if isinstance(data, list):
        q_list = data
    elif isinstance(data, dict):
        if "questions" in data and isinstance(data["questions"], list):
            q_list = data["questions"]
        elif "tool_input" in data and isinstance(data["tool_input"], dict):
            ti = data["tool_input"]
            if "questions" in ti and isinstance(ti["questions"], list):
                q_list = ti["questions"]
            else:
                q_list = [ti]
        else:
            q_list = [data]

    extracted = []
    for item in q_list:
        if isinstance(item, str) and item.strip():
            extracted.append(item.strip())
        elif isinstance(item, dict):
            txt = item.get("question") or item.get("title") or item.get("prompt") or item.get("message")
            if txt:
                extracted.append(str(txt).strip())

    if extracted:
        return " | ".join(extracted)

    return fallback_message


def is_boilerplate_message(text, tag_class):
    """Checks if message is redundant boilerplate that should be hidden in compact mode.
    Only hides strictly short standard boilerplate phrases, preserving informative summaries.
    """
    if not text or not str(text).strip():
        return True
    cleaned = " ".join(str(text).strip().lower().split())

    boilerplate_phrases = {
        "đã hoàn thành", "hoàn thành", "hoàn thành trả lời", "đã hoàn thành trả lời",
        "hoàn thành công việc", "đã hoàn thành công việc", "hoàn thành nhiệm vụ",
        "đã hoàn thành nhiệm vụ", "hoàn thành lượt làm việc", "đã hoàn thành lượt làm việc",
        "completed", "finished", "đang chờ bạn", "đang chờ bạn tương tác", "đang đặt câu hỏi cho bạn",
        "cần bạn chú ý", "ai agent đang chờ", "claude đã hoàn thành trả lời",
        "claude code đang chờ bạn", "antigravity đã hoàn thành trả lời",
        "antigravity đang chờ bạn", "codex cần bạn chú ý", "done", "success"
    }

    # Clean punctuation for exact match check
    stripped = cleaned.strip(".!?:; ")
    if stripped in boilerplate_phrases:
        return True

    # If the text has significant length or informative content beyond boilerplate, keep it
    words = [w for w in stripped.split() if w not in ["antigravity", "claude", "codex", "gemini", "agent", "ai", "code"]]
    cleaned_words = " ".join(words)
    if cleaned_words in boilerplate_phrases:
        return True

    return False


# ---------------------------------------------------------------------------
# Windows Multi-Monitor Overlay (Tkinter + Windows Toast)
# ---------------------------------------------------------------------------
def show_multi_monitor_popup_windows(app_name, title, message, questions_json="", target_window_id="", timeout=0, caller_pid=0, project_hint="", session_id="", queue_key="", generation=0, auto_dismiss_delay=0.0, event_type=""):
    """Renders dark-themed notification overlay across connected displays on Windows."""
    notification_settings = get_notification_settings()
    if not notification_settings[0]:
        return
    display_text = extract_summary_from_payload(questions_json, message)

    # Render the controlled overlay. Native toast is reserved for fallback
    # because it cannot carry this process's exact per-window activation token.
    try:
        import tkinter as tk
    except Exception:
        send_windows_toast_async(app_name, title, display_text or "AI Agent đang chờ bạn.")
        return

    # Enable High DPI awareness on Windows
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    monitors = get_windows_monitors()
    if not monitors:
        monitors = [{"x": 0, "y": 0, "width": 1920, "height": 1080, "is_primary": True}]

    bg_color = "#18181b"        # Slate dark
    border_color = "#3b82f6"    # Primary blue
    msg_color = "#e4e4e7"       # Zinc 200

    category_text = "Thông báo"
    if ":" in title:
        category_text = title.split(":", 1)[1].strip()
    cat_lower = category_text.lower()
    cat_color = "#38bdf8"
    tag_class = "tag-info"

    if event_type == "question" or any(k in cat_lower for k in ["hỏi", "question", "ask", "input"]):
        category_text = "Câu hỏi" if event_type == "question" else category_text
        cat_color = "#fbbf24"
        border_color = "#fbbf24"
        tag_class = "tag-question"
    elif event_type == "permission" or any(k in cat_lower for k in ["quyền", "permission", "grant", "exec", "run", "critical"]):
        category_text = "Cấp quyền" if event_type == "permission" else category_text
        cat_color = "#f43f5e"
        border_color = "#f43f5e"
        tag_class = "tag-permission"
    elif event_type == "complete" or any(k in cat_lower for k in ["thành", "complete", "finish", "done", "success"]):
        category_text = "Hoàn thành" if event_type == "complete" else category_text
        cat_color = "#34d399"
        border_color = "#34d399"
        tag_class = "tag-complete"

    raw_agent = re.split(r'[:\-_]', app_name)[0].strip()
    agent_name_text = raw_agent if raw_agent else "AI agent"

    queue = load_notification_queue()
    total_in_queue = len(queue)
    queue_text = ""
    if total_in_queue > 1:
        queue_keys = [key for key, _ in sorted(
            queue.items(),
            key=lambda pair: (
                int(pair[1].get("generation", 0) or 0),
                float(pair[1].get("created_at", 0) or 0),
            ),
            reverse=True,
        )]
        current_idx = (queue_keys.index(queue_key) + 1) if queue_key in queue_keys else 1
        queue_text = f"[{current_idx}/{total_in_queue}]"

    root = tk.Tk()
    root.withdraw()

    windows = []
    closing = [False]
    persist_dismissal = [True]
    focus_request = AsyncWindowFocusRequest()
    focus_buttons = []
    focus_feedback_token = [0]

    def set_focus_pending(pending, label=None):
        focus_feedback_token[0] += 1
        if label is None:
            label = FOCUS_BUTTON_PENDING_LABEL if pending else FOCUS_BUTTON_LABEL
        for button in focus_buttons:
            try:
                button.configure(
                    text=label,
                    state=tk.DISABLED if pending else tk.NORMAL,
                )
            except Exception:
                pass

    def show_focus_failure(resolved_target):
        # Tell the user the click was handled, then restore the normal label
        # unless a newer request or feedback has replaced it meanwhile.
        set_focus_pending(False, label=focus_failure_label(resolved_target))
        token = focus_feedback_token[0]

        def restore_focus_label():
            if not closing[0] and focus_feedback_token[0] == token:
                set_focus_pending(False)

        try:
            root.after(FOCUS_FAILURE_FEEDBACK_MS, restore_focus_label)
        except Exception:
            pass

    def finish_focus_and_close():
        handle_close_only()

    def handle_focus_and_close(event=None):
        if closing[0]:
            return

        started = focus_request.request(
            target_window_id=target_window_id,
            caller_pid=caller_pid,
            project_hint=project_hint,
            session_id=session_id,
            app_hint=app_name,
        )
        if started:
            set_focus_pending(True)

    def handle_close_only(event=None, dismiss=True):
        if closing[0]:
            return
        closing[0] = True
        persist_dismissal[0] = dismiss

        for w in windows:
            try:
                w.destroy()
            except Exception:
                pass
        try:
            root.quit()
        except Exception:
            pass

    for mon in monitors:
        win = tk.Toplevel(root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=border_color)
        try:
            GWL_EXSTYLE = -20
            WS_EX_NOACTIVATE = 0x08000000
            hwnd = int(win.winfo_id())
            cur_style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, cur_style | WS_EX_NOACTIVATE)
        except Exception:
            pass

        inner = tk.Frame(win, bg=bg_color, padx=14, pady=10)
        inner.pack(fill=tk.BOTH, expand=True, padx=1.5, pady=1.5)

        hdr = tk.Frame(inner, bg=bg_color)
        hdr.pack(fill=tk.X, pady=(0, 4))

        lbl_agent = tk.Label(hdr, text=agent_name_text, fg="#60a5fa", bg=bg_color, font=("Segoe UI", 9, "bold"))
        lbl_agent.pack(side=tk.LEFT)

        lbl_dot = tk.Label(hdr, text=" • ", fg="#71717a", bg=bg_color, font=("Segoe UI", 9))
        lbl_dot.pack(side=tk.LEFT)

        lbl_cat = tk.Label(hdr, text=category_text, fg=cat_color, bg=bg_color, font=("Segoe UI", 9, "bold"))
        lbl_cat.pack(side=tk.LEFT)

        if queue_text:
            lbl_q = tk.Label(hdr, text=queue_text, fg="#a1a1aa", bg="#27272a", font=("Segoe UI", 8, "bold"), padx=4, pady=1)
            lbl_q.pack(side=tk.RIGHT)

        if not is_boilerplate_message(display_text, tag_class):
            clean_msg = clean_text(display_text, limit=260)
            lbl_msg = tk.Label(inner, text=clean_msg, fg=msg_color, bg=bg_color, font=("Segoe UI", 10), justify=tk.LEFT, wraplength=480)
            lbl_msg.pack(fill=tk.X, pady=(2, 6), anchor="w")

        btn_frame = tk.Frame(inner, bg=bg_color)
        btn_frame.pack(fill=tk.X, pady=(4, 0))

        btn_focus = tk.Button(
            btn_frame,
            text=FOCUS_BUTTON_LABEL,
            bg="#2563eb",
            fg="#ffffff",
            activebackground="#1d4ed8",
            activeforeground="#ffffff",
            font=("Segoe UI", 9, "bold"),
            relief=tk.FLAT,
            padx=12,
            pady=4,
            cursor="hand2",
            command=handle_focus_and_close
        )
        btn_focus.pack(side=tk.LEFT)
        focus_buttons.append(btn_focus)

        btn_close = tk.Button(
            btn_frame,
            text="✕ Đóng",
            bg="#3f3f46",
            fg="#e4e4e7",
            activebackground="#52525b",
            activeforeground="#ffffff",
            font=("Segoe UI", 9),
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
            command=handle_close_only
        )
        btn_close.pack(side=tk.RIGHT)

        for key in ["<Return>", "<KP_Enter>", "<space>", "<f>", "<F>", "<y>", "<Y>"]:
            win.bind(key, handle_focus_and_close)
        for key in ["<Escape>", "<q>", "<Q>", "<n>", "<N>"]:
            win.bind(key, handle_close_only)

        win.update_idletasks()
        win_w = max(460, min(560, int(mon["width"] * 0.32)))
        win_h = inner.winfo_reqheight() + 4
        win_x = mon["x"] + (mon["width"] - win_w) // 2
        win_y = mon["y"] + 30
        win.geometry(f"{win_w}x{win_h}+{win_x}+{win_y}")

        windows.append(win)

    def check_focus_request():
        if closing[0]:
            return

        nonlocal target_window_id
        focus_result = focus_request.take_result()
        if focus_result is not None:
            target_window_id, focused = focus_result
            if focused:
                finish_focus_and_close()
                return
            show_focus_failure(target_window_id)

        root.after(50, check_focus_request)

    root.after(50, check_focus_request)

    def check_notification_settings():
        if closing[0]:
            return
        if notification_was_muted(notification_settings):
            handle_close_only(dismiss=False)
            return
        root.after(250, check_notification_settings)

    root.after(250, check_notification_settings)

    if target_window_id or session_id:
        active_since = [None]
        activity_probe = AsyncWindowActivityProbe()

        def check_active_timer():
            if closing[0]:
                return

            nonlocal target_window_id
            probe_result = activity_probe.take_result()
            if probe_result is not None:
                target_window_id, target_is_active = probe_result
                active_since[0], should_dismiss = update_auto_dismiss_state(
                    active_since[0],
                    target_is_active,
                    auto_dismiss_delay,
                )
                if should_dismiss:
                    handle_close_only()
                    return

            activity_probe.request(
                target_window_id=target_window_id,
                caller_pid=caller_pid,
                project_hint=project_hint,
                session_id=session_id,
                app_hint=app_name,
            )

            root.after(100, check_active_timer)

        activity_probe.request(
            target_window_id=target_window_id,
            caller_pid=caller_pid,
            project_hint=project_hint,
            session_id=session_id,
            app_hint=app_name,
        )
        root.after(100, check_active_timer)

    if timeout > 0:
        root.after(int(timeout * 1000), handle_close_only)

    try:
        root.mainloop()
    finally:
        root.destroy()
    if closing[0] and persist_dismissal[0]:
        complete_popup_dismissal(queue_key, generation)


def should_use_x11_overlay(environ=None):
    """Return whether X11/XWayland is the first Linux overlay backend candidate."""
    from notifier_backends.linux import get_gdk_backends

    backends = get_gdk_backends(environ)
    return bool(backends and backends[0] == "x11")


def calculate_overlay_placement(geo_dict, win_width, win_height=0, top_margin=30):
    """Calculates (x, y) coordinates to center an overlay window horizontally
    near the top of the given monitor area.

    geo_dict: dict with 'x', 'y', 'width', 'height'.
    Supports negative coordinates, portrait monitors, and work area offsets.
    """
    x = int(geo_dict.get("x", 0))
    y = int(geo_dict.get("y", 0))
    width = int(geo_dict.get("width", 1920))

    if width > win_width:
        win_x = x + (width - win_width) // 2
    else:
        win_x = x

    win_y = y + top_margin
    return win_x, win_y


def reserve_initial_overlay_placement(placement_state, width, height):
    """Reserves the first valid allocation so an overlay is moved only once."""
    if placement_state[0] or int(width or 0) <= 1 or int(height or 0) <= 1:
        return False
    placement_state[0] = True
    return True


def widget_is_or_has_parent_type(widget, widget_type, boundary=None):
    """Checks a GTK event origin and its parents without importing GTK globally."""
    current = widget
    visited = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, widget_type):
            return True
        if current is boundary:
            break
        try:
            current = current.get_parent()
        except Exception:
            break
    return False


def get_target_monitor_indices(n_monitors, can_place_windows):
    """Determines the list of monitor indices to display popups on.

    When client-side placement is supported (X11 / XWayland), returns all monitor indices.
    When client-side placement is not supported (pure Wayland), returns [0] to avoid
    creating multiple toplevel windows that compositor cascades onto a single monitor.
    """
    if n_monitors <= 0:
        return []
    if not can_place_windows and n_monitors > 1:
        return [0]
    return list(range(n_monitors))


# ---------------------------------------------------------------------------
# Linux Multi-Monitor Overlay (GTK3 / GDK)
# ---------------------------------------------------------------------------
def show_multi_monitor_popup_linux(app_name, title, message, questions_json="", target_window_id="", timeout=0, caller_pid=0, project_hint="", session_id="", queue_key="", generation=0, auto_dismiss_delay=0.0, event_type=""):
    """Render with the Linux display adapter while preserving the public engine API."""
    from types import SimpleNamespace
    try:
        from notifier_backends.linux.gtk_overlay import show_popup
    except ImportError as exc:
        print(f"Could not load Linux notification backend: {exc}", file=sys.stderr)
        send_fallback_notify(app_name, title, extract_summary_from_payload(questions_json, message), timeout=timeout)
        return

    show_popup(
        SimpleNamespace(**globals()), app_name, title, message,
        questions_json=questions_json, target_window_id=target_window_id,
        timeout=timeout, caller_pid=caller_pid, project_hint=project_hint,
        session_id=session_id, queue_key=queue_key, generation=generation,
        auto_dismiss_delay=auto_dismiss_delay, event_type=event_type,
    )

def show_multi_monitor_popup(app_name, title, message, questions_json="", target_window_id="", timeout=0, caller_pid=0, project_hint="", session_id="", queue_key="", generation=0, auto_dismiss_delay=0.0, event_type=""):
    """Platform dispatcher for multi-monitor popup."""
    if IS_WINDOWS:
        show_multi_monitor_popup_windows(
            app_name, title, message,
            questions_json=questions_json,
            target_window_id=target_window_id,
            timeout=timeout,
            caller_pid=caller_pid,
            project_hint=project_hint,
            session_id=session_id,
            queue_key=queue_key,
            generation=generation,
            auto_dismiss_delay=auto_dismiss_delay,
            event_type=event_type,
        )
    else:
        show_multi_monitor_popup_linux(
            app_name, title, message,
            questions_json=questions_json,
            target_window_id=target_window_id,
            timeout=timeout,
            caller_pid=caller_pid,
            project_hint=project_hint,
            session_id=session_id,
            queue_key=queue_key,
            generation=generation,
            auto_dismiss_delay=auto_dismiss_delay,
            event_type=event_type,
        )


# ---------------------------------------------------------------------------
# CLI Argument Parser & Entry Point
# ---------------------------------------------------------------------------
def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--x11-active-window":
        sys.stdout.write(str(fast_x11_active_window() or ""))
        return

    parser = argparse.ArgumentParser(description="Multi-monitor desktop notification")
    parser.add_argument("--notifications", choices=["on", "off", "toggle", "status"],
                        help="Set or show the persistent global notification switch.")
    parser.add_argument("--app-name", default="System Notification")
    parser.add_argument("--title", default="Notification")
    parser.add_argument("--message", default="")
    parser.add_argument("--questions-json", default="")
    parser.add_argument("--urgency", choices=["low", "normal", "critical"], default="normal")
    parser.add_argument("--event-type", choices=["question", "permission", "complete", "info", ""], default="", help="Explicit notification event type.")
    parser.add_argument("--sound", default="")
    parser.add_argument("--timeout", type=int, default=0)
    parser.add_argument("--window-id", default="")
    parser.add_argument("--caller-pid", type=int, default=0)
    parser.add_argument("--project-hint", default="")
    parser.add_argument("--caller-tty", default="")
    parser.add_argument("--terminal-screen", default="")
    parser.add_argument("--session-id", default="")
    parser.add_argument("--capture-session", action="store_true", default=False)
    parser.add_argument("--focus", "-f", action="store_true", default=False, help="Focus the target application window waiting for input.")
    parser.add_argument("--from-queue", action="store_true", default=False, help="Indicates notification was popped from pending queue.")
    parser.add_argument("--auto-dismiss-delay", type=float, default=0.0, help="Optional grace period before dismissing a notification whose exact source window is active.")
    parser.add_argument("--generation", type=int, default=0, help="Internal queue generation used to reject stale popup processes.")
    parser.add_argument("--queue-key", default="", help="Internal stable key used when restoring an item from the notification stack.")
    parser.add_argument("--dedupe-seconds", type=int, default=2)
    parser.add_argument("--event-id", default="", help="Stable source event identity for replay suppression.")
    parser.add_argument("--update", "-u", "--upgrade", action="store_true", default=False, help="Update notification system to latest version.")
    parser.add_argument("--uninstall", action="store_true", default=False, help="Uninstall notification system and restore backups.")
    parser.add_argument("--install", action="store_true", default=False, help="Install notification system into current user profile.")
    parser.add_argument("--dismiss", action="store_true", default=False, help="Dismiss active popup and remove from queue.")
    parser.add_argument("--relay-serve", action="store_true", default=False,
                        help="Run the SSH relay that shows notifications from SSH hosts on this computer.")

    args, _ = parser.parse_known_args()
    global _SSH_CONTEXT
    _SSH_CONTEXT = None
    if DISPLAY_REPLACED and not args.relay_serve:
        record_notification_trace("display-replaced", original=ORIGINAL_DISPLAY,
                                  display=os.environ.get("DISPLAY", ""),
                                  session=args.session_id)

    if args.notifications is not None:
        try:
            enabled = configure_notifications(args.notifications)
        except (OSError, ValueError, TimeoutError) as exc:
            print(f"Không thể đổi trạng thái thông báo: {exc}", file=sys.stderr)
            sys.exit(1)
        print("Thông báo: " + ("bật" if enabled else "tắt"))
        return

    if args.relay_serve:
        sys.exit(run_relay_server())

    # 0. Dismiss active notification
    if args.dismiss:
        if args.session_id:
            route_ssh_session("dismiss", args)
        dismiss_source_notifications(
            session_id=args.session_id,
            window_id=args.window_id,
            caller_pid=args.caller_pid,
            project_hint=args.project_hint,
        )
        return

    # 0. Global focus command
    if args.focus:
        sys.exit(focus_active_or_queued_notification())

    # 0. Lifecycle management flags
    if args.update:
        print("[INFO] Dang cap nhat AI Agent Desktop Notifier...")
        script_dir = Path(__file__).resolve().parent.parent
        if IS_WINDOWS:
            local_update = script_dir / "update.ps1"
            if local_update.exists():
                subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(local_update)], check=False)
            else:
                print("[ERROR] Khong tim thay update.ps1 cuc bo. Vui long cap nhat qua release chinh thuc.")
        else:
            local_update = script_dir / "update.sh"
            if local_update.exists():
                subprocess.run(["bash", str(local_update)], check=False)
            else:
                print("[ERROR] Khong tim thay update.sh cuc bo. Vui long cap nhat qua release chinh thuc.")
        return

    if args.uninstall:
        print("[INFO] Dang go cai dat AI Agent Desktop Notifier...")
        script_dir = Path(__file__).resolve().parent.parent
        if IS_WINDOWS:
            candidate = script_dir / "scripts" / "uninstall.ps1"
            local_uninstall = candidate if candidate.exists() else (script_dir / "uninstall.ps1")
            if local_uninstall.exists():
                subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(local_uninstall)], check=False)
            else:
                print("[ERROR] Khong tim thay uninstall.ps1 cuc bo. Vui long go cai dat thu cong.")
        else:
            candidate = script_dir / "scripts" / "uninstall.sh"
            local_uninstall = candidate if candidate.exists() else (script_dir / "uninstall.sh")
            if local_uninstall.exists():
                subprocess.run(["bash", str(local_uninstall)], check=False)
            else:
                print("[ERROR] Khong tim thay uninstall.sh cuc bo. Vui long go cai dat thu cong.")
        return

    if args.install:
        print("[INFO] Dang cai dat AI Agent Desktop Notifier...")
        script_dir = Path(__file__).resolve().parent.parent
        if IS_WINDOWS:
            candidate = script_dir / "scripts" / "install.ps1"
            local_install = candidate if candidate.exists() else (script_dir / "install.ps1")
            if local_install.exists():
                subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(local_install)], check=False)
            else:
                print("[ERROR] Khong tim thay install.ps1 cuc bo.")
        else:
            candidate = script_dir / "scripts" / "install.sh"
            local_install = candidate if candidate.exists() else (script_dir / "install.sh")
            if local_install.exists():
                subprocess.run(["bash", str(local_install)], check=False)
            else:
                print("[ERROR] Khong tim thay install.sh cuc bo.")
        return

    # Resolve once so capture, popup clicks and the Alt+Q queue share the same client.
    if (args.app_name == "Codex" and _is_codex_daemon(args.caller_pid)
            and not is_wayland_session() and not is_remote_x11_session()):
        if args.capture_session and not args.window_id:
            args.window_id = get_current_active_window()
        args.caller_pid = _codex_terminal_pid(
            args.project_hint, args.session_id, args.window_id if args.capture_session else "",
        )
        # The daemon can also inherit an unrelated tmux client's SSH route.
        if args.caller_pid and ssh_relay is not None and not args.from_queue:
            client_env = _read_proc_environ(args.caller_pid)
            if client_env and not os.environ.get(ssh_relay.NO_RELAY_ENV):
                _SSH_CONTEXT = ssh_relay.ssh_context(
                    client_env, latest_lookup=lambda: None, relay_check=lambda: False,
                )
        if args.from_queue or not args.caller_pid:
            args.window_id = ""

    # 1. Session capture mode
    if args.capture_session:
        # Inside an SSH login the active window belongs to the SSH client, so
        # the client's relay captures it; this host's desktop is unrelated.
        if ssh_relay_session():
            if args.session_id and route_ssh_session("capture", args) == "relayed":
                return
            if not (ssh_has_forwarded_display() or ssh_remote_display_allowed()):
                return
        target_wid = ""
        capture_precision = "window"
        c_pid = int(args.caller_pid or 0)
        w_arg = str(args.window_id or "").strip()
        if IS_WINDOWS:
            target_wid = find_windows_console_window(c_pid)
            if target_wid:
                capture_precision = "authoritative"
        # Repeated prompt hooks may arrive while a sibling window is active.
        # Keep the verified identity of this session instead of recapturing it,
        # unless a live caller is confirmed to come from a different host process.
        if not target_wid and args.session_id:
            cached_info = get_session_window_info(args.session_id)
            if cached_info and cached_info.get("precision") == "authoritative":
                keep_cached = True
                cached_window_pid = _cached_entry_window_pid(cached_info)
                if cached_window_pid > 0 and c_pid > 1 and not is_remote_x11_session():
                    ancestors = get_process_ancestors(c_pid)
                    if len(ancestors) > 1 and cached_window_pid not in ancestors:
                        keep_cached = False
                if keep_cached:
                    target_wid = get_session_window(args.session_id)
                    if target_wid:
                        capture_precision = "authoritative"
        if not target_wid and is_wayland_session():
            target_wid = capture_wayland_active_window(
                caller_pid=c_pid,
                project_hint=args.project_hint,
                app_hint=args.app_name,
            )
            if target_wid:
                capture_precision = "authoritative"
        if not target_wid and not w_arg and c_pid > 1 and not IS_WINDOWS and not is_wayland_session():
            # All hook adapters can recover an early X11 capture using xprop
            # through the engine when xdotool is absent. Never do this at Stop.
            w_arg = get_current_active_window()
        if not target_wid and w_arg and is_valid_toplevel_window(w_arg) and is_developer_window(w_arg):
            if is_remote_x11_session():
                target_wid = w_arg
                capture_precision = "authoritative"
            elif c_pid > 1:
                wpid = get_window_pid(w_arg)
                if wpid > 1 and is_pid_in_ancestry(wpid, c_pid):
                    target_wid = w_arg
                    capture_precision = "authoritative"
            else:
                target_wid = w_arg
                capture_precision = "authoritative"

        if not target_wid:
            target_wid = find_target_window(
                window_id_arg=w_arg,
                caller_pid=args.caller_pid,
                project_hint=args.project_hint,
                caller_tty=args.caller_tty,
                terminal_screen=getattr(args, "terminal_screen", ""),
                session_id=args.session_id,
            )
            # A tmux client can belong to an editor with changing tab titles.
            # Keep the verified X11 window token across those title changes.
            if (sys.platform.startswith("linux") and target_wid and target_wid == w_arg
                    and args.app_name == "Codex" and get_tmux_context(c_pid)):
                capture_precision = "authoritative"

        record_notification_trace("capture", app=args.app_name, session=args.session_id,
                                  caller=args.caller_pid, window=target_wid)
        if target_wid and args.session_id:
            save_session_window(
                session_id=args.session_id,
                window_id=target_wid,
                project_hint=args.project_hint,
                pid=args.caller_pid,
                precision=capture_precision,
                app_hint=args.app_name,
            )
        return

    if not notifications_enabled():
        record_notification_trace("disabled", app=args.app_name, session=args.session_id)
        return

    message = clean_text(args.message)

    if not args.from_queue and is_duplicate_event(args.event_id):
        record_notification_trace("duplicate-event", app=args.app_name,
                                  session=args.session_id, event_id=args.event_id)
        return

    # Agents running inside an SSH login notify the SSH client, not this host.
    if not args.from_queue:
        route = route_ssh_session("notify", args, message)
        if route == "relayed":
            return
        if route == "skip":
            record_notification_trace("ssh-skipped", app=args.app_name, session=args.session_id)
            dispatch_webhooks_async(args.app_name, args.title, message)
            return

    # 2. Find the exact target before deduplication so equal messages from
    # different windows remain independent.
    target_window_id = find_target_window(
        window_id_arg=args.window_id,
        caller_pid=args.caller_pid,
        project_hint=args.project_hint,
        caller_tty=args.caller_tty,
        terminal_screen=getattr(args, "terminal_screen", ""),
        session_id=args.session_id,
    )
    record_notification_trace("resolved", app=args.app_name, session=args.session_id,
                              caller=args.caller_pid, window=target_window_id,
                              from_queue=args.from_queue)
    if (
        args.from_queue
        and not target_window_id
        and args.window_id
        and is_valid_toplevel_window(args.window_id)
    ):
        target_window_id = str(args.window_id).strip()

    # 3. Manage pending notification stack, coalesced by exact window.
    queue_key = str(args.queue_key or "").strip() if args.from_queue else ""
    if not queue_key:
        queue_key = get_queue_key(
            session_id=args.session_id,
            window_id=target_window_id,
            caller_pid=args.caller_pid,
            project_hint=args.project_hint,
        )

    if not args.from_queue and not args.event_id and is_duplicate_notification(
        args.app_name,
        args.title,
        message,
        args.dedupe_seconds,
        source_identity=queue_key,
    ):
        return

    notif_item = {
        "key": queue_key,
        "app_name": args.app_name,
        "title": args.title,
        "message": message,
        "questions_json": args.questions_json,
        "urgency": args.urgency,
        "event_type": args.event_type or "info",
        "sound": args.sound,
        "target_window_id": target_window_id,
        "caller_pid": args.caller_pid,
        "project_hint": args.project_hint,
        "session_id": args.session_id,
        "timeout": args.timeout,
        "created_at": time.time(),
    }
    if not args.from_queue:
        generation = save_to_queue(queue_key, notif_item) or 0
    else:
        generation = int(args.generation or 0)

    if not claim_popup(queue_key, generation):
        record_notification_trace("claim-rejected", key=queue_key, generation=generation)
        return
    record_notification_trace("display", key=queue_key, generation=generation,
                              event_id=args.event_id, from_queue=args.from_queue)

    # Sound and webhooks are sent once for the original event, not when an older
    # stacked notification becomes visible again.
    if args.sound and not args.from_queue:
        play_sound_async(args.sound)

    if not args.from_queue:
        dispatch_webhooks_async(args.app_name, args.title, message)

    # 8. Display desktop popup on connected monitors
    show_multi_monitor_popup(
        args.app_name,
        args.title,
        message,
        questions_json=args.questions_json,
        target_window_id=target_window_id,
        timeout=args.timeout,
        caller_pid=args.caller_pid,
        project_hint=args.project_hint,
        session_id=args.session_id,
        queue_key=queue_key,
        generation=generation,
        auto_dismiss_delay=args.auto_dismiss_delay,
        event_type=args.event_type,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
