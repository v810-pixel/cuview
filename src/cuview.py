"""cuview: fast numbered screenshot observation and desktop control for agent-desktop (MCP server).

v2.1 speed & context architecture:
- `image=False` and `after="table"` skip GDI/WGC screenshots and debug HTML entirely,
  reading only the raw UIA tree (~2-3x faster, zero image tokens).
- `image=True` downscales wide windows to `max_width=1280` and encodes as JPEG while
  updating Mapping proportionally so window-relative coordinates remain exact.
- Action tools accept `after="diff" | "table" | "full" | "none"` and `wait_ms`,
  collapsing act + re-observe into one roundtrip and one snapshot.
- `cuview_press` auto-falls back to physical click for `[twins]` / `AMBIGUOUS_TARGET`,
  and `cuview_type` supports `submit=True` + live focus lookup when `handle` is omitted.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import annotate  # noqa: E402
try:
    from mcp.server.mcpserver import Image, MCPServer  # noqa: E402
    _HAS_MCP_VERSION = True
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer, Image  # noqa: E402
    _HAS_MCP_VERSION = False
from mcp.types import TextContent  # noqa: E402

EXE_CANDIDATES = [
    os.environ.get("AGENT_DESKTOP_EXE", ""),
    str(Path.home() / ".local" / "bin" / "agent-desktop" / "agent-desktop.exe"),
    str(Path.home() / ".local" / "bin" / "agent-desktop.exe"),
    "agent-desktop.exe",
]

TMP_ROOT = Path(tempfile.gettempdir()) / "opencode" / "cuview"
OVERLAY_DIR = TMP_ROOT / "overlay"
OVERLAY_CONTROL = OVERLAY_DIR / "control.json"
OVERLAY_CANCEL = OVERLAY_DIR / "cancel.json"
OVERLAY_PID = OVERLAY_DIR / "overlay.pid"
OVERLAY_SCRIPT = Path(__file__).resolve().parent / "cuview_overlay.py"
OVERLAY_DEFAULT_TTL = 12.0
CANCEL_LOCK_SECONDS = 4.5
COMMAND_TIMEOUT = 90

_SERVER_START_TS = time.time()
_CANCEL_SEEN_TS = 0.0
_CANCEL_LOCK_UNTIL = 0.0
_OVERLAY_PROC: subprocess.Popen | None = None
_OVERLAY_ENABLED = os.environ.get("CUVIEW_NO_OVERLAY", "").strip().lower() not in ("1", "true", "yes")

CANCEL_BANNER = (
    "CANCELLED_BY_USER: The user pressed Esc to cancel Computer Use. "
    "Stop issuing desktop actions immediately and ask the user how to proceed."
)

_BUTTON_ALIASES = {
    "l": "left",
    "left": "left",
    "r": "right",
    "right": "right",
    "m": "middle",
    "middle": "middle",
}

_MODIFIER_ALIASES = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "control_l": "ctrl",
    "control_r": "ctrl",
    "shift": "shift",
    "shift_l": "shift",
    "shift_r": "shift",
    "alt": "alt",
    "alt_l": "alt",
    "alt_r": "alt",
    "option": "alt",
    "meta": "meta",
    "cmd": "meta",
    "command": "meta",
    "win": "meta",
    "super": "meta",
    "super_l": "meta",
    "super_r": "meta",
}

_KEY_ALIASES = {
    **_MODIFIER_ALIASES,
    "return": "return",
    "enter": "return",
    "kp_enter": "return",
    "numpad_enter": "return",
    "esc": "escape",
    "escape": "escape",
    "backspace": "backspace",
    "back": "backspace",
    "delete": "delete",
    "del": "delete",
    "kp_delete": "delete",
    "space": "space",
    "spacebar": "space",
    "tab": "tab",
    "iso_left_tab": "tab",
    "page_up": "pageup",
    "pageup": "pageup",
    "prior": "pageup",
    "pgup": "pageup",
    "page_down": "pagedown",
    "pagedown": "pagedown",
    "next": "pagedown",
    "pgdn": "pagedown",
    "home": "home",
    "end": "end",
    "insert": "insert",
    "ins": "insert",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "arrow_up": "up",
    "arrow_down": "down",
    "arrow_left": "left",
    "arrow_right": "right",
    "period": ".",
    "greater": ".",
    "comma": ",",
    "less": ",",
    "slash": "/",
    "question": "/",
    "backslash": "\\",
    "minus": "-",
    "underscore": "-",
    "equal": "=",
    "plus": "+",
    "semicolon": ";",
    "colon": ";",
    "apostrophe": "'",
    "quotedbl": "'",
    "bracketleft": "[",
    "bracketright": "]",
    "grave": "`",
    "asciitilde": "`",
    "kp_add": "numpadadd",
    "numpad_add": "numpadadd",
    "kp_subtract": "numpadsubtract",
    "numpad_subtract": "numpadsubtract",
    "kp_multiply": "numpadmultiply",
    "numpad_multiply": "numpadmultiply",
    "kp_divide": "numpaddivide",
    "numpad_divide": "numpaddivide",
    "kp_decimal": "numpaddecimal",
    "numpad_decimal": "numpaddecimal",
    **{f"kp_{d}": f"numpad{d}" for d in range(10)},
    **{f"numpad_{d}": f"numpad{d}" for d in range(10)},
}

_SECONDARY_ACTIONS: dict[str, tuple[str, bool]] = {
    "expand": ("expand", False),
    "collapse": ("collapse", False),
    "toggle": ("toggle", False),
    "check": ("check", False),
    "uncheck": ("uncheck", False),
    "select": ("select", False),
    "clear": ("clear", False),
    "scroll-to": ("scroll-to", False),
    "scroll_to": ("scroll-to", False),
    "scrollto": ("scroll-to", False),
    "focus": ("focus", True),
    "raise": ("focus", True),
    "hover": ("hover", True),
    "right-click": ("right-click", True),
    "right_click": ("right-click", True),
    "double-click": ("double-click", True),
    "double_click": ("double-click", True),
    "triple-click": ("triple-click", True),
    "triple_click": ("triple-click", True),
}


def _exe() -> str:
    for cand in EXE_CANDIDATES:
        if cand and Path(cand).exists():
            return cand
    return "agent-desktop.exe"


def _pythonw_exe() -> str:
    py = Path(sys.executable)
    if py.name.lower() == "python.exe":
        pyw = py.with_name("pythonw.exe")
        if pyw.exists():
            return str(pyw)
    return str(py)


def _overlay_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def _ensure_overlay() -> None:
    global _OVERLAY_PROC
    if not _OVERLAY_ENABLED or not OVERLAY_SCRIPT.exists():
        return
    if _OVERLAY_PROC is not None and _OVERLAY_PROC.poll() is None:
        return
    try:
        if OVERLAY_PID.exists():
            existing = int(OVERLAY_PID.read_text(encoding="utf-8").strip())
            if _overlay_pid_alive(existing):
                return
    except Exception:
        pass
    try:
        OVERLAY_DIR.mkdir(parents=True, exist_ok=True)
        _OVERLAY_PROC = subprocess.Popen(
            [_pythonw_exe(), str(OVERLAY_SCRIPT), "--parent-pid", str(os.getpid())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        _OVERLAY_PROC = None


def _overlay_write(state: str, ttl: float = OVERLAY_DEFAULT_TTL) -> None:
    if not _OVERLAY_ENABLED:
        return
    try:
        OVERLAY_DIR.mkdir(parents=True, exist_ok=True)
        payload = {"state": state, "ts": time.time(), "ttl": float(ttl), "pid": os.getpid()}
        tmp = OVERLAY_CONTROL.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(OVERLAY_CONTROL)
    except OSError:
        pass


def _overlay_ping(ttl: float = OVERLAY_DEFAULT_TTL) -> None:
    if not _OVERLAY_ENABLED:
        return
    _ensure_overlay()
    _overlay_write("active", ttl=ttl)


def _overlay_off() -> None:
    if not _OVERLAY_ENABLED:
        return
    _overlay_write("off", ttl=0.0)


def _read_cancel_ts() -> float:
    try:
        data = json.loads(OVERLAY_CANCEL.read_text(encoding="utf-8"))
        return float(data.get("cancelled_at") or 0.0)
    except Exception:
        return 0.0


def _consume_new_cancel() -> bool:
    global _CANCEL_SEEN_TS, _CANCEL_LOCK_UNTIL
    c_ts = _read_cancel_ts()
    if c_ts > _SERVER_START_TS and c_ts > _CANCEL_SEEN_TS:
        _CANCEL_SEEN_TS = c_ts
        _CANCEL_LOCK_UNTIL = max(time.time() + CANCEL_LOCK_SECONDS, c_ts + CANCEL_LOCK_SECONDS)
        _overlay_off()
        return True
    return False


def _check_cancel_banner() -> str | None:
    if _consume_new_cancel():
        return CANCEL_BANNER
    if time.time() < _CANCEL_LOCK_UNTIL:
        return CANCEL_BANNER
    return None


def _interruptible_sleep(seconds: float) -> bool:
    """Sleep up to `seconds`, waking within 50ms if the user presses Esc. Returns True if cancelled."""
    deadline = time.time() + max(0.0, seconds)
    while time.time() < deadline:
        if _consume_new_cancel():
            return True
        time.sleep(min(0.05, max(0.0, deadline - time.time())))
    return _consume_new_cancel()


def _begin_cu_call(ttl: float = OVERLAY_DEFAULT_TTL) -> str | None:
    banner = _check_cancel_banner()
    if banner:
        return banner
    _overlay_ping(ttl=ttl)
    return None


def run(*args: str, headed: bool = False, stdin_text: str | None = None, check_cancel: bool = True) -> dict[str, Any]:
    if check_cancel and _check_cancel_banner():
        return {"ok": False, "error": {"code": "CANCELLED_BY_USER", "message": CANCEL_BANNER}}
    cmd = [_exe(), *args]
    if headed:
        cmd.append("--headed")
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        return {"ok": False, "error": {"code": "SPAWN_FAILED", "message": str(exc)}}

    if stdin_text is not None and proc.stdin is not None:
        raw_in = stdin_text.encode("utf-8")

        def _feed_stdin() -> None:
            try:
                assert proc.stdin is not None
                proc.stdin.write(raw_in)
                proc.stdin.close()
            except OSError:
                pass

        threading.Thread(target=_feed_stdin, daemon=True).start()

    out_buf: list[bytes] = []
    err_buf: list[bytes] = []

    def _drain(stream: Any, target: list[bytes]) -> None:
        if stream is None:
            return
        try:
            target.append(stream.read())
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.time() + COMMAND_TIMEOUT
    while proc.poll() is None:
        if check_cancel and _consume_new_cancel():
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            return {"ok": False, "error": {"code": "CANCELLED_BY_USER", "message": CANCEL_BANNER}}
        if time.time() >= deadline:
            try:
                proc.kill()
            except Exception:
                pass
            return {"ok": False, "error": {"code": "TIMEOUT", "message": "agent-desktop timed out"}}
        time.sleep(0.04)

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    stdout_b = b"".join(out_buf)
    stderr_b = b"".join(err_buf)
    out = stdout_b.decode("utf-8", "replace").strip()
    if not out:
        err = stderr_b.decode("utf-8", "replace").strip()
        return {"ok": False, "error": {"code": "NO_OUTPUT", "message": err or f"exit {proc.returncode}"}}
    for line in (out, *reversed(out.splitlines())):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return {"ok": False, "error": {"code": "BAD_JSON", "message": out[:400]}}


def _normalize_key(key: str) -> str:
    """Normalize X11 keysyms and Windows aliases into agent-desktop press format."""
    raw = (key or "").strip()
    if not raw:
        return ""
    if raw == "+":
        return "+"
    trailing_plus = raw.endswith("++")
    body = raw[:-1] if trailing_plus else raw
    parts = [p.strip() for p in body.split("+") if p.strip()]
    if trailing_plus:
        parts.append("+")
    norm: list[str] = []
    for part in parts:
        low = part.lower().replace("-", "_")
        mapped = _KEY_ALIASES.get(low, part.lower())
        norm.append(mapped)
    return "+".join(norm)


def _normalize_modifiers(modifiers: list[str] | None) -> list[str]:
    out: list[str] = []
    for mod in modifiers or []:
        low = str(mod).strip().lower().replace("-", "_")
        mapped = _MODIFIER_ALIASES.get(low)
        if mapped and mapped not in out:
            out.append(mapped)
    return out


# ---------------------------------------------------------------- observation

_STATE: dict[str, Any] = {"windows": {}, "last": None}


def _resolve_window(window_id: str | None, app: str | None) -> tuple[str, dict[str, Any]]:
    if window_id:
        return window_id, {}
    env = run("list-windows", *(["--app", app] if app else []))
    wins = [w for w in (env.get("data") or []) if not w.get("minimized")]
    if not wins:
        raise RuntimeError("no visible window found" + (f" for app {app}" if app else ""))
    focused = [w for w in wins if w.get("is_focused")] or wins
    win = focused[0]
    return win["id"], win


def _to_screen_xy(
    wid: str | None, x: float, y: float, coords: str = "window"
) -> tuple[int, int]:
    """Convert window-relative (screenshot) coordinates to absolute screen coordinates."""
    if coords == "screen":
        return int(round(x)), int(round(y))
    state = _STATE["windows"].get(wid) if wid else None
    mapping: annotate.Mapping | None = (state or {}).get("mapping")
    if mapping and mapping.sx > 0 and mapping.sy > 0:
        sx = mapping.ox + (float(x) / mapping.sx)
        sy = mapping.oy + (float(y) / mapping.sy)
        return int(round(sx)), int(round(sy))
    win_bounds = annotate._bounds(((state or {}).get("window") or {}).get("bounds"))
    if win_bounds:
        return int(round(win_bounds[0] + float(x))), int(round(win_bounds[1] + float(y)))
    return int(round(x)), int(round(y))


def _window_center_screen(wid: str | None) -> tuple[int, int] | None:
    state = _STATE["windows"].get(wid) if wid else None
    if not state:
        return None
    fw, fh = state.get("frame_size") or (0, 0)
    if fw > 0 and fh > 0:
        return _to_screen_xy(wid, fw / 2, fh / 2, coords="window")
    win_bounds = annotate._bounds((state.get("window") or {}).get("bounds"))
    if win_bounds:
        return int(round(win_bounds[0] + win_bounds[2] / 2)), int(round(win_bounds[1] + win_bounds[3] / 2))
    return None


def _identity(tree: dict[str, Any]) -> dict[str, dict[str, Any]]:
    flat = annotate.flatten_tree(tree)
    out: dict[str, dict[str, Any]] = {}
    for ref, info in flat.items():
        b = annotate._bounds(info.get("bounds"))
        if not b:
            continue
        if "offscreen" in (info.get("states") or []):
            continue
        if not (info.get("name") or "").strip():
            continue
        key = f'{info.get("role")}|{info.get("name")}|{int(b[0])},{int(b[1])},{int(b[2])},{int(b[3])}'
        out[key] = {
            "role": info.get("role"),
            "name": info.get("name"),
            "states": info.get("states") or [],
            "value": info.get("value"),
        }
    return out


def _diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    added = [k for k in after if k not in before]
    removed = [k for k in before if k not in after]
    changed = [
        k for k in after
        if k in before and (
            after[k]["states"] != before[k]["states"]
            or after[k].get("value") != before[k].get("value")
        )
    ]
    coarse = (len(added) + len(removed)) > 12
    if coarse:
        added_names = {after[k]["name"] for k in added}
        removed_names = {before[k]["name"] for k in removed}
        return {
            "coarse": True,
            "added": sorted(added_names - removed_names),
            "removed": sorted(removed_names - added_names),
            "changed": [after[k]["name"] for k in changed][:6],
            "raw_added": len(added),
            "raw_removed": len(removed),
        }
    return {
        "coarse": False,
        "added": added,
        "removed": removed,
        "changed": changed,
        "raw_added": len(added),
        "raw_removed": len(removed),
    }


def _fmt_keys(keys: list[str], limit: int = 8) -> list[str]:
    lines = []
    for key in keys[:limit]:
        parts = key.split("|")
        role, name = parts[0], parts[1] if len(parts) > 1 else ""
        lines.append(f'    {role} "{name[:52]}"')
    if len(keys) > limit:
        lines.append(f"    ... {len(keys) - limit} more")
    return lines


def _semantic_action(hit: annotate.Hit) -> tuple[str, str]:
    acts = set(hit.actions or [])
    mapping = {
        "Click": "click",
        "SetFocus": "focus",
        "Toggle": "toggle",
        "Expand": "expand",
        "Collapse": "collapse",
        "Select": "select",
    }
    for name in ("Click", "SetFocus", "Toggle", "Expand", "Collapse", "Select"):
        if name in acts:
            return mapping[name], mapping[name]
    return "click", "click"


def _sibling_windows_note(window: dict[str, Any]) -> str | None:
    app_name = window.get("app_name") or window.get("app")
    wid = window.get("id")
    if not app_name or not wid:
        return None
    env = run("list-windows", "--app", str(app_name))
    if not env.get("ok"):
        return None
    others = [
        w for w in (env.get("data") or [])
        if w.get("id") != wid and not w.get("minimized")
    ]
    if not others:
        return None
    parts = [f'{w.get("id")} "{(w.get("title") or "")[:36]}"' for w in others[:4]]
    extra = f" (+{len(others) - 4} more)" if len(others) > 4 else ""
    return "sibling windows: " + ", ".join(parts) + extra


def _downscale_png(png: bytes, max_width: int) -> tuple[bytes, float, tuple[int, int]]:
    from PIL import Image as PILImage

    img = PILImage.open(io.BytesIO(png))
    w, h = img.size
    if max_width <= 0 or w <= max_width:
        return png, 1.0, (w, h)
    scale = max_width / float(w)
    nw, nh = max_width, max(1, int(round(h * scale)))
    resized = img.resize((nw, nh), PILImage.LANCZOS)
    buf = io.BytesIO()
    resized.save(buf, format="PNG")
    return buf.getvalue(), scale, (nw, nh)


def _observe_window(
    window_id: str,
    *,
    max_labels: int = 60,
    depth: int = 18,
    include_image: bool = True,
    surface: str | None = None,
    crop: str | None = None,
    zoom: int = 1,
    grid: bool = False,
    legend: bool = False,
    plain: bool = False,
    max_width: int = 1280,
    img_format: str = "jpeg",
    filter_text: str | None = None,
    verbose: bool = False,
    check_siblings: bool = True,
) -> tuple[bytes | None, str, str]:
    """Return (image_bytes_or_None, image_format, table_text)."""
    # Fast path: table-only observation skips GDI/WGC screenshot & debug HTML completely
    if not include_image:
        snap_args = [
            "snapshot",
            "--window-id", window_id,
            "--include-bounds",
            "--compact",
            "--max-depth", str(depth),
            "--timeout-ms", "6000",
        ]
        if surface:
            snap_args += ["--surface", surface]
        env = run(*snap_args)
        if not env.get("ok"):
            err = env.get("error") or {}
            return None, img_format, f"OBSERVE FAILED {err.get('code')}: {err.get('message')}"
        data = env.get("data") or {}
        tree = data.get("tree") or {}
        snapshot_id = data.get("snapshot_id") or ""
        cached_win = (_STATE["windows"].get(window_id) or {}).get("window") or {}
        window = data.get("window") or {
            "id": window_id,
            "title": tree.get("name") or cached_win.get("title") or "",
            "app_name": cached_win.get("app_name") or "",
            "bounds": tree.get("bounds") or cached_win.get("bounds"),
        }
        all_hits, skipped, mapping, (frame_w, frame_h) = annotate.collect_hits_from_tree(tree, window)
        hits, total_matched, truncated = annotate.select_hits(
            all_hits, max_labels, query=filter_text
        )
        context = annotate.extract_context(tree, hits)
        frame = {"width": frame_w, "height": frame_h}
        text = annotate.table(
            hits, window, snapshot_id, mapping, frame, skipped,
            context=context, verbose=verbose, show_coords=grid,
        )
        if surface:
            text = f"[surface={surface}]\n" + text
        if filter_text:
            text += f'\nfilter "{filter_text}": {len(hits)}/{len(all_hits)} shown'
        elif truncated:
            text += f"\n+{truncated} more elements (raise max_labels or pass filter)"
        if check_siblings:
            sib = _sibling_windows_note(window)
            if sib:
                text += f"\n{sib}"
        _STATE["windows"][window_id] = {
            "snapshot_id": snapshot_id,
            "hits": {h.n: h for h in hits},
            "by_ref": {h.ref: h for h in hits},
            "identity": _identity(tree),
            "window": window,
            "mapping": mapping,
            "context": context,
            "frame_size": (frame_w, frame_h),
            "ts": time.time(),
        }
        _STATE["last"] = window_id
        return None, img_format, text

    # Visual path: atomic snapshot + PNG from debug HTML
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    html = TMP_ROOT / f"{uuid.uuid4().hex}.html"
    snap_args = [
        "snapshot",
        "--window-id", window_id,
        "--include-bounds",
        "--compact",
        "--max-depth", str(depth),
        "--timeout-ms", "6000",
        "--debug",
        "--screenshot", str(html),
    ]
    if surface:
        snap_args += ["--surface", surface]
    env = run(*snap_args)
    try:
        if not env.get("ok"):
            err = env.get("error") or {}
            return None, img_format, f"OBSERVE FAILED {err.get('code')}: {err.get('message')}"
        tree = (env.get("data") or {}).get("tree") or {}
        snapshot_id = (env.get("data") or {}).get("snapshot_id") or ""
        meta = annotate.flatten_tree(tree)
        _, frame, png = annotate.parse_debug_html(str(html))
        nodes = frame.get("nodes") or []
        mapping = annotate.build_mapping(tree, frame, nodes)
        window = frame.get("window") or {}
        frame_w, frame_h = int(frame["width"]), int(frame["height"])
        all_hits, skipped = annotate.collect_hits(
            nodes, meta, mapping,
            frame_w, frame_h,
            str(window.get("title") or ""),
        )
        hits, _, truncated = annotate.select_hits(
            all_hits, max_labels, query=filter_text
        )
        context = annotate.extract_context(tree, hits)

        img = png
        render_hits = hits
        out_w, out_h = frame_w, frame_h
        if crop:
            img, crop_box = _crop(png, hits, crop, zoom)
            if crop_box:
                x0, y0, x1, y1 = crop_box
                render_hits = annotate.crop_hits(hits, x0, y0, x1, y1, zoom)
                out_w, out_h = (x1 - x0) * zoom, (y1 - y0) * zoom
        elif zoom > 1:
            img = _zoom(png, zoom)
            render_hits = annotate.crop_hits(hits, 0, 0, frame_w, frame_h, zoom)
            mapping = annotate.Mapping(
                mapping.ox, mapping.oy, mapping.sx * zoom, mapping.sy * zoom,
                mapping.source, mapping.coverage,
            )
            out_w, out_h = frame_w * zoom, frame_h * zoom
        elif max_width > 0 and frame_w > max_width:
            img, scale, (out_w, out_h) = _downscale_png(png, max_width)
            render_hits = annotate.scale_hits(hits, scale)
            hits = render_hits
            mapping = annotate.Mapping(
                mapping.ox, mapping.oy, mapping.sx * scale, mapping.sy * scale,
                mapping.source, mapping.coverage,
            )

        out_img = annotate.render(
            img, render_hits, grid=grid, legend=legend, dim_off=plain, img_format=img_format
        )

        out_frame = {"width": out_w, "height": out_h}
        text = annotate.table(
            hits, window, snapshot_id, mapping, out_frame, skipped,
            context=context, verbose=verbose, show_coords=grid,
        )
        if surface:
            text = f"[surface={surface}]\n" + text
        if filter_text:
            text += f'\nfilter "{filter_text}": {len(hits)}/{len(all_hits)} shown'
        elif truncated:
            text += f"\n+{truncated} more elements (raise max_labels or pass filter)"
        if check_siblings:
            sib = _sibling_windows_note(window)
            if sib:
                text += f"\n{sib}"

        _STATE["windows"][window_id] = {
            "snapshot_id": snapshot_id,
            "hits": {h.n: h for h in hits},
            "by_ref": {h.ref: h for h in hits},
            "identity": _identity(tree),
            "window": window,
            "mapping": mapping,
            "context": context,
            "frame_size": (out_w, out_h),
            "ts": time.time(),
        }
        _STATE["last"] = window_id
        return out_img, img_format, text
    finally:
        try:
            html.unlink()
        except OSError:
            pass


def _crop(
    png: bytes, hits: list[annotate.Hit], crop: str, zoom: int
) -> tuple[bytes, tuple[int, int, int, int] | None]:
    from PIL import Image as PILImage

    img = PILImage.open(io.BytesIO(png))
    target = None
    if crop.lstrip("#").isdigit():
        n = int(crop.lstrip("#"))
        target = next((h for h in hits if h.n == n), None)
    else:
        target = next((h for h in hits if h.ref == crop), None)
    if target is None:
        return png, None
    pad = 28
    x0 = max(0, target.x - pad)
    y0 = max(0, target.y - pad)
    x1 = min(img.width, target.x + target.w + pad)
    y1 = min(img.height, target.y + target.h + pad)
    box = img.crop((x0, y0, x1, y1))
    if zoom > 1:
        box = box.resize((box.width * zoom, box.height * zoom), PILImage.LANCZOS)
    buf = io.BytesIO()
    box.save(buf, format="PNG")
    return buf.getvalue(), (x0, y0, x1, y1)


def _zoom(png: bytes, zoom: int) -> bytes:
    from PIL import Image as PILImage

    if zoom <= 1:
        return png
    img = PILImage.open(io.BytesIO(png))
    img = img.resize((img.width * zoom, img.height * zoom), PILImage.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _verify(window_id: str) -> dict[str, Any] | None:
    state = _STATE["windows"].get(window_id)
    if not state:
        return None
    env = run(
        "snapshot", "--window-id", window_id, "--include-bounds", "-i", "--compact",
        "--timeout-ms", "5000",
    )
    if not env.get("ok"):
        return None
    tree = (env.get("data") or {}).get("tree") or {}
    # Keep live focus/selection context fresh even without a full re-observe
    state["context"] = annotate.extract_context(tree, list(state["hits"].values()))
    after = _identity(tree)
    return _diff(state["identity"], after)


def _refresh_focus(window_id: str) -> tuple[str, annotate.Hit | None]:
    """Quick live focus lookup when cuview_type is called without a handle."""
    env = run(
        "snapshot", "--window-id", window_id, "--include-bounds", "-i", "--compact",
        "--timeout-ms", "4000",
    )
    if not env.get("ok"):
        return "", None
    tree = (env.get("data") or {}).get("tree") or {}
    state = _STATE["windows"].get(window_id)
    hits_list = list(state["hits"].values()) if state else []
    ctx = annotate.extract_context(tree, hits_list)
    if state:
        state["context"] = ctx
    foc = ctx.get("focused") or {}
    ref = foc.get("ref") or ""
    hit = (state or {}).get("by_ref", {}).get(ref) if ref else None
    return ref, hit


def _post_action(
    lines: list[str],
    wid: str | None,
    ok: bool,
    *,
    after: str = "diff",
    verify: bool = True,
    wait_ms: int = 0,
    hint: str | None = None,
) -> list[Any]:
    if _check_cancel_banner():
        return [TextContent(type="text", text=CANCEL_BANNER)]
    mode = "none" if not verify else (after or "diff").strip().lower()
    if not ok or not wid or mode == "none":
        _overlay_ping()
        return [TextContent(type="text", text="\n".join(lines))]
    if wait_ms > 0:
        if _interruptible_sleep(min(10.0, max(0, int(wait_ms)) / 1000.0)):
            return [TextContent(type="text", text=CANCEL_BANNER)]
    if mode in ("table", "full"):
        img, fmt, text = _observe_window(
            wid,
            max_labels=60,
            depth=18,
            include_image=(mode == "full"),
            check_siblings=False,
        )
        if _check_cancel_banner():
            return [TextContent(type="text", text=CANCEL_BANNER)]
        _overlay_ping()
        blocks: list[Any] = [TextContent(type="text", text="\n".join(lines) + "\n" + text)]
        if img:
            blocks.insert(0, Image(data=img, format=fmt))
        return blocks
    diff = _verify(wid)
    if _check_cancel_banner():
        return [TextContent(type="text", text=CANCEL_BANNER)]
    if diff:
        if not diff["raw_added"] and not diff["raw_removed"] and not diff["changed"]:
            lines.append(hint or "no_visible_change: the call succeeded but the window looks identical")
        lines.extend(_diff_lines(diff))
    _overlay_ping()
    return [TextContent(type="text", text="\n".join(lines))]


def _resolve_handle(handle: str, window_id: str | None) -> tuple[str | None, annotate.Hit | None, str]:
    """handle: number, '#number', qualified ref, or bare eN (last observation)."""
    wid = window_id or _STATE["last"]
    state = _STATE["windows"].get(wid) if wid else None
    raw = str(handle).strip()
    if raw.startswith("@"):
        return wid, (state or {}).get("by_ref", {}).get(raw), raw
    num = raw.lstrip("#")
    if num.isdigit():
        if state:
            hit = state["hits"].get(int(num))
            if hit:
                return wid, hit, hit.ref
        return wid, None, ""
    if state:
        for hit in state["hits"].values():
            if hit.ref.endswith(":" + raw):
                return wid, hit, hit.ref
    return wid, None, raw


# ---------------------------------------------------------------------- tools

def _proc_hex(code: int) -> str:
    return f"0x{code & 0xFFFFFFFF:08X}"


def _win_list(app: str | None, *, include_minimized: bool = False) -> list[dict[str, Any]]:
    env = run("list-windows", *(["--app", app] if app else []))
    wins = env.get("data") or []
    if include_minimized:
        return wins
    return [w for w in wins if not w.get("minimized")]


def _spawn_direct(exe: str, args: list[str]) -> subprocess.Popen:
    return subprocess.Popen(
        [exe, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=0x00000008,  # DETACHED_PROCESS
    )


def _spawn_task(exe: str, args: list[str]) -> str:
    name = f"cuview-launch-{uuid.uuid4().hex[:8]}"
    tr = subprocess.list2cmdline([exe, *args])
    create = subprocess.run(
        ["schtasks", "/create", "/tn", name, "/tr", tr,
         "/sc", "once", "/st", "00:00", "/f", "/it"],
        capture_output=True, timeout=30,
    )
    out = (create.stdout + create.stderr).decode("utf-8", "replace").strip()
    if create.returncode != 0:
        raise RuntimeError(f"schtasks /create failed: {out[:300]}")
    subprocess.run(["schtasks", "/run", "/tn", name], capture_output=True, timeout=30)
    return name


_server_kwargs: dict[str, Any] = {
    "name": "cuview",
    "instructions": (
        "Desktop vision & control with a live multi-monitor blue glow overlay and Esc cancel. "
        "Start with cuview_windows when the target app is not yet known, then cuview_observe "
        "(use image=false for fast zero-image-token tree reads). Pass after='table' (or 'full') "
        "and wait_ms on actions that open a new view/page. Call cuview_overlay(state='off') when "
        "finished so the glow fades out immediately. If any tool returns CANCELLED_BY_USER, stop "
        "desktop actions immediately and ask the user how to proceed."
    ),
}
if _HAS_MCP_VERSION:
    _server_kwargs["version"] = "2.2.0"
server = MCPServer(**_server_kwargs)


@server.tool(
    name="cuview_overlay",
    description=(
        "Control the multi-monitor blue glow overlay ('gemini is using your computer / esc to cancel'). "
        "state='off' fades it out immediately when your desktop task is done (otherwise it auto-fades "
        "after 12s of inactivity). state='on' turns it on for ttl seconds. state='reset' clears a "
        "recent Esc cancellation lock."
    ),
    structured_output=False,
)
def cuview_overlay(state: str = "off", ttl: float = OVERLAY_DEFAULT_TTL) -> list[Any]:
    global _CANCEL_LOCK_UNTIL
    mode = (state or "off").strip().lower()
    if mode == "on":
        _CANCEL_LOCK_UNTIL = 0.0
        _overlay_ping(ttl=max(1.0, min(60.0, float(ttl))))
        return [TextContent(type="text", text=f"overlay: active (ttl={ttl:.0f}s)")]
    if mode == "reset":
        _CANCEL_LOCK_UNTIL = 0.0
        return [TextContent(type="text", text="overlay: cancel lock cleared")]
    _overlay_off()
    return [TextContent(type="text", text="overlay: off")]


@server.tool(
    name="cuview_windows",
    description=(
        "List open desktop windows (id, app, pid, bounds, focus state, title). "
        "Call this first if the target window is not already focused. "
        "Pass app to filter, include_minimized=true for minimized windows, "
        "or surfaces=true to inspect UIA surfaces (window, sheet, menu, focused)."
    ),
    structured_output=False,
)
def cuview_windows(
    app: str | None = None,
    include_minimized: bool = False,
    surfaces: bool = False,
) -> list[Any]:
    if cancelled := _check_cancel_banner():
        return [TextContent(type="text", text=cancelled)]
    wins = _win_list(app, include_minimized=include_minimized)
    lines = [f"WINDOWS count={len(wins)}" + (f' app="{app}"' if app else "")]
    for w in wins:
        flags = []
        if w.get("is_focused"):
            flags.append("focused")
        if w.get("minimized"):
            flags.append("minimized")
        flag_s = f" [{','.join(flags)}]" if flags else ""
        b = annotate._bounds(w.get("bounds"))
        pos = f"{int(b[2])}x{int(b[3])}@{int(b[0])},{int(b[1])}" if b else "?"
        title = (w.get("title") or "").replace("\n", " ")[:72]
        lines.append(
            f'  {w.get("id", "?")} | {w.get("app_name") or "?"} | pid={w.get("pid", "?")} | '
            f'{pos}{flag_s} "{title}"'
        )
    if surfaces:
        senv = run("list-surfaces", *(["--app", app] if app else []))
        if senv.get("ok"):
            sdata = senv.get("data") or []
            lines.append(f"SURFACES count={len(sdata)}")
            for s in sdata[:30]:
                if isinstance(s, dict):
                    kind = s.get("kind") or s.get("surface") or "?"
                    sname = (s.get("title") or s.get("name") or "")[:50]
                    sapp = s.get("app_name") or s.get("app") or ""
                    extra = f" items={s['item_count']}" if "item_count" in s else ""
                    lines.append(f'  {kind} | {sapp} | "{sname}"{extra}')
                else:
                    lines.append(f"  {s}")
        else:
            err = senv.get("error") or {}
            lines.append(f"SURFACES FAILED {err.get('code')}: {err.get('message', '')[:120]}")
    return [TextContent(type="text", text="\n".join(lines))]


@server.tool(
    name="cuview_focus",
    description=(
        "Bring an open window to the foreground and confirm OS focus. "
        "Target by window_id, app, or partial title. With observe=true, returns a fresh "
        "observation right away (pass image=false for a fast table-only read)."
    ),
    structured_output=False,
)
def cuview_focus(
    window_id: str | None = None,
    app: str | None = None,
    title: str | None = None,
    observe: bool = False,
    image: bool = True,
) -> list[Any]:
    if cancelled := _begin_cu_call():
        return [TextContent(type="text", text=cancelled)]
    args = ["focus-window"]
    wid = window_id
    if wid:
        args += ["--window-id", wid]
    if app:
        args += ["--app", app]
    if title:
        args += ["--title", title]
    if len(args) == 1:
        if _STATE["last"]:
            wid = _STATE["last"]
            args += ["--window-id", wid]
        else:
            return [TextContent(type="text", text="pass window_id, app, or title to focus")]
    env = run(*args)
    lines = [_result_line(env, f"focus-window {wid or app or title}")]
    if observe and env.get("ok"):
        target_wid = wid or (env.get("data") or {}).get("window_id")
        if not target_wid:
            try:
                target_wid, _ = _resolve_window(None, app)
            except RuntimeError:
                target_wid = None
        if target_wid:
            img, fmt, text = _observe_window(
                target_wid, max_labels=60, depth=18, include_image=image
            )
            blocks: list[Any] = [TextContent(type="text", text="\n".join(lines) + "\n" + text)]
            if img:
                blocks.insert(0, Image(data=img, format=fmt))
            return blocks
    return [TextContent(type="text", text="\n".join(lines))]


@server.tool(
    name="cuview_launch",
    description=(
        "Start an application from this MCP server process (interactive session, past the sandbox), "
        "wait for its window, and optionally observe it. mode=auto tries direct spawn then schtasks /it."
    ),
    structured_output=False,
)
def cuview_launch(
    exe: str,
    args: list[str] | None = None,
    app: str | None = None,
    wait_seconds: int = 20,
    observe: bool = False,
    image: bool = True,
    mode: str = "auto",
) -> list[Any]:
    if cancelled := _begin_cu_call(ttl=max(OVERLAY_DEFAULT_TTL, float(wait_seconds) + 5.0)):
        return [TextContent(type="text", text=cancelled)]
    args = list(args or [])
    app = app or Path(exe).stem
    before = {w["id"] for w in _win_list(app)}
    lines = [f'launch "{exe}" args={args} mode={mode} app="{app}"']
    proc = None
    task = None
    try:
        if mode in ("auto", "direct"):
            try:
                proc = _spawn_direct(exe, args)
                lines.append(f"spawned pid={proc.pid} from the MCP server session")
            except OSError as exc:
                lines.append(f"direct spawn failed: {exc}")
        win = _await_window(proc.pid if proc else None, app, max(1, wait_seconds), before)
        if win is None and proc is not None and proc.poll() is not None:
            code = proc.returncode
            lines.append(f"child exited early: {_proc_hex(code)}")
            if (code & 0xFFFFFFFF) == 0xC0000142:
                lines.append(
                    "STATUS_DLL_INIT_FAILED: MCP server itself is sandboxed. "
                    "Ask the user to start the app manually or unsandbox cuview."
                )
        if win is None and mode in ("auto", "task"):
            lines.append("no window yet; trying a one-shot interactive scheduled task")
            try:
                task = _spawn_task(exe, args)
                win = _await_window(None, app, max(1, wait_seconds), before)
            except Exception as exc:  # noqa: BLE001
                lines.append(f"task fallback failed: {exc}")
        if win is None:
            alive = "running" if proc and proc.poll() is None else "not running"
            lines.append(f'no window matched app "{app}" within {wait_seconds}s ({alive})')
            return [TextContent(type="text", text="\n".join(lines))]
        lines.append(
            f'window {win["id"]} "{win.get("title", "")}" pid={win.get("pid")} '
            f'app={win.get("app_name")}'
        )
        if observe:
            img, fmt, text = _observe_window(
                win["id"], max_labels=60, depth=18, include_image=image
            )
            blocks: list[Any] = [TextContent(type="text", text="\n".join(lines) + "\n" + text)]
            if img:
                blocks.insert(0, Image(data=img, format=fmt))
            return blocks
        return [TextContent(type="text", text="\n".join(lines))]
    finally:
        if task:
            subprocess.run(
                ["schtasks", "/delete", "/tn", task, "/f"], capture_output=True, timeout=30
            )


def _await_window(
    pid: int | None, app: str | None, timeout: int, before: set[str]
) -> dict[str, Any] | None:
    deadline = time.time() + timeout
    while True:
        wins = _win_list(app)
        if pid:
            for win in wins:
                if win.get("pid") == pid:
                    return win
        for win in wins:
            if win["id"] not in before:
                return win
        if time.time() >= deadline:
            return None
        time.sleep(0.3)


@server.tool(
    name="cuview_observe",
    description=(
        "Capture a window as a numbered index plus focus/selection context (and optional annotated screenshot). "
        "Set image=false for a fast zero-image-token tree read (skips screenshot capture entirely). "
        "Pass filter='text' to narrow dense UIs, surface='menu'|'sheet' for popups/modals, "
        "max_width (default 1280) to control screenshot resolution, or verbose=true for full refs & bounds. "
        "Always specify app or window_id (call cuview_windows first if unsure which window to target)."
    ),
    structured_output=False,
)
def cuview_observe(
    window_id: str | None = None,
    app: str | None = None,
    surface: str | None = None,
    max_labels: int = 60,
    depth: int = 18,
    image: bool = True,
    max_width: int = 1280,
    filter: str | None = None,
    verbose: bool = False,
    crop: str | None = None,
    zoom: int = 1,
    grid: bool = False,
    legend: bool = False,
) -> list[Any]:
    if cancelled := _begin_cu_call():
        return [TextContent(type="text", text=cancelled)]
    wid, _ = _resolve_window(window_id, app)
    img, fmt, text = _observe_window(
        wid,
        max_labels=max(1, min(200, max_labels)),
        depth=max(4, min(40, depth)),
        include_image=image,
        surface=surface,
        crop=crop,
        zoom=max(1, min(4, zoom)),
        grid=grid,
        legend=legend,
        max_width=max(0, min(3840, max_width)),
        filter_text=filter,
        verbose=verbose,
    )
    if cancelled := _check_cancel_banner():
        return [TextContent(type="text", text=cancelled)]
    _overlay_ping()
    blocks: list[Any] = []
    if img:
        blocks.append(Image(data=img, format=fmt))
    blocks.append(TextContent(type="text", text=text))
    return blocks


@server.tool(
    name="cuview_press",
    description=(
        "Click an element by handle ('12') from the last observation, qualified ref (@snap:eN), "
        "or window-relative (x, y) coordinates. Automatically uses physical mouse click for [twins] "
        "or when semantic click returns AMBIGUOUS_TARGET/POLICY_DENIED. "
        "Supports button ('left'/'right'/'middle'), click_count (1/2/3), modifiers (['ctrl','shift','alt']). "
        "Set after='table' (fast, no image) or after='full' (with screenshot) + wait_ms to get the new "
        "window state in the same call without a separate cuview_observe."
    ),
    structured_output=False,
)
def cuview_press(
    handle: str | None = None,
    x: float | None = None,
    y: float | None = None,
    coords: str = "window",
    button: str = "left",
    click_count: int = 1,
    modifiers: list[str] | None = None,
    window_id: str | None = None,
    physical: bool | None = None,
    after: str = "diff",
    wait_ms: int = 0,
    verify: bool = True,
    timeout_ms: int = 5000,
) -> list[Any]:
    if cancelled := _begin_cu_call(ttl=OVERLAY_DEFAULT_TTL + max(0, int(wait_ms)) / 1000.0):
        return [TextContent(type="text", text=cancelled)]
    btn = _BUTTON_ALIASES.get((button or "left").strip().lower(), "left")
    cnt = max(1, min(3, int(click_count or 1)))
    mods = _normalize_modifiers(modifiers)
    t_ms = str(max(500, min(30000, timeout_ms)))

    if handle is None and (x is None or y is None):
        return [TextContent(type="text", text="pass either handle or (x, y) coordinates")]

    wid = window_id or _STATE["last"]
    hit: annotate.Hit | None = None
    ref = ""
    if handle is not None:
        wid, hit, ref = _resolve_handle(handle, window_id)
        if not hit and not ref:
            return [TextContent(type="text", text=f"handle {handle} is not in the last observation; call cuview_observe first")]

    auto_physical = physical is None and hit is not None and hit.ambiguous and btn == "left" and cnt == 1 and not mods
    use_physical = (handle is None) or (physical is True) or auto_physical or bool(mods) or btn == "middle"

    def _do_physical(reason: str = "") -> tuple[dict[str, Any], str]:
        if handle is not None:
            assert hit is not None
            bx, by, bw, bh = hit.raw
            sx, sy = int(round(bx + bw / 2)), int(round(by + bh / 2))
            target_desc = f'#{hit.n} "{hit.name[:40]}"'
        else:
            sx, sy = _to_screen_xy(wid, float(x), float(y), coords=coords)
            target_desc = f"({int(round(float(x)))},{int(round(float(y)))}) [{coords}->screen {sx},{sy}]"
        args = ["mouse-click", f"--xy={sx},{sy}", "--button", btn, "--count", str(cnt)]
        for m in mods:
            args += ["--modifiers", m]
        res = run(*args, headed=True)
        how = f"physical {btn}x{cnt}" + (f" +{'+'.join(mods)}" if mods else "") + (f", {reason}" if reason else "")
        return res, f"press {target_desc} ({how})"

    if use_physical:
        if handle is not None and not hit:
            return [TextContent(type="text", text="physical/modifier click needs a handle from cuview_observe")]
        env, what = _do_physical("auto-twins" if auto_physical else "")
    elif btn == "right":
        env = run("right-click", ref, "--timeout-ms", t_ms, headed=True)
        what = f'press #{hit.n if hit else "?"} "{hit.name[:40] if hit else ref}" (right-click)'
    elif cnt == 2:
        env = run("double-click", ref, "--timeout-ms", t_ms, headed=True)
        what = f'press #{hit.n if hit else "?"} "{hit.name[:40] if hit else ref}" (double-click)'
    elif cnt == 3:
        env = run("triple-click", ref, "--timeout-ms", t_ms, headed=True)
        what = f'press #{hit.n if hit else "?"} "{hit.name[:40] if hit else ref}" (triple-click)'
    else:
        action, _ = _semantic_action(hit) if hit else ("click", "click")
        if action == "select":
            return [TextContent(
                type="text",
                text=f'#{hit.n} "{hit.name}" is a selector; call cuview_action(handle="{hit.n}", action="select", value="...")',
            )]
        needs_headed = action == "focus"
        env = run(action, ref, "--timeout-ms", t_ms, headed=needs_headed)
        what = f'press #{hit.n if hit else "?"} "{hit.name[:40] if hit else ref}" (semantic {action})'
        # Automatic physical fallback when semantic click is rejected as ambiguous/denied
        if not env.get("ok") and physical is None and hit is not None:
            code = (env.get("error") or {}).get("code")
            if code in ("AMBIGUOUS_TARGET", "POLICY_DENIED", "ACTION_NOT_SUPPORTED"):
                env, what = _do_physical(f"fallback from {code}")

    lines = [_result_line(env, what)]
    return _post_action(lines, wid, bool(env.get("ok")), after=after, verify=verify, wait_ms=wait_ms)


@server.tool(
    name="cuview_type",
    description=(
        "Enter text into a text element by handle (or the currently focused element if handle is omitted, "
        "auto-refreshing live focus if stale). mode='auto' tries fast headless set-value first and falls back "
        "to headed typing via --stdin. Set submit=true to press Return immediately after typing, and "
        "after='table'|'full' + wait_ms to get the resulting page/window state in one call."
    ),
    structured_output=False,
)
def cuview_type(
    text: str,
    handle: str | None = None,
    window_id: str | None = None,
    clear: bool = True,
    mode: str = "auto",
    submit: bool = False,
    after: str = "diff",
    wait_ms: int = 0,
    verify: bool = True,
    timeout_ms: int = 10000,
) -> list[Any]:
    if cancelled := _begin_cu_call(ttl=OVERLAY_DEFAULT_TTL + max(0, int(wait_ms)) / 1000.0):
        return [TextContent(type="text", text=cancelled)]
    wid = window_id or _STATE["last"]
    hit: annotate.Hit | None = None
    ref = ""
    if handle is not None:
        wid, hit, ref = _resolve_handle(handle, window_id)
    elif wid:
        foc = ((_STATE["windows"].get(wid) or {}).get("context") or {}).get("focused") or {}
        if foc.get("ref"):
            ref = foc["ref"]
            hit = (_STATE["windows"].get(wid) or {}).get("by_ref", {}).get(ref)
        else:
            ref, hit = _refresh_focus(wid)
    if not ref:
        return [TextContent(
            type="text",
            text=(
                f"handle {handle} is not in the last observation; call cuview_observe first"
                if handle is not None
                else "no focused editable element found; pass handle or click the input first"
            ),
        )]

    t_ms = str(max(500, min(60000, timeout_ms)))
    label = f'#{hit.n} "{hit.name[:40]}"' if hit else ref
    chosen = (mode or "auto").strip().lower()
    env: dict[str, Any] = {}
    used = ""
    reformatted_line: str | None = None

    if chosen in ("auto", "set_value") and (chosen == "set_value" or clear):
        env = run("set-value", ref, "--stdin", "--timeout-ms", t_ms, stdin_text=text)
        used = "set-value"
        if not env.get("ok") and chosen == "auto":
            err = env.get("error") or {}
            code = err.get("code")
            kind = (err.get("details") or {}).get("kind")
            if code == "ACTION_FAILED" and kind == "post_action_verification":
                post = (err.get("details") or {}).get("post_state")
                reformatted_line = f"ok (reformatted by app): set-value {label} ({len(text)} chars) post_state={post}"
                env = {"ok": True}
            else:
                if clear:
                    run("clear", ref, "--timeout-ms", t_ms)
                env = run("type", ref, "--stdin", "--timeout-ms", t_ms, headed=True, stdin_text=text)
                used = "type (fallback)"
    else:
        if clear:
            run("clear", ref, "--timeout-ms", t_ms)
        env = run("type", ref, "--stdin", "--timeout-ms", t_ms, headed=True, stdin_text=text)
        used = "type"

    lines = [reformatted_line or _result_line(env, f"{used} {label} ({len(text)} chars)")]
    if submit and env.get("ok"):
        sub_args = ["press", "return"]
        if wid:
            sub_args += ["--window-id", wid]
        sub_env = run(*sub_args, headed=True)
        lines.append(_result_line(sub_env, "submit (return)"))
    return _post_action(
        lines, wid, bool(env.get("ok")),
        after=after, verify=verify, wait_ms=wait_ms,
        hint="no_visible_change: text may not have landed",
    )


@server.tool(
    name="cuview_action",
    description=(
        "Invoke a secondary accessibility or pointer action on an element by handle: "
        "expand, collapse, toggle, check, uncheck, select (requires value), clear, focus, scroll_to, hover. "
        "Supports after='diff'|'table'|'full'|'none' and wait_ms."
    ),
    structured_output=False,
)
def cuview_action(
    handle: str,
    action: str,
    value: str | None = None,
    window_id: str | None = None,
    after: str = "diff",
    wait_ms: int = 0,
    verify: bool = True,
    timeout_ms: int = 5000,
) -> list[Any]:
    if cancelled := _begin_cu_call(ttl=OVERLAY_DEFAULT_TTL + max(0, int(wait_ms)) / 1000.0):
        return [TextContent(type="text", text=cancelled)]
    wid, hit, ref = _resolve_handle(handle, window_id)
    if not ref:
        return [TextContent(type="text", text=f"handle {handle} is not in the last observation; call cuview_observe first")]
    norm = (action or "").strip().lower().replace(" ", "_")
    spec = _SECONDARY_ACTIONS.get(norm)
    if not spec:
        allowed = ", ".join(sorted({v[0] for v in _SECONDARY_ACTIONS.values()}))
        return [TextContent(type="text", text=f'unknown action "{action}"; supported: {allowed}')]
    cmd, needs_headed = spec
    t_ms = str(max(500, min(30000, timeout_ms)))
    args = [cmd, ref]
    if cmd == "select":
        if value is None:
            return [TextContent(type="text", text='action="select" requires value="..."')]
        args.append(str(value))
    args += ["--timeout-ms", t_ms]
    env = run(*args, headed=needs_headed)
    label = f'#{hit.n} "{hit.name[:40]}"' if hit else ref
    what = f"{cmd} {label}" + (f' value="{value[:32]}"' if value is not None else "")
    lines = [_result_line(env, what)]
    return _post_action(lines, wid, bool(env.get("ok")), after=after, verify=verify, wait_ms=wait_ms)


@server.tool(
    name="cuview_scroll",
    description=(
        "Scroll an element by handle (semantic UIA scroll with mouse-wheel fallback) "
        "or scroll with the mouse wheel at window-relative (x, y) coordinates (defaults to window centre). "
        "Use direction ('down'/'up'/'left'/'right') + amount (default 5), or explicit dx/dy wheel lines. "
        "Supports modifiers (e.g. ['ctrl'] for zooming), after='diff'|'table'|'full'|'none', and wait_ms."
    ),
    structured_output=False,
)
def cuview_scroll(
    handle: str | None = None,
    x: float | None = None,
    y: float | None = None,
    coords: str = "window",
    direction: str = "down",
    amount: int = 5,
    dx: int | None = None,
    dy: int | None = None,
    modifiers: list[str] | None = None,
    window_id: str | None = None,
    physical: bool = False,
    after: str = "diff",
    wait_ms: int = 0,
    verify: bool = True,
    timeout_ms: int = 5000,
) -> list[Any]:
    if cancelled := _begin_cu_call(ttl=OVERLAY_DEFAULT_TTL + max(0, int(wait_ms)) / 1000.0):
        return [TextContent(type="text", text=cancelled)]
    wid = window_id or _STATE["last"]
    mods = _normalize_modifiers(modifiers)
    dir_l = (direction or "down").strip().lower()
    if dir_l not in ("up", "down", "left", "right"):
        return [TextContent(type="text", text=f'invalid direction "{direction}"; use up/down/left/right')]
    amt = max(1, min(100, int(amount or 5)))

    if handle is not None and not physical and not mods and dx is None and dy is None:
        wid, hit, ref = _resolve_handle(handle, window_id)
        if not ref:
            return [TextContent(type="text", text=f"handle {handle} is not in the last observation; call cuview_observe first")]
        t_ms = str(max(500, min(30000, timeout_ms)))
        env = run("scroll", ref, "--direction", dir_l, "--amount", str(amt), "--timeout-ms", t_ms)
        if env.get("ok"):
            label = f'#{hit.n} "{hit.name[:40]}"' if hit else ref
            lines = [_result_line(env, f"scroll {label} {dir_l} x{amt}")]
            return _post_action(lines, wid, True, after=after, verify=verify, wait_ms=wait_ms)
        code = (env.get("error") or {}).get("code")
        if not hit or code not in ("POLICY_DENIED", "ACTION_NOT_SUPPORTED", "ACTION_FAILED"):
            return [TextContent(type="text", text=_result_line(env, f"scroll {ref} {dir_l} x{amt}"))]
        bx, by, bw, bh = hit.raw
        sx, sy = int(round(bx + bw / 2)), int(round(by + bh / 2))
        where = f"#{hit.n} centre ({sx},{sy})"
    else:
        if handle is not None:
            wid, hit, _ = _resolve_handle(handle, window_id)
            if not hit:
                return [TextContent(type="text", text=f"handle {handle} is not in the last observation; call cuview_observe first")]
            bx, by, bw, bh = hit.raw
            sx, sy = int(round(bx + bw / 2)), int(round(by + bh / 2))
            where = f"#{hit.n} centre ({sx},{sy})"
        elif x is not None and y is not None:
            sx, sy = _to_screen_xy(wid, float(x), float(y), coords=coords)
            where = f"({int(round(float(x)))},{int(round(float(y)))}) [{coords}->screen {sx},{sy}]"
        else:
            centre = _window_center_screen(wid)
            if not centre:
                return [TextContent(type="text", text="no target coordinates or observation; pass (x, y) or call cuview_observe first")]
            sx, sy = centre
            where = f"window centre ({sx},{sy})"

    if dx is None and dy is None:
        wheel_dx = amt if dir_l == "right" else (-amt if dir_l == "left" else 0)
        wheel_dy = amt if dir_l == "up" else (-amt if dir_l == "down" else 0)
    else:
        wheel_dx = int(dx or 0)
        wheel_dy = int(dy or 0)

    args = ["mouse-wheel", f"--x={sx}", f"--y={sy}", f"--dy={wheel_dy}", f"--dx={wheel_dx}"]
    for m in mods:
        args += ["--modifiers", m]
    env = run(*args, headed=True)
    what = f"mouse-wheel at {where} dx={wheel_dx} dy={wheel_dy}" + (f" +{'+'.join(mods)}" if mods else "")
    lines = [_result_line(env, what)]
    return _post_action(lines, wid, bool(env.get("ok")), after=after, verify=verify, wait_ms=wait_ms)


@server.tool(
    name="cuview_drag",
    description=(
        "Drag from a source handle or (from_x, from_y) to a destination handle or (to_x, to_y). "
        "Coordinates are window-relative by default. Supports after='diff'|'table'|'full'|'none' and wait_ms."
    ),
    structured_output=False,
)
def cuview_drag(
    from_handle: str | None = None,
    to_handle: str | None = None,
    from_x: float | None = None,
    from_y: float | None = None,
    to_x: float | None = None,
    to_y: float | None = None,
    coords: str = "window",
    duration_ms: int | None = None,
    drop_delay_ms: int | None = None,
    window_id: str | None = None,
    after: str = "diff",
    wait_ms: int = 0,
    verify: bool = True,
    timeout_ms: int = 8000,
) -> list[Any]:
    if cancelled := _begin_cu_call(ttl=OVERLAY_DEFAULT_TTL + max(0, int(wait_ms)) / 1000.0):
        return [TextContent(type="text", text=cancelled)]
    wid = window_id or _STATE["last"]
    args = ["drag"]
    desc_parts = []

    if from_handle is not None:
        wid, hit, ref = _resolve_handle(from_handle, wid)
        if not ref:
            return [TextContent(type="text", text=f"from_handle {from_handle} is not in the last observation")]
        args += ["--from", ref]
        desc_parts.append(f"#{hit.n}" if hit else ref)
    elif from_x is not None and from_y is not None:
        sx, sy = _to_screen_xy(wid, float(from_x), float(from_y), coords=coords)
        args += [f"--from-xy={sx},{sy}"]
        desc_parts.append(f"({sx},{sy})")
    else:
        return [TextContent(type="text", text="pass from_handle or (from_x, from_y)")]

    if to_handle is not None:
        _, hit2, ref2 = _resolve_handle(to_handle, wid)
        if not ref2:
            return [TextContent(type="text", text=f"to_handle {to_handle} is not in the last observation")]
        args += ["--to", ref2]
        desc_parts.append(f"#{hit2.n}" if hit2 else ref2)
    elif to_x is not None and to_y is not None:
        tx, ty = _to_screen_xy(wid, float(to_x), float(to_y), coords=coords)
        args += [f"--to-xy={tx},{ty}"]
        desc_parts.append(f"({tx},{ty})")
    else:
        return [TextContent(type="text", text="pass to_handle or (to_x, to_y)")]

    if duration_ms is not None:
        args += ["--duration", str(max(20, min(10000, int(duration_ms))))]
    if drop_delay_ms is not None:
        args += ["--drop-delay", str(max(0, min(5000, int(drop_delay_ms))))]
    args += ["--timeout-ms", str(max(1000, min(30000, int(timeout_ms))))]

    env = run(*args, headed=True)
    lines = [_result_line(env, f"drag {desc_parts[0]} -> {desc_parts[1]}")]
    return _post_action(lines, wid, bool(env.get("ok")), after=after, verify=verify, wait_ms=wait_ms)


@server.tool(
    name="cuview_key",
    description=(
        "Send a key or key chord to a window. Normalizes agent-desktop names (return, ctrl+s, ctrl+t) "
        "and X11/Windows aliases (Return, Control_L+Shift_L+period, KP_0, Numpad_Enter). "
        "Set after='table'|'full'|'none' + wait_ms to avoid a separate cuview_observe call."
    ),
    structured_output=False,
)
def cuview_key(
    key: str,
    window_id: str | None = None,
    headed: bool = True,
    force: bool = False,
    after: str = "diff",
    wait_ms: int = 0,
    verify: bool = True,
) -> list[Any]:
    if cancelled := _begin_cu_call(ttl=OVERLAY_DEFAULT_TTL + max(0, int(wait_ms)) / 1000.0):
        return [TextContent(type="text", text=cancelled)]
    wid = window_id or _STATE["last"]
    norm_key = _normalize_key(key)
    if not norm_key:
        return [TextContent(type="text", text="key must not be empty")]
    args = ["press", norm_key]
    if wid:
        args += ["--window-id", wid]
    if force:
        args.append("--force")
    env = run(*args, headed=headed)
    if not env.get("ok"):
        code = (env.get("error") or {}).get("code")
        if code in ("STALE_REF", "INVALID_ARGS", "ACTION_FAILED") and wid:
            fallback = ["press", norm_key] + (["--force"] if force else [])
            env = run(*fallback, headed=headed)
    what = f"press key {norm_key}" + (f" (from {key})" if norm_key != key else "")
    lines = [_result_line(env, what)]
    return _post_action(lines, wid, bool(env.get("ok")), after=after, verify=verify, wait_ms=wait_ms)


@server.tool(
    name="cuview_shot",
    description=(
        "Crisp PNG zoomed crop of one element (or the whole window) from a fresh capture. "
        "Use it to read small text or confirm a visual state; plain=true hides the boxes."
    ),
    structured_output=False,
)
def cuview_shot(
    handle: str | None = None,
    window_id: str | None = None,
    zoom: int = 2,
    plain: bool = True,
) -> list[Any]:
    if cancelled := _begin_cu_call():
        return [TextContent(type="text", text=cancelled)]
    wid, _, _ = _resolve_handle(handle, window_id) if handle else (window_id or _STATE["last"], None, "")
    if not wid:
        return [TextContent(type="text", text="no window: call cuview_observe first or pass window_id")]
    crop = handle if handle else None
    img, fmt, text = _observe_window(
        wid,
        max_labels=60,
        depth=18,
        include_image=True,
        crop=crop,
        zoom=max(1, min(6, zoom)),
        grid=False,
        legend=False,
        plain=plain,
        max_width=0,
        img_format="png",
        check_siblings=False,
    )
    if not img:
        return [TextContent(type="text", text=text)]
    head = text.splitlines()[0]
    return [Image(data=img, format=fmt), TextContent(type="text", text=head)]


@server.tool(
    name="cuview_diff",
    description="Re-read the window and report what changed since the last cuview_observe or action.",
    structured_output=False,
)
def cuview_diff(window_id: str | None = None) -> list[Any]:
    wid = window_id or _STATE["last"]
    if not wid:
        return [TextContent(type="text", text="no observation yet")]
    diff = _verify(wid)
    if diff is None:
        return [TextContent(type="text", text="could not re-read the window; call cuview_observe")]
    if not diff["raw_added"] and not diff["raw_removed"] and not diff["changed"]:
        return [TextContent(type="text", text="no_visible_change")]
    return [TextContent(type="text", text="\n".join(_diff_lines(diff)))]


def _result_line(env: dict[str, Any], what: str) -> str:
    if env.get("ok"):
        disposition = (env.get("data") or {}).get("disposition") or {}
        retry = disposition.get("retry", "unknown")
        delivery = disposition.get("delivery", "unknown")
        return f"ok: {what} delivered={delivery} retry={retry}"
    err = env.get("error") or {}
    if err.get("code") == "CANCELLED_BY_USER":
        return CANCEL_BANNER
    disp = err.get("disposition") or {}
    return (
        f"FAILED: {what} code={err.get('code')} {err.get('message', '')[:200]} "
        f"retry={disp.get('retry', 'unknown')}"
    )


def _diff_lines(diff: dict[str, Any]) -> list[str]:
    if diff.get("coarse"):
        lines = [
            f"diff (coarse, layout shifted): +{diff['raw_added']} -{diff['raw_removed']} nodes"
        ]
        for name in diff["added"][:8]:
            lines.append(f'  added: "{name[:60]}"')
        for name in diff["removed"][:8]:
            lines.append(f'  removed: "{name[:60]}"')
        if diff["changed"]:
            lines.append("  state changed: " + ", ".join(f'"{n[:24]}"' for n in diff["changed"]))
        return lines
    lines = [
        f"diff: +{len(diff['added'])} -{len(diff['removed'])} ~{len(diff['changed'])}"
    ]
    if diff["added"]:
        lines.append("  added:")
        lines.extend(_fmt_keys(diff["added"]))
    if diff["removed"]:
        lines.append("  removed:")
        lines.extend(_fmt_keys(diff["removed"]))
    if diff["changed"]:
        lines.append("  state changed:")
        lines.extend(_fmt_keys(diff["changed"]))
    return lines


if __name__ == "__main__":
    server.run("stdio")
