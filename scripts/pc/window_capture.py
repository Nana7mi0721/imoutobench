from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes
from dataclasses import dataclass

import numpy as np

from scripts.pc.windows_ctypes import load_windows_dll

SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
BI_RGB = 0
PW_RENDERFULLCONTENT = 0x00000002
SW_RESTORE = 9
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010


class WindowCaptureError(RuntimeError):
    """Raised when the benchmarked window cannot be located or captured."""


@dataclass(frozen=True)
class WindowRect:
    """Screen-space rectangle of a window client area."""

    left: int
    top: int
    width: int
    height: int


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def enable_dpi_awareness() -> None:
    """Make client-area coordinates match physical pixels."""
    if os.name != "nt":
        return
    try:
        user32 = load_windows_dll("user32")
        set_awareness_context = user32.SetProcessDpiAwarenessContext
        set_awareness_context.argtypes = [ctypes.c_void_p]
        set_awareness_context.restype = wintypes.BOOL
        if set_awareness_context(ctypes.c_void_p(-4)):
            return
    except (AttributeError, OSError):
        pass

    try:
        shcore = load_windows_dll("shcore")
        set_awareness = shcore.SetProcessDpiAwareness
        set_awareness.argtypes = [ctypes.c_int]
        set_awareness.restype = ctypes.c_long
        set_awareness(2)
    except (AttributeError, OSError):
        pass


def find_main_window(
    process_id: int,
    *,
    timeout_seconds: float = 30.0,
    poll_seconds: float = 0.005,
) -> int:
    """Return the handle of the largest visible top-level window of a PID."""
    if os.name != "nt":
        raise WindowCaptureError("window capture requires Windows")
    if process_id <= 0:
        raise WindowCaptureError("process_id must be a positive integer")
    user32 = load_windows_dll("user32")
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetClientRect.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.RECT),
    ]
    user32.GetClientRect.restype = wintypes.BOOL
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
    )
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    deadline = time.monotonic() + timeout_seconds
    while True:
        candidates: list[tuple[int, int]] = []

        def callback(hwnd: int, _lparam: int) -> bool:
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(
                wintypes.HWND(hwnd), ctypes.byref(owner)
            )
            if owner.value != process_id:
                return True
            if not user32.IsWindowVisible(wintypes.HWND(hwnd)):
                return True
            rect = wintypes.RECT()
            if not user32.GetClientRect(
                wintypes.HWND(hwnd), ctypes.byref(rect)
            ):
                return True
            width = rect.right - rect.left
            height = rect.bottom - rect.top
            if width > 0 and height > 0:
                candidates.append((width * height, int(hwnd)))
            return True

        user32.EnumWindows(callback_type(callback), 0)
        if candidates:
            return max(candidates, key=lambda item: item[0])[1]
        if time.monotonic() >= deadline:
            raise WindowCaptureError(
                f"no visible top-level window found for PID {process_id} "
                f"within {timeout_seconds:g}s"
            )
        time.sleep(poll_seconds)


def client_rect_on_screen(window_handle: int) -> WindowRect:
    """Return the client area of a window in screen coordinates."""
    if os.name != "nt":
        raise WindowCaptureError("window capture requires Windows")
    user32 = load_windows_dll("user32")
    user32.GetClientRect.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.RECT),
    ]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.POINT),
    ]
    user32.ClientToScreen.restype = wintypes.BOOL
    rect = wintypes.RECT()
    if not user32.GetClientRect(
        wintypes.HWND(window_handle), ctypes.byref(rect)
    ):
        raise WindowCaptureError("GetClientRect failed for the target window")
    origin = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(
        wintypes.HWND(window_handle), ctypes.byref(origin)
    ):
        raise WindowCaptureError("ClientToScreen failed for the target window")
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    if width <= 0 or height <= 0:
        raise WindowCaptureError("target window has an empty client area")
    return WindowRect(
        left=int(origin.x),
        top=int(origin.y),
        width=int(width),
        height=int(height),
    )


class WindowFrameCapture:
    """Capture the client area of a top-level window with GDI BitBlt.

    The source DC is the window's own device context, so the capture is not
    affected by overlapping windows. The returned array is reused between
    calls and must be copied by the caller when it is kept.
    """

    def __init__(
        self,
        window_handle: int,
        width: int,
        height: int,
        *,
        source_x: int = 0,
        source_y: int = 0,
    ) -> None:
        if os.name != "nt":
            raise WindowCaptureError("window capture requires Windows")
        if width <= 0 or height <= 0:
            raise WindowCaptureError("capture dimensions must be positive")
        self.user32 = load_windows_dll("user32")
        self.gdi32 = load_windows_dll("gdi32")
        self.user32.GetDC.argtypes = [wintypes.HWND]
        self.user32.GetDC.restype = wintypes.HDC
        self.user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self.user32.ReleaseDC.restype = ctypes.c_int
        self.gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self.gdi32.CreateCompatibleDC.restype = wintypes.HDC
        self.gdi32.CreateCompatibleBitmap.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
        ]
        self.gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        self.gdi32.SelectObject.argtypes = [
            wintypes.HDC,
            wintypes.HGDIOBJ,
        ]
        self.gdi32.SelectObject.restype = wintypes.HGDIOBJ
        self.gdi32.BitBlt.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        self.gdi32.BitBlt.restype = wintypes.BOOL
        self.gdi32.GetDIBits.argtypes = [
            wintypes.HDC,
            wintypes.HBITMAP,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.UINT,
        ]
        self.gdi32.GetDIBits.restype = ctypes.c_int
        self.gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self.gdi32.DeleteObject.restype = wintypes.BOOL
        self.gdi32.DeleteDC.argtypes = [wintypes.HDC]
        self.gdi32.DeleteDC.restype = wintypes.BOOL

        self.window_handle = int(window_handle)
        self.width = int(width)
        self.height = int(height)
        self.source_x = int(source_x)
        self.source_y = int(source_y)
        self._window_dc = self.user32.GetDC(wintypes.HWND(self.window_handle))
        if not self._window_dc:
            raise WindowCaptureError("GetDC failed for the target window")
        self._memory_dc = self.gdi32.CreateCompatibleDC(self._window_dc)
        if not self._memory_dc:
            self._release()
            raise WindowCaptureError("CreateCompatibleDC failed")
        self._bitmap = self.gdi32.CreateCompatibleBitmap(
            self._window_dc, self.width, self.height
        )
        if not self._bitmap:
            self._release()
            raise WindowCaptureError("CreateCompatibleBitmap failed")
        self._previous = self.gdi32.SelectObject(
            self._memory_dc, self._bitmap
        )
        self._buffer = ctypes.create_string_buffer(
            self.width * self.height * 4
        )
        self._info = _BITMAPINFO()
        self._info.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        self._info.bmiHeader.biWidth = self.width
        self._info.bmiHeader.biHeight = -self.height
        self._info.bmiHeader.biPlanes = 1
        self._info.bmiHeader.biBitCount = 32
        self._info.bmiHeader.biCompression = BI_RGB
        self._frame = np.empty((self.height, self.width, 3), dtype=np.uint8)

    def grab(self) -> np.ndarray:
        """Copy the current client-area pixels into a BGR array."""
        copied = self.gdi32.BitBlt(
            self._memory_dc,
            0,
            0,
            self.width,
            self.height,
            self._window_dc,
            self.source_x,
            self.source_y,
            SRCCOPY,
        )
        if not copied:
            raise WindowCaptureError("BitBlt failed for the target window")
        scanned = self.gdi32.GetDIBits(
            self._memory_dc,
            self._bitmap,
            0,
            self.height,
            self._buffer,
            ctypes.byref(self._info),
            DIB_RGB_COLORS,
        )
        if scanned == 0:
            raise WindowCaptureError("GetDIBits failed for the target window")
        raw = np.frombuffer(
            self._buffer, dtype=np.uint8, count=self.width * self.height * 4
        ).reshape(self.height, self.width, 4)
        np.copyto(self._frame[:, :, 0], raw[:, :, 0])
        np.copyto(self._frame[:, :, 1], raw[:, :, 1])
        np.copyto(self._frame[:, :, 2], raw[:, :, 2])
        return self._frame

    def close(self) -> None:
        self._release()

    def _release(self) -> None:
        if getattr(self, "_previous", None):
            self.gdi32.SelectObject(self._memory_dc, self._previous)
            self._previous = None
        if getattr(self, "_bitmap", None):
            self.gdi32.DeleteObject(self._bitmap)
            self._bitmap = None
        if getattr(self, "_memory_dc", None):
            self.gdi32.DeleteDC(self._memory_dc)
            self._memory_dc = None
        if getattr(self, "_window_dc", None):
            self.user32.ReleaseDC(
                wintypes.HWND(self.window_handle), self._window_dc
            )
            self._window_dc = None

    def __enter__(self) -> "WindowFrameCapture":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def make_window_topmost(window_handle: int) -> None:
    """Keep the benchmark window above other windows so DWM composes it.

    DxLib/WOLF pauses presentation while its window is occluded, and DWM does not
    emit composition events for a fully covered window, so an automated run whose
    foreground app (editor/console) covers the game records zero Present events.
    Raising the window to topmost is a pure z-order change; it never touches the
    game files or its rendering path.
    """
    if os.name != "nt":
        return
    user32 = load_windows_dll("user32")
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    hwnd_topmost = wintypes.HWND(-1)
    user32.SetWindowPos(
        wintypes.HWND(window_handle),
        hwnd_topmost,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
    )


def focus_window(window_handle: int) -> None:
    """Bring a window to the foreground so its client area is not covered.

    Retries a few times with an ``AttachThreadInput`` assist, and logs the window
    that actually holds the foreground if activation still fails, so focus-stealing
    external programs are easy to identify from the run log.
    """
    if os.name != "nt":
        return
    user32 = load_windows_dll("user32")
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.GetWindowTextW.argtypes = [
        wintypes.HWND,
        wintypes.LPWSTR,
        ctypes.c_int,
    ]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.BOOL,
    ]
    handle = wintypes.HWND(window_handle)
    if not user32.IsWindow(handle):
        raise WindowCaptureError("target window no longer exists")
    make_window_topmost(window_handle)
    for _attempt in range(3):
        user32.ShowWindow(handle, SW_RESTORE)
        user32.SetForegroundWindow(handle)
        time.sleep(0.05)
        if user32.GetForegroundWindow() == window_handle:
            return
        foreground = user32.GetForegroundWindow()
        foreground_pid = wintypes.DWORD()
        foreground_tid = user32.GetWindowThreadProcessId(
            foreground, ctypes.byref(foreground_pid)
        )
        current_tid = kernel32.GetCurrentThreadId()
        attached = bool(
            foreground_tid
            and user32.AttachThreadInput(current_tid, foreground_tid, True)
        )
        try:
            user32.ShowWindow(handle, SW_RESTORE)
            user32.SetForegroundWindow(handle)
        finally:
            if attached:
                user32.AttachThreadInput(current_tid, foreground_tid, False)
        time.sleep(0.1)
        if user32.GetForegroundWindow() == window_handle:
            return
    foreground = user32.GetForegroundWindow()
    title = ctypes.create_unicode_buffer(256)
    if foreground:
        user32.GetWindowTextW(foreground, title, 256)
    print(
        "[window] focus_failed: foreground "
        f"hwnd={foreground} title={title.value!r}"
    )
    time.sleep(0.1)
    make_window_topmost(window_handle)



def move_window_client_to(window_handle: int, x: int, y: int) -> None:
    """Move a window so that its client area origin lands on (x, y).

    The benchmark window has to be fully inside the visible desktop, otherwise
    pointer based macro steps are clamped by the window manager and land on
    a different element than the profile intends.
    """
    if os.name != "nt":
        return
    user32 = load_windows_dll("user32")
    user32.GetWindowRect.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.RECT),
    ]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.POINT),
    ]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    handle = wintypes.HWND(window_handle)
    window_rect = wintypes.RECT()
    if not user32.GetWindowRect(handle, ctypes.byref(window_rect)):
        raise WindowCaptureError("GetWindowRect failed for the target window")
    origin = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(handle, ctypes.byref(origin)):
        raise WindowCaptureError("ClientToScreen failed for the target window")
    target_x = window_rect.left + (x - origin.x)
    target_y = window_rect.top + (y - origin.y)
    if not user32.SetWindowPos(
        handle,
        None,
        target_x,
        target_y,
        0,
        0,
        SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
    ):
        raise WindowCaptureError("SetWindowPos failed for the target window")
    time.sleep(0.1)


def resize_window_client_to(
    window_handle: int,
    target_width: int,
    target_height: int,
) -> None:
    """Force a window's *client* area onto ``target_width`` x ``target_height``.

    WOLF-family games use a fixed project resolution; on a scaled display (e.g.
    150% DPI) the DPI-aware capture measures a larger physical client area than the
    benchmark's 1024x576 basis, so the strict size gate rejects every round. When the
    client area already matches, this is a no-op: an unnecessary ``SetWindowPos`` on a
    freshly initialised shell swapchain can inject a stray ``WM_SIZE`` mid-frame.
    Otherwise the window is resized by the current client delta (leaving the
    non-client frame intact) and polled for up to 500 ms to converge.
    """
    if os.name != "nt":
        return
    try:
        initial = client_rect_on_screen(window_handle)
    except WindowCaptureError:
        return
    if (initial.width, initial.height) == (target_width, target_height):
        print(
            f"[window] resize_skipped {initial.width}x{initial.height} "
            f"(target {target_width}x{target_height})"
        )
        return
    user32 = load_windows_dll("user32")
    user32.GetClientRect.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.RECT),
    ]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.RECT),
    ]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    handle = wintypes.HWND(window_handle)
    for _ in range(5):
        client = wintypes.RECT()
        if not user32.GetClientRect(handle, ctypes.byref(client)):
            return
        cur_w = client.right - client.left
        cur_h = client.bottom - client.top
        if cur_w == target_width and cur_h == target_height:
            print(
                f"[window] resized from {initial.width}x{initial.height} to "
                f"{target_width}x{target_height}"
            )
            return
        window = wintypes.RECT()
        if not user32.GetWindowRect(handle, ctypes.byref(window)):
            return
        new_w = (window.right - window.left) + (target_width - cur_w)
        new_h = (window.bottom - window.top) + (target_height - cur_h)
        if not user32.SetWindowPos(
            handle,
            None,
            0,
            0,
            new_w,
            new_h,
            SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE,
        ):
            return
        time.sleep(0.12)
    # Short convergence poll before the caller's strict size gate runs.
    poll_deadline = time.monotonic() + 0.5
    while time.monotonic() < poll_deadline:
        final = wintypes.RECT()
        if not user32.GetClientRect(handle, ctypes.byref(final)):
            return
        final_w = final.right - final.left
        final_h = final.bottom - final.top
        if final_w == target_width and final_h == target_height:
            print(
                f"[window] resized from {initial.width}x{initial.height} to "
                f"{target_width}x{target_height}"
            )
            return
        time.sleep(0.025)

