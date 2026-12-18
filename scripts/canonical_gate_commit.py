#!/usr/bin/env python3
"""정본 게이트 — pre-commit 진입점. shadow는 경고하고 enforce는 차단한다.

스테이징된 docs/(prd|plans|design|contracts)/** 와 docs/reports/**/*.md 추가·수정 파일을 찾아
  1) 노란색 경고를 stderr 로 내고
  2) <git-common-dir>/canonical_gate.log 에 고정 형식으로 append 한다.
     워크트리별 git-dir 이 아니라 공용 디렉터리라서, 러너 워크트리가 폐기돼도 기록이 남는다.

DB 에 접근하지 않는다(commit hook 이 DB 지연으로 느려지거나 막히면 안 된다).
그래서 판정은 항상 `unknown` 이고, 정본 등록 여부는 집계 단계에서 로그의 경로를
project_document_revisions.source_path 와 대조해 가린다(reports/…RESULT.md 참고).

로그 한 줄(탭 구분, 9칸, 형식 버전 CGv1):
  CGv1 \t ts(UTC ISO8601) \t commit \t project \t path \t verdict \t mode \t status(A|M) \t blob_sha

CANONICAL_GATE_MODE=off 이면 아무것도 하지 않는다.
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import subprocess
import sys

# app/services/canonical_gate.py 의 CANDIDATE_PATH_RE 와 같아야 한다.
CANDIDATE_RE = re.compile(r"^(docs/(prd|plans|design|contracts)/|docs/reports/.+\.md$)")
LOG_NAME = "canonical_gate.log"
FORMAT_TAG = "CGv1"
YELLOW = "\033[1;33m"
NC = "\033[0m"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, timeout=5, check=True,
    ).stdout


def _git_common_dir() -> str:
    """워크트리에서도 본체 .git 을 가리킨다. 구 git 이 --git-common-dir 를 모르면 --git-dir 로 대체."""
    try:
        out = _git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        if out:
            return out
    except Exception:
        pass
    return _git("rev-parse", "--git-dir").strip()


def candidates() -> list[tuple[str, str]]:
    """[(status, path)] — 스테이징된 추가·수정 중 후보 경로."""
    out = _git("diff", "--cached", "--name-status", "--diff-filter=AM", "-z")
    parts = out.split("\0")
    found = []
    for i in range(0, len(parts) - 1, 2):
        status, path = parts[i], parts[i + 1]
        if CANDIDATE_RE.match(path):
            found.append((status[:1], path))
    return found


def format_line(ts: str, project: str, path: str, mode: str, status: str, blob: str) -> str:
    fields = [FORMAT_TAG, ts, "commit", project, path, "unknown", mode, status, blob]
    return "\t".join(f.replace("\t", " ").replace("\n", " ") for f in fields)


def main() -> int:
    mode = (os.getenv("CANONICAL_GATE_MODE") or "shadow").strip().lower()
    if mode == "off":
        return 0
    if mode not in ("shadow", "enforce"):
        mode = "shadow"
    project = os.getenv("CANONICAL_GATE_PROJECT") or "AADS"
    found = candidates()
    if not found:
        return 0
    ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = []
    for status, path in found:
        try:
            blob = _git("rev-parse", ":" + path).strip()
        except Exception:
            blob = "-"
        lines.append(format_line(ts, project, path, mode, status, blob))
    for _status, path in found:
        if mode == "enforce":
            sys.stderr.write(
                f"  {YELLOW}[정본 게이트] {path} — 커밋 차단: 정본(project_document_heads)에 "
                f"먼저 등록하고 이 후보 문서를 커밋 대상에서 제외하세요.{NC}\n"
            )
        else:
            sys.stderr.write(
                f"  {YELLOW}[정본 게이트] {path} — 정본(project_document_heads) 등록 여부를 "
                f"hook 에서는 확인하지 않습니다. 정본 없이 만든 문서면 등록하세요 (그림자 모드: 차단 없음){NC}\n"
            )
    log_path = os.path.join(_git_common_dir(), LOG_NAME)
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return 1 if mode == "enforce" else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        enforce = (os.getenv("CANONICAL_GATE_MODE") or "shadow").strip().lower() == "enforce"
        action = "커밋 차단" if enforce else "건너뜀 (그림자 모드: 차단 없음)"
        sys.stderr.write(f"  [정본 게이트] {action} ({type(exc).__name__})\n")
        sys.exit(1 if enforce else 0)
