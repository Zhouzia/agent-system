from concurrent.futures import ThreadPoolExecutor
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import orchestration
from kimi_mailbox_worker import final_text, run_task
from kimi_native import NativeRuntime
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

    def test_kimi_network_messages_use_kind_and_log_messages_use_type(self):
        messages = [
            {'role': 'user', 'parts': [{'kind': 'text', 'text': '任务'}]},
            {'role': 'assistant', 'parts': [{'kind': 'reasoning', 'text': '内部状态'}, {'kind': 'text', 'text': 'JSON 回复'}]},
            {'role': 'assistant', 'parts': [{'type': 'text', 'text': '日志回复'}]},
            {'role': 'assistant', 'content': '文本回复'},
        ]
        self.assertEqual(final_text(messages), 'JSON 回复\n\n日志回复\n\n文本回复')

    def test_kimi_native_requires_live_port_and_dispatches_without_mailbox(self):
        with patch('scheduler.connection_state', return_value={'online': False, 'error': '等待本机 JSON-RPC'}):
            agent = self.add_agent('Kimi 网络', [window('任务额度', 2, 2)], kind='kimi_local')
            group = self.submit(agent_id=agent['id'])
            self.assertIsNone(self.store.claim())
            self.assertEqual(self.store.group(group['id'])['jobs'][0]['error'], '等待本机 JSON-RPC')
        with patch('scheduler.connection_state', return_value={'online': True}), patch('scheduler.worker_online', side_effect=AssertionError('Mailbox must not be used')):
            claim = self.store.claim()
            self.assertEqual(claim[0]['id'], agent['id'])
            self.store.settle(claim[1], 'succeeded', result='KIMI_JSON_OK')
        self.assertEqual(self.store.group(group['id'])['jobs'][0]['result'], 'KIMI_JSON_OK')

    def test_kimi_native_receives_reply_via_rpc_without_wire_log(self):
        responses = {
            'conversations.create': {'conversation': {'conversationKey': 'test:conversation:key'}},
            'conversations.send': {'accepted': True, 'turnId': 'control-turn'},
            'conversations.getBusy': {'busy': False},
            'conversations.getMessages': {'messages': [
                {'role': 'assistant', 'turnId': 'kernel-turn', 'status': 'complete',
                 'parts': [{'kind': 'text', 'text': '网络回收成功'}]},
            ]},
        }
        with patch('kimi_mailbox_worker.desktop_request', return_value=lambda method, params=None: responses[method]), patch(
            'kimi_mailbox_worker.discover_session_paths', return_value=[],
        ), patch('kimi_mailbox_worker.completed_wire', side_effect=AssertionError('Reply must use RPC')):
            result = run_task(self.store.path.parent, {'delivery_id': 'test', 'prompt': '验证'}, network_results=True)
        self.assertEqual(result['result'], '网络回收成功')
        self.assertEqual(result['usage']['result_transport'], 'WebSocket JSON-RPC')
        self.assertIsNone(result['usage']['total_tokens'])

    def test_kimi_native_missing_websocket_does_not_launch_runtime(self):
        runtime = NativeRuntime()
        with patch.dict(sys.modules, {'websocket': None}), patch('kimi_native.runtime_executable') as executable:
            self.assertFalse(runtime.ensure_started())
        executable.assert_not_called()
        self.assertIn('websocket-client', runtime.error)

    def test_kimi_native_keeps_reply_when_usage_log_cannot_be_read(self):
        wire = self.store.path.parent / 'wire.jsonl'
        wire.write_text('{"type":"turn.prompt","prompt":"agent-hub-test"}\n', encoding='utf-8')
        responses = {
            'conversations.create': {'conversation': {'conversationKey': 'test:conversation:key'}},
            'conversations.send': {'accepted': True, 'turnId': 'test-turn'},
            'conversations.getBusy': {'busy': False},
            'conversations.getMessages': {'messages': [
                {'role': 'assistant', 'status': 'complete', 'parts': [{'kind': 'text', 'text': '完整回复'}]},
            ]},
        }
        with patch('kimi_mailbox_worker.desktop_request', return_value=lambda method, params=None: responses[method]), patch(
            'kimi_mailbox_worker.discover_session_paths', side_effect=[[], [wire]],
        ), patch('kimi_mailbox_worker.read_session_usage', side_effect=OSError):
            result = run_task(self.store.path.parent, {'delivery_id': 'test', 'prompt': '验证'}, network_results=True)
        self.assertEqual(result['result'], '完整回复')
        self.assertIsNone(result['usage']['total_tokens'])
        self.assertIn('暂不可读', result['usage']['error'])

    def test_orchestration_routes_by_policy_and_returns_work_to_same_lead(self):
        lead = self.add_agent('主模型', [window('次数', 4, 4)], kind='webhook', endpoint='http://127.0.0.1:8888/')
        next_lead = self.add_agent('下一轮主模型', [window('次数', 4, 4)], kind='webhook', endpoint='http://127.0.0.1:8889/')
        first = self.add_agent('先用账户', [window('次数', 1, 1)], capability_mode='manual', capabilities=['research'])
        specialist = self.add_agent('代码账户', [window('次数', 3, 3)], capability_mode='manual', capabilities=['code'])
        self.add_agent('未选择账户', [window('次数', 5, 5)], capability_mode='manual', capabilities=['code'])
        for strategy, order in [('priority', [first, specialist]), ('fit', [specialist, specialist])]:
            with self.subTest(strategy=strategy):
                run = orchestration.create(self.store, {
                    'goal': '评估排序实现', 'lead_id': lead['id'], 'strategy': strategy,
                    'executors': [first['id'], specialist['id']],
                })
                agent, job = self.store.claim()
                self.assertEqual(agent['id'], lead['id'])
                self.store.settle(job, 'succeeded', result='{"tasks":['
                    '{"title":"方案","type":"code","prompt":"设计排序"},'
                    '{"title":"复核","type":"code","prompt":"复核边界"}]}')
                for index, expected in enumerate(order):
                    agent, job = self.store.claim()
                    self.assertEqual(agent['id'], expected['id'])
                    if index == 0:
                        self.store.settle(job, 'uncertain', error='连接中断')
                        self.store.job_action(job['id'], 'finish', {'result': '回收方案'})
                    else:
                        self.store.settle(job, 'succeeded', result='边界结论')
                agent, job = self.store.claim()
                self.assertEqual(agent['id'], lead['id'])
                self.assertIn('回收方案', job['prompt'])
                self.assertIn('边界结论', job['prompt'])
                self.store.settle(job, 'succeeded', result='最终报告')
                self.assertIsNone(self.store.claim())
                detail = orchestration.detail(self.store, run['id'])
                self.assertEqual(detail['stage'], 'completed')
                self.assertEqual(detail['groups']['summarizing']['jobs'][0]['result'], '最终报告')
                followup = orchestration.create(self.store, {
                    'goal': '解释刚才的结论', 'lead_id': next_lead['id'], 'strategy': strategy,
                    'executors': [specialist['id']], 'parent_id': run['id'],
                })
                self.assertEqual(followup['parent_id'], run['id'])
                self.assertEqual(followup['groups']['planning']['jobs'][0]['requested_agent_id'], next_lead['id'])
                self.assertIn('最终报告', followup['groups']['planning']['jobs'][0]['prompt'])
                # Keep this follow-up out of subsequent routing assertions.
                self.store.job_action(followup['groups']['planning']['jobs'][0]['id'], 'cancel', {})
                self.store.claim()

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
