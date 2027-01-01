"""
F1: Auto-RAG — 매 턴 사용자 메시지 임베딩 → memory_facts + chat_messages 시맨틱 검색.
F3: Cross-session Memory — 현재 세션뿐 아니라 모든 세션/워크스페이스 검색.

Top-5 관련 과거 컨텍스트를 Layer 4.5로 자동 주입.
토큰 예산: ~2000 tokens. 지연: ~100ms.
"""
from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict
import os
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)

# 문서 검색 행 계약(docs/contracts/AADS-015-…§3-1) 위반 누적. 프로세스 수명 동안의 필드별 건수.
DOC_CONTRACT_VIOLATIONS: Dict[str, int] = {}

_AUTO_RAG_ENABLED = os.getenv("AUTO_RAG_ENABLED", "true").lower() == "true"
_RAG_TOP_K = int(os.getenv("AUTO_RAG_TOP_K", "5"))
_RAG_TOKEN_BUDGET = int(os.getenv("AUTO_RAG_TOKEN_BUDGET", "2000"))
_CROSS_SESSION_WEIGHT = float(os.getenv("AUTO_RAG_CROSS_SESSION_WEIGHT", "0.85"))

# Message-search limits are process-local and intentionally not configurable.
_MESSAGE_INDEX_TIMEOUT_MS = 1500
_MESSAGE_RECENT_TIMEOUT_MS = 3000
_MESSAGE_RECENT_LIMIT = 3000
_MESSAGE_CACHE_TTL = 600
_MESSAGE_CACHE_MAX = 200
_MESSAGE_CONCURRENCY = 2
_MESSAGE_WAIT_SECONDS = 5
_MESSAGE_SEARCH_SEMAPHORE = asyncio.Semaphore(_MESSAGE_CONCURRENCY)
_MESSAGE_SCOPE_CACHE = OrderedDict()

# CEO 통합지시 워크스페이스 — 전 프로젝트 시맨틱 검색 대상
# 통합지시 검색 범위는 `project_config` 가 정본이다 — 사본을 만들지 마라.
# 환경변수 `CEO_ORCHESTRATOR_PROJECTS` 로 바꾼다.
from app.core.project_config import ORCHESTRATOR_PROJECTS as _CEO_ORCHESTRATOR_PROJECTS


def _is_ceo_orchestrator(project: Optional[str]) -> bool:
    """CEO 통합지시 워크스페이스 여부 판별. 일반 프로젝트 세션은 격리 유지."""
    if not project:
        return False
    return "CEO" in project.upper() or "통합" in project


async def build_auto_rag_context(
    user_message: str,
    session_id: str,
    project: Optional[str] = None,
    current_message_ids: Optional[set] = None,
) -> str:
    """사용자 메시지에 대한 Auto-RAG 컨텍스트 생성.

    Returns:
        XML-wrapped context string for Layer 4.5 injection.
    """
    if not _AUTO_RAG_ENABLED or not user_message or len(user_message) < 10:
        return ""

    try:
        # 임베딩을 한 번만 생성하여 search + reask detection에 재사용
        from app.services.chat_embedding_service import embed_texts
        embeddings = await embed_texts([user_message[:500]])
        if not embeddings or not embeddings[0]:
            return ""
        query_emb = embeddings[0]

        # 찾는 쪽 벡터는 두 벌이다.
        #
        #   query_emb  접두어 없음 — memory_facts 용. 저장된 쪽이 아직 옛
        #              세대라서 같은 규격으로 비교해야 한다.
        #   ask_emb    `search_query: ` 접두어 — doc_chunks 와 세대 2
        #              chat_messages 용.
        #
        # 세대가 다른 벡터끼리 비교하면 유사도 숫자는 나오는데 뜻이 없다.
        # 한 벌로 두 세대를 다 찾으려다 2026-09-14 하루를 날렸다.
        ask_emb = None
        try:
            from app.services.doc_index import embed_query

            ask_emb = await embed_query(user_message[:500])
        except Exception as e:
            logger.debug("auto_rag_query_embed_failed", error=str(e))

        results = await _search_relevant(
            query_emb, session_id, project, current_message_ids, user_message,
            ask_emb=ask_emb,
        )

        # 그래프 근거는 벡터 검색과 별개다.
        #
        # 질문에 파일 경로·커밋·오류 키가 들어 있으면 그것이 **무엇과
        # 이어져 있는지**를 준다 — 어떤 오류가 그 파일에 있었고, 어느
        # 커밋이 고쳤고, 어느 문서가 설명하는지.
        #
        # 벡터 검색이 빈손이어도 그래프는 답이 있을 수 있다. 예전처럼
        # 여기서 일찍 반환하면 그 근거까지 같이 버린다.
        #
        # 관계가 없으면 빈 문자열이다. 억지로 비슷한 것을 끌어오지 않는다 —
        # 그래프의 값어치는 "확실히 이어져 있다" 하나다.
        graph_context = ""
        try:
            from app.services.kg_query import context_for_question

            graph_context = await context_for_question(user_message)
        except Exception as e:
            logger.debug("auto_rag_graph_failed", error=str(e))

        if not results:
            return graph_context

        # A4: Re-ask detection — same session, high similarity, recent (임베딩 재사용)
        reask_warning = ""
        try:
            reask_detected = await _detect_reask(ask_emb, session_id)
            if reask_detected:
                reask_warning = (
                    "\u26a0\ufe0f \uc774\uc804\uc5d0 \uc720\uc0ac\ud55c \uc9c8\ubb38\uc774 "
                    "\uc788\uc5c8\uc2b5\ub2c8\ub2e4. \uc774\uc804 \ub2f5\ubcc0\uc774 "
                    "\ubd80\uc871\ud588\uc744 \uc218 \uc788\uc73c\ub2c8 \ub354 \uc815\ud655\ud558\uace0 "
                    "\uc0c1\uc138\ud558\uac8c \ub2f5\ubcc0\ud558\uc138\uc694.\n"
                )
        except Exception:
            pass

        lines = []
        from app.core.token_utils import estimate_tokens
        total_tokens = 0
        used_fact_ids = []  # HIGH-5: 최종 출력에 포함된 fact ID만 추적

        for r in results:
            source = r.get("source", "")
            text = r.get("text", "")
            sim = r.get("similarity", 0)
            ts = r.get("timestamp", "")

            # Cross-session 가중치 적용 (F3)
            origin = r.get("origin", "")
            if origin == "cross_session":
                sim *= _CROSS_SESSION_WEIGHT

            # 문서 근거는 머리말을 따로 만든다. `timestamp` 한 칸만 찍으면
            # 경로·hash·승인상태가 **최종 문자열에서** 사라지고, 읽는 쪽은
            # 그 문장을 "출처를 확인할 수 없는 현재 사실" 로 읽는다.
            # dict 에 값을 담아 두는 것만으로는 부족하다 — LLM 이 보는 것은
            # 아래 한 줄뿐이다.
            is_doc = r.get("kind") == "doc"
            stamp = _doc_evidence_header(r) if is_doc else ts
            head = f"- [{source}] ({stamp}, 유사도:{sim:.2f}) "
            line = head + text
            line_tokens = estimate_tokens(line)

            if total_tokens + line_tokens > _RAG_TOKEN_BUDGET:
                # 문서는 줄째로 버리지 않고 본문만 줄인다. 예산이 모자라
                # 통째로 떨어뜨리면 그 근거의 출처·날짜·승인상태까지 같이
                # 사라져, 남는 것이 "어디서 왔는지 모르는 문장" 이 된다.
                if not is_doc:
                    break
                trimmed = _fit_doc_line(head, text, _RAG_TOKEN_BUDGET - total_tokens)
                if trimmed is None:
                    break
                line = trimmed
                line_tokens = estimate_tokens(line)

            lines.append(line)
            total_tokens += line_tokens
            # fact_id가 있으면 (memory_facts 출처) 추적
            if r.get("fact_id"):
                used_fact_ids.append(r["fact_id"])

        if not lines:
            return ""

        context = "\n".join(lines)

        block = (
            (graph_context + "\n" if graph_context else "")
            + f"<auto_rag_context>\n"
            f"{reask_warning}"
            f"## 관련 과거 컨텍스트 (자동 검색)\n"
            f"{context}\n"
            f"</auto_rag_context>"
        )

        logger.info("auto_rag_injected", results=len(lines), tokens=total_tokens, session=session_id[:8])
        from app.core.memory_recall import FactContext
        return FactContext(block, used_fact_ids)

    except Exception as e:
        logger.debug("auto_rag_build_error", error=str(e))
        return ""


async def _search_relevant(
    query_emb: list,
    session_id: str,
    project: Optional[str],
    current_message_ids: Optional[set],
    query_text: str = "",
    ask_emb: Optional[list] = None,
) -> List[Dict[str, Any]]:
    """memory_facts + chat_messages + 문서에서 시맨틱 검색.

    `query_emb` 는 접두어 없는 벡터(memory_facts 용), `ask_emb` 는
    `search_query: ` 접두어가 붙은 벡터(문서·세대 2 채팅 메시지 용)다.
    둘 다 바깥에서 한 번씩 만들어 넘긴다 — 여기서 또 만들면 CPU Ollama 에
    같은 문장을 두 번 태운다.
    """
    import asyncio

    results = []
    try:
        # 병렬: memory_facts + chat_messages + 문서
        #
        # 2026-09-14 문서 추가. 그 전까지 대표님이 "이거 왜 이렇게 돼 있지" 라고
        # 물어도 문서가 근거로 잡히지 않았다 — 검색 대상이 아니었기 때문이다.
        # 문서 823건이 저장소에 있는데 채팅은 그걸 못 봤다.
        fact_results, msg_results, doc_results = await asyncio.gather(
            _search_memory_facts(query_emb, project),
            _search_chat_messages(ask_emb, session_id, project),
            _search_documents(ask_emb, project, query_text, session_id),
            return_exceptions=True,
        )

        if isinstance(doc_results, list):
            results.extend(doc_results)
        if isinstance(fact_results, list):
            results.extend(fact_results)
        if isinstance(msg_results, list):
            # 현재 대화 히스토리와 중복 제거
            for r in msg_results:
                msg_id = r.get("msg_id", "")
                if current_message_ids and msg_id in current_message_ids:
                    continue
                results.append(r)

        # 유사도 내림차순 정렬 후 Top-K
        results.sort(key=lambda x: x.get("similarity", 0), reverse=True)
        return results[:_RAG_TOP_K]

    except Exception as e:
        logger.debug("auto_rag_search_error", error=str(e))
        return []


async def _resolve_doc_scope(session_id: str):
    """세션에 **저장된** tenant·user 로 문서 검색 범위를 만든다.

    요청 본문이나 질문 텍스트에서 읽지 않는다. 확정하지 못하면 None — 호출자는
    문서 검색을 하지 않는다(fail-closed). Auto-RAG 는 관리자 승격을 하지 않는다:
    정본 문서는 그 사용자에게 project grant 가 있을 때만 맥락에 들어간다.
    """
    from app.services.doc_index import DocScopeError, DocSearchScope

    if not session_id:
        return None
    try:
        from app.core.db_pool import get_pool

        row = await get_pool().fetchrow(
            "SELECT tenant_id::text AS tenant_id, user_id FROM chat_sessions WHERE id = $1::uuid",
            session_id,
        )
    except Exception as e:
        logger.debug("auto_rag_doc_scope_failed", error=str(e))
        return None
    if not row or not row["tenant_id"]:
        return None
    try:
        return DocSearchScope(tenant_id=row["tenant_id"], user_id=row["user_id"] or "", elevated=False)
    except DocScopeError:
        return None


async def _search_documents(
    query_emb: list, project: Optional[str], query_text: str = "", session_id: str = ""
) -> List[Dict]:
    """저장소 문서에서 검색. 결과에 출처 경로를 넣는다.

    근거 경로가 없으면 비전문가는 답을 검증할 방법이 없다. "어디에 그렇게
    적혀 있나" 에 답할 수 있어야 문서를 붙인 의미가 있다.
    """
    try:
        from app.services.doc_index import search_docs

        # 접두어 붙은 질문 벡터가 없으면 문서 검색은 건너뛴다 — 접두어 없는
        # 벡터로 찾느니 안 찾는 편이 낫다.
        if query_emb is None:
            return []
        scope = await _resolve_doc_scope(session_id)
        if scope is None:
            return []
        rows = await search_docs(
            query_emb, top_k=_RAG_TOP_K, project=project, query_text=query_text, scope=scope,
        )
    except Exception as e:
        logger.debug("auto_rag_doc_search_failed", error=str(e))
        return []

    import os

    out: List[Dict] = []
    fused_base = max(
        (float(r.get("similarity", 0.0)) for r in rows if r.get("rrf_score") is not None),
        default=0.0,
    )
    for position, r in enumerate(rows):
        path = r.get("doc_path", "")
        heading = r.get("heading", "")
        title = r.get("title", "")
        # 포맷터가 읽는 키는 `text`/`source` 와, 문서일 때 머리말을 만드는
        # `path`/`doc_sha256`/`doc_mtime`/`indexed_at`/`authority_status`/
        # `currency_status` 다. 문서 출처는 **파일 경로**여야 한다 — "어디에
        # 그렇게 적혀 있나" 에 답할 수 있어야 근거로서 쓸모가 있다.
        where = f"{title} › {heading}" if heading else title
        # The caller merges documents with other semantic sources by `similarity`.
        # Preserve RRF ordering with a tiny monotonic offset while retaining the
        # original score scale; otherwise that later sort silently undoes fusion.
        similarity = r.get("similarity", 0.0)
        if r.get("rrf_score") is not None:
            similarity = fused_base - (position * 1e-6)
        # 날짜는 **종류를 밝혀서만** 내보낸다.
        #
        #   mtime       파일이 마지막으로 바뀐 시각. 문서가 쓰인 시각도,
        #               운영에서 검증된 시각도 아니다.
        #   indexed_at  우리가 색인한 시각. 문서의 나이와 무관하다.
        #
        # 2026-10-01 이전에는 이 칸에 파일 경로가 들어가 있었고(포맷터가
        # `({ts}, 유사도:…)` 로 그대로 찍는다), 그 다음 판에서는 둘 중 아무
        # 거나 집어 날짜 하나만 찍었다. 둘 다 같은 오인을 만든다 — 색인일만
        # 찍히면 반년 전 문서가 오늘 자료로 읽힌다. 그래서 fallback 을 없애고
        # 두 날짜를 각자 이름표를 달아 내보낸다(`_doc_evidence_header`).
        doc_mtime = r.get("mtime")
        indexed_at = r.get("indexed_at")
        violations = _check_doc_contract(r)
        file_changed = _format_doc_stamp(doc_mtime)
        stamp = f"파일변경일 {file_changed}" if file_changed else "작성일 미상"

        # 색인은 "이 문서가 승인된 정본인가" 와 "지금도 유효한가" 를 확인하지
        # 않는다. doc_chunks.label 은 위치 설명자일 뿐이고(예: "KIS 문서(contabo14)")
        # 승인 정보가 없다. 그래서 날짜나 label 로 승인을 추정하지 않고
        # 두 상태를 모두 미확인으로 고정해 표시한다. 승격은 명시 manifest 가
        # 있을 때만 하고, 그 manifest 는 아직 없다(2026-10-01).
        out.append({
            "kind": "doc",
            "source": f"문서 {os.path.basename(path)} · 승인미확인",
            "msg_id": f"doc:{path}",
            "similarity": similarity,
            "text": f"[{where}] {r.get('content', '')}",
            "timestamp": stamp,
            "path": path,
            "doc_sha256": r.get("doc_sha256"),
            "doc_mtime": doc_mtime,
            "indexed_at": indexed_at,
            "label": r.get("label"),
            "contract_violations": violations,
            "authority_status": "승인미확인",
            "currency_status": "현재상태미검증",
        })
    return out


def _check_doc_contract(r: Dict[str, Any]) -> List[str]:
    """필수 4필드(doc_sha256·mtime·indexed_at·label)가 비었거나 날짜가 아니면 이름을 돌려준다.

    행은 버리지 않고 예외도 던지지 않는다 — 버리면 근거가 말없이 사라지고, 던지면 RAG 전체가 멈춘다.
    대신 카운터와 로그를 남기고 호출자가 머리말에 표시한다.
    """
    bad: List[str] = []
    if not str(r.get("doc_sha256") or "").strip():
        bad.append("doc_sha256")
    if not str(r.get("label") or "").strip():
        bad.append("label")
    if not _format_doc_stamp(r.get("mtime")):
        bad.append("mtime")
    if not _format_doc_stamp(r.get("indexed_at")):
        bad.append("indexed_at")
    for name in bad:
        DOC_CONTRACT_VIOLATIONS[name] = DOC_CONTRACT_VIOLATIONS.get(name, 0) + 1
    if bad:
        logger.warning("doc_contract_violation", fields=bad, path=str(r.get("doc_path") or ""))
    return bad


def _format_doc_stamp(value: object) -> str:
    """**검증된 날짜만** `YYYY-MM-DD` 로 돌려준다. 아니면 빈 문자열.

    문자열은 실제로 파싱되는 것만 통과시킨다. 앞 10자를 잘라 그대로
    내보내던 판에서는 "문서가 쓰인 시각" 같은 설명문이나 깨진 값이 날짜
    자리에 찍혔고, 읽는 쪽은 날짜 자리에 있는 것을 날짜로 믿는다. 그
    오인이 이 작업의 출발점이다.

    날짜 종류(파일변경일·색인일)는 여기서 붙이지 않는다 — 값만 만들고
    이름표는 `_doc_evidence_header` 가 붙인다.
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (datetime, date)):  # datetime 은 date 의 하위형
        return value.strftime("%Y-%m-%d")
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    # DB 문자열(`2026-09-18 10:49:12+09`, `2026-09-18T10:49:12`)의 날짜부만 본다.
    candidate = text.replace("T", " ", 1).split(" ", 1)[0]
    try:
        return date.fromisoformat(candidate).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _doc_evidence_header(r: Dict[str, Any]) -> str:
    """문서 근거의 머리말. 최종 RAG 문자열에 실제로 찍히는 줄이다.

    담는 것은 다섯 가지다 — 파일변경일, 색인일, 승인상태, 현재상태, 그리고
    전체 경로와 내용 hash. 날짜는 **종류를 숨기지 않는다.** 한 날짜만 이름표
    없이 찍으면 읽는 쪽이 그것을 작성일이나 승인일로 읽는다.

    `mtime` 이 없으면 작성일을 모른다고 적고 색인일만 남긴다 — 색인일을
    작성일 자리에 올리지 않는다.
    """
    file_changed = _format_doc_stamp(r.get("doc_mtime"))
    indexed = _format_doc_stamp(r.get("indexed_at"))
    parts = [
        f"파일변경일 {file_changed}" if file_changed else "작성일 미상(파일변경일 없음)",
        f"색인일 {indexed}" if indexed else "색인일 미상",
        str(r.get("authority_status") or "승인미확인"),
        str(r.get("currency_status") or "현재상태미검증"),
    ]
    path = str(r.get("path") or "").strip()
    if path:
        parts.append(f"경로 {path}")
    sha = str(r.get("doc_sha256") or "").strip()
    if sha:
        parts.append(f"hash {sha[:12]}")
    violations = r.get("contract_violations") or []
    if violations:
        parts.append("계약위반 " + ",".join(violations))
    return " · ".join(parts)


_DOC_BODY_TRIM_MARK = "…(본문 예산초과로 줄임)"


def _fit_doc_line(head: str, text: str, budget_tokens: int) -> Optional[str]:
    """남은 예산에 맞춰 문서 **본문만** 줄인다. 머리말이 안 들어가면 None.

    머리말은 줄이지 않는다. 출처·날짜·승인상태를 지우고 본문만 남기면 그
    본문이 어디서 왔는지 확인할 수 없고, 확인할 수 없는 문장은 근거가
    아니다. 예산이 머리말조차 못 담으면 그 줄은 포기한다.
    """
    from app.core.token_utils import estimate_tokens

    if estimate_tokens(head + _DOC_BODY_TRIM_MARK) > budget_tokens:
        return None
    if estimate_tokens(head + text) <= budget_tokens:
        return head + text
    body = text
    while body and estimate_tokens(head + body + _DOC_BODY_TRIM_MARK) > budget_tokens:
        body = body[: len(body) - max(8, len(body) // 8)]
    return head + body.rstrip() + _DOC_BODY_TRIM_MARK


async def _search_memory_facts(query_emb: list, project: Optional[str]) -> List[Dict]:
    """memory_facts 테이블에서 시맨틱 검색. query_emb는 사전 생성된 임베딩."""
    try:
        from app.core.db_pool import get_pool

        pool = get_pool()
        orchestrator = _is_ceo_orchestrator(project)

        async with pool.acquire() as conn:
            if orchestrator:
                rows = await conn.fetch(
                    """
                    SELECT id, subject, detail, category, project, created_at,
                           referenced_count,
                           1 - (embedding <=> $1::vector) AS similarity
                    FROM memory_facts
                    WHERE embedding IS NOT NULL
                      AND superseded_by IS NULL
                      AND confidence > 0.3
                      AND project = ANY($3::text[])
                    ORDER BY embedding <=> $1::vector
                    LIMIT $2
                    """,
                    str(query_emb), _RAG_TOP_K * 2, _CEO_ORCHESTRATOR_PROJECTS,
                )
            elif project:
                rows = await conn.fetch(
                    """
                    SELECT id, subject, detail, category, project, created_at,
                           referenced_count,
                           1 - (embedding <=> $1::vector) AS similarity
                    FROM memory_facts
                    WHERE embedding IS NOT NULL
                      AND superseded_by IS NULL
                      AND confidence > 0.3
                      AND project = $3
                    ORDER BY embedding <=> $1::vector
                    LIMIT $2
                    """,
                    str(query_emb), _RAG_TOP_K * 2, project.upper(),
                )
            else:
                # 프로젝트 미지정 시: 공통 팩트만 검색 (타 프로젝트 오염 방지)
                rows = await conn.fetch(
                    """
                    SELECT id, subject, detail, category, project, created_at,
                           referenced_count,
                           1 - (embedding <=> $1::vector) AS similarity
                    FROM memory_facts
                    WHERE embedding IS NOT NULL
                      AND superseded_by IS NULL
                      AND confidence > 0.3
                      AND (project IS NULL OR project = '')
                    ORDER BY embedding <=> $1::vector
                    LIMIT $2
                    """,
                    str(query_emb), _RAG_TOP_K * 2,
                )

            results = []
            now_utc = datetime.now(timezone.utc)
            for r in rows:
                sim = float(r["similarity"]) if r["similarity"] else 0
                if sim < 0.3:
                    continue
                proj = r["project"] or ""
                ts = r["created_at"].strftime("%m/%d") if r["created_at"] else ""
                origin = "same_project" if proj == (project or "").upper() else "cross_session"

                # A2: Triple search score (Stanford Generative Agents style)
                days_old = 0.0
                if r["created_at"]:
                    created = r["created_at"]
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                    days_old = max(0, (now_utc - created).total_seconds() / 86400)
                recency_weight = math.exp(-days_old / 30)

                ref_count = int(r["referenced_count"] or 0)
                importance_weight = 1.0 + math.log(1 + ref_count) * 0.1

                final_score = sim * recency_weight * importance_weight

                # HIGH-5: referenced_count는 여기서 증가하지 않음
                # → context_builder가 실제 주입 시점에 최종 fact ID만 비동기 기록

                results.append({
                    "source": f"[{proj}] {r['category']}",
                    "text": f"{r['subject']}: {r['detail'][:200]}",
                    "similarity": final_score,
                    "timestamp": ts,
                    "origin": origin,
                    "fact_id": r["id"],  # UUID for batch update
                })

            # Re-sort by composite score
            results.sort(key=lambda x: x.get("similarity", 0), reverse=True)
            return results

    except Exception as e:
        logger.debug("auto_rag_facts_search_error", error=str(e))
        return []


async def _search_chat_messages(query_emb: Optional[list], session_id: str, project: Optional[str] = None) -> List[Dict]:
    """chat_messages 테이블에서 시맨틱 검색 (동일 프로젝트 워크스페이스 내 크로스 세션).

    **세대 2 벡터만 본다.** 2026-09-14 이전에 쌓인 33,075건은 임베딩 경로가
    끊긴 채 저장된 해시 더미다. 섞어서 검색하면 더미가 상위에 올라온다 —
    값이 난수라 어떤 질문과도 적당히 비슷하게 나오기 때문이다.
    백필은 `scripts/backfill_chat_embeddings.py` 가 채운다.
    """
    started = time.monotonic()
    scope = "orchestrator" if _is_ceo_orchestrator(project) else ("project" if project else "workspace")
    scope_value = (tuple(_CEO_ORCHESTRATOR_PROJECTS) if scope == "orchestrator"
                   else project.upper() if project else session_id)
    cache_key = (scope, scope_value)
    stage = "skipped"
    output = []
    acquired = False
    try:
        if query_emb is None:
            return output
        try:
            await asyncio.wait_for(_MESSAGE_SEARCH_SEMAPHORE.acquire(), _MESSAGE_WAIT_SECONDS)
            acquired = True
        except asyncio.TimeoutError:
            return output

        from app.core.db_pool import get_pool

        pool = get_pool()
        joins = "JOIN chat_sessions s ON s.id = m.session_id"
        if scope != "workspace":
            joins += " JOIN chat_workspaces w ON w.id = s.workspace_id"
        condition = {
            "orchestrator": "m.embedding_ver = 2 AND w.project_key = ANY($3::text[])",
            "project": "m.embedding_ver = 2 AND w.project_key = $3",
            "workspace": "m.embedding_ver = 2 AND "
                         "s.workspace_id = (SELECT workspace_id FROM chat_sessions WHERE id = $3::uuid)",
        }[scope]
        argument = list(scope_value) if scope == "orchestrator" else scope_value
        fields = "m.id, m.role, m.content, m.created_at, m.session_id::text AS session_id, s.title AS session_name"
        where = f"m.embedding IS NOT NULL AND {condition}"
        index_sql = f"""
            SELECT {fields}, 1 - (m.embedding <=> $1::vector) AS similarity
            FROM chat_messages m {joins} WHERE {where}
            ORDER BY m.embedding <=> $1::vector LIMIT $2
        """
        recent_sql = f"""
            WITH recent AS MATERIALIZED (
                SELECT {fields}, m.embedding
                FROM chat_messages m {joins} WHERE {where}
                ORDER BY m.created_at DESC NULLS LAST, m.id DESC
                LIMIT {_MESSAGE_RECENT_LIMIT}
            )
            SELECT id, role, content, created_at, session_id, session_name,
                   1 - (embedding <=> $1::vector) AS similarity
            FROM recent ORDER BY embedding <=> $1::vector LIMIT $2
        """

        async def search(sql, timeout, index=False):
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(f"SET LOCAL statement_timeout = '{timeout}ms'")
                    if index:
                        await conn.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order'")
                        await conn.execute("SET LOCAL enable_sort = off")
                    return await conn.fetch(sql, str(query_emb), _RAG_TOP_K * 2, argument)

        now = time.monotonic()
        expiry = _MESSAGE_SCOPE_CACHE.get(cache_key, 0)
        if expiry <= now:
            _MESSAGE_SCOPE_CACHE.pop(cache_key, None)
        rows = []
        needs_recent = expiry > now
        if not needs_recent:
            stage = "index"
            try:
                rows = list(await search(index_sql, _MESSAGE_INDEX_TIMEOUT_MS, True))
                needs_recent = len(rows) < _RAG_TOP_K * 2
            except Exception as exc:
                logger.warning("auto_rag_messages_search_failed", error_type=type(exc).__name__)
                needs_recent = True
            if needs_recent:
                _MESSAGE_SCOPE_CACHE[cache_key] = time.monotonic() + _MESSAGE_CACHE_TTL
                _MESSAGE_SCOPE_CACHE.move_to_end(cache_key)
                while len(_MESSAGE_SCOPE_CACHE) > _MESSAGE_CACHE_MAX:
                    _MESSAGE_SCOPE_CACHE.popitem(last=False)
        if needs_recent:
            stage = "both" if stage == "index" else "recent"
            try:
                recent_rows = await search(recent_sql, _MESSAGE_RECENT_TIMEOUT_MS)
                merged = {str(r["id"]): r for r in rows}
                for r in recent_rows:
                    key = str(r["id"])
                    if key not in merged or (r["similarity"] or 0) > (merged[key]["similarity"] or 0):
                        merged[key] = r
                rows = sorted(merged.values(), key=lambda r: r["similarity"] or 0, reverse=True)[:_RAG_TOP_K * 2]
            except Exception as exc:
                logger.warning("auto_rag_messages_search_failed", error_type=type(exc).__name__)

        for r in rows:
            sim = float(r["similarity"]) if r["similarity"] else 0
            if sim < 0.3:
                continue
            session_name = r["session_name"] or ""
            ts = ""
            if r["created_at"]:
                try:
                    ts = r["created_at"].strftime("%m/%d")
                except (AttributeError, TypeError):
                    ts = str(r["created_at"])[:10]
            output.append({
                "source": f"대화({session_name[:20]})" if session_name else "대화",
                "text": (r["content"] or "")[:200],
                "similarity": sim,
                "timestamp": ts,
                "origin": "same_session" if r["session_id"] == session_id else "cross_session",
                "msg_id": str(r["id"]),
            })
        return output
    except Exception as exc:
        logger.warning("auto_rag_messages_search_failed", error_type=type(exc).__name__)
        return output
    finally:
        if acquired:
            _MESSAGE_SEARCH_SEMAPHORE.release()
        logger.info("auto_rag_messages_search", scope=scope, project=project,
                    stage=stage, count=len(output), elapsed_ms=round((time.monotonic() - started) * 1000))


async def _detect_reask(query_emb: Optional[list], session_id: str) -> bool:
    """A4: Detect if user is re-asking a similar question within the same session (last 30 min).
    MEDIUM-1 fix: query_emb는 사전 생성된 임베딩을 재사용 (중복 API 호출 제거).
    """
    if query_emb is None:
        return False
    try:
        import uuid as _uuid
        from app.core.db_pool import get_pool

        pool = get_pool()
        sid = _uuid.UUID(session_id)

        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT 1 - (embedding <=> $1::vector) AS similarity
                FROM chat_messages
                WHERE session_id = $2
                  AND role = 'user'
                  AND embedding IS NOT NULL
                  AND embedding_ver = 2
                  AND created_at > NOW() - interval '30 minutes'
                ORDER BY embedding <=> $1::vector
                LIMIT 3
                """,
                str(query_emb), sid,
            )

            for r in rows:
                sim = float(r["similarity"]) if r["similarity"] else 0
                if sim > 0.85:
                    logger.info("a4_reask_detected", similarity=sim, session=session_id[:8])
                    return True

        return False
    except Exception as e:
        logger.debug("a4_reask_detection_error", error=str(e))
        return False
