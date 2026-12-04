"""Scheduled remote command allowlist and conservative fallback regressions."""
from time import perf_counter

import pytest

from app.services.schedule_readonly_classifier import is_readonly_remote_command


READONLY_REGRESSIONS = (
    'systemctl list-units --all --no-legend "go100-kiwoom-scalping*" "go100-ws-*"',
    'timeout 30 journalctl -u go100-kiwoom-scalping --since "-10min" --no-pager | tail -50',
    'systemctl is-active go100-kiwoom-scalping && git -C /opt/go100 rev-parse HEAD',
    '''psql -U x -d y -c "SELECT count(*) FROM orders WHERE ts > now() - interval '1 day'"''',
)

FALLBACK_REGRESSIONS = (
    r"printf 'X=1.35\n' > /opt/go100/config/kiwoom.env && systemctl restart go100-kiwoom-scalping",
    'systemctl list-units "go100-kiwoom-scalping*"; mkdir -p /var/lib/go100/x; T=/tmp/t; rm -f $T',
    "systemctl list-units x | tee /tmp/out",
    "bash -c 'systemctl restart x'",
    "echo $(rm -rf /tmp/x)",
    "sudo systemctl restart x",
    "git fetch origin",
    "git -C /opt/go100 checkout main",
    "git -C /opt/go100 worktree add /tmp/example main",
    'psql -c "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d"',
    '''psql -c "COPY t FROM '/tmp/x'"''',
    'psql -c "SET search_path=x; SELECT 1"',
    "find /tmp -name x -delete",
    "sed -i s/a/b/ f",
    '''awk '{system("rm x")}' f''',
    "ls > /tmp/out",
)


@pytest.mark.parametrize("command", READONLY_REGRESSIONS + (
    "ls /opt 2>/dev/null",
    "ls >/dev/null 2>&1",
    "ls >/dev/null |\n wc -l",
    "sudo -n -u reader timeout -k 2 30s env LC_ALL=C nice -n 5 journalctl -u x",
    "git --no-pager -C /opt/go100 log --oneline -10",
    "git -C /opt/go100 rev-parse --show-toplevel",
    "git -C /opt/go100 ls-remote --heads origin main",
    "redis-cli -h localhost -a example-only HGETALL counters",
    "redis-cli --no-auth-warning info memory",
    """printf '%s\\n' 'cat; rm /tmp/x | head && foo || bar > misc'\n[ -r /tmp/x ]""",
    "echo 'first\nsecond' || echo fallback;\n\nls;",
    'echo ";" "&&" "|" ">"',
    "echo \"x\"';y' >/dev/null",
    "find /tmp -name '*.log' -print | sort -u | uniq -c",
    "sed -n '1,5p' /tmp/log",
    "sed -n -e '/start/,/end/p' -e '10p' /tmp/log",
    "awk '$2 > 0 { print $1 }' /tmp/log",
    '''awk '{ print "system(" }' /tmp/log''',
    "TZ=Asia/Seoul date '+%F %T %Z'",
    "TZ=Asia/Seoul date '+%F %T KST'; df -BM / | tail -1; cat /proc/loadavg",
    "TZ=Asia/Seoul date '+%F %T KST'; ls /etc/systemd/system/go100-card310.service.d/",
    "LANG=C TZ=Asia/Seoul date '+%F'",
    "pgrep -af orderbook_open30_archive.sh | wc -l",
    "TZ=Asia/Seoul date '+%F %T KST'; df -BM --output=avail / | tail -1; systemctl show go100-card310 -p ActiveState",
    "pgrep -fl -u root -U root -g 1 -G 1 -P 1 -s 1 -t pts/0 x",
    'psql -c "SET statement_timeout=5000; SELECT 1"',
    '''psql -XAt --command="set local statement_timeout to '5s'; WITH s AS (SELECT 1) SELECT * FROM s"''',
))
def test_recognized_readonly_commands(command):
    assert is_readonly_remote_command(command) == (True, "readonly_allowlist")


@pytest.mark.parametrize("command", FALLBACK_REGRESSIONS + (
    "", " \n\t ", "ls 'unclosed", 'echo "unclosed',
    "ls >>/dev/null", "ls &>/dev/null", "ls >|/dev/null", "ls 3>/dev/null",
    "ls 2>&2", "ls > /dev/null-suffix", "ls 2>/dev/null extra |", "ls ; ; wc",
    "ls & wc", "ls |& wc", "echo `date`", "echo '$(date)'", "cat <(date)", "ls >(wc)",
    "T=/tmp/x; cat $T", "env PATH=/tmp cat /tmp/x", "env -S 'echo x'",
    "sudo -i", "sudo -s", "sudo su", "nice", "timeout 1 -k 2 ls", "xargs cat", "exec ls",
    "eval 'ls'", "source /tmp/script", ". /tmp/script", "nohup ls", "setsid ls",
    "sh -c 'ls'", "zsh -c 'ls'", "tail -f /tmp/log", "tail -qF /tmp/log", "tail --fol /tmp/log",
    "journalctl --rotate", "journalctl --vacuum-size=1G", "journalctl --flush", "journalctl --sync",
    "journalctl -n --rotate", "journalctl --lines --flush", "journalctl --update-catalog",
    "redis-cli -a example-only SET k v", "redis-cli --rdb /tmp/dump", "redis-cli --pipe",
    "psql", "psql -f /tmp/file", "psql -c 'SELECT 1' -f /tmp/file", "echo 'SELECT 1' | psql",
    "psql -o /tmp/out -c 'SELECT 1'", r"psql -c '\i /tmp/file'",
    'psql -c "SELECT 1 INTO orders"', 'psql -c "SELECT nextval(\'sequence\')"',
    'psql -c "SELECT setval(\'sequence\', 1)"', 'psql -c "SELECT pg_terminate_backend(1)"',
    'psql -c "SELECT pg_cancel_backend(1)"', 'psql -c "SELECT custom_operation()"',
    'psql -c "SELECT 1" --command "CREATE TABLE example (id int)"',
    'psql -c "SELECT * FROM example FOR KEY SHARE"',
    "git diff --output=/tmp/out", "git ls-remote --upload-pack=example origin",
    "git -c core.pager=example log", "git ls-remote 'example::path'",
    "find /tmp -fprintf /tmp/out %p", "find /tmp -okdir echo '{}' ';'",
    "sed -n 'w /tmp/out' /tmp/log", "sed -n 's/x/y/e' /tmp/log", "awk -f /tmp/script /tmp/log",
    '''awk '{print $1 >> "/tmp/out"}' /tmp/log''', '''awk '{print $1 > "/tmp/out"}' /tmp/log''',
    '''awk 'BEGIN { "date" | getline x }' ''', '''awk '{ print $1 |& "date" }' /tmp/log''',
    "sort -o /tmp/out /tmp/in", "uniq /tmp/in /tmp/out", "date -s tomorrow", "hostname example",
    "printf -v name '%s' value", "echo 'docker restart aads-server'",
    "TZ=Asia/Seoul rm -f /tmp/x", "PATH=/tmp/evil ls", "LD_PRELOAD=/tmp/x.so date",
    "TZ=Asia/Seoul", "TZ=Asia/Seoul nohup timeout 3000 /opt/go100/ops/x.sh",
    "pkill -f x", "pgrep --signal 9 x", "timeout 20 TZ=Asia/Seoul date",
    "TZ=Asia/Seoul$(id) date", "D=/var/lib/x; ls $D",
    "pgrep -9 x", "pgrep -u", "pgrep x y", "pgrep --unknown x",
))
def test_unrecognized_or_changing_commands_fall_back(command):
    allowed, reason = is_readonly_remote_command(command)
    assert not allowed
    assert reason and reason != "readonly_allowlist"


@pytest.mark.parametrize("command", (
    "echo '" + "x" * (200 * 1024 - 7) + "'",
    "echo x; " * (200 * 1024 // len("echo x; ")),
))
def test_200kb_readonly_command_finishes_within_one_second(command):
    assert len(command.encode()) == 200 * 1024
    start = perf_counter()
    assert is_readonly_remote_command(command)[0]
    assert perf_counter() - start < 1
