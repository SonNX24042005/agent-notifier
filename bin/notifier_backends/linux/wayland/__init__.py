"""Managed Wayland banners without X11-only positioning or window hints."""

CAN_PLACE_WINDOWS = False


def configure_window(window, gdk):
    """Let the compositor manage a single interactive toplevel."""
    # Gtk.Window.move(), stick() and EWMH hints cannot place native Wayland windows.
    window.set_resizable(False)
