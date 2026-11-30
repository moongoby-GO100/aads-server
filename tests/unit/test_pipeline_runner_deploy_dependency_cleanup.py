"""명시 선행이 실패한 DEPLOY_ONLY 잡의 영구 대기 방지 — 실제 PostgreSQL 실행 검증.

AADS-DEPLOY-DEPENDENCY-EXACT-ROWS-20261130 (원 작업 AADS-RUNNER-DEPLOY-DEPENDENCY-DEADLOCK-20261130).
claim 은 dep.status='done' 만 허용하는데 cleanup_blocked_dependencies 가 DEPLOY_ONLY 를 제외해,
명시 의존 부모가 실패한 배포잡이 영구 queued 로 남았다.

방법
  1. 러너 스크립트에서 cleanup_blocked_dependencies 함수 본문을 **그대로** 잘라 bash 로 실행한다.
     db_exec 자리에는 "받은 SQL 을 파일에 적고 빈 문자열을 돌려주는" 기록기만 둔다(결과를 구현하지 않는다).
  2. 기록된 세 UPDATE(released / blocked_existing / blocked_missing)를 **실제 PostgreSQL 한 세션**에서
     세대(generation)마다 같은 순서로 실행한다. 대상은 세션 TEMP 테이블 pipeline_jobs(운영 테이블은
     같은 이름이 pg_temp 에 가려져 읽기·쓰기 모두 닿지 않는다)이고 마지막에 ROLLBACK 한다.
  3. 각 UPDATE 의 RETURNING job_id 집합과 psql 이 돌려준 "UPDATE n" 행 수를 세대별로 기대값과 비교한다.

DB 를 쓸 수 없을 때: 기본은 skip 이지만 skip 은 SQL 검증 성공이 아니다.
AADS_REQUIRE_DB_TESTS=1 이면 skip 대신 실패한다(증거 수집·승인 검증은 반드시 이 값으로 실행).
AADS_RUNNER_SCRIPT_ROOT 로 스크립트 위치를 바꿀 수 있다(부모 커밋 음성 대조용).
"""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_ROOT = Path(os.environ.get("AADS_RUNNER_SCRIPT_ROOT") or ROOT / "scripts")
SCRIPTS = ("pipeline-runner.sh", "pipeline-runner.sh.local")
AUTO = '[{"event": "file_conflict_auto_dependency"}]'
DEPLOY = "TASK_ID: X\nDEPLOY_ONLY: true\nTITLE: 배포"
CODE = "TASK_ID: X\nTITLE: 코드\n\n본문에 DEPLOY_ONLY 언급"
FEEDBACK = "원문피드백"
COMPLETED = "2026-01-01 00:00:00+00"
GENERATIONS = 5

# (job_id, instruction, status, phase, depends_on, auto, error_detail, completed_at)
SEED = [
    ("P_err", CODE, "error", "error", None, False, None, COMPLETED),
    ("P_rej", CODE, "rejected", "rejected", None, False, None, COMPLETED),
    ("P_rejdone", CODE, "rejected_done", "rejected_done", None, False, None, COMPLETED),
    ("P_done", CODE, "done", "done", None, False, None, COMPLETED),
    ("P_run", CODE, "running", "coding", None, False, None, None),
    ("P_cancel", CODE, "cancelled", "cancelled", None, False, None, COMPLETED),
    ("P_nochg", CODE, "cancelled", "no_changes", None, False, "no_changes: x", COMPLETED),
    ("P_bd", CODE, "cancelled", "blocked_dependency", None, False,
     "blocked_dependency: parent P_orig is error", COMPLETED),
    ("D_err", DEPLOY, "queued", "queued", "P_err", False, None, None),
    ("D_rej", DEPLOY, "queued", "queued", "P_rej", False, None, None),
    ("D_rejdone", DEPLOY, "queued", "queued", "P_rejdone", False, None, None),
    ("D_nochg", DEPLOY, "queued", "queued", "P_nochg", False, None, None),
    ("D_bd", DEPLOY, "queued", "queued", "P_bd", False, None, None),
    ("D_missing", DEPLOY, "queued", "queued", "NOPE", False, None, None),
    ("D_auto", DEPLOY, "queued", "queued", "P_err", True, None, None),
    ("D_cancel", DEPLOY, "queued", "queued", "P_cancel", False, None, None),
    ("D_done", DEPLOY, "queued", "queued", "P_done", False, None, None),
    ("D_run", DEPLOY, "queued", "queued", "P_run", False, None, None),
    ("D_none", DEPLOY, "queued", "queued", None, False, None, None),
    ("C_err", CODE, "queued", "queued", "P_err", False, None, None),
    ("G_auto", CODE, "queued", "queued", "D_err", True, None, None),  # 손자(자동 의존)
    ("G_exp", DEPLOY, "queued", "queued", "D_err", False, None, None),  # 손자(명시 의존)
    ("H_exp", DEPLOY, "queued", "queued", "G_exp", False, None, None),  # 증손(명시 의존)
]

# 세대별 기대 RETURNING 집합 (released, blocked_existing, blocked_missing)
EXPECTED = [
    ({"D_auto", "D_cancel"}, {"C_err", "D_bd", "D_err", "D_nochg", "D_rej", "D_rejdone"}, {"D_missing"}),
    ({"G_auto"}, {"G_exp"}, set()),
    (set(), {"H_exp"}, set()),
    (set(), set(), set()),
    (set(), set(), set()),
]

STATEMENT_NAMES = ("released", "blocked_existing", "blocked_missing")


def _lit(v):
    return "NULL" if v is None else "$q$" + v + "$q$"


def _run_psql(script_sql):
    return subprocess.run(
        ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-t", "-A", "-f", "-"],
        input=script_sql, capture_output=True, text=True, timeout=120,
    )


@pytest.fixture(scope="module", autouse=True)
def _db_available():
    try:
        r = _run_psql("SELECT 1 FROM public.pipeline_jobs LIMIT 1;")
        err = r.stderr.strip()[:200] if r.returncode != 0 else ""
    except (OSError, subprocess.SubprocessError) as e:
        err = f"psql 실행 불가: {e}"
    if err:
        msg = f"실제 PostgreSQL 검증 불가(skip 은 검증 성공이 아님): {err}"
        if os.environ.get("AADS_REQUIRE_DB_TESTS") == "1":
            pytest.fail(msg)
        pytest.skip(msg)


def _emitted_updates(script):
    """실제 함수 본문을 bash 로 실행해 db_exec 로 넘어오는 SQL(세 UPDATE)을 기록한다."""
    text = (SCRIPT_ROOT / script).read_text(encoding="utf-8").splitlines(keepends=True)
    start = next(i for i, ln in enumerate(text) if ln.startswith("cleanup_blocked_dependencies() {"))
    end = next(i for i in range(start, len(text)) if text[i] == "}\n")
    fn = "".join(text[start:end + 1])
    header = next(ln for ln in text if ln.startswith("DEPLOY_ONLY_HEADER_SQL="))
    with tempfile.TemporaryDirectory() as cap:
        harness = (
            header
            + 'log() { :; }\nwarn_stuck_dependency_queue() { :; }\napply_batch_release_directive() { :; }\n'
            + 'db_exec() { local n; n=$(ls "$CAP" | wc -l); printf "%s\\n" "$1" > "$CAP/$(printf %02d "$n").sql"; }\n'
            + fn + "\ncleanup_blocked_dependencies\n"
        )
        r = subprocess.run(["bash", "-c", harness], env=dict(os.environ, CAP=cap),
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        files = sorted(Path(cap).glob("*.sql"))
        sqls = [f.read_text(encoding="utf-8") for f in files]
    assert len(sqls) == 3, f"cleanup 이 UPDATE 3개를 방출해야 한다: {len(sqls)}"
    assert all(s.lstrip().startswith("UPDATE pipeline_jobs") for s in sqls)
    return sqls


def _build_session_sql(sqls):
    out = ["BEGIN;",
           "CREATE TEMP TABLE pipeline_jobs (LIKE public.pipeline_jobs INCLUDING DEFAULTS);"]
    for jid, ins, st, ph, dep, auto, err, comp in SEED:
        out.append(
            "INSERT INTO pipeline_jobs (job_id, chat_session_id, project, instruction, status, phase, depends_on,"
            " logs, error_detail, review_feedback, completed_at) VALUES ("
            f"'{jid}','s','AADS',{_lit(ins)},'{st}','{ph}',{_lit(dep).replace('$q$', chr(39)) if dep else 'NULL'},"
            f"'{AUTO if auto else '[]'}'::jsonb,{_lit(err).replace('$q$', chr(39)) if err else 'NULL'},"
            f"'{FEEDBACK}',{('timestamptz ' + chr(39) + comp + chr(39)) if comp else 'NULL'});"
        )
    # 안전장치: 이 세션의 pipeline_jobs 는 반드시 TEMP 여야 한다.
    out.append("SELECT 'TEMPCHECK ' || (SELECT relpersistence::text FROM pg_class WHERE oid = 'pipeline_jobs'::regclass);")
    out.append("\\echo @@SNAP 0")
    out.append("SELECT to_jsonb(p)::text FROM pipeline_jobs p ORDER BY job_id;")
    for g in range(1, GENERATIONS + 1):
        for name, sql in zip(STATEMENT_NAMES, sqls):
            out.append(f"\\echo @@U {g} {name}")
            out.append(sql.rstrip())
        out.append(f"\\echo @@SNAP {g}")
        out.append("SELECT to_jsonb(p)::text FROM pipeline_jobs p ORDER BY job_id;")
    out.append("ROLLBACK;")
    return "\n".join(out) + "\n"


def _parse(stdout):
    updates, snaps, cur, kind = {}, {}, None, None
    for line in stdout.splitlines():
        m = re.match(r"@@(U|SNAP) (\d+)(?: (\w+))?$", line)
        if m:
            kind = m.group(1)
            cur = (int(m.group(2)), m.group(3))
            if kind == "U":
                updates[cur] = {"rows": [], "tag": None}
            else:
                snaps[cur[0]] = {}
            continue
        if cur is None or not line:
            continue
        if kind == "U":
            t = re.fullmatch(r"UPDATE (\d+)", line)
            if t:
                updates[cur]["tag"] = int(t.group(1))
            else:
                updates[cur]["rows"].append(line)
        elif line.startswith("{"):
            d = json.loads(line)
            snaps[cur[0]][d["job_id"]] = d
    return updates, snaps


@pytest.fixture(scope="module", params=SCRIPTS)
def observed(request):
    sqls = _emitted_updates(request.param)
    r = _run_psql(_build_session_sql(sqls))
    assert r.returncode == 0, r.stderr
    assert "TEMPCHECK t" in r.stdout, "pipeline_jobs 가 TEMP 테이블이 아니다 — 중단"
    updates, snaps = _parse(r.stdout)
    # 롤백 확인: 새 세션에서 같은 시험용 job_id 가 운영 테이블에 없어야 한다.
    chk = _run_psql("SELECT count(*) FROM public.pipeline_jobs WHERE job_id IN ('P_err','D_err','G_exp','H_exp');")
    assert chk.stdout.strip() == "0", chk.stdout
    return request.param, updates, snaps


def test_per_generation_returning_sets_and_rowcounts(observed):
    script, updates, _ = observed
    for g, expected in enumerate(EXPECTED, start=1):
        for name, want in zip(STATEMENT_NAMES, expected):
            got = updates[(g, name)]
            assert len(got["rows"]) == len(set(got["rows"])), (script, g, name, "중복 반환")
            assert set(got["rows"]) == want, (script, g, name, got)
            assert got["tag"] == len(want), (script, g, name, "UPDATE 행 수 불일치", got)


def test_deploy_only_failed_parents_are_cancelled_rejected_variants_included(observed):
    script, _, snaps = observed
    final = snaps[GENERATIONS]
    cases = {
        "D_err": "blocked_dependency: parent P_err is error",
        "D_rej": "blocked_dependency: parent P_rej is rejected",
        "D_rejdone": "blocked_dependency: parent P_rejdone is rejected_done",
        "D_nochg": "blocked_dependency: parent P_nochg is cancelled(no_changes)",
        "D_bd": "blocked_dependency: parent P_bd is cancelled (root P_orig)",
        "D_missing": "blocked_dependency: parent NOPE is missing",
        "C_err": "blocked_dependency: parent P_err is error",
    }
    for jid, detail in cases.items():
        row = final[jid]
        assert (row["status"], row["phase"], row["error_detail"]) == ("cancelled", "blocked_dependency", detail), (script, jid, row)
        assert row["completed_at"] is not None, (script, jid)
        assert row["depends_on"] == snaps[0][jid]["depends_on"], (script, jid, "depends_on 보존")
        assert row["instruction"] == snaps[0][jid]["instruction"], (script, jid, "지시서 원문 보존")
        assert row["review_feedback"].startswith(FEEDBACK + "\n[Runner Guard]"), (script, jid, "감사정보 보존")


def test_grandchildren_auto_released_explicit_blocked_with_root(observed):
    script, _, snaps = observed
    assert snaps[1]["G_auto"]["depends_on"] == "D_err" and snaps[1]["G_auto"]["status"] == "queued"  # 1세대엔 그대로
    assert snaps[1]["G_exp"]["status"] == "queued"
    g_auto = snaps[2]["G_auto"]
    assert (g_auto["status"], g_auto["phase"], g_auto["depends_on"]) == ("queued", "queued", None), (script, g_auto)
    g_exp = snaps[2]["G_exp"]
    assert (g_exp["status"], g_exp["phase"]) == ("cancelled", "blocked_dependency"), (script, g_exp)
    assert g_exp["error_detail"] == "blocked_dependency: parent D_err is cancelled (root P_err)", (script, g_exp)
    h = snaps[3]["H_exp"]
    assert h["error_detail"] == "blocked_dependency: parent G_exp is cancelled (root P_err)", (script, h)


def test_unrelated_rows_untouched_and_idempotent(observed):
    script, updates, snaps = observed
    touched = set()
    for (g, name), v in updates.items():
        touched |= set(v["rows"])
    base, final = snaps[0], snaps[GENERATIONS]
    assert set(base) == set(final)
    for jid in base:
        if jid not in touched:
            assert base[jid] == final[jid], (script, jid, "무관한 행이 바뀜")
    for must_stay in ("D_done", "D_run", "D_none", "P_err", "P_cancel"):
        assert must_stay not in touched, (script, must_stay)
    # 일반 cancelled 부모/자동 의존 배포잡: 취소 아님, 의존만 해제
    for jid in ("D_auto", "D_cancel"):
        row = final[jid]
        assert (row["status"], row["phase"], row["depends_on"], row["completed_at"]) == ("queued", "queued", None, None), (script, jid, row)
    # 부모 행은 completed_at 포함 그대로
    assert final["P_err"]["completed_at"] == base["P_err"]["completed_at"]
    # 3세대 이후 스냅샷 불변 + 반환 0
    assert snaps[3] == snaps[4] == snaps[5]


def test_scripts_logic_identical():
    def body(name):
        t = (SCRIPT_ROOT / name).read_text(encoding="utf-8")
        a = t.index("cleanup_blocked_dependencies() {")
        return t[a:t.index("\n}\n", a)]

    assert body(SCRIPTS[0]) == body(SCRIPTS[1])
