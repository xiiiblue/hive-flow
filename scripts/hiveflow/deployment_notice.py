#!/usr/bin/env python3
"""按HiveOS发布批次预览、发送一次或查询企微公告。"""
import argparse
from datetime import datetime, time
import json
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

import wecom_notify as notify


SHANGHAI = ZoneInfo('Asia/Shanghai')
DEVELOPMENT = {'51.8', '70.16', '50.220'}
SITES = {'foshan', 'guicheng', 'hezhou', 'liaocheng'}
BATCH_ID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')


def within_notice_hours(local_time):
    return time(8) <= local_time.time() < time(22)


def load_batch(batch_file):
    data = json.loads(batch_file.read_bytes())
    batch_id = data['batch_id']
    environments = data['environments']
    starts_at = datetime.fromisoformat(data['starts_at'])
    if (not BATCH_ID.fullmatch(batch_id) or starts_at.utcoffset() is None
            or not isinstance(environments, list) or not environments
            or not all(isinstance(item, str) and item in DEVELOPMENT | SITES for item in environments)
            or len(environments) != len(set(environments))):
        raise notify.NoticeError('发布批次需要唯一编号、带时区的开始时间及完整环境清单')
    starts_at = starts_at.astimezone(SHANGHAI)
    reason = None
    if not SITES.intersection(environments):
        reason = 'development_only'
    elif not within_notice_hours(starts_at):
        reason = 'silent_hours'
    return starts_at, {'deliveryId': f'deploy:batch:{batch_id}', 'environments': environments,
                       'starts_at': starts_at.isoformat(), 'required': reason is None, 'silent_reason': reason}


def validate_send_time(starts_at, now):
    if not (now.date() == starts_at.date() and within_notice_hours(now) and now < starts_at):
        raise notify.NoticeError('公告只能在当天通知时段且在批次开始前发送')


def flow_notice(batch_file, now):
    # 已开始的批次沿用首条切换记录，即使后续环境跨越静音边界也不补发。
    data = json.loads(batch_file.read_bytes())
    if data.get('flow') != 1:
        return None
    journal = batch_file.parent / 'flow'
    initial = json.loads((journal / '000000.json').read_bytes())
    if initial.get('event') != 'init' or initial.get('batch') != data:
        raise notify.NoticeError('公告与原始批次不符')
    entries = [json.loads(path.read_bytes()) for path in sorted(journal.glob('*.json'))]
    for index, event in enumerate(entries):
        if event.get('event') != 'switch':
            continue
        if event.get('notice') == 'wecom_ack':
            return 'wecom_ack'
        if event.get('notice') != 'silent':
            raise notify.NoticeError('首轮切换公告状态不明')
        # 与release-progress.switches一致。仅在整组首条回执均明确拒绝时重新判断时段。
        for site in event.get('sites') or [event]:
            name, request = site.get('environment'), site.get('request')
            reply = next((row for row in entries[index + 1:] if row.get('environment') == name), {})
            if not (name and request and reply.get('event') == 'returned'
                    and reply.get('exit') == 75 and reply.get('refused') == request):
                return 'silent'
    if data.get('fixed_window') and now < datetime.fromisoformat(data['starts_at']):
        return None
    return 'pending' if within_notice_hours(now) else 'quiet'


def run(args):
    starts_at, batch = load_batch(args.batch_file)
    if batch['silent_reason'] == 'development_only':
        return {**batch, 'status': 'silent'}
    mode = flow_notice(args.batch_file, datetime.now(SHANGHAI))
    if mode in ('pending', 'wecom_ack'):
        batch.update(required=True, silent_reason=None)
    if mode == 'silent':
        batch.update(required=False, silent_reason='silent_hours')
    if mode in (None, 'silent') and not batch['required']:
        return {**batch, 'status': 'silent'}
    if args.operation == 'plan' and not args.text_file and mode not in ('quiet', 'wecom_ack'):
        return batch
    config = notify.load_config(args.config)
    if (config['repository'], config['group'], config['transport']) != (
            'xiiiblue/hive-os', '照明智能运维系统', 'wecom_webhook'):
        raise notify.NoticeError('发布公告需要照明智能运维系统群的Webhook配置')
    delivery_id = batch['deliveryId']
    if mode == 'quiet':
        # 已受理、拒绝或结果不明时不能以静音覆盖原账。
        prior = notify.notification_status(config, delivery_id)
        if prior['status'] != 'not_found':
            return {**batch, **prior, 'required': True, 'silent_reason': None}
        return {**batch, 'status': 'silent', 'required': False, 'silent_reason': 'silent_hours'}
    if args.operation == 'status' or mode == 'wecom_ack':
        return {**batch, **notify.notification_status(config, delivery_id)}
    if not args.text_file:
        raise notify.NoticeError('发布公告缺少正文文件')
    text = args.text_file.read_bytes().decode('utf-8')
    plan, prior = notify.plan_notification(config, delivery_id, text, offline=True, message_format='markdown')
    if args.operation == 'plan':
        return {**batch, **notify.public_result(plan, prior['status'] if prior else 'not_found'),
                'text': text, 'text_bytes': len(text.encode()), 'sends_message': False}
    if not args.expected_sha256 or args.expected_sha256 != plan['requestSHA256']:
        raise notify.NoticeError('发送需要此次已核对预览的正文摘要')
    # 查账和审核已发送的批次不受时段限制。首次写入才检查现场时钟。
    if not prior:
        now = datetime.now(SHANGHAI)
        if mode == 'pending':
            if flow_notice(args.batch_file, now) != 'pending':
                raise notify.NoticeError('切换已开始或公告时段变化，请先查原账')
        else:
            validate_send_time(starts_at, now)
    return {**batch, **notify.send_notification(config, plan)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['plan', 'send', 'status'])
    parser.add_argument('--batch-file', required=True, type=Path)
    parser.add_argument('--config', default=notify.DEFAULT_CONFIG)
    parser.add_argument('--text-file', type=Path)
    parser.add_argument('--expected-sha256')
    try:
        args = parser.parse_args(argv)
        result = run(args)
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result.get('status') in {'unknown', 'rejected'} else 0
    except notify.NoticeError as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), file=sys.stderr)
    except (KeyError, OSError, TypeError, ValueError):
        print(json.dumps({'error': '发布批次文件或公告正文无效'}, ensure_ascii=False), file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
