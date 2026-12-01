"""通过本地裸仓库和真实worktree核对基线，不访问业务远程或发送通知。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main_baseline as baseline


class MainBaselineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.primary = self.root / 'primary'
        self.remote = self.root / 'remote.git'
        self.linked = self.root / 'task'
        self.run_git(self.root, 'init', '-q', '--bare', '--initial-branch=main', str(self.remote))
        self.run_git(self.root, 'init', '-q', '--initial-branch=main', str(self.primary))
        for name, value in [('user.name', 'Fixture'), ('user.email', 'fixture@example.invalid'),
                            ('commit.gpgsign', 'false'), ('core.hooksPath', '/dev/null')]:
            self.run_git(self.primary, 'config', name, value)
        (self.primary / 'file.txt').write_text('base\n')
        self.run_git(self.primary, 'add', 'file.txt')
        self.run_git(self.primary, 'commit', '-qm', 'base')
        self.base = self.run_git(self.primary, 'rev-parse', 'HEAD')
        self.run_git(self.primary, 'remote', 'add', 'origin', str(self.remote))
        self.run_git(self.primary, 'push', '-q', 'origin', 'main')
        self.run_git(self.primary, 'worktree', 'add', '-q', '-b', 'fix/task', str(self.linked), self.base)

    def run_git(self, cwd, *args):
        environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        return subprocess.check_output(['/usr/bin/git', '-C', str(cwd), *args], env=environment,
                                       text=True, stderr=subprocess.PIPE).strip()

    def advance_main(self):
        previous = self.run_git(self.remote, 'rev-parse', 'main')
        tree = self.run_git(self.primary, 'rev-parse', self.base + '^{tree}')
        revision = self.run_git(self.primary, 'commit-tree', tree, '-p', previous, '-m', 'remote update')
        self.run_git(self.primary, 'push', '-q', 'origin', revision + ':refs/heads/main')
        return revision

    def commit_task(self):
        (self.linked / 'file.txt').write_text('task change\n')
        self.run_git(self.linked, 'add', 'file.txt')
        self.run_git(self.linked, 'commit', '-qm', 'task change')
        return self.run_git(self.linked, 'rev-parse', 'HEAD')

    def test_clean_new_worktree_uses_remote_main_even_when_primary_main_is_old(self):
        latest = self.advance_main()
        self.run_git(self.linked, 'merge', '--ff-only', latest)
        self.assertEqual(self.run_git(self.primary, 'rev-parse', 'main'), self.base)
        view = baseline.check(self.linked, 'new')
        self.assertEqual(view['remoteMain'], latest)
        self.assertEqual(view['head'], latest)
        self.assertEqual(view['state'], 'baseline_ready')
        self.assertEqual(self.run_git(self.primary, 'for-each-ref', 'refs/hiveflow/baseline'), '')

    def test_new_rejects_old_main_and_extra_task_commits(self):
        latest = self.advance_main()
        with self.assertRaises(baseline.BaselineError) as rejected:
            baseline.check(self.linked, 'new')
        self.assertEqual(rejected.exception.baseline['remoteMain'], latest)
        self.assertEqual(rejected.exception.baseline['missingMainCommits'], 1)
        self.run_git(self.linked, 'merge', '--ff-only', latest)
        self.commit_task()
        with self.assertRaises(baseline.BaselineError) as rejected:
            baseline.check(self.linked, 'new')
        self.assertEqual(rejected.exception.baseline['taskCommits'], 1)

    def test_resume_reports_behind_and_preserves_index_files_and_branch(self):
        self.advance_main()
        (self.linked / 'file.txt').write_text('existing work\n')
        self.run_git(self.linked, 'add', 'file.txt')
        (self.linked / 'untracked.txt').write_text('keep me\n')
        index = Path(self.run_git(self.linked, 'rev-parse', '--absolute-git-dir')) / 'index'
        before = index.read_bytes()
        status = self.run_git(self.linked, 'status', '--porcelain=v1')
        view = baseline.check(self.linked, 'resume')
        self.assertEqual(view['state'], 'resume_review')
        self.assertEqual(view['missingMainCommits'], 1)
        self.assertTrue(view['dirty'])
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self.run_git(self.linked, 'status', '--porcelain=v1'), status)
        self.assertEqual(self.run_git(self.linked, 'branch', '--show-current'), 'fix/task')
        self.assertEqual((self.linked / 'untracked.txt').read_text(), 'keep me\n')
        with self.assertRaises(baseline.BaselineError):
            baseline.check(self.linked, 'new')
        with self.assertRaises(baseline.BaselineError):
            baseline.check(self.linked, 'merge')

    def test_merge_accepts_task_commits_then_blocks_new_main_until_integrated(self):
        task = self.commit_task()
        self.assertEqual(baseline.check(self.linked, 'merge')['head'], task)
        latest = self.advance_main()
        with self.assertRaises(baseline.BaselineError) as rejected:
            baseline.check(self.linked, 'merge')
        self.assertEqual(rejected.exception.baseline['missingMainCommits'], 1)
        self.run_git(self.linked, 'merge', '--no-edit', latest)
        self.assertEqual(baseline.check(self.linked, 'merge')['missingMainCommits'], 0)

    def test_fetch_failure_does_not_fall_back_to_stale_origin_main_or_leak_address(self):
        self.run_git(self.primary, 'remote', 'set-url', 'origin', str(self.root / 'missing-remote.git'))
        real = baseline.git
        with self.assertRaises(baseline.BaselineError):
            baseline.check(self.linked, 'new')
        self.assertEqual(self.run_git(self.primary, 'rev-parse', 'origin/main'), self.base)
        with patch.object(baseline.subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 128, stdout='', stderr='https://user:SECRET@invalid.invalid/repo')):
            with self.assertRaises(baseline.BaselineError) as rejected:
                real(self.linked, 'fetch', 'origin')
        self.assertNotIn('SECRET', json.dumps(rejected.exception.record()))

    def test_parallel_checks_do_not_share_fetch_head(self):
        (self.primary / '.git/FETCH_HEAD').write_text('unrelated fetch marker\n')
        with ThreadPoolExecutor(max_workers=2) as executor:
            views = list(executor.map(lambda _: baseline.check(self.linked, 'new'), range(2)))
        self.assertEqual([view['remoteMain'] for view in views], [self.base, self.base])
        self.assertEqual((self.primary / '.git/FETCH_HEAD').read_text(), 'unrelated fetch marker\n')
        self.assertEqual(self.run_git(self.primary, 'for-each-ref', 'refs/hiveflow/baseline'), '')

    def test_queued_worker_rejects_changed_head_or_new_edits_and_resume_keeps_edits(self):
        baseline.verify_snapshot(self.linked, self.base, 'new')
        (self.linked / 'file.txt').write_text('existing work\n')
        with self.assertRaises(baseline.BaselineError):
            baseline.verify_snapshot(self.linked, self.base, 'new')
        baseline.verify_snapshot(self.linked, self.base, 'resume')
        head = self.commit_task()
        with self.assertRaises(baseline.BaselineError):
            baseline.verify_snapshot(self.linked, self.base, 'resume')
        baseline.verify_snapshot(self.linked, head, 'resume')

    def test_git_environment_cannot_replace_checked_worktree_and_nested_paths_reject(self):
        git_dir = self.run_git(self.linked, 'rev-parse', '--absolute-git-dir')
        with patch.dict(os.environ, {'GIT_DIR': git_dir, 'GIT_WORK_TREE': str(self.primary)}):
            self.assertEqual(baseline.check(self.linked, 'new')['worktree'], str(self.linked))
        nested = self.linked / 'nested'
        nested.mkdir()
        with self.assertRaises(baseline.BaselineError):
            baseline.check(nested, 'resume')

    def test_cli_rejection_returns_actual_remote_revision(self):
        latest = self.advance_main()
        result = subprocess.run([sys.executable, '-B', str(Path(baseline.__file__)), 'new',
                                 '--cwd', str(self.linked)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        view = json.loads(result.stdout)
        self.assertEqual(view['reason'], 'new_task_baseline')
        self.assertEqual(view['baseline']['remoteMain'], latest)

    def test_hidden_index_flags_cannot_hide_edits_and_resume_preserves_them(self):
        for flag in ('assume-unchanged', 'skip-worktree'):
            with self.subTest(flag=flag):
                self.run_git(self.linked, 'update-index', '--' + flag, 'file.txt')
                (self.linked / 'file.txt').write_text('hidden existing change\n')
                self.assertEqual(self.run_git(self.linked, 'status', '--porcelain=v1'), '')
                index = Path(self.run_git(self.linked, 'rev-parse', '--absolute-git-dir')) / 'index'
                before = index.read_bytes()
                for phase in ('new', 'merge'):
                    with self.assertRaises(baseline.BaselineError):
                        baseline.check(self.linked, phase)
                with self.assertRaises(baseline.BaselineError):
                    baseline.verify_snapshot(self.linked, self.base, 'new')
                view = baseline.check(self.linked, 'resume')
                self.assertTrue(view['dirty'])
                self.assertEqual(view['hiddenIndexEntries'], 1)
                self.assertEqual(index.read_bytes(), before)
                self.assertEqual((self.linked / 'file.txt').read_text(), 'hidden existing change\n')
                self.run_git(self.linked, 'update-index', '--no-' + flag, 'file.txt')
                (self.linked / 'file.txt').write_text('base\n')


if __name__ == '__main__':
    unittest.main()
