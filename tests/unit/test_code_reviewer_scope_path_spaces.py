"""공백이 포함된 허용 경로의 보존 게이트 회귀 시험."""

import unicodedata

import pytest

from app.services import code_reviewer as cr

PATH = "docs/design/한글 설계 문서.md"


def gate(instruction, *paths):
    return cr._precheck_preservation_gate("", instruction, list(paths))


@pytest.mark.parametrize("entry", [PATH, f"`{PATH}`", f"- {PATH}", f"- `{PATH}`"])
def test_allowed_space_path(entry):
    assert gate(f"허용 파일:\n{entry}", PATH) is None


@pytest.mark.parametrize("other", [
    "docs/design/다른 문서.md", "app/main.py", PATH + ".backup",
    "docs/design/앞" + PATH.removeprefix("docs/design/"),
])
def test_other_files_are_rejected(other):
    verdict = gate(f"허용 파일:\n- `{PATH}`", PATH, other)
    assert verdict is not None
    assert verdict.feedback["out_of_scope_files"] == [other]


def test_forbidden_only_path_is_not_allowed():
    instruction = f"허용 파일:\n- app/allowed.py\n수정 금지 목록:\n- {PATH}"
    verdict = gate(instruction, PATH)
    assert verdict is not None
    assert verdict.feedback["out_of_scope_files"] == [PATH]


@pytest.mark.parametrize("decomposed", ["instruction", "changed", "both"])
def test_nfd_path(decomposed):
    nfd = unicodedata.normalize("NFD", PATH)
    instruction_path = nfd if decomposed in ("instruction", "both") else PATH
    changed = nfd if decomposed in ("changed", "both") else PATH
    assert gate(f"허용 파일:\n- {instruction_path}", changed) is None


@pytest.mark.parametrize("instruction, changed", [
    (f"허용 파일:\n- app/a.py\n- 수정 금지: {PATH}", PATH),
    (f"허용 파일:\n- app/a.py\n코드 수정 금지: {PATH}", PATH),
    (f"허용 파일: app/a.py (수정 금지: {PATH})", PATH),
    (f"허용 파일:\n- app/a.py\n- 수정 금지: /root/aads/aads-server/{PATH}", PATH),
    (f"허용 파일: {PATH}", "설계 문서.md"),
    ("허용 파일: docs/a 문서.md 추가본.md", "docs/a 문서.md"),
    (f"허용 파일:\n- app/a.py\n**수정 금지**\n- {PATH}", PATH),
])
def test_partial_or_forbidden_mentions_are_rejected(instruction, changed):
    verdict = gate(instruction, changed)
    assert verdict is not None
    assert verdict.feedback["out_of_scope_files"] == [changed]


@pytest.mark.parametrize("entry", [
    f"1. {PATH}", f"2) '{PATH}'", f'app/a.py, "{PATH}"',
    f"/root/aads/aads-server/{PATH}", f"{PATH} (신규 작성)",
    f"{PATH} — 신규 작성",
])
def test_complete_declared_item_is_allowed(entry):
    assert gate(f"허용 파일: {entry}", PATH) is None


@pytest.mark.parametrize("suffix", [" 추가본.md", " 설명", "(신규 작성)", "— 신규 작성"])
def test_unrecognized_suffix_is_not_allowed(suffix):
    verdict = gate(f"허용 파일: {PATH}{suffix}", PATH)
    assert verdict is not None
    assert verdict.feedback["out_of_scope_files"] == [PATH]


@pytest.mark.parametrize("heading", [
    "수정 금지 목록:", "- 수정 금지:", "**수정 금지**", "변경 금지:",
    "forbidden:", "excluded:", "do not modify:",
])
def test_forbidden_heading_ends_scope_block(heading):
    instruction = f"허용 파일:\n- app/allowed.py\n{heading}\n- {PATH}"
    verdict = gate(instruction, PATH)
    assert verdict is not None
    assert verdict.feedback["out_of_scope_files"] == [PATH]


def test_real_incident_path_is_allowed():
    path = "docs/prd/20261230_AADS_오비스 전 기능 모델 라우팅과 구독 3사 동급 전환 제품 요구사항.md"
    assert gate(f"허용 파일: {path}", path) is None
