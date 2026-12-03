from pathlib import Path
import tempfile
import unittest
from xml.etree.ElementTree import parse

from HGXZ.core import (
    Album,
    Episode,
    cover_paths,
    parse_detail_html,
    webp_cover_url,
    write_episode_nfo,
    write_tvshow_nfo,
)
from HGXZ.cover import _strip_no_padding_fill, image_kind
from HGXZ.site import HuangguoClient


FIXTURE = Path(__file__).parent / 'fixtures' / 'detail_17123.html'


class DetailFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = FIXTURE.read_text(encoding='utf-8')
        cls.album = parse_detail_html(17123, 'AI成人短剧', cls.source)

    def test_detail_metadata_uses_complete_sources(self):
        self.assertGreater(len(self.album.plot), 200)
        self.assertFalse(self.album.plot.endswith('…'))
        self.assertTrue({'脑洞', '乱伦', '熟女'}.issubset(self.album.tags))
        self.assertNotIn('AI成人短剧', self.album.tags)
        self.assertEqual(self.album.premiered, '2026-12-01')
        self.assertEqual(self.album.language, 'zh-Hans')
        self.assertEqual(self.album.content_rating, '18+')
        self.assertEqual(self.album.year, 2026)

    def test_cover_paths_prioritize_history_and_deduplicate(self):
        paths = cover_paths(self.source)
        self.assertEqual(paths[0], '/upload_01/upload/20261201/2026120121120770985.jpeg')
        self.assertEqual(len(paths), len(set(paths)))

    def test_webp_cover_url(self):
        self.assertEqual(
            webp_cover_url('/upload_01/upload/20261201/2026120121120770985.jpeg'),
            'https://image.qnlycc.cn/upload_01/upload/20261201/2026120121120770985.jpeg.webp',
        )
        self.assertEqual(webp_cover_url(''), '')
        self.assertEqual(webp_cover_url('https://example.com/not-a-cover.gif'), '')
        self.assertEqual(
            webp_cover_url('/upload/a.webp'),
            'https://image.qnlycc.cn/upload/a.webp',
        )

    def test_client_builds_url_without_probing(self):
        """取址只拼 URL，不下发请求。

        可用性判定统一交给 ImageHostPool，在任务开头做一次；这里再探测一次
        等于把每张封面都下载两遍。
        """
        client = HuangguoClient('https://example.test', request_interval=0)
        client.get_text = lambda path: self.source

        def get_bytes(url):
            raise AssertionError(f'cover_url 不应发起下载请求: {url}')

        client.get_bytes = get_bytes
        self.assertEqual(
            client.cover_url(17123, 'https://image.qnlycc.cn'),
            'https://image.qnlycc.cn/upload_01/upload/20261201/2026120121120770985.jpeg.webp',
        )
        self.assertEqual(
            client.cover_url(17123, 'https://new2.qnlycc.cn/'),
            'https://new2.qnlycc.cn/upload_01/upload/20261201/2026120121120770985.jpeg.webp',
        )

    def test_nfo_includes_new_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            tvshow = Path(directory) / 'tvshow.nfo'
            episode = Path(directory) / 'episode.nfo'
            write_tvshow_nfo(tvshow, self.album)
            write_episode_nfo(episode, self.album, Episode(17123, 1, '第1集', ''))
            tvshow_root = parse(tvshow).getroot()
            episode_root = parse(episode).getroot()
            self.assertEqual(tvshow_root.findtext('premiered'), '2026-12-01')
            self.assertEqual(tvshow_root.findtext('language'), 'zh-Hans')
            self.assertEqual(tvshow_root.findtext('mpaa'), '18+')
            self.assertEqual(episode_root.findtext('aired'), '2026-12-01')


class WebpPaddingTests(unittest.TestCase):
    def test_webp_padding_uses_riff_size(self):
        payload = b'RIFF' + (8).to_bytes(4, 'little') + b'WEBPdata' + b'\x00\n\r'
        self.assertEqual(_strip_no_padding_fill(payload), payload[:16])
        self.assertEqual(image_kind(payload), 'webp')


if __name__ == '__main__':
    unittest.main()
