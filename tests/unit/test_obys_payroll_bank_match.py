"""합성 거래·파일 명세로 출금 대조, 잠금, 관리자 API와 수집 후 실행을 검증한다."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

os.environ.setdefault("JWT_SECRET_KEY", "test-only-secret-key-that-is-at-least-32-bytes-long")

from app.api import obys_finance as api
from app.services import obys_collection_scheduler as scheduler
from app.services import obys_payroll_bank_match as match

svc = api.svc
TENANT = str(UUID(int=710))
BIZ = "synthetic-shop"
SCOPE = {"tenant_id": TENANT, "business_id": BIZ}
ADMIN = {"tenant_id": TENANT, "current_membership": {"tenant_id": TENANT, "status": "active"},
         "is_admin": True, "email": "admin@example.test"}
FLAG = "OBYS_PAYROLL_BANK_AUTO_PAID"
PATH = "/api/v1/yeoljeong-finance/payroll"
SID = "synthetic-statement-01"
NET = 876543
NAME = "가상직원갑"
TODAY = datetime(2027, 1, 15, tzinfo=UTC)


def statement(**changes):
    return {**SCOPE, "id": SID, "status": "confirmed", "payroll_month": "2026-12",
            "employee_name": NAME, "employee_email": "one@example.test", "net_pay": NET, **changes}


def tx(n=1, amount=NET, **changes):
    return {**SCOPE, "item_id": str(UUID(int=n)), "source_key": f"sample-{n}", "stage": "review_box",
            "data_kind": "bank_transaction", "direction": "OUT", "counterparty": "(신한은행) 가상 직원 갑",
            "amount": amount, "occurred_on": "2027-01-03", **changes}


def decisions(items, rows=None, employees=None):
    return match.match_payroll(TENANT, BIZ, rows or [statement()], items, employees or [])


@pytest.mark.parametrize("delta,decision", [(0, "auto"), (-10, "auto"), (10, "auto"), (11, "review"),
                                            (-11, "review"), (-3107, "review"), (21117, "review")])
def test_exact_won_and_tolerance(delta, decision):
    result, = decisions([tx(amount=Decimal(NET + delta))])
    assert result["decision"] == decision
    assert result["transactions"][0]["amount"] == NET + delta


@pytest.mark.parametrize("change", [
    {"counterparty": "가상상점"}, {"counterparty": ""}, {"business_id": "other"},
    {"tenant_id": str(UUID(int=711))}, {"direction": "IN"}, {"data_kind": "card_approval"},
    {"stage": "superseded"}, {"amount": Decimal("876543.01")}, {"amount": 0},
    {"occurred_on": "2026-11-30"}, {"occurred_on": "2027-02-01"},
])
def test_not_a_candidate(change):
    assert decisions([tx(**change)])[0]["decision"] == "none"


def test_same_employee_paid_by_two_businesses_and_inclusive_window():
    for day in ("2027-01-01", "2027-01-31"):
        items = [tx(occurred_on=day), tx(2, business_id="other", occurred_on=day)]
        rows = [statement(), statement(id="two", business_id="other")]
        assert decisions(items, rows)[0]["decision"] == "auto"
        other, = match.match_payroll(TENANT, "other", rows, items, [])
        assert other["decision"] == "auto" and other["transactions"][0]["item_id"] == items[1]["item_id"]


@pytest.mark.parametrize("changes", [{"status": "draft"}, {"status": "paid"}, {"status": "superseded"},
                                      {"superseded_by": "new"}, {"deleted_at": TODAY}, {"net_pay": 0},
                                      {"net_pay": -1}, {"business_id": "other"}, {"tenant_id": "other"}])
def test_excluded_statements(changes):
    assert not decisions([tx()], [statement(**changes)])


def test_multiple_partial_split_and_combinations_limit(monkeypatch):
    for partial in (NAME[:3], NAME + "(급여)"):
        result, = decisions([tx(counterparty=partial)])
        assert result["decision"] == "review" and "부분" in result["reason"]
    group = [tx(1, 300007), tx(2, NET - 300002), tx(3, 10007)]
    result, = decisions(group)
    assert result["decision"] == "review" and "분할" in result["reason"]
    assert result["split_ids"] == [t["item_id"] for t in group[:2]]
    assert decisions([tx(), tx(2)])[0]["decision"] == "review"
    monkeypatch.setattr(match, "combinations", lambda *_: pytest.fail("7건 이상 조합 탐색"))
    assert decisions([tx(i) for i in range(7)])[0]["decision"] == "review"


def test_namesakes_reverse_uniqueness_and_earlier_month():
    employee = {**SCOPE, "name": NAME, "status": "approved"}
    pair = [dict(employee, id="a"), dict(employee, id="b")]
    result, = decisions([tx()], employees=pair)
    assert result["decision"] == "review" and "동명이인" in result["reason"]
    assert decisions([tx()], employees=[employee, dict(employee, business_id="other")])[0]["decision"] == "auto"
    previous = statement(id="previous", payroll_month="2026-11")
    items = [tx(occurred_on="2026-12-15")]
    old, = decisions(items, [previous])
    assert old["decision"] == "review" and "시작월" in old["reason"]
    both = decisions(items, [previous, statement()])
    assert all(m["decision"] == "review" and "명세" in m["reason"] for m in both)


PAID_NOV = {"id": "nov", "payroll_month": "2026-11", "status": "paid"}


@pytest.mark.parametrize("day", ["2026-12-01", "2026-12-05", "2026-12-31"])
@pytest.mark.parametrize("previous", [
    None, {"status": "draft"}, {"status": "confirmed"}, {"status": "paid"},
    {"status": "paid", "payout": {"date": "2026-12-05", "amount": NET}},
])
def test_withdrawal_inside_payroll_month_is_never_automatic(day, previous):
    rows = [statement()] + ([statement(**{**PAID_NOV, **previous})] if previous else [])
    result = next(m for m in decisions([tx(occurred_on=day)], rows) if m["statement_id"] == SID)
    assert result["decision"] == "review" and "급여월 안 출금" in result["reason"]
    assert len(result["transactions"]) == 1


@pytest.mark.parametrize("amount", [NET, NET - 3107])
def test_next_month_withdrawal_is_automatic_after_manual_previous_payment(amount):
    previous = statement(**PAID_NOV, payout={"date": "2026-12-05", "amount": amount})
    items = [tx(1, amount, occurred_on="2026-12-05"), tx(2, occurred_on="2027-01-05")]
    result, = decisions(items, [statement(), previous])
    assert result["decision"] == "auto"
    assert [t["item_id"] for t in result["transactions"]] == [items[1]["item_id"]]


def test_unexplained_same_amount_inside_month_blocks_automatic():
    items = [tx(1, occurred_on="2026-12-04"), tx(2, occurred_on="2027-01-04")]
    # 당월 지급 직원: 전월 지급일이 11월이면 12월 출금은 12월분일 수 있다.
    previous = statement(**PAID_NOV, payout={"date": "2026-11-04", "amount": NET})
    for rows in ([statement()], [statement(), previous]):
        result, = decisions(items, rows)
        assert result["decision"] == "review" and len(result["transactions"]) == 2


def test_different_amount_inside_month_does_not_block_automatic():
    items = [tx(1, 100003, occurred_on="2026-12-20"), tx(2, occurred_on="2027-01-05")]
    result, = decisions(items)
    assert result["decision"] == "auto" and [t["item_id"] for t in result["transactions"]] == [items[1]["item_id"]]
    # 선지급과 잔액의 합이 실수령이면 두 거래를 함께 확인하게 한다.
    items[1]["amount"] = NET - 100003
    result, = decisions(items)
    assert result["decision"] == "review" and result["split_ids"] == [t["item_id"] for t in items]


def test_older_unpaid_confirmed_statement_blocks_automatic():
    older = statement(id="old", payroll_month="2026-10")
    result = next(m for m in decisions([tx()], [statement(), older]) if m["statement_id"] == SID)
    assert result["decision"] == "review" and "이전 달 미지급" in result["reason"]
    assert decisions([tx()], [statement(), dict(older, status="draft")])[0]["decision"] == "auto"


def test_return_even_after_window_and_same_day_order():
    out = tx(transaction_at="2027-01-03T11:22:33")
    returned = tx(2, direction="IN", counterparty=NAME)
    for change in ({}, {"transaction_at": "2027-01-03"}, {"occurred_on": "2027-02-15"}, {"transaction_at": "2027-01-03T13:00:00"}):
        result, = decisions([out, {**returned, **change}])
        assert result["decision"] == "review" and "반환" in result["reason"]
    for change in ({"transaction_at": "2027-01-03T09:00:00"}, {"amount": NET - 1},
                   {"stage": "superseded"}, {"business_id": "other"}, {"occurred_on": "2027-01-02"}):
        assert decisions([out, {**returned, **change}])[0]["decision"] == "auto"


def test_revision_chain_and_source_key_are_one_payment():
    old = tx(1, stage="superseded")
    middle = tx(2, stage="superseded", supersedes_item_id=old["item_id"])
    latest = tx(3, source_key=middle["source_key"])
    items = [latest, middle, old]
    assert decisions(items)[0]["decision"] == "auto"
    paid = statement(id="paid", status="paid", payout={"bank_item_ids": [old["item_id"]]})
    assert decisions(items, [statement(), paid])[0]["decision"] == "none"
    assert decisions(items, [statement(), dict(paid, deleted_at=TODAY)])[0]["decision"] == "none"


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setenv("OBYS_LEGACY_TENANT_IDS", TENANT)
    monkeypatch.setenv("OBYS_CLOBE_COLLECTION_TENANT_IDS", TENANT)
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.setattr(svc, "_db_available", lambda: False)
    monkeypatch.setattr(svc, "DATA_DIR", tmp_path)
    monkeypatch.setattr(svc, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(svc, "_now_dt", lambda: TODAY)
    svc._write_file_rows("payroll_statements", [statement()])
    items = [tx(amount=NET - 10)]
    state = {"status": "partial", "last_success_at": TODAY - timedelta(hours=25), "updated_at": TODAY}

    def inputs(tenant, business, month):
        assert (tenant, business) == (TENANT, BIZ)
        return svc._read_file_rows("payroll_statements"), items, [], state

    monkeypatch.setattr(svc, "_db_payroll_bank_inputs", inputs)
    monkeypatch.setattr(svc, "_run_db", lambda value: value)
    return items


def run():
    return svc.run_payroll_bank_match(TENANT, BIZ, dry_run=False)["counts"]


def stored():
    return svc._read_file_rows("payroll_statements")[0]


def test_disabled_partial_stale_and_real_amount_audit_idempotency(world, monkeypatch):
    for flag in ("", "true", "0"):
        monkeypatch.setenv(FLAG, flag)
        assert run()["paid"] == 0 and stored() == statement()
    assert not svc._read_file_rows("employment_audit_logs")
    monkeypatch.setenv(FLAG, "1")
    assert run()["paid"] == 1 and run()["paid"] == 0
    row = stored()
    assert row["status"] == "paid" and row["net_pay"] == NET and row["paid_by"] == match.SYSTEM_ACTOR
    payout = row["payout"]
    assert payout["recorded_by"] == match.SYSTEM_ACTOR and payout["source"] == "bank"
    assert payout["amount"] == NET - 10 and payout["date"] == "2027-01-03"
    assert payout["bank_item_ids"] == [world[0]["item_id"]] and payout["match_rule"] == "auto"
    audit, = svc._read_file_rows("employment_audit_logs")
    assert audit["details"]["payout"] == payout and audit["actor"] == match.SYSTEM_ACTOR
    assert NAME not in json.dumps(audit, ensure_ascii=False)
    corrected = svc.record_payroll_payout(SID, ADMIN, NET - 9)
    assert corrected["payout"]["bank_item_ids"] == payout["bank_item_ids"]


def test_concurrent_runs_and_changed_eligibility(world, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    barrier = Barrier(2)
    lock = svc._payroll_locked

    def synchronized(email, action, *keys):
        assert keys == (f"obys-payroll-bank:{TENANT}:{BIZ}",)
        barrier.wait(timeout=10)
        return lock(email, action, *keys)

    monkeypatch.setattr(svc, "_payroll_locked", synchronized)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert sum(r["paid"] for r in results) == 1 and sum(r["conflicts"] for r in results) == 1
    assert len(svc._read_file_rows("employment_audit_logs")) == 1


def test_two_different_employees_cannot_consume_same_review(world):
    svc._write_file_rows("payroll_statements", [statement(), statement(id="second", employee_email="two@example.test")])
    world[0]["amount"] = NET + 99

    def pay(sid):
        try:
            return svc.pay_payroll_from_bank(sid, ADMIN, [world[0]["item_id"]])["status"]
        except HTTPException as exc:
            return exc.status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(pay, [SID, "second"])) == {"paid", 409}


def client(user):
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.dependency_overrides[api.get_current_user] = lambda: user
    return TestClient(app)


def test_api_scope_and_no_store_and_system_actor_rejected(world):
    query = PATH + "/bank-matches?business_id=" + BIZ + "&payroll_month=2026-12"
    pay = f"{PATH}/{SID}/pay-from-bank"
    body = {"bank_item_ids": [world[0]["item_id"]]}
    member = client(dict(ADMIN, is_admin=False))
    assert member.get(query).status_code == member.post(pay, json=body).status_code == 403
    assert client(dict(ADMIN, tenant_id="wrong")).get(query).status_code == 403
    admin = client(ADMIN)
    response = admin.get(query)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    report = response.json()
    assert report["collection"]["stale"] and report["collection"]["status"] == "partial"
    assert report["matches"][0]["decision"] == "auto"
    assert "_versions" not in response.text and NAME not in response.text
    assert admin.post(pay, json=body).status_code == 409
    world[0]["amount"] += 100
    for key in ("amount", "paid_amount", "paid_by", "recorded_by", "match_rule"):
        assert admin.post(pay, json={**body, key: match.SYSTEM_ACTOR}).status_code == 422
    assert admin.post(f"{PATH}/{SID}/pay", json={"paid_by": match.SYSTEM_ACTOR}).status_code == 400
    assert client(dict(ADMIN, email=match.SYSTEM_ACTOR)).post(pay, json=body).status_code == 403
    assert stored() == statement()


def test_manual_split_uses_only_selected_server_values_and_existing_difference_flow(world):
    world[:] = [tx(1, 555555), tx(2, NET - 555558, occurred_on="2027-01-09"), tx(3, 8901)]
    admin = client(ADMIN)
    path = f"{PATH}/{SID}/pay-from-bank"
    ids = [t["item_id"] for t in world[:2]]
    assert admin.post(path, json={"bank_item_ids": ids * 2}).status_code == 400
    response = admin.post(path, json={"bank_item_ids": ids})
    assert response.status_code == 200
    row = response.json()["statement"]
    assert row["paid_by"] == ADMIN["email"] and row["pending_amount"] == -3
    assert row["payout"]["amount"] == NET - 3 and row["payout"]["date"] == "2027-01-09"
    assert row["payout"]["match_rule"] == "review" and row["payout"]["bank_item_ids"] == ids
    assert admin.post(path, json={"bank_item_ids": ids}).status_code == 409


@pytest.mark.parametrize("change", [{"business_id": "other"}, {"tenant_id": "other"}, {"stage": "superseded"},
                                     {"direction": "IN"}, {"counterparty": "불일치"}, {"occurred_on": "2027-02-02"}])
def test_lock_rechecks_selected_transaction(world, monkeypatch, change):
    world[:] = [tx(1, NET + 77), tx(2, NET + 88)]
    lock = svc._payroll_locked

    def changed(email, operation, *keys):
        world[0].update(change)
        return lock(email, operation, *keys)

    monkeypatch.setattr(svc, "_payroll_locked", changed)
    with pytest.raises(HTTPException) as err:
        svc.pay_payroll_from_bank(SID, ADMIN, [world[0]["item_id"]])
    assert err.value.status_code == 409 and stored() == statement()


def test_scheduler_dry_run_redacts_and_isolates_failures(world, monkeypatch, capsys):
    links = [{"tenant_id": TENANT, "business_id": biz, "clobe_company_id": biz} for biz in ("broken", BIZ)]

    async def load():
        return links, {}

    async def skip(*args):
        return []

    async def collect(cid, *args):
        return {"company_id": cid, "status": "partial"}

    monkeypatch.setattr(scheduler, "_apply_runtime", lambda: None)
    monkeypatch.setattr(scheduler, "load_state", load)
    monkeypatch.setattr(scheduler, "recheck_permissions", skip)
    monkeypatch.setattr(scheduler, "_run_company", collect)
    monkeypatch.setenv(FLAG, "1")
    assert scheduler.main(["--once", "--dry-run", "--company", BIZ]) == 0
    output = capsys.readouterr().out
    assert all(secret not in output for secret in (NAME, str(NET - 10), SID, world[0]["item_id"], BIZ))
    report, = json.loads(output)["results"]
    assert report["matches"] == [{"statement_id": SID[:8], "decision": "auto", "reason": "이름 일치 · 금액 허용 범위 이내"}]
    assert report["counts"]["paid"] == 0 and stored() == statement()
    assert scheduler.main(["--once"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["tally"] == {"partial": 2}
    matching = summary["payroll_bank_match"]
    assert summary["ok"] and not matching["ok"] and matching["failures"] == 1
    report, = matching["results"]
    assert report["collection"]["stale"] and report["collection"]["status"] == "partial"
    assert report["counts"]["paid"] == 1
    assert stored()["status"] == "paid"


def test_month_filter_preserves_competing_statements_and_hidden_versions(world):
    world[0]["occurred_on"] = "2026-12-28"
    svc._write_file_rows("payroll_statements", [statement(), statement(id="earlier", payroll_month="2026-11")])
    result, = svc.payroll_bank_matches(ADMIN, BIZ, "2026-12")["matches"]
    assert result["statement_id"] == SID and result["decision"] == "review"
    old = tx(2, stage="superseded")
    world[0]["supersedes_item_id"] = old["item_id"]
    world.append(old)
    svc._write_file_rows("payroll_statements", [
        statement(), statement(id="old", status="paid", superseded_by="replacement",
                               payout={"bank_item_ids": [old["item_id"]]}),
    ])
    with pytest.raises(HTTPException) as err:
        svc.pay_payroll_from_bank(SID, ADMIN, [world[0]["item_id"]])
    assert err.value.status_code == 409


def test_wrong_business_rejected_before_reading_bank(world, monkeypatch):
    monkeypatch.setattr(svc, "_db_available", lambda: True)
    monkeypatch.setattr(svc, "_db_business_tenant_matches", lambda business, tenant: business == BIZ)
    with pytest.raises(HTTPException) as err:
        svc.payroll_bank_matches(dict(ADMIN, user_role="admin"), "outside", "2026-12")
    assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_scoped_bank_queries_keep_historical_payout_ids(monkeypatch):
    from contextlib import asynccontextmanager

    import asyncpg

    monkeypatch.setattr(svc, "_now_dt", lambda: TODAY)
    old = tx(2, stage="superseded")
    query_scope = (UUID(TENANT), BIZ)

    class Conn:
        @asynccontextmanager
        async def transaction(self, **kwargs):
            assert kwargs["readonly"]
            yield

        async def fetch(self, sql, *args):
            assert "tenant_id=$1" in sql and "business_id=$2" in sql and args[:2] == query_scope
            if "obys_clobe_collection_state" in sql:
                assert args == query_scope and "LEFT JOIN" in sql
                return [{"status": "succeeded", "last_success_at": TODAY, "updated_at": TODAY},
                        {"status": "partial", "last_success_at": TODAY - timedelta(days=2), "updated_at": TODAY}]
            if "yeoljeong_payroll_statements" in sql:
                assert "status IN ('confirmed','paid')" in sql
                paid = json.dumps({"bank_item_ids": [old["item_id"]]})
                return [statement(deleted_at=None, superseded_by=None, payout=None),
                        statement(id="prior", status="paid", payout=paid, payroll_month="2026-10")]
            if "yeoljeong_employee_join_requests" in sql:
                assert "status='approved'" in sql
                return []
            assert "obys_clobe_item" in sql and "data_kind='bank_transaction'" in sql
            assert "stage <> 'superseded'" in sql
            assert [day.isoformat() for day in args[2:]] == ["2026-12-01", "2027-02-01"]
            return [old, tx(supersedes_item_id=old["item_id"])]

        async def close(self):
            pass

    async def connect(*args, **kwargs):
        return Conn()

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(svc, "_db_url", lambda: "fixture")
    rows, items, employees, state = await svc._db_payroll_bank_inputs(TENANT, BIZ, "2026-12")
    assert state["status"] == "partial"
    assert state["stale"] and state["last_success_at"] == TODAY
    assert decisions(items, rows, employees)[0]["decision"] == "none"


@pytest.mark.parametrize("payout", [None, {"amount": NET, "date": "2026-12-05", "source": "manual"}])
def test_previous_manual_payment_cannot_pay_current_month(world, monkeypatch, payout):
    monkeypatch.setenv(FLAG, "1")
    previous = statement(id="nov", payroll_month="2026-11", status="paid", payout=payout)
    svc._write_file_rows("payroll_statements", [statement(), previous])
    world[:] = [tx(occurred_on="2026-12-05")]
    result, = svc.payroll_bank_matches(ADMIN, BIZ, "2026-12")["matches"]
    assert result["decision"] == "review" and "지급완료 명세" in result["reason"]
    assert run()["paid"] == 0
    world.append(tx(2))
    if payout:
        # 지급일이 맞는 출금은 전월분이다. 다음 달 출금만 쓰고 전월 거래는 절대 쓰지 않는다.
        assert run()["paid"] == 1 and stored()["payout"]["bank_item_ids"] == [world[1]["item_id"]]
        return
    assert run()["review"] == 1 and stored()["status"] == "confirmed"
    # 전월 거래의 근거가 명확해지면 다음 달의 유일한 출금만 자동 처리한다.
    previous["payout"] = {"bank_item_ids": [world[0]["item_id"]]}
    svc._write_file_rows("payroll_statements", [statement(), previous])
    assert run()["paid"] == 1 and stored()["payout"]["bank_item_ids"] == [world[1]["item_id"]]


def test_unlinked_payment_outside_window_does_not_block_next_month():
    prior = statement(id="nov", payroll_month="2026-11", status="paid")
    result, = decisions([tx()], [prior, statement()])
    assert result["decision"] == "auto"


@pytest.mark.asyncio
async def test_scheduler_checks_system_role_once_per_business(world, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    link = {**SCOPE, "clobe_company_id": "first"}
    result = await scheduler._match_payroll([link, dict(link, clobe_company_id="second")], dry_run=False)
    report, = result["results"]
    assert result["ok"] and report["counts"]["paid"] == 1
    assert stored()["paid_by"] == match.SYSTEM_ACTOR


def test_bank_business_lock_held_in_postgres_transaction(monkeypatch):
    from contextlib import asynccontextmanager

    import asyncpg

    events = []
    key = f"obys-payroll-bank:{TENANT}:{BIZ}"

    class Conn:
        @asynccontextmanager
        async def transaction(self):
            events.append("begin")
            yield
            events.append("commit")

        async def execute(self, sql, *args):
            if args:
                assert "pg_advisory_xact_lock(hashtext($1))" in sql
                events.append(args[0])

        async def close(self):
            events.append("close")

    async def connect(*args, **kwargs):
        return Conn()

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(svc, "_db_available", lambda: True)
    monkeypatch.setattr(svc, "_db_url", lambda: "fixture")
    svc._payroll_locked("one@example.test", lambda: events.append("write"), key)
    assert events == ["begin", "obys-employee-write:one@example.test", key, "write", "commit", "close"]
