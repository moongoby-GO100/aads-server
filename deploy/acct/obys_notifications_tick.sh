#!/bin/bash
# 오비서 근무표 알림 매분 틱. 기존 클로브 timer와 같은 활성 컨테이너 판별 규칙.
# 설치 위치: /srv/acct/bin/obys_notifications_tick.sh
# 활성 upstream 과 일치하는 컨테이너가 정확히 하나일 때만 실행한다.
# DB advisory lock 및 45초 실행 상한은 Python 단발 실행에서 강제한다.
set -uo pipefail

APACHE_SITE="${ACCT_APACHE_SITE:-/etc/apache2/sites-available/00-zz-fb.newtalk.kr.conf}"
CANDIDATE_RE='^acct-app-candidate-r[0-9]+$'
TOTAL_TIMEOUT="${OBYS_NOTIFY_TIMEOUT:-55}"
PYTHON_BIN="${OBYS_NOTIFY_PYTHON:-python3}"

fail() { echo "obys_notifications_tick: $*" >&2; exit 2; }

[[ -r $APACHE_SITE ]] || fail "cannot read $APACHE_SITE"
# 주석 줄은 읽지 않는다(설치본 vhost 주석에 예시 포트가 남아 있다).
ups=$(grep -vE '^[[:space:]]*#' "$APACHE_SITE" | grep -oE 'http://[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+:[0-9]+' | sort -u)
[[ -n $ups && $(wc -l <<<"$ups") == 1 ]] || fail "ambiguous or missing upstream in $APACHE_SITE: ${ups//$'\n'/ }"
port=${ups##*:}

names=$(timeout 30 docker ps --format '{{.Names}}') || fail "docker ps failed"
active=()
while IFS= read -r n; do
    [[ $n =~ $CANDIDATE_RE ]] || continue
    words=$(timeout 30 docker inspect -f '{{range .Config.Entrypoint}}{{.}} {{end}}{{range .Config.Cmd}}{{.}} {{end}}' "$n" 2>/dev/null) \
        || fail "docker inspect $n failed"
    p=$(grep -oE -e '--port[= ][0-9]+' <<<"$words" | head -1 | grep -oE '[0-9]+$' || true)
    [[ $p == "$port" ]] && active+=("$n")
done <<<"$names"

[[ ${#active[@]} -eq 1 ]] || fail "expected exactly 1 active candidate on port $port, found ${#active[@]}: ${active[*]:-none}"

exec timeout -k 15 "$TOTAL_TIMEOUT" docker exec "${active[0]}" "$PYTHON_BIN" -m app.services.obys_notifications
