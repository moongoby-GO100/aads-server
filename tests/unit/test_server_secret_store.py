"""서버 비밀값 저장소 API · 서비스 · 승인/자동승인 읽는 쪽 단위 테스트."""
from __future__ import annotations

import asyncio
import copy
import json
import secrets
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import structlog
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import admin_server_secrets as api_mod
from app.core import credential_vault
from app.services import goal_auto_approval as gaa
from app.services import goal_workflow_approval as gwa
from app.services import server_secret_store as store
from tests.unit import test_changeset_route_decision as route_test

SECRET_NAME = store.GOAL_POLICY_DECISION_SIGNING_SECRET
REPO_ROOT = Path(__file__).resolve().parents[2]


class FakeSecretDB:
    """server_runtime_secrets / server_runtime_secret_audit_logs 전용 인메모리 FakeConn + FakePool."""

    def __init__(self) -> None:
        self.secrets: dict[str, dict[str, Any]] = {}
        self.audits: list[dict[str, Any]] = []
        self.table_missing: bool = False
        self.outer_tx_broken: bool = False
        self.savepoints_entered: int = 0
        self.savepoints_rolled_back: int = 0
        self.fail_commit: bool = False
        self.tx_depth: int = 0

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        self.savepoints_entered += 1
        secrets_before = copy.deepcopy(self.secrets)
        audits_before = copy.deepcopy(self.audits)
        self.tx_depth += 1
        try:
            yield
            if self.fail_commit and self.tx_depth == 1:
                raise RuntimeError("commit failed")
        except BaseException:
            self.secrets = secrets_before
            self.audits = audits_before
            self.savepoints_rolled_back += 1
            raise
        finally:
            self.tx_depth -= 1

    async def fetchval(self, sql: str, *args: Any):
        # 기존 동시성 시험에서는 DB 잠금과 독립적으로 메모리 제한도 검증한다.
        if "pg_try_advisory_lock" in sql or "pg_advisory_unlock" in sql:
            return True
        if "count(*) FROM server_runtime_secret_audit_logs" in sql and not self.table_missing:
            assert "reason = 'invalid_password'" in sql and "created_at >" in sql
            return sum(a["actor_user_id"] == args[0] and a["reason"] == "invalid_password"
                       for a in self.audits)
        raise AssertionError(f"unexpected fetchval: {sql}")

    async def fetch(self, sql: str, *args: Any):
        if self.table_missing:
            raise RuntimeError('relation "server_runtime_secrets" does not exist')
        if "FROM server_runtime_secrets" in sql:
            names = set(args[0]) if args else set()
            return [
                {"name": name, "created_at": row["created_at"]}
                for name, row in self.secrets.items()
                if name in names
            ]
        raise AssertionError(f"unexpected fetch: {sql}")

    async def fetchrow(self, sql: str, *args: Any):
        if self.table_missing:
            raise RuntimeError('relation "server_runtime_secrets" does not exist')
        if "INSERT INTO server_runtime_secrets" in sql:
            assert "ON CONFLICT (name) DO NOTHING" in sql
            name, encrypted_value, created_by = args[0], args[1], args[2]
            if name in self.secrets:
                return None  # ON CONFLICT (name) DO NOTHING
            now = datetime.now(timezone.utc)
            self.secrets[name] = {
                "name": name,
                "encrypted_value": encrypted_value,
                "created_by": created_by,
                "created_at": now,
            }
            return {"name": name, "created_at": now}
        if "SELECT created_at FROM server_runtime_secrets WHERE name = $1" in sql:
            row = self.secrets.get(args[0])
            return {"created_at": row["created_at"]} if row else None
        if "SELECT encrypted_value FROM server_runtime_secrets" in sql:
            row = self.secrets.get(args[0])
            if not row:
                return None
            return {"encrypted_value": row["encrypted_value"]}
        raise AssertionError(f"unexpected fetchrow: {sql}")

    async def execute(self, sql: str, *args: Any):
        if "INSERT INTO server_runtime_secret_audit_logs" in sql:
            if self.table_missing:
                raise RuntimeError('relation "server_runtime_secret_audit_logs" does not exist')
            self.audits.append(
                {
                    "secret_name": args[0],
                    "action": args[1],
                    "outcome": args[2],
                    "actor_user_id": args[3],
                    "actor_email": args[4],
                    "actor_auth_type": args[5],
                    "reason": args[6],
                    "client_ip": args[7],
                }
            )
            return "INSERT 0 1"
        raise AssertionError(f"unexpected execute: {sql}")


@pytest.fixture(autouse=True)
def isolated_vault_and_env(monkeypatch):
    # 매 테스트마다 독립된 Fernet 키 사용, 환경변수 및 시도 제한 초기화
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("VAULT_ENCRYPTION_KEY", key)
    monkeypatch.delenv("VAULT_ENCRYPTION_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv(SECRET_NAME, raising=False)
    monkeypatch.setattr(credential_vault, "_VAULT_KEY", None)
    monkeypatch.setattr(credential_vault, "_VAULT_PREVIOUS_KEYS", ())
    monkeypatch.setattr(credential_vault, "_STANDALONE_KEY_SOURCE", None)
    api_mod.reset_reauth_rate_limit()
    yield
    api_mod.reset_reauth_rate_limit()


def _build_client(monkeypatch, db: FakeSecretDB, current_user: dict[str, Any]) -> TestClient:
    app = FastAPI()
    app.include_router(api_mod.router, prefix="/api/v1")
    app.dependency_overrides[api_mod.get_current_user] = lambda: current_user
    monkeypatch.setattr(api_mod, "get_pool", lambda: db)
    return TestClient(app)


def _human_admin(email: str = "ceo@aads.dev", user_id: str = "admin-1") -> dict[str, Any]:
    return {
        "auth_type": "human_session",
        "user_id": user_id,
        "email": email,
        "is_admin": True,
        "is_internal_admin": True,
    }


def _service_monitor_user() -> dict[str, Any]:
    # app/auth.py get_current_user 가 AADS_MONITOR_KEY 로 돌려주는 모양 (auth_type 없음)
    return {
        "user_id": "system:service-api",
        "email": "system@aads.internal",
        "is_admin": True,
        "is_internal_admin": True,
    }


def _pipeline_internal_user() -> dict[str, Any]:
    # app/auth.py get_current_user 가 internal-pipeline-call 로 돌려주는 모양 (auth_type 없음)
    return {
        "user_id": "system:pipeline-runner",
        "email": "system@aads.internal",
        "is_admin": True,
        "is_internal_admin": True,
    }


def _regular_member() -> dict[str, Any]:
    return {
        "auth_type": "human_session",
        "user_id": "member-1",
        "email": "member@example.com",
        "is_admin": False,
        "is_internal_admin": False,
    }


# ── 1. 권한 · 비밀번호 재인증 · 시도 제한 ─────────────────────────────────

@pytest.mark.parametrize(
    "user_factory",
    [_service_monitor_user, _pipeline_internal_user, _regular_member],
    ids=["monitor_key", "pipeline_internal", "regular_member"],
)
def test_non_human_admin_or_member_rejected_403(monkeypatch, user_factory):
    db = FakeSecretDB()
    client = _build_client(monkeypatch, db, user_factory())

    r_get = client.get("/api/v1/admin/server-secrets")
    assert r_get.status_code == 403

    r_post = client.post(
        f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate",
        json={"password": "any-password-should-not-leak"},
    )
    assert r_post.status_code == 403
    assert "any-password-should-not-leak" not in r_post.text
    assert len(db.audits) == 1
    assert db.audits[0]["outcome"] == "rejected"
    assert db.audits[0]["reason"] == "human_admin_session_required"
    assert "any-password-should-not-leak" not in json.dumps(db.audits)


@pytest.mark.parametrize(
    "payload",
    [{}, {"password": ""}, {"password": "   "}, {"password": 123456}, {"password": ["secret-list-pw"]}],
    ids=["missing", "empty", "spaces", "int", "list"],
)
def test_missing_or_invalid_password_returns_422_without_echo(monkeypatch, payload):
    db = FakeSecretDB()
    client = _build_client(monkeypatch, db, _human_admin())

    resp = client.post(f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate", json=payload)
    assert resp.status_code == 422
    assert "secret-list-pw" not in resp.text
    assert "123456" not in resp.text
    assert resp.json()["detail"]["code"] == "password_required"
    assert db.audits[-1]["outcome"] == "rejected"
    assert db.audits[-1]["reason"] == "password_required"


def test_wrong_password_returns_403_and_rate_limits(monkeypatch):
    db = FakeSecretDB()
    monkeypatch.setenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("SERVER_SECRET_REAUTH_WINDOW_SECONDS", "300")
    monkeypatch.setattr(api_mod, "check_admin_credentials", lambda email, pw: False)

    async def _fail_saas(email: str, pw: str):
        return None

    monkeypatch.setattr(api_mod, "authenticate_saas_user", _fail_saas)
    client = _build_client(monkeypatch, db, _human_admin())

    wrong_pw = "wrong-super-secret-password-999"
    for _ in range(3):
        resp = client.post(
            f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate",
            json={"password": wrong_pw},
        )
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "invalid_password"
        assert wrong_pw not in resp.text

    # 4번째 시도는 429 + Retry-After
    resp_429 = client.post(
        f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate",
        json={"password": wrong_pw},
    )
    assert resp_429.status_code == 429
    assert resp_429.json()["detail"]["code"] == "too_many_attempts"
    assert int(resp_429.headers["Retry-After"]) >= 1
    assert wrong_pw not in resp_429.text
    assert wrong_pw not in json.dumps(db.audits)
    assert db.audits[-1]["reason"] == "too_many_attempts"


def test_parallel_wrong_passwords_cannot_exceed_rate_limit(monkeypatch):
    # 검증을 기다리는 동안 들어온 동시 요청도 시도 횟수에 포함된다.
    db = FakeSecretDB()
    monkeypatch.setenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", "3")
    monkeypatch.setattr(api_mod, "get_pool", lambda: db)
    monkeypatch.setattr(api_mod, "check_admin_credentials", lambda email, pw: False)
    verified = []

    async def _slow_fail(email: str, pw: str):
        verified.append(email)
        await asyncio.sleep(0.02)
        return None

    monkeypatch.setattr(api_mod, "authenticate_saas_user", _slow_fail)
    request = SimpleNamespace(headers={}, client=None)

    async def _call():
        body = api_mod.ServerSecretGenerateIn(password="wrong")
        try:
            await api_mod.api_generate_server_secret(SECRET_NAME, body, request, _human_admin())
        except api_mod.HTTPException as exc:
            return exc.status_code
        return 201

    async def _burst():
        return await asyncio.gather(*(_call() for _ in range(10)))

    assert sorted(asyncio.run(_burst())) == [403] * 3 + [429] * 7
    assert len(verified) == 3
    assert db.secrets == {}


def test_successful_reauth_does_not_consume_attempts(monkeypatch):
    db = FakeSecretDB()
    monkeypatch.setenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", "1")
    monkeypatch.setattr(api_mod, "check_admin_credentials", lambda email, pw: True)
    client = _build_client(monkeypatch, db, _human_admin())
    url = f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate"
    codes = [client.post(url, json={"password": "right"}).status_code for _ in range(3)]
    assert codes == [201, 409, 409]


def test_reauth_uses_only_token_email_ignoring_body_email(monkeypatch):
    db = FakeSecretDB()
    checked_emails: list[str] = []

    def _fake_admin_check(email: str, pw: str) -> bool:
        checked_emails.append(email)
        return email == "ceo@aads.dev" and pw == "correct-ceo-pw"

    async def _fake_saas(email: str, pw: str):
        checked_emails.append(email)
        return None

    monkeypatch.setattr(api_mod, "check_admin_credentials", _fake_admin_check)
    monkeypatch.setattr(api_mod, "authenticate_saas_user", _fake_saas)
    client = _build_client(monkeypatch, db, _human_admin(email="ceo@aads.dev"))

    resp = client.post(
        f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate",
        json={"email": "attacker@evil.com", "password": "correct-ceo-pw", "value": "caller-supplied-value"},
    )
    assert resp.status_code == 201
    assert checked_emails == ["ceo@aads.dev"]
    # 요청에 value 를 보내도 무시하고 서버 난수로 생성됨
    stored_plain = credential_vault.decrypt_value(db.secrets[SECRET_NAME]["encrypted_value"])
    assert stored_plain != "caller-supplied-value"
    assert len(stored_plain.encode("utf-8")) >= 32


def test_generate_succeeds_with_saas_admin_password_and_never_leaks_secret(monkeypatch, caplog):
    db = FakeSecretDB()
    pw = "MyStrongSaasAdminPassword!42"
    monkeypatch.setattr(api_mod, "check_admin_credentials", lambda email, p: False)

    async def _ok_saas(email: str, p: str):
        if email == "ceo@aads.dev" and p == pw:
            return {"id": "admin-1", "email": "ceo@aads.dev", "role": "ceo"}
        return None

    monkeypatch.setattr(api_mod, "authenticate_saas_user", _ok_saas)
    client = _build_client(monkeypatch, db, _human_admin(email="ceo@aads.dev"))

    # 생성 전 GET
    r_before = client.get("/api/v1/admin/server-secrets")
    assert r_before.status_code == 200
    assert r_before.json() == {
        "secrets": [
            {
                "name": SECRET_NAME,
                "display_name": "배정 변경안 서명 키",
                "configured": False,
                "source": "none",
                "created_at": None,
            }
        ]
    }

    # POST 생성
    r_gen = client.post(
        f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate",
        json={"password": pw},
    )
    assert r_gen.status_code == 201
    body = r_gen.json()
    assert set(body["secret"].keys()) == {"name", "display_name", "configured", "source", "created_at"}
    assert body["secret"]["name"] == SECRET_NAME
    assert body["secret"]["display_name"] == "배정 변경안 서명 키"
    assert body["secret"]["configured"] is True
    assert body["secret"]["source"] == "vault"
    assert body["secret"]["created_at"] is not None

    # 생성 후 GET
    r_after = client.get("/api/v1/admin/server-secrets")
    assert r_after.status_code == 200
    item = r_after.json()["secrets"][0]
    assert set(item.keys()) == {"name", "display_name", "configured", "source", "created_at"}
    assert item["configured"] is True
    assert item["source"] == "vault"

    # 모든 응답·로그·감사 기록에 평문 비밀값, 암호문, 비밀번호가 전혀 없음
    ciphertext = db.secrets[SECRET_NAME]["encrypted_value"]
    plaintext = credential_vault.decrypt_value(ciphertext)
    assert len(plaintext.encode("utf-8")) >= 32
    combined = r_before.text + r_gen.text + r_after.text + json.dumps(db.audits) + caplog.text
    for forbidden in (plaintext, ciphertext, pw):
        assert forbidden not in combined

    assert db.audits[-1]["outcome"] == "created"
    assert db.audits[-1]["secret_name"] == SECRET_NAME


# ── 2. 허용 목록 404 · 중복/환경변수 409 · 동시 요청 1건만 성공 · 교체/삭제 없음 ──

def test_unknown_secret_name_returns_404(monkeypatch):
    db = FakeSecretDB()
    monkeypatch.setattr(api_mod, "check_admin_credentials", lambda e, p: True)
    client = _build_client(monkeypatch, db, _human_admin())

    resp = client.post(
        "/api/v1/admin/server-secrets/NOT_IN_ALLOWLIST/generate",
        json={"password": "pw"},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "secret_not_found"
    assert db.audits[-1]["outcome"] == "rejected"
    assert db.audits[-1]["reason"] == "secret_not_found"


def test_generate_returns_409_when_already_in_vault_or_env(monkeypatch):
    db = FakeSecretDB()
    monkeypatch.setattr(api_mod, "check_admin_credentials", lambda e, p: True)
    client = _build_client(monkeypatch, db, _human_admin())

    # 1) 환경변수가 이미 있으면 409
    monkeypatch.setenv(SECRET_NAME, "env-secret-value-0123456789abcdef0123456789")
    r_env = client.post(
        f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate",
        json={"password": "pw"},
    )
    assert r_env.status_code == 409
    assert SECRET_NAME not in db.secrets
    assert db.audits[-1]["reason"] == "already_configured_in_env"

    # GET 은 source=env
    r_list = client.get("/api/v1/admin/server-secrets")
    assert r_list.status_code == 200
    assert r_list.json()["secrets"][0]["source"] == "env"
    assert r_list.json()["secrets"][0]["configured"] is True

    # 2) 환경변수 제거 후 첫 생성 성공, 두 번째 생성 409(덮어쓰지 않음)
    monkeypatch.delenv(SECRET_NAME)
    r_first = client.post(
        f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate",
        json={"password": "pw"},
    )
    assert r_first.status_code == 201
    original_enc = db.secrets[SECRET_NAME]["encrypted_value"]

    r_second = client.post(
        f"/api/v1/admin/server-secrets/{SECRET_NAME}/generate",
        json={"password": "pw"},
    )
    assert r_second.status_code == 409
    assert db.secrets[SECRET_NAME]["encrypted_value"] == original_enc
    assert db.audits[-1]["reason"] == "already_exists"


def test_concurrent_generate_allows_only_one_winner():
    db = FakeSecretDB()

    async def _run_both():
        results = await asyncio.gather(
            store.generate_server_secret(
                db, name=SECRET_NAME, actor_user_id="u1", actor_email="ceo@aads.dev", actor_auth_type="human_session",
            ),
            store.generate_server_secret(
                db, name=SECRET_NAME, actor_user_id="u2", actor_email="ceo@aads.dev", actor_auth_type="human_session",
            ),
            return_exceptions=True,
        )
        return results

    results = asyncio.run(_run_both())
    successes = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, store.ServerSecretError) and r.status_code == 409]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert len(db.secrets) == 1


def test_no_replace_or_delete_routes(monkeypatch):
    db = FakeSecretDB()
    client = _build_client(monkeypatch, db, _human_admin())
    for method in ("put", "patch", "delete"):
        resp = getattr(client, method)(f"/api/v1/admin/server-secrets/{SECRET_NAME}")
        assert resp.status_code in (404, 405)


# ── 3. 읽는 쪽: env 우선, vault 사용, 둘 다 없음, 테이블 없음, 복호화 실패 ──

def test_resolve_runtime_secret_precedence_and_failures(monkeypatch, caplog):
    db = FakeSecretDB()
    vault_secret = secrets.token_urlsafe(48)
    env_secret = secrets.token_urlsafe(48)

    # 둘 다 없음
    val, src = asyncio.run(store.resolve_runtime_secret_bytes(db, SECRET_NAME))
    assert (val, src) == (b"", "none")

    # 생성 후 재시작/캐시 없이 즉시 vault 에서 읽힘 ('없음' 미캐시)
    db.secrets[SECRET_NAME] = {
        "name": SECRET_NAME,
        "encrypted_value": credential_vault.encrypt_value(vault_secret),
        "created_by": "admin-1",
        "created_at": datetime.now(timezone.utc),
    }
    val, src = asyncio.run(store.resolve_runtime_secret_bytes(db, SECRET_NAME))
    assert (val, src) == (vault_secret.encode("utf-8"), "vault")

    # 환경변수가 있으면 환경변수 우선
    monkeypatch.setenv(SECRET_NAME, env_secret)
    val, src = asyncio.run(store.resolve_runtime_secret_bytes(db, SECRET_NAME))
    assert (val, src) == (env_secret.encode("utf-8"), "env")
    monkeypatch.delenv(SECRET_NAME)

    # 테이블 없음: savepoint 격리 후 키 없음 반환
    db.table_missing = True
    before_rb = db.savepoints_rolled_back
    val, src = asyncio.run(store.resolve_runtime_secret_bytes(db, SECRET_NAME))
    assert (val, src) == (b"", "none")
    assert db.savepoints_rolled_back == before_rb + 1
    db.table_missing = False

    # 복호화 실패: 키 없음 반환, 암호문/값 로그 미포함
    corrupted = "not-a-valid-fernet-token-secret-marker"
    db.secrets[SECRET_NAME]["encrypted_value"] = corrupted
    val, src = asyncio.run(store.resolve_runtime_secret_bytes(db, SECRET_NAME))
    assert (val, src) == (b"", "none")
    assert corrupted not in caplog.text


def test_goal_auto_approval_signing_key_env_vault_missing_and_errors(monkeypatch):
    db = FakeSecretDB()
    vault_secret = secrets.token_urlsafe(48)

    # 둘 다 없음 -> None (무서명 감사 기록)
    assert asyncio.run(gaa._signing_key(db)) is None

    # vault 사용
    db.secrets[SECRET_NAME] = {
        "name": SECRET_NAME,
        "encrypted_value": credential_vault.encrypt_value(vault_secret),
        "created_by": "admin-1",
        "created_at": datetime.now(timezone.utc),
    }
    key = asyncio.run(gaa._signing_key(db))
    assert key is not None
    assert key.secret == vault_secret.encode("utf-8")
    assert key.key_id == "live-trading-gate"
    assert key.version == 1

    # KEY_ID / KEY_VERSION 환경변수 의미 유지
    monkeypatch.setenv("GOAL_POLICY_DECISION_SIGNING_KEY_ID", "custom-key")
    monkeypatch.setenv("GOAL_POLICY_DECISION_SIGNING_KEY_VERSION", "7")
    key2 = asyncio.run(gaa._signing_key(db))
    assert key2 is not None and key2.key_id == "custom-key" and key2.version == 7

    # 테이블 없음 -> None
    db.table_missing = True
    assert asyncio.run(gaa._signing_key(db)) is None
    db.table_missing = False

    # 복호화 실패 -> None
    db.secrets[SECRET_NAME]["encrypted_value"] = "corrupted"
    assert asyncio.run(gaa._signing_key(db)) is None


# ── 4. 저장소 키로 승인 서명 → 실행 검증 통과 왕복 테스트 ──────────────────

class VaultBackedRouteConn(route_test.FakeConn):
    """test_changeset_route_decision.FakeConn 에 server_runtime_secrets 조회만 얹은 연결."""

    def __init__(self, *, encrypted_secret: str | None = None, table_missing: bool = False) -> None:
        super().__init__()
        self.encrypted_secret = encrypted_secret
        self.table_missing = table_missing

    async def fetchrow(self, sql: str, *args: Any):
        if "FROM server_runtime_secrets" in sql:
            if self.table_missing:
                raise RuntimeError('relation "server_runtime_secrets" does not exist')
            if self.encrypted_secret is None:
                return None
            return {"encrypted_value": self.encrypted_secret}
        return await super().fetchrow(sql, *args)


def test_vault_secret_signs_approval_and_passes_execution_verification(monkeypatch):
    monkeypatch.setenv("GOAL_WORK_HIERARCHY_ENABLED", "true")
    monkeypatch.setenv("GOAL_WORKFLOW_APPROVAL_ENABLED", "true")
    monkeypatch.delenv(SECRET_NAME, raising=False)

    # 저장소에서 생성된 키로 암호화 저장
    db = FakeSecretDB()
    asyncio.run(
        store.generate_server_secret(
            db, name=SECRET_NAME, actor_user_id="admin-1", actor_email="ceo@aads.dev", actor_auth_type="human_session",
        )
    )
    conn = VaultBackedRouteConn(encrypted_secret=db.secrets[SECRET_NAME]["encrypted_value"])

    approved = asyncio.run(
        gwa.decide_change_set(
            conn,
            tenant_id=route_test.TENANT,
            change_set_id=route_test.CHANGE_SET,
            actor=route_test._actor(),
            approve=True,
            reason="ok",
        )
    )
    assert approved["state"] == "approved"
    assert len(conn.ledger) == 1

    executed = asyncio.run(
        gwa.execute_change_set(
            conn,
            tenant_id=route_test.TENANT,
            change_set_id=route_test.CHANGE_SET,
            execution_key="vault-key-1",
            owner_instance="instance-1",
            owner_epoch=1,
            actor=route_test._actor(route_test.REQUESTER),
        )
    )
    assert executed["state"] == "executed"
    assert conn.title == "after"


def test_missing_table_or_decrypt_error_does_not_break_approval(monkeypatch):
    monkeypatch.setenv("GOAL_WORK_HIERARCHY_ENABLED", "true")
    monkeypatch.setenv("GOAL_WORKFLOW_APPROVAL_ENABLED", "true")
    monkeypatch.delenv(SECRET_NAME, raising=False)

    for conn in (
        VaultBackedRouteConn(table_missing=True),
        VaultBackedRouteConn(encrypted_secret="corrupted-ciphertext"),
    ):
        approved = asyncio.run(
            gwa.decide_change_set(
                conn,
                tenant_id=route_test.TENANT,
                change_set_id=route_test.CHANGE_SET,
                actor=route_test._actor(),
                approve=True,
                reason="ok",
            )
        )
        assert approved["state"] == "approved"
        assert conn.ledger == []


# ── 5. 마이그레이션 정적 검증 ─────────────────────────────────────────────

def test_migration_and_rollback_files_exist_and_pass_txn_gate():
    mig = REPO_ROOT / "migrations" / "20261228_server_runtime_secrets.sql"
    down = REPO_ROOT / "migrations" / "rollback" / "20261228_server_runtime_secrets.down.sql"
    assert mig.is_file()
    assert down.is_file()

    from scripts.check_migration_txn import check_migration_file

    result = check_migration_file(mig)
    assert not result.errors, result.errors
    assert not result.warnings, result.warnings


# ── 6. Claude 개발자 키 보관 전용 API ─────────────────────────────────────

VAULT_URL = "/api/v1/admin/server-secrets"
CLAUDE_URL = f"{VAULT_URL}/claude-api-key"
STAGED = "CLAUDE_API_KEY_STAGED"
FAKE_KEY = "sk-ant-usr-" + secrets.token_urlsafe(48)
FAKE_PASSWORD = "test-only-" + secrets.token_urlsafe(16)


@pytest.fixture
def staged_db(monkeypatch):
    db = FakeSecretDB()
    calls = []

    def reject_network(*args, **kwargs):
        calls.append("network")
        raise AssertionError("external call")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_network)
    monkeypatch.setattr(api_mod, "get_pool", lambda: db)
    monkeypatch.setattr(
        api_mod, "check_admin_credentials",
        lambda email, password: email == _human_admin()["email"] and password == FAKE_PASSWORD,
    )

    async def fake_saas(email, password):
        return None

    monkeypatch.setattr(api_mod, "authenticate_saas_user", fake_saas)
    yield db
    assert calls == []


def _claude_client(user=None):
    app = FastAPI(debug=True)
    app.include_router(api_mod.router, prefix="/api/v1")

    async def session():
        return _human_admin() if user is None else user

    app.dependency_overrides[api_mod.get_current_user] = session
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _assert_safe(responses, db, logs, caplog, *sensitive):
    output = repr(([r.text for r in responses], db.audits, logs, caplog.text))
    if any(value in output for value in (FAKE_KEY, FAKE_PASSWORD, *sensitive)):
        pytest.fail("비밀값 노출", pytrace=False)


@pytest.mark.parametrize("kind", ["usr", "svc", "api03"])
async def test_claude_stage_encrypted_and_isolated(staged_db, monkeypatch, caplog, kind):
    db = staged_db
    key = f"sk-ant-{kind}-" + secrets.token_urlsafe(48)
    monkeypatch.setenv(STAGED, "ignored-test-value")
    async with _claude_client() as client:
        with structlog.testing.capture_logs() as logs:
            before = await client.get(CLAUDE_URL)
            saved = await client.post(CLAUDE_URL, json={"api_key": key, "password": FAKE_PASSWORD})
            assert set(db.secrets) == {STAGED}
            row = db.secrets[STAGED]
            ciphertext = row["encrypted_value"]
            assert row["created_by"] == _human_admin()["user_id"]
            if ciphertext == key or credential_vault.decrypt_value(ciphertext) != key:
                pytest.fail("암호화 왕복 실패", pytrace=False)
            monkeypatch.setattr(store, "decrypt_value", lambda _: pytest.fail("unexpected decrypt"))
            after = await client.get(CLAUDE_URL)
            duplicate = await client.post(
                CLAUDE_URL, json={"api_key": FAKE_KEY, "password": FAKE_PASSWORD}
            )
            listed = await client.get(VAULT_URL)
            generated = await client.post(f"{VAULT_URL}/{STAGED}/generate", json={"password": FAKE_PASSWORD})
            assert await store.resolve_runtime_secret_bytes(db, STAGED) == (b"", "none")
    _assert_safe([before, saved, after, duplicate, listed, generated], db, logs, caplog, key, ciphertext)
    assert [before.status_code, saved.status_code, after.status_code] == [200, 200, 200]
    assert before.json() == {"configured": False, "created_at": None}
    assert saved.json() == after.json() == {"configured": True, "created_at": row["created_at"].isoformat()}
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "secret_already_configured"
    assert db.secrets[STAGED]["encrypted_value"] == ciphertext
    assert [item["name"] for item in listed.json()["secrets"]] == [SECRET_NAME]
    assert generated.status_code == 404
    assert store.get_secret_spec(STAGED) is None
    assert [(a["action"], a["outcome"], a["reason"]) for a in db.audits] == [
        ("stage", "created", "staged"),
        ("stage", "rejected", "already_exists"),
        ("generate", "rejected", "secret_not_found"),
    ]


@pytest.mark.parametrize("user", [_service_monitor_user, _pipeline_internal_user, _regular_member])
async def test_claude_requires_human_admin(staged_db, user):
    async with _claude_client(user()) as client:
        for response in (await client.get(CLAUDE_URL), await client.post(CLAUDE_URL, content=FAKE_KEY)):
            assert response.status_code == 403
            assert response.json()["detail"]["code"] == "human_admin_session_required"
    assert staged_db.secrets == {}
    assert staged_db.audits[-1]["reason"] == "human_admin_session_required"


async def test_claude_saas_reauth_for_session_owner(staged_db, monkeypatch):
    monkeypatch.setattr(api_mod, "check_admin_credentials", lambda *_: False)

    async def verify(email, password):
        if email == _human_admin()["email"] and password == FAKE_PASSWORD:
            return {"email": email.upper()}
        return None

    monkeypatch.setattr(api_mod, "authenticate_saas_user", verify)
    async with _claude_client() as client:
        response = await client.post(CLAUDE_URL, json={"api_key": FAKE_KEY, "password": FAKE_PASSWORD})
    assert response.status_code == 200
    assert staged_db.audits[-1]["actor_email"] == _human_admin()["email"]


@pytest.mark.parametrize("kind", ["oat01", "admin01", "api01", "api02", "sid", "unknown"])
async def test_claude_rejects_other_credentials(staged_db, kind):
    key = f"sk-ant-{kind}-" + secrets.token_urlsafe(48)
    async with _claude_client() as client:
        response = await client.post(CLAUDE_URL, json={"api_key": key, "password": FAKE_PASSWORD})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_api_key"
    assert staged_db.secrets == {}


async def test_claude_bad_bodies_are_redacted(staged_db, caplog, monkeypatch):
    bodies = [
        b"", b"\xff", b"[" * 1200, json.dumps([FAKE_KEY, FAKE_PASSWORD]).encode(),
        json.dumps(FAKE_KEY + FAKE_PASSWORD).encode(),
        json.dumps({"api_key": FAKE_KEY, "password": FAKE_PASSWORD}).encode()[:-1],
        json.dumps({"api_key": FAKE_KEY, "password": FAKE_PASSWORD, "email": "other"}).encode(),
        ('{"api_key":"' + FAKE_KEY + '","api_key":"' + FAKE_KEY + '","password":"' + FAKE_PASSWORD + '"}').encode(),
        b" " * (api_mod.MAX_CLAUDE_REQUEST_BYTES + 1),
    ]
    malformed_count = len(bodies)
    invalid_keys = [None, 123, [FAKE_KEY], {"v": FAKE_KEY}, "", "sk-ant-usr-short",
                    " " + FAKE_KEY, FAKE_KEY + "\n", FAKE_KEY + "\t", FAKE_KEY + "!",
                    FAKE_KEY + "한", FAKE_KEY + "a" * 2048]
    bodies.extend(json.dumps({"api_key": key, "password": FAKE_PASSWORD}).encode() for key in invalid_keys)
    async with _claude_client() as client:
        with structlog.testing.capture_logs() as logs:
            responses = [
                await client.post(CLAUDE_URL, content=body, headers={"content-type": "application/json"})
                for body in bodies
            ]
            responses.append(await client.post(CLAUDE_URL, content=json.dumps({"api_key": FAKE_KEY, "password": FAKE_PASSWORD}), headers={"content-type": "text/plain"}))
            for password in [None, " ", [FAKE_PASSWORD], 42, FAKE_PASSWORD * 100]:
                response = await client.post(CLAUDE_URL, json={"api_key": FAKE_KEY, "password": password})
                assert response.status_code == 422
                assert response.json()["detail"]["code"] == "password_required"
                responses.append(response)
    _assert_safe(responses, staged_db, logs, caplog)
    # 읽을 수 없는 본문은 비밀번호를 추출할 수 없어 password_required로 처리한다.
    assert all(r.status_code == 422 and r.json()["detail"]["code"] == "password_required"
               for r in responses[:malformed_count])
    assert all(r.status_code == 422 and r.json()["detail"]["code"] == "invalid_api_key"
               for r in responses[malformed_count:len(bodies)])
    assert responses[len(bodies)].json()["detail"]["code"] == "password_required"
    assert staged_db.secrets == {}


async def test_claude_reauth_shares_attempts_with_generate(staged_db, monkeypatch, caplog):
    monkeypatch.setenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", "2")
    checked = []

    async def wrong_identity(email, password):
        checked.append(email)
        return {"email": "other@example.com"}

    monkeypatch.setattr(api_mod, "authenticate_saas_user", wrong_identity)
    async with _claude_client() as client:
        with structlog.testing.capture_logs() as logs:
            bad = {"api_key": FAKE_KEY, "password": "wrong"}
            first = await client.post(CLAUDE_URL, json=bad)
            second = await client.post(f"{VAULT_URL}/{SECRET_NAME}/generate", json={"password": "wrong"})
            blocked = await client.post(CLAUDE_URL, json={"api_key": FAKE_KEY, "password": FAKE_PASSWORD})
    _assert_safe([first, second, blocked], staged_db, logs, caplog)
    assert checked == [_human_admin()["email"]] * 2
    assert [first.status_code, second.status_code, blocked.status_code] == [403, 403, 429]
    assert [a["reason"] for a in staged_db.audits] == ["invalid_password", "invalid_password", "too_many_attempts"]
    assert int(blocked.headers["Retry-After"]) > 0
    assert staged_db.secrets == {}


async def test_stage_audit_failure_rolls_back_and_retry_succeeds(staged_db, monkeypatch):
    execute = staged_db.execute

    async def fail_created(sql, *args):
        if args[2] == "created":
            raise RuntimeError("audit unavailable")
        return await execute(sql, *args)

    monkeypatch.setattr(staged_db, "execute", fail_created)
    async with _claude_client() as client:
        failed = await client.post(CLAUDE_URL, json={"api_key": FAKE_KEY, "password": FAKE_PASSWORD})
        assert failed.status_code == 503
        assert failed.json()["detail"]["code"] == "server_secret_store_unavailable"
        assert staged_db.secrets == {}
        assert [a["reason"] for a in staged_db.audits] == ["storage_error"]
        monkeypatch.setattr(staged_db, "execute", execute)
        retry = await client.post(CLAUDE_URL, json={"api_key": FAKE_KEY, "password": FAKE_PASSWORD})
    assert retry.status_code == 200
    assert len(staged_db.secrets) == 1


async def test_stage_commit_failure_rolls_back(staged_db):
    staged_db.fail_commit = True
    async with _claude_client() as client:
        response = await client.post(CLAUDE_URL, json={"api_key": FAKE_KEY, "password": FAKE_PASSWORD})
    assert response.status_code == 503
    assert staged_db.secrets == {}
    # 거절 감사는 실패한 커밋 이후 별도 트랜잭션에서 시도한다.


async def test_invalid_password_precedes_key_validation_and_shares_limit(staged_db, monkeypatch):
    monkeypatch.setenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", "5")
    async with _claude_client() as client:
        responses = [await client.post(CLAUDE_URL, json={"api_key": "invalid", "password": "wrong"}) for _ in range(8)]
        generate = await client.post(f"{VAULT_URL}/{SECRET_NAME}/generate", json={"password": "wrong"})
    assert [r.json()["detail"]["code"] for r in responses] == ["invalid_password"] * 5 + ["too_many_attempts"] * 3
    assert generate.status_code == 429
    assert [a["reason"] for a in staged_db.audits] == ["invalid_password"] * 5 + ["too_many_attempts"] * 4
    assert staged_db.secrets == {}


async def test_valid_password_invalid_key_does_not_consume_attempt(staged_db, monkeypatch):
    monkeypatch.setenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", "1")
    async with _claude_client() as client:
        for _ in range(2):
            response = await client.post(CLAUDE_URL, json={"api_key": "invalid", "password": FAKE_PASSWORD})
            assert (response.status_code, response.json()["detail"]["code"]) == (422, "invalid_api_key")
    assert staged_db.secrets == {}
    assert api_mod._failed_attempts == {}


async def test_generate_succeeds_if_audit_fails(staged_db, monkeypatch):
    async def fail_audit(*args):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(staged_db, "execute", fail_audit)
    async with _claude_client() as client:
        response = await client.post(f"{VAULT_URL}/{SECRET_NAME}/generate", json={"password": FAKE_PASSWORD})
    assert response.status_code == 201
    assert SECRET_NAME in staged_db.secrets


async def test_claude_concurrent_insert_only_one_winner(staged_db, monkeypatch):
    insert = staged_db.fetchrow
    arrived = asyncio.Event()
    attempts = 0

    async def simultaneous(sql, *args):
        nonlocal attempts
        assert "INSERT INTO server_runtime_secrets" in sql
        attempts += 1
        if attempts == 2:
            arrived.set()
        await asyncio.wait_for(arrived.wait(), timeout=2)
        return await insert(sql, *args)

    monkeypatch.setattr(staged_db, "fetchrow", simultaneous)
    keys = [FAKE_KEY, "sk-ant-svc-" + secrets.token_urlsafe(48)]
    async with _claude_client() as client:
        results = await asyncio.gather(*(
            client.post(CLAUDE_URL, json={"api_key": key, "password": FAKE_PASSWORD}) for key in keys
        ))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(i for i, r in enumerate(results) if r.status_code == 200)
    if credential_vault.decrypt_value(staged_db.secrets[STAGED]["encrypted_value"]) != keys[winner]:
        pytest.fail("중복 요청이 최초 등록을 변경함", pytrace=False)


@pytest.mark.parametrize("failure", ["auth", "encrypt", "insert", "read", "pool", "stream"])
async def test_claude_exceptions_fail_closed(staged_db, monkeypatch, caplog, failure):
    ciphertext = credential_vault.encrypt_value(FAKE_KEY)

    def fail(*args):
        raise RuntimeError(FAKE_KEY + FAKE_PASSWORD + ciphertext)

    async def fail_query(*args):
        fail()

    if failure == "auth":
        monkeypatch.setattr(api_mod, "check_admin_credentials", fail)
    elif failure == "encrypt":
        monkeypatch.setattr(store, "encrypt_value", fail)
    elif failure == "pool":
        monkeypatch.setattr(api_mod, "get_pool", fail)
    elif failure == "stream":
        monkeypatch.setattr(api_mod.Request, "stream", fail)
    else:
        monkeypatch.setattr(staged_db, "fetchrow", fail_query)
    async with _claude_client() as client:
        with structlog.testing.capture_logs() as logs:
            if failure == "read":
                response = await client.get(CLAUDE_URL)
            else:
                response = await client.post(CLAUDE_URL, json={"api_key": FAKE_KEY, "password": FAKE_PASSWORD})
    _assert_safe([response], staged_db, logs, caplog, ciphertext)
    expected = {
        "auth": (403, "invalid_password"),
        "stream": (422, "password_required"),
    }
    assert (response.status_code, response.json()["detail"]["code"]) == expected.get(
        failure, (503, "server_secret_store_unavailable")
    )
    assert staged_db.secrets == {}


async def test_reauth_db_limit_survives_worker_change_and_success(staged_db, monkeypatch):
    monkeypatch.setenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", "2")
    workers = [{}, {}]
    async with _claude_client() as client:
        for worker, password, expected in [
            (0, "wrong", 403), (1, FAKE_PASSWORD, 422), (1, "wrong", 403), (0, FAKE_PASSWORD, 429),
        ]:
            monkeypatch.setattr(api_mod, "_failed_attempts", workers[worker])
            result = await client.post(CLAUDE_URL, json={"password": password, "api_key": "bad"})
            assert result.status_code == expected
    assert [a["reason"] for a in staged_db.audits] == [
        "invalid_password", "invalid_api_key", "invalid_password", "too_many_attempts",
    ]
    assert not staged_db.secrets


@pytest.mark.parametrize("failure", ["busy", "count", "audit", "unlock"])
async def test_reauth_lock_and_fail_closed(staged_db, monkeypatch, failure):
    fetchval = staged_db.fetchval
    calls = []

    async def query(sql, *args):
        assert args[0] == _human_admin()["user_id"]
        if "pg_try_advisory_lock" in sql:
            calls.append("lock")
            return failure != "busy"
        if "pg_advisory_unlock" in sql:
            calls.append("unlock")
            return failure != "unlock"
        calls.append("count")
        if failure == "count":
            raise RuntimeError(FAKE_PASSWORD)
        return await fetchval(sql, *args)

    async def verify(*args):
        calls.append("verify")
        return failure != "audit"

    async def fail_audit(*args):
        calls.append("audit")
        raise RuntimeError(FAKE_PASSWORD)

    monkeypatch.setattr(staged_db, "fetchval", query)
    monkeypatch.setattr(api_mod, "_verify_own_password", verify)
    if failure == "audit":
        monkeypatch.setattr(staged_db, "execute", fail_audit)
    async with _claude_client() as client:
        result = await client.post(CLAUDE_URL, json={"password": FAKE_PASSWORD, "api_key": FAKE_KEY})
    assert FAKE_PASSWORD not in result.text and not staged_db.secrets
    if failure == "busy":
        assert result.status_code == 429 and result.json()["detail"]["code"] == "reauth_in_progress"
        assert calls == ["lock"]
    else:
        assert result.status_code == 503
        expected = ["lock", "count"]
        if failure != "count":
            expected.append("verify")
        if failure == "audit":
            expected.append("audit")
        assert calls == expected + ["unlock"]
