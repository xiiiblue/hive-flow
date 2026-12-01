#!/usr/bin/env python3
"""固定受众企微通知：plan预览，send提交一次，status只读本地收据。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
import queenbee_transport

LIVE_TRANSPORTS_ENABLED = False
DEFAULT_CONFIG = '~/.config/hive-os/wecom-notify.json'
RECEIPT_ENV = 'HERMES_SESSION_HIVEFLOW_RECEIPT'
RECEIPT_PREFIX = 'hiveflow-receipt:'
RECEIPT_STAGES = ('registration', 'adopted', 'deferred', 'declined', 'pr-review', 'delivered', 'blocked')


class NoticeError(Exception):
    """异常只携带固定错误码，避免输出Webhook、成员ID或底层网络原文。"""


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode()).hexdigest()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def private_dir(path, create=True):
    path = Path(path).expanduser()
    if create:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise NoticeError('PRIVATE_DIRECTORY_INVALID')
    return path


def private_json(path):
    path = Path(path).expanduser()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise NoticeError('PRIVATE_FILE_INVALID')
            return json.loads(file.read())
    except (OSError, ValueError):
        raise NoticeError('PRIVATE_FILE_UNREADABLE') from None


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as file:
        file.write(encoded(value))
        file.flush()
        os.fsync(file.fileno())
    sync_dir(path.parent)


def replace_json(path, value):
    temporary = path.with_name(path.name + '.' + os.urandom(8).hex() + '.tmp')
    write_new(temporary, value)
    os.replace(temporary, path)
    sync_dir(path.parent)


def publish_new_record(path, value):
    # Publish a complete reservation exclusively. Readers must never see a half-written unknown.
    temporary = path.with_name(path.name + '.' + os.urandom(8).hex() + '.tmp')
    write_new(temporary, value)
    try:
        os.link(temporary, path)
        sync_dir(path.parent)
    finally:
        temporary.unlink()


def load_config(path=DEFAULT_CONFIG):
    config = private_json(path)
    required = {'repository', 'group', 'directory', 'ledger_dir', 'cache_dir'}
    if (not isinstance(config, dict) or set(config) - required - {'webhook_config', 'transport_config', 'cache_ttl_seconds', 'receipt_route'}
            or not required <= config.keys() or len({'webhook_config', 'transport_config'} & config.keys()) != 1):
        raise NoticeError('PROFILE_INVALID')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', config['repository']) or not config['group'].strip():
        raise NoticeError('PROFILE_TARGET_INVALID')
    source = private_json(config.get('transport_config', config.get('webhook_config')))
    if source.get('transport') not in {'wecom_webhook', 'queenbee'} or source.get('repository') != config['repository']:
        raise NoticeError('WEBHOOK_PROJECT_MISMATCH')
    if source['transport'] == 'queenbee':
        try:
            queenbee_transport.validate_config(source)
        except ValueError:
            raise NoticeError('QUEENBEE_CONFIG_INVALID') from None
        if source['group'] != config['group']:
            raise NoticeError('QUEENBEE_GROUP_MISMATCH')
    route = config.get('receipt_route')
    if 'receipt_route' in config and (
            source['transport'] != 'wecom_webhook' or not isinstance(route, dict)
            or route.keys() != {'bot_id', 'chat_id'}
            or not all(valid_member_id(value) for value in route.values())):
        raise NoticeError('RECEIPT_ROUTE_INVALID')
    webhook = source.get('webhook', '')
    try:
        url = urllib.parse.urlsplit(webhook)
        query = urllib.parse.parse_qs(url.query, strict_parsing=True)
        valid = (url.scheme == 'https' and url.netloc == 'qyapi.weixin.qq.com'
                 and url.path == '/cgi-bin/webhook/send' and not url.fragment
                 and list(query) == ['key'] and len(query['key']) == 1
                 and re.fullmatch(r'[A-Za-z0-9-]{16,128}', query['key'][0]))
    except ValueError:
        valid = False
    if source['transport'] == 'wecom_webhook' and not valid:
        raise NoticeError('WEBHOOK_TARGET_INVALID')
    directory = config['directory']
    if (not isinstance(directory, dict) or set(directory) - {'path', 'ssh_host'} or not directory.get('path')
            or not directory['path'].startswith(('/', '~/'))):
        raise NoticeError('MEMBER_SOURCE_INVALID')
    if 'ssh_host' in directory and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{0,199}', directory['ssh_host']):
        raise NoticeError('MEMBER_SSH_HOST_INVALID')
    ttl = config.get('cache_ttl_seconds', 86400)
    if type(ttl) is not int or not 1 <= ttl <= 604800:
        raise NoticeError('MEMBER_CACHE_TTL_INVALID')
    return {**config, 'transport': source['transport'], 'transport_settings': source, 'webhook': webhook,
            'targetSHA256': queenbee_transport.target_fingerprint(source) if source['transport'] == 'queenbee' else digest(webhook),
            'cache_ttl_seconds': ttl}


def valid_member_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 256 and not value.startswith('@')
            and not any(c.isspace() or unicodedata.category(c).startswith('C') for c in value))


def match_members(rows, names):
    if not isinstance(rows, list):
        raise NoticeError('MEMBER_DIRECTORY_INVALID')
    selected = []
    for name in names:
        found = [row for row in rows if isinstance(row, dict) and row.get('name') == name]
        if len(found) != 1:
            raise NoticeError('MEMBER_NOT_UNIQUE')
        userid = found[0].get('userid')
        if not valid_member_id(userid):
            raise NoticeError('MEMBER_ID_INVALID')
        selected.append({'name': name, 'userid': userid})
    return selected


def fetch_remote_members(directory, names):
    if not LIVE_TRANSPORTS_ENABLED:
        raise NoticeError('PUBLIC_REFERENCE_OFFLINE_ONLY')
    # 固定远端程序仅输出请求姓名的匹配行，不下载整份通讯录，不执行配置中的命令。
    program = '''import sys,json,hashlib
from pathlib import Path
q=json.load(sys.stdin)
b=Path(q['path']).expanduser().read_bytes();rows=json.loads(b)
assert isinstance(rows,list)
result=[]
for name in q['names']:
 matches=[{'name':r.get('name'),'userid':r.get('userid')} for r in rows if isinstance(r,dict) and r.get('name')==name]
 result.extend(matches)
print(json.dumps({'members':result,'source_sha256':hashlib.sha256(b).hexdigest()},ensure_ascii=False))
'''
    try:
        result = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                                 directory['ssh_host'], 'python3 -c ' + shlex.quote(program)],
                                input=encoded({'path': directory['path'], 'names': names}),
                                capture_output=True, timeout=15, check=True)
        if len(result.stdout) > 65536:
            raise NoticeError('MEMBER_SOURCE_TOO_LARGE')
        parsed = json.loads(result.stdout)
        return match_members(parsed['members'], names), parsed['source_sha256']
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        raise NoticeError('MEMBER_SOURCE_UNAVAILABLE') from None


def resolve_members(config, names, refresh=False, offline=False, now=None):
    names = sorted(set(names))
    if len(names) > 100 or any(not isinstance(name, str) or not name.strip() or name.startswith('@') or len(name) > 128 for name in names):
        raise NoticeError('MEMBER_NAME_INVALID')
    if not names:
        return [], 'not_needed'
    now = time.time() if now is None else now
    root = private_dir(config['cache_dir'])
    route = digest(encoded({'repository': config['repository'], 'group': config['group'],
                            'target': config['targetSHA256'], 'directory': config['directory']}))
    cached, missing = {}, []
    for name in names:
        file = root / (digest(route + '\n' + name) + '.json')
        if file.exists() or file.is_symlink():
            item = private_json(file)
            if (not refresh and item.get('route') == route and item.get('name') == name
                    and re.fullmatch(r'[a-f0-9]{64}', str(item.get('source_sha256', '')))
                    and type(item.get('cached_at')) in (int, float)
                    and 0 <= now - item['cached_at'] < config['cache_ttl_seconds']):
                cached[name] = match_members([item], [name])[0]
                continue
        missing.append(name)
    if not missing:
        return [cached[name] for name in names], 'cache'
    if offline:
        raise NoticeError('MEMBER_CACHE_MISS_OFFLINE')
    if config['directory'].get('ssh_host'):
        selected, source_sha = fetch_remote_members(config['directory'], missing)
    else:
        source = Path(config['directory']['path']).expanduser()
        try:
            raw = source.read_bytes()
            selected, source_sha = match_members(json.loads(raw), missing), digest(raw)
        except (OSError, ValueError):
            raise NoticeError('MEMBER_SOURCE_UNAVAILABLE') from None
    if not re.fullmatch(r'[a-f0-9]{64}', source_sha):
        raise NoticeError('MEMBER_SOURCE_DIGEST_INVALID')
    for item in selected:
        cache = {**item, 'route': route, 'source_sha256': source_sha, 'cached_at': now}
        replace_json(root / (digest(route + '\n' + item['name']) + '.json'), cache)
        cached[item['name']] = item
    return [cached[name] for name in names], 'source'


def validate_delivery_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9:_-]{1,200}', value):
        raise NoticeError('DELIVERY_ID_INVALID')


def ledger_records(root):
    if not root.exists() and not root.is_symlink():
        return
    for path in private_dir(root, create=False).glob('*.json'):
        record = private_json(path)
        if not isinstance(record, dict):
            raise NoticeError('LEDGER_INVALID')
        yield path, record


def find_record(config, delivery_id):
    validate_delivery_id(delivery_id)
    root = Path(config['ledger_dir']).expanduser()
    # 同时识别既有人工通知账，不因换成新工具而另建空账重放。
    matches = [(path, record) for path, record in ledger_records(root)
               if record.get('deliveryId', record.get('delivery_id')) == delivery_id]
    if len(matches) > 1:
        raise NoticeError('DUPLICATE_LEDGER_RECORD')
    return matches[0] if matches else (root / (digest(delivery_id) + '.json'), None)


def check_record_target(config, record):
    # 旧人工回执可能没有群名，仍按原Webhook指纹认领。
    if (record.get('repository') != config['repository'] or record.get('targetSHA256') != config['targetSHA256']
            or ('group' in record and record['group'] != config['group'])):
        raise NoticeError('DELIVERY_REQUEST_CONFLICT')
    if record.get('status') not in {'wecom_ack', 'unknown', 'rejected'}:
        raise NoticeError('LEDGER_STATUS_INVALID')


def receipt_context(config):
    route = config.get('receipt_route')
    scope = os.environ.get(RECEIPT_ENV, '')
    if not route or config.get('transport') != 'wecom_webhook' or not re.fullmatch(r'[a-f0-9]{64}\.[a-f0-9]{64}', scope):
        raise NoticeError('RECEIPT_SOURCE_UNAVAILABLE')
    route_sha, source_sha = scope.split('.')
    if route_sha != digest(encoded([route['bot_id'], route['chat_id']])):
        raise NoticeError('RECEIPT_ROUTE_MISMATCH')
    return route_sha, source_sha


def receipt_metadata(config, issue, stage, receipt_only):
    route_sha, source_sha = receipt_context(config)
    if type(issue) is not int or issue < 1 or stage not in RECEIPT_STAGES or type(receipt_only) is not bool:
        raise NoticeError('RECEIPT_SCOPE_INVALID')
    return {'routeSHA256': route_sha, 'sourceSHA256': source_sha, 'issue': issue,
            'stage': stage, 'receiptOnly': receipt_only}


def receipt_delivery_id(config, receipt):
    identity = [config['repository'], receipt['routeSHA256'], receipt['issue'], receipt['stage']]
    return RECEIPT_PREFIX + digest(encoded(identity))


def validate_receipt(config, delivery_id, receipt):
    if not delivery_id.startswith(RECEIPT_PREFIX) and receipt is None:
        return
    if (not isinstance(receipt, dict)
            or receipt != receipt_metadata(config, receipt.get('issue'), receipt.get('stage'), receipt.get('receiptOnly'))
            or delivery_id != receipt_delivery_id(config, receipt)):
        raise NoticeError('RECEIPT_SCOPE_INVALID')


def receipt_status(config):
    route_sha, source_sha = receipt_context(config)
    records = []
    for _, record in ledger_records(Path(config['ledger_dir']).expanduser()):
        receipt = record.get('receipt')
        if (record.get('repository') == config['repository'] and isinstance(receipt, dict)
                and receipt.get('routeSHA256') == route_sha and receipt.get('sourceSHA256') == source_sha):
            records.append((record, receipt))
    if not records:
        return {'status': 'not_found'}
    if len(records) != 1:
        raise NoticeError('RECEIPT_SOURCE_AMBIGUOUS')
    record, receipt = records[0]
    delivery_id = record.get('deliveryId')
    validate_delivery_id(delivery_id)
    validate_receipt(config, delivery_id, receipt)
    if (record.get('group') != config['group'] or record.get('targetSHA256') != config['targetSHA256']
            or record.get('transport', 'wecom_webhook') != 'wecom_webhook'
            or any(not re.fullmatch(r'[a-f0-9]{64}', str(record.get(key, '')))
                   for key in ('textSHA256', 'requestSHA256'))):
        raise NoticeError('DELIVERY_REQUEST_CONFLICT')
    status = record.get('status')
    if status == 'wecom_ack' and (
            record.get('http_status') != 200 or type(record.get('errcode')) is not int or record['errcode'] != 0):
        status = 'unknown'
    if status not in {'wecom_ack', 'rejected', 'unknown'}:
        raise NoticeError('LEDGER_STATUS_INVALID')
    return {'status': status, 'receiptOnly': receipt['receiptOnly'], 'textSHA256': record['textSHA256']}


def message_payload(text, member_ids, message_format):
    if message_format not in {'text', 'markdown'}:
        raise NoticeError('MESSAGE_FORMAT_INVALID')
    if not isinstance(text, str) or not text.strip():
        raise NoticeError('TEXT_SIZE_INVALID')
    if '\\n' in text or '\x00' in text:
        raise NoticeError('TEXT_ESCAPING_INVALID')
    if '<@' in text:
        raise NoticeError('INLINE_MENTION_FORBIDDEN')
    ids = sorted(set(member_ids))
    if any(not valid_member_id(value) or any(c in value for c in '<>') for value in ids):
        raise NoticeError('MEMBER_ID_INVALID')
    if message_format == 'markdown' and 'all' in ids:
        raise NoticeError('MEMBER_ID_INVALID')
    content = text
    details = {'content': content}
    if message_format == 'markdown' and ids:
        content = ' '.join('<@' + value + '>' for value in ids) + '\n\n' + text
        details['content'] = content
    elif ids:
        details['mentioned_list'] = ids
    if len(content.encode()) > (4096 if message_format == 'markdown' else 2048):
        raise NoticeError('TEXT_SIZE_INVALID')
    return {'msgtype': message_format, message_format: details}


def prepared_payload(config, text, member_ids, names, message_format):
    if config.get('transport') != 'queenbee':
        return message_payload(text, member_ids, message_format)
    if message_format != 'markdown':
        raise NoticeError('QUEENBEE_MARKDOWN_REQUIRED')
    prefix = '、'.join(names) + '，\n\n' if names else ''
    return message_payload(prefix + text, [], 'markdown')


def plan_notification(config, delivery_id, text, names=(), refresh=False, offline=False, message_format=None,
                      *, receipt=None):
    validate_delivery_id(delivery_id)
    validate_receipt(config, delivery_id, receipt)
    if config.get('transport') == 'queenbee' and len(delivery_id) > 128:
        raise NoticeError('DELIVERY_ID_INVALID')
    path, prior = find_record(config, delivery_id)
    if prior:
        check_record_target(config, prior)
    # 旧编号沿用原格式及摘要，切换格式不能触发重放。
    if message_format is None:
        message_format = prior.get('message_format', 'text') if prior else 'markdown'
    message_payload(text, [], message_format)
    members, cache = resolve_members(config, names, refresh=refresh, offline=offline)
    member_ids = sorted({member['userid'] for member in members})
    recipient_names = sorted({m['name'] for m in members})
    request = encoded(prepared_payload(config, text, member_ids, recipient_names, message_format))
    plan = {'deliveryId': delivery_id, 'repository': config['repository'], 'group': config['group'],
            'targetSHA256': config['targetSHA256'], 'textSHA256': digest(text),
            'requestSHA256': digest(request), 'recipient_names': recipient_names,
            'mentioned_list': member_ids, 'message_format': message_format, 'cache': cache, 'text': text,
            'request': request, 'ledger_path': path}
    if receipt is not None:
        plan['receipt'] = receipt
    if config.get('transport') == 'queenbee':
        plan['reminder_mode'] = 'name_only'
    if prior:
        if prior.get('requestSHA256') != plan['requestSHA256'] or prior.get('receipt') != receipt:
            raise NoticeError('DELIVERY_REQUEST_CONFLICT')
    return plan, prior


def post_webhook(url, body):
    if not LIVE_TRANSPORTS_ENABLED:
        raise NoticeError('PUBLIC_REFERENCE_OFFLINE_ONLY')
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(NoRedirect())
    request = urllib.request.Request(url, data=body, method='POST', headers={'Content-Type': 'application/json'})
    try:
        response = opener.open(request, timeout=10)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        raw = response.read(4097)
        if len(raw) > 4096:
            return {'status': 'unknown'}
        reply = json.loads(raw)
        code = reply.get('errcode')
        status = response.status
        if type(code) is not int:
            return {'status': 'unknown'}
        accepted = status == 200 and code == 0
        rejected = code != 0 and (status == 200 or 400 <= status <= 599)
        return {'status': 'wecom_ack' if accepted else 'rejected' if rejected else 'unknown',
                'http_status': status, 'errcode': code}


def validate_plan(config, plan):
    try:
        request = plan['request']
        payload = json.loads(request)
        expected = prepared_payload(config, plan['text'], plan['mentioned_list'], plan['recipient_names'], plan['message_format'])
        valid = (isinstance(request, bytes) and payload == expected
                 and digest(plan['text']) == plan['textSHA256']
                 and digest(request) == plan['requestSHA256']
                 and isinstance(plan['mentioned_list'], list)
                 and all(valid_member_id(item) for item in plan['mentioned_list'])
                 and plan['repository'] == config['repository'] and plan['group'] == config['group']
                 and plan['targetSHA256'] == config['targetSHA256'] == (
                     queenbee_transport.target_fingerprint(config['transport_settings']) if config.get('transport') == 'queenbee'
                     else digest(config['webhook'])))
    except (KeyError, TypeError, ValueError, AttributeError, NoticeError):
        valid = False
    if not valid:
        raise NoticeError('PREPARED_REQUEST_CHANGED')


def send_notification(config, plan, sender=None):
    validate_plan(config, plan)
    validate_receipt(config, plan['deliveryId'], plan.get('receipt'))
    path, prior = find_record(config, plan['deliveryId'])
    if prior:
        check_record_target(config, prior)
        if prior.get('requestSHA256') != plan['requestSHA256'] or prior.get('receipt') != plan.get('receipt'):
            raise NoticeError('DELIVERY_REQUEST_CONFLICT')
        return {**public_result(plan, prior['status']), 'submitted': False}
    record = {k: v for k, v in plan.items() if k not in {'request', 'ledger_path', 'cache', 'text'}}
    record.update(status='unknown', submitted_at=time.time(), visible_mention_verified=False,
                  recipient_receipt_verified=False)
    if config.get('transport') == 'queenbee':
        record.update(transport='queenbee', reminder_mode='name_only',
                      gateway_body_sha256=digest(json.loads(plan['request'])['markdown']['content']))
    private_dir(config['ledger_dir'])
    try:
        publish_new_record(path, record)
    except FileExistsError:
        return send_notification(config, plan, sender=sender)
    try:
        if sender:
            result = sender(config['webhook'], plan['request'])
        elif config.get('transport') == 'queenbee':
            if not LIVE_TRANSPORTS_ENABLED:
                raise NoticeError('PUBLIC_REFERENCE_OFFLINE_ONLY')
            result = queenbee_transport.call_gateway(config['transport_settings'], 'send', plan['deliveryId'],
                                                     json.loads(plan['request'])['markdown']['content'])
        else:
            result = post_webhook(config['webhook'], plan['request'])
        if result.get('status') not in {'wecom_ack', 'rejected', 'unknown'}:
            result = {'status': 'unknown'}
        record.update({key: result[key] for key in ['status', 'http_status', 'errcode'] if key in result})
    except Exception:
        # 记录unknown后不重试，也不输出可能含Webhook的异常。
        record['status'] = 'unknown'
    record['finished_at'] = time.time()
    replace_json(path, record)
    return {**public_result(plan, record['status']), 'submitted': True,
            **{key: record[key] for key in ['http_status', 'errcode'] if key in record}}


def public_result(plan, status):
    result = {key: plan[key] for key in ['deliveryId', 'repository', 'group', 'requestSHA256', 'recipient_names', 'message_format']} | {'status': status}
    if 'reminder_mode' in plan:
        result['reminder_mode'] = plan['reminder_mode']
    return result


def notification_status(config, delivery_id):
    path, prior = find_record(config, delivery_id)
    if prior:
        check_record_target(config, prior)
    evidence = 'local_ledger_only'
    if config.get('transport') == 'queenbee' and (not prior or prior['status'] == 'unknown'):
        try:
            remote = queenbee_transport.call_gateway(config['transport_settings'], 'status', delivery_id)
            evidence = 'gateway_saved_receipt'
            if not prior:
                return {'deliveryId': delivery_id, 'status': remote['status'], 'evidence': evidence}
            if remote.get('status') in {'wecom_ack', 'rejected'} and remote.get('body_sha256') == prior.get('gateway_body_sha256'):
                prior = {**prior, 'status': remote['status'], 'reconciled_at': time.time()}
                replace_json(path, prior)
        except Exception:
            if not prior:
                return {'deliveryId': delivery_id, 'status': 'unknown', 'evidence': 'gateway_query_unconfirmed'}
            # 只读核对失败时保留原unknown，不提交或切换通道。
    return {'deliveryId': delivery_id, 'status': prior['status'] if prior else 'not_found',
            'evidence': evidence}


def release_receipt(config, delivery_id):
    if (config['repository'] != 'xiiiblue/hive-os' or config['group'] != '照明智能运维系统'
            or config['transport'] != 'wecom_webhook'
            or not re.fullmatch(r'hezhou:deploy:\d{8}:[a-f0-9]{40}:[a-f0-9-]{36}:(start|complete|failure)', delivery_id)):
        raise NoticeError('RELEASE_RECEIPT_ROUTE_INVALID')
    _, record = find_record(config, delivery_id)
    if (not record or record.get('repository') != config['repository'] or record.get('group') != config['group']
            or record.get('targetSHA256') != config['targetSHA256'] or record.get('status') != 'wecom_ack'
            or record.get('http_status') != 200 or record.get('errcode') != 0):
        raise NoticeError('RELEASE_RECEIPT_NOT_CONFIRMED')
    return {key: record[key] for key in ('deliveryId', 'repository', 'group', 'targetSHA256', 'status',
                                         'requestSHA256', 'textSHA256', 'http_status', 'errcode',
                                         'submitted_at', 'finished_at')}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['plan', 'send', 'status', 'receipt-status', 'release-receipt'])
    parser.add_argument('--config', default=DEFAULT_CONFIG)
    parser.add_argument('--delivery-id')
    parser.add_argument('--receipt-issue', type=int)
    parser.add_argument('--receipt-stage', choices=RECEIPT_STAGES)
    parser.add_argument('--receipt-only', action='store_true', help='仅在本轮无需答疑或追问时使用')
    parser.add_argument('--text-file', type=Path)
    parser.add_argument('--mention', action='append', default=[])
    parser.add_argument('--format', choices=['text', 'markdown'], help='消息格式；已有编号默认沿用原格式')
    parser.add_argument('--refresh-members', action='store_true')
    parser.add_argument('--offline', action='store_true', help='只用已有缓存，不发起目录SSH读取')
    parser.add_argument('--expected-sha256', help='可选：固定已审核的完整请求摘要')
    args = parser.parse_args(argv)
    try:
        if args.operation == 'send' and not LIVE_TRANSPORTS_ENABLED:
            raise NoticeError('PUBLIC_REFERENCE_OFFLINE_ONLY')
        config = load_config(args.config)
        formal = args.receipt_issue is not None or args.receipt_stage or args.receipt_only
        if args.operation == 'receipt-status':
            if formal or args.delivery_id:
                raise NoticeError('RECEIPT_ARGUMENTS_INVALID')
            print(json.dumps(receipt_status(config), ensure_ascii=False))
            return 0
        delivery_id, receipt = args.delivery_id, None
        if formal:
            if delivery_id or args.operation == 'status':
                raise NoticeError('RECEIPT_ARGUMENTS_INVALID')
            receipt = receipt_metadata(config, args.receipt_issue, args.receipt_stage, args.receipt_only)
            delivery_id = receipt_delivery_id(config, receipt)
        validate_delivery_id(delivery_id)
        if args.operation == 'release-receipt':
            if formal:
                raise NoticeError('RECEIPT_ARGUMENTS_INVALID')
            print(json.dumps(release_receipt(config, delivery_id), ensure_ascii=False))
            return 0
        if args.operation == 'status':
            print(json.dumps(notification_status(config, delivery_id), ensure_ascii=False))
            return 0
        if not args.text_file:
            raise NoticeError('TEXT_FILE_REQUIRED')
        text = args.text_file.read_bytes().decode('utf-8', errors='strict')
        plan, prior = plan_notification(config, delivery_id, text, args.mention,
                                        refresh=args.refresh_members, offline=args.offline,
                                        message_format=args.format, receipt=receipt)
        if args.expected_sha256 is not None and args.expected_sha256 != plan['requestSHA256']:
            raise NoticeError('APPROVED_REQUEST_CHANGED')
        if args.operation == 'plan':
            result = public_result(plan, prior['status'] if prior else 'not_found')
            rendered = json.loads(plan['request'])['markdown']['content'] if config.get('transport') == 'queenbee' else text
            result.update(text=rendered, cache=plan['cache'], text_bytes=len(rendered.encode()), sends_message=False)
        else:
            result = send_notification(config, plan)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['status'] in {'wecom_ack', 'not_found'} or args.operation == 'plan' else 2
    except NoticeError as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, KeyError):
        print(json.dumps({'error': 'NOTICE_INPUT_OR_STORAGE_INVALID'}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
