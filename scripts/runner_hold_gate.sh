#!/usr/bin/env bash
# Exit 75 prevents systemd from restarting an intentionally held runner.
runner_hold_gate() {
python3 - "${AADS_RUNNER_HOLD_FILE:-/var/lib/aads-runner/hold}" "${1:-gate}" <<'PY'
import datetime as dt
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
validate = sys.argv[2] == 'validate'
try:
    data = json.loads(path.read_text(encoding='utf-8'))
except FileNotFoundError:
    sys.exit(1 if validate else 0)
except (OSError, UnicodeError, ValueError) as exc:
    print(f'runner hold invalid or unreadable: {exc}', file=sys.stderr)
    sys.exit(1 if validate else 75)
try:
    if not isinstance(data, dict) or any(not isinstance(data.get(k), str) or not data[k].strip() for k in ('owner', 'reason', 'created_at', 'expires_at')):
        raise ValueError('required fields missing')
    def timestamp(value):
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('timezone required')
        return parsed
    timestamp(data['created_at'])
    expires = timestamp(data['expires_at'])
    if expires <= dt.datetime.now(dt.timezone.utc):
        print('runner hold expired; allowing start', file=sys.stderr)
        sys.exit(1 if validate else 0)
    print('runner hold active: ' + json.dumps({'owner': data['owner'], 'reason': data['reason'], 'expires_at': data['expires_at']}, ensure_ascii=True), file=sys.stderr)
    sys.exit(0 if validate else 75)
except (ValueError, OverflowError, TypeError) as exc:
    print(f'runner hold invalid: {exc}', file=sys.stderr)
    sys.exit(1 if validate else 75)
PY

}
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then runner_hold_gate "$@"; fi
