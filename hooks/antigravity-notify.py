#!/usr/bin/env python3
"""
Antigravity lifecycle hook handler for desktop notifications.
Executes in 0ms, logs diagnostic payload, and triggers multi-monitor popups.
Cross-platform support for Linux and Windows.
"""

import sys
import json
import os
import sqlite3
import tempfile
import subprocess
from pathlib import Path

IS_WINDOWS = sys.platform == "win32" or os.name == "nt"

USER_HOME = os.environ.get("USERPROFILE") or os.environ.get("HOME") or os.path.expanduser("~")
MULTI_NOTIFY = os.path.join(USER_HOME, ".local", "bin", "multi-desktop-notify.py")
PYTHON3 = sys.executable or ("python" if IS_WINDOWS else "/usr/bin/python3")

TRANSIENT_SHELL_NAMES = {
    "sh", "dash", "bash", "zsh", "ash", "ksh", "fish", "env", "timeout",
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "conhost", "conhost.exe", "sh.exe", "bash.exe",
}


def get_event_name(payload):
    """Extract Antigravity hook event name across camelCase and snake_case contracts."""
    if not isinstance(payload, dict):
        return ""
    return str(
        payload.get("hookEventName")
        or payload.get("hook_event_name")
        or payload.get("event")
        or ""
    ).strip()


def resolve_stable_caller_pid():
    """Walk past transient hook wrapper shells to the persistent agent/host PID."""
    ppid = os.getppid()
    if ppid <= 1:
        return ppid

    if IS_WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESSENTRY32W(ctypes.Structure):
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

            kernel32 = ctypes.windll.kernel32
            kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
            kernel32.Process32FirstW.restype = wintypes.BOOL
            kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
            kernel32.Process32NextW.restype = wintypes.BOOL
            kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

            snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
            if snap and snap != ctypes.c_void_p(-1).value:
                tree = {}
                try:
                    pe = PROCESSENTRY32W()
                    pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                    if kernel32.Process32FirstW(snap, ctypes.byref(pe)):
                        while True:
                            tree[int(pe.th32ProcessID)] = (
                                int(pe.th32ParentProcessID),
                                str(pe.szExeFile or "").strip().lower(),
                            )
                            if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                                break
                finally:
                    kernel32.CloseHandle(snap)

                curr = ppid
                visited = set()
                for _ in range(16):
                    if curr <= 1 or curr in visited or curr not in tree:
                        break
                    visited.add(curr)
                    parent, exe = tree[curr]
                    if exe and exe not in TRANSIENT_SHELL_NAMES:
                        return curr
                    curr = parent
        except Exception:
            pass
        return ppid

    curr = ppid
    visited = set()
    for _ in range(16):
        if curr <= 1 or curr in visited:
            break
        visited.add(curr)
        comm = ""
        try:
            with open(f"/proc/{curr}/comm", "r", encoding="utf-8", errors="ignore") as f:
                comm = f.read().strip().lower()
        except OSError:
            comm = ""

        parent = 0
        try:
            with open(f"/proc/{curr}/stat", "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            comm_end = content.rfind(")")
            if comm_end != -1:
                if not comm:
                    comm_start = content.find("(")
                    if comm_start != -1 and comm_start < comm_end:
                        comm = content[comm_start + 1:comm_end].strip().lower()
                rest = content[comm_end + 1:].split()
                if len(rest) >= 2:
                    parent = int(rest[1])
        except (OSError, ValueError):
            break

        if comm and comm not in TRANSIENT_SHELL_NAMES:
            return curr
        if parent <= 1 or parent == curr:
            break
        curr = parent

    return ppid


def resolve_env():
    env = os.environ.copy()
    if IS_WINDOWS:
        return env

    local_bin = os.path.join(USER_HOME, ".local", "bin")
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    if local_bin not in path_parts and os.path.isdir(local_bin):
        path_parts.insert(0, local_bin)
        env["PATH"] = os.pathsep.join(path_parts)

    if not env.get("DISPLAY"):
        for disp in [":1", ":0"]:
            if os.path.exists(f"/tmp/.X11-unix/X{disp.lstrip(':')}"):
                env["DISPLAY"] = disp
                break
        else:
            env["DISPLAY"] = ":1"

    uid = os.getuid() if hasattr(os, "getuid") else 1000
    if not env.get("XDG_RUNTIME_DIR"):
        env["XDG_RUNTIME_DIR"] = f"/run/user/{uid}"

    if not env.get("XAUTHORITY"):
        disp_now = str(env.get("DISPLAY") or "").strip().lower()
        is_forwarded = disp_now.startswith("localhost:") or bool(
            env.get("SSH_CONNECTION") or env.get("SSH_CLIENT")
        )
        xauth_list = (
            [
                os.path.expanduser("~/.Xauthority"),
                f"/run/user/{uid}/.Xauthority",
                f"/run/user/{uid}/gdm/Xauthority",
            ]
            if is_forwarded
            else [
                f"/run/user/{uid}/gdm/Xauthority",
                os.path.expanduser("~/.Xauthority"),
                f"/run/user/{uid}/.Xauthority",
            ]
        )
        for xauth_path in xauth_list:
            if os.path.exists(xauth_path):
                env["XAUTHORITY"] = xauth_path
                break
    return env


def get_active_window_id(env=None):
    if IS_WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes
            ctypes.windll.user32.GetForegroundWindow.restype = wintypes.HWND
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if hwnd:
                return str(hwnd)
        except Exception:
            pass
        return ""
    if os.path.exists(MULTI_NOTIFY):
        try:
            res = subprocess.run(
                [PYTHON3, MULTI_NOTIFY, "--x11-active-window"],
                capture_output=True, text=True, timeout=1, env=env, check=False,
            )
            if res.returncode == 0 and res.stdout.strip().isdigit():
                return res.stdout.strip()
        except Exception:
            pass
    try:
        return subprocess.run(["xdotool", "getactivewindow"], capture_output=True, text=True, timeout=1, env=env).stdout.strip()
    except Exception:
        return ""


def conversation_database_candidates(payload):
    """Return bounded, cross-platform locations for Antigravity metadata."""
    candidates = []
    configured = os.environ.get("ANTIGRAVITY_CONVERSATIONS_DB")
    if configured:
        candidates.append(Path(os.path.expandvars(os.path.expanduser(configured))))

    transcript_path = payload.get("transcriptPath") or payload.get("transcript_path")
    if transcript_path:
        transcript = Path(os.path.expandvars(os.path.expanduser(str(transcript_path))))
        for parent in list(transcript.parents)[:8]:
            candidates.append(parent / "conversation_summaries.db")

    home = Path(USER_HOME)
    candidates.extend([
        home / ".gemini" / "antigravity-cli" / "conversation_summaries.db",
        home / ".gemini" / "antigravity" / "conversation_summaries.db",
        home / ".gemini" / "antigravity-ide" / "conversation_summaries.db",
    ])

    unique = []
    seen = set()
    for candidate in candidates:
        key = os.path.normcase(os.path.abspath(str(candidate)))
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def explicit_conversation_scope(payload):
    """Return True for root, False for subagent, or None when unspecified."""
    subagent_marker = payload.get("isSubagent", payload.get("is_subagent"))
    if subagent_marker is True or str(subagent_marker).lower() == "true":
        return False

    parent_keys = ("parentConversationId", "parent_conversation_id")
    depth_keys = ("nestingDepth", "nesting_depth")
    parent_present = any(key in payload for key in parent_keys)
    depth_present = any(key in payload for key in depth_keys)
    parent_id = next((payload.get(key) for key in parent_keys if key in payload), None)
    depth_value = next((payload.get(key) for key in depth_keys if key in payload), None)

    if str(parent_id or "").strip():
        return False
    if depth_present:
        try:
            if int(depth_value or 0) != 0:
                return False
        except (TypeError, ValueError):
            return None

    if subagent_marker is False or str(subagent_marker).lower() == "false":
        return True
    if parent_present and depth_present:
        return True
    return None


def is_root_antigravity_conversation(payload):
    """Fail closed unless the payload or local metadata proves this is a root."""
    explicit_scope = explicit_conversation_scope(payload)
    if explicit_scope is False:
        return False

    conversation_id = str(
        payload.get("conversationId")
        or payload.get("session_id")
        or payload.get("sessionId")
        or ""
    ).strip()
    if not conversation_id:
        return False

    for database_path in conversation_database_candidates(payload):
        if not database_path.is_file():
            continue
        connection = None
        try:
            database_uri = database_path.resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(database_uri, uri=True, timeout=0.2)
            row = connection.execute(
                "SELECT parent_conversation_id, nesting_depth "
                "FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (conversation_id,),
            ).fetchone()
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            continue
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass

        if row is None:
            continue
        parent_id, depth_value = row
        try:
            nesting_depth = int(depth_value or 0)
        except (TypeError, ValueError):
            return False
        database_scope = not str(parent_id or "").strip() and nesting_depth == 0
        return database_scope

    return explicit_scope is True


def is_genuine_antigravity_completion(payload):
    """
    Verify if the root Antigravity agent has completed its turn and is waiting
    for the user's next prompt, ignoring errors, cancellations, subagents,
    non-idle stops, and pending ask_question modals.
    """
    if payload.get("fullyIdle") is not True:
        return False

    if payload.get("error"):
        return False

    term_reason = str(payload.get("terminationReason") or "").upper()
    if term_reason in ("ERROR", "USER_CANCELED"):
        return False

    if get_event_name(payload) != "Stop":
        return False

    if not is_root_antigravity_conversation(payload):
        return False

    transcript_path = payload.get("transcriptPath") or payload.get("transcript_path")
    if transcript_path:
        raw_path = str(transcript_path)
        candidate_paths = list(dict.fromkeys([
            raw_path.replace("transcript_full.jsonl", "transcript.jsonl"),
            raw_path,
        ]))
        for path in candidate_paths:
            if os.path.exists(path):
                try:
                    with open(path, "rb") as f:
                        f.seek(0, os.SEEK_END)
                        size = f.tell()
                        f.seek(max(0, size - 65536), os.SEEK_SET)
                        chunk = f.read().decode("utf-8", errors="ignore")

                    lines = [l.strip() for l in chunk.splitlines() if l.strip()]
                    for line in reversed(lines):
                        try:
                            step = json.loads(line)
                        except Exception:
                            continue
                        if step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE":
                            tool_calls = step.get("tool_calls") or []
                            if any("ask" in (tc.get("name") or "").lower() for tc in tool_calls):
                                return False
                            break
                except Exception:
                    pass
                break

    return True


def main():
    # 0. Read stdin
    try:
        raw_payload = sys.stdin.read()
    except Exception:
        raw_payload = ""

    if not raw_payload.strip():
        print("{}")
        sys.exit(0)

    try:
        data = json.loads(raw_payload)
    except Exception:
        data = {}

    if not isinstance(data, dict):
        data = {}

    event_name = get_event_name(data)
    notif_type = data.get("notificationType") or data.get("notification_type")

    # Debug log (opt-in only with bounded size and private permissions)
    if os.environ.get("DEBUG_ANTIGRAVITY_HOOK") == "1":
        try:
            log_dir = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TEMP") or tempfile.gettempdir()
            log_path = os.path.join(log_dir, "antigravity_hook_debug.log")
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(log_path, flags, 0o600)
            with open(fd, "a", encoding="utf-8") as f:
                f.write(f"[{os.getpid()}] event={event_name}\n")
        except Exception:
            pass

    # 1. Fast-path: Ignore background, subagent, and non-actionable events
    if (
        os.environ.get("AGENT2AGENTS_INITIALIZING") == "1"
        or os.environ.get("A2A_SILENT") == "1"
        or notif_type in ["idle_prompt", "agent_needs_input", "agent_completed"]
        or event_name in ["idle_prompt", "agent_needs_input", "SubagentStop"]
    ):
        print('{"decision": "allow"}' if "toolCall" in data else "{}")
        sys.exit(0)

    # 2. Extract metadata
    conversation_id = str(data.get("conversationId") or data.get("session_id") or data.get("sessionId") or "")
    workspace_paths = data.get("workspacePaths") or []
    project_hint = os.path.basename(workspace_paths[0]) if workspace_paths else os.path.basename(os.getcwd())

    tool_call = data.get("toolCall") or {}
    tool_name = tool_call.get("name") or data.get("tool_name") or ""
    tool_args = tool_call.get("args") or data.get("tool_input") or {}

    # 3. PreInvocation - early session capture
    if "invocationNum" in data or event_name == "PreInvocation":
        if conversation_id and os.path.exists(MULTI_NOTIFY):
            env = resolve_env()
            try:
                inv_num = int(data.get("invocationNum") or 0)
            except (TypeError, ValueError):
                inv_num = 0
            caller_win = get_active_window_id(env) if inv_num <= 1 else ""
            caller_pid = resolve_stable_caller_pid()
            cmd = [
                PYTHON3, MULTI_NOTIFY,
                "--capture-session",
                "--app-name=Antigravity",
                f"--session-id={conversation_id}",
                f"--window-id={caller_win}",
                f"--caller-pid={caller_pid}",
                f"--project-hint={project_hint}",
            ]
            creationflags = 0x08000000 if IS_WINDOWS else 0
            try:
                subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=creationflags, timeout=4, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
        print("{}")
        sys.exit(0)

    # 4. Check Question tool vs Completion vs Other tools
    is_question = tool_name in ["ask_question", "AskUserQuestion", "ask_user"] or ("ask" in tool_name.lower())
    is_completion = False if is_question else is_genuine_antigravity_completion(data)
    event_type = "info"

    if "toolCall" in data and not is_question:
        if os.path.exists(MULTI_NOTIFY):
            try:
                creationflags = 0x08000000 if IS_WINDOWS else 0
                subprocess.run(
                    [PYTHON3, MULTI_NOTIFY, f"--session-id={conversation_id}", "--dismiss"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    timeout=1,
                    creationflags=creationflags,
                )
            except Exception:
                pass
        print('{"decision": "allow"}')
        sys.exit(0)

    if not is_question and not is_completion:
        print('{"decision": "allow"}' if "toolCall" in data else "{}")
        sys.exit(0)

    # 5. Build Notification Details
    title = "Antigravity"
    message = "Antigravity đang chờ bạn."
    urgency = "normal"
    sound = "" if IS_WINDOWS else "/usr/share/sounds/freedesktop/stereo/complete.oga"
    questions_json = ""
    timeout = 0
    is_pre_tool = False

    if is_question:
        is_pre_tool = True
        event_type = "question"
        title = "Antigravity: Câu hỏi"
        urgency = "critical"
        if not IS_WINDOWS:
            sound = "/usr/share/sounds/freedesktop/stereo/dialog-warning.oga"
        questions_json = json.dumps(tool_args) if tool_args else ""
        q_text = ""
        if isinstance(tool_args, dict):
            if "questions" in tool_args and isinstance(tool_args["questions"], list):
                q_text = " | ".join(q.get("question", "") for q in tool_args["questions"] if isinstance(q, dict) and q.get("question"))
            elif "question" in tool_args:
                q_text = str(tool_args["question"])
            elif "prompt" in tool_args:
                q_text = str(tool_args["prompt"])
        message = q_text or "Antigravity đang đặt câu hỏi cho bạn."

    elif is_completion:
        event_type = "complete"
        title = "Antigravity: Hoàn thành"
        urgency = "normal"
        if not IS_WINDOWS:
            sound = "/usr/share/sounds/freedesktop/stereo/complete.oga"
        message = "Antigravity đã hoàn thành trả lời."

    # Print response to agent loop immediately
    print('{"decision": "allow"}' if is_pre_tool else "{}")
    sys.stdout.flush()

    # 6. Trigger popup asynchronously with a stable non-shell ancestor PID
    if os.path.exists(MULTI_NOTIFY):
        env = resolve_env()
        caller_pid = resolve_stable_caller_pid()
        cmd = [
            PYTHON3, MULTI_NOTIFY,
            "--app-name=Antigravity",
            f"--title={title}",
            f"--message={message}",
            f"--questions-json={questions_json}",
            f"--urgency={urgency}",
            f"--event-type={event_type}",
            f"--caller-pid={caller_pid}",
            f"--project-hint={project_hint}",
            f"--session-id={conversation_id}",
            f"--timeout={timeout}",
        ]
        if sound:
            cmd.append(f"--sound={sound}")

        creationflags = 0x08000000 if IS_WINDOWS else 0
        start_session = False if IS_WINDOWS else True
        subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=start_session,
            creationflags=creationflags,
        )

    sys.exit(0)


if __name__ == "__main__":
    main()
