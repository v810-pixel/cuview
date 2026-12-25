"""Multi-monitor translucent blue-glow overlay and global physical Esc cancel hook for cuview.

Features:
- Per-monitor DPI-aware Win32 layered windows (`UpdateLayeredWindow` with premultiplied RGBA).
- Soft blue edge glow around every connected monitor + compact top pill:
    "gemini is using your computer"
    "esc to cancel"
- Click-through & non-activating (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST |
  WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`) and hidden from screenshots/WGC capture
  (`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`).
- Low-level keyboard hook (`WH_KEYBOARD_LL`) that catches *physical* Esc presses
  (ignores synthetic/injected `SendInput` Esc from `cuview_key("escape")`) only while
  the overlay is active, writes a cancel signal file, and fades the overlay out.
- Auto-fades out after `ttl` seconds of inactivity or when the parent MCP server exits.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import io
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

# ------------------------------------------------------------------ paths & IPC

STATE_DIR = Path(tempfile.gettempdir()) / "opencode" / "cuview" / "overlay"
CONTROL_FILE = STATE_DIR / "control.json"
CANCEL_FILE = STATE_DIR / "cancel.json"
PID_FILE = STATE_DIR / "overlay.pid"

FONT_SEMIBOLD = r"C:\Windows\Fonts\seguisb.ttf"
FONT_BOLD = r"C:\Windows\Fonts\segoeuib.ttf"
FONT_REG = r"C:\Windows\Fonts\segoeui.ttf"

# --------------------------------------------------------------- Win32 constants

WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

SW_SHOWNOACTIVATE = 4
SW_HIDE = 0
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0
BI_RGB = 0
WDA_EXCLUDEFROMCAPTURE = 0x00000011

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_TIMER = 0x0113
WM_DESTROY = 0x0002
VK_ESCAPE = 0x1B
LLKHF_INJECTED = 0x10
LLKHF_LOWER_IL_INJECTED = 0x02

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259

# --------------------------------------------------------------- Win32 structs

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t


class POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", wt.LONG), ("cy", wt.LONG)]


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, WPARAM, LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(RECT), LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


# Configure critical prototypes for 64-bit pointer safety
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wt.ATOM
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
]
user32.CreateWindowExW.restype = wt.HWND
user32.UpdateLayeredWindow.argtypes = [
    wt.HWND, wt.HDC, ctypes.POINTER(POINT), ctypes.POINTER(SIZE),
    wt.HDC, ctypes.POINTER(POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD,
]
user32.UpdateLayeredWindow.restype = wt.BOOL
user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
user32.SetWindowDisplayAffinity.restype = wt.BOOL
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
user32.SetWindowsHookExW.restype = wt.HANDLE
user32.CallNextHookEx.argtypes = [wt.HANDLE, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wt.HANDLE]
user32.UnhookWindowsHookEx.restype = wt.BOOL
user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, wt.LPVOID]
user32.SetTimer.restype = ctypes.c_size_t
user32.GetDC.argtypes = [wt.HWND]
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.SetWindowPos.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.ShowWindow.restype = wt.BOOL
user32.DestroyWindow.argtypes = [wt.HWND]
user32.DestroyWindow.restype = wt.BOOL
user32.EnumDisplayMonitors.argtypes = [wt.HDC, ctypes.POINTER(RECT), MONITORENUMPROC, LPARAM]
user32.EnumDisplayMonitors.restype = wt.BOOL

gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.DeleteDC.restype = wt.BOOL
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.POINTER(BITMAPINFO), wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.DeleteObject.restype = wt.BOOL

kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HMODULE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
kernel32.GetExitCodeProcess.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
kernel32.CreateMutexW.restype = wt.HANDLE
kernel32.GetLastError.argtypes = []
kernel32.GetLastError.restype = wt.DWORD
ERROR_ALREADY_EXISTS = 183


def _enable_dpi_awareness() -> None:
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wt.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def enum_monitors() -> list[tuple[int, int, int, int]]:
    """Return [(x, y, width, height), ...] for all connected monitors."""
    rects: list[tuple[int, int, int, int]] = []

    @MONITORENUMPROC
    def _cb(_hmon, _hdc, lprect, _lparam):
        r = lprect.contents
        w = r.right - r.left
        h = r.bottom - r.top
        if w > 0 and h > 0:
            rects.append((int(r.left), int(r.top), int(w), int(h)))
        return True

    user32.EnumDisplayMonitors(None, None, _cb, 0)
    if not rects:
        w = user32.GetSystemMetrics(0) or 1920
        h = user32.GetSystemMetrics(1) or 1080
        rects.append((0, 0, int(w), int(h)))
    return rects


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = wt.DWORD(0)
        if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(h)


# --------------------------------------------------------------- Graphics (RGBA)

def _load_font(paths: list[str], size: int) -> ImageFont.FreeTypeFont:
    for p in paths:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def build_overlay_rgba(
    width: int,
    height: int,
    *,
    title: str = "gemini is using your computer",
    subtitle: str = "esc to cancel",
    cancelled: bool = False,
) -> Image.Image:
    """Render soft diffused blue edge glow + clean frameless white label with side diffusion."""
    glow_size = max(34, min(54, int(min(width, height) * 0.042)))
    if cancelled:
        outer_rgb = (235, 72, 72)
        backdrop_rgb = (40, 12, 16)
    else:
        outer_rgb = (46, 130, 255)   # clean soft Gemini blue
        backdrop_rgb = (8, 18, 36)   # deep blue-tinted mist for white text legibility

    # Smooth wide exponential edge glow with zero hard border lines
    alpha_curve = []
    for i in range(glow_size):
        t = i / float(max(1, glow_size - 1))
        a = int(round(165 * ((1.0 - t) ** 2.6)))
        alpha_curve.append(max(0, min(255, a)))

    alpha = Image.new("L", (width, height), 0)

    top_strip = Image.new("L", (1, glow_size))
    top_strip.putdata(alpha_curve)
    alpha.paste(top_strip.resize((width, glow_size), Image.NEAREST), (0, 0))

    bot_strip = Image.new("L", (1, glow_size))
    bot_strip.putdata(list(reversed(alpha_curve)))
    bot_full = Image.new("L", (width, height), 0)
    bot_full.paste(bot_strip.resize((width, glow_size), Image.NEAREST), (0, height - glow_size))
    alpha = ImageChops.lighter(alpha, bot_full)

    left_strip = Image.new("L", (glow_size, 1))
    left_strip.putdata(alpha_curve)
    left_full = Image.new("L", (width, height), 0)
    left_full.paste(left_strip.resize((glow_size, height), Image.NEAREST), (0, 0))
    alpha = ImageChops.lighter(alpha, left_full)

    right_strip = Image.new("L", (glow_size, 1))
    right_strip.putdata(list(reversed(alpha_curve)))
    right_full = Image.new("L", (width, height), 0)
    right_full.paste(right_strip.resize((glow_size, height), Image.NEAREST), (width - glow_size, 0))
    alpha = ImageChops.lighter(alpha, right_full)

    img = Image.new("RGBA", (width, height), (*outer_rgb, 0))
    img.putalpha(alpha)

    # Top centered diffused aura (no hard box, no border, no dot) + clean white typography
    font_title = _load_font([FONT_SEMIBOLD, FONT_REG], 14)
    font_sub = _load_font([FONT_REG, FONT_SEMIBOLD], 11)

    m_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    t_box = m_draw.textbbox((0, 0), title, font=font_title)
    t_w, t_h = t_box[2] - t_box[0], t_box[3] - t_box[1]
    s_box = m_draw.textbbox((0, 0), subtitle, font=font_sub) if subtitle else (0, 0, 0, 0)
    s_w, s_h = s_box[2] - s_box[0], s_box[3] - s_box[1]

    line_gap = 4 if subtitle else 0
    text_block_w = max(t_w, s_w)
    text_block_h = t_h + (line_gap + s_h if subtitle else 0)

    # Wide diffused backdrop band that fades smoothly to transparent on left/right/bottom
    pad_side = 170
    band_w = min(width, text_block_w + pad_side * 2)
    band_h = text_block_h + 120
    band = Image.new("RGBA", (band_w, band_h), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(band, "RGBA")

    # Sleek horizontally elongated dark-blue mist anchored to the top edge (zero clipping at bottom)
    cx = band_w // 2
    core_rx = text_block_w // 2 + 58
    core_ry = text_block_h + 16
    bdraw.ellipse(
        [cx - core_rx, -core_ry + 8, cx + core_rx, core_ry + 8],
        fill=(*backdrop_rgb, 185),
    )
    # Wider soft blue ambient bloom fading smoothly out to both sides
    bloom_rx = text_block_w // 2 + 105
    bloom_ry = text_block_h + 20
    bloom = Image.new("RGBA", (band_w, band_h), (0, 0, 0, 0))
    ImageDraw.Draw(bloom, "RGBA").ellipse(
        [cx - bloom_rx, -bloom_ry + 6, cx + bloom_rx, bloom_ry + 6],
        fill=(*outer_rgb, 95),
    )
    bloom = bloom.filter(ImageFilter.GaussianBlur(radius=22))
    band = band.filter(ImageFilter.GaussianBlur(radius=16))
    header = Image.alpha_composite(bloom, band)

    # Subtle soft drop shadow strictly behind glyphs for crisp legibility on bright white pages
    shadow = Image.new("RGBA", (band_w, band_h), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow, "RGBA")
    top_y = 10
    tx = (band_w - t_w) // 2 - t_box[0]
    ty = top_y - t_box[1]
    sdraw.text((tx, ty + 1), title, font=font_title, fill=(0, 8, 22, 190))
    if subtitle:
        sx = (band_w - s_w) // 2 - s_box[0]
        sy = top_y + t_h + line_gap - s_box[1]
        sdraw.text((sx, sy + 1), subtitle, font=font_sub, fill=(0, 8, 22, 165))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=2.5))
    header = Image.alpha_composite(header, shadow)

    # Pure crisp white text
    tdraw = ImageDraw.Draw(header, "RGBA")
    tdraw.text((tx, ty), title, font=font_title, fill=(255, 255, 255, 248))
    if subtitle:
        tdraw.text((sx, sy), subtitle, font=font_sub, fill=(255, 255, 255, 185))

    img.alpha_composite(header, ((width - band_w) // 2, 0))
    return img


def rgba_to_premultiplied_bgra(img: Image.Image) -> bytes:
    """Convert PIL RGBA image into top-down premultiplied BGRA bytes for UpdateLayeredWindow."""
    rgba = img.convert("RGBA")
    r, g, b, a = rgba.split()
    # Premultiply RGB by alpha using fast C-level ImageChops.multiply
    r_p = ImageChops.multiply(r, a)
    g_p = ImageChops.multiply(g, a)
    b_p = ImageChops.multiply(b, a)
    bgra = Image.merge("RGBA", (b_p, g_p, r_p, a))
    return bgra.tobytes()


# ----------------------------------------------------------- Layered window

class MonitorOverlay:
    def __init__(self, class_name: str, hinstance: int, rect: tuple[int, int, int, int]) -> None:
        self.x, self.y, self.w, self.h = rect
        ex_style = (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        self.hwnd = user32.CreateWindowExW(
            ex_style,
            class_name,
            "cuview-overlay",
            WS_POPUP,
            self.x, self.y, self.w, self.h,
            None, None, hinstance, None,
        )
        if not self.hwnd:
            raise ctypes.WinError()
        # Keep the overlay visible to the human eye, but invisible to screen capture / WGC
        user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE)

        self.screen_dc = user32.GetDC(None)
        self.mem_dc = gdi32.CreateCompatibleDC(self.screen_dc)
        self.hbmp_active = self._create_dib(
            build_overlay_rgba(self.w, self.h, title="gemini is using your computer", subtitle="esc to cancel")
        )
        self.hbmp_cancel = self._create_dib(
            build_overlay_rgba(self.w, self.h, title="cancelled", subtitle="", cancelled=True)
        )
        self._current_bmp = self.hbmp_active
        self._old_bmp = gdi32.SelectObject(self.mem_dc, self._current_bmp)
        self._visible = False
        self._alpha = 0

    def _create_dib(self, img: Image.Image) -> int:
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self.w
        bmi.bmiHeader.biHeight = -self.h  # negative => top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bits = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(
            self.screen_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0
        )
        if not hbmp or not bits.value:
            raise ctypes.WinError()
        raw = rgba_to_premultiplied_bgra(img)
        ctypes.memmove(bits.value, raw, len(raw))
        return hbmp

    def set_mode(self, cancelled: bool) -> None:
        target = self.hbmp_cancel if cancelled else self.hbmp_active
        if target != self._current_bmp:
            gdi32.SelectObject(self.mem_dc, target)
            self._current_bmp = target
            self._alpha = -1

    def present(self, alpha: int) -> None:
        a = max(0, min(255, int(alpha)))
        if a == 0:
            if self._visible:
                user32.ShowWindow(self.hwnd, SW_HIDE)
                self._visible = False
                self._alpha = 0
            return
        if not self._visible:
            user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
            user32.SetWindowPos(
                self.hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            self._visible = True
        if a == self._alpha:
            return
        self._alpha = a
        pt_dst = POINT(self.x, self.y)
        pt_src = POINT(0, 0)
        sz = SIZE(self.w, self.h)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, a, AC_SRC_ALPHA)
        user32.UpdateLayeredWindow(
            self.hwnd,
            self.screen_dc,
            ctypes.byref(pt_dst),
            ctypes.byref(sz),
            self.mem_dc,
            ctypes.byref(pt_src),
            0,
            ctypes.byref(blend),
            ULW_ALPHA,
        )

    def close(self) -> None:
        try:
            user32.ShowWindow(self.hwnd, SW_HIDE)
        except Exception:
            pass
        if self._old_bmp:
            gdi32.SelectObject(self.mem_dc, self._old_bmp)
            self._old_bmp = None
        for bmp in (self.hbmp_active, self.hbmp_cancel):
            if bmp:
                gdi32.DeleteObject(bmp)
        if self.mem_dc:
            gdi32.DeleteDC(self.mem_dc)
        if self.screen_dc:
            user32.ReleaseDC(None, self.screen_dc)
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)


# -------------------------------------------------------------- Main daemon

class OverlayDaemon:
    def __init__(self, parent_pid: int = 0, demo_seconds: float = 0.0) -> None:
        self.parent_pid = parent_pid
        self.demo_seconds = demo_seconds
        self.start_ts = time.time()
        self.active_until = (self.start_ts + demo_seconds) if demo_seconds > 0 else 0.0
        self.cancelled_until = 0.0
        self.current_alpha = 0.0
        self.last_ctrl_mtime = 0.0
        self.cancel_seq = 0
        self.overlays: list[MonitorOverlay] = []
        self.hook: int | None = None
        self._running = True
        self._wndproc = WNDPROC(self._on_wndproc)
        self._hookproc = HOOKPROC(self._on_key)

    def _is_active_for_cancel(self) -> bool:
        return time.time() < self.active_until and self.cancelled_until <= time.time()

    def _write_cancel(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.cancel_seq += 1
        payload = {"cancelled_at": time.time(), "seq": self.cancel_seq}
        tmp = CANCEL_FILE.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(CANCEL_FILE)
        except OSError:
            try:
                CANCEL_FILE.write_text(json.dumps(payload), encoding="utf-8")
            except OSError:
                pass

    def _on_key(self, nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            injected = bool(kb.flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED))
            if kb.vkCode == VK_ESCAPE and not injected and self._is_active_for_cancel():
                self.active_until = 0.0
                self.cancelled_until = time.time() + 0.45
                self._write_cancel()
                for ov in self.overlays:
                    ov.set_mode(cancelled=True)
                if self.demo_seconds > 0:
                    # End demo shortly after cancelled flash
                    self.start_ts = time.time() - self.demo_seconds + 0.65
                return 1  # consume this Esc so it doesn't close unrelated app dialogs
        return user32.CallNextHookEx(self.hook, nCode, wParam, lParam)

    def _poll_control(self) -> None:
        if self.demo_seconds > 0:
            return
        try:
            st = CONTROL_FILE.stat()
        except OSError:
            return
        if st.st_mtime <= self.last_ctrl_mtime:
            return
        self.last_ctrl_mtime = st.st_mtime
        try:
            data = json.loads(CONTROL_FILE.read_text(encoding="utf-8"))
        except Exception:
            return
        state = str(data.get("state") or "").lower()
        ts = float(data.get("ts") or time.time())
        ttl = float(data.get("ttl") or 12.0)
        if state == "active":
            self.active_until = max(self.active_until, ts + max(1.0, min(60.0, ttl)))
            self.cancelled_until = 0.0
            for ov in self.overlays:
                ov.set_mode(cancelled=False)
        elif state in ("off", "idle"):
            self.active_until = 0.0
            self.cancelled_until = 0.0
        elif state == "quit":
            self._running = False
            user32.PostQuitMessage(0)

    def _tick(self) -> None:
        now = time.time()
        if self.demo_seconds > 0 and now >= self.start_ts + self.demo_seconds + 0.45:
            self._running = False
            user32.PostQuitMessage(0)
            return
        if self.parent_pid > 0 and not _pid_alive(self.parent_pid):
            self._running = False
            user32.PostQuitMessage(0)
            return

        self._poll_control()

        if now < self.cancelled_until:
            target_alpha = 240.0
        elif now < self.active_until:
            target_alpha = 255.0
        else:
            target_alpha = 0.0

        # Smooth fade-in (~180ms) and fade-out (~250ms) at ~33fps
        if self.current_alpha < target_alpha:
            self.current_alpha = min(target_alpha, self.current_alpha + 44.0)
        elif self.current_alpha > target_alpha:
            self.current_alpha = max(target_alpha, self.current_alpha - 32.0)

        a_int = int(round(self.current_alpha))
        for ov in self.overlays:
            ov.present(a_int)
        if a_int == 0 and now >= self.cancelled_until:
            for ov in self.overlays:
                ov.set_mode(cancelled=False)

    def _on_wndproc(self, hwnd: int, msg: int, wParam: int, lParam: int) -> int:
        if msg == WM_TIMER:
            self._tick()
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wParam, lParam)

    def run(self) -> None:
        _enable_dpi_awareness()
        mutex = None
        if self.demo_seconds <= 0:
            mutex = kernel32.CreateMutexW(None, False, "Local\\CuviewOverlaySingleton")
            if mutex and kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(mutex)
                return
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass

        hinstance = kernel32.GetModuleHandleW(None)
        class_name = f"CuviewOverlayClass_{os.getpid()}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        user32.RegisterClassExW(ctypes.byref(wc))

        for rect in enum_monitors():
            self.overlays.append(MonitorOverlay(class_name, hinstance, rect))

        self.hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hookproc, None, 0)
        if self.overlays:
            user32.SetTimer(self.overlays[0].hwnd, 1, 30, None)  # ~33 Hz

        msg = wt.MSG()
        try:
            while self._running and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self.hook:
                user32.UnhookWindowsHookEx(self.hook)
                self.hook = None
            for ov in self.overlays:
                ov.close()
            try:
                if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    PID_FILE.unlink()
            except OSError:
                pass
            if mutex:
                kernel32.CloseHandle(mutex)


def main() -> None:
    parser = argparse.ArgumentParser(description="cuview multi-monitor glow overlay")
    parser.add_argument("--parent-pid", type=int, default=0, help="Exit when this PID terminates")
    parser.add_argument("--demo", type=float, default=0.0, help="Show overlay for N seconds and exit")
    args = parser.parse_args()
    OverlayDaemon(parent_pid=args.parent_pid, demo_seconds=args.demo).run()


if __name__ == "__main__":
    main()
