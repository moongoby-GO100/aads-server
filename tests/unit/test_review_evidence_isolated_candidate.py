"""격리 검증 어댑터의 후보 선택/복제/gitleaks 게이트를 실제 Git 저장소로 검증한다.

mock 성공으로 대체하지 않는다. 필수 도구(git, gitleaks)가 없으면 skip 이 아니라 실패한다.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(os.environ.get('REVIEW_EVIDENCE_SCRIPT', ROOT / 'scripts/verify_review_evidence_isolated.sh'))


def test_required_tools_present():
    for tool in ('git', 'gitleaks', 'python3', 'bash', 'timeout', 'sha256sum'):
        assert shutil.which(tool), f'필수 도구 없음: {tool} (skip 하지 않고 실패)'


def test_adapter_exposes_candidate_functions_and_no_bypass():
    src = SCRIPT.read_text()
    for name in ('ev_select', 'ev_clone', 'ev_verify_snapshot', 'ev_gitleaks_gate'):
        assert f'{name}()' in src, f'{name} 없음 — 취약한 부모 어댑터'
    assert 'ls-files -m -o -d' not in src
    assert 'gitleaks_gate: ' in src and 'git --staged --no-banner --redact' in src
    assert '--no-verify' not in src and 'ALLOW_' not in src


def git(cwd, *args, **kw):
    return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, **kw)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / 'src'
    r.mkdir()
    git(r, 'init', '-q', '-b', 'main')
    git(r, 'config', 'user.name', 't')
    git(r, 'config', 'user.email', 't@t')
    git(r, 'config', 'commit.gpgsign', 'false')
    (r / 'a.txt').write_text('a0\n')
    (r / 'b.txt').write_text('b0\n')
    (r / 'ren.txt').write_text('ren\n')
    (r / 'sp ace.txt').write_text('s0\n')
    (r / 'bin.dat').write_bytes(b'\x00\x01\x02')
    git(r, 'add', '-A')
    git(r, 'commit', '-qm', 'one')
    (r / 'c.txt').write_text('c\n')
    git(r, 'add', '-A')
    git(r, 'commit', '-qm', 'two')
    return r


def lib(root, body, tmp_path, **env):
    # source 전용 가드가 없는 어댑터는 source 하면 본체(docker 실행)가 돌므로 실행하지 않고 실패시킨다.
    if 'REVIEW_EVIDENCE_SOURCE_ONLY' not in SCRIPT.read_text():
        pytest.fail('어댑터에 후보 함수/SOURCE_ONLY 가드 없음 — 취약한 부모 어댑터')
    full = {**os.environ, 'REVIEW_EVIDENCE_SOURCE_ONLY': '1', 'TMPDIR': str(tmp_path)}
    full.pop('REVIEW_EVIDENCE_BASE', None)
    full.update(env)
    clone = tmp_path / 'clone'
    clone.mkdir(exist_ok=True)
    script = f'source {SCRIPT}\n{body}'
    return subprocess.run(['bash', '-c', script, 'x', str(root), str(clone)], capture_output=True, text=True, env=full)


FULL = 'ev_select "$1" && ev_clone "$1" "$2" && ev_verify_snapshot "$1" && echo "STAGED:$(git -C "$REPO" diff --cached --name-status --no-renames | tr "\\n" ";")"'


def ok(res):
    assert res.returncode == 0, res.stdout + res.stderr
    return res.stdout


def test_vulnerable_parent_selection_misses_staged_only(repo):
    (repo / 'a.txt').write_text('a1\n')
    git(repo, 'add', 'a.txt')
    old = git(repo, 'ls-files', '-m', '-o', '-d', '--exclude-standard').stdout
    assert old == b''  # 부모 방식은 staged-only 를 놓친다


def test_staged_only_is_worktree_mode_and_hash_equal(repo, tmp_path):
    (repo / 'a.txt').write_text('a1\n')
    git(repo, 'add', 'a.txt')
    out = ok(lib(repo, FULL + '\necho "MODE:$MODE"\n[ "$(ev_staged_hash "$1")" = "$(ev_staged_hash "$REPO")" ] && echo SAMEHASH', tmp_path))
    assert 'MODE:worktree' in out and 'staged=1' in out and 'STAGED:M\ta.txt;' in out and 'SAMEHASH' in out


def test_unstaged_only(repo, tmp_path):
    (repo / 'b.txt').write_text('b1\n')
    out = ok(lib(repo, FULL, tmp_path))
    assert 'unstaged=1' in out and 'STAGED:M\tb.txt;' in out


def test_staged_plus_untracked(repo, tmp_path):
    (repo / 'a.txt').write_text('a1\n')
    git(repo, 'add', 'a.txt')
    (repo / 'new.txt').write_text('n\n')
    out = ok(lib(repo, FULL, tmp_path))
    assert 'STAGED:M\ta.txt;A\tnew.txt;' in out


def test_same_file_staged_and_unstaged_fail_closed(repo, tmp_path):
    (repo / 'a.txt').write_text('a1\n')
    git(repo, 'add', 'a.txt')
    (repo / 'a.txt').write_text('a2\n')
    res = lib(repo, FULL, tmp_path)
    assert res.returncode != 0 and 'fail-closed' in res.stdout


def test_delete_rename_binary_and_odd_names(repo, tmp_path):
    git(repo, 'rm', '-q', 'b.txt')
    git(repo, 'mv', 'ren.txt', 'renamed file.txt')
    (repo / 'bin.dat').write_bytes(b'\x00\xff\xfe\x00bin')
    (repo / 'x\ny.txt').write_text('newline name\n')
    git(repo, 'add', '-A')
    (repo / 'sp ace.txt').unlink()  # unstaged delete
    out = ok(lib(repo, FULL, tmp_path))
    for expect in ('D\tb.txt', 'D\tren.txt', 'A\trenamed file.txt', 'M\tbin.dat', 'D\tsp ace.txt'):
        assert expect in out
    assert 'x\\ny.txt' in out or 'x"\n"y' in out or 'x\ny.txt' in out


def test_executable_bit_and_symlink(repo, tmp_path):
    (repo / 'run.sh').write_text('#!/bin/sh\n')
    (repo / 'run.sh').chmod(0o755)
    (repo / 'lnk').symlink_to('a.txt')
    out = ok(lib(repo, FULL + '\ngit -C "$REPO" ls-files -s | grep -E "run.sh|lnk"', tmp_path))
    assert '100755' in out and '120000' in out


def test_clean_commit_mode_uses_head_parent(repo, tmp_path):
    out = ok(lib(repo, FULL + '\necho "MODE:$MODE"', tmp_path))
    assert 'MODE:commit' in out and 'STAGED:A\tc.txt;' in out


def test_explicit_base_clean(repo, tmp_path):
    base = git(repo, 'rev-parse', 'HEAD~1').stdout.decode().strip()
    out = ok(lib(repo, FULL + '\necho "MODE:$MODE"', tmp_path, REVIEW_EVIDENCE_BASE=base))
    assert 'MODE:commit' in out


def test_base_with_dirty_tree_fail_closed(repo, tmp_path):
    (repo / 'a.txt').write_text('dirty\n')
    res = lib(repo, FULL, tmp_path, REVIEW_EVIDENCE_BASE='HEAD~1')
    assert res.returncode != 0 and '조용히 버리지 않고' in res.stdout


def test_bad_base_and_base_equal_head(repo, tmp_path):
    assert lib(repo, FULL, tmp_path, REVIEW_EVIDENCE_BASE='deadbeefdeadbeef').returncode != 0
    assert lib(repo, FULL, tmp_path, REVIEW_EVIDENCE_BASE='HEAD').returncode != 0


def test_clean_single_commit_has_no_candidate(tmp_path):
    r = tmp_path / 'one'
    r.mkdir()
    git(r, 'init', '-q')
    git(r, 'config', 'user.name', 't')
    git(r, 'config', 'user.email', 't@t')
    (r / 'f').write_text('x')
    git(r, 'add', 'f')
    git(r, 'commit', '-qm', 'c')
    assert lib(r, FULL, tmp_path).returncode != 0


def test_not_a_repo_fails(tmp_path):
    d = tmp_path / 'plain'
    d.mkdir()
    assert lib(d, FULL, tmp_path).returncode != 0


def test_generated_xml_excluded_but_real_sources_kept(repo, tmp_path):
    (repo / '.review-evidence-abc.xml').write_text('<x/>')
    (repo / '.review-evidence-notes.txt').write_text('keep')
    (repo / 'sub').mkdir()
    (repo / 'sub' / '.review-evidence-z.xml').write_text('keep')
    out = ok(lib(repo, FULL, tmp_path))
    assert '.review-evidence-abc.xml' not in out
    assert '.review-evidence-notes.txt' in out and 'sub/.review-evidence-z.xml' in out


def test_only_generated_xml_is_empty_candidate(repo, tmp_path):
    (repo / '.review-evidence-abc.xml').write_text('<x/>')
    out = ok(lib(repo, FULL + '\necho "MODE:$MODE"', tmp_path))
    assert 'MODE:commit' in out  # xml 만으로 worktree 후보가 되지 않는다


def test_snapshot_mismatch_detected_after_source_changes(repo, tmp_path):
    (repo / 'a.txt').write_text('a1\n')
    git(repo, 'add', 'a.txt')
    res = lib(repo, 'ev_select "$1" && ev_clone "$1" "$2" && ev_verify_snapshot "$1" && echo first-ok; '
              'printf tamper >>"$1/a.txt"; ev_verify_snapshot "$1"', tmp_path)
    assert 'first-ok' in res.stdout and res.returncode != 0 and 'mismatch' in res.stdout


def test_original_index_and_config_untouched(repo, tmp_path):
    (repo / 'a.txt').write_text('a1\n')
    git(repo, 'add', 'a.txt')
    (repo / 'n.txt').write_text('n')
    before = (git(repo, 'status', '--porcelain=v1', '-z').stdout, (repo / '.git/config').read_bytes(), (repo / '.git/index').read_bytes())
    ok(lib(repo, FULL, tmp_path))
    after = (git(repo, 'status', '--porcelain=v1', '-z').stdout, (repo / '.git/config').read_bytes(), (repo / '.git/index').read_bytes())
    assert before == after


# ---- gitleaks 게이트 ----
GATE = 'ev_select "$1" && ev_clone "$1" "$2" && ev_gitleaks_gate "$REPO"'


def test_gitleaks_missing_fails_closed(repo, tmp_path):
    (repo / 'a.txt').write_text('a1\n')
    res = lib(repo, GATE, tmp_path, REVIEW_EVIDENCE_GITLEAKS='gitleaks-does-not-exist')
    assert res.returncode != 0 and 'not found' in res.stdout and 'gitleaks_gate: pass' not in res.stdout


@pytest.mark.parametrize('binary', ['/bin/false', '/bin/true'])
def test_scanner_failure_or_no_evidence_fails_closed(repo, tmp_path, binary):
    # 실행 실패(false)·스캔 증거 없는 rc0(true)은 통과로 취급하지 않는다 (통과 주장용 stub 아님).
    (repo / 'a.txt').write_text('a1\n')
    res = lib(repo, GATE, tmp_path, REVIEW_EVIDENCE_GITLEAKS=binary)
    assert res.returncode != 0 and 'gitleaks_gate: pass' not in res.stdout


def test_real_gitleaks_clean_candidate_passes(repo, tmp_path):
    (repo / 'a.txt').write_text('harmless change\n')
    git(repo, 'add', 'a.txt')
    out = ok(lib(repo, GATE, tmp_path))
    assert 'gitleaks_rc=0' in out and 'gitleaks_gate: pass' in out and 'gitleaks_version=' in out


def test_real_gitleaks_detects_synthetic_secret(repo, tmp_path):
    token = 'gh' + 'p_' + 'Zk3Qm9Xv2LrT7wYb5NdA8sJf1HcGe4UoPiVx'  # 합성 값, 조각으로 조립
    (repo / 'leak.py').write_text(f'GITHUB_TOKEN = "{token}"\n')
    res = lib(repo, GATE, tmp_path)
    assert res.returncode != 0 and 'gitleaks_rc=1' in res.stdout and 'gitleaks_gate: pass' not in res.stdout
    assert token not in res.stdout + res.stderr  # --redact
