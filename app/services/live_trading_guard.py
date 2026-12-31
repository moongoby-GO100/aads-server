"""실매매 조건 변경을 CEO 승인 전까지 막는다.

2026-09-14. CEO 지시: "실매매조건은 나의 승인후 진행해야지".

**프롬프트로 막지 않는다.** 역할 지침에 "승인 후" 라고 적어 두긴 했지만
그것만으로는 안 막힌다. 같은 날 하루에만 이런 일이 있었다.

    · "릴리스 중 병행 빌드 금지" 를 AGENTS.md 에 써넣은 세션이
      같은 날 그 규칙을 어겨 배포 #414 를 죽였다.
    · `pgrep -f` 자기 매칭을 오류 사전에 등록해 두고도 **다섯 번** 밟았다.
    · 자동 재시도가 스스로를 먹어 resume 요청이 시간당 1,256회까지 갔다.

AGENTS.md 에 이렇게 적혀 있다 — "에이전트는 자기가 쓴 규칙도 어긴다.
두 번 이상 어긴 규칙은 코드 차단으로 옮긴다."

실매매는 돈이 걸린다. 첫 번째부터 코드로 막는다.

## 무엇을 막나

실매매 동작 변경과 비밀 경로 변경을 검사한다. 조사·분석·
백테스트·읽기는 그대로 돈다 — 담당들이 일을 못 하면 하네스가 무의미하다.

    막음:  live_trading/ · order_executor · card_service · risk
           전략 파라미터 · 주문 로직 · 유니버스 설정
    통과:  읽기 · 조회 · 백테스트 · 문서 · 분석 스크립트

## 막으면 어떻게 되나

도구가 실행되지 않고, `agent_permission_requests` 에 승인 요청이 남고,
담당에게는 "승인 대기 중" 이 돌아간다. CEO 가 승인하면 그때 실행한다.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
from datetime import datetime, time
from pathlib import Path
from typing import Any, Dict, NamedTuple, Optional
from zoneinfo import ZoneInfo

import structlog

from app.services import secret_write_gate
from app.services.secret_write_gate import secret_write_required

logger = structlog.get_logger(__name__)

# 기능 스위치. 배포 없이 끌 수 있어야 한다 — 게이트가 정상 작업을 막는
# 상황이 오면 즉시 풀 수 있어야 하고, 그 반대(몰래 꺼져 있음)도 로그로
# 드러나야 한다.
_ENABLED = os.getenv("LIVE_TRADING_GATE_ENABLED", "true").lower() == "true"

# 실매매 동작을 바꾸는 경로. 변경 원장 실측(2026-09-14)에서 뽑았다.
#   live_trading/scalping_entry_engine.py   변경 22건
#   live_trading/live_engine.py             변경 21건
#   routers/go100/card_trades_router.py     변경 20건
#   execution/order_executor.py             변경 13건
#   strategy/card_service.py                변경 11건
# 구분자가 밑줄일 때도 하이픈일 때도 잡아야 한다. 파일은
# `kiwoom_scalping_runner.py` 인데 서비스는 `go100-kiwoom-scalping` 이다.
# 2026-09-14 첫 시험에서 `systemctl restart go100-kiwoom-scalping` 이
# 그대로 통과했다 — 파일만 보고 서비스 이름을 안 봤다.
_GUARDED_PATH = re.compile(
    r"(live[_-]trading|order[_-]executor|card[_-]trades|"
    r"card[_-]service|scalping|kiwoom|position[_-]manager|"
    r"account[_-]sync|live[_-]promotion|paper[_-]trading|"
    # `risk` 는 심볼로만 본다. `[/_-]risk|risk[_-]` 로 두면 `risk_report.md`
    # 같은 문서까지 잡는다.
    r"risk[_-](limit|manager|engine|config|guard))",
    re.IGNORECASE,
)

# 파일을 바꾸거나 원격에서 무언가를 실행하는 도구만 본다.
# 읽기 도구는 아무리 민감한 경로를 봐도 막지 않는다.
_WRITE_TOOLS = {
    "write_remote_file", "patch_remote_file", "db_safe_write",
    "deploy_safe", "pipeline_runner_submit", "delegate_to_agent",
}

# 승인 게이트 자체를 바꾸는 변경은 그 게이트의 목표 사전승인으로 통과할 수
# 없다. 경로는 repo 상대경로 기준이며, agent_permission_requests 를 직접
# 다루는 승인 결정 모듈도 포함한다.
APPROVAL_PROTECTED_PATHS = frozenset({
    "app/services/live_trading_guard.py",
    "app/services/secret_write_gate.py",
    "scripts/run_secret_op.py",
    "scripts/secret_ops/",
    "app/services/next_step_proposals.py",
    "app/services/approval_profiles.py",
    "app/services/approval_card_manager.py",
    "app/services/approval_card_execution.py",
    "app/services/changeset_card_decision.py",
    "app/services/session_auto_approve_policy.py",
    "app/services/db_write_sql_guard.py",
    "app/routers/goals.py",  # approval-policy API
    "app/api/ceo_chat.py",
    "app/api/inbox.py",
    "app/api/project_docs.py",
    "app/services/approval_expiry.py",
    "app/services/browser_login_autosave.py",
    "app/services/goal_workflow_approval.py",
    "app/services/browser_task_gateway.py",
    "app/services/authenticated_site_collector.py",
    "app/services/goal_failure_retry.py",
    "app/services/owner_session_provision.py",
    "app/services/vault_secure_input.py",
    "app/services/ohvis_harness.py",
})


def is_approval_protected_path(blob: str) -> bool:
    """텍스트가 승인 게이트/승인 카드 처리 코드 경로를 대상으로 하는가."""
    normalized = (blob or "").replace("\\", "/").lower()
    return any(path in normalized for path in APPROVAL_PROTECTED_PATHS)


_COMMAND_TOOLS = {"run_remote_command", "pc_execute", "execute_sandbox", "device_command"}

_SECRET_REASON = "비밀 경로 변경은 대표님 직접 승인 필요"
is_secret_path = secret_write_gate.is_secret_path


def _secret_binding(session_id: str, tool_name: str, tool_input: dict[str, Any]) -> str:
    # 원문 전체를 묶는다. 공백, 400자 이후의 차이, 프로젝트 변경도 새 승인 대상이다.
    fields = [session_id, tool_name, tool_input.get("project"), tool_input.get("command")]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()


_LIVE_DEPLOY_CMD = re.compile(
    r"(?:^|[\s/])deploy-go100\.sh\s+(?:deploy|bluegreen|bootstrap|queue-release|rollback)\b",
    re.IGNORECASE,
)
_LIVE_SYSTEMCTL_CMD = re.compile(
    r"\bsystemctl\s+(?:restart|stop|start|reload|daemon-reload)\b[^;&|\n]*\b(?:go100|kis)-[\w.*@-]+",
    re.IGNORECASE,
)

# 명령 안에서 쓰기로 보는 것. 조회는 통과시킨다.
_MUTATING_CMD = re.compile(
    r"(^|[;&|]\s*)(rm|mv|cp|tee|sed\s+-i|systemctl\s+(restart|stop|start)|"
    r"docker\s+(restart|stop|rm)|git\s+(push|checkout|reset)|"
    r"psql[^|]*\b(update|insert|delete|alter|drop)\b|"
    r"python[0-9.]*\s+[^|]*\b(deploy|apply|promote|activate)\b)",
    re.IGNORECASE,
)

# 리다이렉트 판정 (2026-10-15 오탐 실측: 따옴표 속 `<> ` 의 `>`, `> /tmp/x.log`;
# 2026-09-15: `2>/dev/null` 이 쓰기로 판정됨).
#
# 1) 따옴표 문자열은 sh -c, | sh, eval, ssh, xargs 에게는 실행될 코드다.
#    따라서 가림은 읽기 전용 명령과 검사를 통과한 awk 에만 적용한다.
#    읽기 전용 명령의 따옴표 안 글자는 가리고, awk 프로그램은 별도로 안전성을
#    검사한다. 그 밖의 명령은 따옴표 안 코드를 실행할 수 있다.
# 2) 안전한 대상은 `/dev/null`, `&N`(fd 복제), 그리고 `/tmp/` 아래의 평문 경로 중
#    실매매 경로(_GUARDED_PATH)가 아닌 것뿐이다. 따옴표·`$`·백틱·`~`·`..`·글롭이
#    하나라도 있으면 쓰기로 본다. `cd /tmp/…` 는 상대경로 대상을 구해주지 않는다.
_REDIRECT_OP = re.compile(r">>?\|?&?")
_REDIRECT_TOKEN_END = re.compile(r"[\s|&;<>()]")
_SAFE_REDIRECT_TARGET = re.compile(r"^(?:/dev/null|/tmp/[A-Za-z0-9_.@%+=:,/-]+)$")
_SEGMENT_SPLIT = re.compile(r"[;&|\n()`]")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_]\w*=\S*$")
# 명령 앞에 둬도 코드가 되지 않는 환경변수만 면제한다(명시 목록). GIT_EXTERNAL_DIFF·
# GIT_SSH_COMMAND·GIT_CONFIG_*·PAGER 같은 "실행 문자열" 변수는 목록에 없으므로 원문 판정이 된다.
_SAFE_ENV_ASSIGN = re.compile(r"^(?:LC_[A-Z_]+|LANG|TZ|COLUMNS|NO_COLOR)=[A-Za-z0-9_.:+/-]*$")

# 따옴표 인자를 실행하지 않는 읽기 전용 명령.
# sed(`e`/`w`)·awk·find(-exec)·xargs·python·셸류는 일부러 뺐다.
_READONLY_CMDS = frozenset({
    "cd", "grep", "egrep", "fgrep", "cut", "head", "tail", "wc", "echo",
    "printf", "date", "cat", "ls", "pwd", "tr",
})
_READONLY_GIT_SUBCMDS = frozenset({
    "log", "show", "diff", "status", "ls-remote", "rev-parse", "blame", "grep",
    "ls-files", "cat-file", "rev-list", "describe", "shortlog", "merge-base",
})
# 인자 문자열을 그대로 출력할 수 있는 명령. 이들의 출력이 파일로 가면 그 파일이
# 다음 호출에서 실행될 코드일 수 있다(`printf 'echo x > P' > /tmp/e.sh`).
_EMITTER_CMDS = frozenset({"echo", "printf", "date"})

# git 옵션은 허용 목록(화이트리스트)으로만 본다. 목록 밖 옵션이 하나라도 있으면
# 가림을 포기한다. 옵션 이름 접두 매칭은 long option 축약(`--open-files=`)·short
# option 묶음(`-nO'…'`)에 뚫린다.
_GIT_SAFE_LONG_OPTS = frozenset({
    "oneline", "stat", "shortstat", "numstat", "name-only", "name-status", "short",
    "porcelain", "count", "no-color", "color", "line-number", "files-with-matches",
    "files-without-match", "ignore-case", "word-regexp", "fixed-strings",
    "extended-regexp", "perl-regexp", "basic-regexp", "invert-match", "only-matching",
    "grep", "author", "committer", "since", "until", "after", "before", "format",
    "pretty", "graph", "decorate", "no-decorate", "all", "all-match", "abbrev-commit",
    "abbrev", "max-count", "no-merges", "merges", "first-parent", "reverse", "date",
    "cached", "staged", "untracked", "no-index", "heading", "break", "context",
    "after-context", "before-context", "show-function", "function-context", "quiet",
    "null", "full-name", "patch", "no-patch", "follow", "root", "tags", "heads",
    "refs", "get-url", "is-ancestor", "topo-order", "date-order", "ignored",
    "branch", "long", "contains", "match", "always", "dirty", "diff-filter",
    "pickaxe-regex", "numbered", "summary", "left-right", "boundary", "skip",
})
_GIT_SHORT_NOARG = frozenset("abcEFHIilNnPpqrstuvWwz0123456789")
_GIT_SHORT_WITHARG = frozenset("ABCeGLMmSUf")
_QUOTED_WORD = re.compile(r"""^(?:'Q*'|"Q*")$""")


def _git_option_is_safe(word: str) -> bool:
    if "'" in word or '"' in word or "\\" in word or "$" in word:
        return False
    if word.startswith("--"):
        return word[2:].split("=", 1)[0] in _GIT_SAFE_LONG_OPTS
    for ch in word[1:]:
        if ch in _GIT_SHORT_WITHARG:
            return True
        if ch not in _GIT_SHORT_NOARG:
            return False
    return True


def _git_segment_is_readonly(words: list) -> bool:
    if len(words) < 2 or words[1] not in _READONLY_GIT_SUBCMDS:
        return False
    after_dashdash = False
    for w in words[2:]:
        if not after_dashdash and w == "--":
            after_dashdash = True
        elif not after_dashdash and w.startswith("-") and len(w) > 1:
            if not _git_option_is_safe(w):
                return False
        elif "'" in w or '"' in w:
            # 따옴표는 통째로 한 단어일 때(검색어·경로)만 가린다. ls-remote 의 원격
            # 인자는 실행 문자열이 될 수 있으므로 따옴표를 허용하지 않는다.
            if words[1] == "ls-remote" or not _QUOTED_WORD.match(w):
                return False
    return True


def _has_file_redirect(masked: str) -> bool:
    """`/dev/null`·`&N` 이 아닌 곳으로 가는 출력 리다이렉트가 있는가."""
    for m in _REDIRECT_OP.finditer(masked):
        start = m.end()
        while start < len(masked) and masked[start] in " \t":
            start += 1
        end_m = _REDIRECT_TOKEN_END.search(masked, start)
        token = masked[start:end_m.start() if end_m else len(masked)]
        if m.group(0).endswith("&") and re.fullmatch(r"\d+-?|-", token):
            continue
        if token != "/dev/null":
            return True
    return False


def _mask_quoted(cmd: str) -> Optional[str]:
    """따옴표 안 글자를 `Q` 로 덮는다(길이 보존). 균형이 안 맞으면 None.

    명령 치환 `$(…)`·백틱 안은 실행되는 코드이므로 가리지 않고, 중첩은 스택으로
    센다.
    """
    out = []
    stack = ["cmd"]
    i, n = 0, len(cmd)
    while i < n:
        c, top = cmd[i], stack[-1]
        if top == "sq":
            if c == "'":
                stack.pop()
                out.append(c)
            else:
                out.append("Q")
        elif top == "dq":
            if c == "\\" and i + 1 < n:
                out.append("QQ")
                i += 2
                continue
            if c == '"':
                stack.pop()
                out.append(c)
            elif c == "$" and cmd.startswith("$(", i):
                stack.append("sub")
                out.append("$(")
                i += 2
                continue
            elif c == "`":
                stack.append("bt")
                out.append(c)
            else:
                out.append("Q")
        else:
            if c == "\\" and i + 1 < n:
                out.append("\\Q")
                i += 2
                continue
            if c == "'":
                stack.append("sq")
            elif c == '"':
                stack.append("dq")
            elif c == "`":
                if top == "bt":
                    stack.pop()
                else:
                    stack.append("bt")
            elif c == "$" and cmd.startswith("$(", i):
                stack.append("sub")
                out.append("$(")
                i += 2
                continue
            elif c == "(":
                stack.append("sub")
            elif c == ")" and top == "sub":
                stack.pop()
            out.append(c)
        i += 1
    return "".join(out) if stack == ["cmd"] else None


def _only_readonly_commands(masked: str) -> bool:
    """가린 문자열의 모든 명령 단어가 읽기 전용 목록에 있는가.

    첫 단어만 본다. 따옴표·`$`·백슬래시가 든 명령 단어(`"sh"`, `$x`, `$'…'`)는
    목록과 일치하지 않으므로 자동으로 아니라고 답한다. here-doc 도 아니다.
    허용 목록 밖 환경변수 대입, 목록 밖 git 옵션, 출력이 파일로 가는 echo/printf
    류가 있어도 아니라고 답한다(= 원문 판정).
    """
    if "<<" in masked:
        return False
    text = masked.replace("&>", ">").replace(">&", ">").replace(">|", ">")
    emits = False
    for segment in _SEGMENT_SPLIT.split(text):
        words = segment.split()
        while words and _ENV_ASSIGN.match(words[0]):
            if not _SAFE_ENV_ASSIGN.match(words.pop(0)):
                return False
        if not words:
            continue
        head = words[0]
        if head == "git":
            # 공백이 있는 인용부도 마스킹 뒤에는 공백 없는 Q 문자열이다.
            if words[1:2] == ["ls-remote"] and re.search(r"""['"]""", segment):
                return False
            if not _git_segment_is_readonly(words):
                return False
            emits = emits or words[1] == "rev-parse"
        elif head not in _READONLY_CMDS:
            return False
        else:
            emits = emits or head in _EMITTER_CMDS
    return not (emits and _has_file_redirect(masked))


def _is_safe_redirect_target(token: str) -> bool:
    return bool(
        _SAFE_REDIRECT_TARGET.match(token)
        and ".." not in token.split("/")
        and not _GUARDED_PATH.search(token)
    )


def _has_write_redirect(cmd: str) -> bool:
    """따옴표 안·버리는 리다이렉트·실매매 밖 /tmp 출력을 빼고 쓰기 리다이렉트를 찾는다."""
    masked = _mask_quoted(cmd)
    awk_masked = re.sub(r"(?<!\S)(?:awk|gawk|mawk)(?=\s)", "cat", masked) if masked else ""
    if masked is None or not (
        _only_readonly_commands(masked)
        or (_only_readonly_commands(awk_masked) and _approval_path_read_only(cmd))
    ):
        masked = cmd
    for m in _REDIRECT_OP.finditer(masked):
        start = m.end()
        while start < len(masked) and masked[start] in " \t":
            start += 1
        end_m = _REDIRECT_TOKEN_END.search(masked, start)
        end = end_m.start() if end_m else len(masked)
        token = cmd[start:end]
        if m.group(0).endswith("&") and re.fullmatch(r"\d+-?|-", token):
            continue
        if _is_safe_redirect_target(token):
            continue
        return True
    return False


# 승인 게이트 경로를 읽기만 하는 명령의 오탐을 줄인다.
# /tmp 리다이렉트 허용의 심볼릭 링크 한계는 기존 판정과 같다.
_AWK_CMDS = frozenset({"awk", "gawk", "mawk"})
_AWK_UNSAFE = re.compile(r"@|\bsystem\b|\bgetline\b|\bprintf?\b[^;}]*>")
_AWK_REGEX_PREV = frozenset("(,~!{};&|=")


def _awk_strip_literals(prog: str) -> Optional[str]:
    """awk 프로그램의 문자열과 정규식 리터럴을 비운다. 닫히지 않으면 None."""
    out = []
    prev = ""
    i, n = 0, len(prog)
    while i < n:
        c = prog[i]
        if c == '"' or (c == "/" and (prev == "" or prev in _AWK_REGEX_PREV)):
            j = i + 1
            while j < n and prog[j] != c:
                if c == "/" and prog[j] == "\n":
                    return None
                j += 2 if prog[j] == "\\" else 1
            if j >= n:
                return None
            out.append(c + c)
            prev = c
            i = j + 1
            continue
        out.append(c)
        if not c.isspace():
            prev = c
        i += 1
    return "".join(out)


def _awk_program_is_safe(prog: str) -> bool:
    stripped = _awk_strip_literals(prog)
    return (stripped is not None and not _AWK_UNSAFE.search(stripped)
            and "|" not in stripped.replace("||", ""))


def _is_scratch_path(token: str) -> bool:
    return (token != "/dev/null" and _is_safe_redirect_target(token)
            and not is_approval_protected_path(token))


def _awk_segment_is_readonly(words: list) -> bool:
    rest = words[1:]
    while rest and rest[0].startswith("-"):
        opt = rest.pop(0)
        if opt in ("-F", "-v"):
            if not rest:
                return False
            rest.pop(0)
        elif not (opt.startswith("-F") and len(opt) > 2):
            return False
    return bool(rest) and _awk_program_is_safe(rest[0])


def _has_unsafe_awk(cmd: str) -> bool:
    masked = _mask_quoted(cmd)
    if masked is None:
        return False
    for match in re.finditer(r"[^;&|\n]+", masked):
        try:
            words = shlex.split(cmd[match.start():match.end()])
        except ValueError:
            continue
        while words and _ENV_ASSIGN.match(words[0]):
            words.pop(0)
        if words and words[0] in _AWK_CMDS and not _awk_segment_is_readonly(words):
            return True
    return False


def _approval_path_read_only(cmd: str) -> bool:
    masked = _mask_quoted(cmd)
    if masked is None or any(t in masked for t in ("<<", "$(", "`", "(", ")")):
        return False
    text = masked.replace(">&", "> ").replace("&>", " >").replace(">|", "> ")
    for pipe in re.finditer(r"[^;&\n]+", text):
        emits = file_redirect = False
        for seg in re.finditer(r"[^|]+", pipe.group(0)):
            start, end = pipe.start() + seg.start(), pipe.start() + seg.end()
            try:
                words = shlex.split(cmd[start:end])
            except ValueError:
                return False
            while words and _ENV_ASSIGN.match(words[0]):
                if not _SAFE_ENV_ASSIGN.match(words.pop(0)):
                    return False
            if not words:
                continue
            head = words[0]
            if head == "rm":
                targets = [w for w in words[1:] if not w.startswith("-")]
                if not targets or not all(_is_scratch_path(t) for t in targets):
                    return False
            elif head == "git":
                # shlex.split은 원격 실행 인자의 따옴표를 제거한다. 가리기 전에 확인한다.
                if words[1:2] == ["ls-remote"] and re.search(r"""['"]""", cmd[start:end]):
                    return False
                if not _git_segment_is_readonly(words):
                    return False
            elif head in _AWK_CMDS:
                if not _awk_segment_is_readonly(words):
                    return False
            elif head not in _READONLY_CMDS:
                return False
            emits = emits or head in _EMITTER_CMDS or head in _AWK_CMDS or words[1:2] == ["rev-parse"]
            file_redirect = file_redirect or _has_file_redirect(masked[start:end])
        if emits and file_redirect:
            return False
    for m in _REDIRECT_OP.finditer(masked):
        start = m.end()
        while start < len(masked) and masked[start] in " \t":
            start += 1
        end_m = _REDIRECT_TOKEN_END.search(masked, start)
        token = masked[start:end_m.start() if end_m else len(masked)]
        if m.group(0).endswith("&") and re.fullmatch(r"\d+-?|-", token):
            continue
        if token != "/dev/null" and not _is_scratch_path(token):
            return False
    return True


# 문서·보고서·시험은 실매매를 바꾸지 않는다.
#
# 경로 정규식에 `risk`·`scalping` 이 들어 있어 `docs/risk_report.md` 와
# `reports/scalping_backtest_result.md` 가 막혔다. 파일명에 단어가 있다는 것과
# 그 파일이 주문을 바꾼다는 것은 다른 얘기다.
_NON_CODE_PATH = re.compile(
    r"(^|/)(docs?|reports?|tests?|plans?)/|\.(md|txt|html|csv|png|jpg|json|log)$",
    re.IGNORECASE,
)

# 돈이 직접 걸린 것. 여기 걸리면 무조건 막는다.
_CRITICAL = re.compile(
    r"(order[_-]executor|place[_-]order|cancel[_-]order|send[_-]order|"
    r"submit[_-]order|is[_-]live|allocated[_-]amount|account[_-]no|"
    r"dedicated[_-]account|systemctl\s+(restart|stop|start)\s+\S*go100)",
    re.IGNORECASE,
)


# 명령문 안의 문서·시험 경로는 지우고 나서 본다.
#
# `bash scripts/run_unit_tests.sh tests/unit/test_live_trading_guard.py` 가
# 막혔다 — 실매매 코드를 **시험하는 파일 이름**에 `live_trading` 이 들어
# 있다는 이유였다. 시험을 돌리는 것과 실매매를 바꾸는 것은 다른 일이다.
_PATH_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:docs?|reports?|tests?|plans?)/\S*", re.IGNORECASE)


def _code_relevant_text(blob: str) -> str:
    return _PATH_TOKEN.sub(" ", blob)


_PROJECT_UNKNOWN_TOOLS = frozenset({"db_safe_write"})


def _approval_project(tool_name: str, tool_input: Dict[str, Any]) -> str:
    """승인 범위(goal 자동승인·project 범위 승인)가 보는 대상 프로젝트.

    db_safe_write 는 입력에 project 가 있어도 항상 '' (프로젝트 미상)으로 취급한다.
    2026-10-01 발견: db_safe_write 에 project 라우팅(GO100/KIS)이 생기면 이 값이
    채워져, 지금까지 `$3 <> ''` / `$7 <> ''` 조건 때문에 절대 걸리지 않던
    goal·project 범위 자동승인이 DB 쓰기에도 걸리게 된다. 그 완화는 이번 승인
    범위가 아니므로, 도구명으로 명시해 계속 항상 CEO 승인 카드가 뜨게 고정한다.
    """
    if tool_name in _PROJECT_UNKNOWN_TOOLS:
        return ""
    return str(tool_input.get("project") or "").strip().upper()


def _approval_payload(tool_input: dict[str, Any]) -> str | None:
    """실행기가 채우는 최상위 두 키만 빼고 입력 전체를 승인에 묶는다."""
    def validate(value: Any) -> None:
        # JSON 변환 시 튜플과 배열, 숫자 키와 문자열 키가 같은 값으로 합쳐질 수 있다.
        if type(value) is dict:
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError
                validate(item)
        elif type(value) is list:
            for item in value:
                validate(item)
        elif type(value) not in (str, int, float, bool, type(None)):
            raise TypeError

    payload = {k: v for k, v in tool_input.items() if k not in ("session_id", "tenant_id")}
    try:
        validate(payload)
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
        serialized.encode()  # UTF-8로 표현할 수 없는 입력은 승인 키로 쓰지 않는다.
        return serialized
    except (TypeError, ValueError, RecursionError):
        return None


def _work_key(session_id: str, tool_name: str, summary: str) -> str:
    """워커마다 같은 입력에 같은 키를 쓰도록 정규 문자열 전체를 해시한다."""
    digest = hashlib.sha256(summary.encode("utf-8")).hexdigest()
    return "%s:%s:%s" % (session_id[:8], tool_name, digest)


def _target_key(tool_input: Dict[str, Any]) -> str:
    """미션 승인이 덮는 **대상**. 명령 본문이 아니라 무엇을 건드리는가다.

    2026-09-15 실측 — `app/services/live_trading_guard.py` 한 건에 대한
    "이 미션 동안" 승인이 **같은 세션의 모든 `patch_remote_file` 을**
    통과시켰다. 미션 범위가 (세션 + 도구) 로만 정의돼 대상을 보지
    않았기 때문이다. AADS 파일 하나를 승인했더니 GO100 `live_engine.py`
    수정까지 같은 승인으로 열렸다 — 게이트를 켜 둔 이유와 정반대다.

    그렇다고 명령 본문 해시(`_work_key`) 로 좁히면 한 글자만 달라도 다시
    묻는다. 그래서 그 중간을 잡는다.

        쓰기 도구   프로젝트 + 파일 경로
        명령 도구   명령문에서 잡힌 실매매 경로 토큰(정렬·중복 제거)
                    → 같은 파일을 여러 명령으로 고쳐도 승인 하나로 이어진다
        둘 다 비면  요약 전문 (= 사실상 이번 건만)

    빈 문자열은 돌려주지 않는다. 빈 값끼리 맞으면 아무 대상이나 통과한다.
    """
    project = str(tool_input.get("project") or "").strip().upper()
    path = str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
    if path:
        target = "%s|%s" % (project, path.lstrip("./"))
    else:
        text = _text_of(tool_input)
        blob = _code_relevant_text(text)
        # 경로 토큰을 통째로 쓴다. `live_trading` 같은 정규식 조각만 쓰면
        # 같은 디렉터리의 다른 파일이 한 덩어리로 묶인다.
        tokens = sorted({
            t.strip("'\"`,;()") for t in re.split(r"\s+", blob)
            if t and _GUARDED_PATH.search(t)
        })
        if not tokens:
            tokens = sorted({m.group(0).lower() for m in _GUARDED_PATH.finditer(blob)})
        target = (
            "%s|%s" % (project, ",".join(tokens))
            if tokens else "raw|%s" % text
        )
    return hashlib.sha1(target.encode("utf-8", "replace")).hexdigest()[:10]


def _file_fingerprint(tool_input: Dict[str, Any]) -> str:
    """대상 파일의 **현재 내용** 지문. 대상 지문(``_target_key``)은 경로만 본다.

    2026-09-15 확인 — mission/session/project 범위는 파일 *경로*가 같으면
    통과한다. 승인 유효기간(미션 최대 2시간·20회, session/project 는 더
    넓다) 동안 다른 세션·배포가 같은 파일을 먼저 바꿔도 그대로 통과했다 —
    CEO 가 본 diff 와 실제 적용될 코드가 다를 수 있었다(commit_hash 미검증).

    이 컨테이너에서 직접 읽을 수 있는 파일(project=AADS, 상대경로 존재)만
    지문을 남긴다. 다른 프로젝트 파일은 이 컨테이너에서 보이지 않으므로
    빈 문자열(=지문 없음, 기존 동작 유지)로 두어 거짓 안전감을 주지 않는다.
    """
    project = str(tool_input.get("project") or "").strip().upper()
    path = str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
    if project != "AADS" or not path:
        return ""
    try:
        with open(os.path.join("/app", path.lstrip("./")), "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:10]
    except OSError:
        return ""


def _text_of(tool_input: Dict[str, Any]) -> str:
    parts = []
    for key in ("file_path", "path", "command", "query", "sql", "target", "task", "project"):
        v = tool_input.get(key)
        if isinstance(v, str):
            parts.append(v)
    return "\n".join(parts)


TIER_APPROVE = "approve"   # 막고 대표님 승인을 기다린다
TIER_NOTIFY = "notify"     # 막지 않고 알린다
TIER_PASS = ""             # 아무것도 안 한다


# 실매매 규칙 테이블 쓰기 — 셸·SQL 을 해석하지 않고 '동시 출현' 만 본다(fail-closed).
# 리터럴·주석 안의 문자열도 일부러 걸린다(오탐 비용=승인 1회, 미탐 비용=승인 없는 실매매 변경).
_RULE_TABLE_NAME = re.compile(
    r'(?<![A-Za-z0-9_$])(?:go100_global_trading_rules|go100_trading_rules)(?![A-Za-z0-9_$])', re.I)
_RULE_WRITE_KEYWORD = re.compile(
    r'(?<![A-Za-z0-9_])(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|COPY|ALTER|DROP|EXECUTE|CALL|DO|PREPARE'
    r'|DBLINK\w*|QUERY_TO_XML\w*|CURSOR_TO_XML)(?![A-Za-z0-9_])|\\gexec|\\g\b', re.I)
_SQL_CARRIER = re.compile(
    r'(?<![A-Za-z0-9_])(?:psql|pg_dump|pg_restore|sqlite3|mysql|mariadb|python\d*(?:\.\d+)?|node|ruby|perl'
    r'|psycopg\w*|asyncpg|sqlalchemy)(?![A-Za-z0-9_])', re.I)
_DB_WRITE_TOOLS = frozenset({"db_safe_write"})


def _writes_live_rule_table(tool_name: str, tool_input: Dict[str, Any]) -> Optional[str]:
    """실매매 규칙 테이블을 쓸 수 있는 호출이면 사유 문자열, 아니면 None."""
    if tool_name in _DB_WRITE_TOOLS:
        text = "\n".join(
            str(tool_input.get(k)) for k in ("query", "sql") if isinstance(tool_input.get(k), str))
        carrier = None
    elif tool_name in _COMMAND_TOOLS:
        text = str(tool_input.get("command") or "")
        m = _SQL_CARRIER.search(text)
        if not m:
            return None
        carrier = m.group(0)
    else:
        return None
    t = _RULE_TABLE_NAME.search(text)
    k = _RULE_WRITE_KEYWORD.search(text)
    if not (t and k):
        return None
    via = f", 실행 매개 {carrier}" if carrier else ""
    return f"실매매 규칙 테이블 {t.group(0)} 쓰기 의심(키워드 {k.group(0)}{via})"


_NON_ORDER_UNITS = frozenset({
    "go100-frontend", "go100-frontend-blue", "go100-frontend-green",
})
_SIMPLE_RESTART = re.compile(
    r"(?:sudo[ \t]+)?systemctl[ \t]+restart[ \t]+([a-z0-9-]+)(?:\.service)?",
)
_MAINTENANCE = re.compile(
    r"(?:^|[;&|\n])[ \t]*(?:sudo[ \t]+)?"
    r"(?:(?:(?:bash|sh)[ \t]+)?(?:[\w./-]*/)?deploy[\w-]*\.sh\b|"
    r"systemctl(?:[ \t]+--?[\w-]+(?:=[^ \t;&|\n]+)?)*[ \t]+"
    r"(?:try-restart|reload-or-restart|restart)\b|"
    r"(?:docker|supervisorctl|kubectl|pm2)[ \t]+restart\b|"
    r"service[ \t]+[^ \t;&|\n]+[ \t]+restart\b|"
    r"docker[ \t]+compose(?:[ \t]+(?:-f|-p|--file|--project-name|--env-file)"
    r"(?:[ \t]+|=)[^ \t;&|\n]+)*[ \t]+up\b)",
)
_TRADING_TARGET = re.compile(
    r"(?<![a-z0-9])(?:orders?|cancel(?:lations?)?|accounts?|positions?|risk|live[_-]settings)(?![a-z0-9])",
    re.IGNORECASE,
)
_TRADING_SQL_WRITE = re.compile(
    r"""(?:^|[;&|\n])[ \t]*psql\b[^;&|\n]*[ \t](?:-c|--command)[ \t=]+['"]?[ \t]*"""
    r"(?:UPDATE|INSERT|DELETE|ALTER|DROP)\b", re.IGNORECASE,
)
_SED_SIDE_EFFECT = re.compile(
    r"""(?:^|[;&|\n])[ \t]*sed[ \t]+(?:(?:-n[ \t]+)?|[^;\n]*?(?:-e[ \t]+|--expression=))"""
    r"""['"](?:\d+(?:,\d+)?)?[ew](?=[ \t'"])""",
)
_TRADING_UNIT = re.compile(r"\b(?:go100|kis)[-_][\w@.-]+", re.IGNORECASE)
_TIER_ORDER = {TIER_PASS: 0, TIER_NOTIFY: 1, TIER_APPROVE: 2}
# R1에서 명시적으로 막은 변경만 레거시보다 강한 판정을 허용한다.
# 조회 문법을 인식하지 못했다는 이유만으로는 등급을 올리지 않는다.
_INTENDED_TIGHTENING = {
    "trading_deploy": (TIER_APPROVE, "critical", "실매매 환경 배포 승인 필요"),
    "trading_write": (TIER_APPROVE, "critical", "주문·계좌·포지션·리스크 변경 승인 필요"),
    "maintenance": (TIER_APPROVE, "critical", "배포 또는 서비스 재시작 승인 필요"),
    "scratch": (TIER_APPROVE, "high", "실행 호스트의 임시 출력 경로 확인 필요"),
    "worktree": (TIER_APPROVE, "high", "실행 호스트의 격리 작업 사본 확인 필요"),
    "shell_write": (TIER_APPROVE, "high", "실매매 경로의 셸 실행 또는 파일 출력 승인 필요"),
}
_LITERAL_PATH = re.compile(r"[A-Za-z0-9_./@%+,:-]+")
_WORKTREE_FILE = re.compile(r"(/tmp/aads-wt-[A-Za-z0-9_-]+)/([A-Za-z0-9_./-]+)")
# sed 는 주소 뒤 p 및 단순 리터럴 치환 한 개만 허용한다. 옵션/스크립트를
# 추가할 수 없고 치환 플래그는 g 하나뿐이다.
_SED_PRINT = re.compile(r"(?:[1-9][0-9]*(?:,[1-9][0-9]*)?)?p")
_SED_SUBSTITUTE = re.compile(r"s/[A-Za-z0-9_ .-]+/[A-Za-z0-9_ .-]*/g?")
_SHELL_SPLIT = re.compile(r"&&|[;|\n]")
_READ_REDIRECT = re.compile(
    r'''(?<![^ \t])[12]?>&[12](?=[ \t]|$)|'''
    r'''(?<![^ \t])[12]?>>?[ \t]*("Q+"|'Q+'|/[A-Za-z0-9_./@%+,:=-]+)(?=[ \t]|$)'''
)


class _Classification(NamedTuple):
    verdict: tuple[str, str, str]
    scratch: frozenset[str] = frozenset()
    worktree_file: str = ""
    intended_tightening: bool = False


def _require_approval(
    rule: str, *, scratch: frozenset[str] = frozenset(), worktree_file: str = "",
) -> _Classification:
    return _Classification(_INTENDED_TIGHTENING[rule], scratch, worktree_file, intended_tightening=True)


def approval_relax_enabled() -> bool:
    return os.getenv("APPROVAL_MIN_LIVETRADING_RELAX", "").strip().lower() in {"1", "true", "on"}


def _is_after_hours(now: datetime | None) -> bool:
    try:
        seoul = ZoneInfo("Asia/Seoul")
        if now is None:
            now = datetime.now(seoul)
        elif now.utcoffset() is None:
            return False
        local = now.astimezone(seoul)
        # go100-frontend 계열은 비주문 서비스라 시간외 단일가·NXT 거래 시간과 무관하다.
        if local.weekday() >= 5 or not time(8, 30) <= local.time() < time(15, 30):
            return True
        # 러너 장중 게이트와 같은 KRX 휴장일 파일 형식. 파일을 확인할 수
        # 없는 평일에는 장중으로 판정한다.
        holiday_file = os.getenv("RUNNER_MARKET_HOLIDAY_FILE", "")
        if not holiday_file or not Path(holiday_file).is_file():
            return False
        dates = Path(holiday_file).read_text(encoding="utf-8").splitlines()
        today = {local.date().isoformat(), local.strftime("%Y%m%d")}
        return any(
            line.partition("#")[0].strip() in today
            for line in dates
        )
    except (OSError, ValueError, OverflowError, KeyError):
        return False


def _literal_path(word: str) -> bool:
    return bool(_LITERAL_PATH.fullmatch(word) and not word.startswith("-")
                and ".." not in word.split("/"))


def _literal_shell(cmd: str) -> str | None:
    # shlex 는 bash 의 확장이나 실행 문법을 판정하지 않는다. 구조를
    # 단순하게 고정한 뒤에만 인자 따옴표를 푸는 용도로 쓴다.
    if re.search(r"[`\\\x00-\x08\x0b-\x1f\x7f]", cmd):
        return None
    expandable = re.sub(r"\"[^\"]*\"|'[^']*'", lambda m: m[0] if m[0][0] == '"' else "", cmd)
    if "$" in expandable:
        return None
    masked = _mask_quoted(cmd)
    if masked is None or re.search(r"[(){}*?\[\]~#]", masked):
        return None
    return masked


def _relaxed_read_segment(raw: str, masked: str) -> tuple[str, set[str]] | None:
    """한 조회 명령의 임시 출력 경로. 허용 구문 밖이면 None."""
    targets = set()
    chars = list(raw)
    operators = list(masked)
    for redirect in _READ_REDIRECT.finditer(masked):
        start, end = redirect.span()
        if redirect.group(1):
            target, = shlex.split(raw[redirect.start(1):end])
            if target != "/dev/null":
                if (not _is_scratch_path(target) or not _literal_path(target)
                        or target.startswith("/tmp/aads-wt-") or "/.git" in target):
                    return None
                targets.add(target)
        chars[start:end] = operators[start:end] = " " * (end - start)
    if re.search(r"[<>&]", "".join(operators)):
        return None
    words = shlex.split("".join(chars))
    command_words = "".join(operators).split()
    if not words or not command_words or words[0] != command_words[0]:
        return None
    head, *args = words
    if head == "cd":
        valid = len(args) == 1 and args[0].startswith("/") and _literal_path(args[0]) and not targets
    elif head == "sed":
        valid = (len(args) >= 3 and args[0] == "-n" and bool(_SED_PRINT.fullmatch(args[1]))
                 and all(_literal_path(arg) for arg in args[2:]))
    elif head == "systemctl":
        valid = (bool(args) and args[0] in {"show", "status", "is-active", "is-enabled", "list-units"}
                 and all(_literal_path(arg) or arg in {"-p", "--no-pager"} for arg in args[1:]))
    elif head in _AWK_CMDS:
        valid = (bool(args) and not args[0].startswith("-") and _awk_program_is_safe(args[0])
                 and all(_literal_path(arg) for arg in args[1:]))
    elif head == "git":
        # 객체 읽기는 diff driver, pager, 원격 명령을 호출하지 않는다.
        valid = (len(args) == 2 and args[0] == "show"
                 and bool(re.fullmatch(r"[\w./-]+:[\w./-]+", args[1], re.ASCII))
                 and not args[1].startswith("-"))
        if args[:1] == ["grep"]:
            valid = _git_segment_is_readonly(command_words)
        if args[:1] == ["log"] and "--" in args:
            divider = args.index("--")
            valid = (all(re.fullmatch(r"(?:-[1-9][0-9]*|--oneline)", arg) for arg in args[1:divider])
                     and all(_literal_path(arg) for arg in args[divider + 1:]))
    else:
        valid = head in _READONLY_CMDS and head != "date"
    return (head, targets) if valid else None


def _relaxed_read_targets(cmd: str) -> set[str] | None:
    cmd = cmd.strip()
    masked = _literal_shell(cmd)
    if masked is None:
        return None
    targets = set()
    emits = False
    start = 0
    ends = [(m.start(), m.end()) for m in _SHELL_SPLIT.finditer(masked)]
    for end, next_start in [*ends, (len(cmd), len(cmd))]:
        result = _relaxed_read_segment(cmd[start:end], masked[start:end])
        if result is None:
            return None
        head, segment_targets = result
        emits = emits or head in _EMITTER_CMDS
        targets.update(segment_targets)
        start = next_start
    return None if emits and targets else targets


def _worktree_edit_path(cmd: str) -> str:
    edit = re.fullmatch(
        r"(?:cd[ \t]+(/tmp/aads-wt-[\w-]+)[ \t]*&&[ \t]*)?"
        r"sed[ \t]+-i[ \t]+(?:--[ \t]+)?'([^']+)'[ \t]+([\w./-]+)", cmd.strip(), re.ASCII,
    )
    if not edit or not _SED_SUBSTITUTE.fullmatch(edit[2]) or edit[3].startswith("-"):
        return ""
    if edit[1] and edit[3].startswith("/"):
        return ""
    path = f"{edit[1]}/{edit[3]}" if edit[1] else edit[3]
    if not _WORKTREE_FILE.fullmatch(path) or {"", ".", "..", ".git"} & set(path[1:].split("/")):
        return ""
    return path


async def _isolated_paths_confirmed(project: str, targets: frozenset[str], worktree_file: str) -> bool:
    """실제 실행 호스트에서 링크·작업 사본을 확인한다. 조회 실패는 완화하지 않는다."""
    checks = []
    for path in sorted(targets | ({worktree_file} if worktree_file else set())):
        operand = shlex.quote(path)
        checks.extend([
            f'test "$(realpath -m -- {operand})" = {operand}',
            f'test ! -L {operand}',
            (
                f'{{ test ! -e {operand} || {{ test -f {operand} '
                f'&& test "$(stat -c %h -- {operand})" = 1; }}; }}'
            ),
        ])
    try:
        from app.api.ceo_chat_tools import run_remote_command_structured
        from app.core.project_config import get_workdir

        if worktree_file:
            main = get_workdir(project)
            match = _WORKTREE_FILE.fullmatch(worktree_file)
            if not main or main == "/" or not match:
                return False
            root = match[1]
            worktree = shlex.quote(root)
            name = root.rsplit("/", 1)[1]
            checks.extend([
                f"test -f {worktree}/.git && test ! -L {worktree}/.git",
                f'test "$(git -C {worktree} rev-parse --show-toplevel)" = {worktree}',
                f'common=$(git -C {shlex.quote(main)} rev-parse --path-format=absolute --git-common-dir)',
                f'test "$(git -C {worktree} rev-parse --absolute-git-dir)" = "$common/worktrees/{name}"',
                f'test "$(cat -- "$common/worktrees/{name}/gitdir")" = {worktree}/.git',
            ])

        result = await asyncio.wait_for(run_remote_command_structured(project, " && ".join(checks)), 10)
        return result["exit_code"] == 0
    except Exception as exc:  # noqa: BLE001 - 확인 실패 시 예외 종류에 관계없이 승인을 유지한다.
        logger.warning("live_trading_path_confirmation_failed", project=project, error=type(exc).__name__)
        return False


def _classify(
    tool_name: str, tool_input: dict[str, Any], now: datetime | None = None,
) -> _Classification:
    # 실매매 기능 스위치와 완화 예외는 비밀 경로에 적용하지 않는다.
    if secret_write_required(tool_name, tool_input):
        return _Classification((TIER_APPROVE, "critical", _SECRET_REASON))
    original = _Classification(_classify_legacy(tool_name, tool_input))
    if not _ENABLED or not approval_relax_enabled():
        return original
    relaxed = _classify_relaxed(tool_name, tool_input, now, original)
    if relaxed.intended_tightening:
        return relaxed
    return min(original, relaxed, key=lambda result: _TIER_ORDER[result.verdict[0]])


def _classify_relaxed(
    tool_name: str, tool_input: dict[str, Any], now: datetime | None, original: _Classification,
) -> _Classification:
    relevant = _code_relevant_text(_text_of(tool_input))
    project = str(tool_input.get("project") or "").upper()
    trading_project = project in {"GO100", "KIS"}
    sensitive = trading_project and bool(_TRADING_TARGET.search(relevant))
    if tool_name not in _COMMAND_TOOLS:
        if tool_name == "deploy_safe" and trading_project:
            return _require_approval("trading_deploy")
        if sensitive and tool_name in _WRITE_TOOLS and not _NON_CODE_PATH.search(
            str(tool_input.get("file_path") or tool_input.get("path") or ""),
        ):
            return _require_approval("trading_write")
        return original

    if _writes_live_rule_table(tool_name, tool_input):
        return original
    cmd = str(tool_input.get("command") or "")
    remote = tool_name == "run_remote_command"
    masked = _mask_quoted(cmd)
    shell_text = cmd if masked is None else masked
    maintenance = bool(_MAINTENANCE.search(shell_text))
    protected = (
        sensitive or bool(_CRITICAL.search(relevant) or _GUARDED_PATH.search(relevant))
        or is_approval_protected_path(relevant)
    )
    protected_output = _has_file_redirect(shell_text) and (
        protected or (trading_project and bool(_TRADING_UNIT.search(cmd)))
    )
    worktree_file = _worktree_edit_path(cmd) if remote else ""
    shell_write = trading_project and bool(_SED_SIDE_EFFECT.search(cmd))
    if not (protected or protected_output or maintenance or worktree_file or shell_write):
        return original

    targets = _relaxed_read_targets(cmd) if remote else None
    if targets == set():
        return _Classification((TIER_PASS, "", ""))
    if targets:
        return _require_approval("scratch", scratch=frozenset(targets))
    if maintenance:
        restart = _SIMPLE_RESTART.fullmatch(cmd.strip())
        if (remote and (trading_project or not project) and restart
                and restart[1] in _NON_ORDER_UNITS and _is_after_hours(now)):
            return _Classification((TIER_NOTIFY, "medium", "장외 시간 비주문 서비스 재시작"))
        if trading_project:
            return _require_approval("maintenance")
        return original
    if worktree_file:
        return _require_approval("worktree", worktree_file=worktree_file)
    if original.verdict[0] == TIER_APPROVE:
        return original
    if sensitive and _TRADING_SQL_WRITE.search(cmd):
        return _require_approval("trading_write")
    if shell_write or protected_output:
        return _require_approval("shell_write")
    return original


def classify_tier(
    tool_name: str, tool_input: dict[str, Any], *, now: datetime | None = None,
) -> tuple[str, str, str]:
    """(등급, 위험도, 사유). 실행 호스트 검증 전에는 승인 등급을 유지한다."""
    return _classify(tool_name, tool_input, now).verdict


async def classify_execution_tier(tool_name: str, tool_input: dict[str, Any]) -> tuple[str, str, str]:
    """실행 직전 분류. 실행 호스트의 확인이 필요한 예외를 여기서만 적용한다."""
    result = _classify(tool_name, tool_input)
    if not (result.scratch or result.worktree_file):
        return result.verdict
    project = str(tool_input.get("project") or "").upper()
    if project not in {"AADS", "GO100", "KIS", "SF", "NTV2"}:
        return result.verdict
    if await _isolated_paths_confirmed(project, result.scratch, result.worktree_file):
        return TIER_PASS, "", ""
    return result.verdict


def _classify_legacy(tool_name: str, tool_input: dict[str, Any]) -> tuple[str, str, str]:
    """(등급, 위험도, 사유).

    기준 한 줄 — **되돌릴 수 없고 돈이 걸린 것만 막는다.**

    되돌릴 수 있는 것(코드 수정, 문서, 목표 정리)은 막지 않고 알린다.
    2026-09-15 실측에서 대기 8건 중 진짜 승인 대상은 2건이었다. 오탐이
    여섯이면 다음번엔 내용을 안 보고 누르게 되고, 그때 진짜 하나가 같이
    통과한다. 오탐은 규칙을 죽인다.
    """
    if not _ENABLED:
        return TIER_PASS, "", ""

    blob = _text_of(tool_input)
    if not blob:
        return TIER_PASS, "", ""

    rule_reason = _writes_live_rule_table(tool_name, tool_input)
    if rule_reason:
        return TIER_APPROVE, "critical", rule_reason

    if tool_name in _COMMAND_TOOLS:
        cmd = str(tool_input.get("command") or "")
        if _LIVE_DEPLOY_CMD.search(cmd) or _LIVE_SYSTEMCTL_CMD.search(cmd):
            return TIER_APPROVE, "critical", "실매매 배포 또는 서비스 변경 명령"

    # 문서·보고서·시험은 실매매를 바꾸지 않는다. 경로 판정보다 먼저 뺀다.
    if _NON_CODE_PATH.search(str(tool_input.get("file_path") or tool_input.get("path") or "")):
        return TIER_PASS, "", ""

    scanned = _code_relevant_text(blob)
    on_approval_path = is_approval_protected_path(scanned)
    is_critical = bool(_CRITICAL.search(scanned))
    on_guarded_path = bool(_GUARDED_PATH.search(scanned))
    if not is_critical and not on_guarded_path and not on_approval_path:
        return TIER_PASS, "", ""

    if tool_name in _COMMAND_TOOLS:
        cmd = str(tool_input.get("command") or "")
        if not is_critical and (on_approval_path or on_guarded_path) and _approval_path_read_only(cmd):
            return TIER_PASS, "", ""
        if not (_MUTATING_CMD.search(cmd) or _has_write_redirect(cmd)
                or ((on_guarded_path or on_approval_path) and _has_unsafe_awk(cmd))):
            # 조회 명령(cat, grep, ls, tail, psql SELECT…)은 통과.
            return TIER_PASS, "", ""
        if is_critical:
            return TIER_APPROVE, "critical", "실매매 서비스·주문 경로를 바꾸는 명령"
        return TIER_APPROVE, "high", "실매매 경로에서 변경 명령을 실행하려 함"

    if tool_name in _WRITE_TOOLS:
        if on_approval_path:
            return TIER_APPROVE, "critical", f"{tool_name} 이(가) 승인 게이트 경로를 변경하려 함"
        if is_critical:
            return TIER_APPROVE, "critical", f"{tool_name} 이(가) 주문·자금 설정을 바꾸려 함"
        return TIER_APPROVE, "high", f"{tool_name} 이(가) 실매매 경로를 변경하려 함"

    return TIER_PASS, "", ""


def classify(
    tool_name: str, tool_input: dict[str, Any], *, now: datetime | None = None,
) -> tuple[bool, str]:
    """(막을 것인가, 사유). 옛 호출부 호환."""
    tier, _risk, reason = classify_tier(tool_name, tool_input, now=now)
    return tier == TIER_APPROVE, reason


async def request_approval(
    tool_name: str,
    tool_input: Dict[str, Any],
    reason: str,
    *,
    session_id: str = "",
    tenant_id: str = "",
    gate_source: str = "live_trading",
    tier: str = TIER_APPROVE,
    risk_level: str = "high",
    label: str = "실매매",
    scheduled_scope: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """승인 요청을 남긴다. 요청 id 를 돌려준다.

    같은 세션이 같은 도구로 같은 대상을 반복 시도하면 요청이 쌓인다.
    그래서 대기 중인 동일 요청이 있으면 그것을 재사용한다.
    """
    from app.core.db_pool import get_pool

    text = _text_of(tool_input)
    summary = text[:400]
    secret = secret_write_required(tool_name, tool_input)
    if secret:
        op = secret_write_gate.operation(tool_name, tool_input)
        if not op or not session_id or scheduled_scope is not None:
            return None
        project = _approval_project(tool_name, tool_input)
        if not secret_write_gate.valid_project(project):
            return None
        summary = secret_write_gate.card_summary(op, project)
        risk_level, tier, gate_source = "critical", TIER_APPROVE, "live_trading"
        work_key = "secret:" + _secret_binding(session_id, tool_name, tool_input)
    else:
        payload = _approval_payload(tool_input)
        if payload is None:
            return None
        if scheduled_scope is not None:
            # 예약 키는 예약 조건을 묶고, 카드 확인값은 도구 입력만 묶는다.
            binding = json.dumps(scheduled_scope, sort_keys=True, ensure_ascii=False)
            work_key = "schedule:" + hashlib.sha256(
                f"{session_id}:{tool_name}:{binding}".encode("utf-8")
            ).hexdigest()
            confirmation = hashlib.sha256(payload.encode()).hexdigest()[:12]
        else:
            work_key = _work_key(session_id, tool_name, payload)
            confirmation = work_key.rsplit(":", 1)[1][:12]
        if len(text) > 400:
            summary += f"\n… (전체 {len(text)}자 중 앞 400자만 표시, 확인값 {confirmation})"
        if tool_name in ("patch_remote_file", "write_remote_file"):
            summary += f"\n변경 내용은 표시되지 않음, 확인값 {confirmation}"
    try:
        if secret and not secret_write_gate.registered_hosts(op):
            return None
        pool = get_pool()
        # `decision` 은 NOT NULL 이고 기본값이 'pending' 이다. NULL 로 찾으면
        # 영원히 안 맞는다 — 2026-09-14 첫 구현에서 그래서 대기 목록이
        # 항상 비어 있었다.
        existing = await pool.fetchval(
            "SELECT id::text FROM agent_permission_requests "
            "WHERE work_key = $1 AND decision = ANY($2::text[]) AND expires_at > now() "
            "ORDER BY created_at DESC LIMIT 1",
            work_key,
            ["pending"] if tier == TIER_APPROVE else ["notified", "acknowledged"],
        )
        if existing:
            return existing

        # tenant_id 는 NOT NULL 이다. 세션에서 가져온다.
        tid = tenant_id or ""
        if not tid and session_id:
            try:
                tid = str(await pool.fetchval(
                    "SELECT tenant_id::text FROM chat_sessions WHERE id = $1::uuid",
                    session_id,
                ) or "")
            except Exception:
                tid = ""
        if not tid:
            logger.warning("live_trading_gate_no_tenant session=%s", session_id[:8])
            return None

        # 어느 답변 버블 아래에 붙을 카드인가. 2026-09-18 까지 게이트 카드는
        # 이 값을 아예 채우지 않아 24시간 164건(run_remote_command 74 /
        # db_safe_write 86 / patch_remote_file 4)이 전부 팝업에만 떴고,
        # source_message_id 를 쓰는 코드는 next_step_proposals.py 한 곳뿐이었다.
        # 판정 규칙은 그 한 곳에서만 관리한다 — 두 벌로 두면 한쪽이 낡는다.
        bubble_id = None
        if session_id:
            try:
                from app.services.next_step_proposals import _current_bubble_id
                bubble_id = await _current_bubble_id(pool, session_id)
            except Exception as exc:  # noqa: BLE001 — 카드 생성을 막지 않는다
                logger.warning("live_trading_gate_bubble_lookup_failed", error=str(exc)[:200])
                bubble_id = None

        # 기본 만료가 10분이다. CEO 가 10분 안에 못 보면 요청이 사라진다 —
        # 그러면 담당은 막히기만 하고 승인받을 방법이 없다. 24시간으로 둔다.
        request_id = await pool.fetchval(
            """
            INSERT INTO agent_permission_requests
                (tenant_id, work_key, origin, action_type, action_summary,
                 risk_level, decision, requested_by, approval_scope,
                 max_executions, expires_at, created_at, gate_source, tier,
                 source_message_id)
            VALUES ($1::uuid, $2, 'chat_session', $3, $4, $7, $8, $5,
                    $6::jsonb, 1, now() + interval '24 hours', now(), $9, $10,
                    $11::uuid)
            RETURNING id::text
            """,
            tid, work_key, tool_name,
            summary if secret else f"[{label}] {reason}\n{summary}", session_id or "unknown",
            # 대상 지문을 요청 시점에 박아 둔다. 승인 시점에 다시 계산하면
            # 그때는 tool_input 이 없어 무엇을 허락하는지 알 수 없다.
            json.dumps({
                "scope": "single_call",
                "target": work_key if secret else _target_key(tool_input),
                # 프로젝트 범위 승인이 나중에 이 값을 본다. 승인 시점에는
                # tool_input 이 없어 다시 계산할 수 없다 — 대상 지문과 같은 이유다.
                "project": _approval_project(tool_name, tool_input),
                # 요청 시점 파일 내용 지문. mission/session/project 범위가
                # 소비 시점에 이 값과 비교해, 그 사이 파일이 바뀌면 재승인을
                # 요구한다 (_file_fingerprint 참고).
                "file_fp": "" if secret else _file_fingerprint(tool_input),
                **({"policy_class_reason": "credentials"} if secret else {}),
                "policy_manual_kinds": (
                    ["approval_gate_change"] if is_approval_protected_path(_code_relevant_text(text)) else []
                ),
                **({"schedule_guard": scheduled_scope} if scheduled_scope is not None else {}),
            }),
            risk_level,
            # 알림 등급은 승인 개념이 없다. 대기 목록에 섞이면 진짜 승인
            # 대상이 그 사이에 묻힌다.
            "pending" if tier == TIER_APPROVE else "notified",
            gate_source, tier,
            bubble_id,
        )
        if tier == TIER_APPROVE and session_id and not secret:
            from app.services.session_auto_approve_policy import try_apply_policy

            async with pool.acquire() as conn:
                await try_apply_policy(conn, request_id, tid, session_id)
        return request_id
    except Exception as exc:
        logger.warning("live_trading_gate_request_failed", error=type(exc).__name__)
        return None


async def notify_only(
    tool_name: str,
    tool_input: Dict[str, Any],
    reason: str,
    *,
    session_id: str = "",
    tenant_id: str = "",
    gate_source: str = "live_trading",
    risk_level: str = "medium",
    label: str = "실매매 주변",
) -> Optional[str]:
    """막지 않고 기록·알림만 남긴다.

    알림 실패가 도구를 막으면 본말전도다 — 조용히 통과시킨다.
    """
    request_id = await request_approval(
        tool_name, tool_input, reason,
        session_id=session_id, tenant_id=tenant_id,
        gate_source=gate_source, tier=TIER_NOTIFY,
        risk_level=risk_level, label=label,
    )
    try:
        from app.services import ohvis_alert

        await ohvis_alert.notify(
            "[%s] %s" % (label, reason[:60]),
            (_text_of(tool_input) or "")[:400],
            severity=ohvis_alert.INFO,
            category="approval_notify",
            project="AADS",
            dedupe_minutes=10,
        )
    except Exception as exc:
        logger.warning("notify_only_alert_failed", error=str(exc)[:160])
    return request_id


async def _active_goal_ids(session_id: str) -> list:
    """이 세션이 지금 참여 중인 목표들. 끝난 목표는 빠진다."""
    if not session_id:
        return []
    from app.core.db_pool import get_pool

    try:
        rows = await get_pool().fetch(
            """
            SELECT g.id::text AS id
            FROM goal_task_links l
            JOIN goals g ON g.id = l.goal_id
            WHERE l.task_type = 'chat_session' AND l.task_id = $1
              AND COALESCE(l.link_state, 'active') = 'active'
              AND g.status IN ('draft', 'active', 'blocked')
            """,
            session_id,
        )
        return [r["id"] for r in rows]
    except Exception as exc:
        logger.warning("active_goal_lookup_failed session=%s error=%s",
                       session_id[:8], str(exc)[:120])
        return []


async def goal_policy_allows(
    session_id: str,
    tool_name: str,
    tool_input: Dict[str, Any],
    risk_level: str,
) -> Optional[str]:
    """목표에 걸어 둔 승인 설정이 이 일을 허락하는가. 허락하면 목표 id.

    2026-09-15 대표님 지시 — "골에 승인게이트 승인관련 설정할수 있게 반영해",
    "내가 계속 쳐다 봐야하잖아".

    목표 하나를 끝내는 동안 같은 종류의 변경이 수십 번 나온다. 그때마다
    물으면 대표님이 화면을 떠날 수 없다. 그래서 **목표 단위로 미리** 허락을
    받아 둔다.

    세 가지를 지킨다.

    1. **주문·자금(critical)은 기본 꺼짐이다.** 코드 수정을 미리 허락하는 것과
       주문을 미리 허락하는 것은 다른 얘기다. 켜려면 따로 켜야 한다.
    2. **횟수 상한이 있다.** 무제한이면 설정이 아니라 게이트 해제다.
    3. **쓸 때마다 남긴다.** 자동 통과도 기록이 남아야 나중에 "언제부터
       무엇이 그냥 나갔나" 를 볼 수 있다.
    4. **멈춘 목표는 열지 않는다(2026-10-15).** 목표가 active 이고 휴면·일시정지가
       아니며, grant 가 정지·만료·소진이 아닐 때만 통과한다. 통과·거부 모두
       goal_policy_decisions 에 남는다 (판정 부품: goal_auto_approval).

    목표가 끝나거나 담당이 떨어지면 설정도 같이 끝난다 — 따로 회수하지
    않아도 된다.
    """
    if not session_id or secret_write_required(tool_name, tool_input):
        return None
    from app.core.db_pool import get_pool

    field = "auto_approve_critical" if risk_level == "critical" else "auto_approve_high"
    # 목표의 프로젝트 밖은 이 설정이 덮지 않는다.
    #
    # 2026-09-15 실측 — 자동 승인이 켜진 목표 3건은 전부 GO100 이고 각각
    # 채팅 세션 8~10 개가 묶여 있었다. 그런데 조회가 프로젝트를 보지 않아,
    # 그 세션이 AADS `live_trading_guard.py` 를 고쳐도 같은 설정으로
    # 통과했다. 파일명이 `_GUARDED_PATH` 에 걸리기만 하면 됐다.
    #
    # 대표님이 "이 목표 동안" 을 켜신 것은 그 목표의 일을 막지 말라는
    # 뜻이지, 다른 프로젝트까지 열라는 뜻이 아니다.
    #
    # 대상 프로젝트를 알 수 없는 호출(예: db_safe_write)은 통과시키지
    # 않는다. 무엇을 여는지 모르는 채로 여는 것이 가장 나쁘다.
    target_project = _approval_project(tool_name, tool_input)
    # 2026-10-15 (PRD goal-priority-dormancy-autoapproval-display-prd §5).
    # 예전 조회는 `status IN ('draft','active','blocked')` 를 인정해 보류·초안 목표
    # 13개가 계속 자동승인을 내줬다. 이제 후보는 열린 목표 전부를 가져오되(거부도
    # 판정 기록에 남기려고) **통과는 active·비휴면·비일시정지 목표만** 한다.
    # 근거는 goal_auto_approval_grants(정본)이고, 게이트 grant 가 없는 목표만
    # approval_policy 를 같은 조건으로 읽는다(이관 전 호환).
    from app.services import goal_auto_approval as gaa

    try:
        pool = get_pool()
        rows = await pool.fetch(
            """
            SELECT g.id::text AS id, g.title, g.status, g.project,
                   g.tenant_id::text AS tenant_id, g.paused_at,
                   COALESCE(g.approval_policy, '{}'::jsonb) AS approval_policy,
                   COALESCE((g.approval_policy->>$2)::boolean, false) AS legacy_allowed
            FROM goal_task_links l
            JOIN goals g ON g.id = l.goal_id
            WHERE l.task_type = 'chat_session' AND l.task_id = $1
              AND COALESCE(l.link_state, 'active') = 'active'
              AND g.status IN ('draft', 'active', 'blocked')
              AND $3 <> ''
              AND UPPER(COALESCE(g.project, '')) = $3
            ORDER BY (g.status = 'active') DESC, g.updated_at DESC
            """,
            session_id, field, target_project,
        )
        candidates = [gaa.candidate_from_row(r) for r in rows or []]
        if candidates:
            async with pool.acquire() as conn:
                await gaa.attach_signals(conn, candidates)
        candidates = [c for c in candidates if gaa.has_gate_policy(c)]
        # 막힌 목표의 재작업 면제는 **러너 job 자신이 낸 요청**에만 준다. job_id 는 서버가 세운 컨텍스트에서만
        # 받는다(tool_input·채팅 session_id 는 LLM/같은 세션의 다른 호출이 만들 수 있다). 없으면 면제 없음.
        rework_job = gaa.trusted_runner_job_id()
        blocked = [c for c in candidates if str(c.status or "").lower() == "blocked"]
        if rework_job and blocked:
            async with pool.acquire() as conn:
                for cand in blocked:
                    await gaa.mark_rework(conn, cand, rework_job)
    except Exception as exc:
        logger.warning("goal_policy_lookup_failed session=%s error=%s",
                       session_id[:8], str(exc)[:140])
        return None

    chosen = None
    for cand in candidates:
        verdict = gaa.evaluate(cand, risk_level)
        if verdict.allowed:
            try:
                async with pool.acquire() as conn:
                    counted = await gaa.consume(conn, cand)
            except Exception as exc:
                logger.warning("goal_policy_count_failed goal=%s error=%s",
                               cand.goal_id[:8], str(exc)[:140])
                counted = None
            if counted is None:
                # 세지 못한 통과는 통과가 아니다 — 상한이 장식이 된다.
                verdict.allowed = False
                verdict.reasons.append(f"{verdict.source}_consume_failed")
            else:
                verdict.used, verdict.max = counted
                chosen = (cand, verdict)
        await gaa.record_decision(
            pool, cand, verdict, session_id=session_id, tool_name=tool_name,
            risk_level=risk_level or "high", target_project=target_project,
        )
        if chosen:
            break
        logger.info("goal_policy_denied goal=%s source=%s reasons=%s",
                    cand.goal_id[:8], verdict.source, ",".join(verdict.reasons))

    if not chosen:
        return None
    cand, verdict = chosen

    # 자동으로 나간 것도 화면에 남는다. 안 보이면 없는 것과 같다.
    await notify_only(
        tool_name, tool_input,
        "목표 승인 설정으로 통과 (%s, %d/%d회)"
        % (cand.title[:40], verdict.used, verdict.max),
        session_id=session_id,
        tenant_id=str(tool_input.get("tenant_id") or ""),
        gate_source="goal_policy", risk_level=risk_level or "high",
        label="목표 승인",
    )
    return cand.goal_id


async def _consume_secret_approval(
    tool_name: str, tool_input: dict[str, Any], session_id: str,
) -> bool:
    """사람이 누른 단건 카드만 소비한다. 동일 카드의 동시 사용은 행 잠금으로 직렬화된다."""
    from app.core.db_pool import get_pool
    from app.services.approval_card_execution import approver_context

    op = secret_write_gate.operation(tool_name, tool_input)
    if (not session_id or not op or not secret_write_gate.valid_project(_approval_project(tool_name, tool_input))
            or not secret_write_gate.registered_hosts(op)):
        return False
    work_key = "secret:" + _secret_binding(session_id, tool_name, tool_input)
    async with get_pool().acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            """
            SELECT a.id, a.tenant_id, a.decided_by
            FROM agent_permission_requests a
            JOIN chat_sessions s ON s.id::text = a.requested_by AND s.tenant_id = a.tenant_id
            WHERE a.work_key = $1 AND a.requested_by = $2 AND a.action_type = $3
              AND a.gate_source = 'live_trading' AND a.tier = 'approve'
              AND a.risk_level = 'critical' AND a.decision = 'approved'
              AND a.expires_at > now() AND a.max_executions = 1
              AND a.approval_scope->>'scope' = 'single'
              AND a.approval_scope->>'target' = $1
              AND a.approval_scope->'used' = '0'::jsonb
              AND NOT (a.approval_scope ?| ARRAY['policy_review', 'manager_session_id', 'goal_id', 'schedule_guard'])
              AND a.decided_by <> '' AND a.decided_by NOT LIKE '%:%'
            ORDER BY a.decided_at DESC LIMIT 1 FOR UPDATE OF a
            """,
            work_key, session_id, tool_name,
        )
        if not row:
            return False
        # 결정 API는 사용자 id를 남긴다. 실제 활성 사람 계정과 소속을 다시 확인한다.
        principal = await approver_context(
            conn, row["tenant_id"], row["decided_by"], policy_approval=True, lock=True,
        )
        user = principal["user"]
        if principal["membership"]["role"] != "owner" or not (user["is_admin"] or user["user_role"] == "ceo"):
            return False
        return bool(await conn.fetchval(
            """
            UPDATE agent_permission_requests
               SET approval_scope = approval_scope || jsonb_build_object(
                   'used', 1, 'last_used_by', $2::text, 'last_used_at', now(),
                   'last_used_target', $3::text, 'last_used_tool', $4::text),
                   updated_at = now()
             WHERE id = $1 AND approval_scope->'used' = '0'::jsonb
               AND expires_at > clock_timestamp()
            RETURNING id
            """,
            row["id"], session_id, work_key, tool_name,
        ))


async def is_approved(tool_name: str, tool_input: Dict[str, Any], session_id: str = "",
                      risk_level: str = "", *, approval_request_id: str = "",
                      scheduled_scope: Optional[Dict[str, Any]] = None) -> bool:
    """이미 승인된 **범위** 안인지.

    예전에는 `work_key` 하나로만 찾았다. 그 키에 명령 본문 해시가 들어 있어
    **명령이 한 글자만 달라도 새 승인을 요구**했다. "이 미션 동안" 을 눌러도
    다음 수정에서 또 물었다는 뜻이다 — 대표님이 화면을 계속 쳐다봐야 했던
    이유다(2026-09-15 지적).

    이제 범위를 실제로 본다.

        single   이 요청 하나 (work_key 정확히 일치)
        mission  같은 세션 + 같은 도구 + **같은 대상**
        session  같은 세션 + 같은 도구 (대상은 묻지 않는다)
        project  같은 프로젝트 + 같은 도구 + 같은 대상 (**세션을 넘는다**)
        goal     그 목표가 살아 있는 동안 + 같은 도구

    2026-09-15 대표님 지시로 `session`·`project` 가 붙었다. 미션 범위가
    대상 지문까지 맞아야 해서, 파일 하나를 끝내고 다음 파일로 넘어갈 때마다
    새 카드가 떴다 — 12시간에 카드 89장, 실사용 18회(실측). 한 대화에서
    여러 파일을 고치는 것이 보통인데 범위가 그것을 담지 못했다.

    **주문·자금(critical)은 이 두 범위로 통과하지 않는다.** 넓은 범위는
    "같은 종류의 일을 계속 한다" 는 뜻이지 "돈이 나가는 일을 계속 해도
    된다" 는 뜻이 아니다. 승인 화면에서도 그 버튼을 그리지 않지만, 여기서
    한 번 더 막는다 — 화면은 바뀌어도 이 조회는 남는다.

    **무제한은 없다.** 어느 범위든 횟수 상한을 넘기면 다시 묻는다. 목표가
    끝나면 `_active_goal_ids` 에서 빠지므로 골 승인도 자동으로 닫힌다.

    미션 범위에 대상을 넣은 이유는 `_target_key` 주석에 적었다 — 요약하면,
    파일 하나를 승인했더니 세션의 모든 쓰기가 열렸다(2026-09-15 실측).
    대상 지문이 없는 옛 승인은 여기서 **맞지 않는다.** 다시 묻는 쪽이
    잘못 통과시키는 쪽보다 낫다.
    """
    from app.core.db_pool import get_pool

    if secret_write_required(tool_name, tool_input):
        # 예약 검사나 일반 승인 조회는 이 카드를 소비할 권한이 없다.
        return False

    if scheduled_scope is not None:
        # 예약 전체 기간 승인은 일반 호출/넓은 범위 승인과 섞거나 횟수를 소비하지 않는다.
        # 클라이언트가 보낸 해시를 믿지 않고 현재 명령 전문에서 다시 계산한다.
        import uuid

        try:
            request_id = uuid.UUID(approval_request_id)
            command_hash = hashlib.sha256(str(tool_input.get("command") or "").encode("utf-8")).hexdigest()
            if (scheduled_scope.get("command_sha256") != command_hash
                    or scheduled_scope.get("project") != tool_input.get("project")):
                return False
            return bool(await get_pool().fetchval(
                """SELECT EXISTS (
                    SELECT 1 FROM agent_permission_requests
                    WHERE id = $1::uuid AND decision = 'approved' AND expires_at > now()
                      AND gate_source = 'scheduled_job' AND action_type = $2
                      AND requested_by = $3
                      AND approval_scope->'schedule_guard' = $4::jsonb
                )""",
                request_id, tool_name, session_id or "unknown",
                json.dumps(scheduled_scope, sort_keys=True, ensure_ascii=False),
            ))
        except Exception as exc:
            logger.warning("scheduled_approval_lookup_failed", error=type(exc).__name__)
            return False

    payload = _approval_payload(tool_input)
    if payload is None:
        return False
    work_key = _work_key(session_id, tool_name, payload)
    target_key = _target_key(tool_input)
    goal_ids = await _active_goal_ids(session_id)
    # 넓은 범위를 쓸 수 있는가. critical 이면 goal·session·project가 꺼진다.
    wide_ok = (risk_level or "") != "critical"
    # db_safe_write 가 AADS 밖(GO100/KIS 등) DB 를 향하면 대상을 묻지 않는 넓은 범위
    # (goal·session)로는 통과시키지 않는다. 그 승인들은 project 라우팅이 생기기 전
    # AADS DB 쓰기를 전제로 받은 것이라, 그대로 두면 라우팅 추가만으로 다른 DB 까지 열린다.
    # 미지원 project 는 어차피 실행 단계에서 차단되므로 여기서는 AADS 외 값이면 모두 좁힌다.
    if tool_name in _PROJECT_UNKNOWN_TOOLS:
        raw_project = str(tool_input.get("project") or "").strip().upper()
        if raw_project and raw_project != "AADS":
            wide_ok = False
            goal_ids = []
    target_project = _approval_project(tool_name, tool_input)
    # 지금 이 파일이 승인 당시와 같은 내용인가. 다르면 mission/session/
    # project 범위 아래에서도 이 요청은 맞지 않는다 (_file_fingerprint 참고).
    file_fp = _file_fingerprint(tool_input)
    try:
        pool = get_pool()
        row = await pool.fetchrow(
            """
            SELECT id::text AS id, tenant_id, decided_by, max_executions,
                   COALESCE((approval_scope->>'used')::int, 0) AS used,
                   COALESCE(approval_scope->>'scope', 'single') AS scope
            FROM agent_permission_requests
            WHERE decision = 'approved' AND expires_at > now()
              AND COALESCE(gate_source, '') <> 'scheduled_job'
              AND (
                    work_key = $1
                 OR (approval_scope->>'scope' = 'mission'
                     AND requested_by = $2 AND action_type = $3
                     AND approval_scope->>'target' = $5
                     AND COALESCE(approval_scope->>'file_fp', '') IN ('', $8))
                 OR ($6 AND approval_scope->>'scope' = 'goal'
                     AND action_type = $3
                     AND approval_scope->>'goal_id' = ANY($4::text[]))
                 -- 이 대화 동안: 같은 세션의 같은 도구면 대상을 묻지 않는다.
                 OR ($6 AND approval_scope->>'scope' = 'session'
                     AND requested_by = $2 AND action_type = $3
                     AND COALESCE(approval_scope->>'file_fp', '') IN ('', $8))
                 -- 이 프로젝트 동안: 세션을 넘는다. 그래서 프로젝트를 모르는
                 -- 호출($7 = '')은 여기에 걸리지 않는다 — 무엇을 여는지
                 -- 모르는 채로 여는 것이 가장 나쁘다.
                 OR ($6 AND $7 <> '' AND approval_scope->>'scope' = 'project'
                     AND action_type = $3
                     AND UPPER(COALESCE(approval_scope->>'project', '')) = $7
                     AND COALESCE(approval_scope->>'target', '') <> ''
                     AND approval_scope->>'target' = $5
                     AND COALESCE(approval_scope->>'file_fp', '') IN ('', $8))
              )
            -- 넓은 것부터 쓴다. 좁은 승인을 남겨 두어야 그 대상에 다시
            -- 물어보지 않는다.
            ORDER BY CASE COALESCE(approval_scope->>'scope', 'single')
                         WHEN 'goal' THEN 0 WHEN 'project' THEN 1
                         WHEN 'session' THEN 2 WHEN 'mission' THEN 3 ELSE 4 END,
                     decided_at DESC
            LIMIT 1
            """,
            work_key, session_id, tool_name, goal_ids or [""], target_key,
            wide_ok, target_project, file_fp,
        )
        if not row:
            return False
        if int(row["used"]) >= int(row["max_executions"] or 1):
            logger.info(
                "approval_exhausted id=%s scope=%s used=%s max=%s",
                row["id"][:8], row["scope"], row["used"], row["max_executions"],
            )
            return False
        # 횟수와 사용 주체를 한 번의 UPDATE로 함께 기록한다.
        usage_sql = """
            UPDATE agent_permission_requests
               SET approval_scope = approval_scope || jsonb_build_object(
                   'used', COALESCE((approval_scope->>'used')::int, 0) + 1,
                   'last_used_by', $2::text, 'last_used_at', now(),
                   'last_used_target', $3::text, 'last_used_tool', $4::text,
                   'used_log', (
                       SELECT COALESCE(jsonb_agg(entry ORDER BY ord), '[]'::jsonb)
                       FROM (
                           SELECT entry, ord FROM jsonb_array_elements(
                               CASE WHEN jsonb_typeof(approval_scope->'used_log') = 'array'
                                    THEN approval_scope->'used_log' ELSE '[]'::jsonb END
                               || jsonb_build_array(jsonb_build_object(
                                   'session', $2::text, 'target', $3::text,
                                   'tool', $4::text, 'at', now()))
                           ) WITH ORDINALITY AS history(entry, ord)
                           ORDER BY ord DESC LIMIT 20
                       ) recent
                   )), updated_at = now()
             WHERE id = $1::uuid
            """
        usage_args = (row["id"], session_id, target_key, tool_name)
        if str(row.get("decided_by") or "").startswith("manager:"):
            from app.services.approval_card_manager import recheck_managed_execution

            async with pool.acquire() as conn, conn.transaction():
                await recheck_managed_execution(
                    conn, row["tenant_id"], row["id"], lock=True, expected_decider=row["decided_by"],
                )
                # Concurrent callers may both see an unused card before taking the lock.
                used = await conn.fetchval(
                    usage_sql + """ AND requested_by=$2 AND action_type=$4 AND work_key=$5
                        AND approval_scope->>'scope'='single' AND approval_scope->>'target'=$3
                        AND approval_scope->>'file_fp'=$6
                        AND COALESCE((approval_scope->>'used')::int, 0)=0
                        AND expires_at > clock_timestamp() RETURNING 1""",
                    *usage_args, work_key, file_fp,
                )
                if not used:
                    return False
        else:
            # 조회 뒤 다른 호출이 먼저 소비하거나 승인이 만료·철회될 수 있다.
            status = await pool.execute(
                usage_sql + """ AND decision = 'approved'
                    AND expires_at > clock_timestamp()
                    AND COALESCE((approval_scope->>'used')::int, 0) < max_executions""",
                *usage_args,
            )
            if status != "UPDATE 1":
                return False
        logger.info("approval_used id=%s scope=%s session=%s tool=%s target=%s used=%s/%s",
                    row["id"], row["scope"], session_id, tool_name, target_key,
                    int(row["used"]) + 1, row["max_executions"] or 1)
        return True
    except Exception as exc:
        logger.warning("is_approved_failed error=%s", str(exc)[:160])
        return False


async def check(tool_name: str, tool_input: Dict[str, Any]) -> Optional[str]:
    """도구 실행 전 검사. 막을 것이면 담당에게 보여줄 JSON 을 돌려준다.

    통과면 None. 호출자는 None 일 때만 도구를 실행한다.
    """
    tier, risk_level, reason = await classify_execution_tier(tool_name, tool_input)
    if tier in (TIER_PASS, TIER_NOTIFY):
        from app.services.runner_repeat_guard import schedule_automatic_tier

        schedule_automatic_tier(tool_name, tool_input, tier or "pass")
    if tier == TIER_PASS:
        return None

    session_id = str(tool_input.get("session_id") or "")
    tenant_id = str(tool_input.get("tenant_id") or "")

    if tier == TIER_NOTIFY:
        # 막지 않는다. 되돌릴 수 있는 일까지 막으면 담당이 멈추고, 멈춘
        # 담당은 우회로를 찾는다. 그때부터 게이트는 없는 것과 같다.
        await notify_only(
            tool_name, tool_input, reason,
            session_id=session_id, tenant_id=tenant_id, risk_level=risk_level,
        )
        return None

    if secret_write_required(tool_name, tool_input):
        request = tool_input.copy()
        op = secret_write_gate.operation(tool_name, request)
        blocked = json.dumps({
            "error": "secret_write_blocked", "blocked": True, "message": secret_write_gate.USAGE,
        }, ensure_ascii=False)
        if not op:
            return blocked
        try:
            # ToolExecutor의 실행 직전 검사에서만 단건을 소비하고 명령을 교체한다.
            if await _consume_secret_approval(tool_name, request, session_id):
                if tool_input != request:
                    return blocked
                tool_input["command"] = secret_write_gate.host_command(op)
                return None
            request_id = await request_approval(
                tool_name, request, reason, session_id=session_id, tenant_id=tenant_id,
                risk_level="critical",
            )
        except Exception as exc:  # noqa: BLE001 — DB·권한 확인 실패 시 실행 금지
            logger.warning("secret_gate_failed", error=type(exc).__name__)
            return blocked
        if not request_id:
            return blocked
        return json.dumps({
            "error": "live_trading_approval_required", "blocked": True, "reason": _SECRET_REASON,
            "request_id": request_id,
            "message": "스크립트와 대상을 확인하고 대표님 직접 승인을 기다리세요.",
        }, ensure_ascii=False)

    if tool_name == "run_remote_command":
        command = tool_input.get("command") or ""
        try:
            shlex.split(command.strip())
        except ValueError:
            return json.dumps({
                "error": "command_parse_failed", "blocked": True,
                "message": "명령어 형식을 확인하세요. 따옴표나 이스케이프 문자가 올바르지 않습니다.",
            }, ensure_ascii=False)

    if await is_approved(tool_name, tool_input, session_id, risk_level):
        logger.info("live_trading_gate_approved_pass tool=%s session=%s",
                    tool_name, session_id[:8])
        return None

    # 목표에 걸어 둔 승인 설정. 대표님이 그 목표 동안 미리 허락해 두신 등급이면
    # 여기서 통과한다 — 매번 묻지 않기 위해 존재한다.
    # 게이트/승인 카드 구현은 목표의 high/critical 사전승인 범위에서도 제외한다.
    if is_approval_protected_path(_text_of(tool_input)):
        goal_pass = None
    else:
        goal_pass = await goal_policy_allows(session_id, tool_name, tool_input, risk_level)
    if goal_pass:
        logger.info(
            "live_trading_gate_goal_policy_pass tool=%s session=%s goal=%s risk=%s",
            tool_name, session_id[:8], goal_pass[:8], risk_level,
        )
        return None

    request_id = await request_approval(
        tool_name, tool_input, reason, session_id=session_id, tenant_id=tenant_id,
        risk_level=risk_level or "high",
    )
    logger.warning(
        "live_trading_gate_blocked tool=%s session=%s request=%s reason=%s",
        tool_name, session_id[:8], (request_id or "-")[:8], reason,
    )
    return json.dumps(
        {
            "error": "live_trading_approval_required",
            "blocked": True,
            "reason": reason,
            "request_id": request_id,
            "message": (
                "실매매 조건 변경은 CEO 승인이 필요합니다. 실행하지 않았습니다.\n"
                "무엇을 왜 바꾸려는지, 예상 효과와 되돌리는 방법까지 정리해 "
                "CEO 에게 보고하고 승인을 기다리세요.\n"
                "우회 시도(다른 도구·다른 경로로 같은 변경)는 하지 마세요."
            ),
        },
        ensure_ascii=False,
    )
