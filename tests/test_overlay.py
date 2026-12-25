"""Tests for multi-monitor overlay rendering, Esc cancellation, and large stdout pipe handling."""

from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import cuview  # noqa: E402
import cuview_overlay  # noqa: E402


class OverlayAndCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        cuview._OVERLAY_ENABLED = False
        cuview._CANCEL_SEEN_TS = 0.0
        cuview._CANCEL_LOCK_UNTIL = 0.0
        cuview._SERVER_START_TS = time.time() - 10.0
        if cuview.OVERLAY_CANCEL.exists():
            cuview.OVERLAY_CANCEL.unlink()

    def tearDown(self) -> None:
        if cuview.OVERLAY_CANCEL.exists():
            cuview.OVERLAY_CANCEL.unlink()

    def test_overlay_rgba_and_bgra_render(self) -> None:
        img = cuview_overlay.build_overlay_rgba(1920, 1080)
        raw = cuview_overlay.rgba_to_premultiplied_bgra(img)
        self.assertEqual(img.size, (1920, 1080))
        self.assertEqual(len(raw), 1920 * 1080 * 4)
        self.assertGreater(img.getpixel((0, 540))[3], 120)
        self.assertEqual(img.getpixel((960, 540))[3], 0)
        self.assertGreater(img.getpixel((960, 18))[3], 120)

    def test_esc_cancel_interrupts_wait_and_blocks_next_tool(self) -> None:
        cuview.OVERLAY_DIR.mkdir(parents=True, exist_ok=True)

        def trigger_esc() -> None:
            time.sleep(0.12)
            cuview.OVERLAY_CANCEL.write_text(
                json.dumps({"cancelled_at": time.time(), "seq": 1}), encoding="utf-8"
            )

        t = threading.Thread(target=trigger_esc, daemon=True)
        t.start()
        t0 = time.perf_counter()
        cancelled = cuview._interruptible_sleep(3.0)
        elapsed = time.perf_counter() - t0
        t.join(timeout=1.0)
        self.assertTrue(cancelled)
        self.assertLess(elapsed, 0.6)

        res = cuview.cuview_press(handle="1")
        self.assertIn("CANCELLED_BY_USER", res[0].text)

        cuview.cuview_overlay(state="reset")
        self.assertIsNone(cuview._check_cancel_banner())

    def test_large_stdout_no_pipe_deadlock(self) -> None:
        py_code = 'import json; print(json.dumps({"ok": True, "data": {"blob": "x" * 300000}}))'
        with patch.object(cuview, "_exe", return_value=sys.executable):
            t0 = time.perf_counter()
            res = cuview.run("-c", py_code)
            elapsed = time.perf_counter() - t0
        self.assertTrue(res.get("ok"))
        self.assertEqual(len(res["data"]["blob"]), 300000)
        self.assertLess(elapsed, 3.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
