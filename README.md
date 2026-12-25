# cuview — Fast, Low-Context Windows Computer Use for Google Antigravity

`cuview` is an MCP server and Antigravity plugin for **Windows Desktop Computer Use** built on top of [`agent-desktop`](https://github.com/vercel-labs/agent-browser) (Windows UI Automation + SendInput).

It combines the ergonomics of built-in desktop Computer Use with aggressive roundtrip and token optimization, plus a native multi-monitor Win32 status overlay with real physical `Esc` cancellation.

<p align="center">
  <img src="assets/overlay_dark.png" alt="cuview overlay on dark theme" width="48%" />
  <img src="assets/overlay_light.png" alt="cuview overlay on light theme" width="48%" />
</p>

## Why cuview?

Standard desktop automation loops burn tokens and latency on repeated full-HD screenshots, verbose accessibility dumps, and separate `act -> diff -> observe` roundtrips. `cuview` solves this at the MCP layer:

- **Zero-image-token fast tree mode (`image=False` / `after="table"`):** Skips GDI/WGC screen capture, PNG encoding, base64, and debug HTML completely — parses the raw UIA tree directly in ~0.5–1.0s with 0 image tokens.
- **Combined `act + observe` (`after="table" | "full" | "diff" | "none"` + `wait_ms`):** Click, wait for page/UI settle, update handle refs, and return the new state in a **single** MCP call and a **single** snapshot.
- **Smart chrome vs. content quota:** In browsers and dense desktop apps, top window chrome (tabs, close buttons, toolbar icons) is capped to ~1/3 of `max_labels` so page/document controls aren't truncated.
- **Compact table format + context header:** Surfaces `focus:`, `selected:`, and `doc:` at the top, strips redundant per-row `@snap:eN` prefixes, bounds, and noise wrappers (`Chrome Legacy Window`), cutting table size by ~55%.
- **Downscaled JPEG visual mode (`image=True`, `max_width=1280`):** Draws numbered badges from the exact same atomic snapshot id as the table, with automatic DPI & multi-monitor translation from window-relative `(x, y)` to absolute screen coordinates.
- **Auto-physical fallback for `[twins]`:** On Windows, identical UIA controls (e.g., multiple "New Tab" or "Close" buttons) fail semantic clicks with `AMBIGUOUS_TARGET`. `cuview_press` detects `[twins]` automatically and clicks their exact centre physically in one shot.
- **Layout-independent typing (`cuview_type`):** Uses `--stdin` (safe for Unicode/Cyrillic, newlines, leading dashes), tries fast headless `set-value` first, falls back to headed `type`, handles app-reformatted values (`post_action_verification`) without double-typing, and supports `submit=True` (`Return` in the same call).
- **Native multi-monitor blue-glow overlay + real `Esc` abort (`cuview_overlay.py`):**
  - Per-Monitor DPI Aware v2 layered Win32 windows (`UpdateLayeredWindow` with premultiplied per-pixel alpha) across all connected displays.
  - Click-through, non-activating, and invisible to screen capture (`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`), so the user sees the glow while `agent-desktop` captures clean windows.
  - Low-level keyboard hook (`WH_KEYBOARD_LL`) that intercepts **physical** `Esc` presses (ignoring injected `SendInput` `Esc` from `cuview_key("escape")`), terminates the running subprocess / `wait_ms` within ~50ms, and returns `CANCELLED_BY_USER` to halt the agent immediately.
- **Sandbox-aware app launching (`cuview_launch`):** Spawns GUI apps from the MCP server's interactive desktop session (with `schtasks /it` fallback) instead of dying with `0xC0000142` inside a sandboxed terminal window station.

## Real-world benchmark (Antigravity + Gemini Helium Low)

Task: *"Open Vercel in Thorium and navigate to my deployed site."*

| Metric | Naive visual CU loop (`v2.0`) | Optimized `cuview` (`v2.2`) | Improvement |
|---|---:|---:|---|
| End-to-end wall time | 56 s | **25–27 s** *(incl. 5 s network `wait_ms`)* | **~2.2× faster** |
| LLM roundtrips | 15 | **6–7** | **~2.3× fewer** |
| Context growth | +24,129 tokens | **+7,426 – 7,821 tokens** | **~3.2× less context** |
| Screenshots sent | 6 PNGs (~836 KB) | **0** *(pure UIA table mode)* | **-100% image tokens** |

## Tools (13)

| Group | Tools |
|---|---|
| **Discovery & lifecycle** | `cuview_windows` *(eager)*, `cuview_focus`, `cuview_launch`, `cuview_overlay` |
| **Observation** | `cuview_observe` *(eager)*, `cuview_shot` *(lossless zoomed PNG)*, `cuview_diff` |
| **Actions** *(all support `after` + `wait_ms`)* | `cuview_press`, `cuview_type`, `cuview_action`, `cuview_scroll`, `cuview_drag`, `cuview_key` |

## Installation (Windows 10/11 + Antigravity)

### Prerequisites
- Windows 10 (2004+) or Windows 11
- Python 3.11+ (`pip install -r requirements.txt`)
- `agent-desktop.exe` available on `PATH`, at `%USERPROFILE%\.local\bin\agent-desktop\agent-desktop.exe`, or via `AGENT_DESKTOP_EXE` env var.

### Setup as an Antigravity Plugin
1. Clone this repository into your Antigravity plugins directory (e.g. `%USERPROFILE%\.gemini\config\plugins\cuview\`).
2. Install Python dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
3. Enable the plugin in `%USERPROFILE%\.gemini\config\config.json`:
   ```json
   "plugins": {
     "cuview": { "enabled": true }
   }
   ```
4. Restart Antigravity (or reload the `cuview` MCP server).

Set `CUVIEW_NO_OVERLAY=1` in `mcp_config.json` `env` if you want to disable the visual glow overlay.

## Running Tests

```powershell
python tests/test_cuview.py
python tests/test_overlay.py
```

## License

MIT — see [LICENSE](LICENSE).
