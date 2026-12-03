"""실매매 규칙 테이블 쓰기 critical 분류 (R3: 동시 출현 판정, fail-closed)."""
import pytest

from app.services import live_trading_guard as g

T = "go100_global_trading_rules"
T2 = "go100_trading_rules"


def _tier(tool, **inp):
    return g.classify_tier(tool, inp)


def _critical(tool, **inp):
    tier, risk, reason = _tier(tool, **inp)
    return tier == g.TIER_APPROVE and risk == "critical" and "규칙 테이블" in reason


SQL_WRITES = [
    f"UPDATE {T} SET v=1",
    f"INSERT INTO {T} VALUES (1)",
    f"DELETE FROM {T}",
    f"MERGE INTO {T} USING x ON true WHEN MATCHED THEN DELETE",
    f"TRUNCATE {T}",
    f"COPY {T} FROM '/tmp/x.csv'",
    f"ALTER TABLE {T} ADD COLUMN c int",
    f"DROP TABLE {T}",
    f"UPDATE public.{T} SET v=1",
    f'UPDATE "public"."{T}" SET v=1',
    f"update {T.upper()} set v=1",
    f"UPDATE\n  {T}\nSET v=1",
    f"UPDATE/**/{T2} SET v=1",
]


@pytest.mark.parametrize("sql", SQL_WRITES)
@pytest.mark.parametrize("key", ["query", "sql"])
def test_db_safe_write_critical(sql, key):
    assert _critical("db_safe_write", **{key: sql})


CMDS_CRITICAL = [
    f'echo ready#; psql -c "UPDATE {T} SET v=1"',
    f"psql -c \"SELECT '$(echo UPDATE {T} SET v=1 | psql)'\"",
    f'psql -c"UPDATE {T} SET v=1"',
    f'mysql -e"UPDATE {T2} SET v=1"',
    f'echo ready; psql -c "UPDATE {T} SET v=1"',
    f'grep x f && psql -c "DELETE FROM {T2}"',
    f'echo "UPDATE {T} SET v=1" | psql',
    f"psql <<EOF\nUPDATE {T} SET v=1\nEOF",
    f"bash -c \"psql -c 'UPDATE {T} SET v=1'\"",
    f"ssh h \"psql -c 'UPDATE {T} SET v=1'\"",
    f'sqlite3 db "UPDATE {T2} SET v=1"',
    f'docker exec pg psql -U u -c "insert into {T2} values (1)"',
    f'psql --command="UPDATE {T} SET v=1"',
    f"psql -c \"SELECT 'UPDATE {T} SET v=1' \\gexec\"",
    f"python3 -c \"import psycopg2; cur.execute('UPDATE {T} SET v=1')\"",
]


@pytest.mark.parametrize("cmd", CMDS_CRITICAL)
@pytest.mark.parametrize("tool", ["run_remote_command", "pc_execute"])
def test_command_critical(cmd, tool):
    assert _critical(tool, command=cmd)


def test_dynamic_execution_db_safe_write():
    assert _critical("db_safe_write", query=f"DO $$BEGIN EXECUTE 'UPDATE {T} SET v=1'; END$$")
    assert _critical("db_safe_write", query=f"SELECT dblink_exec('dbname=x', 'UPDATE {T2} SET v=1')")


def test_reason_names_table_keyword_carrier():
    _, _, reason = _tier("run_remote_command", command=f'psql -c "UPDATE {T} SET v=1"')
    assert T in reason and "UPDATE" in reason and "psql" in reason


NOT_CRITICAL_DB = [
    f"SELECT * FROM {T} WHERE updated_at > now()",
    f"SELECT last_update FROM {T2}",
    f"UPDATE {T2}_history SET v=1",
    f"INSERT INTO {T}_log VALUES (1)",
    "UPDATE other_table SET v=1",
]


@pytest.mark.parametrize("sql", NOT_CRITICAL_DB)
def test_db_safe_write_not_rule_table(sql):
    assert g._writes_live_rule_table("db_safe_write", {"query": sql}) is None


NOT_CRITICAL_CMD = [
    f'psql -c "SELECT * FROM {T} WHERE updated_at > now()"',
    f'psql -c "SELECT last_update FROM {T2}"',
    f'grep "UPDATE {T}" /var/log/app.log',
    f"cat /tmp/{T}.sql",
    f"tail -n 50 /var/log/{T2}.log",
    f'psql -c "UPDATE {T2}_history SET v=1"',
    f'psql -c "INSERT INTO {T}_log VALUES (1)"',
    'psql -c "UPDATE other_table SET v=1"',
]


@pytest.mark.parametrize("cmd", NOT_CRITICAL_CMD)
def test_command_not_rule_table(cmd):
    assert g._writes_live_rule_table("run_remote_command", {"command": cmd}) is None


# 알려진 오탐 — 의도된 fail-closed (승인 클릭 1번이 미탐보다 싸다)
@pytest.mark.parametrize("tool,inp", [
    ("db_safe_write", {"query": f"SELECT 'UPDATE {T} SET v=1' AS log"}),
    ("db_safe_write", {"query": f"SELECT 1 -- UPDATE {T}"}),
    ("run_remote_command", {"command": f'grep "UPDATE {T}" f; psql -c "SELECT 1"'}),
])
def test_known_false_positives_stay_critical(tool, inp):
    assert _critical(tool, **inp)
