# AI agent desktop notifier (anoti)

[Tiếng Việt](README_vi.md)

Multi-monitor desktop notification overlay with 1-click window focus for AI coding agents (**Claude Code**, **Google Antigravity**, and **OpenAI Codex**) on **Linux** (X11 / Wayland) and **Windows** (10 / 11).

Never miss an AI agent asking for permission, waiting for input, or completing a task while you work in other windows.

---

## Key features

- **Multi-monitor overlay**: Displays floating notification banners across all connected monitors with an audible alert, ensuring you notice it regardless of which screen you are looking at.
- **1-click window focus (`Alt + Q`)**: Click *"Go to window"* or press `Alt + Q` (or run `anoti focus`) to switch immediately to the terminal, IDE or Claude desktop window where the agent is waiting. If the source window cannot be identified or activated, the button briefly shows why and the notification stays in the queue.
  On Linux X11, Codex sessions sharing an app server use the foreground terminal for their project. If several windows belong to one editor, send a prompt from the intended window to capture it. An ambiguous attached tmux session will not open another terminal.
- **Auto-dismiss on focus**: Automatically closes the popup banner as soon as you focus the agent's window.
- **Queue management**: Stacks notifications when multiple agents or tasks are running. Resolving one notification immediately shows the next pending one.
- **Mobile and chat webhooks**: Optionally relays notifications to your phone or team channels (Slack, Discord, Bark, ntfy, Lark/Feishu, DingTalk) when you step away from your computer.
- **Notifications over SSH**: When an agent runs on a machine you reach over SSH (terminal, Zed remote, VS Code Remote-SSH), the popup appears on the computer you are SSHing from and *"Go to window"* focuses your SSH window. The remote machine shows nothing.
- **Cross-platform**: Works seamlessly on both Linux (Ubuntu, Debian, Fedora, Arch) and Windows (10, 11).

---

## Supported AI agents

- **Claude Code**
- **Google Antigravity** (`agy`)
- **OpenAI Codex**

Hooks are automatically configured during installation or can be refreshed at any time using `anoti setup-hooks`.

For Codex CLI, open `/hooks` and review the new `PreToolUse` hook for `notify.py`. Trust it to see a popup when Codex calls `request_user_input` or `request_user_input_async`. Reopen Codex if the hook is missing from the list. Questions written in ordinary chat text do not trigger this hook.

---

## Quick installation

**Known limitation in v1.4.2.** On a fresh installation, the `.deb` hooks look for the engine in the user profile, and the Windows bundle may try to run the Codex hook with `anoti.exe` as its Python interpreter. Both can prevent notifications. For agent hooks, use the source installation in option 2 below on each machine.

### Windows

- **Option 1: Graphical installer**:
  Download and run `anoti-setup.exe` from [GitHub Releases](https://github.com/SonNX24042005/agent-notifier/releases). The installer automatically sets up the application and agent hooks.

- **Option 2: One-line PowerShell command**:
  Run the following in PowerShell:
  ```powershell
  irm https://raw.githubusercontent.com/SonNX24042005/agent-notifier/master/scripts/install.ps1 | iex
  ```

### Linux (Ubuntu / Debian / Fedora / Arch)

- **Option 1: Debian / Ubuntu package**:
  Download the latest `.deb` package from [GitHub Releases](https://github.com/SonNX24042005/agent-notifier/releases) and install:
  ```bash
  sudo apt install ./ai-agent-desktop-notifier_1.4.2_all.deb
  anoti setup-hooks
  ```

- **Option 2: One-line terminal command**:
  Run the following in your terminal:
  ```bash
  curl -fsSL https://raw.githubusercontent.com/SonNX24042005/agent-notifier/master/scripts/install.sh | bash
  ```

On Ubuntu/Debian, installation and updates automatically install missing Python 3.11+, GTK3, Tkinter, AT-SPI, X11 tools, notification and sound dependencies through APT. Administrator authentication may be requested by Ubuntu. Setup checks everything again and stops if a required dependency is still missing. Other Linux distributions require the equivalent packages from their package manager. Source installation on Windows installs Python with Tkinter through WinGet when needed; the `.exe` installer bundles its runtime.

For a local checkout, `bash scripts/ensure-dependencies.sh --check` checks dependencies without changes; `bash scripts/install.sh --deps-only` installs only missing dependencies. `AUTO_INSTALL_DEPS=0` disables automatic package installation.

After installation, reload your editor window (e.g., in VS Code press `Ctrl + Shift + P` and choose `Developer: Reload Window`). Restart terminal agents so their next session captures the source window.

---

## Usage and CLI commands

The `anoti` command-line utility is available system-wide after installation:

```bash
# Focus the agent window awaiting input
anoti focus

# Set up or update hooks for all supported agents
anoti setup-hooks

# Send a test notification across monitors
anoti test

# Check integration status for AI agents
anoti status

# Run system health diagnostics
anoti doctor

# View notification and webhook configuration
anoti config

# Update to the latest version
anoti update

# Show notifications from agents on an SSH host here
anoti ssh-setup myserver

# Cleanly uninstall
anoti uninstall
```

### Enable or disable all notifications

```bash
anoti --disable               # Turn off popups, sound and webhooks
anoti --enable                # Turn notifications back on
anoti --toggle                # Switch between on and off
anoti --notifications=status  # Show the saved state
```

The commands `anoti disable`, `anoti enable` and `anoti toggle` are equivalent. The switch applies to every agent on Linux (X11 or Wayland) and Windows, and persists in `~/.config/ai-agent-notifier/config.json` under `notifications.enabled`. Notifications are enabled by default, including installations with an older configuration.

Disabling closes active overlays at the next UI check (every 250 ms). New events are ignored without sound, webhooks or queue entries, so enabling does not replay them. Existing pending items remain available to `anoti focus` but stop appearing automatically. `anoti status` also shows the switch; `anoti test` respects it. Installing or updating retains the saved setting.

### Shortcuts on the popup banner

- `Enter` / `Space` / `F`: Focus the target window.
- `Esc` / `Q`: Dismiss the current notification.
- On Linux, `Alt + Q` focuses the source of the current notification and closes it after the switch succeeds. Press again for the next pending notification. If none remain, the active window stays unchanged.

Keyboard shortcuts work while the popup has keyboard focus. The popup allows focus after user interaction and requests no focus when it first appears.

### Linux display backends

X11 and XWayland show a banner on each monitor. On a Wayland session with XWayland available, the renderer tries X11 first and falls back to native Wayland during initialization. Native Wayland shows one managed banner; the compositor chooses its position. Closing the banner works independently of window focus integration. Exact focus and auto-dismiss on GNOME Wayland use the bundled GNOME Shell extension; other Wayland desktops depend on the available compositor/accessibility APIs.

To select a backend for diagnosis:

```bash
NOTIFY_BACKEND=x11 anoti test
NOTIFY_BACKEND=wayland anoti test
DEBUG_NOTIFY=1 anoti test
```

Click **Đóng** or the card outside its buttons to dismiss a Linux banner. All its monitor copies close before queue updates, including when a queue write fails. Run `anoti doctor` to check missing or outdated backend modules. Source installations must include `bin/notifier_backends/` beside the engine; the install, update and packaging scripts copy it automatically.

When `xdotool` or `wmctrl` is unavailable on X11, the engine uses `xprop` for window enumeration and names, and an isolated libX11 helper for activation. It clears a notification after a focus request only when the target window is confirmed active.

X11 session capture also uses `xprop` when a hook cannot obtain the active window. It verifies the window's process ancestry and stores a per-window token, so windows sharing a PID or title remain distinct even after their titles change. Existing verified sessions keep their source window when another window is foreground. Submit a new prompt or restart an agent to repair a session captured by an older version; unresolved notifications keep their existing queue entries.

### Notifications over SSH

Install anoti on both computers: the one you SSH from (the client) and the SSH host where the agents run. Then, on the client, run once per host, using the name you type after `ssh`:

```bash
anoti ssh-setup myserver          # or user@myserver
```

This command:

- adds `RemoteForward 127.0.0.1:47821 127.0.0.1:47821` for the host to `~/.ssh/config` (inside a marked block, after a backup of the file);
- stores a random token on the host through `ssh` (`~/.config/ai-agent-notifier/relay-client.json`);
- starts a small relay on the client that listens only on `127.0.0.1` and starts automatically at login (Linux autostart, Windows logon).

Close and reopen your SSH connections, including Zed and VS Code remote windows, so the tunnel is created. In a new SSH session on the host, `anoti relay status` shows whether the relay is reachable, and `anoti test` sends a notification to the client.

Agents inside tmux follow the tmux client you used last: typing through an SSH client sends notifications to that client, even when the tmux session was started at the host's own desktop, and typing at the host's desktop shows them there.

If the relay is unavailable, the host normally skips the popup and still runs its webhooks. With X11 forwarding (`ssh -X`), the host can display the banner on the client. Update anoti on both machines so `Alt + Q` on the client can activate the frontmost forwarded banner. The host verifies the window switch and removes the notification from its own queue.

Setting `"ssh": {"remote_display": true}` in the host's `config.json` also allows the host to display a popup. When a forwarded display has disconnected, a session such as tmux can use the host's running desktop instead.

```bash
anoti relay status                 # relay state, autostart, configured hosts
anoti relay restart                # restart after changes
anoti ssh-setup --remove myserver  # remove the host's block and token
```

Only one SSH connection per host can own the tunnel port; later connections to the same host print a forwarding warning and their notifications use the first connection's tunnel. Uninstalling anoti removes the relay, its autostart entry and the anoti blocks in `~/.ssh/config`; run `anoti ssh-setup --remove <host>` first to delete the token stored on a host.

---

## Webhook setup (optional)

To receive notifications on mobile devices or chat apps when away from your desk, configure webhooks via `anoti config` or by editing `~/.config/ai-agent-notifier/config.json`:

```json
{
  "notifications": {"enabled": true},
  "webhooks": {
    "slack": "https://hooks.slack.com/services/YOUR/WEBHOOK/URL",
    "discord": "https://discord.com/api/webhooks/YOUR/WEBHOOK/URL",
    "bark": "https://api.day.app/YOUR_KEY",
    "ntfy": "https://ntfy.sh/your_topic"
  }
}
```

---

## License

Distributed under the [MIT License](LICENSE).
