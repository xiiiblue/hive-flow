"""获取远程main并检查工作树；不修改工作文件、索引或当前分支。"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import uuid


class BaselineError(ValueError):
    def __init__(self, reason, message, baseline=None):
        super().__init__(message)
        self.reason = reason
        self.baseline = baseline

    def record(self):
        return {'state': 'baseline_rejected', 'reason': self.reason,
                'message': str(self), 'baseline': self.baseline}


def git(cwd, *args):
    # 不接受其它会话通过GIT_DIR、GIT_WORK_TREE等变量替换被检查的仓库。
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment['GIT_TERMINAL_PROMPT'] = '0'
    environment['GIT_OPTIONAL_LOCKS'] = '0'
    try:
        result = subprocess.run(['/usr/bin/git', '-C', str(cwd), *args], env=environment,
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BaselineError('git_unavailable', 'Git调用失败或超时，未确认最新main。') from error
    if result.returncode != 0:
        # stderr可能含带凭据的远程地址，不把Git原始错误写入回执。
        raise BaselineError('git_failed', 'Git检查失败；请在本机核对仓库、origin和网络，不能使用旧缓存继续。')
    return result.stdout.strip()


def worktree(cwd):
    cwd = Path(cwd).resolve(strict=True)
    if Path(git(cwd, 'rev-parse', '--show-toplevel')).resolve() != cwd:
        raise BaselineError('not_worktree_root', '请从准确的工作树根目录执行检查。')
    return cwd


def fetch_main(cwd):
    # 同机worktree共享FETCH_HEAD，使用本次独占的临时引用，避免并发fetch串线。
    reference = 'refs/hiveflow/baseline/' + uuid.uuid4().hex
    try:
        git(cwd, 'fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head',
            'origin', 'refs/heads/main:' + reference)
        revision = git(cwd, 'rev-parse', '--verify', reference + '^{commit}')
    finally:
        git(cwd, 'update-ref', '-d', reference)
    return revision


def worktree_state(cwd):
    # 这些索引标记会让status漏掉真实修改。只报告/拒绝，不取消原标记。
    entries = git(cwd, 'ls-files', '-v', '-z').split('\0')
    hidden = sum(bool(row) and (row[0].islower() or row[0] == 'S') for row in entries)
    return {'dirty': bool(git(cwd, 'status', '--porcelain=v1', '--untracked-files=normal')) or bool(hidden),
            'hiddenIndexEntries': hidden}


def check(cwd, phase):
    if phase not in ('new', 'resume', 'merge'):
        raise ValueError('基线检查阶段必须为new、resume或merge')
    cwd = worktree(cwd)
    main = fetch_main(cwd)
    head = git(cwd, 'rev-parse', 'HEAD')
    git(cwd, 'merge-base', head, main)  # 无共同历史时不能误认成正常落后。
    baseline = {
        'phase': phase, 'worktree': str(cwd), 'remoteMain': main, 'head': head,
        'checkedAt': datetime.now(timezone.utc).isoformat(), **worktree_state(cwd),
        'missingMainCommits': int(git(cwd, 'rev-list', '--count', head + '..' + main)),
        'taskCommits': int(git(cwd, 'rev-list', '--count', main + '..' + head)),
    }
    if phase == 'new' and (head != main or baseline['dirty']):
        raise BaselineError('new_task_baseline',
                            '新任务须从本次获取的远程main创建，且没有已有修改或隐藏索引标记；请保留旧现场，另建工作树。', baseline)
    if phase == 'merge' and (baseline['missingMainCommits'] or baseline['dirty']):
        raise BaselineError('merge_baseline',
                            '合入前须保留已有修改、合并遗漏的main提交并完成检查，形成干净候选后再核对。', baseline)
    return {'state': 'resume_review' if phase == 'resume' else 'baseline_ready', **baseline}


def verify_snapshot(cwd, head, phase):
    """受管进程启动前核对已检查的提交，不把排队后的另一个提交当成原任务。"""
    cwd = worktree(cwd)
    if phase not in ('new', 'resume') or git(cwd, 'rev-parse', 'HEAD') != head:
        raise BaselineError('worktree_changed', '启动前工作树提交已变化，原任务未启动，请核对现场。')
    if phase == 'new' and worktree_state(cwd)['dirty']:
        raise BaselineError('worktree_changed', '新任务启动前出现已有修改，原任务未启动，请核对现场。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('new', 'resume', 'merge'))
    parser.add_argument('--cwd', type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        result = check(args.cwd, args.phase)
    except BaselineError as error:
        print(json.dumps(error.record(), ensure_ascii=False))
        return 2
    except (OSError, ValueError):
        print(json.dumps({'state': 'baseline_rejected', 'message': '基线检查未完成，请核对工作树和Git记录。'},
                         ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
