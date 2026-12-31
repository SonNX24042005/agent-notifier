"""X11 pipelined XCB + Xlib single-connection inspection and EWMH activation helpers."""

import ctypes as c
import ctypes.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

_ERR_HANDLER_TYPE = c.CFUNCTYPE(c.c_int, c.c_void_p, c.c_void_p) if sys.platform == "linux" else None
_ERR_HANDLER = _ERR_HANDLER_TYPE(lambda _dpy, _ev: 0) if _ERR_HANDLER_TYPE else None
_XLIB_CACHE = None
_XCB_LIB_CACHE = None
_XCB_LOCK = threading.Lock()
_XCB_STATE = {"pid": 0, "display": "", "conn": None, "root": 0, "atoms": {}}
_SNAP_LOCK = threading.Lock()
_SNAP_STATE = {"ts": 0.0, "data": None}

POPUP_PROPERTY = "_AI_AGENT_NOTIFIER_POPUP"
FOCUS_PROPERTY = "_AI_AGENT_NOTIFIER_FOCUS"

_XCB_ATOM_NAMES = (
    b"_NET_ACTIVE_WINDOW",
    b"_NET_CLIENT_LIST",
    b"_NET_CLIENT_LIST_STACKING",
    b"_NET_CURRENT_DESKTOP",
    b"_NET_WM_NAME",
    b"WM_NAME",
    b"WM_CLASS",
    b"_NET_WM_PID",
    b"_NET_WM_DESKTOP",
    b"WM_CLIENT_MACHINE",
    b"_AI_AGENT_NOTIFIER_WINDOW_TOKEN",
    POPUP_PROPERTY.encode(),
    FOCUS_PROPERTY.encode(),
    b"STRING",
)


class _XcbScreenIter(c.Structure):
    _fields_ = [("data", c.c_void_p), ("rem", c.c_int), ("index", c.c_int)]


class _XcbInternAtomReply(c.Structure):
    _fields_ = [
        ("response_type", c.c_uint8),
        ("pad0", c.c_uint8),
        ("sequence", c.c_uint16),
        ("length", c.c_uint32),
        ("atom", c.c_uint32),
    ]


class _XcbGetPropReply(c.Structure):
    _fields_ = [
        ("response_type", c.c_uint8),
        ("format", c.c_uint8),
        ("sequence", c.c_uint16),
        ("length", c.c_uint32),
        ("type", c.c_uint32),
        ("bytes_after", c.c_uint32),
        ("value_len", c.c_uint32),
        ("pad0", c.c_uint8 * 12),
    ]


class _XcbClientMessageEvent(c.Structure):
    _fields_ = [
        ("response_type", c.c_uint8),
        ("format", c.c_uint8),
        ("sequence", c.c_uint16),
        ("window", c.c_uint32),
        ("type", c.c_uint32),
        ("data32", c.c_uint32 * 5),
    ]


def _gtk_loaded():
    return "gi.repository.Gtk" in sys.modules or "gi.repository.Gdk" in sys.modules


def _get_xcb():
    global _XCB_LIB_CACHE
    if sys.platform != "linux":
        return None
    if _XCB_LIB_CACHE is not None:
        return _XCB_LIB_CACHE if _XCB_LIB_CACHE is not False else None
    try:
        lib_name = ctypes.util.find_library("xcb") or "libxcb.so.1"
        xcb = c.CDLL(lib_name)
        libc = c.CDLL("libc.so.6")
        libc.free.argtypes, libc.free.restype = [c.c_void_p], None
        xcb.xcb_connect.argtypes, xcb.xcb_connect.restype = [c.c_char_p, c.POINTER(c.c_int)], c.c_void_p
        xcb.xcb_connection_has_error.argtypes, xcb.xcb_connection_has_error.restype = [c.c_void_p], c.c_int
        xcb.xcb_disconnect.argtypes, xcb.xcb_disconnect.restype = [c.c_void_p], None
        xcb.xcb_get_setup.argtypes, xcb.xcb_get_setup.restype = [c.c_void_p], c.c_void_p
        xcb.xcb_setup_roots_iterator.argtypes, xcb.xcb_setup_roots_iterator.restype = [c.c_void_p], _XcbScreenIter
        xcb.xcb_screen_next.argtypes, xcb.xcb_screen_next.restype = [c.POINTER(_XcbScreenIter)], None
        xcb.xcb_poll_for_event.argtypes, xcb.xcb_poll_for_event.restype = [c.c_void_p], c.c_void_p
        xcb.xcb_intern_atom.argtypes, xcb.xcb_intern_atom.restype = [c.c_void_p, c.c_uint8, c.c_uint16, c.c_char_p], c.c_uint
        xcb.xcb_intern_atom_reply.argtypes, xcb.xcb_intern_atom_reply.restype = [c.c_void_p, c.c_uint, c.POINTER(c.c_void_p)], c.POINTER(_XcbInternAtomReply)
        xcb.xcb_get_property.argtypes, xcb.xcb_get_property.restype = [
            c.c_void_p, c.c_uint8, c.c_uint32, c.c_uint32,
            c.c_uint32, c.c_uint32, c.c_uint32,
        ], c.c_uint
        xcb.xcb_get_property_reply.argtypes, xcb.xcb_get_property_reply.restype = [
            c.c_void_p, c.c_uint, c.POINTER(c.c_void_p),
        ], c.POINTER(_XcbGetPropReply)
        xcb.xcb_get_property_value.argtypes, xcb.xcb_get_property_value.restype = [c.c_void_p], c.c_void_p
        xcb.xcb_get_property_value_length.argtypes, xcb.xcb_get_property_value_length.restype = [c.c_void_p], c.c_int
        xcb.xcb_change_property.argtypes, xcb.xcb_change_property.restype = [
            c.c_void_p, c.c_uint8, c.c_uint32, c.c_uint32,
            c.c_uint32, c.c_uint8, c.c_uint32, c.c_char_p,
        ], c.c_uint
        xcb.xcb_send_event.argtypes, xcb.xcb_send_event.restype = [
            c.c_void_p, c.c_uint8, c.c_uint32, c.c_uint32, c.c_void_p,
        ], c.c_uint
        xcb.xcb_map_window.argtypes, xcb.xcb_map_window.restype = [c.c_void_p, c.c_uint32], c.c_uint
        xcb.xcb_configure_window.argtypes, xcb.xcb_configure_window.restype = [
            c.c_void_p, c.c_uint32, c.c_uint16, c.c_void_p,
        ], c.c_uint
        xcb.xcb_flush.argtypes, xcb.xcb_flush.restype = [c.c_void_p], c.c_int
        _XCB_LIB_CACHE = (xcb, libc)
        return _XCB_LIB_CACHE
    except Exception:
        _XCB_LIB_CACHE = False
        return None


def _xcb_reset_locked(xcb):
    conn = _XCB_STATE.get("conn")
    if conn and _XCB_STATE.get("pid") == os.getpid():
        try:
            xcb.xcb_disconnect(conn)
        except Exception:
            pass
    _XCB_STATE["conn"] = None
    _XCB_STATE["root"] = 0
    _XCB_STATE["atoms"] = {}


def _xcb_ensure_locked():
    pair = _get_xcb()
    disp = str(os.environ.get("DISPLAY") or "").strip()
    if not pair or not disp:
        return None
    xcb, libc = pair
    cur_pid = os.getpid()
    conn = _XCB_STATE.get("conn")
    if conn:
        if _XCB_STATE.get("pid") != cur_pid:
            _XCB_STATE["conn"] = None
            conn = None
        elif _XCB_STATE.get("display") != disp or xcb.xcb_connection_has_error(conn) != 0:
            _xcb_reset_locked(xcb)
            conn = None
        else:
            while True:
                ev = xcb.xcb_poll_for_event(conn)
                if not ev:
                    break
                libc.free(ev)
            return (xcb, libc, conn, _XCB_STATE["root"], _XCB_STATE["atoms"])

    scr = c.c_int(0)
    conn = xcb.xcb_connect(None, c.byref(scr))
    if not conn or xcb.xcb_connection_has_error(conn) != 0:
        if conn:
            xcb.xcb_disconnect(conn)
        return None
    setup = xcb.xcb_get_setup(conn)
    if not setup:
        xcb.xcb_disconnect(conn)
        return None
    it = xcb.xcb_setup_roots_iterator(setup)
    for _ in range(max(0, int(scr.value))):
        if it.rem <= 1:
            break
        xcb.xcb_screen_next(c.byref(it))
    if not it.data:
        xcb.xcb_disconnect(conn)
        return None
    root = int(c.cast(it.data, c.POINTER(c.c_uint32))[0])

    cookies = [xcb.xcb_intern_atom(conn, 0, len(name), name) for name in _XCB_ATOM_NAMES]
    xcb.xcb_flush(conn)
    atoms = {}
    for name, ck in zip(_XCB_ATOM_NAMES, cookies):
        err = c.c_void_p()
        rep = xcb.xcb_intern_atom_reply(conn, ck, c.byref(err))
        if err.value:
            libc.free(err.value)
        if rep:
            atoms[name] = int(rep.contents.atom)
            libc.free(c.cast(rep, c.c_void_p))
        else:
            atoms[name] = 0

    if xcb.xcb_connection_has_error(conn) != 0 or not atoms.get(b"_NET_ACTIVE_WINDOW"):
        xcb.xcb_disconnect(conn)
        return None

    _XCB_STATE["pid"] = cur_pid
    _XCB_STATE["display"] = disp
    _XCB_STATE["conn"] = conn
    _XCB_STATE["root"] = root
    _XCB_STATE["atoms"] = atoms
    return (xcb, libc, conn, root, atoms)


def _xcb_unpack_prop(xcb, libc, conn, cookie):
    err = c.c_void_p()
    rep = xcb.xcb_get_property_reply(conn, cookie, c.byref(err))
    if err.value:
        libc.free(err.value)
    if not rep:
        return (0, None)
    try:
        fmt = int(rep.contents.format)
        rep_void = c.cast(rep, c.c_void_p)
        byte_len = int(xcb.xcb_get_property_value_length(rep_void))
        val_ptr = xcb.xcb_get_property_value(rep_void)
        if fmt == 0 or byte_len <= 0 or not val_ptr:
            return (fmt, b"" if fmt == 8 else ([] if fmt == 32 else None))
        if fmt == 8:
            return (8, c.string_at(val_ptr, byte_len))
        if fmt == 32:
            count = byte_len // 4
            arr = c.cast(val_ptr, c.POINTER(c.c_uint32))
            return (32, [int(arr[i]) for i in range(count)])
        return (fmt, None)
    finally:
        libc.free(c.cast(rep, c.c_void_p))


def xcb_active_window():
    with _XCB_LOCK:
        ctx = _xcb_ensure_locked()
        if not ctx:
            return None
        xcb, libc, conn, root, atoms = ctx
        ck = xcb.xcb_get_property(conn, 0, root, atoms[b"_NET_ACTIVE_WINDOW"], 0, 0, 4)
        xcb.xcb_flush(conn)
        fmt, vals = _xcb_unpack_prop(xcb, libc, conn, ck)
        if xcb.xcb_connection_has_error(conn) != 0:
            _xcb_reset_locked(xcb)
            return None
        if fmt == 32 and vals and vals[0] > 0:
            return str(vals[0])
        return ""


def xcb_snapshot():
    with _XCB_LOCK:
        ctx = _xcb_ensure_locked()
        if not ctx:
            return None
        xcb, libc, conn, root, atoms = ctx
        ck_act = xcb.xcb_get_property(conn, 0, root, atoms[b"_NET_ACTIVE_WINDOW"], 0, 0, 4)
        ck_cl = xcb.xcb_get_property(conn, 0, root, atoms[b"_NET_CLIENT_LIST"], 0, 0, 4096)
        ck_st = xcb.xcb_get_property(conn, 0, root, atoms[b"_NET_CLIENT_LIST_STACKING"], 0, 0, 4096)
        xcb.xcb_flush(conn)

        f_act, v_act = _xcb_unpack_prop(xcb, libc, conn, ck_act)
        f_cl, v_cl = _xcb_unpack_prop(xcb, libc, conn, ck_cl)
        f_st, v_st = _xcb_unpack_prop(xcb, libc, conn, ck_st)
        if xcb.xcb_connection_has_error(conn) != 0:
            _xcb_reset_locked(xcb)
            return None

        active_wid = str(v_act[0]) if (f_act == 32 and v_act and v_act[0] > 0) else ""
        client_ids = v_cl if (f_cl == 32 and v_cl) else (v_st if f_st == 32 and v_st is not None else None)
        if client_ids is None:
            return None

        prop_spec = (
            (atoms[b"_NET_WM_NAME"], 512),
            (atoms[b"WM_NAME"], 512),
            (atoms[b"WM_CLASS"], 256),
            (atoms[b"_NET_WM_PID"], 4),
            (atoms[b"_NET_WM_DESKTOP"], 4),
            (atoms[b"WM_CLIENT_MACHINE"], 128),
            (atoms[b"_AI_AGENT_NOTIFIER_WINDOW_TOKEN"], 64),
        )
        batched = [
            (wid, [xcb.xcb_get_property(conn, 0, wid, pa, 0, 0, maxlen) for pa, maxlen in prop_spec])
            for wid in client_ids
            if wid > 0
        ]
        xcb.xcb_flush(conn)

        windows = {}
        for wid, cks in batched:
            props = [_xcb_unpack_prop(xcb, libc, conn, ck) for ck in cks]
            (f_nn, r_nn), (f_wn, r_wn), (f_wc, r_wc), (f_wp, r_wp), (f_wd, r_wd), (f_wm, r_wm), (f_wt, r_wt) = props

            title = ""
            if f_nn == 8 and r_nn:
                title = r_nn.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            if not title and f_wn == 8 and r_wn:
                title = r_wn.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()

            inst_cls = ["", ""]
            if f_wc == 8 and r_wc:
                parts = [p.decode("utf-8", errors="replace").lower() for p in r_wc.rstrip(b"\x00").split(b"\x00")]
                if len(parts) >= 2:
                    inst_cls = [parts[0], parts[1]]
                elif len(parts) == 1:
                    inst_cls = [parts[0], parts[0]]

            wpid = int(r_wp[0]) if (f_wp == 32 and r_wp) else 0
            desktop = None
            if f_wd == 32 and r_wd:
                d_val = int(r_wd[0])
                desktop = -1 if d_val == 0xFFFFFFFF else d_val

            machine = ""
            if f_wm == 8 and r_wm:
                machine = r_wm.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip().lower()

            token = ""
            if f_wt == 8 and r_wt:
                cand = r_wt.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
                if re.fullmatch(r"[0-9a-f]{32}", cand):
                    token = cand

            windows[str(wid)] = {
                "title": title,
                "wm_class": inst_cls,
                "pid": wpid,
                "desktop": desktop,
                "client_machine": machine,
                "token": token,
            }

        if xcb.xcb_connection_has_error(conn) != 0:
            _xcb_reset_locked(xcb)
            return None
        return {"active_window": active_wid, "windows": windows}


def request_forwarded_popup_focus(timeout=3.0):
    """Ask the frontmost forwarded banner to run its own focus action.

    Return None for local queue handling. Only the host can verify the target
    and consume its queue item, so wait for the requested banner to close.
    """
    with _XCB_LOCK:
        ctx = _xcb_ensure_locked()
        if not ctx:
            return None
        xcb, libc, conn, root, atoms = ctx
        marker = atoms[POPUP_PROPERTY.encode()]
        for name in (b"_NET_CLIENT_LIST_STACKING", b"_NET_CLIENT_LIST"):
            cookie = xcb.xcb_get_property(conn, 0, root, atoms[name], 0, 0, 4096)
            fmt, windows = _xcb_unpack_prop(xcb, libc, conn, cookie)
            if fmt == 32 and windows:
                break
        else:
            return None

        # Read just our marker in one batch, top to bottom. Multiple monitors
        # can show the same notification, but only one should receive a request.
        def read_marker(wid):
            return xcb.xcb_get_property(conn, 0, wid, marker, 0, 0, 4)

        requests = [(wid, read_marker(wid)) for wid in reversed(windows) if wid]
        banners = [(wid, _xcb_unpack_prop(xcb, libc, conn, ck)) for wid, ck in requests]
        for wid, prop in banners:
            if prop == (8, b"local"):
                return None
            if prop == (8, b"forwarded"):
                xcb.xcb_change_property(conn, 0, wid, atoms[FOCUS_PROPERTY.encode()],
                                        atoms[b"STRING"], 8, 1, b"1")
                if xcb.xcb_flush(conn) <= 0:
                    return False
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    time.sleep(0.05)
                    fmt, _ = _xcb_unpack_prop(xcb, libc, conn, read_marker(wid))
                    if xcb.xcb_connection_has_error(conn):
                        return False
                    if not fmt:
                        return True
                return False
    return None


def xcb_set_token(wid_int, token_str):
    with _XCB_LOCK:
        ctx = _xcb_ensure_locked()
        if not ctx or wid_int <= 0:
            return False
        xcb, _libc, conn, _root, atoms = ctx
        raw = str(token_str).encode("ascii")
        xcb.xcb_change_property(
            conn, 0, int(wid_int),
            atoms[b"_AI_AGENT_NOTIFIER_WINDOW_TOKEN"], atoms[b"STRING"],
            8, len(raw), raw,
        )
        xcb.xcb_flush(conn)
        if xcb.xcb_connection_has_error(conn) != 0:
            _xcb_reset_locked(xcb)
            return False
        return True


def xcb_activate(wid_int, desktop=-1, timestamp=0):
    with _XCB_LOCK:
        ctx = _xcb_ensure_locked()
        if not ctx or wid_int <= 0:
            return False
        xcb, _libc, conn, root, atoms = ctx
        mask = (1 << 19) | (1 << 20)
        ts = int(timestamp or 0) & 0xFFFFFFFF
        if desktop is not None and int(desktop) >= 0 and atoms.get(b"_NET_CURRENT_DESKTOP"):
            ev_desk = _XcbClientMessageEvent()
            ev_desk.response_type = 33
            ev_desk.format = 32
            ev_desk.sequence = 0
            ev_desk.window = root
            ev_desk.type = atoms[b"_NET_CURRENT_DESKTOP"]
            ev_desk.data32[0] = int(desktop)
            ev_desk.data32[1] = ts
            xcb.xcb_send_event(conn, 0, root, mask, c.byref(ev_desk))

        ev_act = _XcbClientMessageEvent()
        ev_act.response_type = 33
        ev_act.format = 32
        ev_act.sequence = 0
        ev_act.window = int(wid_int)
        ev_act.type = atoms[b"_NET_ACTIVE_WINDOW"]
        ev_act.data32[0] = 2
        ev_act.data32[1] = ts
        xcb.xcb_send_event(conn, 0, root, mask, c.byref(ev_act))
        xcb.xcb_map_window(conn, int(wid_int))
        above_val = c.c_uint32(0)
        xcb.xcb_configure_window(conn, int(wid_int), 64, c.byref(above_val))
        xcb.xcb_flush(conn)
        if xcb.xcb_connection_has_error(conn) != 0:
            _xcb_reset_locked(xcb)
            return False
        return True


def _get_xlib():
    global _XLIB_CACHE
    if sys.platform != "linux":
        return None
    if _XLIB_CACHE is not None:
        return _XLIB_CACHE if _XLIB_CACHE is not False else None
    try:
        lib_name = ctypes.util.find_library("X11") or "libX11.so.6"
        lib = c.CDLL(lib_name)
        lib.XSetErrorHandler.argtypes, lib.XSetErrorHandler.restype = [c.c_void_p], c.c_void_p
        lib.XOpenDisplay.argtypes, lib.XOpenDisplay.restype = [c.c_char_p], c.c_void_p
        lib.XCloseDisplay.argtypes, lib.XCloseDisplay.restype = [c.c_void_p], c.c_int
        lib.XDefaultRootWindow.argtypes, lib.XDefaultRootWindow.restype = [c.c_void_p], c.c_ulong
        lib.XInternAtom.argtypes, lib.XInternAtom.restype = [c.c_void_p, c.c_char_p, c.c_int], c.c_ulong
        lib.XGetWindowProperty.argtypes = [
            c.c_void_p, c.c_ulong, c.c_ulong,
            c.c_long, c.c_long, c.c_int, c.c_ulong,
            c.POINTER(c.c_ulong), c.POINTER(c.c_int),
            c.POINTER(c.c_ulong), c.POINTER(c.c_ulong),
            c.POINTER(c.c_void_p),
        ]
        lib.XGetWindowProperty.restype = c.c_int
        lib.XChangeProperty.argtypes = [
            c.c_void_p, c.c_ulong, c.c_ulong, c.c_ulong,
            c.c_int, c.c_int, c.c_char_p, c.c_int,
        ]
        lib.XChangeProperty.restype = c.c_int
        lib.XSendEvent.argtypes = [c.c_void_p, c.c_ulong, c.c_int, c.c_long, c.c_void_p]
        lib.XSendEvent.restype = c.c_int
        lib.XMapRaised.argtypes, lib.XMapRaised.restype = [c.c_void_p, c.c_ulong], c.c_int
        lib.XFlush.argtypes, lib.XFlush.restype = [c.c_void_p], c.c_int
        lib.XSync.argtypes, lib.XSync.restype = [c.c_void_p, c.c_int], c.c_int
        lib.XFree.argtypes, lib.XFree.restype = [c.c_void_p], c.c_int
        _XLIB_CACHE = lib
        return lib
    except Exception:
        _XLIB_CACHE = False
        return None


def _read_prop(lib, dpy, wid, atom, max_longs=1024):
    actual_type = c.c_ulong()
    actual_format = c.c_int()
    nitems = c.c_ulong()
    bytes_after = c.c_ulong()
    prop_ptr = c.c_void_p()
    rc = lib.XGetWindowProperty(
        dpy, c.c_ulong(wid), c.c_ulong(atom),
        0, max_longs, 0, 0,
        c.byref(actual_type), c.byref(actual_format),
        c.byref(nitems), c.byref(bytes_after),
        c.byref(prop_ptr),
    )
    if rc != 0 or not prop_ptr.value:
        if prop_ptr.value:
            lib.XFree(prop_ptr)
        return (0, 0, None)
    try:
        fmt = int(actual_format.value)
        count = int(nitems.value)
        if count <= 0:
            return (int(actual_type.value), fmt, b"" if fmt == 8 else [])
        if fmt == 8:
            return (int(actual_type.value), 8, c.string_at(prop_ptr.value, count))
        if fmt == 32:
            arr = c.cast(prop_ptr.value, c.POINTER(c.c_ulong))
            return (int(actual_type.value), 32, [int(arr[i]) for i in range(count)])
        return (int(actual_type.value), fmt, None)
    finally:
        lib.XFree(prop_ptr)


def active_window_inproc():
    lib = _get_xlib()
    if not lib or not os.environ.get("DISPLAY"):
        return None
    lib.XSetErrorHandler(_ERR_HANDLER)
    dpy = lib.XOpenDisplay(None)
    if not dpy:
        return None
    try:
        root = lib.XDefaultRootWindow(dpy)
        atom_active = lib.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 0)
        _, fmt, vals = _read_prop(lib, dpy, root, atom_active, 4)
        if fmt == 32 and vals and vals[0] > 0:
            return str(vals[0])
        return ""
    finally:
        lib.XCloseDisplay(dpy)


def snapshot_inproc():
    lib = _get_xlib()
    if not lib or not os.environ.get("DISPLAY"):
        return None
    lib.XSetErrorHandler(_ERR_HANDLER)
    dpy = lib.XOpenDisplay(None)
    if not dpy:
        return None
    try:
        root = lib.XDefaultRootWindow(dpy)
        a_active = lib.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 0)
        a_clients = lib.XInternAtom(dpy, b"_NET_CLIENT_LIST", 0)
        a_stacking = lib.XInternAtom(dpy, b"_NET_CLIENT_LIST_STACKING", 0)
        a_net_name = lib.XInternAtom(dpy, b"_NET_WM_NAME", 0)
        a_wm_name = lib.XInternAtom(dpy, b"WM_NAME", 0)
        a_wm_class = lib.XInternAtom(dpy, b"WM_CLASS", 0)
        a_wm_pid = lib.XInternAtom(dpy, b"_NET_WM_PID", 0)
        a_desktop = lib.XInternAtom(dpy, b"_NET_WM_DESKTOP", 0)
        a_machine = lib.XInternAtom(dpy, b"WM_CLIENT_MACHINE", 0)
        a_token = lib.XInternAtom(dpy, b"_AI_AGENT_NOTIFIER_WINDOW_TOKEN", 0)

        active_wid = ""
        _, fmt_act, vals_act = _read_prop(lib, dpy, root, a_active, 4)
        if fmt_act == 32 and vals_act and vals_act[0] > 0:
            active_wid = str(vals_act[0])

        _, fmt_cl, client_ids = _read_prop(lib, dpy, root, a_clients, 4096)
        if fmt_cl != 32 or not client_ids:
            _, fmt_cl, client_ids = _read_prop(lib, dpy, root, a_stacking, 4096)
        if fmt_cl != 32 or client_ids is None:
            return None

        windows = {}
        for wid in client_ids:
            if wid <= 0:
                continue
            title = ""
            _, f_n, raw_n = _read_prop(lib, dpy, wid, a_net_name, 512)
            if f_n == 8 and raw_n:
                title = raw_n.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            if not title:
                _, f_w, raw_w = _read_prop(lib, dpy, wid, a_wm_name, 512)
                if f_w == 8 and raw_w:
                    title = raw_w.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()

            inst_cls = ["", ""]
            _, f_c, raw_c = _read_prop(lib, dpy, wid, a_wm_class, 256)
            if f_c == 8 and raw_c:
                parts = [p.decode("utf-8", errors="replace").lower() for p in raw_c.rstrip(b"\x00").split(b"\x00")]
                if len(parts) >= 2:
                    inst_cls = [parts[0], parts[1]]
                elif len(parts) == 1:
                    inst_cls = [parts[0], parts[0]]

            wpid = 0
            _, f_p, vals_p = _read_prop(lib, dpy, wid, a_wm_pid, 4)
            if f_p == 32 and vals_p:
                wpid = int(vals_p[0])

            desktop = None
            _, f_d, vals_d = _read_prop(lib, dpy, wid, a_desktop, 4)
            if f_d == 32 and vals_d:
                d_val = int(vals_d[0])
                desktop = -1 if (d_val == 0xFFFFFFFF or d_val == 0xFFFFFFFFFFFFFFFF) else d_val

            machine = ""
            _, f_m, raw_m = _read_prop(lib, dpy, wid, a_machine, 128)
            if f_m == 8 and raw_m:
                machine = raw_m.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip().lower()

            token = ""
            _, f_t, raw_t = _read_prop(lib, dpy, wid, a_token, 64)
            if f_t == 8 and raw_t:
                cand = raw_t.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
                if re.fullmatch(r"[0-9a-f]{32}", cand):
                    token = cand

            windows[str(wid)] = {
                "title": title,
                "wm_class": inst_cls,
                "pid": wpid,
                "desktop": desktop,
                "client_machine": machine,
                "token": token,
            }

        return {"active_window": active_wid, "windows": windows}
    finally:
        lib.XCloseDisplay(dpy)


def set_token_inproc(window_id, token):
    lib = _get_xlib()
    if not lib or not os.environ.get("DISPLAY") or int(window_id) <= 0:
        return False
    lib.XSetErrorHandler(_ERR_HANDLER)
    dpy = lib.XOpenDisplay(None)
    if not dpy:
        return False
    try:
        a_token = lib.XInternAtom(dpy, b"_AI_AGENT_NOTIFIER_WINDOW_TOKEN", 0)
        a_string = lib.XInternAtom(dpy, b"STRING", 0)
        raw = str(token).encode("ascii")
        lib.XChangeProperty(dpy, c.c_ulong(int(window_id)), a_token, a_string, 8, 0, raw, len(raw))
        lib.XSync(dpy, 0)
        return True
    except Exception:
        return False
    finally:
        lib.XCloseDisplay(dpy)


def query_snapshot(max_age=0.12, timeout=2.0):
    if sys.platform != "linux" or not os.environ.get("DISPLAY"):
        return None
    now = time.monotonic()
    if max_age > 0:
        with _SNAP_LOCK:
            cached = _SNAP_STATE["data"]
            if cached is not None and (now - _SNAP_STATE["ts"]) <= max_age:
                return cached
    data = None
    try:
        data = xcb_snapshot()
    except Exception:
        data = None
    if data is None:
        if _gtk_loaded():
            try:
                res = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), "--snapshot"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    timeout=timeout, check=False,
                )
                if res.returncode == 0 and res.stdout.strip():
                    parsed = json.loads(res.stdout)
                    if isinstance(parsed, dict) and "windows" in parsed:
                        data = parsed
            except Exception:
                data = None
        else:
            try:
                data = snapshot_inproc()
            except Exception:
                data = None
    if data is not None:
        with _SNAP_LOCK:
            _SNAP_STATE["ts"] = time.monotonic()
            _SNAP_STATE["data"] = data
    return data


def query_active_window(timeout=1.5):
    if sys.platform != "linux" or not os.environ.get("DISPLAY"):
        return None
    try:
        res_xcb = xcb_active_window()
        if res_xcb is not None:
            return res_xcb
    except Exception:
        pass
    if _gtk_loaded():
        try:
            res = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--active-window"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=timeout, check=False,
            )
            if res.returncode == 0:
                return res.stdout.strip()
        except Exception:
            return None
        return None
    try:
        return active_window_inproc()
    except Exception:
        return None


def set_window_token(window_id, token, timeout=1.5):
    if sys.platform != "linux" or not str(window_id).isdigit() or not os.environ.get("DISPLAY"):
        return False
    try:
        if xcb_set_token(int(window_id), str(token)):
            return True
    except Exception:
        pass
    if _gtk_loaded():
        try:
            res = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--set-token", str(window_id), str(token)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=timeout, check=False,
            )
            return res.returncode == 0
        except Exception:
            return False
    return set_token_inproc(int(window_id), str(token))


def get_client_windows(timeout=0.75):
    """Read the window manager's client list without guessing from titles."""
    snap = query_snapshot(timeout=max(timeout, 1.5))
    if snap is not None:
        return list(snap.get("windows", {}).keys())
    try:
        output = subprocess.check_output(
            ["xprop", "-root", "_NET_CLIENT_LIST"],
            stderr=subprocess.DEVNULL, timeout=timeout,
        ).decode("utf-8", errors="replace")
        return [str(int(value, 16)) for value in re.findall(r"0x[0-9a-fA-F]+", output)
                if int(value, 16) > 0]
    except (OSError, subprocess.SubprocessError):
        return []


def get_window_title(window_id, timeout=0.75):
    """Read UTF-8 window names, retaining the legacy WM_NAME fallback."""
    if not str(window_id).isdigit():
        return ""
    snap = query_snapshot(timeout=max(timeout, 1.5))
    if snap is not None:
        info = snap.get("windows", {}).get(str(window_id))
        return str((info or {}).get("title") or "")
    try:
        output = subprocess.check_output(
            ["xprop", "-id", str(window_id), "_NET_WM_NAME", "WM_NAME"],
            stderr=subprocess.DEVNULL, timeout=timeout,
        ).decode("utf-8", errors="replace")
        for line in output.splitlines():
            _, separator, value = line.partition(" = ")
            if separator and value.startswith('"'):
                try:
                    title = json.loads(value)
                except ValueError:
                    title = value.strip('"')
                if isinstance(title, str) and title:
                    return title
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def request_activation(window_id, desktop=None, timeout=1.5, timestamp=0):
    """Send EWMH requests safely via private XCB socket or out-of-process Xlib."""
    if sys.platform != "linux" or not str(window_id).isdigit() or int(window_id) <= 0:
        return False
    desk_val = int(desktop) if desktop is not None else -1
    ts = int(timestamp or 0) & 0xFFFFFFFF
    try:
        activated = xcb_activate(int(window_id), desk_val, timestamp=ts) if ts else xcb_activate(int(window_id), desk_val)
        if activated:
            return True
    except Exception:
        pass
    if not _gtk_loaded():
        return send_activation_request(int(window_id), desk_val, timestamp=ts) if ts else send_activation_request(int(window_id), desk_val)
    try:
        cmd = [sys.executable, str(Path(__file__).resolve()), "--activate", str(window_id), str(desk_val)]
        if ts:
            cmd.append(str(ts))
        result = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def send_activation_request(window_id, desktop=-1, timestamp=0):
    """Xlib EWMH _NET_ACTIVE_WINDOW (source=2); engine verifies focus."""
    if sys.platform != "linux" or not os.environ.get("DISPLAY") or int(window_id) <= 0:
        return False
    xlib = _get_xlib()
    if not xlib:
        return False

    class ClientData(c.Union):
        _fields_ = [("b", c.c_char * 20), ("s", c.c_short * 10), ("l", c.c_long * 5)]

    class ClientMessage(c.Structure):
        _fields_ = [
            ("type", c.c_int), ("serial", c.c_ulong), ("send_event", c.c_int),
            ("display", c.c_void_p), ("window", c.c_ulong), ("message_type", c.c_ulong),
            ("format", c.c_int), ("data", ClientData),
        ]

    class Event(c.Union):
        _fields_ = [("client", ClientMessage), ("pad", c.c_long * 24)]

    xlib.XSetErrorHandler(_ERR_HANDLER)
    display = xlib.XOpenDisplay(None)
    if not display:
        return False
    try:
        root = xlib.XDefaultRootWindow(display)

        def send(atom, window, values):
            event = Event()
            event.client.type = 33  # ClientMessage
            event.client.send_event = 1
            event.client.display = display
            event.client.window = c.c_ulong(window)
            event.client.message_type = xlib.XInternAtom(display, atom, False)
            event.client.format = 32
            for index, value in enumerate(values):
                event.client.data.l[index] = value
            return bool(xlib.XSendEvent(display, root, False, (1 << 19) | (1 << 20), c.byref(event)))

        ts = int(timestamp or 0) & 0xFFFFFFFF
        if desktop is not None and int(desktop) >= 0:
            send(b"_NET_CURRENT_DESKTOP", root, [int(desktop), ts])
        sent = send(b"_NET_ACTIVE_WINDOW", int(window_id), [2, ts, 0])
        xlib.XMapRaised(display, c.c_ulong(int(window_id)))
        xlib.XSync(display, 0)
        return sent
    finally:
        xlib.XCloseDisplay(display)


if __name__ == "__main__":
    try:
        if len(sys.argv) >= 2 and sys.argv[1] == "--snapshot":
            sys.stdout.write(json.dumps(snapshot_inproc() or {}))
            sys.exit(0)
        if len(sys.argv) >= 2 and sys.argv[1] == "--active-window":
            sys.stdout.write(str(active_window_inproc() or ""))
            sys.exit(0)
        if len(sys.argv) == 4 and sys.argv[1] == "--set-token":
            sys.exit(0 if set_token_inproc(int(sys.argv[2]), sys.argv[3]) else 1)
        if len(sys.argv) in (4, 5) and sys.argv[1] == "--activate":
            ts = int(sys.argv[4]) if len(sys.argv) == 5 else 0
            ok = send_activation_request(int(sys.argv[2]), int(sys.argv[3]), timestamp=ts) if ts else send_activation_request(int(sys.argv[2]), int(sys.argv[3]))
        else:
            ok = False
    except Exception:
        ok = False
    sys.exit(0 if ok else 1)
