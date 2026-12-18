"""Local image ingestion and binary isolation at the text reader boundary."""
import base64
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image, PngImagePlugin, features

from codeagent.tools import ReadFileTool, WorkspaceGuard
from codeagent.tools.read_image import MAX_ATTACHMENT_BYTES, MAX_EDGE, MAX_PREVIEW_BYTES, ReadImageTool


class LocalImageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'workspace'
        self.root.mkdir()
        self.guard = WorkspaceGuard(self.root)
        self.reader = ReadFileTool(workspace_guard=self.guard)
        self.viewer = ReadImageTool(self.guard, vision_supported=True)

    def preview(self, output):
        self.assertEqual(output.status, 'success', str(output))
        self.assertLess(len(output), 200)
        self.assertEqual(output.image_block['type'], 'image')
        source = output.image_block['source']
        self.assertEqual(source['media_type'], 'image/png')
        self.assertEqual(source['type'], 'base64')
        self.assertNotIn(source['data'], str(output))
        decoded = base64.b64decode(source['data'], validate=True)
        self.assertLessEqual(len(decoded), MAX_PREVIEW_BYTES)
        with Image.open(BytesIO(decoded)) as preview:
            return preview.copy()

    def test_binary_rejection_is_content_based_and_never_includes_the_body(self):
        path = self.root / 'renamed.txt'
        for raw in (b'%PDF-1.7', b'PK\x03\x04', b'abc\0', b'\xff\xfe', b'a' * 10000 + b'\0'):
            with self.subTest(prefix=raw[:8]):
                path.write_bytes(raw + b'HIDDEN_BODY')
                output = self.reader.run(path.name, force_full=True)
                self.assertEqual(output.status, 'error')
                self.assertEqual(output.outcome, 'binary_file')
                self.assertIsNone(output.file_read_snapshot)
                self.assertNotIn('HIDDEN_BODY', output)
                self.assertNotIn('\ufffd', output)

    def test_batch_keeps_svg_text_and_rejects_png_even_at_an_offset(self):
        svg = '<svg><text>' + '绘图' * 5000 + '</text></svg>'
        (self.root / 'shape.svg').write_text(svg, encoding='utf8')
        Image.new('RGB', (10, 10)).save(self.root / 'preview.png')
        batch = self.reader.run(file_paths=['shape.svg', 'preview.png'])
        self.assertEqual(batch.outcome, 'partial_success')
        self.assertEqual(batch.read_batch[0][1].read_page['raw'], svg)
        self.assertIn('read_image', batch.read_batch[1][1])
        self.assertEqual(self.reader.run('preview.png', offset=2).outcome, 'binary_file')
        self.assertEqual(self.viewer.run('shape.svg').outcome, 'invalid_image')

    def test_allowed_formats_are_identified_by_bytes_and_previewed_as_pixels(self):
        path = self.root / 'photo.data'
        formats = ['PNG', 'GIF', 'JPEG']
        if features.check('webp'):
            formats.append('WEBP')
        for fmt in formats:
            with self.subTest(fmt=fmt):
                Image.new('RGB', (60, 30), 'blue').save(path, format=fmt)
                self.assertIn('read_image', self.reader.run(path.name))
                output = self.viewer.run(path.name)
                self.assertIn(fmt, output)
                self.assertEqual(self.preview(output).size, (60, 30))

    def test_preview_strips_metadata_resizes_and_preserves_transparency(self):
        path = self.root / 'preview.png'
        info = PngImagePlugin.PngInfo()
        info.add_text('description', 'PRIVATE_METADATA')
        Image.new('RGBA', (MAX_EDGE * 2, 100), (0, 0, 255, 100)).save(path, pnginfo=info)
        original = path.read_bytes()
        output = self.viewer.run(path.name)
        preview = self.preview(output)
        self.assertEqual(preview.size, (MAX_EDGE, 50))
        self.assertEqual(preview.getpixel((10, 10))[3], 100)
        self.assertNotIn('description', preview.info)
        self.assertEqual(path.read_bytes(), original)

    def test_jpeg_orientation_applies_to_preview_but_exif_is_not_forwarded(self):
        path = self.root / 'rotated.jpg'
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = 'PRIVATE_METADATA'
        Image.new('RGB', (28, 14)).save(path, exif=exif)
        preview = self.preview(self.viewer.run(path.name))
        self.assertEqual(preview.size, (14, 28))
        self.assertFalse(preview.getexif())

    def test_first_frame_only_and_smaller_fallback_for_large_encoded_preview(self):
        path = self.root / 'animated.gif'
        red = Image.new('RGB', (MAX_EDGE, MAX_EDGE), 'red')
        blue = Image.new('RGB', red.size, 'blue')
        red.save(path, save_all=True, append_images=[blue])
        with patch('codeagent.tools.read_image.MAX_PREVIEW_BYTES', 4000):
            preview = self.preview(self.viewer.run(path.name))
        self.assertEqual(preview.size, (MAX_EDGE // 2, MAX_EDGE // 2))
        self.assertEqual(preview.getpixel((1, 1)), (255, 0, 0))

    def test_capability_is_checked_on_demand_and_falls_back_to_metadata(self):
        Image.new('RGB', (42, 21)).save(self.root / 'a.png')
        supports = Mock(side_effect=[False, True])
        reader = ReadImageTool(self.guard, vision_supported=supports)
        supports.assert_not_called()
        for instance in (ReadImageTool(self.guard), reader):
            result = instance.run('a.png')
            self.assertEqual(result.status, 'success')
            self.assertIn('42x21', result)
            self.assertIn('元数据', result)
            self.assertIsNone(getattr(result, 'image_block', None))
        self.assertEqual(self.preview(reader.run('a.png')).size, (42, 21))

    def test_hard_link_to_external_image_is_rejected(self):
        outside = self.root.parent / 'private.png'
        Image.new('RGB', (5, 5)).save(outside)
        target = self.root / 'link.png'
        try:
            target.hardlink_to(outside)
        except OSError:
            self.skipTest('Hard links unavailable')
        with patch('PIL.Image.open', side_effect=AssertionError('must reject before decoding')):
            self.assertEqual(self.viewer.run(target.name).status, 'error')

    def test_invalid_paths_corrupt_images_and_resource_limits(self):
        outside = self.root.parent / 'outside.png'
        Image.new('RGB', (4, 4)).save(outside)
        for name in ('', 123, '.', 'missing.png', '../outside.png', str(outside)):
            with self.subTest(name=name):
                self.assertEqual(self.viewer.run(name).status, 'error')
        target = self.root / 'sample.png'
        target.write_bytes(b'\x89PNG\r\n\x1a\nnot an image')
        self.assertEqual(self.viewer.run(target.name).outcome, 'invalid_image')
        with target.open('wb') as stream:
            stream.truncate(MAX_ATTACHMENT_BYTES + 1)
        with patch('PIL.Image.open', side_effect=AssertionError('must reject before decoding')):
            self.assertEqual(self.viewer.run(target.name).outcome, 'image_too_large')
        target.write_bytes(outside.read_bytes())
        with patch('codeagent.tools.read_image.MAX_PIXELS', 15):
            self.assertEqual(self.viewer.run(target.name).outcome, 'image_too_large')
