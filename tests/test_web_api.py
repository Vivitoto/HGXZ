"""WebUI 站点域名接口的测试。

这些接口会写 config 和热替换 client，所以全部用假的 archiver；
真实网络调用一律不打（probe_sites 被替换掉）。
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from HGXZ.web import app as webapp


class FakeClient:
    def __init__(self, base_url='https://a.example', backups=None):
        self.base_url = base_url
        self.base_urls = [base_url, *(backups or [])]
        self.replace_calls = []

    def replace_urls(self, base_url, backup_urls=None):
        self.base_url = base_url
        self.base_urls = [base_url, *(backup_urls or [])]
        self.replace_calls.append((base_url, list(backup_urls or [])))


class FakeArchiver:
    def __init__(self, config):
        self.config = config
        self.client = FakeClient()
        self.written = []

    def _write_config(self, path):
        self.written.append(Path(path))

    def refresh_site_urls(self, config_path=None, *, force=False):
        return {'ok': True, 'base_url': 'https://discovered.example',
                'alive': 3, 'probed': 8, 'error': None}


class SiteDomainApiTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            'site': {
                'base_url': 'https://a.example',
                'backup_urls': ['https://b.example'],
                'publish_page': 'https://publish.example/publish.js',
                'auto_discover': True,
                'manual_override': False,
            }
        }
        self.archiver = FakeArchiver(self.config)
        webapp._archiver_ref = [self.archiver]
        webapp._discovery_status.update(
            {'running': False, 'last_run': None, 'last_error': None,
             'last_result': None})
        self.app = webapp.create_app()
        self.client = TestClient(self.app)

    def tearDown(self):
        webapp._archiver_ref = []

    def test_get_domains_returns_current_config(self):
        r = self.client.get('/api/site/domains')
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body['base_url'], 'https://a.example')
        self.assertFalse(body['manual_override'])
        self.assertTrue(body['auto_discover'])
        self.assertEqual(body['publish_page'], 'https://publish.example/publish.js')

    def test_put_domains_applies_and_locks(self):
        r = self.client.put('/api/site/domains', json={
            'base_url': 'https://new.example',
            'backup_urls': ['https://backup.example'],
            'manual_override': True,
        })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.archiver.client.base_url, 'https://new.example')
        self.assertEqual(self.archiver.client.base_urls,
                         ['https://new.example', 'https://backup.example'])
        self.assertTrue(self.config['site']['manual_override'])
        self.assertEqual(len(self.archiver.written), 1)

    def test_put_domains_rejects_bad_scheme(self):
        r = self.client.put('/api/site/domains', json={
            'base_url': 'ftp://nope.example', 'backup_urls': []})
        self.assertEqual(r.status_code, 400)
        self.assertIn('http', r.json()['error'])
        # 校验失败不能动已有配置
        self.assertEqual(self.archiver.client.base_url, 'https://a.example')

    def test_put_domains_rejects_empty_base(self):
        r = self.client.put('/api/site/domains', json={
            'base_url': '', 'backup_urls': []})
        self.assertEqual(r.status_code, 400)

    def test_put_domains_rejects_bad_backup(self):
        r = self.client.put('/api/site/domains', json={
            'base_url': 'https://ok.example', 'backup_urls': ['not-a-url']})
        self.assertEqual(r.status_code, 400)
        self.assertIn('备用域名', r.json()['error'])

    def test_put_domains_rejects_non_list_backups(self):
        r = self.client.put('/api/site/domains', json={
            'base_url': 'https://ok.example', 'backup_urls': 'oops'})
        self.assertEqual(r.status_code, 400)

    def test_test_endpoint_probes_without_writing_config(self):
        fake_results = [
            {'url': 'https://a.example', 'ok': True, 'status': 200,
             'elapsed_ms': 120, 'error': ''},
        ]
        with patch('HGXZ.publisher.probe_sites', return_value=fake_results):
            r = self.client.post('/api/site/domains/test',
                                 json={'urls': ['https://a.example']})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['results'], fake_results)
        # 只是探测，绝不能改配置
        self.assertEqual(self.archiver.written, [])

    def test_test_endpoint_rejects_empty_urls(self):
        r = self.client.post('/api/site/domains/test', json={'urls': []})
        self.assertEqual(r.status_code, 400)

    def test_discover_endpoint_starts_background_job(self):
        r = self.client.post('/api/site/domains/discover')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['status'], 'started')

    def test_discover_rejects_when_already_running(self):
        webapp._discovery_status['running'] = True
        r = self.client.post('/api/site/domains/discover')
        self.assertEqual(r.status_code, 409)

    def test_not_ready_returns_503(self):
        webapp._archiver_ref = []
        self.assertEqual(self.client.get('/api/site/domains').status_code, 503)
        self.assertEqual(self.client.post('/api/site/domains/discover').status_code, 503)


if __name__ == '__main__':
    unittest.main()
