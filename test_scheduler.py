from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from connectors import ConnectorError, RateLimited
from scheduler import Scheduler, Store


def window(label, remaining=1, capacity=1, **fields):
    return {'label': label, 'capacity': capacity, 'remaining': remaining, **fields}


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / 'state.sqlite3')
        self.scheduler = Scheduler(self.store)

    def add_agent(self, name, windows, kind='mock', **fields):
        return self.store.save_agent({'name': name, 'provider': '测试', 'kind': kind, 'windows': windows, **fields})

    def submit(self, prompt='实现排序', **fields):
        return self.store.submit({'tasks': [{'title': '子任务', 'prompt': prompt, **fields}]})

    def test_both_windows_must_have_capacity(self):
        self.add_agent('额度用完', [window('5 小时', 0), window('月度', 100, 100)])
        fallback = self.add_agent('额度充足', [window('5 小时'), window('月度', 100, 100)])
        group = self.submit()
        agent, job = self.store.claim()
        self.assertEqual(agent['id'], fallback['id'])
        self.assertEqual(job['type'], 'code')
        self.scheduler.run(agent, job)
        result = self.store.group(group['id'])['jobs'][0]
        self.assertIn('模拟执行', result['result'])
        self.assertEqual(result['attempts'][0]['status'], 'succeeded')

    def test_reservation_is_atomic_under_concurrent_claims(self):
        self.add_agent('一个额度', [window('5 小时')])
        self.submit()
        self.submit()
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(lambda _: self.store.claim(), range(4)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)
        self.assertEqual(self.store.state()['agents'][0]['windows'][0]['remaining'], 0)

    def test_expired_local_period_resets_but_one_time_snapshot_waits(self):
        past = time.time() - 80
        self.add_agent('过期快照', [window('月度', 0, reset_at=past)])
        account = self.add_agent('本地重置', [window('固定周期', 0, reset_at=past, period_seconds=60)])
        self.submit()
        self.assertEqual(self.store.claim()[0]['id'], account['id'])

    def test_explicit_limit_refunds_then_falls_back(self):
        first = self.add_agent('限流', [window('手动额度')])
        second = self.add_agent('备选', [window('手动额度')])
        group = self.submit()
        with patch('scheduler.execute', side_effect=RateLimited(retry_after=60)):
            self.scheduler.run(*self.store.claim())
        self.assertEqual(self.store.state()['agents'][0]['windows'][0]['remaining'], 1)
        selected, job = self.store.claim()
        self.assertEqual(selected['id'], second['id'])
        self.scheduler.run(selected, job)
        attempts = self.store.group(group['id'])['jobs'][0]['attempts']
        self.assertEqual([(a['agent_id'], a['status']) for a in attempts], [(first['id'], 'rate_limited'), (second['id'], 'succeeded')])

    def test_unknown_result_keeps_reservation_and_can_be_recovered(self):
        self.add_agent('执行中断', [window('手动额度')])
        group = self.submit()
        with patch('scheduler.execute', side_effect=ConnectorError('连接超时', uncertain=True)):
            self.scheduler.run(*self.store.claim())
        job = self.store.group(group['id'])['jobs'][0]
        self.assertEqual(job['status'], 'uncertain')
        self.assertEqual(self.store.state()['agents'][0]['windows'][0]['remaining'], 0)
        self.assertIsNone(self.store.claim())
        recovered = self.store.job_action(job['id'], 'finish', {'result': '已从厂商取回结果'})
        self.assertEqual(recovered['jobs'][0]['result'], '已从厂商取回结果')

    def test_restart_preserves_manual_and_marks_running_uncertain(self):
        manual = self.add_agent('人工', [window('手动额度')], kind='manual')
        mock = self.add_agent('模拟', [window('手动额度')])
        group = self.store.submit({'tasks': [{'prompt': '人工执行', 'agent_id': manual['id']},
                                             {'prompt': '模拟执行', 'agent_id': mock['id']}]})
        self.store.claim()
        self.store.claim()
        reopened = Store(self.store.path)
        reopened.recover()
        jobs = reopened.group(group['id'])['jobs']
        self.assertEqual([job['status'] for job in jobs], ['manual', 'uncertain'])
        reopened.job_action(jobs[0]['id'], 'finish', {'result': '回填'})
        followup = reopened.submit({'parent_group_id': group['id'], 'tasks': [{'prompt': '汇总回填'}]})
        self.assertEqual(followup['parent_group_id'], group['id'])

    def test_provider_quota_must_refresh_after_execution(self):
        account = self.add_agent('远程', [], kind='webhook', endpoint='https://example.org/run',
                                 quota_url='https://example.org/quota')
        self.assertIsNone(self.store.claim())
        self.submit()
        self.assertIsNone(self.store.claim())
        self.store.record_refresh(self.store.get_agent(account['id']), [window('远程额度', 8, 10, id='quota')])
        agent, job = self.store.claim()
        self.store.settle(job, 'succeeded', '完成')
        self.submit()
        self.assertIsNone(self.store.claim())
        self.assertTrue(self.store.state()['agents'][0]['windows'][0]['stale'])
        self.assertTrue(self.store.refresh_targets())
        self.assertEqual(agent['id'], account['id'])

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
    def test_deepseek_key_is_encrypted_and_preserved_on_ordinary_edits(self):
        key = 'sk-agenthub-synthetic-deepseek-test'
        account = self.add_agent('DeepSeek', [], kind='deepseek', api_key=key)
        self.assertTrue(account['has_api_key'])
        self.assertNotIn(key, repr(self.store.state()))
        with self.store.connect() as db:
            encrypted = db.execute('SELECT encrypted FROM api_credentials').fetchone()['encrypted']
        self.assertNotIn(key.encode(), encrypted)
        edited = self.store.save_agent({'id': account['id'], 'name': '重命名', 'provider': '测试', 'kind': 'deepseek'})
        self.assertTrue(edited['has_api_key'])
        private = self.store.with_api_token(self.store.get_agent(account['id']))
        self.assertEqual(private['api_token'], key)
        replacement = 'sk-agenthub-synthetic-replacement'
        self.store.save_agent(edited | {'api_key': replacement})
        self.assertEqual(self.store.with_api_token(self.store.get_agent(account['id']))['api_token'], replacement)
        cleared = self.store.save_agent(edited | {'clear_api_key': True})
        self.assertFalse(cleared['has_api_key'])
        self.assertNotIn('api_token', self.store.with_api_token(self.store.get_agent(account['id'])))

    def test_deepseek_dispatch_requires_funded_balance_and_available_model(self):
        account = self.add_agent('DeepSeek', [], kind='deepseek', key_env='DEEPSEEK_TEST_KEY')
        group = self.submit()
        self.assertIsNone(self.store.claim())
        agent = self.store.get_agent(account['id'])
        self.store.record_refresh(agent, balance={'is_available': False, 'balances': [], 'model_available': True})
        self.assertIsNone(self.store.claim())
        self.store.record_refresh(agent, balance={'is_available': True, 'balances': [], 'model_available': False})
        self.assertIsNone(self.store.claim())
        self.store.record_refresh(agent, balance={'is_available': True, 'balances': [], 'model_available': True})
        self.assertEqual(self.store.claim()[1]['group_id'], group['id'])

    def test_deepseek_probe_uses_draft_key_without_persisting_it(self):
        with patch('scheduler.test_deepseek', return_value={
            'models': ['deepseek-flash'], 'is_available': True, 'balances': [], 'model_available': True,
        }) as probe:
            result = self.scheduler.test_deepseek({'api_key': 'Bearer sk-agenthub-synthetic-test'})
        self.assertTrue(result['ok'])
        self.assertEqual(probe.call_args.args[0]['api_token'], 'sk-agenthub-synthetic-test')
        self.assertEqual(self.store.state()['agents'], [])

    def test_deepseek_rejects_unofficial_endpoint_and_quota_urls(self):
        for field in ('endpoint', 'quota_url'):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, '官方'):
                self.add_agent('DeepSeek', [], kind='deepseek', **{field: 'https://example.org/request'})


if __name__ == '__main__':
    unittest.main()
