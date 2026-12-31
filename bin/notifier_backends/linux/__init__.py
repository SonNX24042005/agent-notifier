"""Select Linux display backends before GTK opens a display."""

import os


def get_gdk_backends(environ=None):
    """Return an ordered backend list, including fallback in automatic mode."""
    env = os.environ if environ is None else environ
    override = str(env.get("NOTIFY_BACKEND", "")).strip().lower()
    if override == "wayland":
        return ("wayland",)
    if override in ("x11", "xwayland"):
        return ("x11",)
    if env.get("NOTIFY_FORCE_WAYLAND") == "1":
        return ("wayland",)

    session = str(env.get("XDG_SESSION_TYPE", "")).strip().lower()
    has_x11 = bool(env.get("DISPLAY"))
    has_wayland = session == "wayland" or (session != "x11" and bool(env.get("WAYLAND_DISPLAY")))
    if has_x11:
        return ("x11", "wayland") if has_wayland else ("x11",)
    return ("wayland",) if has_wayland else ()


def get_display_backend(display):
    """Use the opened GDK display, rather than the desktop session, for placement."""
    from . import wayland, x11

    gtype = getattr(display, "__gtype__", None)
    display_type = str(getattr(gtype, "name", type(display).__name__)).lower()
    return x11 if "x11" in display_type else wayland
