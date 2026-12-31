#!/usr/bin/env bash
# Shared prerequisite checks for Linux installation and updates.
set -e

notifier_missing=()
notifier_packages=()

notifier_need() {
    notifier_missing+=("$1")
    shift
    local package known present
    for package in "$@"; do
        present=0
        for known in "${notifier_packages[@]}"; do
            [ "$known" != "$package" ] || present=1
        done
        [ "$present" -eq 1 ] || notifier_packages+=("$package")
    done
}

notifier_check_dependencies() {
    notifier_missing=()
    notifier_packages=()
    local command sound_found=0
    for command in python3 git jq xdotool wmctrl; do
        command -v "$command" >/dev/null 2>&1 || notifier_need "$command" "$command"
    done
    command -v xprop >/dev/null 2>&1 || notifier_need xprop x11-utils
    command -v notify-send >/dev/null 2>&1 || notifier_need notify-send libnotify-bin
    for command in gdbus gsettings; do
        command -v "$command" >/dev/null 2>&1 || notifier_need "$command" libglib2.0-bin
    done
    if command -v python3 >/dev/null 2>&1; then
        python3 -c 'import sys, tomllib; assert sys.version_info >= (3, 11)' >/dev/null 2>&1 || notifier_need 'Python 3.11+ with tomllib' python3
        python3 -c "import gi; gi.require_version('Gtk', '3.0'); from gi.repository import Gtk, Gdk, GLib, Pango" >/dev/null 2>&1 || notifier_need GTK3 python3-gi gir1.2-gtk-3.0
        python3 -c "import gi; gi.require_version('Atspi', '2.0'); from gi.repository import Atspi" >/dev/null 2>&1 || notifier_need AT-SPI python3-gi gir1.2-atspi-2.0
        python3 -c 'import tkinter' >/dev/null 2>&1 || notifier_need Tkinter python3-tk
        python3 -c "import ctypes, ctypes.util; ctypes.CDLL(ctypes.util.find_library('X11') or 'libX11.so.6')" >/dev/null 2>&1 || notifier_need libX11 libx11-6
    else
        notifier_need 'Python GUI modules' python3-gi gir1.2-gtk-3.0 gir1.2-atspi-2.0 python3-tk libx11-6
    fi
    for command in paplay pw-play canberra-gtk-play aplay; do
        if command -v "$command" >/dev/null 2>&1; then sound_found=1; break; fi
    done
    [ "$sound_found" -eq 1 ] || notifier_need 'Sound player' pulseaudio-utils
    [ -f /usr/share/sounds/freedesktop/stereo/complete.oga ] || notifier_need 'Notification sounds' sound-theme-freedesktop
}

notifier_ensure_dependencies() {
    local mode="${1:---install}"
    case "$mode" in --install|--check) ;; *) echo "Usage: ensure-dependencies.sh [--install|--check]" >&2; return 2 ;; esac
    notifier_check_dependencies
    if [ "${#notifier_missing[@]}" -eq 0 ]; then
        echo '[OK] All notification dependencies are available.'
        return 0
    fi
    echo "Missing dependencies: ${notifier_missing[*]}"
    if [ "$mode" = --check ] || [ "${AUTO_INSTALL_DEPS:-1}" = 0 ]; then
        echo "Install packages: ${notifier_packages[*]}" >&2
        return 1
    fi
    if ! command -v apt-get >/dev/null 2>&1; then
        echo 'Automatic installation currently supports Ubuntu/Debian. Install the listed dependencies with your package manager.' >&2
        return 1
    fi
    local privilege=()
    if [ "$(id -u)" -ne 0 ]; then
        if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
            privilege=(sudo -n)
        elif command -v sudo >/dev/null 2>&1 && { [ -t 0 ] || [ -t 1 ]; }; then
            privilege=(sudo)
        elif [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && command -v pkexec >/dev/null 2>&1; then
            privilege=(pkexec)
        else
            echo 'Administrator authentication is required. Run this installer in a terminal with sudo available.' >&2
            return 1
        fi
    fi
    echo "Installing missing packages: ${notifier_packages[*]}"
    if ! "${privilege[@]}" apt-get update || ! "${privilege[@]}" apt-get install -y "${notifier_packages[@]}"; then
        echo 'Dependency installation failed; notification setup has been stopped.' >&2
        return 1
    fi
    notifier_check_dependencies
    if [ "${#notifier_missing[@]}" -ne 0 ]; then
        echo "Dependencies are still unavailable: ${notifier_missing[*]}. Use Python 3.11+ outside a virtual environment with the system GUI packages." >&2
        return 1
    fi
    echo '[OK] Installed and verified all notification dependencies.'
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    notifier_ensure_dependencies "$@"
fi
