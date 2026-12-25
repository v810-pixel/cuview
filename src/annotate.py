"""Numbered screenshot annotation and compact tree indexing for agent-desktop snapshots.

Two observation modes:
  1. Visual mode (`image=True`): one `agent-desktop snapshot --debug --screenshot`
     call yields the tree + PNG from the same snapshot id. Wide captures are
     optionally downscaled to `max_width` and encoded as JPEG while updating
     Mapping proportionally so window-relative coordinates remain pixel-accurate.
  2. Fast table mode (`image=False` / `after="table"`): raw `agent-desktop snapshot`
     without screenshot or debug HTML — skips GDI/WGC capture, PNG encoding,
     base64 and disk I/O completely.
"""

from __future__ import annotations

import base64
import io
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageDraw, ImageFont

DEBUG_RE = re.compile(
    r'<script id="debug-data" type="application/json">(.*?)</script>', re.S
)

FONT_BOLD = r"C:\Windows\Fonts\segoeuib.ttf"
FONT_REG = r"C:\Windows\Fonts\segoeui.ttf"

C_ACTION = (0, 150, 255, 215)
C_CONTEXT = (150, 150, 150, 90)
C_BADGE_BG = (10, 12, 16, 232)
C_BADGE_EDGE = (255, 255, 255, 230)
C_BADGE_TEXT = (140, 210, 255, 255)
C_CENTER = (255, 255, 255, 170)
C_GRID = (255, 255, 255, 45)

_NOISE_ANCESTORS = {
    "Chrome Legacy Window",
    "Intermediate D3D Window",
    "DesktopWindowXamlSource",
    "Windows.UI.Composition.DesktopWindowContentBridge",
    "DirectUIHWND",
    "DUIViewWndClassName",
}

_INTERACTIVE_ROLES = {
    "button",
    "menubutton",
    "link",
    "tab",
    "menuitem",
    "checkbox",
    "radio",
    "switch",
    "textfield",
    "edit",
    "combobox",
    "option",
    "treeitem",
    "slider",
}

_INPUT_ROLES = {"textfield", "edit", "combobox", "searchbox"}


@dataclass
class Hit:
    n: int
    ref: str
    role: str
    name: str
    x: int
    y: int
    w: int
    h: int
    actionable: bool
    states: list[str] = field(default_factory=list)
    ctx: list[str] = field(default_factory=list)
    ambiguous: bool = False
    raw: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    value: str = ""
    actions: list[str] = field(default_factory=list)

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2


@dataclass
class Mapping:
    ox: float
    oy: float
    sx: float
    sy: float
    source: str
    coverage: float


def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()


def parse_debug_html(path: str) -> tuple[dict[str, Any], dict[str, Any], bytes]:
    with open(path, encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    match = DEBUG_RE.search(raw)
    if not match:
        raise ValueError("debug-data not found in visual debug html")
    data = json.loads(match.group(1))
    frame = data.get("after") or data.get("before")
    if not frame:
        raise ValueError("visual debug html has no captured frame")
    uri = frame.get("image") or ""
    if "," not in uri:
        raise ValueError("visual debug html has no embedded screenshot")
    return data, frame, base64.b64decode(uri.split(",", 1)[1])


def flatten_tree(tree: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """ref_id -> node info with a short chain of named ancestors."""
    out: dict[str, dict[str, Any]] = {}

    def walk(node: dict[str, Any], chain: list[tuple[str, str]]) -> None:
        name = (node.get("name") or "").strip()
        role = node.get("role") or ""
        ref = node.get("ref_id")
        if ref:
            out[ref] = {
                "role": role,
                "name": name,
                "states": list(node.get("states") or []),
                "actions": list(node.get("available_actions") or []),
                "bounds": node.get("bounds") or {},
                "value": node.get("value"),
                "ctx": list(reversed(chain)),
            }
        nxt = chain + [(name, role)] if name else chain
        for child in node.get("children") or []:
            walk(child, nxt)

    walk(tree, [])
    return out


def _bounds(b: dict[str, Any] | None) -> tuple[float, float, float, float] | None:
    if not b:
        return None
    try:
        vals = (
            float(b["x"]),
            float(b["y"]),
            float(b["width"]),
            float(b["height"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in vals):
        return None
    if vals[2] <= 0 or vals[3] <= 0:
        return None
    return vals


def content_rect(tree: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """Largest direct child of the window root: that is the captured area."""
    children = tree.get("children") or []
    best = None
    best_area = 0.0
    for child in children:
        rect = _bounds(child.get("bounds"))
        if not rect:
            continue
        area = rect[2] * rect[3]
        if area > best_area:
            best, best_area = rect, area
    return best


def build_mapping(
    tree: dict[str, Any], frame: dict[str, Any], nodes: list[dict[str, Any]]
) -> Mapping:
    img_w = float(frame.get("width") or 0)
    img_h = float(frame.get("height") or 0)
    win = _bounds((frame.get("window") or {}).get("bounds") or tree.get("bounds"))
    content = content_rect(tree)

    candidates: list[tuple[str, tuple[float, float, float, float]]] = []
    if content:
        candidates.append(("content", content))
    if win:
        candidates.append(("window", win))
    if not candidates:
        raise ValueError("no window bounds to map screenshot against")

    best: Mapping | None = None
    for source, rect in candidates:
        x, y, w, h = rect
        sx, sy = img_w / w, img_h / h
        if not (0.4 <= sx <= 2.5 and 0.4 <= sy <= 2.5):
            continue
        inside = total = 0
        for node in nodes:
            if not node.get("ref_id") or node.get("not_visible"):
                continue
            nr = _bounds(node.get("bounds"))
            if not nr:
                continue
            total += 1
            px, py = (nr[0] - x) * sx, (nr[1] - y) * sy
            pw, ph = nr[2] * sx, nr[3] * sy
            if px + pw > 0 and py + ph > 0 and px < img_w and py < img_h:
                inside += 1
        coverage = inside / total if total else 0.0
        cand = Mapping(x, y, sx, sy, source, round(coverage, 3))
        if best is None or cand.coverage > best.coverage + 1e-9:
            best = cand
        if source == "content" and coverage >= 0.6:
            return cand
    if best is None:
        raise ValueError("cannot map screenshot: scale out of range")
    return best


def _filter_states(role: str, raw_states: list[str]) -> list[str]:
    keep = []
    for s in raw_states:
        if s in ("focused", "checked", "expanded", "selected"):
            keep.append(s)
        elif s == "readonly" and role in _INPUT_ROLES:
            keep.append(s)
    return keep


def _finalize_hits(hits: list[Hit]) -> list[Hit]:
    hits.sort(key=lambda h: (int(h.y // 6), h.x))
    counts: dict[tuple[str, str], int] = {}
    for h in hits:
        if h.name:
            counts[(h.role, h.name)] = counts.get((h.role, h.name), 0) + 1
    for h in hits:
        h.ambiguous = bool(h.name) and counts[(h.role, h.name)] > 1
    for i, h in enumerate(hits, 1):
        h.n = i
    return hits


def collect_hits(
    nodes: list[dict[str, Any]],
    meta: dict[str, dict[str, Any]],
    mapping: Mapping,
    img_w: int,
    img_h: int,
    window_title: str = "",
) -> tuple[list[Hit], list[str]]:
    hits: list[Hit] = []
    skipped_offscreen: list[str] = []
    img_area = float(img_w * img_h) or 1.0
    for node in nodes:
        ref = node.get("ref_id")
        if not ref:
            continue
        if node.get("not_visible"):
            continue
        rect = _bounds(node.get("bounds"))
        if not rect:
            continue
        bx, by, bw, bh = rect
        role = node.get("role") or ""
        name = (node.get("name") or "").strip()
        area_share = (bw * bh) / img_area
        if role in ("window", "document"):
            continue
        if area_share > 0.6:
            continue
        if not name:
            continue
        px = (bx - mapping.ox) * mapping.sx
        py = (by - mapping.oy) * mapping.sy
        pw = bw * mapping.sx
        ph = bh * mapping.sy
        x0, y0 = max(0, int(round(px))), max(0, int(round(py)))
        x1 = min(img_w, int(round(px + pw)))
        y1 = min(img_h, int(round(py + ph)))
        if x1 - x0 < 6 or y1 - y0 < 6:
            if x1 <= x0 or y1 <= y0:
                skipped_offscreen.append(ref)
            continue
        info = meta.get(ref, {})
        actions = info.get("actions") or []
        final_role = role or info.get("role") or ""
        actionable = node.get("kind") == "action" or "Click" in actions or final_role in _INTERACTIVE_ROLES
        hits.append(
            Hit(
                n=0,
                ref=ref,
                role=final_role,
                name=name or (info.get("name") or "").strip(),
                x=x0,
                y=y0,
                w=x1 - x0,
                h=y1 - y0,
                actionable=actionable,
                states=_filter_states(final_role, info.get("states") or []),
                ctx=_clean_ctx(info.get("ctx") or [], name, window_title),
                raw=(bx, by, bw, bh),
                value=(str(info.get("value")) if info.get("value") is not None else "").strip(),
                actions=list(actions),
            )
        )
    return _finalize_hits(hits), skipped_offscreen


def collect_hits_from_tree(
    tree: dict[str, Any],
    window: dict[str, Any] | None = None,
) -> tuple[list[Hit], list[str], Mapping, tuple[int, int]]:
    """Fast hit extraction directly from a raw UIA tree (no screenshot or debug HTML)."""
    win = window or {}
    win_rect = _bounds(win.get("bounds")) or _bounds(tree.get("bounds"))
    c_rect = content_rect(tree)
    # Only trust content_rect as the frame if it covers most of the window (not a lone small widget)
    if c_rect and win_rect and (c_rect[2] * c_rect[3]) >= 0.5 * (win_rect[2] * win_rect[3]):
        rect = c_rect
    else:
        rect = win_rect or c_rect
    if rect:
        ox, oy, rw, rh = rect
        mapping = Mapping(ox, oy, 1.0, 1.0, "tree", 1.0)
        img_w, img_h = max(1, int(round(rw))), max(1, int(round(rh)))
    else:
        ox, oy = 0.0, 0.0
        mapping = Mapping(0.0, 0.0, 1.0, 1.0, "tree", 0.0)
        img_w, img_h = 1920, 1080

    window_title = str(win.get("title") or tree.get("name") or "")
    meta = flatten_tree(tree)
    hits: list[Hit] = []
    skipped: list[str] = []
    area = float(img_w * img_h) or 1.0

    for ref, info in meta.items():
        states = info.get("states") or []
        if "offscreen" in states:
            skipped.append(ref)
            continue
        b = _bounds(info.get("bounds"))
        if not b:
            continue
        bx, by, bw, bh = b
        role = info.get("role") or ""
        name = (info.get("name") or "").strip()
        if role in ("window", "document") or not name:
            continue
        if (bw * bh) / area > 0.6:
            continue
        px, py = bx - ox, by - oy
        x0, y0 = max(0, int(round(px))), max(0, int(round(py)))
        x1 = min(img_w, int(round(px + bw)))
        y1 = min(img_h, int(round(py + bh)))
        if x1 - x0 < 6 or y1 - y0 < 6:
            if x1 <= x0 or y1 <= y0:
                skipped.append(ref)
            continue
        actions = info.get("actions") or []
        actionable = bool(actions) or role in _INTERACTIVE_ROLES
        raw_val = info.get("value")
        hits.append(
            Hit(
                n=0,
                ref=ref,
                role=role,
                name=name,
                x=x0,
                y=y0,
                w=x1 - x0,
                h=y1 - y0,
                actionable=actionable,
                states=_filter_states(role, states),
                ctx=_clean_ctx(info.get("ctx") or [], name, window_title),
                raw=(bx, by, bw, bh),
                value=(str(raw_val) if raw_val is not None else "").strip(),
                actions=list(actions),
            )
        )
    return _finalize_hits(hits), skipped, mapping, (img_w, img_h)


def select_hits(
    hits: list[Hit],
    max_labels: int,
    *,
    query: str | None = None,
) -> tuple[list[Hit], int, int]:
    """Filter and cap hits without letting browser/window chrome crowd out page content.

    Returns (selected_hits, total_before_cap, truncated_count).
    """
    pool = hits
    if query and query.strip():
        q = query.strip().lower()
        pool = [
            h for h in hits
            if q in h.name.lower()
            or q in h.role.lower()
            or q in h.value.lower()
            or any(q in c.lower() for c in h.ctx)
        ]
    total = len(pool)
    if total <= max_labels:
        selected = list(pool)
    else:
        pinned = [h for h in pool if "focused" in h.states or "selected" in h.states]
        pinned_ids = {id(h) for h in pinned}
        rest = [h for h in pool if id(h) not in pinned_ids]
        act = [h for h in rest if h.actionable]
        ctx = [h for h in rest if not h.actionable]

        # Split actionable elements into top chrome bar (y < 115, non-input) vs content area
        chrome = [h for h in act if h.y < 115 and h.role not in _INPUT_ROLES]
        content = [h for h in act if h.y >= 115 or h.role in _INPUT_ROLES]

        budget = max(0, max_labels - len(pinned))
        if content and len(chrome) + len(content) > budget:
            # Give chrome at most ~1/3 of budget (preferring non-twins), leaving ~2/3 for content
            chrome_cap = min(len(chrome), max(12, budget // 3))
            chrome_sorted = sorted(chrome, key=lambda h: (1 if h.ambiguous else 0, h.y, h.x))
            chosen_chrome = chrome_sorted[:chrome_cap]
            content_cap = max(0, budget - len(chosen_chrome))
            chosen_content = content[:content_cap]
            picked = chosen_chrome + chosen_content
            # Fill any leftover budget from remaining chrome then context
            if len(picked) < budget:
                leftover = chrome_sorted[chrome_cap:] + content[content_cap:]
                picked += leftover[: budget - len(picked)]
        else:
            picked = act[:budget]

        if len(picked) < budget:
            picked += ctx[: budget - len(picked)]

        selected = (pinned + picked)[:max_labels]
        selected.sort(key=lambda h: (int(h.y // 6), h.x))

    for i, h in enumerate(selected, 1):
        h.n = i
    return selected, total, max(0, total - len(selected))


def _clean_ctx(
    chain: list[tuple[str, str]] | list[str], own: str, window_title: str = ""
) -> list[str]:
    """Nearest named ancestors, without repeats, noise wrappers, the window itself or the element."""
    out: list[str] = []
    for item in chain:
        if isinstance(item, str):
            name, role = item, ""
        else:
            name, role = (item[0] or "").strip(), item[1] or ""
        if not name or name == own or name in out or name in _NOISE_ANCESTORS:
            continue
        if role in ("window", "document"):
            continue
        if window_title and (window_title.startswith(name) or name.startswith(window_title)):
            continue
        out.append(name)
        if len(out) >= 2:
            break
    return out


def _place_badge(
    draw: ImageDraw.ImageDraw,
    placed: list[tuple[int, int, int, int]],
    rx: int,
    ry: int,
    bw: int,
    bh: int,
    img_w: int,
    img_h: int,
) -> tuple[int, int] | None:
    offsets = [(0, 0), (0, bh + 2), (bw + 2, 0), (0, -bh - 2), (-bw - 2, 0)]
    for dx, dy in offsets:
        x, y = rx + dx, ry + dy
        if x < 0 or y < 0 or x + bw > img_w or y + bh > img_h:
            continue
        box = (x, y, x + bw, y + bh)
        if any(_overlap(box, other) for other in placed):
            continue
        placed.append(box)
        draw.rectangle(box, fill=C_BADGE_BG, outline=C_BADGE_EDGE)
        return x, y
    return None


def _overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def extract_context(tree: dict[str, Any], hits: list[Hit]) -> dict[str, Any]:
    """Extract focused element, selected elements, and short document text preview."""
    by_ref = {h.ref: h for h in hits if h.ref}
    focused_info: dict[str, Any] | None = None
    selected: list[str] = []
    doc_preview: str | None = None

    def walk(node: dict[str, Any]) -> None:
        nonlocal focused_info, doc_preview
        states = set(node.get("states") or [])
        role = node.get("role") or ""
        name = (node.get("name") or "").strip().replace("\n", " ")
        ref = node.get("ref_id") or ""
        raw_val = node.get("value")
        val = str(raw_val).strip().replace("\n", " ") if raw_val is not None else ""

        if "focused" in states and role not in ("window",):
            hit = by_ref.get(ref)
            label_parts = []
            if hit:
                label_parts.append(f"#{hit.n}")
            if role:
                label_parts.append(role)
            if name:
                label_parts.append(f'"{name[:48]}"')
            if val and not val.startswith("data:text/html"):
                label_parts.append(f'= "{val[:48]}"')
            focused_info = {
                "ref": ref,
                "hit_n": hit.n if hit else None,
                "role": role,
                "name": name,
                "value": val,
                "label": " ".join(label_parts) or ref or role,
            }

        if "selected" in states and name and len(selected) < 5:
            hit = by_ref.get(ref)
            prefix = f"#{hit.n} " if hit else ""
            entry = f'{prefix}"{name[:36]}"'
            if entry not in selected:
                selected.append(entry)

        if (
            doc_preview is None
            and role in ("document", "edit", "textbox")
            and len(val) >= 4
            and not val.startswith("data:text/html")
        ):
            doc_preview = val[:160]

        for child in node.get("children") or []:
            walk(child)

    walk(tree)
    if focused_info and doc_preview and focused_info.get("value") and doc_preview.startswith(focused_info["value"][:32]):
        doc_preview = None
    return {
        "focused": focused_info,
        "selected": selected,
        "document_preview": doc_preview,
    }


def scale_hits(hits: list[Hit], scale: float) -> list[Hit]:
    """Scale hit boxes uniformly when downscaling a screenshot."""
    if abs(scale - 1.0) < 1e-6:
        return hits
    out: list[Hit] = []
    for h in hits:
        out.append(
            Hit(
                n=h.n,
                ref=h.ref,
                role=h.role,
                name=h.name,
                x=int(round(h.x * scale)),
                y=int(round(h.y * scale)),
                w=max(1, int(round(h.w * scale))),
                h=max(1, int(round(h.h * scale))),
                actionable=h.actionable,
                states=list(h.states),
                ctx=list(h.ctx),
                ambiguous=h.ambiguous,
                raw=h.raw,
                value=h.value,
                actions=list(h.actions),
            )
        )
    return out


def crop_hits(
    hits: list[Hit], x0: int, y0: int, x1: int, y1: int, zoom: int = 1
) -> list[Hit]:
    """Re-project hits into a cropped & zoomed sub-image, keeping original numbers."""
    out: list[Hit] = []
    cw, ch = x1 - x0, y1 - y0
    if cw <= 0 or ch <= 0:
        return out
    z = max(1, zoom)
    for h in hits:
        ix0 = max(x0, h.x)
        iy0 = max(y0, h.y)
        ix1 = min(x1, h.x + h.w)
        iy1 = min(y1, h.y + h.h)
        if ix1 - ix0 < 4 or iy1 - iy0 < 4:
            continue
        out.append(
            Hit(
                n=h.n,
                ref=h.ref,
                role=h.role,
                name=h.name,
                x=(ix0 - x0) * z,
                y=(iy0 - y0) * z,
                w=(ix1 - ix0) * z,
                h=(iy1 - iy0) * z,
                actionable=h.actionable,
                states=list(h.states),
                ctx=list(h.ctx),
                ambiguous=h.ambiguous,
                raw=h.raw,
                value=h.value,
                actions=list(h.actions),
            )
        )
    return out


def render(
    png: bytes,
    hits: list[Hit],
    *,
    grid: bool = False,
    legend: bool = False,
    dim_off: bool = False,
    img_format: str = "jpeg",
    quality: int = 82,
) -> bytes:
    img = Image.open(io.BytesIO(png)).convert("RGBA")
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = img.size

    if grid:
        for gx in range(0, w, 100):
            draw.line([(gx, 0), (gx, h)], fill=C_GRID)
        for gy in range(0, h, 100):
            draw.line([(0, gy), (w, gy)], fill=C_GRID)

    if not dim_off:
        font_size = max(11, min(16, int(min(w, h) / 60)))
        font = _font(FONT_BOLD, font_size)
        placed: list[tuple[int, int, int, int]] = []

        # big containers first, so small targets and their badges stay on top
        for hit in sorted(hits, key=lambda h: -(h.w * h.h)):
            color = C_ACTION if hit.actionable else C_CONTEXT
            draw.rectangle(
                [hit.x, hit.y, hit.x + hit.w - 1, hit.y + hit.h - 1],
                outline=color,
                width=2 if hit.actionable and hit.w * hit.h < w * h * 0.2 else 1,
            )
        for hit in sorted(hits, key=lambda h: h.w * h.h):
            label = str(hit.n)
            tb = draw.textbbox((0, 0), label, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            bw, bh = tw + 8, th + 5
            if _place_badge(draw, placed, hit.x, hit.y, bw, bh, w, h):
                bx, by = placed[-1][0], placed[-1][1]
                draw.text((bx + 4 - tb[0], by + 2 - tb[1]), label, font=font, fill=C_BADGE_TEXT)
            if hit.w <= 44 and hit.h <= 44:
                cx, cy = hit.center
                draw.line([(cx - 4, cy), (cx + 4, cy)], fill=C_CENTER)
                draw.line([(cx, cy - 4), (cx, cy + 4)], fill=C_CENTER)

    out = Image.alpha_composite(img, overlay)

    if legend and hits:
        lw = 380
        rows = hits[:70]
        lh = max(320, 26 * len(rows) + 56)
        panel = Image.new("RGBA", (lw, max(lh, out.size[1])), (10, 12, 16, 255))
        pdraw = ImageDraw.Draw(panel)
        lfont = _font(FONT_REG, 15)
        bfont = _font(FONT_BOLD, 15)
        pdraw.text((12, 12), f"elements: {len(hits)}", font=bfont, fill=(230, 236, 245, 255))
        y = 40
        for hit in rows:
            mark = "*" if hit.actionable else "-"
            text = f"{hit.n:>2} {mark} {hit.role} {hit.name}"
            pdraw.text((12, y), text[:44], font=lfont,
                       fill=(160, 215, 255, 255) if hit.actionable else (170, 176, 188, 255))
            y += 26
        merged = Image.new("RGBA", (out.size[0] + lw, max(out.size[1], panel.size[1])), (10, 12, 16, 255))
        merged.paste(out, (0, 0))
        merged.paste(panel, (out.size[0], 0))
        out = merged

    buf = io.BytesIO()
    rgb = out.convert("RGB")
    if img_format.lower() in ("jpg", "jpeg"):
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    else:
        rgb.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def table(
    hits: list[Hit],
    window: dict[str, Any],
    snapshot_id: str,
    mapping: Mapping,
    frame: dict[str, Any],
    skipped: list[str],
    context: dict[str, Any] | None = None,
    *,
    verbose: bool = False,
    show_coords: bool = False,
) -> str:
    win = window or {}
    head = (
        f'OBSERVE {win.get("id", "?")} "{win.get("title", "")}" '
        f'{frame.get("width")}x{frame.get("height")} snap={snapshot_id} '
        f'cov={mapping.coverage:.2f} labels={len(hits)}'
    )
    if verbose:
        head += f" map={mapping.sx:.3f}/{mapping.sy:.3f} origin={mapping.source}"
    lines = [head]
    if context:
        foc = context.get("focused")
        if foc and foc.get("label"):
            lines.append(f'focus: {foc["label"]}')
        sel = context.get("selected") or []
        if sel:
            lines.append("selected: " + ", ".join(sel))
        doc = context.get("document_preview")
        if doc:
            lines.append(f'doc: "{doc}"')
    for hit in hits:
        flags = []
        if hit.ambiguous:
            flags.append("twins")
        flags.extend(hit.states)
        suffix = (" [" + ",".join(flags) + "]") if flags else ""
        ctx = ""
        if hit.ctx:
            ctx = " in " + " > ".join(f'"{c[:24]}"' for c in hit.ctx if c)
        name = hit.name.replace("\n", " ").strip()[:60]
        value = f' = "{hit.value[:32]}"' if hit.value and hit.value != name else ""
        if verbose:
            lines.append(
                f'{hit.n:>3} | {hit.role:<10} "{name}"{value} | {hit.ref} | '
                f"{hit.w}x{hit.h}@{hit.x},{hit.y}{suffix}{ctx}"
            )
        elif show_coords:
            lines.append(
                f'{hit.n:>2} | {hit.role} "{name}"{value} @{hit.x},{hit.y} {hit.w}x{hit.h}{suffix}{ctx}'
            )
        else:
            lines.append(
                f'{hit.n:>2} | {hit.role} "{name}"{value}{suffix}{ctx}'
            )
    if skipped:
        lines.append(f"offscreen: {len(skipped)}")
    return "\n".join(lines)
