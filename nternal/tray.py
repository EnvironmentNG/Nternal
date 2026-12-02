"""System tray integration.

Windows: pure ctypes (Shell_NotifyIcon) - no third-party packages.
Linux: pystray + Pillow when installed (``pip install pystray pillow``), with a
PyGObject/GTK status-icon fallback. Everything degrades gracefully to a
headless-but-working server.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from .paths import icon_path
from .util import is_linux, is_windows

log = logging.getLogger("nternal.tray")


class TrayHandle:
    kind = "none"

    def stop(self) -> None:  # pragma: no cover - overridden
        pass


def start_tray(app: Any) -> TrayHandle | None:
    if is_windows():
        try:
            return WindowsTray(app).start()
        except Exception as exc:
            log.warning("Windows tray unavailable: %s", exc)
            return None
    if is_linux():
        try:
            return PystrayTray(app).start()
        except Exception as exc:
            log.info("pystray tray unavailable (%s)", exc)
        try:
            return GtkTray(app).start()
        except Exception as exc:
            log.info("GTK tray unavailable (%s)", exc)
            return None
    log.info("No tray backend for this platform; the web UI still works.")
    return None


# ---------------------------------------------------------------------------
# Linux / generic backend
# ---------------------------------------------------------------------------

class PystrayTray(TrayHandle):
    kind = "pystray"

    def __init__(self, app: Any) -> None:
        self.app = app
        self.icon = None
        self._thread = None

    def start(self) -> "PystrayTray":
        import pystray
        from PIL import Image

        path = icon_path()
        if path is not None:
            image = Image.open(path)
        else:  # pragma: no cover - only when assets are missing
            image = Image.new("RGBA", (64, 64), (52, 211, 153, 255))

        def spawn(fn):
            def handler(icon, item):
                threading.Thread(target=fn, daemon=True).start()

            return handler

        menu = pystray.Menu(
            pystray.MenuItem("Open Nternal", spawn(self.app.open_ui), default=True),
            pystray.MenuItem("Ensure all running", spawn(lambda: self.app.ensure_all(True))),
            pystray.MenuItem("Stop all running", spawn(lambda: self.app.manager.stop_all())),
            pystray.MenuItem("Open favourites", spawn(self.app.open_favourites)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit (keep sites)", spawn(lambda: self.app.shutdown(False))),
            pystray.MenuItem("Stop all and quit", spawn(lambda: self.app.shutdown(True))),
        )
        self.icon = pystray.Icon(
            "nternal", image, f"Nternal - {self.app.url}", menu
        )
        try:
            self.icon.run_detached()
        except NotImplementedError:
            self._thread = threading.Thread(target=self.icon.run, name="tray", daemon=True)
            self._thread.start()
        log.info("tray icon running (pystray)")
        return self

    def stop(self) -> None:
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# GTK fallback (Linux, uses PyGObject if pystray is unavailable)
# ---------------------------------------------------------------------------

class GtkTray(TrayHandle):
    kind = "gtk"

    def __init__(self, app: Any) -> None:
        self.app = app
        self._gtk = None
        self._glib = None
        self._icon = None
        self._menu = None
        self._thread = None
        self._ready = threading.Event()
        self._error: Exception | None = None

    def start(self) -> "GtkTray":
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import GdkPixbuf, GLib, Gtk

        self._gtk = Gtk
        self._glib = GLib
        self._thread = threading.Thread(target=self._run, name="tray", daemon=True)
        self._thread.start()
        # Give GTK a moment to create the icon so a broken session can fall
        # through to "no tray" instead of pretending it worked.
        self._ready.wait(1.5)
        if self._error is not None:
            raise RuntimeError(str(self._error))
        return self

    def _run(self) -> None:
        Gtk = self._gtk
        try:
            icon = Gtk.StatusIcon()
            path = icon_path()
            if path is not None:
                try:
                    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_size(str(path), 64, 64)
                    icon.set_from_pixbuf(pixbuf)
                except Exception:
                    icon.set_from_file(str(path))
            else:  # pragma: no cover - only when assets are missing
                icon.set_from_stock(Gtk.STOCK_NETWORK)
            icon.set_tooltip_text(f"Nternal - {self.app.url}")
            icon.connect("activate", self._activate)
            icon.connect("popup-menu", self._popup)
            icon.set_visible(True)
            self._icon = icon
            log.info("tray icon running (gtk)")
        except Exception as exc:
            self._error = exc
            self._ready.set()
            log.warning("GTK tray failed: %s", exc)
            return
        self._ready.set()
        Gtk.main()

    def _run_async(self, fn) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def _activate(self, _icon) -> None:
        self._run_async(self.app.open_ui)

    def _popup(self, icon, button, activate_time) -> None:
        Gtk = self._gtk
        menu = Gtk.Menu()
        entries = [
            ("Open Nternal", self.app.open_ui),
            ("Ensure all running", lambda: self.app.ensure_all(True)),
            ("Stop all running", lambda: self.app.manager.stop_all()),
            ("Open favourites", self.app.open_favourites),
            None,
            ("Quit (keep sites)", lambda: self.app.shutdown(False)),
            ("Stop all and quit", lambda: self.app.shutdown(True)),
        ]
        for label, fn in entries:
            if label is None:
                menu.append(Gtk.SeparatorMenuItem())
                continue
            item = Gtk.MenuItem(label=label)
            item.connect(
                "activate",
                lambda _item, action=fn: self._run_async(action),
            )
            menu.append(item)
        menu.show_all()
        self._menu = menu
        icon.popup_menu(menu, button, activate_time)

    def stop(self) -> None:
        if self._glib is not None and self._icon is not None:
            try:
                self._icon.set_visible(False)
                self._glib.idle_add(self._gtk.main_quit)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Windows backend (ctypes, no dependencies)
# ---------------------------------------------------------------------------

class WindowsTray(TrayHandle):
    kind = "win32"

    WM_APP = 0x8000
    WM_TRAY = WM_APP + 1
    WM_COMMAND = 0x0111
    WM_CLOSE = 0x0010
    WM_DESTROY = 0x0002
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205

    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004
    NIM_ADD = 0x00000000
    NIM_DELETE = 0x00000002
    IDI_APPLICATION = 32512
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x00000010
    LR_DEFAULTSIZE = 0x00000040
    TPM_RETURNCMD = 0x0100
    TPM_RIGHTBUTTON = 0x0002
    MF_STRING = 0x00000000
    MF_SEPARATOR = 0x00000800

    def __init__(self, app: Any) -> None:
        self.app = app
        self._hwnd = None
        self._thread = None
        self._nid = None
        self._wndproc_ref = None
        self._taskbar_created = 0

    def start(self) -> "WindowsTray":
        self._thread = threading.Thread(target=self._safe_run, name="tray", daemon=True)
        self._thread.start()
        return self

    def _safe_run(self) -> None:
        try:
            self._run()
        except Exception:
            log.exception("Windows tray failed; continuing without a tray icon")

    # -- win32 helpers ----------------------------------------------------
    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32.CreateWindowExW.restype = wintypes.HWND
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.LoadIconW.restype = wintypes.HICON
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        user32.TrackPopupMenu.restype = wintypes.UINT
        user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, wintypes.HWND, wintypes.LPVOID,
        ]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.RegisterWindowMessageW.restype = wintypes.UINT
        user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]

        WNDPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8),
            ]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128),
                ("dwState", wintypes.DWORD),
                ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256),
                ("uVersion", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", GUID),
                ("hBalloonIcon", wintypes.HICON),
            ]

        self._taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        hicon = None
        icon_file = icon_path()
        if icon_file is not None:
            for candidate in (icon_file.with_suffix(".ico"), icon_file):
                try:
                    if candidate.suffix.lower() == ".ico":
                        loaded = user32.LoadImageW(
                            None, str(candidate), self.IMAGE_ICON, 0, 0,
                            self.LR_LOADFROMFILE | self.LR_DEFAULTSIZE,
                        )
                        if loaded:
                            hicon = loaded
                            break
                except OSError:
                    continue
        if not hicon:
            hicon = user32.LoadIconW(None, self.IDI_APPLICATION)
        self._hicon = hicon

        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == self.WM_TRAY:
                event = lparam & 0xFFFF
                if event in (self.WM_LBUTTONUP, self.WM_LBUTTONDBLCLK):
                    threading.Thread(target=self.app.open_ui, daemon=True).start()
                    return 0
                if event == self.WM_RBUTTONUP:
                    self._show_menu(user32, hwnd)
                    return 0
            elif self._taskbar_created and msg == self._taskbar_created:
                self._add_icon(shell32)
                return 0
            elif msg == self.WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            elif msg == self.WM_DESTROY:
                if self._nid is not None:
                    shell32.Shell_NotifyIconW(self.NIM_DELETE, ctypes.byref(self._nid))
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._user32 = user32
        self._shell32 = shell32
        self._nd = NOTIFYICONDATAW
        self._wndproc_ref = WNDPROC(wnd_proc)

        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = "NternalTrayWindow"
        if not user32.RegisterClassW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            if err not in (0, 1410):  # 1410 = class already exists
                raise OSError(f"RegisterClassW failed ({err})")

        hwnd = user32.CreateWindowExW(
            0, "NternalTrayWindow", "Nternal", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        if not hwnd:
            raise OSError(f"CreateWindowExW failed ({ctypes.get_last_error()})")
        self._hwnd = hwnd

        self._nid = NOTIFYICONDATAW()
        self._nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        self._nid.hWnd = hwnd
        self._nid.uID = 1
        self._nid.uFlags = self.NIF_MESSAGE | self.NIF_ICON | self.NIF_TIP
        self._nid.uCallbackMessage = self.WM_TRAY
        self._nid.hIcon = hicon
        self._nid.szTip = "Nternal - local site manager"
        self._add_icon(shell32)

        log.info("tray icon running (win32)")
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _add_icon(self, shell32) -> None:
        if self._nid is None:
            return
        try:
            shell32.Shell_NotifyIconW(self.NIM_ADD, __import__("ctypes").byref(self._nid))
        except Exception:
            pass

    def _show_menu(self, user32, hwnd) -> None:
        import ctypes
        from ctypes import wintypes

        menu = user32.CreatePopupMenu()
        if not menu:
            return
        items = [
            (1, "Open Nternal"),
            (2, "Ensure all running"),
            (3, "Stop all running"),
            (4, "Open favourites"),
            (0, None),
            (5, "Quit (keep sites)"),
            (6, "Stop all and quit"),
        ]
        try:
            for command, label in items:
                if label is None:
                    user32.AppendMenuW(menu, self.MF_SEPARATOR, 0, None)
                else:
                    user32.AppendMenuW(menu, self.MF_STRING, command, label)
            point = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(point)):
                point.x = point.y = 0
            user32.SetForegroundWindow(hwnd)
            chosen = user32.TrackPopupMenu(
                menu, self.TPM_RETURNCMD | self.TPM_RIGHTBUTTON,
                point.x, point.y, 0, hwnd, None,
            )
            user32.PostMessageW(hwnd, 0, 0, 0)  # WM_NULL
            if chosen == 1:
                threading.Thread(target=self.app.open_ui, daemon=True).start()
            elif chosen == 2:
                threading.Thread(target=lambda: self.app.ensure_all(True), daemon=True).start()
            elif chosen == 3:
                threading.Thread(target=lambda: self.app.manager.stop_all(), daemon=True).start()
            elif chosen == 4:
                threading.Thread(target=self.app.open_favourites, daemon=True).start()
            elif chosen == 5:
                threading.Thread(target=lambda: self.app.shutdown(False), daemon=True).start()
            elif chosen == 6:
                threading.Thread(target=lambda: self.app.shutdown(True), daemon=True).start()
        finally:
            user32.DestroyMenu(menu)

    def stop(self) -> None:
        if self._hwnd:
            try:
                self._user32.PostMessageW(self._hwnd, self.WM_CLOSE, 0, 0)
            except Exception:
                pass
