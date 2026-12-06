"""GO100 scope 파싱과 호출별 환경 격리를 검증한다 (jq 없이 실행)."""
import shlex

import pytest

from tests.unit.test_runner_go100_release_units import (
    ROOT, SOURCE, function, run, without_jq,
)

DEPLOY_EXAMPLE = 'GO100_RELEASE_SCOPE=card119_only GO100_RELEASE_TRADING_UNITS=card119 bash deploy-go100.sh ...'


@pytest.mark.parametrize('instruction,expected', [
    ('GO100_RELEASE_SCOPE: api_only', 'api_only'),
    ('GO100_RELEASE_SCOPE: background_only', 'background_only'),
    ('GO100_RELEASE_SCOPE: full', 'full'),
    ('GO100_RELEASE_SCOPE: card119_only\nGO100_RELEASE_TRADING_UNITS: card119', 'card119_only'),
    ('GO100_RELEASE_SCOPE: full\nGO100_RELEASE_SCOPE: full', 'full'),
    ('TITLE: x\n' * 19 + ' GO100_RELEASE_SCOPE : api_only\r', 'api_only'),
    ('TITLE: x\n' * 20 + 'GO100_RELEASE_SCOPE: bogus', ''),
    ('TITLE: release\n## 실행 예시\n' + DEPLOY_EXAMPLE, ''),
    ('TITLE: release\n## 본문\nGO100_RELEASE_SCOPE: bogus', ''),
    ('```sh\nGO100_RELEASE_SCOPE: bogus\n```', ''),
    ('GO100_RELEASE_SCOPE: card119_only GO100_RELEASE_TRADING_UNITS=card119', ''),
    ('문장 중간 GO100_RELEASE_SCOPE=background_only', ''),
    ('"GO100_RELEASE_SCOPE=full"\n`GO100_RELEASE_SCOPE=api_only`', ''),
])
def test_parse(instruction, expected):
    result = run('go100_release_scope_from_instruction ' + shlex.quote(instruction))
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


@pytest.mark.parametrize('entrypoint', ['pre_validate', 'deploy_job'])
@pytest.mark.parametrize('instruction,error,detail', [
    ('GO100_RELEASE_SCOPE: bogus', 'invalid_go100_release_scope', 'bogus'),
    ('GO100_RELEASE_SCOPE:', 'invalid_go100_release_scope', "''"),
    ('GO100_RELEASE_SCOPE: full\nGO100_RELEASE_SCOPE: api_only', 'invalid_go100_release_scope', 'full / api_only'),
    ('GO100_RELEASE_SCOPE: api_only\nGO100_RELEASE_TRADING_UNITS: card119', 'invalid_go100_release_combo', 'scope=api_only, units=card119'),
    ('GO100_RELEASE_SCOPE: background_only\nGO100_RELEASE_TRADING_UNITS: card119', 'invalid_go100_release_combo', 'scope=background_only, units=card119'),
    ('GO100_RELEASE_SCOPE: card119_only\nGO100_RELEASE_TRADING_UNITS: all', 'invalid_go100_release_combo', 'scope=card119_only, units=all'),
    ('GO100_RELEASE_SCOPE: card119_only\nGO100_RELEASE_TRADING_UNITS: none', 'invalid_go100_release_combo', 'scope=card119_only, units=none'),
    ('GO100_RELEASE_SCOPE: card119_only', 'invalid_go100_release_combo', 'scope=card119_only, units=미지정'),
])
def test_job_rejects_invalid_release_values(entrypoint, instruction, error, detail):
    library = function('deploy_job') if entrypoint == 'deploy_job' else ''
    result = run(library + f'''
instruction={shlex.quote(instruction)}
get_job_instruction() {{ printf '%s' "$instruction"; }}
_fail_job() {{ printf '%s\\n' "$3" "$4"; }}
resolve_project_workdir() {{ return 99; }}
fail_invalid_aads_target() {{ echo reached_workdir; }}
{entrypoint} job GO100 session "$instruction"
''')
    assert result.returncode == 1
    error_code, message = result.stdout.splitlines()
    assert error_code == error
    assert detail in message
    if error == 'invalid_go100_release_scope':
        assert 'api_only, background_only, full, card119_only' in message


@pytest.mark.parametrize('scope,units', [
    ('api_only', 'none'), ('api_only', 'all'), ('background_only', 'none'),
    ('full', 'card119'), ('card119_only', 'card119'), ('', ''),
])
def test_deploy_job_receives_valid_release_values(scope, units):
    instruction = f'GO100_RELEASE_SCOPE: {scope}\nGO100_RELEASE_TRADING_UNITS: {units}' if scope else DEPLOY_EXAMPLE
    result = run(function('deploy_job') + f'''
get_job_instruction() {{ printf '%s' {shlex.quote(instruction)}; }}
resolve_project_workdir() {{ return 1; }}
fail_invalid_aads_target() {{ printf '%s:%s\\n' "$_go100_release_scope" "$_go100_release_units"; }}
_fail_job() {{ echo unexpected; }}
deploy_job job GO100 session
''')
    assert result.returncode == 1
    assert result.stdout.strip() == f'{scope}:{units}'


@pytest.mark.parametrize('instruction,expected', [
    ('CEO_APPROVED_DEPLOYMENT: true', 'deploy_requires_deploy_only_header'),
    ('CEO_APPROVED_DEPLOYMENT: true\nDEPLOY_ONLY: false', 'deploy_requires_deploy_only_header'),
    ('CEO_APPROVED_DEPLOYMENT: true\n' + 'TITLE: x\n' * 19 + 'DEPLOY_ONLY: true', 'deploy_requires_deploy_only_header'),
    ('CEO_APPROVED_DEPLOYMENT: true\n```text\nDEPLOY_ONLY: true\n```', 'deploy_requires_deploy_only_header'),
    ('CEO_APPROVED_DEPLOYMENT: true\nDEPLOY_ONLY: true', 'reached_workdir'),
    pytest.param('CEO_APPROVED_DEPLOYMENT: true\nDEPLOY_ONLY: true\n## 본문\n' + '설명\n' * 12000,
                 'reached_workdir', id='long-deploy-only-instruction'),
    ('CEO_APPROVED_DEPLOYMENT: false', 'reached_workdir'),
    ('## 예시\nCEO_APPROVED_DEPLOYMENT: true', 'reached_workdir'),
    ('```text\nCEO_APPROVED_DEPLOYMENT: true\n```', 'reached_workdir'),
    ('TITLE: x\n' * 20 + 'CEO_APPROVED_DEPLOYMENT: true', 'reached_workdir'),
])
def test_ceo_approval_requires_deploy_only_header(instruction, expected):
    result = run('''
resolve_project_workdir() { return 1; }
fail_invalid_aads_target() { echo reached_workdir; }
_fail_job() { printf '%s\n' "$3" "$4"; }
pre_validate job GO100 session ''' + shlex.quote(instruction))
    assert result.returncode == 1
    assert result.stdout.splitlines()[0] == expected
    if expected == 'deploy_requires_deploy_only_header':
        assert 'DEPLOY_ONLY: true 헤더로 재제출' in result.stdout


@pytest.mark.parametrize('remote', [False, True])
@pytest.mark.parametrize('scope,units', [
    ('background_only', 'none'), ('full', 'card119'), ('card119_only', 'card119'), ('', ''),
])
def test_queue_environment_and_job_isolation(tmp_path, remote, scope, units):
    script = tmp_path / 'deploy-go100.sh'
    script.write_text('''#!/bin/bash
case "$1" in
queue-release)
    printf '%s:%s\\n' "${GO100_RELEASE_SCOPE-unset}" "${GO100_RELEASE_TRADING_UNITS-unset}"
    ;;
esac
''')
    script.chmod(0o755)
    allowlist = next(line for line in SOURCE.splitlines() if line.startswith('GO100_DEPLOY_ENV_PASS_RE='))
    result = run(function('go100_deploy_remote_script') + '\n' + allowlist + f'''
GO100_DEPLOY_REMOTE_FUNCS=(go100_release_combo_valid go100_remote_queue_release)
GO100_DEPLOY_REMOTE_VARS=()
transport() {{ bash -s; }}
export -f transport
timeout() {{ shift 2; "$@"; }}
GO100_DEPLOY_SSH_BIN=transport
GO100_DEPLOY_SSH_HOST={'stub' if remote else "''"}
GO100_DEPLOY_SSH_CONNECT_TIMEOUT=1
GO100_DEPLOY_SSH_TIMEOUT=10
sha={'a' * 40}
expected=$(git hash-object --no-filters -- '{script}')
job() {{
    local _go100_release_scope='{scope}' _go100_release_units='{units}'
    go100_deploy_call go100_remote_queue_release '{tmp_path}' "$sha" "$expected" "$_go100_release_units" "$_go100_release_scope"
}}
job
printf 'daemon:%s:%s\\n' "${{GO100_RELEASE_SCOPE-unset}}" "${{GO100_RELEASE_TRADING_UNITS-unset}}"
export GO100_RELEASE_SCOPE=full GO100_RELEASE_TRADING_UNITS=all
go100_deploy_call go100_remote_queue_release '{tmp_path}' "$sha" "$expected" '' ''
''')
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f'{scope or "unset"}:{units or "unset"}', 'daemon:unset:unset', 'unset:unset']


@pytest.mark.parametrize('units', ['all', 'none', ''])
def test_queue_rejects_card119_scope_without_card119_units(units):
    result = run(function('go100_queue_backend_release') + f'''
git() {{ echo unexpected_git; }}
go100_deploy_call() {{ echo unexpected_dispatch; }}
go100_queue_backend_release {'a' * 40} /source {shlex.quote(units)} card119_only
printf 'backend=%s\\n' "$?"
go100_remote_queue_release /runtime {'a' * 40} {'b' * 40} {shlex.quote(units)} card119_only
printf 'remote=%s\\n' "$?"
''')
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['backend=3', 'remote=3']


def test_wiring():
    assert (ROOT / 'scripts/pipeline-runner.sh.local').read_text() == SOURCE
    for sha in ('current_sha', 'rollback_sha'):
        assert f'go100_queue_backend_release "${sha}" "$worktree_dir" "$_go100_release_units" "$_go100_release_scope"' in SOURCE
    assert 'GO100_BACKEND_RELEASE_DEFERRED units=${_units:-unspecified} scope=${_scope:-unspecified}' in SOURCE


STUB_NO_SCOPE = '''#!/bin/bash
case "$1" in
queue-release)
    echo CALLED
    ;;
esac
'''


def _legacy_prelude(tmp_path, remote):
    """GO100_RELEASE_SCOPE 문자열을 모르는 구판 스크립트와 원격 호출 환경."""
    script = tmp_path / 'deploy-go100.sh'
    script.write_text(STUB_NO_SCOPE)
    script.chmod(0o755)
    allowlist = next(line for line in SOURCE.splitlines() if line.startswith('GO100_DEPLOY_ENV_PASS_RE='))
    prelude = function('go100_deploy_remote_script') + '\n' + allowlist + f'''
GO100_DEPLOY_REMOTE_FUNCS=(go100_release_combo_valid go100_remote_queue_release)
GO100_DEPLOY_REMOTE_VARS=()
transport() {{ bash -s; }}
export -f transport
timeout() {{ shift 2; "$@"; }}
GO100_DEPLOY_SSH_BIN=transport
GO100_DEPLOY_SSH_HOST={'stub' if remote else "''"}
GO100_DEPLOY_SSH_CONNECT_TIMEOUT=1
GO100_DEPLOY_SSH_TIMEOUT=10
GO100_REPO_DIR='{tmp_path}'
sha={'a' * 40}
expected=$(git hash-object --no-filters -- '{script}')
git() {{
    if [[ "$3" == rev-parse ]]; then printf '%s\\n' "$expected"; else command git "$@"; fi
}}
'''
    return prelude


@pytest.mark.parametrize('remote', [False, True])
def test_unsupported_scope_fails_closed(tmp_path, remote):
    prelude = _legacy_prelude(tmp_path, remote)
    result = run(prelude + f'''
go100_deploy_call go100_remote_queue_release '{tmp_path}' "$sha" "$expected" none api_only
echo "rc=$?"
go100_deploy_call go100_remote_queue_release '{tmp_path}' "$sha" "$expected" none ''
echo "rc=$?"
''')
    assert result.returncode == 0, result.stderr
    # scope 지정: queue-release 미호출(CALLED 없음) + 고유 rc=7. scope 빈값: 기존 동작대로 호출.
    assert result.stdout.splitlines() == ['rc=7', 'CALLED', 'rc=0']


@pytest.mark.parametrize('remote', [False, True])
def test_backend_release_reports_scope_unsupported(tmp_path, remote):
    prelude = _legacy_prelude(tmp_path, remote)
    result = run(prelude + function('go100_queue_backend_release') + '''
log() { echo "LOG:$*"; }
post_to_chat() { echo "CHAT:$*"; }
job_id=j; session_id=s
go100_queue_backend_release "$sha" "$GO100_REPO_DIR" none api_only
echo "rc=$?"
go100_queue_backend_release "$sha" "$GO100_REPO_DIR" none ''
echo "rc=$?"
''')
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    logs = [x for x in out if x.startswith('LOG:')]
    chats = [x for x in out if x.startswith('CHAT:')]
    assert 'reason=release_scope_unsupported' in logs[0] and 'scope=api_only' in logs[0]
    assert 'release_scope_unsupported' in chats[0]
    assert 'release_queued' in logs[1] and 'release_scope_unsupported' not in logs[1]
    assert 'CALLED' in out
    assert out.count('CALLED') == 1
