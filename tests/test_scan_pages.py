"""分类页扫描的容错行为。

站点 TLS 抖动是常态，一页失败就中止整轮会连带丢掉后面所有页——实测第
46 页抖一次就少扫了后面若干页的剧。这里锁住「跳过失败页继续扫」的行为。
"""
import unittest
from unittest.mock import patch

from HGXZ.core import scan_category_pages


CATEGORY = {'name': 'AI成人短剧', 'path': '/ai-duanju/', 'library': 'AI成人短剧'}


def _card(album_id: int) -> str:
    return (
        f'<div class="hg-drama-card">'
        f'<a class="hg-drama-card__cover-link" href="/video/{album_id}/">'
        f'<img data-src="https://pic.qnlycc.cn/upload_01/upload/20260101/x{album_id}.jpeg?auth_key=1">'
        f'</a>'
        f'<span class="hg-drama-card__score">8.0分</span>'
        f'<span class="hg-drama-card__episode">更新至3集</span>'
        f'<div class="hg-drama-card__title"><a href="/video/{album_id}/">剧{album_id}</a></div>'
        f'</div>'
    )


def _page(ids):
    return '<html><body>' + ''.join(_card(i) for i in ids) + '</body></html>'


class _Fetcher:
    def __init__(self, pages, failing=()):
        self.pages = pages
        self.failing = set(failing)
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        page = 1 if path.rstrip('/') == '/ai-duanju' else int(path.rstrip('/').rsplit('/', 1)[-1])
        if page in self.failing:
            raise OSError(f'simulated TLS failure on page {page}')
        if page not in self.pages:
            raise _NotFound()
        return self.pages[page]


class _NotFound(Exception):
    code = 404


class ScanCategoryPagesTests(unittest.TestCase):
    def setUp(self):
        # 核心代码里失败重试会 sleep 1.2/2.4/3.6 秒，测试里不能真等。
        self._sleep = patch('HGXZ.core.time.sleep')
        self._sleep.start()
        self.addCleanup(self._sleep.stop)

    def test_failed_page_does_not_abort_scan(self):
        pages = {1: _page([1, 2]), 2: _page([3, 4]), 4: _page([7, 8])}
        fetch = _Fetcher(pages, failing=[3])
        skipped: list[int] = []
        albums = scan_category_pages(fetch, CATEGORY, max_pages=10,
                                     skipped_pages=skipped)
        ids = [a.id for a in albums]
        # 第 3 页失败，但第 4 页的剧必须照常拿到
        self.assertEqual(ids, [1, 2, 3, 4, 7, 8])
        self.assertEqual(skipped, [3])

    def test_consecutive_failures_stop_the_category(self):
        pages = {1: _page([1]), 5: _page([9])}
        fetch = _Fetcher(pages, failing=[2, 3, 4])
        albums = scan_category_pages(fetch, CATEGORY, max_pages=10,
                                     consecutive_limit=3)
        # 连续 3 页失败就判定站点异常，第 5 页不再尝试
        self.assertEqual([a.id for a in albums], [1])

    def test_failure_then_success_resets_counter(self):
        pages = {1: _page([1]), 3: _page([5]), 4: _page([6])}
        fetch = _Fetcher(pages, failing=[2])
        albums = scan_category_pages(fetch, CATEGORY, max_pages=10,
                                     consecutive_limit=2)
        # 第 2 页失败一次，第 3 页成功把计数清零，所以不会提前停
        self.assertEqual([a.id for a in albums], [1, 5, 6])

    def test_404_still_ends_the_category(self):
        pages = {1: _page([1, 2])}
        fetch = _Fetcher(pages)  # 第 2 页是 404
        albums = scan_category_pages(fetch, CATEGORY, max_pages=10)
        self.assertEqual([a.id for a in albums], [1, 2])

    def test_first_page_failure_raises(self):
        fetch = _Fetcher({1: _page([1])}, failing=[1])
        with self.assertRaises(RuntimeError):
            scan_category_pages(fetch, CATEGORY, max_pages=3)

    def test_skipped_pages_defaults_to_no_shared_state(self):
        # 不传 skipped_pages 时不能因为复用同一个 list 而串数据
        fetch = _Fetcher({1: _page([1])})
        self.assertEqual(len(scan_category_pages(fetch, CATEGORY, max_pages=3)), 1)


if __name__ == '__main__':
    unittest.main()
