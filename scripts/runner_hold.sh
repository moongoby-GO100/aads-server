#!/usr/bin/env bash
# set OWNER REASON EXPIRES_AT | clear | status
set -euo pipefail
hold_file="${AADS_RUNNER_HOLD_FILE:-/var/lib/aads-runner/hold}"
case "${1:-}" in
    set)
        [[ $# == 4 ]] || { echo 'usage: runner_hold.sh set OWNER REASON EXPIRES_AT' >&2; exit 2; }
        python3 - "$hold_file" "$2" "$3" "$4" "$(dirname "${BASH_SOURCE[0]}")/runner_hold_gate.sh" <<'PY'
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import subprocess

path, owner, reason, expires, gate = sys.argv[1:]
target = Path(path)
target.parent.mkdir(parents=True, exist_ok=True)
fd, name = tempfile.mkstemp(prefix='.hold-', dir=target.parent)
try:
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(dict(owner=owner, reason=reason, created_at=dt.datetime.now(dt.timezone.utc).isoformat(), expires_at=expires), f, ensure_ascii=True)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    env = dict(os.environ, AADS_RUNNER_HOLD_FILE=name)
    subprocess.run(['bash', gate, 'validate'], env=env, check=True)
    os.replace(name, target)
finally:
    if os.path.exists(name):
        os.unlink(name)
PY
        ;;
    clear) [[ $# == 1 ]] || exit 2; rm -f -- "$hold_file" ;;
    status)
        [[ $# == 1 ]] || exit 2
        if [[ -e "$hold_file" || -L "$hold_file" ]]; then cat -- "$hold_file"; else echo 'no hold'; fi
        "$(dirname "${BASH_SOURCE[0]}")/runner_hold_gate.sh"
        ;;
    *) echo 'usage: runner_hold.sh set OWNER REASON EXPIRES_AT | clear | status' >&2; exit 2 ;;
esac
