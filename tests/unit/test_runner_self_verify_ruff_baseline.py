"""ruff 자체 검증은 시작 기준 커밋보다 늘어난 오류만 실패로 본다."""
import re
import shutil
import sys

import pytest

from tests.unit.test_runner_self_verify_ruff_scope import BARE, SOURCE, Repo

# 'DUP 이름' 줄은 F811, 'UNDEF 이름' 줄은 F821 로 알리는 대역. 실제 ruff 처럼 F811 메시지에 줄 번호를 넣는다.
FAKE_RUFF = r'''#!%s
import json, os, re, sys
args, mode, stdin_name, targets = sys.argv[2:], "full", None, []
i = 0
while i < len(args):
    if args[i] == "--select":
        i += 1
    elif args[i] == "--output-format":
        i += 1
        mode = args[i]
    elif args[i] == "--stdin-filename":
        i += 1
        stdin_name = args[i]
    elif args[i] not in ("-", "--") and not args[i].startswith("-"):
        targets.append(args[i])
    i += 1
if mode == "json" and os.environ.get("RUFF_JSON_BROKEN"):
    print("not json")
    sys.exit(1)
sources = []
if stdin_name:
    if os.environ.get("RUFF_STDIN_RC"):
        sys.exit(int(os.environ["RUFF_STDIN_RC"]))
    sources.append((stdin_name, sys.stdin.read()))
for target in targets:
    names = [target]
    if os.path.isdir(target):
        names = [os.path.join(d, f) for d, _, fs in os.walk(target) for f in fs if f.endswith(".py")]
    sources += [(name, open(name).read()) for name in names]
rows = []
for name, text in sources:
    for number, line in enumerate(text.splitlines(), 1):
        match = re.match(r"(DUP|UNDEF) (\w+)", line)
        if match:
            code, message = ("F811", f"Redefinition of unused `{match[2]}` from line {number - 1}: `{match[2]}` redefined here") \
                if match[1] == "DUP" else ("F821", f"Undefined name `{match[2]}`")
            rows.append({"code": code, "message": message, "filename": os.path.abspath(name), "location": {"row": number, "column": 1}})
print(json.dumps(rows) if mode == "json" else "\n".join(f'{r["filename"]}:{r["location"]["row"]} {r["code"]}' for r in rows))
sys.exit(1 if rows else 0)
''' % sys.executable
OLD = 'x = 1\nDUP db\ny = 2\n'
# 대역이 아닌 실제 이벤트 기록 함수. 안에서 =~ 를 써서 호출한 쪽의 BASH_REMATCH 를 덮어쓴다.
REAL_EVENT = re.search(r'^record_runner_event\(\) \{\n.*?^\}', SOURCE, re.M | re.S).group()


@pytest.fixture
def repo(tmp_path):
    repo = Repo(tmp_path)
    (repo.bin / 'ruff').write_text(FAKE_RUFF)
    repo.write('app/keep.py', OLD)
    repo.write('app/untouched.py', 'UNDEF ghost\n')
    repo.base = repo.commit()
    return repo


def events(repo):
    return repo.events.read_text()


@pytest.mark.parametrize('command', [BARE, f'{BARE} app/keep.py', f'{BARE} -- app/keep.py', f'{BARE} .',
                                     f'{BARE} --output-format concise app/keep.py'])
def test_moved_old_error_passes_and_is_reported(repo, command):
    repo.write('app/keep.py', '# 줄 하나 추가\n' + OLD)
    repo.commit()
    out = repo.verify(f'`{command}`')
    existing = 2 if command.endswith(' .') else 1
    assert out.startswith('✅ 러너 자체 검증 통과 (명령 1건)')
    assert 'RC:0 BAD:0' in out
    assert f'새 오류 0건, 시작 기준에도 있던 오류 {existing}건' in out.split('RC:')[0]
    assert f'새 오류 0건, 시작 기준에도 있던 오류 {existing}건' in out.split('RC:')[1]
    assert f'EVENT:self_verify_ruff_compared:{{"new":0,"existing":{existing}}}' in events(repo)
    assert 'FAIL:' not in events(repo)


@pytest.mark.parametrize(('text', 'shown'), [
    (OLD + 'DUP db\n', 'F811 Redefinition of unused `db` from line N: `db` redefined here — 기준 1건 → 지금 2건 (줄 2, 4)'),
    (OLD + 'DUP cache\n', 'F811 Redefinition of unused `cache` from line N: `cache` redefined here — 기준 0건 → 지금 1건 (줄 4)'),
    (OLD + 'UNDEF db\n', 'F821 Undefined name `db` — 기준 0건 → 지금 1건 (줄 4)'),
])
def test_added_error_fails_and_names_only_the_new_one(repo, text, shown):
    repo.write('app/keep.py', text)
    repo.commit()
    out = repo.verify(f'`{BARE} .`')
    assert 'RC:1' in out
    assert 'FAIL:self_verify_failed:' in events(repo)
    assert 'app/keep.py: ' + shown in events(repo)
    assert '새 오류 1건, 시작 기준에도 있던 오류 2건' in events(repo)
    assert 'ghost' not in events(repo)


@pytest.mark.parametrize(('text', 'result', 'counts'), [
    (OLD + 'DUP cache\n', 'RC:1 BAD:1', '{"new":1,"existing":1}'),
    ('# 줄 추가\n' + OLD, 'RC:0 BAD:0', '{"new":0,"existing":1}'),
])
def test_real_event_recording_does_not_change_the_verdict(repo, text, result, counts):
    repo.write('app/keep.py', text)
    repo.commit()
    out = repo.shell(REAL_EVENT + '''
db_exec() { echo t; }
db_update() { printf '%s\\n' "$1" >> "$EVENTS"; }
rc=0; pre_review_self_verify job session "$DIR" "$INST" "$BASE" || rc=$?; echo "RC:$rc BAD:$SELF_VERIFY_BAD"
''', f'## 검증 명령\n`{BARE}`\n')
    assert result in out
    assert 'INSERT INTO pipeline_runner_events' in events(repo) and counts in events(repo)


def test_error_swapped_for_another_is_new(repo):
    repo.write('app/keep.py', OLD.replace('DUP db', 'DUP cache'))
    repo.commit()
    assert 'RC:1' in repo.verify(f'`{BARE}`')
    assert '새 오류 1건, 시작 기준에도 있던 오류 0건' in events(repo)


def test_renamed_file_is_compared_with_its_old_path(repo):
    body = ''.join(f'v{i} = {i}\n' for i in range(20))
    repo.write('app/before.py', body + 'DUP db\n')
    repo.base = repo.commit()
    repo.git('mv', 'app/before.py', 'app/이름 변경.py')
    repo.write('app/이름 변경.py', '# 줄 추가\n' + body + 'DUP db\n')
    repo.commit()
    assert 'RC:0 BAD:0' in repo.verify(f'`{BARE}`')


@pytest.mark.parametrize('kind', ['new', 'symlink'])
def test_file_without_regular_base_version_counts_as_new(repo, kind):
    if kind == 'symlink':
        (repo.dir / 'app/new.py').symlink_to('keep.py')
        repo.base = repo.commit()
        (repo.dir / 'app/new.py').unlink()
    repo.write('app/new.py', 'DUP other\n')
    repo.commit()
    assert 'RC:1' in repo.verify(f'`{BARE}`')
    assert '새 오류 1건, 시작 기준에도 있던 오류 0건' in events(repo)


@pytest.mark.parametrize(('base', 'options', 'env', 'reason'), [
    ('', '', {}, '시작 기준 커밋을 알 수 없음'),
    ('0' * 40, '', {}, '시작 기준과 비교하지 못함'),
    (None, '', {'RUFF_JSON_BROKEN': '1'}, '시작 기준과 비교하지 못함'),
    (None, '', {'RUFF_STDIN_RC': '2'}, '시작 기준과 비교하지 못함'),
    (None, ' --statistics', {}, '비교를 지원하지 않는 옵션 --statistics'),
])
def test_failed_comparison_is_never_a_pass(repo, base, options, env, reason):
    repo.write('app/keep.py', '# 줄 추가\n' + OLD)
    repo.commit()
    out = repo.verify(f'`{BARE}{options} app/keep.py`', base=base, **env)
    assert 'RC:1' in out
    assert f'시작 기준과 비교하지 못해 전체 오류로 판정({reason})' in events(repo)
    assert 'self_verify_ruff_compared' not in events(repo)
    assert 'self_verify_pass' not in events(repo)


def test_clean_run_is_not_compared(repo):
    repo.write('app/keep.py', 'x = 1\n')
    repo.commit()
    out = repo.verify(f'`{BARE}`')
    assert 'RC:0 BAD:0' in out and 'ruff 비교' not in out


@pytest.mark.skipif(not shutil.which('ruff'), reason='이 환경에 ruff 가 없음')
def test_real_ruff_fixture_import(tmp_path):
    repo = Repo(tmp_path)
    (repo.bin / 'ruff').unlink()
    (repo.bin / 'ruff').symlink_to(shutil.which('ruff'))
    old = 'from fx import db\n\n\ndef test_a(db):\n    assert db\n'
    repo.write('tests/test_a.py', old)
    repo.base = repo.commit()
    repo.write('tests/test_a.py', '# 줄 추가\n' + old)
    repo.commit()
    assert 'RC:0 BAD:0' in repo.verify(f'`{BARE}`')
    more = '\n\ndef test_b(db):{}\n    assert db\n'
    repo.write('tests/test_a.py', old + more.format(''))
    repo.commit()
    assert 'RC:1' in repo.verify(f'`{BARE}`')
    repo.write('tests/test_a.py', old + more.format('  # noqa: F811'))
    repo.commit()
    assert 'RC:0 BAD:0' in repo.verify(f'`{BARE}`')
