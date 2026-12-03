"""健康判定不能被「自动切换」骗过去。

踩过的坑：主域名 DNS 被污染成 Facebook 的 IP，首页请求失败后 _request 自动
切到备用域名并成功返回。site_reachable() 只看「请求有没有成功」，于是判定
健康，启动时就跳过自动发现，配置里的坏域名一直留着。必须比对请求前后的
base_url，被换掉就说明首选域名本身已经废了。
"""
import unittest
from unittest.mock import MagicMock, patch

from HGXZ.cli import Archiver


def make_archiver(*, html='x' * 2048, switch_to=None, raise_error=None):
    """构造一个只带 site_reachable 所需字段的 Archiver。"""
    archiver = Archiver.__new__(Archiver)
    client = MagicMock()
    client.base_url = 'https://bad.test'

    def fake_get_text(_path):
        if raise_error:
            raise raise_error
        if switch_to:
            # 模拟 _request 内部的阶梯切换
            client.base_url = switch_to
        return html

    client.get_text.side_effect = fake_get_text
    archiver.client = client
    return archiver


class SiteReachableTests(unittest.TestCase):
    def test_healthy_when_no_switch_and_content(self):
        archiver = make_archiver(html='x' * 2048)
        self.assertTrue(archiver.site_reachable())

    def test_unreachable_when_request_raises(self):
        archiver = make_archiver(raise_error=OSError('boom'))
        self.assertFalse(archiver.site_reachable())

    def test_short_content_is_unreachable(self):
        archiver = make_archiver(html='x' * 100)
        self.assertFalse(archiver.site_reachable())

    def test_domain_switched_counts_as_unreachable(self):
        # 这是核心：内容取到了，但域名被换掉，说明首选域名已废
        archiver = make_archiver(html='x' * 2048,
                                 switch_to='https://good.test')
        self.assertFalse(archiver.site_reachable())

    def test_switch_happens_before_content_check(self):
        # 即便内容很短，被切换也同样是不可用；顺序不影响结论
        archiver = make_archiver(html='x' * 10, switch_to='https://good.test')
        self.assertFalse(archiver.site_reachable())


if __name__ == '__main__':
    unittest.main()
