"""Unit & mock integration tests for cuview."""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PIL import Image as PILImage  # noqa: E402
import annotate  # noqa: E402
import cuview  # noqa: E402


def _make_png(w: int = 1920, h: int = 1080, color=(30, 40, 50)) -> bytes:
    img = PILImage.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _seed_state() -> None:
    hit1 = annotate.Hit(
        n=1, ref="@s1:e1", role="button", name="Save",
        x=20, y=30, w=60, h=24, actionable=True,
        raw=(120.0, 230.0, 60.0, 24.0), actions=["Click"],
    )
    hit2 = annotate.Hit(
        n=2, ref="@s1:e2", role="edit", name="Search",
        x=100, y=30, w=80, h=24, actionable=True, states=["focused"],
        raw=(200.0, 230.0, 80.0, 24.0), value="hello", actions=["SetValue", "Click"],
    )
    hit3 = annotate.Hit(
        n=3, ref="@s1:e3", role="button", name="New Tab",
        x=200, y=10, w=30, h=30, actionable=True, ambiguous=True,
        raw=(300.0, 210.0, 30.0, 30.0), actions=["Click"],
    )
    cuview._STATE["windows"]["win-1"] = {
        "snapshot_id": "s1",
        "hits": {1: hit1, 2: hit2, 3: hit3},
        "by_ref": {"@s1:e1": hit1, "@s1:e2": hit2, "@s1:e3": hit3},
        "identity": {"button|Save|120,230,60,24": {"role": "button", "name": "Save", "states": [], "value": None}},
        "window": {"id": "win-1", "title": "Test", "app_name": "TestApp", "bounds": {"x": 100, "y": 200, "width": 200, "height": 120}},
        "mapping": annotate.Mapping(ox=100.0, oy=200.0, sx=1.0, sy=1.0, source="content", coverage=1.0),
        "context": {"focused": {"ref": "@s1:e2", "hit_n": 2, "role": "edit", "name": "Search", "value": "hello", "label": '#2 edit "Search" = "hello"'}},
        "frame_size": (200, 120),
        "ts": 0.0,
    }
    cuview._STATE["last"] = "win-1"


class CuviewTests(unittest.TestCase):
    def setUp(self) -> None:
        cuview._OVERLAY_ENABLED = False
        cuview._STATE["windows"].clear()
        cuview._STATE["last"] = None
        _seed_state()

    def test_compact_table_and_noise_filter(self) -> None:
        tree = {
            "role": "window",
            "name": "Dashboard – Browser",
            "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1080},
            "children": [
                {
                    "role": "pane",
                    "name": "Chrome Legacy Window",
                    "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1080},
                    "children": [
                        {
                            "role": "document",
                            "name": "Blank",
                            "value": "data:text/html,<!doctype html>",
                            "bounds": {"x": 0, "y": 100, "width": 1920, "height": 980},
                            "children": [
                                {
                                    "role": "link",
                                    "name": "Visit",
                                    "ref_id": "@s1:e10",
                                    "states": ["readonly"],
                                    "value": "https://example.com",
                                    "bounds": {"x": 100, "y": 200, "width": 60, "height": 30},
                                    "available_actions": ["Click"],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        hits, skipped, mapping, size = annotate.collect_hits_from_tree(tree, {"id": "w-1", "title": "Dashboard – Browser"})
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].ctx, [])
        self.assertEqual(hits[0].states, [])
        ctx = annotate.extract_context(tree, hits)
        self.assertIsNone(ctx["document_preview"])
        tbl = annotate.table(hits, {"id": "w-1", "title": "Dashboard – Browser"}, "s1", mapping, {"width": size[0], "height": size[1]}, skipped, context=ctx)
        self.assertNotIn("@s1:e10", tbl)
        self.assertNotIn("Chrome Legacy Window", tbl)
        self.assertIn('1 | link "Visit" = "https://example.com"', tbl)

    def test_chrome_vs_content_quota_and_filter(self) -> None:
        hits = []
        for i in range(40):
            hits.append(annotate.Hit(i + 1, f"@s:c{i}", "button", f"TabClose {i}", i * 20, 10, 20, 20, True, ambiguous=(i > 10)))
        for i in range(40):
            hits.append(annotate.Hit(41 + i, f"@s:p{i}", "link", f"Project {i}", i * 20, 300, 80, 24, True))
        selected, _, trunc = annotate.select_hits(hits, max_labels=30)
        self.assertEqual(len(selected), 30)
        self.assertEqual(trunc, 50)
        self.assertGreaterEqual(sum(1 for h in selected if h.y >= 115), 18)

        filtered, _, _ = annotate.select_hits(hits, max_labels=30, query="Project 15")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].name, "Project 15")

    def test_auto_physical_for_twins_and_fallback(self) -> None:
        calls = []

        def fake_run(*args, headed=False, stdin_text=None):
            calls.append((args, headed))
            if args[0] == "click":
                return {"ok": False, "error": {"code": "AMBIGUOUS_TARGET", "message": "not unique"}}
            return {"ok": True, "data": {"disposition": {"delivery": "delivered", "retry": "safe"}}}

        with patch.object(cuview, "run", side_effect=fake_run):
            r1 = cuview.cuview_press(handle="3", after="none")
            r2 = cuview.cuview_press(handle="1", after="none")

        self.assertEqual(calls[0][0][0], "mouse-click")
        self.assertIn("auto-twins", r1[0].text)
        self.assertEqual(calls[1][0][0], "click")
        self.assertEqual(calls[2][0][0], "mouse-click")
        self.assertIn("fallback from AMBIGUOUS_TARGET", r2[0].text)

    def test_type_submit_and_after_table(self) -> None:
        calls = []

        def fake_run(*args, headed=False, stdin_text=None):
            calls.append((args, headed, stdin_text))
            if args[0] == "snapshot":
                return {
                    "ok": True,
                    "data": {
                        "snapshot_id": "s2",
                        "tree": {
                            "role": "window",
                            "name": "Example",
                            "bounds": {"x": 0, "y": 0, "width": 1280, "height": 720},
                            "children": [
                                {"role": "link", "name": "Open App", "ref_id": "@s2:e5", "bounds": {"x": 200, "y": 250, "width": 120, "height": 24}, "available_actions": ["Click"]},
                            ],
                        },
                    },
                }
            return {"ok": True, "data": {"disposition": {"delivery": "delivered", "retry": "safe"}}}

        with patch.object(cuview, "run", side_effect=fake_run):
            res = cuview.cuview_type(handle="2", text="https://example.com", submit=True, after="table")

        self.assertEqual(calls[0][0][:3], ("set-value", "@s1:e2", "--stdin"))
        self.assertEqual(calls[1][0][:2], ("press", "return"))
        self.assertNotIn("--debug", calls[2][0])
        self.assertNotIn("--screenshot", calls[2][0])
        self.assertIn('1 | link "Open App"', res[0].text)
        self.assertEqual(cuview._STATE["windows"]["win-1"]["hits"][1].ref, "@s2:e5")

    def test_downscale_and_jpeg_render(self) -> None:
        raw_png = _make_png(1920, 1080)
        scaled, scale, (nw, nh) = cuview._downscale_png(raw_png, 1280)
        self.assertEqual((nw, nh), (1280, 720))
        self.assertAlmostEqual(scale, 1280 / 1920, places=4)
        jpg = annotate.render(scaled, [], img_format="jpeg", quality=82)
        self.assertTrue(jpg.startswith(b"\xff\xd8\xff"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
