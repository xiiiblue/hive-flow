"""企微通知只做离线验证；所有发送器均为内存替身。"""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deployment_notice as deployment
import wecom_notify as notify


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='hive-wecom-notify-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root/'contacts.json'
        self.write(self.source, [{'name': '示例成员甲', 'userid': 'member-a'},
                                 {'name': '示例成员乙', 'userid': 'member-b'}])
        self.webhook = self.root/'webhook.json'
        self.write(self.webhook, {'transport': 'wecom_webhook', 'repository': 'example/project',
                                 'webhook': 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=example-key-0123456789'})
        self.profile = self.root/'profile.json'
        self.raw_config = {'repository': 'example/project', 'group': '示例工作群',
                           'webhook_config': str(self.webhook), 'directory': {'path': str(self.source)},
                           'ledger_dir': str(self.root/'ledger'), 'cache_dir': str(self.root/'cache')}
        self.write(self.profile, self.raw_config)
        self.config = notify.load_config(self.profile)

    def write(self, path, value):
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False))
        path.chmod(0o600)

    def plan(self, text='第一段\n\n第二段', names=('示例成员甲',), delivery='example:notice:1'):
        return notify.plan_notification(self.config, delivery, text, names, message_format='text')[0]

    def deployment_batch(self, starts_at, environments):
        path = self.root / 'batch.json'
        self.write(path, {'batch_id': '91b28a0e-f3eb-48e7-896c-c2787e594365',
                          'starts_at': starts_at, 'environments': environments})
        return path

    def test_deployment_batch_applies_shanghai_daily_hours_and_environment_scope(self):
        for start, environments, silent_reason in [
            ('2026-12-12T07:59:59+08:00', ['foshan'], 'silent_hours'),
            ('2026-12-12T08:00:00+08:00', ['foshan'], None),
            ('2026-12-12T08:00:00+08:00', ['liaocheng'], None),
            ('2026-12-13T13:59:59+00:00', ['51.8', 'hezhou', 'guicheng', 'liaocheng', 'foshan', '70.16', '50.220'], None),
            ('2026-12-13T14:00:00+00:00', ['hezhou'], 'silent_hours'),
            ('2026-12-12T12:00:00+08:00', ['51.8', '50.220', '70.16'], 'development_only'),
        ]:
            with self.subTest(start=start, environments=environments):
                _, batch = deployment.load_batch(self.deployment_batch(start, environments))
                self.assertEqual(batch['environments'], environments)
                self.assertEqual(batch['silent_reason'], silent_reason)
                self.assertEqual(batch['required'], silent_reason is None)
                if silent_reason:
                    with patch.object(notify, 'load_config') as load_config:
                        self.assertEqual(deployment.run(SimpleNamespace(
                            operation='send', batch_file=self.deployment_batch(start, environments)))['status'], 'silent')
                    load_config.assert_not_called()

    def test_flow_uses_current_hours_until_first_switch(self):
        path = self.deployment_batch('2026-12-12T22:05:00+08:00', ['foshan'])
        data = {**json.loads(path.read_text()), 'flow': 1}
        journal = self.root / 'flow'
        journal.mkdir()
        def save_batch():
            self.write(path, data)
            self.write(journal / '000000.json', {'event': 'init', 'batch': data})
        save_batch()
        day = datetime.fromisoformat('2026-12-12T21:50:00+08:00')
        night = datetime.fromisoformat('2026-12-12T22:00:00+08:00')
        self.assertEqual(deployment.flow_notice(path, day), 'pending')
        self.assertEqual(deployment.flow_notice(path, night), 'quiet')
        data['fixed_window'] = True
        save_batch()
        self.assertIsNone(deployment.flow_notice(path, day))
        data['starts_at'] = '2026-12-12T21:30:00+08:00'
        save_batch()
        self.assertEqual(deployment.flow_notice(path, day), 'pending')
        switch = journal / '000001.json'
        self.write(switch, {'event': 'switch', 'notice': 'wecom_ack'})
        self.assertEqual(deployment.flow_notice(path, night), 'wecom_ack')
        self.write(switch, {'event': 'switch', 'notice': 'silent'})
        self.assertEqual(deployment.flow_notice(path, day), 'silent')
        sites = [{'environment': name, 'request': name + '-id'} for name in ('foshan', 'hezhou')]
        def refused(name):
            return {'event': 'returned', 'environment': name, 'refused': name + '-id', 'exit': 75}
        self.write(switch, {'event': 'switch', 'notice': 'silent', 'sites': sites})
        self.write(journal / '000002.json', refused('hezhou'))
        self.assertEqual(deployment.flow_notice(path, day), 'silent')
        last = journal / '000003.json'
        for changed in [{'exit': 1}, {'refused': 'wrong'}, {'event': 'receipt'}]:
            self.write(last, {**refused('foshan'), **changed})
            self.assertEqual(deployment.flow_notice(path, day), 'silent')
        self.write(last, refused('foshan'))
        self.assertEqual(deployment.flow_notice(path, day), 'pending')
        self.write(switch, {'event': 'switch', 'notice': 'wecom_ack', **sites[0]})
        self.assertEqual(deployment.flow_notice(path, night), 'wecom_ack')

    def test_deployment_batch_rejects_missing_zone_unknown_or_duplicate_environments(self):
        for start, environments in [
            ('2026-12-12T15:00:00', ['foshan']),
            ('2026-12-12T15:00:00+08:00', ['unknown']),
            ('2026-12-12T15:00:00+08:00', ['foshan', 'foshan']),
        ]:
            with self.subTest(start=start, environments=environments):
                with self.assertRaises(notify.NoticeError):
                    deployment.load_batch(self.deployment_batch(start, environments))

    def test_deployment_batch_can_send_only_before_start_during_same_days_notice_hours(self):
        start = datetime.fromisoformat('2026-12-12T09:00:00+08:00')
        deployment.validate_send_time(start, datetime.fromisoformat('2026-12-12T08:00:00+08:00'))
        for now in ('2026-12-12T07:59:59+08:00', '2026-12-12T09:00:00+08:00',
                    '2026-12-11T20:00:00+08:00'):
            with self.subTest(now=now):
                with self.assertRaises(notify.NoticeError):
                    deployment.validate_send_time(start, datetime.fromisoformat(now))

    def test_deployment_batch_sends_the_approved_message_once_for_all_environments(self):
        config = {**self.config, 'repository': 'xiiiblue/hive-os', 'group': '照明智能运维系统'}
        draft = self.root / 'notice.md'
        message = (
            '# 蜂巢环境更新公告\n\u2800\n蜂巢即将进行环境更新。\n'
            '\u2800\n## 发布范围\n本次更新佛山、桂城和开发联调（51.8）。\n'
            '\u2800\n## 预计时间\n**整批预计30分钟。** 桂城预计影响使用约20分钟，其余环境各约5分钟。\n'
            '\u2800\n## 更新模块\n桌面工作台。**请在更新前保存正在编辑的内容。**\n'
            '\u2800\n## 本次变化\n1. 更新工作台提示。\n'
            '\u2800\n**本批仅此一条通知。** 群内发版公告每天北京时间22:00至次日08:00静音。\n'
            '\u2800\n版本 a1b2c3d4，共1次提交。'
        )
        draft.write_text(message, encoding='utf-8')
        args = SimpleNamespace(operation='plan', config=self.profile, text_file=draft, expected_sha256=None,
                               batch_file=self.deployment_batch('2026-12-12T09:00:00+08:00',
                                                                ['foshan', 'guicheng', '51.8']))
        with patch.object(notify, 'load_config', return_value=config), patch.object(
            deployment, 'validate_send_time'
        ) as check_time, patch.object(
            notify, 'post_webhook', return_value={'status': 'wecom_ack', 'http_status': 200, 'errcode': 0}
        ) as post:
            preview = deployment.run(args)
            self.assertFalse(preview['sends_message'])
            self.assertEqual(preview['text'], message)
            post.assert_not_called()
            args.operation = 'send'
            with self.assertRaises(notify.NoticeError):
                deployment.run(args)
            args.expected_sha256 = preview['requestSHA256']
            self.assertTrue(deployment.run(args)['submitted'])
            self.assertFalse(deployment.run(args)['submitted'])
            args.operation = 'status'
            self.assertEqual(deployment.run(args)['status'], 'wecom_ack')
            post.assert_called_once()
            self.assertEqual(json.loads(post.call_args.args[1])['markdown']['content'], message)
            check_time.assert_called_once()

    def test_release_receipt_only_exports_confirmed_hezhou_webhook_evidence(self):
        config = {**self.config, 'repository': 'xiiiblue/hive-os', 'group': '照明智能运维系统'}
        delivery = 'hezhou:deploy:20261117:' + 'a' * 40 + ':b3537dcb-4a17-4782-8a04-67760b8b80cc:start'
        plan, _ = notify.plan_notification(config, delivery, '贺州开始公告', [])
        with self.assertRaisesRegex(notify.NoticeError, 'RELEASE_RECEIPT_NOT_CONFIRMED'):
            notify.release_receipt(config, delivery)
        with patch.object(notify, 'LIVE_TRANSPORTS_ENABLED', True):
            notify.send_notification(config, plan, lambda *_: {'status': 'wecom_ack', 'http_status': 200, 'errcode': 0})
        receipt = notify.release_receipt(config, delivery)
        self.assertEqual(receipt['requestSHA256'], plan['requestSHA256'])
        self.assertEqual(receipt['status'], 'wecom_ack')
        self.assertNotIn('webhook', receipt)
        self.assertNotIn('text', receipt)
        with self.assertRaisesRegex(notify.NoticeError, 'RELEASE_RECEIPT_ROUTE_INVALID'):
            notify.release_receipt(self.config, delivery)

    def test_markdown_keeps_layout_and_uses_verified_inline_mentions(self):
        text = '# 排查结果\n\n**尚未修复**\n\n> 保留真实换行\n\n`localStorage`'
        plan, _ = notify.plan_notification(self.config, 'example:markdown', text,
                                           ['示例成员乙', '示例成员甲'], message_format='markdown')
        self.assertEqual(json.loads(plan['request']), {'msgtype': 'markdown', 'markdown': {
            'content': '<@member-a> <@member-b>\n\n' + text}})
        self.assertNotIn('member-a', json.dumps(notify.public_result(plan, 'not_found')))
        self.assertEqual(notify.send_notification(self.config, plan, lambda *_: {'status': 'wecom_ack'})['status'], 'wecom_ack')
        again, _ = notify.plan_notification(self.config, 'example:markdown', text,
                                            ['示例成员乙', '示例成员甲'])
        self.assertEqual(again['request'], plan['request'])
        self.assertFalse(notify.send_notification(self.config, again, lambda *_: self.fail('must not resend'))['submitted'])
        with self.assertRaisesRegex(notify.NoticeError, 'DELIVERY_REQUEST_CONFLICT'):
            notify.plan_notification(self.config, 'example:markdown', text,
                                     ['示例成员乙', '示例成员甲'], message_format='text')

    def test_markdown_limit_includes_mentions_and_rejects_unverified_mentions(self):
        notify.message_payload('x' * 4096, [], 'markdown')
        for text, ids in [('x' * 4097, []), ('x' * 4096, ['member-a']),
                          ('<@unverified>', []), ('<@all>', []), ('正文', ['member><@all']), ('正文', ['all'])]:
            with self.assertRaises(notify.NoticeError):
                notify.message_payload(text, ids, 'markdown')
        plan, _ = notify.plan_notification(self.config, 'example:long', '字' * 1000, [], message_format='markdown')
        self.assertEqual(plan['message_format'], 'markdown')
        self.write(self.source, [{'name': '示例成员甲', 'userid': 'all'}])
        with self.assertRaisesRegex(notify.NoticeError, 'MEMBER_ID_INVALID'):
            notify.plan_notification(self.config, 'example:reserved-all', '正文', ['示例成员甲'])

    def test_old_text_record_without_format_is_not_replayed(self):
        plan = self.plan()
        notify.send_notification(self.config, plan, lambda *_: {'status': 'wecom_ack'})
        record = json.loads(plan['ledger_path'].read_text())
        record.pop('message_format')
        self.write(plan['ledger_path'], record)
        again, _ = notify.plan_notification(self.config, plan['deliveryId'], plan['text'], ['示例成员甲'])
        self.assertEqual(again['request'], plan['request'])
        self.assertFalse(notify.send_notification(self.config, again, lambda *_: self.fail('must not resend'))['submitted'])

    def test_new_notice_defaults_to_markdown(self):
        plan, _ = notify.plan_notification(self.config, 'example:new-default', '**新通知**', [])
        self.assertEqual(json.loads(plan['request']), {'msgtype': 'markdown', 'markdown': {'content': '**新通知**'}})

    def test_exact_payload_and_local_cache_avoid_second_source_lookup(self):
        plan = self.plan()
        self.assertEqual(json.loads(plan['request']), {'msgtype': 'text', 'text': {
            'content': '第一段\n\n第二段', 'mentioned_list': ['member-a']}})
        self.assertEqual(plan['cache'], 'source')
        self.source.unlink()
        again = self.plan()
        self.assertEqual(again['cache'], 'cache')
        self.assertEqual(again['requestSHA256'], plan['requestSHA256'])
        self.assertNotIn('member-a', json.dumps(notify.public_result(plan, 'not_found')))

    def test_duplicate_names_are_deduplicated_and_all_is_forbidden(self):
        plan = self.plan(names=('示例成员乙', '示例成员甲', '示例成员甲'))
        self.assertEqual(json.loads(plan['request'])['text']['mentioned_list'], ['member-a', 'member-b'])
        for name in ['@all', '@示例成员甲', '']:
            with self.assertRaises(notify.NoticeError): self.plan(names=(name,))
        self.write(self.source, [{'name': '示例成员甲', 'userid': '@all'}])
        with self.assertRaises(notify.NoticeError):
            notify.resolve_members(self.config, ['示例成员甲'], refresh=True)

    def test_ambiguous_or_unknown_names_refuse_before_any_message(self):
        self.write(self.source, [{'name': '示例成员甲', 'userid': 'a'}, {'name': '示例成员甲', 'userid': 'b'}])
        for name in ['示例成员甲', '不存在的示例成员']:
            with self.assertRaisesRegex(notify.NoticeError, 'MEMBER_NOT_UNIQUE'): self.plan(names=(name,))

    def test_no_mention_needs_no_directory(self):
        self.source.unlink()
        self.assertEqual(json.loads(self.plan(names=())['request']), {'msgtype': 'text', 'text': {'content': '第一段\n\n第二段'}})

    def test_cache_is_bound_to_group_webhook_and_source_and_expires(self):
        self.plan()
        for replacement in [{'group': '其他示例群'}, {'targetSHA256': '0'*64},
                            {'directory': {'path': str(self.root/'other.json')}}]:
            with self.assertRaisesRegex(notify.NoticeError, 'MEMBER_CACHE_MISS_OFFLINE'):
                notify.resolve_members({**self.config, **replacement}, ['示例成员甲'], offline=True)
        with self.assertRaisesRegex(notify.NoticeError, 'MEMBER_CACHE_MISS_OFFLINE'):
            notify.resolve_members(self.config, ['示例成员甲'], now=time.time()+86401, offline=True)
        self.write(self.source, [{'name': '示例成员甲', 'userid': 'member-new'}])
        selected, _ = notify.resolve_members(self.config, ['示例成员甲'], refresh=True)
        self.assertEqual(selected[0]['userid'], 'member-new')

    def test_unknown_and_rejected_and_success_never_resubmit(self):
        for status in ['wecom_ack', 'unknown', 'rejected']:
            plan = self.plan(delivery='example:'+status)
            calls = []
            def sender(url, body):
                calls.append(body)
                _, saved = notify.find_record(self.config, plan['deliveryId'])
                self.assertEqual(saved['status'], 'unknown')
                self.assertEqual(saved['requestSHA256'], notify.digest(body))
                return {'status': status, 'errcode': 0 if status == 'wecom_ack' else 1}
            self.assertTrue(notify.send_notification(self.config, plan, sender)['submitted'])
            self.assertFalse(notify.send_notification(self.config, plan, sender)['submitted'])
            self.assertEqual(len(calls), 1)
            with self.assertRaisesRegex(notify.NoticeError, 'DELIVERY_REQUEST_CONFLICT'):
                self.plan(text='新正文', delivery=plan['deliveryId'])
            with self.assertRaisesRegex(notify.NoticeError, 'DELIVERY_REQUEST_CONFLICT'):
                self.plan(names=('示例成员乙',), delivery=plan['deliveryId'])

    def test_timeout_exception_stays_unknown_and_hides_secrets(self):
        plan = self.plan()
        def failing(url, body): raise TimeoutError(url+' member-a')
        result = notify.send_notification(self.config, plan, failing)
        self.assertEqual(result['status'], 'unknown')
        self.assertNotIn('example-key-', json.dumps(result))
        self.assertNotIn('member-a', json.dumps(result))
        _, record = notify.find_record(self.config, plan['deliveryId'])
        self.assertEqual(record['status'], 'unknown')
        with patch.object(notify, 'post_webhook', side_effect=AssertionError('must not send')):
            self.assertFalse(notify.send_notification(self.config, plan)['submitted'])

    def test_concurrent_submit_invokes_sender_once(self):
        plan = self.plan()
        calls = []
        lock = threading.Lock()
        def sender(url, body):
            with lock: calls.append(body)
            time.sleep(0.04)
            return {'status': 'wecom_ack'}
        def send():
            try: return notify.send_notification(self.config, plan, sender)
            except notify.NoticeError: return {'status': 'blocked_while_first_record_is_written'}
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: send(), range(8)))
        self.assertEqual(len(calls), 1)
        self.assertEqual(sum(bool(r.get('submitted')) for r in results), 1)
        self.assertEqual(notify.find_record(self.config, plan['deliveryId'])[1]['status'], 'wecom_ack')

    def test_existing_manual_receipt_is_used_without_creating_new_ledger(self):
        plan = self.plan()
        record = {k: plan[k] for k in ['deliveryId', 'repository', 'targetSHA256', 'requestSHA256']}
        record['status'] = 'wecom_ack'
        self.write(plan['ledger_path'].parent/'older-human-readable-name.json', record)
        _, prior = notify.plan_notification(self.config, plan['deliveryId'], plan['text'], ['示例成员甲'])
        self.assertEqual(prior['status'], 'wecom_ack')
        with patch.object(notify, 'post_webhook', side_effect=AssertionError('must not send')):
            self.assertFalse(notify.send_notification(self.config, plan)['submitted'])
        self.assertFalse(plan['ledger_path'].exists())

    def test_existing_receipt_with_group_cannot_be_reported_under_different_group(self):
        plan = self.plan(names=())
        notify.send_notification(self.config, plan, lambda *_: {'status': 'wecom_ack'})
        changed = {**self.config, 'group': '其他示例群'}
        with self.assertRaisesRegex(notify.NoticeError, 'DELIVERY_REQUEST_CONFLICT'):
            notify.notification_status(changed, plan['deliveryId'])
        with self.assertRaisesRegex(notify.NoticeError, 'DELIVERY_REQUEST_CONFLICT'):
            notify.plan_notification(changed, plan['deliveryId'], plan['text'])
        with self.assertRaisesRegex(notify.NoticeError, 'DELIVERY_REQUEST_CONFLICT'):
            notify.send_notification(changed, {**plan, 'group': changed['group']},
                                     lambda *_: self.fail('不能向其他群发送'))

    def test_status_does_not_resolve_members_or_call_webhook(self):
        plan = self.plan()
        notify.send_notification(self.config, plan, lambda *_: {'status': 'wecom_ack'})
        self.source.unlink()
        with patch.object(notify, 'resolve_members', side_effect=AssertionError('no lookup')):
            with patch.object(notify, 'post_webhook', side_effect=AssertionError('no HTTP')):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    status = notify.main(['status', '--config', str(self.profile), '--delivery-id', plan['deliveryId']])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output.getvalue())['status'], 'wecom_ack')

    def test_plan_is_offline_after_cache_and_never_sends(self):
        self.plan()
        text = self.root/'message.txt';text.write_text('已审核\n\n保留空行\n')
        with patch.object(notify, 'post_webhook', side_effect=AssertionError('no HTTP')):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                status = notify.main(['plan', '--config', str(self.profile), '--delivery-id', 'example:plan',
                                      '--text-file', str(text), '--mention', '示例成员甲', '--offline'])
        self.assertEqual(status, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result['text'], text.read_text())
        self.assertFalse(result['sends_message'])
        self.assertEqual(result['cache'], 'cache')
        self.assertFalse(notify.find_record(self.config, 'example:plan')[0].exists())

    @patch.object(notify, 'LIVE_TRANSPORTS_ENABLED', True)
    def test_changed_approved_hash_refuses_before_sending(self):
        text = self.root/'message.txt';text.write_text('变更后的正文')
        for expected in ('0'*64, ''):
            with self.subTest(expected=expected):
                with patch.object(notify, 'post_webhook') as sender, contextlib.redirect_stderr(io.StringIO()) as error:
                    status = notify.main(['send', '--config', str(self.profile), '--delivery-id', 'example:changed',
                                          '--text-file', str(text), '--expected-sha256', expected])
                self.assertEqual(status, 2)
                self.assertEqual(json.loads(error.getvalue())['error'], 'APPROVED_REQUEST_CHANGED')
                sender.assert_not_called()
                self.assertEqual(notify.notification_status(self.config, 'example:changed')['status'], 'not_found')

    def test_bad_permissions_symlinks_and_invalid_webhooks_are_rejected(self):
        self.profile.chmod(0o644)
        with self.assertRaises(notify.NoticeError): notify.load_config(self.profile)
        self.profile.chmod(0o600)
        link=self.root/'link.json';link.symlink_to(self.profile)
        with self.assertRaises(notify.NoticeError): notify.load_config(link)
        for url in ['http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=example-key-0123456789',
                    'https://example.invalid/cgi-bin/webhook/send?key=example-key-0123456789',
                    'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=example-key-0123456789&key=another-example-key']:
            self.write(self.webhook, {'transport': 'wecom_webhook', 'repository': 'example/project', 'webhook': url})
            with self.assertRaises(notify.NoticeError): notify.load_config(self.profile)

    def test_corrupt_or_duplicate_ledger_refuses_without_sending(self):
        plan=self.plan();self.write(plan['ledger_path'], {'deliveryId': plan['deliveryId'], 'status': 'unknown'})
        with self.assertRaisesRegex(notify.NoticeError, 'DELIVERY_REQUEST_CONFLICT'): self.plan()
        self.write(plan['ledger_path'].parent/'duplicate.json', {'deliveryId': plan['deliveryId']})
        with self.assertRaisesRegex(notify.NoticeError, 'DUPLICATE_LEDGER_RECORD'):
            notify.find_record(self.config, plan['deliveryId'])

    def test_double_escaped_newlines_and_oversized_text_refuse(self):
        for text in ['', 'x'*2049, '第一段\\n\\n第二段', 'x\0y']:
            with self.assertRaises(notify.NoticeError): self.plan(text=text)

    @patch.object(notify, 'LIVE_TRANSPORTS_ENABLED', True)
    def test_remote_directory_uses_fixed_program_and_only_requests_exact_names(self):
        directory={'ssh_host': 'example-host', 'path': '~/private/contacts.json'}
        result = type('Result', (), {'stdout': notify.encoded({'members': [{'name': '示例成员甲', 'userid': 'opaque-member-a'}], 'source_sha256': 'a'*64})})()
        with patch.object(notify.subprocess, 'run', return_value=result) as run:
            selected, _ = notify.fetch_remote_members(directory, ['示例成员甲'])
        self.assertEqual(selected[0]['userid'], 'opaque-member-a')
        args, kwargs=run.call_args
        self.assertEqual(args[0][:6], ['ssh','-o','BatchMode=yes','-o','ConnectTimeout=8','example-host'])
        self.assertEqual(json.loads(kwargs['input']), {'path':directory['path'],'names':['示例成员甲']})
        self.assertNotIn('示例成员甲', args[0][-1])

    def test_prepared_payload_or_target_cannot_change_before_submission(self):
        for field, value in [('request', notify.encoded({'msgtype':'text','text':{'content':'替换正文'}})),
                             ('mentioned_list', ['different-member']), ('repository', 'other/project'),
                             ('group', '另一示例群'), ('requestSHA256', '0'*64)]:
            plan = self.plan()
            plan[field] = value
            with self.assertRaisesRegex(notify.NoticeError, 'PREPARED_REQUEST_CHANGED'):
                notify.send_notification(self.config, plan, lambda *_: self.fail('must not send'))
        plan = self.plan()
        with self.assertRaisesRegex(notify.NoticeError, 'PREPARED_REQUEST_CHANGED'):
            notify.send_notification({**self.config,'webhook':self.config['webhook']+'-changed'}, plan,
                                     lambda *_: self.fail('must not send'))

    def test_public_reference_refuses_live_send_before_loading_credentials(self):
        with patch.object(notify, 'LIVE_TRANSPORTS_ENABLED', False):
            with contextlib.redirect_stderr(io.StringIO()) as error:
                status = notify.main(['send','--config',str(self.root/'absent.json'),'--delivery-id','example:public'])
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(error.getvalue())['error'], 'PUBLIC_REFERENCE_OFFLINE_ONLY')

    @patch.object(notify, 'LIVE_TRANSPORTS_ENABLED', True)
    def test_explicit_http_error_is_rejected_but_redirect_stays_unknown(self):
        for status, code, expected in [(400,40058,'rejected'),(200,0,'wecom_ack'),(200,1,'rejected'),
                                       (302,1,'unknown'),(500,0,'unknown'),(400,False,'unknown')]:
            from urllib.error import HTTPError
            if status != 200:
                result = HTTPError('https://example.invalid',status,'safe',{},io.BytesIO(notify.encoded({'errcode':code})))
                opener = type('Opener', (), {'open':lambda self,*a,**k: (_ for _ in ()).throw(result)})()
            else:
                class Response(io.BytesIO):
                    pass
                result=Response(notify.encoded({'errcode':code}));result.status=status
                opener=type('Opener', (), {'open':lambda self,*a,**k:result})()
            with patch.object(notify.urllib.request,'build_opener',return_value=opener):
                self.assertEqual(notify.post_webhook(self.config['webhook'],b'{}')['status'], expected)

    def test_blank_or_invisible_member_ids_are_not_sent_or_trimmed(self):
        for value in [' ', ' @all', 'member-a ', 'member a', 'member\t-a', 'member\x7f-a', 'member\u200b-a']:
            self.write(self.source,[{'name':'示例成员甲','userid':value}])
            with self.assertRaisesRegex(notify.NoticeError, 'MEMBER_ID_INVALID'):
                notify.resolve_members(self.config,['示例成员甲'],refresh=True)

    def test_status_with_no_ledger_is_read_only(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            status=notify.main(['status','--config',str(self.profile),'--delivery-id','example:missing'])
        self.assertEqual(status,0)
        self.assertEqual(json.loads(output.getvalue())['status'],'not_found')
        self.assertFalse((self.root/'ledger').exists())
        self.assertFalse((self.root/'cache').exists())


if __name__ == '__main__':
    unittest.main()
