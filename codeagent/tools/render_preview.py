"""Render bounded workspace snapshots without opening a file URL or a user browser."""

from __future__ import annotations

import base64
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from io import BytesIO
import time
from xml.parsers import expat

from codeagent.tools.base import ToolDefinition, ToolOutput, parameter_error
from codeagent.tools.read import read_workspace_snapshot
from codeagent.tools.read_image import MAX_EDGE, image_result
from codeagent.tools.workspace import WorkspaceGuard


MAX_SOURCE_BYTES = 1024 * 1024
_PREVIEW_URL = "https://preview.invalid/"
_POLICY = ("sandbox; default-src 'none'; base-uri 'none'; form-action 'none'; "
           "style-src 'unsafe-inline'; img-src data:")


def validate_svg(data: bytes) -> None:
    # Check structure without building a tree, resolving entities or claiming
    # to have performed a visual inspection.
    parser = expat.ParserCreate(encoding="UTF-8", namespace_separator=" ")

    def root(name, attrs):
        if name != "http://www.w3.org/2000/svg svg":
            raise ValueError('Standalone SVG requires <svg xmlns="http://www.w3.org/2000/svg"> as its root.')
        parser.StartElementHandler = None

    def reject_doctype(*args):
        raise ValueError("SVG documents with a DOCTYPE are not supported.")

    parser.StartElementHandler = root
    parser.StartDoctypeDeclHandler = reject_doctype
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        raise ValueError(f"Invalid SVG XML at line {exc.lineno}, column {exc.offset}.") from exc


def _render(data: bytes, svg: bool, channel: str, check, remaining) -> bytes:
    from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout, sync_playwright

    deadline = time.monotonic() + min(15.0, remaining())

    def timeout():
        check()
        ms = int((deadline - time.monotonic()) * 1000)
        if ms <= 0:
            raise TimeoutError
        return ms

    if svg:
        data = (b'<!doctype html><style>body{margin:0}img{display:block;max-width:100vw;max-height:100vh}</style>'
                b'<img src="data:image/svg+xml;base64,' + base64.b64encode(data) + b'">')

    def serve(route):
        route.fulfill(body=data, content_type="text/html; charset=utf-8",
                      headers={"Content-Security-Policy": _POLICY, "X-DNS-Prefetch-Control": "off"})

    # The driver owns a disposable profile. Close it on success, failure and
    # cancellation. The source and screenshot never need a path on disk.
    try:
        with sync_playwright() as pw, closing(pw.chromium.launch(
            channel=None if channel == "chromium" else channel,
            headless=True, chromium_sandbox=True, timeout=timeout(),
            args=["--host-resolver-rules=MAP * ~NOTFOUND"],
        )) as browser:
            with closing(browser.new_context(
                java_script_enabled=False, offline=True, accept_downloads=False, service_workers="block",
                viewport={"width": MAX_EDGE, "height": MAX_EDGE if svg else 800},
            )) as context:
                context.route("**/*", lambda route: route.abort())
                page = context.new_page()
                page.route(_PREVIEW_URL, serve, times=1)
                page.goto(_PREVIEW_URL, timeout=timeout())
                if svg:
                    image = page.locator("img")
                    if not image.evaluate("img => img.complete && img.naturalWidth > 0", timeout=timeout()):
                        raise ValueError("Browser could not decode the SVG.")
                    return image.screenshot(timeout=timeout(), animations="disabled")
                return page.screenshot(timeout=timeout(), animations="disabled")
    except PlaywrightTimeout as exc:
        raise TimeoutError from exc
    except Error as exc:
        raise ValueError(f"Static preview failed. Check the configured {channel} browser and Playwright.") from exc


@dataclass(slots=True)
class RenderPreviewTool:
    workspace_guard: WorkspaceGuard
    vision_supported: bool | Callable[[], bool] = field(default=False, kw_only=True)
    channel: str = field(default="chrome", kw_only=True)
    _check: Callable[[], None] = field(default=lambda: None, init=False)
    _remaining: Callable[[], float] = field(default=lambda: 15.0, init=False)

    definition = ToolDefinition(
        name="render_preview", effect="read",
        description=(
            "直接渲染并检查工作区的 SVG 或静态 HTML（UTF-8，最多 1 MiB）。"
            "校验 SVG 结构，离线浏览器禁用脚本和外部资源，截图直接返回当前视觉模型。"
            "无需运行命令、创建临时文件或另调 read_image。纯文本模型仅返回文件信息。"
        ),
        input_schema={"type": "object", "properties": {"file_path": {"type": "string"}},
                      "required": ["file_path"], "additionalProperties": False},
    )

    def bind_runtime(self, *, cancellation_check, remaining_seconds):
        self._check, self._remaining = cancellation_check, remaining_seconds

    def run(self, file_path: str) -> ToolOutput:
        if not isinstance(file_path, str) or not file_path.strip():
            return parameter_error("Provide a file_path.", "render_preview:file_path")
        self._check()
        try:
            path, data = read_workspace_snapshot(self.workspace_guard, file_path, max_bytes=MAX_SOURCE_BYTES)
            svg = path.suffix.lower() == ".svg"
            if not svg and path.suffix.lower() not in {".html", ".htm"}:
                return parameter_error("Expected SVG or HTML.", "render_preview:format")
            data.decode("utf-8")
            if svg:
                validate_svg(data)
        except (OSError, RuntimeError, ValueError) as exc:
            return ToolOutput(f"Error: {exc}", status="error", outcome="invalid_source")

        summary = ("SVG (XML valid)" if svg else "Static HTML") + f", {len(data)} bytes."
        supported = self.vision_supported
        if not (supported() if callable(supported) else supported):
            return ToolOutput(summary + " 当前模型未确认支持视觉输入，未渲染或发送图片。")

        from PIL import Image

        try:
            png = _render(data, svg, self.channel, self._check, self._remaining)
            self._check()
            with Image.open(BytesIO(png), formats=("PNG",)) as image:
                return image_result(image, path.name + ".png", summary)
        except ImportError:
            return ToolOutput("Error: Install the browser extra for Playwright.", status="error",
                              outcome="renderer_unavailable")
        except TimeoutError:
            return ToolOutput("Error: Static preview timed out.", status="error", outcome="preview_timeout")
        except (OSError, ValueError) as exc:
            return ToolOutput(f"Error: {exc}", status="error", outcome="preview_failed")
