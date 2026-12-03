"""失败重试策略。

踩过一次坑：判断「永久失败」时拿裸数字 ``'404'`` / ``'403'`` 做子串匹配，
于是「加密接口请求失败 (HTTP 404)」这种临时故障被判成永久失败，直接放弃
整集不重试。而实测同一个域名紧接着连续 5 次 play_url 都能成功。
"""
import unittest

from HGXZ.cli import _is_permanent_failure


class PermanentFailureTests(unittest.TestCase):
    def test_business_semantics_are_permanent(self):
        for message in ('剧集已下架', '资源下架了', 'episode not found',
                        'empty video_url', 'play endpoint failed'):
            self.assertTrue(_is_permanent_failure(RuntimeError(message)), message)

    def test_transient_http_codes_are_retryable(self):
        # 这些全是临时故障，必须允许重试
        for message in (
            '加密接口请求失败 (HTTP 404)',
            '加密握手失败 (HTTP 307)',
            'segment 12/59 failed after 8 attempts',
            '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred',
            'RemoteDisconnected: Remote end closed connection',
            '<urlopen error [Errno 104] Connection reset by peer>',
            'HTTP 403 while fetching playlist',
            'TimeoutError: timed out',
        ):
            self.assertFalse(_is_permanent_failure(RuntimeError(message)), message)

    def test_url_containing_404_is_not_permanent(self):
        # URL 里带 404 数字串不该被当成错误码
        error = RuntimeError(
            'https://cdn.example.com/404/videos5/abc/index.m3u8 fetch failed')
        self.assertFalse(_is_permanent_failure(error))

    def test_unknown_errors_default_to_retryable(self):
        # 认不出的错误宁可多试几次，也不要草率丢掉一集
        self.assertFalse(_is_permanent_failure(RuntimeError('something weird')))

    def test_empty_message_is_retryable(self):
        self.assertFalse(_is_permanent_failure(RuntimeError('')))


if __name__ == '__main__':
    unittest.main()
