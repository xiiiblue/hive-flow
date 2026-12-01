#!/usr/bin/env python3
"""通过QueenBee现有连接发送和查账，不建立第二条机器人连接。"""
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

LIVE_TRANSPORTS_ENABLED = False
ROUTE_FIELDS = ('ssh_host', 'hermes_repository', 'hermes_python', 'profile_home', 'chat_id')


def validate_config(config):
    if (config.get('transport') != 'queenbee'
            or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', str(config.get('repository', '')))
            or not isinstance(config.get('group'), str) or not config['group'].strip()
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]{0,199}', str(config.get('ssh_host', '')))
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', str(config.get('chat_id', '')))):
        raise ValueError('QUEENBEE_CONFIG_INVALID')
    if config.get('execution', 'ssh') not in ('ssh', 'local'):
        raise ValueError('QUEENBEE_EXECUTION_INVALID')
    for key in ('hermes_repository', 'hermes_python', 'profile_home'):
        path = config.get(key, '')
        if not isinstance(path, str) or not path.startswith('/') or '..' in Path(path).parts or any(ord(c) < 32 for c in path):
            raise ValueError('QUEENBEE_PATH_INVALID')
    return config


def target_fingerprint(config):
    validate_config(config)
    route = {key: config[key] for key in ('transport', 'repository', *ROUTE_FIELDS)}
    return hashlib.sha256(json.dumps(route, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


REMOTE_PROGRAM = '''import json,sys,hashlib,sqlite3
from contextlib import closing
from pathlib import Path
q=json.load(sys.stdin); c=q['config']
p={'platform':'wecom','chat_id':c['chat_id'],'delivery_id':q['delivery_id']}
if q['operation']=='send':
 sys.path.insert(0,c['hermes_repository'])
 from gateway.session_hosted_transport import owner_request
 p['message']=q['text']
 r=owner_request(Path(c['profile_home']),'deliver-text',p,timeout=45)
else:
 path=Path(c['profile_home'])/'delivery-receipts.sqlite3'
 with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
  row=db.execute('SELECT receipt FROM deliveries WHERE delivery_id=?',(q['delivery_id'],)).fetchone()
 r=json.loads(row[0]) if row else {'state':'not_submitted','delivery_id':q['delivery_id']}
if 'error' in r: raise RuntimeError('QUEENBEE_REQUEST_REFUSED')
assert r.get('delivery_id')==q['delivery_id']
if r.get('state')!='not_submitted':
 assert r.get('platform')=='wecom' and r.get('chat_id')==c['chat_id']
 if q['operation']=='send': assert r.get('body_sha256')==hashlib.sha256(q['text'].encode()).hexdigest()
state={'not_submitted':'not_found','platform_accepted':'wecom_ack','submission_unknown':'unknown','rejected':'rejected'}[r['state']]
print(json.dumps({'status':state,'delivery_id':q['delivery_id'],'body_sha256':r.get('body_sha256')}))
'''


def source_instance():
    try:
        repository = Path(__file__).resolve().parents[2]
        result = subprocess.run(['git', '-C', str(repository), 'config', '--get', 'remote.origin.url'],
                                capture_output=True, text=True, timeout=3, check=True)
        return result.stdout.strip() in ('https://github.com/xiiiblue/hive-os.git', 'git@github.com:xiiiblue/hive-os.git')
    except (OSError, subprocess.SubprocessError):
        return False


def call_gateway(config, operation, delivery_id, text=None, runner=subprocess.run):
    validate_config(config)
    if not LIVE_TRANSPORTS_ENABLED or not source_instance():
        raise ValueError('PUBLIC_REFERENCE_OFFLINE_ONLY')
    if operation not in ('send', 'status') or not re.fullmatch(r'[A-Za-z0-9:_-]{1,128}', delivery_id):
        raise ValueError('QUEENBEE_REQUEST_INVALID')
    if operation == 'send' and (not isinstance(text, str) or not text.strip() or len(text.encode()) > 4096):
        raise ValueError('QUEENBEE_TEXT_INVALID')
    request = {'config': config, 'operation': operation, 'delivery_id': delivery_id}
    if operation == 'send':
        request['text'] = text
    python = '/usr/bin/python3' if operation == 'status' else config['hermes_python']
    command = shlex.quote(python) + ' -I -c ' + shlex.quote(REMOTE_PROGRAM)
    args = ([python, '-I', '-c', REMOTE_PROGRAM] if config.get('execution') == 'local'
            else ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', config['ssh_host'], command])
    result = runner(args,
                    input=json.dumps(request, ensure_ascii=False).encode(), capture_output=True, timeout=55, check=True)
    if len(result.stdout) > 4096:
        raise ValueError('QUEENBEE_RESPONSE_INVALID')
    reply = json.loads(result.stdout)
    if reply.get('status') not in ('not_found', 'wecom_ack', 'unknown', 'rejected') or reply.get('delivery_id') != delivery_id:
        raise ValueError('QUEENBEE_RESPONSE_INVALID')
    if operation == 'send' and reply.get('body_sha256') != hashlib.sha256(text.encode()).hexdigest():
        raise ValueError('QUEENBEE_BODY_CONFLICT')
    return reply


def main():
    try:
        request = json.load(sys.stdin)
        result = call_gateway(request['config'], request['operation'], request['delivery_id'], request.get('text'))
        print(json.dumps(result))
    except Exception:
        # SSH、服务端或配置异常不公开原文；发送可能已发生，交给原编号查账。
        print(json.dumps({'status': 'unknown', 'error': 'QUEENBEE_RESULT_UNCONFIRMED'}))
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
