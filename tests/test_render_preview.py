"""Preview isolation, lifecycle and model capability boundaries."""
import base64
from io import BytesIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from PIL import Image

from codeagent.runtime.cancellation import CancelledError
from codeagent.tools import RenderPreviewTool, WorkspaceGuard
from codeagent.tools.render_preview import MAX_SOURCE_BYTES


SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="60"/>'
URL = "https://preview.invalid/"


class RenderPreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "workspace"
        self.root.mkdir()
        self.source = self.root / "image.svg"
        self.source.write_bytes(SVG)
        self.guard = WorkspaceGuard(self.root)
        self.tool = RenderPreviewTool(self.guard, vision_supported=True, channel="msedge")
        self.api = MagicMock()
        self.api.Error = type("BrowserError", (Exception,), {})
        self.api.TimeoutError = type("BrowserTimeout", (self.api.Error,), {})
        self.playwright = self.api.sync_playwright.return_value.__enter__.return_value
        self.browser = self.playwright.chromium.launch.return_value
        self.context = self.browser.new_context.return_value
        self.page = self.context.new_page.return_value
        self.image = self.page.locator.return_value
        png = BytesIO()
        Image.new("RGB", (80, 60), "red").save(png, "PNG")
        self.image.screenshot.return_value = self.page.screenshot.return_value = png.getvalue()
        self.enterContext(patch.dict(sys.modules, {"playwright.sync_api": self.api}))

    def assert_closed(self):
        self.context.close.assert_called_once_with()
        self.browser.close.assert_called_once_with()
        self.api.sync_playwright.return_value.__exit__.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_svg_uses_one_isolated_in_memory_document(self):
        result = self.tool.run("image.svg")
        self.assertEqual(result.status, "success")
        self.assertIn("XML valid", result)
        self.assertIn("80x60", result)
        self.assertEqual(self.source.read_bytes(), SVG)
        self.assertEqual(self.playwright.chromium.launch.call_args.kwargs["channel"], "msedge")
        options = self.browser.new_context.call_args.kwargs
        self.assertTrue(options["offline"])
        self.assertFalse(options["java_script_enabled"])
        self.assertFalse(options["accept_downloads"])
        self.assertEqual(options["service_workers"], "block")
        self.assertEqual(self.page.goto.call_args.args, (URL,))
        self.assertEqual(self.page.route.call_args.kwargs["times"], 1)
        route = Mock()
        self.context.route.call_args.args[1](route)
        route.abort.assert_called_once()
        self.page.route.call_args.args[1](route)
        response = route.fulfill.call_args.kwargs
        self.assertIn(b"data:image/svg+xml;base64," + base64.b64encode(SVG), response["body"])
        self.assertIn("default-src 'none'", response["headers"]["Content-Security-Policy"])
        self.assertNotIn(str(result.image_block["source"]["data"]), str(result))
        self.assert_closed()

    def test_html_is_static_and_screenshot_is_viewport_only(self):
        self.source = self.source.rename(self.root / "sample.HTML")
        self.source.write_bytes(b"<h1>Title</h1><script>throw Error()</script>")
        result = self.tool.run("sample.HTML")
        self.assertEqual(result.status, "success")
        self.assertIn("Static HTML", result)
        self.page.screenshot.assert_called_once()
        self.assertFalse(self.page.screenshot.call_args.kwargs.get("full_page"))
        route = Mock()
        self.page.route.call_args.args[1](route)
        policy = route.fulfill.call_args.kwargs["headers"]["Content-Security-Policy"]
        self.assertIn("sandbox", policy)
        self.assertNotIn("allow-scripts", policy)
        self.assert_closed()

    def test_unsupported_model_validates_without_launching(self):
        result = RenderPreviewTool(self.guard, vision_supported=lambda: False).run("image.svg")
        self.assertEqual(result.status, "success")
        self.assertIn("XML valid", result)
        self.assertIsNone(result.image_block)
        self.api.sync_playwright.assert_not_called()

    def test_rejects_invalid_or_oversize_sources_before_launch(self):
        (self.root.parent / "outside.svg").write_bytes(SVG)
        (self.root / "not.html").write_bytes(b"\xff\xfe")
        (self.root / "other.xml").write_bytes(SVG)
        for name in ["", "../outside.svg", "other.xml", "not.html", "missing.svg"]:
            with self.subTest(name=name):
                self.assertEqual(self.tool.run(name).status, "error")
        for raw in [b"<!DOCTYPE svg>" + SVG, b"<svg/>", b"<html/>", SVG[:-1], SVG + b" " * MAX_SOURCE_BYTES]:
            self.source.write_bytes(raw)
            self.assertEqual(self.tool.run("image.svg").status, "error")
        self.api.sync_playwright.assert_not_called()

    def test_browser_errors_and_timeout_close_both_resources(self):
        self.image.screenshot.side_effect = self.api.TimeoutError("sensitive body")
        result = self.tool.run("image.svg")
        self.assertEqual(result.outcome, "preview_timeout")
        self.assertNotIn("sensitive", result)
        self.assertIsNone(result.image_block)
        self.assert_closed()

    def test_failed_navigation_closes_and_does_not_disclose_browser_details(self):
        self.page.goto.side_effect = self.api.Error("sensitive body")
        result = self.tool.run("image.svg")
        self.assertEqual(result.outcome, "preview_failed")
        self.assertNotIn("sensitive", result)
        self.assert_closed()

    def test_cancellation_during_render_propagates_and_closes(self):
        check = Mock(side_effect=[None, None, None, CancelledError()])
        self.tool.bind_runtime(cancellation_check=check, remaining_seconds=lambda: 10)
        with self.assertRaises(CancelledError):
            self.tool.run("image.svg")
        self.assert_closed()

    def test_expired_budget_never_launches_and_unavailable_driver_is_reported(self):
        self.tool.bind_runtime(cancellation_check=lambda: None, remaining_seconds=lambda: 0)
        self.assertEqual(self.tool.run("image.svg").outcome, "preview_timeout")
        self.playwright.chromium.launch.assert_not_called()
        with patch.dict(sys.modules, {"playwright.sync_api": None}):
            self.assertEqual(self.tool.run("image.svg").outcome, "renderer_unavailable")
