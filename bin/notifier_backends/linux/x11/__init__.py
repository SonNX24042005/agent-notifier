"""X11 and XWayland overlay hints and monitor placement."""

CAN_PLACE_WINDOWS = True


def configure_window(window, gdk):
    """Keep banners above normal windows without taking focus when mapped."""
    window.set_keep_above(True)
    window.set_skip_taskbar_hint(True)
    window.set_skip_pager_hint(True)
    window.set_type_hint(gdk.WindowTypeHint.NOTIFICATION)
    window.stick()

    def make_sticky(widget, *args):
        widget.stick()

    window.connect("realize", make_sticky)
    window.connect("map", make_sticky)
