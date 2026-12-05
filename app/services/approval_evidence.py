"""Shared evidence for approved tool calls handed back to a chat session."""

import hashlib
import json


def db_write_fingerprint(inputs):
    """Bind a committed write to its SQL, parameters and project."""
    if not isinstance(inputs, dict) or inputs.get('dry_run', False) is not False:
        return None
    sql = inputs.get('sql')
    params = inputs.get('params', [])
    project = inputs.get('project')
    if not isinstance(sql, str) or not sql.strip() or not isinstance(params, list):
        return None
    if project is not None and not isinstance(project, str):
        return None
    project = (project or '').strip().upper() or 'AADS'
    if project == 'KIS':
        project = 'GO100'
    try:
        payload = json.dumps([sql.strip(), params, project], ensure_ascii=False, sort_keys=True, allow_nan=False)
        return hashlib.sha256(payload.encode()).hexdigest()
    except (ValueError, TypeError, RecursionError):
        return None


def db_write_committed(result):
    """Recognize the executor's affirmative result in either event representation."""
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return False
    return (isinstance(result, dict) and result.get('success') is True
            and not (result.get('dry_run') or result.get('error') or result.get('blocked')))
