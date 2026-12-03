from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from HGXZ.imagehost import DEFAULT_HOSTS, HostProbe, ImageHostPool, host_candidates
from HGXZ.publisher import (
    build_candidates,
    parse_cdn_config,
    parse_publish_js,
)

FIXTURES = Path(__file__).parent / 'fixtures'


class HostCandidatesTests(unittest.TestCase):
    def test_base_comes_first_then_hosts(self):
        config = {
            'webp': {
                'base': 'https://new2.qnlycc.cn',
                'hosts': ['pic.qnlycc.cn', 'image.qnlycc.cn', 'huangguoai.com'],
            }
        }
        self.assertEqual(
            host_candidates(config),
            ['https://new2.qnlycc.cn', 'https://pic.qnlycc.cn',
             'https://image.qnlycc.cn', 'https://huangguoai.com'],
        )

    def test_missing_config_yields_empty(self):
        self.assertEqual(host_candidates(None), [])
        self.assertEqual(host_candidates({}), [])
        self.assertEqual(host_candidates({'webp': {}}), [])

    def test_same_host_in_base_and_hosts_is_deduplicated(self):
        config = {'webp': {'base': 'https://image.qnlycc.cn',
                           'hosts': ['image.qnlycc.cn']}}
        self.assertEqual(host_candidates(config), ['https://image.qnlycc.cn'])


class ImageHostPoolTests(unittest.TestCase):
    def _pool(self, probes):
        """probes: {host: [HostProbe, ...]}，按调用顺序依次返回。

        refresh() 会把内置默认主机并进候选列表，测试里没有对应队列，
        所以未知主机统一当作探测失败返回。刷新之后只保留被测主机，
        否则切换会跳到 image.qnlycc.cn 这类真实域名上。
        """
        pool = ImageHostPool(candidates=list(probes))
        calls = {host: list(items) for host, items in probes.items()}
        lock = threading.Lock()

        def fake_probe(host, sample_path=''):
            with lock:
                queue = calls.get(host)
                if not queue:
                    return HostProbe(url=host, ok=False, status=0, successes=0,
                                     error='not stubbed')
                return queue.pop(0) if len(queue) > 1 else queue[0]

        pool._probe_host = fake_probe
        # 不并内置默认主机：那些是真实域名，探测会把排序结果搅乱。
        pool.refresh(use_defaults=False)
        return pool

    def test_locks_fastest_alive_host(self):
        pool = self._pool({
            'https://slow.test': [HostProbe(url='https://slow.test', ok=True,
                                            status=200, elapsed_ms=900, successes=2)],
            'https://fast.test': [HostProbe(url='https://fast.test', ok=True,
                                            status=200, elapsed_ms=120, successes=2)],
            'https://dead.test': [HostProbe(url='https://dead.test', ok=False,
                                            status=0, elapsed_ms=0, successes=0)],
        })
        self.assertEqual(pool.active, 'https://fast.test')

    def test_all_probes_failing_keeps_running(self):
        pool = self._pool({
            'https://dead.test': [HostProbe(url='https://dead.test', ok=False,
                                            status=0, successes=0)],
        })
        # 一个都没通也不能抛异常，调用方还要继续跑；active 仍有确定值
        self.assertTrue(pool.active)
        self.assertFalse(pool.webp_disabled)

    def test_switches_only_once_per_threshold(self):
        pool = self._pool({
            'https://a.test': [HostProbe(url='https://a.test', ok=True, successes=2)],
            'https://b.test': [HostProbe(url='https://b.test', ok=True, successes=2)],
            'https://c.test': [HostProbe(url='https://c.test', ok=True, successes=2)],
        })
        self.assertEqual(pool.active, 'https://a.test')

        self.assertEqual(pool.report_failure(), 'https://a.test')
        self.assertEqual(pool.report_failure(), 'https://a.test')
        self.assertEqual(pool.report_failure(), 'https://b.test')
        self.assertEqual(pool.active, 'https://b.test')

    def test_success_clears_failure_streak(self):
        pool = self._pool({
            'https://a.test': [HostProbe(url='https://a.test', ok=True, successes=2)],
            'https://b.test': [HostProbe(url='https://b.test', ok=True, successes=2)],
        })
        pool.report_failure()
        pool.report_failure()
        pool.report_success()
        pool.report_failure()
        pool.report_failure()
        # 成功清零过一次，所以还没到 3 次阈值
        self.assertEqual(pool.active, 'https://a.test')
        pool.report_failure()
        self.assertEqual(pool.active, 'https://b.test')

    def test_concurrent_failures_advance_one_step_only(self):
        pool = self._pool({
            'https://a.test': [HostProbe(url='https://a.test', ok=True, successes=2)],
            'https://b.test': [HostProbe(url='https://b.test', ok=True, successes=2)],
            'https://c.test': [HostProbe(url='https://c.test', ok=True, successes=2)],
        })
        threads = [threading.Thread(target=pool.report_failure) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # 8 次失败在串行语义下应正好推进两次；并发下锁内判定保证不连跳
        self.assertIn(pool.active, {'https://b.test', 'https://c.test'})
        self.assertFalse(pool.webp_disabled)

    def test_exhausting_all_hosts_disables_webp(self):
        pool = self._pool({
            'https://a.test': [HostProbe(url='https://a.test', ok=True, successes=2)],
            'https://b.test': [HostProbe(url='https://b.test', ok=True, successes=2)],
        })
        for _ in range(6):
            pool.report_failure()
        self.assertTrue(pool.webp_disabled)

    def test_probe_judges_empty_200_as_failure(self):
        pool = ImageHostPool(candidates=['https://empty.test'])

        class FakeResponse:
            status = 200

            def read(self, _size=None):
                return b''

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with patch.object(pool._opener, 'open', return_value=FakeResponse()):
            probe = pool._probe_once('https://empty.test', '')
        self.assertFalse(probe.ok)
        self.assertIn('empty body', probe.error)

    def test_status_reports_active_and_candidates(self):
        pool = self._pool({
            'https://a.test': [HostProbe(url='https://a.test', ok=True, successes=2)],
        })
        status = pool.status()
        self.assertEqual(status['active'], 'https://a.test')
        self.assertEqual(status['candidates'], ['https://a.test'])
        self.assertFalse(status['webp_disabled'])
        self.assertEqual(len(status['probes']), 1)

    def test_default_hosts_used_when_nothing_configured(self):
        pool = ImageHostPool()
        self.assertEqual(pool.active, DEFAULT_HOSTS[0])


class PublisherParsingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (FIXTURES / 'publish.js').read_text(encoding='utf-8')

    def test_parses_all_arrays(self):
        parsed = parse_publish_js(self.source)
        self.assertEqual(len(parsed['subdomains']), 19)
        self.assertEqual(parsed['domains'], ['dfyywnzli.cc/', 'hdylxmbk.cc/'])
        self.assertEqual(len(parsed['high_speed']), 2)
        self.assertIn('https://huangguoai.com', parsed['forever'])
        self.assertIn('thu', parsed['subdomains'])

    def test_comments_and_variable_refs_are_ignored(self):
        parsed = parse_publish_js(self.source)
        # 'JumpPage' 是变量引用不是字符串字面量，不能被当成域名
        self.assertNotIn('JumpPage', parsed['forever'])
        self.assertFalse(any('清华大学' in item for item in parsed['subdomains']))

    def test_builds_candidates_in_expected_shape(self):
        candidates = build_candidates(parse_publish_js(self.source), limit=6)
        self.assertEqual(len(candidates), 6)
        self.assertTrue(all(url.startswith('https://') for url in candidates))
        self.assertTrue(all(url.endswith('/') for url in candidates))
        # 两条高速线路排在组合域名前面
        self.assertIn('cloudfront.net', candidates[0])
        self.assertIn('cloudfront.net', candidates[1])
        for url in candidates[2:]:
            self.assertRegex(url, r'^https://[a-z]+\.(dfyywnzli|hdylxmbk)\.cc/$')

    def test_limit_caps_combinatorial_growth(self):
        # 19 子域 x 2 主域 = 38 种组合，必须按 limit 截断而不是全测一遍
        self.assertEqual(len(build_candidates(parse_publish_js(self.source), limit=5)), 5)

    def test_missing_arrays_yield_empty_result(self):
        self.assertEqual(parse_publish_js('var nothing = 1;')['subdomains'], [])
        self.assertEqual(build_candidates(parse_publish_js('')), [])

    def test_cdn_config_define_wrapper_is_stripped(self):
        raw = (FIXTURES / 'cdn-config.js').read_text(encoding='utf-8')
        config = parse_cdn_config(raw)
        self.assertEqual(config['webp']['base'], 'https://new2.qnlycc.cn')
        self.assertEqual(len(config['webp']['hosts']), 5)
        self.assertIn('image.qnlycc.cn', config['webp']['hosts'])

    def test_cdn_config_accepts_bare_json(self):
        config = parse_cdn_config('{"webp":{"enabled":true,"hosts":["a.cn"]}}')
        self.assertEqual(config['webp']['hosts'], ['a.cn'])

    def test_cdn_config_rejects_garbage(self):
        self.assertEqual(parse_cdn_config('<html>not found</html>'), {})
        self.assertEqual(parse_cdn_config(''), {})


if __name__ == '__main__':
    unittest.main()
