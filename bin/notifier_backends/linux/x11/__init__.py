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


def register_popup_focus(window, gdk, forwarded, on_focus):
    """Route an X11 shortcut to the same action as the forwarded banner's button."""
    from .window_system import FOCUS_PROPERTY, POPUP_PROPERTY

    def mark_popup(widget):
        import gi
        gi.require_version("GdkX11", "3.0")
        from gi.repository import GdkX11
        GdkX11.X11Window.set_utf8_property(
            widget.get_window(), POPUP_PROPERTY, "forwarded" if forwarded else "local",
        )

    window.connect("realize", mark_popup)
    if not forwarded:
        return

    focus_atom = gdk.Atom.intern(FOCUS_PROPERTY, False)

    def on_property_change(widget, event):
        if event.state == gdk.PropertyState.NEW_VALUE and event.atom == focus_atom:
            event_time = int(getattr(event, "time", 0) or 0)
            on_focus(event_time) if event_time else on_focus()
        return False

    window.add_events(gdk.EventMask.PROPERTY_CHANGE_MASK)
    window.connect("property-notify-event", on_property_change)
