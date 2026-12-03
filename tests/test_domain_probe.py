"""域名探测必须验证播放接口。

踩过一次：只看首页会把「页面能开、视频播不出」的域名挑成主站，整轮同步
下完才发现播不了。这里锁住「播放接口不通就不算可用」。
"""
import unittest
from unittest.mock import patch

from HGXZ.publisher import _probe_site, probe_sites


class FakeResponse:
    def __init__(self, body: bytes = b'x' * 2048, status: int = 200):
        self._body = body
        self.status = status

    def read(self, _size=None):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class ProbePlaybackTests(unittest.TestCase):
    def test_homepage_ok_and_playback_ok(self):
        with patch('HGXZ.publisher.urlopen', return_value=FakeResponse()), \
             patch('HGXZ.publisher._probe_playback', return_value=(True, '')):
            probe = _probe_site('https://a.test', sample_episode=(1, 1))
        self.assertTrue(probe['ok'])
        self.assertTrue(probe['playable'])

    def test_homepage_ok_but_playback_fails_marks_unusable(self):
        with patch('HGXZ.publisher.urlopen', return_value=FakeResponse()), \
             patch('HGXZ.publisher._probe_playback',
                   return_value=(False, 'RuntimeError: HTTP 404')):
            probe = _probe_site('https://a.test', sample_episode=(1, 1))
        self.assertFalse(probe['ok'], '首页能开但播不了，不能算可用')
        self.assertFalse(probe['playable'])
        self.assertIn('播放接口不可用', probe['error'])

    def test_homepage_ok_skips_playback_without_sample(self):
        # 没给样本时退化为只看首页，不能因此判死
        with patch('HGXZ.publisher.urlopen', return_value=FakeResponse()) as opened, \
             patch('HGXZ.publisher._probe_playback') as playback:
            probe = _probe_site('https://a.test')
        self.assertTrue(probe['ok'])
        self.assertIsNone(probe['playable'])
        playback.assert_not_called()

    def test_homepage_failure_skips_playback_probe(self):
        # 首页都不通就没必要再探播放接口，省一次请求
        with patch('HGXZ.publisher.urlopen', return_value=FakeResponse(body=b'')), \
             patch('HGXZ.publisher._probe_playback') as playback:
            probe = _probe_site('https://a.test', sample_episode=(1, 1))
        self.assertFalse(probe['ok'])
        playback.assert_not_called()

    def test_probe_sites_passes_sample_through(self):
        with patch('HGXZ.publisher._probe_site',
                   return_value={'url': 'https://a.test', 'ok': True,
                                 'status': 200, 'elapsed_ms': 10,
                                 'error': '', 'playable': True}) as probe:
            probe_sites(['https://a.test'], sample_episode=(17123, 1))
        probe.assert_called_once_with('https://a.test',
                                      sample_episode=(17123, 1))


if __name__ == '__main__':
    unittest.main()
