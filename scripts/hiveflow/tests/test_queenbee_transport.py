"""QueenBee通知只使用既有服务，正文姓名称呼和历史账分别核验。"""
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import queenbee_transport as transport
import test_wecom_notify as fixtures
import wecom_notify as notify


def route():
    return {'transport': 'queenbee', 'repository': 'example/project', 'name': 'receipt', 'group': '示例工作群',
            'ssh_host': 'test-gateway', 'hermes_repository': '/srv/hermes', 'hermes_python': '/srv/python',
            'profile_home': '/srv/profile', 'chat_id': 'synthetic_group'}


class TransportTests(unittest.TestCase):
    def test_existing_gateway_only_json_stdin_and_error_unknown_without_retry(self):
        calls = []
        def runner(args, **kwargs):
            calls.append((args, kwargs))
            q = json.loads(kwargs['input'])
            self.assertNotIn('正文', ' '.join(args))
            self.assertEqual(q['text'], '正文')
            self.assertEqual(args[0], 'ssh')
            return SimpleNamespace(stdout=json.dumps({'status': 'wecom_ack', 'delivery_id': q['delivery_id'],
                'body_sha256': hashlib.sha256(q['text'].encode()).hexdigest()}).encode())
        with patch.object(transport, 'LIVE_TRANSPORTS_ENABLED', True), patch.object(transport, 'source_instance', return_value=True):
            self.assertEqual(transport.call_gateway(route(), 'send', 'receipt:one', '正文', runner)['status'], 'wecom_ack')
            self.assertEqual(len(calls), 1)
            with self.assertRaisesRegex(ValueError, 'QUEENBEE_CONFIG_INVALID'):
                transport.call_gateway({**route(), 'ssh_host': '-bad'}, 'send', 'receipt:one', '正文', runner)
            with patch.object(transport, 'LIVE_TRANSPORTS_ENABLED', False), self.assertRaisesRegex(ValueError, 'OFFLINE'):
                transport.call_gateway(route(), 'status', 'receipt:one', runner=runner)
        with patch.object(transport, 'source_instance', return_value=False), self.assertRaisesRegex(ValueError, 'OFFLINE'):
            transport.call_gateway(route(), 'status', 'receipt:one', runner=runner)
        self.assertEqual(len(calls), 1)

    def test_local_execution_keeps_same_logical_route_and_no_ssh(self):
        local = {**route(), 'execution': 'local'}
        self.assertEqual(transport.target_fingerprint(local), transport.target_fingerprint(route()))
        def runner(args, **kwargs):
            self.assertEqual(args[:3], ['/usr/bin/python3', '-I', '-c'])
            return SimpleNamespace(stdout=json.dumps({'status': 'not_found', 'delivery_id': 'one'}).encode())
        with patch.object(transport, 'LIVE_TRANSPORTS_ENABLED', True), patch.object(transport, 'source_instance', return_value=True):
            self.assertEqual(transport.call_gateway(local, 'status', 'one', runner=runner)['status'], 'not_found')

    def test_status_reads_historical_ledger_without_gateway(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / 'delivery-receipts.sqlite3'
            receipt = {'delivery_id': 'receipt:one', 'chat_id': 'synthetic_group', 'platform': 'wecom',
                       'state': 'platform_accepted'}
            with sqlite3.connect(ledger) as db:
                db.execute('CREATE TABLE deliveries (delivery_id TEXT PRIMARY KEY, receipt TEXT NOT NULL)')
                db.execute('INSERT INTO deliveries VALUES (?, ?)', ('receipt:one', json.dumps(receipt)))
            before = ledger.read_bytes()
            request = {'operation': 'status', 'delivery_id': 'receipt:one',
                       'config': {**route(), 'profile_home': directory}}
            result = subprocess.run([sys.executable, '-I', '-c', transport.REMOTE_PROGRAM],
                                    input=json.dumps(request), capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(result.stdout)['status'], 'wecom_ack')
            self.assertEqual(ledger.read_bytes(), before)


class QueenbeeNotifyTests(unittest.TestCase):
    # 复用目录、缓存与历史账夹具，只增加新通道的行为场景。
    setUp = fixtures.NotifyTests.setUp
    write = fixtures.NotifyTests.write

    def test_queenbee_name_only_and_gateway_ack_is_not_native_mention(self):
        self.write(self.webhook, route())
        config = notify.load_config(self.profile)
        plan, _ = notify.plan_notification(config, 'receipt:queenbee', '第一段\n\n第二段', ['示例成员甲'])
        content = json.loads(plan['request'])['markdown']['content']
        self.assertEqual(content, '示例成员甲，\n\n第一段\n\n第二段')
        self.assertNotIn('member-a', content)
        self.assertNotIn('<@', content)
        with patch.object(notify, 'LIVE_TRANSPORTS_ENABLED', True), patch.object(transport, 'call_gateway', return_value={'status': 'wecom_ack'}) as send:
            result = notify.send_notification(config, plan)
            self.assertEqual(result['status'], 'wecom_ack')
            send.assert_called_once_with(config['transport_settings'], 'send', plan['deliveryId'], content)
            self.assertFalse(notify.send_notification(config, plan)['submitted'])
            self.assertEqual(send.call_count, 1)
        saved = json.loads(plan['ledger_path'].read_text())
        self.assertEqual(saved['reminder_mode'], 'name_only')
        self.assertFalse(saved['visible_mention_verified'])
        # 原Webhook账在换通道后不能当成待发送消息。
        with self.assertRaisesRegex(notify.NoticeError, 'CONFLICT'):
            notify.plan_notification(self.config, plan['deliveryId'], plan['text'], ['示例成员甲'])

    def test_unknown_status_can_read_original_gateway_ack_without_send(self):
        self.write(self.webhook, route())
        config = notify.load_config(self.profile)
        plan, _ = notify.plan_notification(config, 'receipt:unknown', '正文', [])
        with patch.object(transport, 'call_gateway', side_effect=TimeoutError):
            self.assertEqual(notify.send_notification(config, plan)['status'], 'unknown')
        expected = hashlib.sha256('正文'.encode()).hexdigest()
        with patch.object(transport, 'call_gateway', return_value={'status': 'wecom_ack', 'body_sha256': expected}) as query:
            self.assertEqual(notify.notification_status(config, plan['deliveryId'])['status'], 'wecom_ack')
            query.assert_called_once_with(config['transport_settings'], 'status', plan['deliveryId'])
        with patch.object(transport, 'call_gateway', side_effect=AssertionError('不能重发')):
            self.assertFalse(notify.send_notification(config, plan)['submitted'])

    def test_other_machine_empty_local_ledger_reads_shared_gateway(self):
        self.write(self.webhook, route())
        config = notify.load_config(self.profile)
        for status in ('wecom_ack', 'unknown', 'not_found'):
            with patch.object(transport, 'call_gateway', return_value={'status': status}) as query:
                self.assertEqual(notify.notification_status(config, 'another:machine')['status'], status)
                query.assert_called_once_with(config['transport_settings'], 'status', 'another:machine')
        self.assertFalse(Path(config['ledger_dir']).exists())


if __name__ == '__main__':
    unittest.main()
