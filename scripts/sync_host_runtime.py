#!/usr/bin/env python3
"""Synchronize explicitly listed host executables from immutable Git blobs."""
import argparse
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import py_compile
import shutil
import subprocess
import tempfile
import time
import urllib.request


def command(args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, timeout=30, **kwargs).stdout


def git(repo, *args):
    return command(['git', '-C', str(repo), *args])


def parse_manifest(path, host):
    entries, seen = [], set()
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        parts = line.split('|')
        if len(parts) != 4:
            raise ValueError('manifest must contain four fields')
        name, root, actor, group = parts
        p = PurePosixPath(name)
        if (not name or p.is_absolute() or '..' in p.parts or str(p) != name
                or group not in {'none', 'managed', 'relay', 'agy'} or not actor):
            raise ValueError(f'invalid manifest entry: {line}')
        if root != 'repo' and (not Path(root).is_absolute() or '..' in Path(root).parts):
            raise ValueError(f'invalid root: {root}')
        target = (Path(host) if root == 'repo' else Path(root)) / name
        key = str(target.absolute())
        if key in seen:
            raise ValueError(f'duplicate destination: {target}')
        seen.add(key)
        entries.append((name, target, group))
    return entries


def has_symlink(path):
    return any(p.is_symlink() for p in (path, *path.parents))


def atomic_json(path, data):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as out:
        json.dump(data, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def syntax_check(path, content):
    with tempfile.TemporaryDirectory() as directory:
        candidate = Path(directory) / path.name
        candidate.write_bytes(content)
        if path.suffix == '.py':
            py_compile.compile(str(candidate), doraise=True)
        elif path.suffix == '.sh':
            command(['bash', '-n', str(candidate)])
        else:
            raise ValueError('unsupported executable syntax')


def health(group, host):
    secret = os.environ.get('CLAUDE_RELAY_SHARED_SECRET')
    if not secret:
        secret = (Path(host) / 'scripts/claude_relay_secret.txt').read_text().strip()
    url = ('http://127.0.0.1:8199/health' if group == 'relay'
           else 'http://127.0.0.1:8206/usage')
    request = urllib.request.Request(url, headers={'X-Claude-Relay-Secret': secret})
    with urllib.request.urlopen(request, timeout=5) as response:
        data = json.load(response)
    if group == 'relay' and (data.get('status') != 'ok' or data.get('draining')):
        raise ValueError('relay unhealthy')
    if not isinstance(data, dict) or not data:
        raise ValueError('invalid health response')
    return data


def restart_verified(group, changed_at, host):
    try:
        data = health(group, host)
        started = data.get('process_started_at') if group == 'relay' else None
        if started is None:
            service = 'claude-relay.service' if group == 'relay' else 'aads-agy-usage.service'
            stamp = command(['systemctl', 'show', '-p', 'ActiveEnterTimestamp', '--value', service]).decode().strip()
            started = float(command(['date', '-d', stamp, '+%s.%N']).decode())
        return float(started) > changed_at
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def restart(group, pending, host, backup):
    if restart_verified(group, pending['changed_at'], host):
        return True, 'verified'
    if group == 'relay':
        # Never force the relay: its existing helper owns drain and undrain.
        now = time.time()
        if now >= pending.get('retry_after', 0):
            with (backup / 'relay-restart.log').open('ab') as output:
                subprocess.Popen(['timeout', '750', 'bash', str(Path(host) / 'scripts/restart-claude-relay-when-idle.sh'), '600'],
                                 stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                 start_new_session=True, close_fds=True)
            pending['retry_after'] = now + 750
        return False, 'scheduled'
    try:
        command(['systemctl', 'restart', 'aads-agy-usage.service'])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if restart_verified(group, pending['changed_at'], host):
                return True, 'verified'
            time.sleep(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return False, 'failed'


def synchronize(source, host, sha, manifest, backup):
    source, host, backup = Path(source), Path(host), Path(backup)
    entries = parse_manifest(manifest, host)
    sha = git(source, 'rev-parse', '--verify', f'{sha}^{{commit}}').decode().strip()
    backup.mkdir(parents=True, exist_ok=True)
    if has_symlink(backup):
        raise ValueError('symlink backup root')
    result = {'synced': [], 'unchanged': [], 'skipped': [], 'restarts': {}}
    with (backup / 'sync.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state_path = backup / 'state.json'
        state = json.loads(state_path.read_text()) if state_path.exists() else {}
        hashes = state.setdefault('hashes', {})
        pending = state.setdefault('pending', {})
        history = {}
        for name, target, group in entries:
            if group == 'managed':
                continue  # separate managed rollout procedures remain authoritative
            key = str(target.absolute())
            try:
                if has_symlink(target):
                    raise ValueError('symlink destination')
                release = git(source, 'rev-parse', f'{sha}:{name}').decode().strip()
                current = git(source, 'hash-object', '--no-filters', str(target)).decode().strip() if target.is_file() else None
                if current == release:
                    hashes[key] = release
                    result['unchanged'].append(key)
                    continue
                if name not in history:
                    raw = git(source, 'log', '--full-history', '-m', '--no-renames', '--raw', '--no-abbrev', '--format=', sha, '--', name).decode()
                    history[name] = {field for line in raw.splitlines() if line.startswith(':')
                                     for field in line.split('\t')[0].split()[2:4]}
                if current is None or current not in history[name] | {hashes.get(key)}:
                    raise ValueError('unknown modification' if current else 'missing destination')
                content = git(source, 'cat-file', 'blob', release)
                syntax_check(target, content)
                # Recheck immediately before backup/replacement; do not adopt concurrent edits.
                if has_symlink(target) or git(source, 'hash-object', '--no-filters', str(target)).decode().strip() != current:
                    raise ValueError('destination changed during validation')
                saved = backup / 'files' / str(time.time_ns()) / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, saved)
                mode = target.stat().st_mode & 0o777
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
                    staged = Path(out.name)
                    out.write(content)
                    out.flush()
                    os.fsync(out.fileno())
                try:
                    staged.chmod(mode)
                    os.replace(staged, target)
                finally:
                    staged.unlink(missing_ok=True)
                hashes[key] = release
                result['synced'].append(key)
                if group in {'relay', 'agy'}:
                    pending[group] = {'changed_at': time.time()}
                atomic_json(state_path, state)
            except (OSError, ValueError, subprocess.SubprocessError, py_compile.PyCompileError) as exc:
                result['skipped'].append({'path': key, 'reason': str(exc)})
        for group, item in list(pending.items()):
            try:
                done, status = restart(group, item, host, backup)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                done, status = False, f'failed: {exc}'
            result['restarts'][group] = status
            if done:
                del pending[group]
        atomic_json(state_path, state)
        result['pending'] = sorted(pending)
    result['rc'] = 3 if result['skipped'] or result['pending'] else 0
    result['summary'] = (f"host-runtime synced={len(result['synced'])}; skipped="
                         + json.dumps([{'path': str(Path(item['path']).relative_to(host))
                                        if Path(item['path']).is_relative_to(host) else item['path'],
                                       'reason': item['reason'].splitlines()[0][:100]}
                                      for item in result['skipped']], ensure_ascii=False)
                         + '; restarts=' + json.dumps(result['restarts'], ensure_ascii=False))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source-repo', 'host-repo', 'sha', 'manifest', 'backup-root'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    try:
        result = synchronize(args.source_repo, args.host_repo, args.sha, args.manifest, args.backup_root)
    except Exception as exc:
        result = {'rc': 3, 'summary': f'host-runtime warning: {exc}'}
    print(json.dumps(result, ensure_ascii=False))
    return result['rc']


if __name__ == '__main__':
    raise SystemExit(main())
