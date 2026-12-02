"""registry_protect_list.py — 116 실행 슬롯·최근 성공 배포로 보호 목록을 매번 새로 만든다."""
import importlib.util
import stat
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load('registry_protect_list', 'scripts/registry_protect_list.py')
retention = load('registry_retention_for_protect', 'scripts/registry_retention.py')


def digest(i):
    return 'sha256:' + f'{i:064x}'


SLOT_IMAGES = {'aads-server': digest(1), 'aads-server-green': digest(1),
               'aads-dashboard': digest(2), 'aads-dashboard-green': digest(2)}
DB_ROWS = '\n'.join(['api\t%s\t6200' % digest(3),
                     'dashboard\t%s\t6288' % digest(2),
                     'dashboard\t%s\t6286' % digest(4)]) + '\n'


def fake_runner(slots=SLOT_IMAGES, db=DB_ROWS, fail=None):
    calls = []

    def runner(args, timeout=20):
        calls.append(args)
        if args[:2] == ['docker', 'inspect']:
            name = args[-1]
            if fail == name or name not in slots:
                raise m.ProtectError('command failed rc=1: no such container ' + name)
            return slots[name] + '\n'
        if args[:3] == ['docker', 'exec', 'aads-postgres']:
            if fail == 'db':
                raise m.ProtectError('command failed rc=2: psql')
            return db
        raise AssertionError(args)
    runner.calls = calls
    return runner


def always(repo, d):
    return True


def test_builds_list_from_slots_and_recent_success(tmp_path, capsys):
    out = tmp_path / 'registry-protected.txt'
    runner = fake_runner()
    assert m.main(['--output', str(out)], runner=runner, exists=always) == 0
    text = out.read_text()
    assert 'aads-server@%s  # slot aads-server, slot aads-server-green' % digest(1) in text
    assert 'aads-dashboard@%s' % digest(2) in text
    assert 'aads-server@%s  # deploy_runs 6200 api success' % digest(3) in text
    assert 'aads-dashboard@%s  # deploy_runs 6286 dashboard success' % digest(4) in text
    # 슬롯과 최근 배포가 같은 digest 면 한 줄로 합친다.
    assert text.count('aads-dashboard@%s' % digest(2)) == 1
    assert 'slot aads-dashboard, slot aads-dashboard-green, deploy_runs 6288' in text
    assert text.startswith('# registry_protect_list.py generated_at=')
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert 'entries=4 excluded_404=0' in capsys.readouterr().err
    # 4개 슬롯 모두 조회한다.
    inspected = [c[-1] for c in runner.calls if c[:2] == ['docker', 'inspect']]
    assert sorted(inspected) == sorted(SLOT_IMAGES)


def test_output_is_accepted_by_retention_apply(tmp_path):
    out = tmp_path / 'p.txt'
    assert m.main(['--output', str(out)], runner=fake_runner(), exists=always) == 0
    entries = retention.read_protection(str(out), apply=True)
    assert entries == {'aads-server@' + digest(1), 'aads-dashboard@' + digest(2),
                       'aads-server@' + digest(3), 'aads-dashboard@' + digest(4)}


@pytest.mark.parametrize('fail', ['aads-server-green', 'aads-dashboard', 'db'])
def test_any_source_failure_writes_nothing(tmp_path, fail, capsys):
    out = tmp_path / 'p.txt'
    out.write_text('old\n')
    assert m.main(['--output', str(out)], runner=fake_runner(fail=fail), exists=always) == 1
    assert out.read_text() == 'old\n'          # 기존 파일을 덮어쓰지 않는다
    assert list(tmp_path.iterdir()) == [out]   # 임시 파일도 남기지 않는다
    assert 'registry_protect_list:' in capsys.readouterr().err


@pytest.mark.parametrize('slots,db', [
    ({**SLOT_IMAGES, 'aads-server': 'sha256:abc'}, DB_ROWS),
    (SLOT_IMAGES, 'api\tnot-a-digest\t1\n'),
    (SLOT_IMAGES, 'worker\t%s\t1\n' % digest(9)),
    (SLOT_IMAGES, 'api only-two-columns\n'),
])
def test_malformed_values_fail_closed(tmp_path, slots, db):
    out = tmp_path / 'p.txt'
    assert m.main(['--output', str(out)], runner=fake_runner(slots=slots, db=db),
                  exists=always) == 1
    assert not out.exists()


def test_registry_404_is_excluded_as_comment(tmp_path):
    out = tmp_path / 'p.txt'

    def exists(repo, d):
        return d != digest(4)
    assert m.main(['--output', str(out)], runner=fake_runner(), exists=exists) == 0
    text = out.read_text()
    assert '# 레지스트리에 없음(404), 제외: aads-dashboard@%s' % digest(4) in text
    # 제외 항목은 retention 이 읽지 않아야 한다(미매칭으로 전체 삭제 거부를 만들지 않음).
    assert 'aads-dashboard@' + digest(4) not in retention.read_protection(str(out), apply=True)


def test_all_missing_refuses_to_write(tmp_path):
    out = tmp_path / 'p.txt'
    assert m.main(['--output', str(out)], runner=fake_runner(),
                  exists=lambda r, d: False) == 1
    assert not out.exists()


def test_registry_error_other_than_404_fails(tmp_path):
    out = tmp_path / 'p.txt'

    def exists(repo, d):
        raise m.ProtectError('registry HEAD -> 500')
    assert m.main(['--output', str(out)], runner=fake_runner(), exists=exists) == 1
    assert not out.exists()


def test_registry_has_maps_status(monkeypatch):
    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    seen = {}

    def ok(req, timeout):
        seen['url'], seen['method'] = req.full_url, req.get_method()
        return Resp()
    monkeypatch.setattr(m.urllib.request, 'urlopen', ok)
    assert m.registry_has('http://r:5000/', 'aads-server', digest(1)) is True
    assert seen == {'url': 'http://r:5000/v2/aads-server/manifests/' + digest(1), 'method': 'HEAD'}

    def http(code):
        def raiser(req, timeout):
            raise urllib.error.HTTPError(req.full_url, code, 'x', {}, None)
        return raiser
    monkeypatch.setattr(m.urllib.request, 'urlopen', http(404))
    assert m.registry_has('http://r:5000', 'aads-server', digest(1)) is False
    monkeypatch.setattr(m.urllib.request, 'urlopen', http(500))
    with pytest.raises(m.ProtectError):
        m.registry_has('http://r:5000', 'aads-server', digest(1))

    def down(req, timeout):
        raise urllib.error.URLError('refused')
    monkeypatch.setattr(m.urllib.request, 'urlopen', down)
    with pytest.raises(m.ProtectError):
        m.registry_has('http://r:5000', 'aads-server', digest(1))


def test_recent_query_is_success_remote42_per_component():
    sql = m.recent_sql(3)
    assert "status='success'" in sql and "build_path'='remote42'" in sql
    assert 'PARTITION BY component' in sql and 'rn <= 3' in sql


def test_recent_must_be_positive():
    with pytest.raises(SystemExit):
        m.main(['--recent', '0'], runner=fake_runner(), exists=always)


def test_stdout_when_no_output(capsys):
    assert m.main([], runner=fake_runner(), exists=always) == 0
    assert 'aads-server@' + digest(1) in capsys.readouterr().out
