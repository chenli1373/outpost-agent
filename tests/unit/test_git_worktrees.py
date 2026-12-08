from pathlib import Path
import subprocess

import pytest

from personal_ai.adapters.git_worktrees import git_branch_digest, git_worktrees, worktree_location


@pytest.mark.parametrize('bare', [False, True])
def test_git_worktrees_reads_nul_records_and_excludes_bare_and_prunable_entries(monkeypatch, bare):
    primary = b'worktree /project\n\nmain \0'
    primary += b'bare\0' if bare else b'HEAD abc\0branch refs/heads/main\0'
    records = (primary + b'\0worktree /project\n\nlinked \0HEAD abc\0detached\0locked intentional\0\0'
               b'worktree /stale\0HEAD abc\0detached\0prunable missing gitdir\0\0')

    def run(args, *, capture_output, timeout):
        assert args == ['git', '-C', '/project', 'worktree', 'list', '--porcelain', '-z']
        return subprocess.CompletedProcess(args, 0, stdout=records)

    monkeypatch.setattr(subprocess, 'run', run)
    main = None if bare else Path('/project\n\nmain ')
    assert git_worktrees('/project') == (main, [Path('/project\n\nlinked ')])


def test_branch_digest_tracks_git_branch_and_repository_across_linked_worktrees(tmp_path):
    main = tmp_path / 'main\ncheckout'
    linked = tmp_path / 'linked'
    other = tmp_path / 'other'
    for repo in (main, other):
        subprocess.run(['git', 'init', '-q', repo], check=True)
        subprocess.run(['git', '-C', repo, 'symbolic-ref', 'HEAD', 'refs/heads/共同分支'], check=True)
    subprocess.run(['git', '-C', main, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '-q', '--allow-empty', '-m', 'fixture'], check=True)
    subprocess.run(['git', '-C', main, 'worktree', 'add', '-q', '--detach', linked], check=True)
    original = worktree_location(str(main))['branch_digest']
    assert worktree_location(str(other))['branch_digest'] != original
    assert git_branch_digest(linked) is None
    assert 'branch_digest' not in worktree_location(str(linked))
    assert worktree_location('explicit-project-key') is None
    subprocess.run(['git', '-C', main, 'checkout', '-q', '-b', '另一个分支'], check=True)
    subprocess.run(['git', '-C', linked, 'checkout', '-q', '共同分支'], check=True)
    assert worktree_location(str(main))['branch_digest'] != original
    assert worktree_location(str(linked))['branch_digest'] == original
