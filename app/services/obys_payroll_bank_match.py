"""확정 급여와 수집된 출금의 양방향 대조. 저장소·시계·환경에 의존하지 않는다."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from itertools import combinations
from typing import Any

AUTO_START_MONTH = "2026-12"
SYSTEM_ACTOR = "system:payroll-bank-match"
TOLERANCE = 10
Row = dict[str, Any]

# 은행명만 제거한다. 괄호 안의 임의 문구, 급여 등의 적요를 버리면 부분 일치가 완전 일치로 바뀐다.
_BANK = re.compile(
    r"^(?:(?:KB국민|국민|신한|우리|하나|IBK기업|기업|NH농협|농협|수협|부산|경남|대구|광주|전북|제주|"
    r"카카오|토스|케이)은행|카카오뱅크|토스뱅크|케이뱅크|새마을금고|우체국|"
    r"(?:국민|신한|우리|하나|기업|농협|수협|신협|KB|NH|IBK)(?=[\s):：\]-]))[\s):：\]-]*",
    re.IGNORECASE,
)


def _name(value: Any, *, bank: bool = False) -> str:
    text = str(value or "").strip()
    if bank:
        text = _BANK.sub("", text.lstrip("([（").replace("）", ")"), count=1)
    return re.sub(r"[\s()（）\[\]]", "", text)


def _won(value: Any) -> int:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return 0
    return int(amount) if amount.is_finite() and 0 < amount < 10**18 and amount == amount.to_integral_value() else 0


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _time(item: Row) -> time | None:
    raw = str(item.get("transaction_at") or "")
    if len(raw) <= 10:
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo:
        stamp = stamp.astimezone(timezone(timedelta(hours=9)))
    return stamp.time() if stamp.date() == _day(item.get("occurred_on")) else None


def _returned(out: Row, incoming: list[Row]) -> bool:
    for entry in incoming:
        if entry["day"] != out["day"]:
            if entry["day"] > out["day"]:
                return True
        # 같은 날 시각을 판별할 수 없으면 반환 가능성을 배제하지 않는다.
        elif not entry["time"] or not out["time"] or entry["time"] >= out["time"]:
            return True
    return False


def _versions(items: list[Row]) -> dict[str, str]:
    """이전 id와 원천 키를 모두 따라간다. 정정으로 날짜나 원천 키가 바뀌어도 사용 이력을 유지한다."""
    parents: dict[str, str] = {}

    def root(key):
        parents.setdefault(key, key)
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    for item in items:
        current = root(str(item["item_id"]))
        if item.get("supersedes_item_id"):
            parents[root(str(item["supersedes_item_id"]))] = current
        if item.get("source_key"):
            parents[root("source:" + str(item["source_key"]))] = current
    return {key: root(key) for key in parents}


def _split(candidates: list[Row], net: int) -> list[str]:
    if len(candidates) <= 6:
        for size in range(2, len(candidates) + 1):
            for group in combinations(candidates, size):
                if len({t["version"] for t in group}) != size:
                    continue
                if abs(sum(t["amount"] for t in group) - net) <= TOLERANCE:
                    return [t["item_id"] for t in group]
    return []


def match_payroll(tenant_id: str, business_id: str, statements: list[Row], items: list[Row],
                  employees: list[Row]) -> list[Row]:
    """사업자 전체 명세로 먼저 경쟁을 판정한다. 화면의 월 필터는 호출자가 나중에 적용한다."""
    def scoped(row):
        return (bool(tenant_id and business_id) and str(row.get("tenant_id")) == tenant_id
                and row.get("business_id") == business_id)

    rows = [r for r in statements if scoped(r)]
    bank = [t for t in items if scoped(t) and t.get("data_kind") == "bank_transaction" and t.get("item_id")]
    versions = _versions(bank)
    used = {versions.get(str(key), str(key)) for r in rows if isinstance(r.get("payout"), dict)
            for key in r["payout"].get("bank_item_ids") or []}
    approved = Counter(_name(e.get("name") or e.get("employee_name")) for e in employees
                       if scoped(e) and e.get("status") == "approved" and not e.get("deleted_at"))
    incoming, outgoing = defaultdict(list), defaultdict(list)
    active = Counter()
    for item in bank:
        if not item.get("stage") or item["stage"] == "superseded":
            continue
        key = str(item["item_id"])
        version = versions[key]
        active[version] += 1
        day, amount = _day(item.get("occurred_on")), _won(item.get("amount"))
        name = _name(item.get("counterparty"), bank=True)
        if not day or not amount or not name:
            continue
        tx = {"item_id": key, "version": version, "day": day, "time": _time(item), "amount": amount, "name": name}
        if item.get("direction") == "IN":
            incoming[name, amount].append(tx)
        elif item.get("direction") == "OUT" and version not in used:
            outgoing[day.year * 12 + day.month].append(tx)
    for group in outgoing.values():
        group.sort(key=lambda t: (t["day"], t["item_id"]))

    pending, contenders = [], Counter()
    unlinked_paid, settled = set(), set()
    unpaid: dict[str, str] = {}
    for row in rows:
        net, month = _won(row.get("net_pay")), str(row.get("payroll_month") or "")
        if (row.get("status") not in {"confirmed", "paid"} or row.get("superseded_by") or row.get("deleted_at")
                or not net or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month)):
            continue
        first = int(month[:4]) * 12 + int(month[5:])
        name = _name(row.get("employee_name"))
        candidates = [t for m in (first, first + 1) for t in outgoing.get(m, ())
                      if name and (name in t["name"] or t["name"] in name)]
        if row["status"] == "paid":
            # 거래 ID 없는 수동 지급은 사용 거래를 확정할 수 없다. 겹치는 출금은 검토만 허용한다.
            payout = row.get("payout") or {}
            if not payout.get("bank_item_ids"):
                paid = _won(payout.get("amount")) or net
                unlinked_paid.update(t["version"] for t in candidates
                                     if min(abs(t["amount"] - net), abs(t["amount"] - paid)) <= TOLERANCE
                                     or t["day"] == _day(payout.get("date")))
                # 이름과 지급일이 같으면 그 명세의 지급분이다. 금액만 같은 거래는 여기 넣지 않는다.
                settled.update(t["version"] for t in candidates
                               if t["name"] == name and t["day"] == _day(payout.get("date")))
            continue
        unpaid[name] = min(month, unpaid.get(name, month))
        contenders.update(t["version"] for t in candidates if abs(t["amount"] - net) <= TOLERANCE)
        due = [t for t in candidates if t["day"].year * 12 + t["day"].month == first + 1]
        pending.append((row, name, net, month, due, candidates))

    results = []
    for row, name, net, month, due, candidates in pending:
        reasons = []
        shown = candidates
        if due:
            # 급여는 다음 달에 나간다. 급여월 안의 출금은 금액이 맞고 다른 달 지급분이 아닐 때만 경쟁 후보다.
            shown = [t for t in candidates if t in due or t["version"] not in settled]
            candidates = [t for t in shown if t in due or abs(t["amount"] - net) <= TOLERANCE]
        split = _split(shown, net)
        if candidates:
            if not due:
                reasons.append("급여월 안 출금(전월분·선지급 확인)")
            if unpaid.get(name, month) < month:
                reasons.append("이전 달 미지급 명세 있음")
            if month < AUTO_START_MONTH:
                reasons.append("자동 처리 시작월 이전")
            if row.get("payout"):
                reasons.append("기존 지급 기록 있음")
            if approved[name] > 1:
                reasons.append("동명이인")
            if any(t["name"] != name for t in candidates):
                reasons.append("이름 부분 일치")
            if split:
                reasons.append("분할 이체 추정")
            if len(candidates) > 1:
                reasons.append("출금 후보 여러 건")
            if not split and all(abs(t["amount"] - net) > TOLERANCE for t in candidates):
                reasons.append("실수령액과 차이")
            if any(t["version"] in unlinked_paid for t in candidates):
                reasons.append("거래 미연결 지급완료 명세와 중복")
            if any(contenders[t["version"]] > 1 for t in candidates):
                reasons.append("다른 확정 명세와 중복")
            if any(active[t["version"]] > 1 for t in candidates):
                reasons.append("정정 거래 중복")
            if any(_returned(t, incoming.get((t["name"], t["amount"]), [])) for t in candidates):
                reasons.append("반환 의심")
        decision = "none" if not candidates else "review" if reasons else "auto"
        if decision == "review":
            candidates = shown
        results.append({
            "statement_id": str(row["id"]), "payroll_month": month, "decision": decision,
            "reason": " · ".join(reasons) or ("이름 일치 · 금액 허용 범위 이내" if candidates else "일치 출금 없음"),
            "transactions": [{"item_id": t["item_id"], "date": t["day"].isoformat(), "amount": t["amount"]}
                             for t in candidates],
            "split_ids": split,
            "_versions": {t["item_id"]: t["version"] for t in candidates},
        })
    return results
