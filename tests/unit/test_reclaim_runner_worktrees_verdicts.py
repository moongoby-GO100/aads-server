"""Verdict caching and trusted, aged dirty/orphan recovery with real Git."""
import os
import shutil
import subprocess
import time

import pytest

from tests.unit.test_reclaim_runner_worktrees_status_file import sandbox as _sandbox, SCRIPT


@pytest.fixture
def sandbox(tmp_path):
    return _sandbox.__wrapped__(tmp_path)


def prepare(sandbox, status='done', orphan=False, old=True):
    paths, _, env, bin_dir = sandbox
    # Restore ordinary utilities while preserving fake DB and process probes.
    env.update(PATH=str(bin_dir) + ':' + os.environ['PATH'], DRY_RUN='0',
               RECLAIM_STATE_DIR=str(paths[0].parent / 'state'),
               RUNNER_WT_ARCHIVE_DIR=str(paths[0].parent / 'archive'),
               RUNNER_WT_LOCK_FILE=str(paths[0].parent / 'reclaim.lock'),
               RUNNER_WT_GLOB=str(paths[0].parent / "aads-wt-runner-*"))
    (bin_dir / 'psql').write_text(
        f"#!/bin/sh\necho 'runner-done|{status}|done|{int(time.time()) - 200*3600}|'\n")
    (paths[0] / 'artifact').write_text('valuable changes')
    if orphan:
        shutil.rmtree(paths[0].parent / 'repo/.git/worktrees/done')
    stamp = time.time() - (200 if old else 2) * 3600
    for path in [*paths[0].rglob('*'), paths[0]]:
        os.utime(path, (stamp, stamp))
    return paths[0], env


def run(env, *args):
    result = subprocess.run(['bash', str(SCRIPT), *args], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result


def test_unclean_cached_on_second_pass(sandbox):
    path, env = prepare(sandbox, old=False)
    assert 'preserved (not clean)' in run(env).stdout
    assert 'skipped_cached=1' in run(env).stdout
    assert path.exists()


def test_unwritable_cache_preserves(sandbox):
    path, env = prepare(sandbox, old=False)
    blocker = path.parent / 'blocker'
    blocker.write_text('not a directory')
    env['RECLAIM_STATE_DIR'] = str(blocker)
    for _ in range(2):
        assert 'preserved (not clean)' in run(env).stdout
        assert path.exists()


@pytest.mark.parametrize('fail', [False, True])
def test_old_dirty_bundle_before_removal(sandbox, fail):
    path, env = prepare(sandbox)
    add_unmerged_commit(path)  # A merged dirty tree must never need a bundle.
    if fail:
        stub = sandbox[3] / 'git'
        stub.write_text('#!/bin/sh\ncase " $* " in *" bundle create "*) exit 1 ;; esac\nexec ' + shutil.which('git') + ' "$@"\n')
    result = run(env)
    assert path.exists() == fail, result.stdout + result.stderr
    if not fail:
        assert list((path.parent / 'archive').glob('*.bundle'))
        assert list((path.parent / 'archive').glob('*.dirty-full.patch'))
    else:
        assert 'archive failed:' in result.stderr


@pytest.mark.parametrize('status,removed', [('done', True), ('', False),
                                         ('running', False), ('awaiting_approval', False)])
def test_orphan_terminal_db_gate(sandbox, status, removed):
    path, env = prepare(sandbox, status=status, orphan=True)
    result = run(env)
    assert path.exists() != removed, result.stdout + result.stderr
    if removed:
        assert 'artifact 16 bytes' in result.stdout


@pytest.mark.parametrize('status', ['running', 'awaiting_approval'])
def test_active_dirty_preserved(sandbox, status):
    path, env = prepare(sandbox, status=status)
    run(env, '--budget-sec', '120')
    assert path.exists()


def test_twenty_cached_front_candidates_allow_tail_reclaim(sandbox):
    path, env = prepare(sandbox, old=False)
    repo = path.parent / 'repo'
    template = repo / '.git/worktrees/done'
    for i in range(18):
        candidate = path.parent / f'aads-wt-runner-front{i}'
        candidate.mkdir()
        meta = repo / f'.git/worktrees/front{i}'
        shutil.copytree(template, meta)
        (meta / 'gitdir').write_text(str(candidate / '.git') + '\n')
        (candidate / '.git').write_text(f'gitdir: {meta}\n')
        (candidate / 'artifact').write_text('retain')
    # 21 candidates: the actual glob order defines which 20 are the front.
    order = subprocess.check_output(
        ['bash', '-c', 'compgen -G "$RUNNER_WT_GLOB"'], env=env, text=True).splitlines()
    from pathlib import Path
    front, tail = [Path(p) for p in order[:-1]], Path(order[-1])
    for candidate in front:
        (candidate / 'artifact').write_text('retain')
    for candidate in tail.iterdir():
        if candidate.name != '.git':
            candidate.unlink()
    rows = ''.join(f'{p.name.removeprefix("aads-wt-")}|done|done|{int(time.time())-7200}|\n'
                   for p in [*front, tail])
    (sandbox[3] / 'psql').write_text("#!/bin/sh\ncat <<'ROWS'\n" + rows + 'ROWS\n')
    # Inject an incomplete tail probe in cycle one without wall-clock races.
    # Cycle two repeats the same ordered candidate list, skips all 20 verdicts,
    # and performs the tail's real Git/process/archive gates.
    stub = sandbox[3] / 'git'
    real_git = shutil.which('git')
    stub.write_text(f'#!/bin/sh\ncase " $* " in *"{tail} rev-parse --git-common-dir"*) exit 124 ;; esac\nexec {real_git} "$@"\n')
    first = run(env)
    assert tail.exists(), first.stdout
    stub.write_text(f'#!/bin/sh\nexec {real_git} "$@"\n')
    second = run(env)
    assert not tail.exists(), second.stdout + second.stderr
    assert 'skipped_cached=20' in second.stdout


def add_unmerged_commit(path):
    from tests.unit.test_reclaim_runner_worktrees_status_file import git
    parent = git(path, 'rev-parse', 'HEAD')
    tree = git(path, 'rev-parse', 'HEAD^{tree}')
    sha = git(path, '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
              'commit-tree', tree, '-p', parent, data='unmerged archive fixture\n')
    git(path, 'update-ref', 'HEAD', sha)
    return parent, sha


def test_merged_dirty_archives_without_bundle(sandbox):
    path, env = prepare(sandbox)
    # Fail any attempted bundle: this case only needs dirty-content preservation.
    stub = sandbox[3] / 'git'
    stub.write_text('#!/bin/sh\ncase " $* " in *" bundle "*) exit 1 ;; esac\nexec '
                    + shutil.which('git') + ' "$@"\n')
    result = run(env)
    archive = path.parent / 'archive'
    assert not path.exists(), result.stdout + result.stderr
    assert not list(archive.glob('*.bundle'))
    patch = next(archive.glob('*.dirty-full.patch')).read_text()
    assert '+valuable changes' in patch
    assert 'archived=1' in result.stdout
    assert not (path.parent / 'repo/.git/worktrees/done').exists()


def test_bundle_uses_merge_base_range(sandbox, tmp_path):
    path, env = prepare(sandbox)
    parent, sha = add_unmerged_commit(path)
    calls = path.parent / 'git-calls'
    stub = sandbox[3] / 'git'
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls}"\nexec '
                    + shutil.which('git') + ' "$@"\n')
    result = run(env)
    assert not path.exists(), result.stdout + result.stderr
    bundle = next((path.parent / 'archive').glob('*.bundle'))
    bundle_env = os.environ.copy()
    bundle_env.pop('GIT_DIR', None)
    bundle_env.pop('GIT_WORK_TREE', None)
    heads = subprocess.check_output(
        ['git', 'bundle', 'list-heads', str(bundle)],
        cwd=tmp_path, env=bundle_env, text=True)
    assert heads.strip() == f'{sha} HEAD'
    assert f'{parent}..HEAD' in calls.read_text()
    # A thin bundle requires the merge base, proving history was excluded.
    assert f'-{parent} '.encode() in bundle.read_bytes().split(b'PACK', 1)[0]


@pytest.mark.parametrize('limits,reason', [
    ({'RECLAIM_ARCHIVE_MAX_MB': '0'}, 'exceeds maximum'),
    ({'RECLAIM_ARCHIVE_MIN_FREE_MB': '999999999999'}, 'below minimum'),
    ({'RECLAIM_ARCHIVE_MAX_MB': 'invalid'}, 'invalid archive space limit'),
])
def test_archive_space_limits_preserve_and_cache(sandbox, limits, reason):
    path, env = prepare(sandbox)
    env.update(limits)
    result = run(env)
    assert path.exists(), result.stdout + result.stderr
    assert reason in result.stderr
    assert 'skipped_archive_failed=1' in result.stdout
    verdicts = list((path.parent / 'state/reclaim-verdicts').iterdir())
    assert any(p.read_text().endswith(' archive_failed\n') for p in verdicts)
    assert not list((path.parent / 'archive').iterdir())
    assert 'skipped_cached=1' in run(env).stdout


@pytest.mark.parametrize('failure', ['exit', 'empty', 'malformed'])
def test_failed_df_probe_preserves(sandbox, failure):
    path, env = prepare(sandbox)
    stub = sandbox[3] / 'df'
    body = {'exit': 'exit 1', 'empty': 'exit 0',
            'malformed': "printf 'Filesystem blocks used avail cap mount\\n/dev/x 1 1 bogus 1%% /tmp\\n'"}[failure]
    stub.write_text('#!/bin/sh\n' + body + '\n')
    stub.chmod(0o755)
    result = run(env)
    assert path.exists()
    assert 'archive preflight failed' in result.stderr
    assert 'skipped_archive_failed=1' in result.stdout
    assert not list((path.parent / 'archive').iterdir())


def test_missing_merge_base_never_bundles(sandbox):
    path, env = prepare(sandbox)
    add_unmerged_commit(path)
    stub = sandbox[3] / 'git'
    stub.write_text('#!/bin/sh\ncase " $* " in *" merge-base --is-ancestor "*) ;; '
                    '*" merge-base "*) exit 0 ;; esac\nexec '
                    + shutil.which('git') + ' "$@"\n')
    result = run(env)
    assert path.exists()
    assert 'missing merge base' in result.stderr
    assert 'skipped_archive_failed=1' in result.stdout
    assert not list((path.parent / 'archive').iterdir())


@pytest.mark.parametrize('status', ['error', 'cancelled', 'rejected_done'])
def test_old_terminal_dirty_archived_then_reclaimed(sandbox, status):
    path, env = prepare(sandbox, status=status)
    result = run(env)
    assert not path.exists(), result.stdout + result.stderr
    assert 'reclaimed=1' in result.stdout
    assert '+valuable changes' in next((path.parent / 'archive').glob('*.dirty-full.patch')).read_text()
    assert not list((path.parent / 'archive').glob('*.bundle'))


@pytest.mark.parametrize('status', ['running', 'awaiting_approval', 'approved', 'queued'])
def test_all_active_states_preserved_when_aged(sandbox, status):
    path, env = prepare(sandbox, status=status)
    result = run(env)
    assert path.exists(), result.stdout + result.stderr
    assert 'reclaimed=0' in result.stdout
    assert 'archived=0' in result.stdout


@pytest.mark.parametrize('guard', ['recent_completion', 'ignored'])
def test_terminal_dirty_retention_guards(sandbox, guard):
    path, env = prepare(sandbox, status='error')
    if guard == 'recent_completion':
        stamp = int(time.time()) - 3600
        (sandbox[3] / 'psql').write_text(
            f"#!/bin/sh\necho 'runner-done|error|error|{stamp}|'\n")
    else:
        (path.parent / 'repo/.git/info/exclude').write_text('artifact\n')
    result = run(env)
    assert path.exists(), result.stdout + result.stderr
    assert 'reclaimed=0' in result.stdout


def test_orphan_inventory_bounded_with_totals(sandbox):
    path, env = prepare(sandbox, orphan=True)
    for i in range(250):
        (path / f'entry-{i:03d}').write_text('abc')
    (path / 'multiline\nname').write_text('x')
    total_files = [p for p in path.rglob('*') if p.is_file()]
    expected_bytes = sum(p.stat().st_size for p in total_files)
    stamp = time.time() - 200 * 3600
    for item in [*path.rglob('*'), path]:
        os.utime(item, (stamp, stamp))
    result = run(env)
    assert not path.exists(), result.stdout + result.stderr
    inventory = result.stdout.splitlines()
    inventory = inventory[:next(i for i, line in enumerate(inventory)
                                if line.startswith('[reclaim-wt] removed orphan='))]
    assert len(inventory) == 201
    assert inventory[-1] == (f'[reclaim-wt] orphan inventory total_files={len(total_files)} '
                             f'total_bytes={expected_bytes}')


@pytest.mark.parametrize('kind', ['dirty_bytes', 'commit_count', 'remaining_free'])
def test_archive_estimate_accounts_for_content_and_remaining_free(sandbox, kind):
    path, env = prepare(sandbox)
    if kind == 'dirty_bytes':
        (path / 'artifact').write_bytes(b'x' * 1024 * 1024)
        stamp = time.time() - 200 * 3600
        os.utime(path / 'artifact', (stamp, stamp))
        env['RECLAIM_ARCHIVE_MAX_MB'] = '1'
    elif kind == 'commit_count':
        add_unmerged_commit(path)
        add_unmerged_commit(path)
        env['RECLAIM_ARCHIVE_MAX_MB'] = '1'
    else:
        # Free is currently above the floor, but the predicted archive crosses it.
        stub = sandbox[3] / 'df'
        stub.write_text("#!/bin/sh\nprintf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n/dev/x 20000 10000 10241 50%% /tmp\\n'\n")
        stub.chmod(0o755)
        env['RECLAIM_ARCHIVE_MIN_FREE_MB'] = '10'
    result = run(env)
    assert path.exists(), result.stdout + result.stderr
    assert 'skipped_archive_failed=1' in result.stdout
    assert ('exceeds maximum' if kind != 'remaining_free' else 'below minimum') in result.stderr
    assert not list((path.parent / 'archive').iterdir())
