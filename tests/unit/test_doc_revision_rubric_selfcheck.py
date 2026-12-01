"""변경 문서의 자동승인 필수 검사와 러너 안내 회귀 검사."""
import re
import subprocess
from pathlib import Path

import pytest

from app.services import doc_review_rubric as rubric

KINDS = dict(plans='plan', prd='prd', specs='spec', design='design',
             architecture='architecture', contracts='contract', tasks='tasks')
COMMAND = 'bash scripts/run_unit_tests.sh tests/unit/test_doc_revision_rubric_selfcheck.py'


def document_kind(path):
    parts = Path(path).parts
    return KINDS.get(parts[1]) if len(parts) >= 3 and parts[0] == 'docs' and parts[-1].endswith('.md') else None


def changed_documents(root):
    def git(*args):
        return subprocess.run(['git', '-C', str(root), *args], check=True,
                              capture_output=True, text=True, timeout=10).stdout
    try:
        git('rev-parse', '--verify', 'origin/main^{commit}')
        paths = git('diff', '--name-only', '--diff-filter=ACMR', '-z', 'origin/main', '--', 'docs/').split('\0')
        paths += git('ls-files', '--others', '--exclude-standard', '-z', '--', 'docs/').split('\0')
    except (OSError, subprocess.SubprocessError):
        result = root / 'RESULT.md'
        if not result.is_file():
            pytest.skip('문서 판본 작업 증거 없음: git/origin/main 접근 불가, RESULT.md 없음')
        text = result.read_text(encoding='utf-8')
        paths = re.findall(r'^DOC_REVISION_FILE:\s*(.+?)\s*$', text, re.M)
        if not paths and not re.search(r'^DOC_REVISION_COUNT: 0\s*$', text, re.M):
            pytest.skip('문서 판본 작업 증거 없음: DOC_REVISION_FILE 없음')
    selected = []
    for path in dict.fromkeys(paths):
        kind = document_kind(path)
        if kind:
            candidate = (root / path).resolve()
            assert candidate.is_relative_to(root.resolve()), f'저장소 밖 문서: {path}'
            assert candidate.is_file(), f'문서 파일 없음: {path}'
            selected.append((candidate, kind))
    return selected


def check_documents(documents, root):
    if not documents:
        pytest.skip('대상 종류의 변경 문서 없음')
    failures = []
    for path, kind in documents:
        checks = rubric.run_checks(kind, path.stem, path.read_text(encoding='utf-8'), 'D2', root=root)
        failures.extend(f'{path}: {c["id"]}: {c["detail"]}' for c in checks
                        if c['id'] in {'required_sections', 'measurable_criteria', 'placeholders'} and not c['ok'])
    assert not failures, '\n'.join(failures)


def test_changed_document_rubric():
    root = Path(__file__).resolve().parents[2]
    check_documents(changed_documents(root), root)


@pytest.mark.parametrize('content,valid', [('# 계획\n## 목표\n달성\n## 범위\n전체\n## 완료기준\n테스트 통과\n## 리스크\n없음', True),
                                         ('# 계획\n## 완료기준\n테스트 통과', False),
                                         ('## 목표\n## 범위\n## 완료기준\n잘 한다\n## 리스크', False),
                                         ('## 목표\n## 범위\n## 완료기준\n테스트 통과 TODO\n## 리스크', False)])
def test_check_documents_examples(tmp_path, content, valid):
    path = tmp_path / '계획.md'
    path.write_text(content)
    if valid:
        check_documents([(path, 'plan')], tmp_path)
    else:
        with pytest.raises(AssertionError):
            check_documents([(path, 'plan')], tmp_path)


def test_no_changes_skips(tmp_path):
    with pytest.raises(pytest.skip.Exception):
        check_documents([], tmp_path)


def test_fallback_requires_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(pytest.skip.Exception):
        changed_documents(tmp_path)
    path = tmp_path / 'docs/plans/계획.md'
    path.parent.mkdir(parents=True)
    path.write_text('# 계획')
    (tmp_path / 'RESULT.md').write_text('DOC_REVISION_FILE: docs/plans/계획.md\n')
    assert changed_documents(tmp_path) == [(path, 'plan')]
    (tmp_path / 'RESULT.md').write_text('DOC_REVISION_COUNT: 0\n')
    assert changed_documents(tmp_path) == []


@pytest.mark.parametrize('directory,kind', KINDS.items())
def test_kind_mapping(directory, kind):
    assert document_kind(f'docs/{directory}/한글.md') == kind
    assert document_kind('docs/reports/보고.md') is None


@pytest.mark.parametrize('kind', [*rubric.REQUIRED_SECTIONS, 'report', None])
@pytest.mark.parametrize('builder', ['revise', 'split', 'fix', 'investigate'])
def test_builder_guidance(kind, builder):
    from app.services import doc_auto_fix as fix
    from app.services import doc_auto_resolve as resolve
    head = dict(document_key='sample', kind=kind)
    revision = dict(id='rev', title='계획', content='# 본문', version='1.0.0')
    if builder == 'fix':
        output = fix.build_instruction('AADS', head, revision, fix.FixPlan('fix', round=1))
    else:
        output = getattr(resolve, f'build_{builder}_instruction')('AADS', head, revision, '지적')
    if kind in rubric.REQUIRED_SECTIONS:
        for name, words in rubric.REQUIRED_SECTIONS[kind]:
            assert f'- {name} (제목 허용 단어: {", ".join(words)})' in output
        assert '명령·수치·테스트' in output
        assert 'TODO·TBD·미정·??? 금지' in output
        assert f'`{COMMAND}`' in output
    else:
        assert '문서 종류별 필수 절 안내' not in output
        assert COMMAND not in output
    for command in re.findall(r'`([^`\n]+)`', output):
        if re.search(r'pytest|run_unit_tests\.sh', command):
            assert 'tests/unit/test_doc_revision_rubric_selfcheck.py' in command


def test_git_discovery(tmp_path, monkeypatch):
    from types import SimpleNamespace
    path = tmp_path / 'docs/plans/계획.md'
    path.parent.mkdir(parents=True)
    path.write_text('# 계획')
    outputs = iter(['sha\n', 'docs/plans/계획.md\0docs/reports/보고.md\0', 'docs/plans/계획.md\0'])
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=next(outputs)))
    assert changed_documents(tmp_path) == [(path, 'plan')]
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=''))
    with pytest.raises(pytest.skip.Exception):
        check_documents(changed_documents(tmp_path), tmp_path)


@pytest.mark.parametrize('git_error', [FileNotFoundError(), subprocess.CalledProcessError(128, ['git'])])
@pytest.mark.parametrize('result_text', [None, '# 코드 수정 결과\n'])
def test_code_only_without_document_evidence_skips(tmp_path, monkeypatch, git_error, result_text):
    def unavailable(*args, **kwargs):
        raise git_error
    monkeypatch.setattr(subprocess, 'run', unavailable)
    if result_text is not None:
        (tmp_path / 'RESULT.md').write_text(result_text, encoding='utf-8')
    with pytest.raises(pytest.skip.Exception, match='문서 판본 작업 증거 없음'):
        check_documents(changed_documents(tmp_path), tmp_path)


def test_explicit_missing_document_still_fails(tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise subprocess.CalledProcessError(128, ['git'])
    monkeypatch.setattr(subprocess, 'run', unavailable)
    (tmp_path / 'RESULT.md').write_text('DOC_REVISION_FILE: docs/plans/없는문서.md\n', encoding='utf-8')
    with pytest.raises(AssertionError, match='문서 파일 없음'):
        changed_documents(tmp_path)
