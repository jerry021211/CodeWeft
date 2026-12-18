"""Bounded workspace images for the active model, never inline binary text."""
from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO
from typing import ClassVar

from codeagent.multimodal import MAX_ATTACHMENT_BYTES, user_content
from codeagent.tools.base import ToolDefinition, ToolOutput, parameter_error
from codeagent.tools.read import SnapshotChanged, SnapshotTooLarge, read_workspace_snapshot
from codeagent.tools.workspace import WorkspaceGuard

MAX_PIXELS = 16_000_000
MAX_EDGE = 1280
MAX_PREVIEW_BYTES = 2 * 1024 * 1024
IMAGE_TOOLS = frozenset({'read_image', 'render_preview'})


def _preview(image):
    from PIL import ImageOps

    image.thumbnail((MAX_EDGE, MAX_EDGE))
    oriented = ImageOps.exif_transpose(image)
    alpha = 'A' in oriented.getbands() or 'transparency' in oriented.info
    pixels = oriented.convert('RGBA' if alpha else 'RGB')
    # Keep only the first frame's pixels, excluding metadata and extra payloads.
    pixels.info.clear()
    for edge in (MAX_EDGE, MAX_EDGE // 2):
        pixels.thumbnail((edge, edge))
        buffer = BytesIO()
        pixels.save(buffer, format='PNG')
        if buffer.tell() <= MAX_PREVIEW_BYTES:
            return buffer.getvalue(), pixels.size
    raise ValueError('Image preview exceeds its size limit')


def image_result(image, name: str, summary: str) -> ToolOutput:
    """Attach only the normalized pixels to the next model request."""
    preview, (width, height) = _preview(image)
    result = ToolOutput(summary + f' First frame preview: {width}x{height}.')
    result.image_block = user_content('', [{
        'name': name, 'media_type': 'image/png', 'data': base64.b64encode(preview).decode('ascii'),
    }])[0]
    return result


@dataclass(frozen=True, slots=True)
class ReadImageTool:
    workspace_guard: WorkspaceGuard
    vision_supported: bool | Callable[[], bool] = field(default=False, kw_only=True)
    definition: ClassVar[ToolDefinition] = ToolDefinition(
        name='read_image', effect='read',
        description=('读取工作区的 PNG、JPEG、GIF 或 WebP（最多 10 MiB、1600 万像素）。'
                     '当前模型支持视觉时返回首帧缩略图，否则仅返回文件信息。SVG 源码使用 read_file。'),
        input_schema={'type': 'object', 'properties': {'file_path': {'type': 'string'}},
                      'required': ['file_path']},
    )

    def run(self, file_path: str) -> ToolOutput:
        if not isinstance(file_path, str) or not file_path.strip():
            return parameter_error('file_path must be a non-empty path.', 'read_image:file_path')
        try:
            path, data = read_workspace_snapshot(self.workspace_guard, file_path, max_bytes=MAX_ATTACHMENT_BYTES)
        except SnapshotTooLarge as exc:
            return ToolOutput(f'Error: {exc}', status='error', outcome='image_too_large')
        except SnapshotChanged as exc:
            return ToolOutput(f'Error: {exc}', status='error', outcome='source_changed')
        except (OSError, RuntimeError, ValueError) as exc:
            return ToolOutput(f'Error: {exc}', status='error')

        from PIL import Image

        try:
            with Image.open(BytesIO(data), formats=('PNG', 'JPEG', 'GIF', 'WEBP')) as image:
                if image.width * image.height > MAX_PIXELS:
                    return ToolOutput('Error: image exceeds 16 MP.', status='error', outcome='image_too_large')
                image.load()
                summary = f'{image.format} {image.width}x{image.height}, {len(data)} bytes.'
                supported = self.vision_supported
                if not (supported() if callable(supported) else supported):
                    return ToolOutput(summary + ' 当前模型未确认支持视觉输入，仅返回元数据，未发送图片。')
                return image_result(image, path.name, summary)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            return ToolOutput('Error: invalid or unsupported image. Use PNG, JPEG, GIF or WebP.',
                              status='error', outcome='invalid_image')
