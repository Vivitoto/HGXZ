"""封面回填必须能识别「文件在但内容是坏的」。

早先版本写封面时，图床返回 200 但 body 是空或 HTML 错误页，write_cover 照样
落盘，于是文件存在、WebUI 却显示不出图。只按 p.is_file() 统计会把这类漏掉，
永远补不上。判据必须走 valid_cover（大小 + 图片魔数）。
"""
import tempfile
import unittest
from pathlib import Path

from HGXZ.cover import valid_cover

# image_kind 同时校验开头魔数和结尾标记：JPEG 收在 FFD9，PNG 收在 IEND。
# 只有头部没有尾部的截断文件会被判为损坏，这正是我们要的行为。
JPEG_HEAD = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
PNG_HEAD = b'\x89PNG\r\n\x1a\n'
JPEG_BYTES = JPEG_HEAD + b'\x00' * 5000 + b'\xff\xd9'
PNG_BYTES = PNG_HEAD + b'\x00' * 5000 + b'IEND\xaeB`\x82'


class ValidCoverTests(unittest.TestCase):
    def _file(self, data: bytes) -> Path:
        path = Path(tempfile.mkdtemp()) / 'poster.jpg'
        path.write_bytes(data)
        return path

    def test_real_jpeg_is_valid(self):
        self.assertTrue(valid_cover(self._file(JPEG_BYTES)))

    def test_real_png_is_valid(self):
        self.assertTrue(valid_cover(self._file(PNG_BYTES)))

    def test_empty_file_is_invalid(self):
        # 图床 200 + 空 body 的典型产物
        self.assertFalse(valid_cover(self._file(b'')))

    def test_tiny_file_is_invalid(self):
        self.assertFalse(valid_cover(self._file(JPEG_HEAD)))

    def test_html_error_page_is_invalid(self):
        # 图床返回 Cloudflare / 404 页面，体积够大但不是图片
        html = b'<html><body>' + b'error page content ' * 500 + b'</body></html>'
        self.assertFalse(valid_cover(self._file(html)))

    def test_missing_file_is_invalid(self):
        self.assertFalse(valid_cover(Path('/nonexistent/poster.jpg')))


class BackfillBookkeepingTests(unittest.TestCase):
    """复现 backfill 的「哪些要补」判定，确保损坏文件不会漏。"""

    def test_broken_file_is_counted_as_missing(self):
        tmp = Path(tempfile.mkdtemp())
        cover_dir = tmp / 'covers'
        cover_dir.mkdir()
        # 1001 正常，1002 是空文件（曾经 200+空 body 的产物）
        (cover_dir / '1001.jpg').write_bytes(JPEG_BYTES)
        (cover_dir / '1002.jpg').write_bytes(b'')

        have, broken = set(), []
        for path in cover_dir.glob('*.jpg'):
            try:
                album_id = int(path.stem)
            except ValueError:
                continue
            if valid_cover(path):
                have.add(album_id)
            else:
                broken.append(album_id)

        self.assertEqual(have, {1001})
        self.assertEqual(broken, [1002], '空封面必须被识别为损坏')

        wanted = [1001, 1002, 1003]  # 1003 完全没有文件
        missing = [aid for aid in wanted if aid not in have]
        missing.extend(a for a in broken if a in wanted and a not in set(missing))
        self.assertEqual(missing, [1002, 1003])


if __name__ == '__main__':
    unittest.main()
