"""追更（订阅专辑发现新集数）不能被「已有封面就跳过」误拦。

这条以前踩过一次：为了让全量发现提速，在追更判断之前加了一条「封面在手
就跳过」，结果订阅中的剧只要下过一轮就再也发现不到新集数——因为封面在
第一次下载完成时就已经有了。

这里用假的 client/state 走一遍 scan 的分派逻辑，锁住「有新集就必须进
sync_album」这个行为。
"""
import unittest
from unittest.mock import MagicMock, patch

from HGXZ.cli import Archiver
from HGXZ.core import Album


def _card(album_id, episodes, title='测试剧'):
    return Album(album_id, 'AI成人短剧', title, '', 2026, ['标签'], episodes,
                 False, 'https://image.qnlycc.cn/upload_01/upload/20260101/x.jpeg.webp', 8.0)


class SubscriptionFollowTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            'site': {
                'base_url': 'https://example.test',
                'backup_urls': [],
                'auto_discover': False,
                'request_interval': 0,
                'timeout': 5,
                'categories': [{'name': 'AI成人短剧', 'path': '/ai-duanju/',
                                'library': 'AI成人短剧'}],
            },
            'download': {
                'root': '/tmp/hgxz_sub_test', 'retries': 1, 'minimum_duration': 3,
                'recheck_days': 7, 'failure_cooldown_hours': 24, 'episode_timeout': 60,
            },
            'state': {'database': '/tmp/hgxz_sub_test/state.sqlite3'},
            'log': {'directory': '/tmp/hgxz_sub_test/logs'},
        }
        import pathlib
        pathlib.Path('/tmp/hgxz_sub_test').mkdir(parents=True, exist_ok=True)
        self.archiver = Archiver(self.config)
        self.archiver.client = MagicMock()
        self.archiver.image_hosts.refresh = MagicMock(return_value=[])
        with self.archiver.image_hosts._lock:
            self.archiver.image_hosts._candidates = ['https://image.qnlycc.cn']

    def tearDown(self):
        self.archiver.close()

    def _run_scan(self, cards, *, subscribed, db_episodes):
        """跑一遍 scan，返回 sync_album 是否被调用。"""
        album_id = cards[0].id
        self.archiver.state.upsert_album(album_id, 'AI成人短剧', cards[0].title,
                                         db_episodes, False, '')
        self.archiver.state.set_subscribed(album_id, subscribed)
        calls = []

        def fake_sync(album_id_arg, category, **kwargs):
            calls.append((album_id_arg, kwargs))
            return {'album': {}, 'directory': '', 'episodes_done': 0}

        with patch('HGXZ.cli.scan_category_pages', return_value=cards), \
             patch('HGXZ.cli.fetch_cdn_config', return_value={}), \
             patch.object(self.archiver, 'sync_album', side_effect=fake_sync), \
             patch.object(self.archiver, '_complete_and_fresh', return_value=False), \
             patch.object(self.archiver, '_cached_cover_ok', return_value=True):
            self.archiver.scan(subscribed_only=True)
        return calls

    def test_subscribed_album_with_new_episodes_is_synced(self):
        cards = [_card(1001, episodes=6)]
        calls = self._run_scan(cards, subscribed=True, db_episodes=5)
        self.assertEqual(len(calls), 1, '订阅中的剧有新增集数时必须进入下载流程')

    def test_subscribed_album_unchanged_is_also_synced(self):
        # 订阅中的剧每轮都会走下去，由 state 判断哪些集已下过。
        cards = [_card(1002, episodes=6)]
        calls = self._run_scan(cards, subscribed=True, db_episodes=6)
        self.assertEqual(len(calls), 1)

    def test_unsubscribed_album_with_new_episodes_is_synced(self):
        cards = [_card(1003, episodes=6)]
        calls = self._run_scan(cards, subscribed=False, db_episodes=5)
        self.assertEqual(len(calls), 1, '未订阅的剧集数变了也要更新元数据')

    def test_unsubscribed_unchanged_album_is_skipped(self):
        # 未订阅 + 集数没变 + 封面在缓存：这才是应当跳过的情况
        cards = [_card(1004, episodes=6)]
        calls = self._run_scan(cards, subscribed=False, db_episodes=6)
        self.assertEqual(len(calls), 0)

    def test_cover_alone_never_blocks_subscription_follow(self):
        """封面存在不能成为跳过订阅剧的理由。

        这条是回归测试：曾经为了让全量发现提速，在追更判断之前加了一条
        「封面在手就跳过」，等于让所有订阅剧在下完第一轮后就不再追更。
        那段逻辑已删除，这里锁住「没有任何封面相关的捷径能挡住追更」。
        """
        cards = [_card(1005, episodes=9)]
        calls = self._run_scan(cards, subscribed=True, db_episodes=3)
        self.assertEqual(len(calls), 1, '订阅剧必须每轮都进入同步流程')


if __name__ == '__main__':
    unittest.main()
