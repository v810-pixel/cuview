---
name: cuview
description: >-
  Fast Windows desktop observation and control on top of agent-desktop: compact
  numbered element tables (with zero-image-token tree mode), downscaled JPEG
  annotated screenshots, focus/selection context, auto-physical clicks for twins,
  combined act+observe (`after="table"|"full"`), and a multi-monitor blue-glow
  overlay with physical Esc cancellation.
---

# cuview (v2.2)

`cuview` wraps `agent-desktop` into a fast, low-context Windows Computer Use loop
with a multi-monitor blue-glow indicator overlay (`gemini is using your computer / esc to cancel`).

- Eager tools: `cuview_windows`, `cuview_observe`
- Lazy tools: `cuview_focus`, `cuview_launch`, `cuview_press`, `cuview_type`,
  `cuview_action`, `cuview_scroll`, `cuview_drag`, `cuview_key`,
  `cuview_shot`, `cuview_diff`, `cuview_overlay`

## Fast & low-context loop

```
1. cuview_windows()                         # find target window_id first
2. cuview_focus(window_id=..., observe=True, image=False)
   -> fast raw-tree table (~0.5s, 0 image tokens, skips screenshot & debug HTML)
3. cuview_press(handle="12", after="table", wait_ms=800)
   -> clicks (auto-physical for [twins]!), waits, updates handles & returns fresh table in ONE call
4. cuview_type(handle="7", text="https://...", submit=True, after="table", wait_ms=1500)
   -> sets value, presses Return, waits for load, and returns fresh table in ONE call
5. cuview_overlay(state="off")              # fade out the glow immediately when done
```

## Key rules

- **Always start with `cuview_windows()` or pass `app=...`** rather than observing blindly.
- **Use `image=False` and `after="table"` for UIA-rich apps** (browsers, Explorer, dialogs, forms, settings) — skips screenshot capture and debug HTML completely (~2–3× faster, 0 image tokens).
- **Use `after="table"` (or `after="full"`) + `wait_ms`** whenever an action navigates or opens a new view to avoid double snapshots and cut LLM roundtrips in half.
- **Use `submit=True` on `cuview_type`** for URL bars, search boxes, and forms instead of a separate `cuview_key("return")`.
- **Use `image=True` (default JPEG `max_width=1280`)** for canvases, 3D viewports, or visual checks. Window-relative `(x, y)` coordinates map back to screen pixels automatically across DPI and multi-monitor layouts.
- **Esc cancellation:** If the user presses physical `Esc` while CU is active, the running step is aborted and tools return `CANCELLED_BY_USER` — stop desktop actions immediately and ask the user how to proceed.
