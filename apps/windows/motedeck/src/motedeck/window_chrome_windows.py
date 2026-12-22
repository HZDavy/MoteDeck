"""Best-effort native title-bar colors for the Windows settings window."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
from typing import Callable, Optional


_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36


def _colorref(color: object) -> int:
    """Convert a QColor-like object to Windows COLORREF (0x00BBGGRR)."""

    red = int(color.red())  # type: ignore[attr-defined]
    green = int(color.green())  # type: ignore[attr-defined]
    blue = int(color.blue())  # type: ignore[attr-defined]
    if not all(0 <= channel <= 255 for channel in (red, green, blue)):
        raise ValueError("color channel outside 0..255")
    return red | (green << 8) | (blue << 16)


def _load_set_window_attribute() -> Callable[..., int]:
    set_attribute = ctypes.WinDLL("dwmapi").DwmSetWindowAttribute
    set_attribute.argtypes = (
        wintypes.HWND,
        wintypes.DWORD,
        wintypes.LPCVOID,
        wintypes.DWORD,
    )
    set_attribute.restype = ctypes.c_long
    return set_attribute


def apply_settings_window_chrome(
    window: object,
    *,
    platform: Optional[str] = None,
    set_window_attribute: Optional[Callable[..., int]] = None,
) -> bool:
    """Keep the native caption consistent with the QML shell when activated."""

    current_platform = sys.platform if platform is None else platform
    if current_platform != "win32":
        return False

    try:
        hwnd = int(window.winId())  # type: ignore[attr-defined]
        property_value = window.property  # type: ignore[attr-defined]
        colors = (
            (_DWMWA_BORDER_COLOR, property_value("nativeBorderColor")),
            (_DWMWA_CAPTION_COLOR, property_value("nativeCaptionColor")),
            (_DWMWA_TEXT_COLOR, property_value("nativeCaptionTextColor")),
        )
        colorrefs = tuple((attribute, _colorref(color)) for attribute, color in colors)
        setter = set_window_attribute or _load_set_window_attribute()
    except (AttributeError, OSError, TypeError, ValueError):
        return False

    applied = True
    for attribute, colorref in colorrefs:
        value = wintypes.DWORD(colorref)
        try:
            result = setter(
                wintypes.HWND(hwnd),
                wintypes.DWORD(attribute),
                ctypes.byref(value),
                wintypes.DWORD(ctypes.sizeof(value)),
            )
        except (OSError, TypeError, ValueError):
            applied = False
            continue
        applied = applied and result == 0
    return applied


# ── 自绘标题区（原生无边框） ─────────────────────────────────

_WM_NCCALCSIZE = 0x0083
_WM_NCHITTEST = 0x0084
_WM_GETMINMAXINFO = 0x0024
_WM_SETICON = 0x0080
_ICON_SMALL = 0
_ICON_BIG = 1
_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x00000010
_LR_DEFAULTSIZE = 0x00000040
_GCLP_HICON = -14
_GCLP_HICONSM = -34
_SHCNE_UPDATEITEM = 0x00002000
_SHCNE_ASSOCCHANGED = 0x08000000
_SHCNF_PATHW = 0x0005
_CREATE_NO_WINDOW = 0x08000000
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_MONITOR_DEFAULTTONEAREST = 2
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

_HTCLIENT = 1
_HTLEFT = 10
_HTRIGHT = 11
_HTTOP = 12
_HTTOPLEFT = 13
_HTTOPRIGHT = 14
_HTBOTTOM = 15
_HTBOTTOMLEFT = 16
_HTBOTTOMRIGHT = 17

_filters: list = []


def _resolve_window_scale(
    window: object,
    hwnd: object,
    get_dpi_for_window: Optional[Callable[..., int]] = None,
) -> float:
    """当前窗口所在显示器的缩放比例，跨不同 DPI 显示器移动时要实时计算。"""

    if get_dpi_for_window is not None:
        try:
            dpi = int(get_dpi_for_window(hwnd))
        except (OSError, TypeError, ValueError):
            dpi = 0
        if dpi > 0:
            return max(1.0, dpi / 96.0)
    try:
        return max(1.0, float(window.devicePixelRatio()))  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        return 1.0


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _MINMAXINFO(ctypes.Structure):
    _fields_ = [
        ("ptReserved", wintypes.POINT),
        ("ptMaxSize", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("ptMinTrackSize", wintypes.POINT),
        ("ptMaxTrackSize", wintypes.POINT),
    ]


class _NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [
        ("rgrc", wintypes.RECT * 3),
        ("lppos", ctypes.c_void_p),
    ]


def _install_dwm(window: object) -> None:
    """圆角由系统绘制，标题文字颜色不再由 DWM 画（标题区是自绘的）。"""

    try:
        hwnd = wintypes.HWND(int(window.winId()))  # type: ignore[attr-defined]
        setter = _load_set_window_attribute()
        corner = wintypes.DWORD(2)  # DWMWCP_ROUND
        setter(hwnd, wintypes.DWORD(_DWMWA_WINDOW_CORNER_PREFERENCE),
               ctypes.byref(corner), wintypes.DWORD(ctypes.sizeof(corner)))
        dark = wintypes.DWORD(1 if window.property("darkMode") else 0)  # type: ignore[attr-defined]
        setter(hwnd, wintypes.DWORD(_DWMWA_USE_IMMERSIVE_DARK_MODE),
               ctypes.byref(dark), wintypes.DWORD(ctypes.sizeof(dark)))
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return


def apply_native_window_icon(
    window: object,
    icon_path: str,
    *,
    platform: Optional[str] = None,
) -> bool:
    """Set the Windows taskbar/title-bar icons from the shipped ICO file."""

    current_platform = sys.platform if platform is None else platform
    if current_platform != "win32":
        return False

    try:
        hwnd = wintypes.HWND(int(window.winId()))  # type: ignore[attr-defined]
        user32 = ctypes.WinDLL("user32")
        user32.LoadImageW.argtypes = (
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        )
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.SendMessageW.argtypes = (
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        user32.SendMessageW.restype = wintypes.LPARAM
        for icon_type, width, height in (
            (_ICON_BIG, 32, 32),
            (_ICON_SMALL, 16, 16),
        ):
            handle = user32.LoadImageW(
                None,
                str(icon_path),
                _IMAGE_ICON,
                width,
                height,
                _LR_LOADFROMFILE | _LR_DEFAULTSIZE,
            )
            if not handle:
                return False
            user32.SendMessageW(
                hwnd,
                _WM_SETICON,
                wintypes.WPARAM(icon_type),
                wintypes.LPARAM(handle),
            )
            # 任务栏 / Alt+Tab 有时读的是窗口类图标（GCLP_HICON*），
            # 只改窗口图标的实例会留下旧图标，这里一并换掉。
            try:
                user32.SetClassLongPtrW.argtypes = (
                    wintypes.HWND,
                    ctypes.c_int,
                    ctypes.c_size_t,
                )
                user32.SetClassLongPtrW.restype = ctypes.c_size_t
                user32.SetClassLongPtrW(
                    hwnd,
                    _GCLP_HICON if icon_type == _ICON_BIG else _GCLP_HICONSM,
                    handle,
                )
            except AttributeError:
                pass
    except (AttributeError, OSError, TypeError, ValueError):
        return False
    return True


def _shortcut_locations() -> list[Path]:
    """桌面、开始菜单和任务栏固定区里可能放快捷方式的目录。"""

    roots: list[Path] = []
    for env, parts in (
        ("USERPROFILE", ("Desktop",)),
        ("PUBLIC", ("Desktop",)),
        ("APPDATA", ("Microsoft", "Windows", "Start Menu", "Programs")),
        ("APPDATA", ("Microsoft", "Internet Explorer", "Quick Launch", "User Pinned", "TaskBar")),
    ):
        base = os.environ.get(env)
        if base:
            roots.append(Path(base).joinpath(*parts))
    return roots


def _motedeck_shortcuts() -> list[Path]:
    shortcuts: list[Path] = []
    for root in _shortcut_locations():
        if not root.is_dir():
            continue
        try:
            shortcuts.extend(root.rglob("MoteDeck*.lnk"))
        except OSError:
            continue
    return shortcuts


def _refresh_shell_icons() -> None:
    """让资源管理器重新读快捷方式图标，并重建图标缓存。"""

    shell32 = ctypes.windll.shell32
    for shortcut in _motedeck_shortcuts():
        try:
            # 更新时间戳，让按文件缓存的图标失效。
            os.utime(shortcut, None)
        except OSError:
            continue
        try:
            shell32.SHChangeNotify(
                _SHCNE_UPDATEITEM, _SHCNF_PATHW, str(shortcut), None
            )
        except OSError:
            continue
    try:
        shell32.SHChangeNotify(_SHCNE_ASSOCCHANGED, 0, None, None)
    except OSError:
        pass
    try:
        # ie4uinit -show：重建系统图标缓存（Win10/11 上只发
        # SHCNE_ASSOCCHANGED 经常刷不掉旧图标）。不显示窗口、不等待。
        subprocess.Popen(
            ["ie4uinit.exe", "-show"],
            creationflags=_CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def sync_installed_shortcut_icon(
    executable: str,
    icon_path: str,
    *,
    platform: Optional[str] = None,
    force: bool = False,
) -> bool:
    """让安装目录里的 MoteDeck.ico 跟随当前品牌图标。

    安装器建的桌面/开始菜单快捷方式把图标固定指向 ``{app}\\MoteDeck.ico``，
    只换窗口和托盘的话快捷方式仍显示旧图标。这里把该文件替换成当前品牌
    的 ico，并把桌面、开始菜单、任务栏固定的快捷方式逐个通知资源管理器
    刷新（``force`` 时即使内容没变也刷一次，用来清掉历史缓存）。
    开发版/便携版没有这个文件，直接跳过。
    """

    current_platform = sys.platform if platform is None else platform
    if current_platform != "win32":
        return False

    target = Path(executable).resolve().parent / "MoteDeck.ico"
    if not target.is_file():
        return False
    try:
        data = Path(icon_path).read_bytes()
        if target.read_bytes() != data:
            target.write_bytes(data)
        elif not force:
            return True
    except OSError:
        return False
    _refresh_shell_icons()
    return True


def install_frameless_window(
    window: object,
    *,
    platform: Optional[str] = None,
    resizable: bool = True,
) -> bool:
    """把系统标题栏并入客户区，同时保留系统阴影与圆角。

    规则：
      - WM_NCCALCSIZE 返回 0：客户区铺满窗口（含原标题栏区域）。
      - WM_NCHITTEST：resizable 时距窗口边缘 6px 内返回缩放热区，其余交给
        QML；固定尺寸（resizable=False）时一律交回客户区，压掉
        WS_THICKFRAME 自带的缩放热区（阴影/圆角不受影响）。
      - 拖动由 QML 的 startSystemMove() 发起，最小化/关闭按钮仍可点击。
    """

    current_platform = sys.platform if platform is None else platform
    if current_platform != "win32":
        return False

    try:
        from PySide6.QtCore import QAbstractNativeEventFilter
        user32 = ctypes.WinDLL("user32")
        user32.IsZoomed.argtypes = (wintypes.HWND,)
        user32.IsZoomed.restype = wintypes.BOOL
        user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
        user32.MonitorFromWindow.restype = ctypes.c_void_p
        user32.GetMonitorInfoW.argtypes = (ctypes.c_void_p, ctypes.POINTER(_MONITORINFO))
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
        user32.SetWindowPos.argtypes = (
            wintypes.HWND,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        )
        hwnd = wintypes.HWND(int(window.winId()))  # type: ignore[attr-defined]
        get_dpi_for_window = getattr(user32, "GetDpiForWindow", None)
        if get_dpi_for_window is not None:
            get_dpi_for_window.argtypes = (wintypes.HWND,)
            get_dpi_for_window.restype = wintypes.UINT
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError, ImportError):
        return False

    def _current_scale() -> float:
        return _resolve_window_scale(window, hwnd, get_dpi_for_window)

    class _CaptionFilter(QAbstractNativeEventFilter):
        def nativeEventFilter(self, event_type, message):  # noqa: N802
            try:
                if bytes(event_type) != b"windows_generic_MSG":
                    return (False, 0)
                msg = wintypes.MSG.from_address(int(message))
                if msg.hWnd != hwnd.value:
                    return (False, 0)
                if msg.message == _WM_NCCALCSIZE and msg.wParam:
                    self._fit_client_to_work_area(hwnd, msg.lParam)
                    return (True, 0)
                if msg.message == _WM_GETMINMAXINFO:
                    self._apply_max_bounds(hwnd, msg.lParam)
                    return (True, 0)
                if msg.message == _WM_NCHITTEST and not user32.IsZoomed(hwnd):
                    if resizable:
                        return (True, self._hit_test(hwnd, msg.lParam))
                    # 固定尺寸：接管后一律交回客户区，压掉 WS_THICKFRAME
                    # 自带的边缘缩放热区。
                    return (True, _HTCLIENT)
            except (OSError, TypeError, ValueError):
                return (False, 0)
            return (False, 0)

        def _fit_client_to_work_area(self, handle, lparam):
            """最大化时系统会把窗口按边框撑出工作区，这里把客户区夹回工作区。"""

            if not user32.IsZoomed(handle):
                return
            monitor = user32.MonitorFromWindow(handle, _MONITOR_DEFAULTTONEAREST)
            if not monitor:
                return
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                return
            work = info.rcWork
            params = _NCCALCSIZE_PARAMS.from_address(int(lparam))
            params.rgrc[0].left = work.left
            params.rgrc[0].top = work.top
            params.rgrc[0].right = work.right
            params.rgrc[0].bottom = work.bottom

        def _apply_max_bounds(self, handle, lparam):
            """Qt 的最小尺寸依赖这条消息，自行接手后要补回去。"""

            bounds = _MINMAXINFO.from_address(int(lparam))
            scale = _current_scale()
            min_w = int(round(window.minimumWidth() * scale))  # type: ignore[attr-defined]
            min_h = int(round(window.minimumHeight() * scale))  # type: ignore[attr-defined]
            bounds.ptMinTrackSize.x = max(bounds.ptMinTrackSize.x, min_w)
            bounds.ptMinTrackSize.y = max(bounds.ptMinTrackSize.y, min_h)
            if not resizable:
                # 固定尺寸：max track 也钉死在默认大小，系统级最大化
                # （Win+Up 等）也只能回到同一个尺寸。
                bounds.ptMaxTrackSize.x = min(bounds.ptMaxTrackSize.x, min_w)
                bounds.ptMaxTrackSize.y = min(bounds.ptMaxTrackSize.y, min_h)

        def _hit_test(self, handle, lparam):
            x = ctypes.c_short(lparam & 0xFFFF).value
            y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
            rect = wintypes.RECT()
            user32.GetWindowRect(handle, ctypes.byref(rect))
            border = max(4, int(round(6 * _current_scale())))
            left = x - rect.left < border
            right = rect.right - x < border
            top = y - rect.top < border
            bottom = rect.bottom - y < border
            if top and left:
                return _HTTOPLEFT
            if top and right:
                return _HTTOPRIGHT
            if bottom and left:
                return _HTBOTTOMLEFT
            if bottom and right:
                return _HTBOTTOMRIGHT
            if left:
                return _HTLEFT
            if right:
                return _HTRIGHT
            if top:
                return _HTTOP
            if bottom:
                return _HTBOTTOM
            return _HTCLIENT

    try:
        from PySide6.QtGui import QGuiApplication
        app = QGuiApplication.instance()
        if app is None:
            return False
        was_visible = bool(window.isVisible())  # type: ignore[attr-defined]
        geometry = (
            window.x(),  # type: ignore[attr-defined]
            window.y(),  # type: ignore[attr-defined]
            window.width(),  # type: ignore[attr-defined]
            window.height(),  # type: ignore[attr-defined]
        )
        if was_visible:
            window.setVisible(False)  # type: ignore[attr-defined]
        event_filter = _CaptionFilter()
        app.installNativeEventFilter(event_filter)
        _filters.append(event_filter)
        _install_dwm(window)
        # 窗口创建时自绘边框还没接管，必须强制系统重算一次非客户区。
        user32.SetWindowPos(
            hwnd,
            None,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
        )
        window.setGeometry(*geometry)  # type: ignore[attr-defined]
        if was_visible:
            window.setVisible(True)  # type: ignore[attr-defined]
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError, ImportError):
        return False
    return True

