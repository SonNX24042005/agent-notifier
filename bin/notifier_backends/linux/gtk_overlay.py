"""Shared GTK3 card rendering; display-specific behavior lives in x11/ and wayland/."""

import os
import re
import sys

from . import get_display_backend, get_gdk_backends, x11


def initialize_gtk(environ=None):
    """Select all candidate backends before importing GTK, then initialize once."""
    env = os.environ if environ is None else environ
    backends = get_gdk_backends(env)
    if not backends:
        raise RuntimeError("No Linux display backend is available")
    previous = os.environ.get("GDK_BACKEND")
    os.environ["GDK_BACKEND"] = ",".join(backends)
    try:
        import gi
        gi.require_version("Gdk", "3.0")
        gi.require_version("Gtk", "3.0")
        gi.require_version("Pango", "1.0")
        from gi.repository import Gdk, GLib, Gtk, Pango

        Gdk.set_allowed_backends(",".join(backends))
        if not Gtk.init_check()[0]:
            raise RuntimeError("GTK could not open a display")
        display = Gdk.Display.get_default()
        if display is None:
            raise RuntimeError("GTK did not provide a display")
        return Gdk, GLib, Gtk, Pango, display
    finally:
        if previous is None:
            os.environ.pop("GDK_BACKEND", None)
        else:
            os.environ["GDK_BACKEND"] = previous


def show_popup(engine, app_name, title, message, questions_json="", target_window_id="", timeout=0, caller_pid=0, project_hint="", session_id="", queue_key="", generation=0, auto_dismiss_delay=0.0, event_type=""):
    """Renders dark-themed notification overlay across connected displays on Linux via GTK3."""
    notification_settings = engine.get_notification_settings()
    if not notification_settings[0]:
        return
    display_text = engine.extract_summary_from_payload(questions_json, message)

    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        engine.send_fallback_notify(app_name, title, display_text or "AI Agent đang chờ bạn.", urgency="normal", timeout=timeout)
        return

    windows = []
    sources = []
    closing = [False]
    persist_dismissal = [True]
    style_provider = None
    screen = None

    try:
        Gdk, GLib, Gtk, Pango, display = initialize_gtk()
        if not display:
            engine.send_fallback_notify(app_name, title, display_text or "AI Agent đang chờ bạn.", urgency="normal", timeout=timeout)
            return

        display_type = type(display).__name__
        backend = get_display_backend(display)
        can_place_windows = backend.CAN_PLACE_WINDOWS

        n_monitors = display.get_n_monitors()
        target_monitors = engine.get_target_monitor_indices(n_monitors, can_place_windows)
        if not target_monitors:
            raise RuntimeError("No monitors are available for the notification overlay")

        is_debug = os.environ.get("DEBUG_NOTIFY") == "1"
        if is_debug:
            print(f"[multi-desktop-notify] display={display_type}, can_place={can_place_windows}, target_monitors={target_monitors}/{n_monitors}")

        bg_color = "#18181b"
        border_color = "#3b82f6"
        title_color = "#ffffff"
        msg_color = "#e4e4e7"

        css = f"""
        window.notification-window {{
            background-color: transparent;
            border: none;
        }}
        .notification-card {{
            background-color: {bg_color};
            border: 1.5px solid {border_color};
            border-radius: 14px;
        }}
        .banner-box {{
            padding: 10px 16px;
        }}
        .agent-badge {{
            color: #60a5fa;
            font-size: 11px;
            font-weight: bold;
            letter-spacing: 0.5px;
        }}
        .category-tag {{
            font-size: 11px;
            font-weight: bold;
            letter-spacing: 0.5px;
        }}
        .queue-badge {{
            color: #a1a1aa;
            font-size: 11px;
            font-weight: bold;
            background-color: #27272a;
            border-radius: 4px;
            padding: 1px 6px;
        }}
        .tag-question {{
            color: #fbbf24;
        }}
        .tag-permission {{
            color: #f43f5e;
        }}
        .tag-complete {{
            color: #34d399;
        }}
        .tag-info {{
            color: #38bdf8;
        }}
        .topic-title {{
            color: {title_color};
            font-size: 14px;
            font-weight: bold;
        }}
        .msg-text {{
            color: {msg_color};
            font-size: 13px;
            margin-top: 2px;
            margin-bottom: 2px;
        }}
        button.focus-btn {{
            background-color: #2563eb;
            color: #ffffff;
            font-weight: bold;
            border-radius: 6px;
            padding: 6px 14px;
            border: none;
            font-size: 12px;
        }}
        button.focus-btn:hover {{
            background-color: #1d4ed8;
        }}
        button.close-btn {{
            background-color: #3f3f46;
            color: #e4e4e7;
            border-radius: 6px;
            padding: 6px 12px;
            border: none;
            font-size: 12px;
        }}
        button.close-btn:hover {{
            background-color: #52525b;
        }}
        """.encode("utf-8")

        style_provider = Gtk.CssProvider()
        style_provider.load_from_data(css)
        screen = Gdk.Screen.get_default()
        Gtk.StyleContext.add_provider_for_screen(
            screen,
            style_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        focus_request = engine.AsyncWindowFocusRequest()
        focus_buttons = []
        focus_feedback_token = [0]

        def set_focus_pending(pending, label=None):
            focus_feedback_token[0] += 1
            if label is None:
                label = engine.FOCUS_BUTTON_PENDING_LABEL if pending else engine.FOCUS_BUTTON_LABEL
            for button in focus_buttons:
                try:
                    button.set_label(label)
                    button.set_sensitive(not pending)
                except Exception:
                    pass

        def show_focus_failure(resolved_target):
            # Tell the user the click was handled, then restore the normal
            # label unless a newer request or feedback replaced it meanwhile.
            set_focus_pending(False, label=engine.focus_failure_label(resolved_target))
            token = focus_feedback_token[0]

            def restore_focus_label():
                if not closing[0] and focus_feedback_token[0] == token:
                    set_focus_pending(False)
                return False

            sources.append(GLib.timeout_add(engine.FOCUS_FAILURE_FEEDBACK_MS, restore_focus_label))

        def handle_close_only(dismiss=True):
            if closing[0]:
                return False
            closing[0] = True
            persist_dismissal[0] = dismiss
            # Hide every monitor before queue locks or disk writes can block.
            for window in windows:
                try:
                    window.hide()
                except Exception:
                    pass
            Gtk.main_quit()
            return False

        def finish_focus_and_close():
            return handle_close_only()

        def handle_focus_and_close(event_time=0):
            if closing[0]:
                return

            req_kwargs = {
                "target_window_id": target_window_id,
                "caller_pid": caller_pid,
                "project_hint": project_hint,
                "session_id": session_id,
                "app_hint": app_name,
            }
            ts = int(event_time or 0) & 0xFFFFFFFF
            if ts:
                req_kwargs["event_time"] = ts
            started = focus_request.request(**req_kwargs)
            if started:
                set_focus_pending(True)

        for i in target_monitors:
            monitor = display.get_monitor(i)
            work = monitor.get_workarea()
            geom = monitor.get_geometry()

            base_area = work if (work.width > 0 and work.height > 0) else geom
            geo_dict = {
                "x": base_area.x,
                "y": base_area.y,
                "width": base_area.width,
                "height": base_area.height,
            }

            win_width = int(min(560, max(460, geo_dict["width"] * 0.30)))

            win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
            win.set_decorated(False)
            win.get_style_context().add_class("notification-window")
            win.set_app_paintable(True)
            win.set_title(f"{app_name}: {title}")
            win.set_accept_focus(True)
            win.set_focus_on_map(False)
            screen = win.get_screen()
            if screen:
                visual = screen.get_rgba_visual()
                if visual:
                    win.set_visual(visual)
            win.set_role("notification-popup")
            backend.configure_window(win, Gdk)
            if backend is x11:
                x11.register_popup_focus(win, Gdk, engine.is_remote_x11_session(), handle_focus_and_close)
            if can_place_windows:
                init_x, init_y = engine.calculate_overlay_placement(geo_dict, win_width, 96, top_margin=30)
                win.move(init_x, init_y)
            win.connect("delete-event", lambda *_: handle_close_only() or True)
            windows.append(win)

            event_box = Gtk.EventBox()
            event_box.set_visible_window(True)
            event_box.get_style_context().add_class("notification-card")

            def handle_card_button_press(card, event):
                if event.button != 1:
                    return False
                event_widget = Gtk.get_event_widget(event)
                if engine.widget_is_or_has_parent_type(event_widget, Gtk.Button, boundary=card):
                    return False
                handle_close_only()
                return True

            event_box.connect("button-press-event", handle_card_button_press)

            vbox_main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            vbox_main.get_style_context().add_class("banner-box")

            header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

            raw_agent = re.split(r'[:\-_]', app_name)[0].strip()
            agent_name_text = raw_agent or "AI agent"

            lbl_agent = Gtk.Label(label=agent_name_text)
            lbl_agent.get_style_context().add_class("agent-badge")

            category_text = "Thông báo"
            if ":" in title:
                category_text = title.split(":", 1)[1].strip()

            tag_class = "tag-info"
            cat_lower = category_text.lower()
            if event_type == "question" or any(k in cat_lower for k in ["hỏi", "question", "ask", "input"]):
                category_text = "Câu hỏi" if event_type == "question" else category_text
                tag_class = "tag-question"
            elif event_type == "permission" or any(k in cat_lower for k in ["quyền", "permission", "grant", "exec", "run", "critical"]):
                category_text = "Cấp quyền" if event_type == "permission" else category_text
                tag_class = "tag-permission"
            elif event_type == "complete" or any(k in cat_lower for k in ["thành", "complete", "finish", "done", "success"]):
                category_text = "Hoàn thành" if event_type == "complete" else category_text
                tag_class = "tag-complete"

            lbl_cat = Gtk.Label(label=f"•  {category_text}")
            lbl_cat.get_style_context().add_class("category-tag")
            lbl_cat.get_style_context().add_class(tag_class)

            header_box.pack_start(lbl_agent, False, False, 0)
            header_box.pack_start(lbl_cat, False, False, 0)

            queue = engine.load_notification_queue()
            total_in_queue = len(queue)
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
                lbl_queue = Gtk.Label(label=f"[{current_idx}/{total_in_queue}]")
                lbl_queue.get_style_context().add_class("queue-badge")
                header_box.pack_end(lbl_queue, False, False, 0)

            vbox_main.pack_start(header_box, False, False, 0)

            if not engine.is_boilerplate_message(display_text, tag_class):
                escaped_msg = GLib.markup_escape_text(engine.clean_text(display_text, limit=260))
                lbl_msg = Gtk.Label(xalign=0)
                lbl_msg.get_style_context().add_class("msg-text")
                lbl_msg.set_markup(escaped_msg)
                lbl_msg.set_line_wrap(True)
                lbl_msg.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
                vbox_main.pack_start(lbl_msg, False, False, 0)

            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            btn_box.set_margin_top(4)

            btn_focus = Gtk.Button(label=engine.FOCUS_BUTTON_LABEL)
            btn_focus.get_style_context().add_class("focus-btn")
            btn_focus.connect("clicked", lambda b: handle_focus_and_close(Gtk.get_current_event_time()))
            focus_buttons.append(btn_focus)

            btn_close = Gtk.Button(label="✕ Đóng")
            btn_close.get_style_context().add_class("close-btn")
            btn_close.connect("clicked", lambda b: handle_close_only())

            btn_box.pack_start(btn_focus, False, False, 0)
            btn_box.pack_end(btn_close, False, False, 0)

            vbox_main.pack_start(btn_box, False, False, 0)

            event_box.add(vbox_main)
            win.add(event_box)

            win.set_size_request(win_width, -1)
            win.set_default_size(win_width, -1)
            placement_scheduled = [False]

            def on_size_allocate(w, alloc, g_dict, mon_idx, placement_state):
                if not engine.reserve_initial_overlay_placement(
                    placement_state,
                    alloc.width,
                    alloc.height,
                ):
                    return

                win_x, win_y = engine.calculate_overlay_placement(g_dict, alloc.width, alloc.height, top_margin=30)

                def apply_initial_placement():
                    try:
                        w.move(win_x, win_y)
                        if is_debug:
                            print(f"[multi-desktop-notify] win mon={mon_idx} placed at ({win_x}, {win_y})")
                    except Exception:
                        pass
                    return False

                sources.append(GLib.idle_add(apply_initial_placement))

            if can_place_windows:
                win.connect(
                    "size-allocate",
                    lambda w, alloc, gd=geo_dict, idx=i, state=placement_scheduled: on_size_allocate(
                        w,
                        alloc,
                        gd,
                        idx,
                        state,
                    ),
                )

            def on_key_press(w, event):
                event_time = int(getattr(event, "time", 0) or 0)
                if event.keyval in (Gdk.KEY_q, Gdk.KEY_Q) and event.state & Gdk.ModifierType.MOD1_MASK:
                    handle_focus_and_close(event_time)
                    return True
                if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space, Gdk.KEY_f, Gdk.KEY_F, Gdk.KEY_y, Gdk.KEY_Y):
                    handle_focus_and_close(event_time)
                    return True
                if event.keyval in (Gdk.KEY_Escape, Gdk.KEY_q, Gdk.KEY_Q, Gdk.KEY_n, Gdk.KEY_N):
                    handle_close_only()
                    return True
                return False

            win.connect("key-press-event", on_key_press)
            win.show_all()


        def check_focus_request():
            if closing[0]:
                return False

            nonlocal target_window_id
            focus_result = focus_request.take_result()
            if focus_result is not None:
                target_window_id, focused = focus_result
                if focused:
                    finish_focus_and_close()
                    return False
                show_focus_failure(target_window_id)

            return True

        sources.append(GLib.timeout_add(50, check_focus_request))

        def check_notification_settings():
            if closing[0]:
                return False
            if engine.notification_was_muted(notification_settings):
                return handle_close_only(dismiss=False)
            return True

        sources.append(GLib.timeout_add(250, check_notification_settings))

        if target_window_id or session_id:
            active_since = [None]
            activity_probe = engine.AsyncWindowActivityProbe()

            def check_target_window_active_timer():
                if closing[0]:
                    return False

                if focus_request.is_running() is True:
                    return True

                nonlocal target_window_id
                probe_result = activity_probe.take_result()
                if probe_result is not None:
                    target_window_id, target_is_active = probe_result
                    active_since[0], should_dismiss = engine.update_auto_dismiss_state(
                        active_since[0],
                        target_is_active,
                        auto_dismiss_delay,
                    )
                    if should_dismiss:
                        handle_close_only()
                        return False

                activity_probe.request(
                    target_window_id=target_window_id,
                    caller_pid=caller_pid,
                    project_hint=project_hint,
                    session_id=session_id,
                    app_hint=app_name,
                )

                return True

            activity_probe.request(
                target_window_id=target_window_id,
                caller_pid=caller_pid,
                project_hint=project_hint,
                session_id=session_id,
                app_hint=app_name,
            )
            poll_ms = 800 if (hasattr(engine, "is_remote_x11_session") and engine.is_remote_x11_session()) else 100
            sources.append(GLib.timeout_add(poll_ms, check_target_window_active_timer))

        if timeout > 0:
            sources.append(GLib.timeout_add_seconds(timeout, handle_close_only))

        Gtk.main()
    except Exception as exc:
        print(f"Could not display notification overlay: {exc}", file=sys.stderr)
        engine.send_fallback_notify(app_name, title, display_text, urgency="normal", timeout=timeout)

    finally:
        for window in windows:
            window.destroy()
        if sources:
            context = GLib.MainContext.default()
            for source_id in sources:
                if context.find_source_by_id(source_id):
                    GLib.source_remove(source_id)
        if style_provider is not None and screen is not None:
            Gtk.StyleContext.remove_provider_for_screen(screen, style_provider)
    if closing[0] and persist_dismissal[0]:
        engine.complete_popup_dismissal(queue_key, generation)
