"""回填判定逻辑必须「只会变好，不会变差」。

踩过的坑：早期 NFO 的简介是 meta description 截断版（150 字上下、末尾省略号），
旧代码只判断「plot 为空」才修，于是这些剧永远不会被修复。但反过来也不能不分
青红皂白地重写——站点偶尔回退到卡片数据，拿更短的简介覆盖完整简介就是倒退。
"""
import tempfile
import unittest
from pathlib import Path

from HGXZ.core import Album
from HGXZ.refresh_metadata import (
    MIN_PLOT_CHARS, PLOT_REGRESSION, _parse_nfo, _plot_looks_cut, _why_refresh,
)


def make_album(plot='', tags=(), category='AI成人短剧', premiered='',
               language='', content_rating=''):
    return Album(1, category, '标题', plot, 2026, list(tags), 6, False,
                 '', 8.1, premiered, language, content_rating)


class PlotLooksCutTests(unittest.TestCase):
    def test_empty_plot_needs_refresh(self):
        self.assertTrue(_plot_looks_cut(''))

    def test_whitespace_only_needs_refresh(self):
        self.assertTrue(_plot_looks_cut('   \n  '))

    def test_short_plot_is_treated_as_truncated(self):
        self.assertTrue(_plot_looks_cut('短' * (MIN_PLOT_CHARS - 1)))

    def test_plot_ending_with_ellipsis_is_cut(self):
        long_text = '字' * (MIN_PLOT_CHARS + 50)
        self.assertTrue(_plot_looks_cut(long_text + '…'))
        self.assertTrue(_plot_looks_cut(long_text + '...'))

    def test_full_plot_is_accepted(self):
        self.assertFalse(_plot_looks_cut('字' * (MIN_PLOT_CHARS + 50)))


class ParseNfoTests(unittest.TestCase):
    def _write(self, body: str) -> Path:
        tmp = Path(tempfile.mkdtemp()) / 'tvshow.nfo'
        tmp.write_text(body, encoding='utf-8')
        return tmp

    def test_reads_all_tracked_fields(self):
        path = self._write(
            '<?xml version="1.0"?><tvshow><plot>正文</plot>'
            '<genre>短剧</genre><genre>脑洞</genre>'
            '<premiered>2026-12-01</premiered>'
            '<language>zh</language><mpaa>18+</mpaa></tvshow>')
        info = _parse_nfo(path)
        self.assertTrue(info['exists'])
        self.assertEqual(info['plot'], '正文')
        self.assertEqual(info['genres'], ['短剧', '脑洞'])
        self.assertEqual(info['premiered'], '2026-12-01')
        self.assertEqual(info['language'], 'zh')
        self.assertEqual(info['mpaa'], '18+')

    def test_missing_file_returns_empty_shape(self):
        info = _parse_nfo(Path('/nonexistent/tvshow.nfo'))
        self.assertFalse(info['exists'])
        self.assertEqual(info['plot'], '')
        self.assertEqual(info['genres'], [])

    def test_self_closing_plot_is_empty(self):
        path = self._write('<tvshow><plot/></tvshow>')
        self.assertEqual(_parse_nfo(path)['plot'], '')


class WhyRefreshTests(unittest.TestCase):
    def test_empty_old_plot_is_reason(self):
        reasons = _why_refresh(make_album(plot='完整简介'), {'plot': '', 'genres': []})
        self.assertIn('简介原为空', reasons)

    def test_longer_new_plot_is_reason(self):
        old = '短' * 150
        new = '字' * 215
        reasons = _why_refresh(make_album(plot=new), {'plot': old, 'genres': []})
        self.assertTrue(any('简介' in r for r in reasons))

    def test_shorter_new_plot_is_rejected(self):
        # 新简介反而更短，不能覆盖旧的——这是防退化
        old = '字' * 215
        new = '短' * 150
        reasons = _why_refresh(make_album(plot=new), {'plot': old, 'genres': []})
        self.assertFalse(any('简介' in r for r in reasons))

    def test_barely_longer_plot_is_rejected(self):
        # 只长几个字不值得重写，避免抖动
        old = '字' * 215
        new = '字' * (215 + PLOT_REGRESSION - 1)
        reasons = _why_refresh(make_album(plot=new), {'plot': old, 'genres': []})
        self.assertFalse(any('简介' in r for r in reasons))

    def test_missing_premiered_is_reason(self):
        reasons = _why_refresh(
            make_album(plot='字' * 215, premiered='2026-12-01'),
            {'plot': '字' * 215, 'genres': [], 'premiered': ''})
        self.assertTrue(any('首播' in r for r in reasons))

    def test_present_premiered_is_not_reason(self):
        reasons = _why_refresh(
            make_album(plot='字' * 215, premiered='2026-12-01'),
            {'plot': '字' * 215, 'genres': [], 'premiered': '2026-12-01'})
        self.assertFalse(any('首播' in r for r in reasons))

    def test_missing_language_and_rating_are_reasons(self):
        reasons = _why_refresh(
            make_album(plot='字' * 215, language='zh', content_rating='18+'),
            {'plot': '字' * 215, 'genres': [], 'language': '', 'mpaa': ''})
        self.assertTrue(any('语言' in r for r in reasons))
        self.assertTrue(any('分级' in r for r in reasons))

    def test_missing_genre_is_reason(self):
        # 老 NFO 只有粗分类「短剧」，详情页给的是「AI成人短剧」
        reasons = _why_refresh(
            make_album(plot='字' * 215, tags=['AI成人短剧', '脑洞'],
                       category='AI成人短剧'),
            {'plot': '字' * 215, 'genres': ['短剧']})
        self.assertTrue(any('标签' in r for r in reasons))

    def test_complete_nfo_has_no_reasons(self):
        tags = ['AI成人短剧', '脑洞']
        reasons = _why_refresh(
            make_album(plot='字' * 215, tags=tags, category='AI成人短剧',
                       premiered='2026-12-01', language='zh',
                       content_rating='18+'),
            {'plot': '字' * 215, 'genres': ['AI成人短剧', '脑洞'],
             'premiered': '2026-12-01', 'language': 'zh', 'mpaa': '18+'})
        self.assertEqual(reasons, [])


class SkipDecisionTests(unittest.TestCase):
    """提前跳过必须把 premiered/language/mpaa 也算进去。

    踩过的坑：早期 NFO 只写了简介和标签，没有首播/语言/分级。跳过条件只看
    简介长度和标签，于是这些剧永远进不了详情页，元数据补不上——dry-run 里
    17 部只报 9 部需要修，另外 8 部直接被放过了。
    """

    def _complete_nfo(self) -> dict:
        return {'exists': True, 'plot': '字' * 200, 'genres': ['AI成人短剧'],
                'premiered': '2026-12-01', 'language': 'zh', 'mpaa': '18+'}

    def _is_skipped(self, old: dict, needs_poster: bool = False) -> bool:
        # 复刻 refresh() 里的判定
        complete = (not _plot_looks_cut(old['plot'])
                    and old['genres']
                    and old['premiered']
                    and old['language']
                    and old['mpaa'])
        return complete and not needs_poster

    def test_full_nfo_is_skipped(self):
        self.assertTrue(self._is_skipped(self._complete_nfo()))

    def test_missing_premiered_is_not_skipped(self):
        info = self._complete_nfo()
        info['premiered'] = ''
        self.assertFalse(self._is_skipped(info), '缺首播日期不能跳过')

    def test_missing_language_is_not_skipped(self):
        info = self._complete_nfo()
        info['language'] = ''
        self.assertFalse(self._is_skipped(info), '缺语言不能跳过')

    def test_missing_mpaa_is_not_skipped(self):
        info = self._complete_nfo()
        info['mpaa'] = ''
        self.assertFalse(self._is_skipped(info), '缺分级不能跳过')

    def test_missing_poster_is_not_skipped(self):
        self.assertFalse(self._is_skipped(self._complete_nfo(), needs_poster=True))

    def test_short_plot_is_not_skipped(self):
        info = self._complete_nfo()
        info['plot'] = '短' * 50
        self.assertFalse(self._is_skipped(info))


if __name__ == '__main__':
    unittest.main()
