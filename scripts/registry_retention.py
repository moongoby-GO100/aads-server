#!/usr/bin/env python3
"""레지스트리 보존과 주간 정리 (registry-retention-gc).

설치 예시(이 작업에서는 실행하지 않음): contabo42에 이 파일을 복사하고
보호 목록에 두 슬롯, 최근 성공 배포의 remote_digest, 참조 deps digest를 기록한다.
한 줄에 sha256:..., repo:tag 또는 repo@sha256:... (주석 # 허용).
보호 태그 latest/stable/production은 항상 보존한다.
apply는 원래 포트의 레지스트리를 정지하여 원격 터널의 푸시도 차단한다.
임시 관리용 레지스트리는 임의의 로컬 포트로만 노출한다. 해당 포트는 공유하지 않는다.
cron 예시(crontab 은 줄바꿈 이어쓰기를 지원하지 않으므로 한 줄로 쓴다):
0 3 * * 0 timeout -s TERM 10800 python3 /opt/aads/registry_retention.py --apply --gc --gc-timeout 7200 --protect-file /etc/aads/registry-protected.txt
timeout 에 -k(SIGKILL)를 붙이지 않는다. SIGKILL 은 복구 코드를 건너뛰어 aads-registry 가
정지된 채 남는다. 그런 경우(정전·OOM 포함) --recover 로 정리 컨테이너를 지우고 재기동한다.
쓰기 주체(배포 푸시)와의 조율은 레지스트리 정지로만 이뤄진다 — 정지 동안 푸시는 실패한다.
기본 dry-run. GC는 42 로컬 전용이며 중단 시간이 발생한다. 컨테이너의 기존
설정/볼륨과 동일 이미지로 GC한다. 미완료 업로드는 자동 삭제하지 않고 중단한다.
"""
import argparse
import datetime as dt
import fcntl
import json
import re
import subprocess
import time
import signal
import sys
import tempfile
import uuid
from contextlib import contextmanager
import urllib.parse
import urllib.request
from pathlib import Path

DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
INDEX_TYPES = {'application/vnd.oci.image.index.v1+json',
               'application/vnd.docker.distribution.manifest.list.v2+json'}
IMAGE_TYPES = {'application/vnd.oci.image.manifest.v1+json',
               'application/vnd.docker.distribution.manifest.v2+json'}
ATTESTATION = 'attestation-manifest'
ACCEPT = ', '.join(['application/vnd.docker.distribution.manifest.v2+json',
                    'application/vnd.oci.image.manifest.v1+json',
                    'application/vnd.docker.distribution.manifest.list.v2+json',
                    'application/vnd.oci.image.index.v1+json'])


class Registry:
    def __init__(self, url):
        self.url = url.rstrip('/')

    def request(self, path, method='GET'):
        req = urllib.request.Request(self.url + '/v2/' + path, method=method,
                                     headers={'Accept': ACCEPT})
        with urllib.request.urlopen(req, timeout=30) as response:
            if response.status != (202 if method == 'DELETE' else 200):
                raise ValueError('unexpected registry HTTP status')
            if response.headers.get('Link'):
                raise ValueError('paginated response: refusing incomplete inventory')
            body = response.read()
            return (json.loads(body) if body else None), response.headers

    def image_created(self, prefix, manifest):
        if manifest.get('schemaVersion') != 2 or 'manifests' in manifest:
            raise ValueError('invalid image manifest')
        config = manifest['config']['digest']
        if not DIGEST.fullmatch(config) or not isinstance(manifest['layers'], list):
            raise ValueError('invalid image manifest')
        blob, _ = self.request(prefix + '/blobs/' + config)
        created = dt.datetime.fromisoformat(blob['created'].replace('Z', '+00:00'))
        if created.tzinfo is None:
            raise ValueError('created must include timezone')
        return created

    def index_children(self, prefix, manifest):
        """OCI 인덱스: linux/amd64 이미지 1개 + (선택) buildx attestation 1개만 허용한다.

        그 외 구조(멀티 플랫폼, 자식 3개 이상, 알 수 없는 자식)는 도달 가능성을 장담할 수
        없으므로 저장소 전체를 중단시킨다. (생성시각, 자식 digest 목록)을 돌려준다.
        """
        children = manifest.get('manifests')
        if manifest.get('schemaVersion') != 2 or not isinstance(children, list) \
                or not 1 <= len(children) <= 2:
            raise ValueError('unsupported index: expected 1 image (+1 attestation)')
        images, attestations = [], []
        for child in children:
            digest = child.get('digest', '')
            if not DIGEST.fullmatch(digest) or child.get('mediaType') not in IMAGE_TYPES:
                raise ValueError('unsupported index child')
            platform = child.get('platform') or {}
            kind = (child.get('annotations') or {}).get('vnd.docker.reference.type')
            if kind == ATTESTATION:
                attestations.append(digest)
            elif kind is None and platform.get('os') == 'linux' \
                    and platform.get('architecture') == 'amd64':
                images.append(digest)
            else:
                raise ValueError('unsupported index child platform/type')
        if len(images) != 1 or len(attestations) > 1:
            raise ValueError('unsupported index: expected 1 image (+1 attestation)')
        image, _ = self.request(prefix + '/manifests/' + images[0])
        return self.image_created(prefix, image), images + attestations

    def inventory(self, repo):
        prefix = urllib.parse.quote(repo, safe='/')
        data, _ = self.request(prefix + '/tags/list')
        tags = data['tags']
        if not isinstance(tags, list) or not tags:
            raise ValueError('missing/empty tags inventory')
        images = {}
        for tag in tags:
            manifest, headers = self.request(prefix + '/manifests/' + urllib.parse.quote(tag, safe=''))
            digest = headers.get('Docker-Content-Digest', '')
            if not DIGEST.fullmatch(digest):
                raise ValueError('missing manifest digest')
            if digest in images:
                images[digest]['tags'].append(tag)
                continue
            if 'manifests' in manifest:
                if manifest.get('mediaType') not in INDEX_TYPES:
                    raise ValueError('unsupported manifest/index media type')
                created, children = self.index_children(prefix, manifest)
            else:
                created, children = self.image_created(prefix, manifest), []
            images[digest] = {'created': created, 'tags': [tag], 'children': children}
        return images

    def delete(self, repo, digest):
        self.request(urllib.parse.quote(repo, safe='/') + '/manifests/' + digest, 'DELETE')


def read_protection(path, apply):
    try:
        lines = Path(path).read_text().splitlines() if path else []
        entries = {line.split('#', 1)[0].strip() for line in lines} - {''}
    except OSError:
        print('warning: protection file unreadable; protection unavailable', file=sys.stderr)
        if apply:
            raise ValueError('protection file unreadable') from None
        entries = set()
    if apply and not entries:
        raise ValueError('apply requires nonempty protection file')
    for value in entries:
        if value.startswith('sha256:') and not DIGEST.fullmatch(value):
            raise ValueError('invalid protection digest: ' + value)
        if not (DIGEST.fullmatch(value) or re.fullmatch(r'[a-z0-9_./-]+:[\w.-]+', value)
                or re.fullmatch(r'[a-z0-9_./-]+@sha256:[0-9a-f]{64}', value)):
            raise ValueError('invalid protection entry: ' + value)
    return entries


def plan(repo, images, protected):
    newest = set(sorted(images, key=lambda d: (images[d]['created'], d), reverse=True)[:10])
    result = []
    for digest, image in images.items():
        reasons = []
        if digest in newest:
            reasons.append('recent-10')
        if digest in protected or repo + '@' + digest in protected:
            reasons.append('protected-digest')
        # 플랫폼 이미지 digest 로 보호를 적어 둔 경우도 그 인덱스를 지킨다.
        if any(c in protected or repo + '@' + c in protected for c in image.get('children', [])):
            reasons.append('protected-child-digest')
        if any(t in {'latest', 'stable', 'production'} or repo + ':' + t in protected
               for t in image['tags']):
            reasons.append('protected-tag')
        result.append((digest, image['tags'], reasons))
    return result


def command(*args, timeout=90):
    try:
        return subprocess.check_output(args, text=True, timeout=timeout,
                                       stderr=subprocess.PIPE).strip()
    except (subprocess.SubprocessError, OSError):
        raise RuntimeError('container operation failed: ' + args[1]) from None


def wait_healthy(client):
    for _ in range(30):
        try:
            client.request('')
            return
        except Exception:
            time.sleep(1)
    raise RuntimeError('registry restoration HTTP health failed')


class MaintenanceInterrupted(BaseException):
    """신호로 인한 중단. Exception 이 아니므로 `except Exception` 이 삼키지 못한다.

    중단되면 추가 DELETE·GC 없이 maintenance() 의 복구만 실행돼야 한다.
    """


def interrupted(signum, frame):
    raise MaintenanceInterrupted('maintenance interrupted by signal ' + str(signum))


@contextmanager
def signal_guard():
    previous = {s: signal.signal(s, interrupted)
                for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    try:
        yield
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)


def uploads_clear(root):
    repositories = Path(root) / 'docker/registry/v2/repositories'
    if not repositories.is_dir():
        raise ValueError('registry storage unavailable')
    if any(p.is_dir() for folder in repositories.rglob('_uploads') for p in folder.iterdir()):
        raise ValueError('unfinished uploads exist')


LEFTOVER_FILTERS = ('--filter', 'name=^/aads-registry-maint-',
                    '--filter', 'name=^/aads-registry-gc-')


def leftover_containers():
    return command('docker', 'ps', '-a', *LEFTOVER_FILTERS, '--format', '{{.Names}}').split()


def recover(client):
    """SIGKILL 등으로 복구가 건너뛰어진 뒤의 수동 복구: 정리 컨테이너 제거 후 재기동."""
    for name in leftover_containers():
        remove_confirmed(name)
    command('docker', 'start', 'aads-registry')
    wait_healthy(client)


def preflight(root):
    if leftover_containers():
        raise ValueError('leftover maintenance containers exist; run --recover first')
    info = json.loads(command('docker', 'inspect', 'aads-registry'))[0]
    mounts = info.get('Mounts', [])
    if any(m['Destination'] != '/var/lib/registry' for m in mounts):
        raise ValueError('custom configuration mounts require manual review')
    if not any(m['Destination'] == '/var/lib/registry'
               and Path(m['Source']).resolve() == Path(root).resolve() for m in mounts):
        raise ValueError('storage must match registry /var/lib/registry mount')
    if info['Config'].get('Cmd') != ['/etc/docker/registry/config.yml']:
        raise ValueError('nonstandard registry config: manual review required')
    if any(v.startswith('REGISTRY_STORAGE_FILESYSTEM_ROOTDIRECTORY=')
           and v != 'REGISTRY_STORAGE_FILESYSTEM_ROOTDIRECTORY=/var/lib/registry'
           for v in info['Config'].get('Env', [])):
        raise ValueError('nonstandard registry storage root')
    if not info['State']['Running']:
        raise ValueError('registry must initially be running')
    uploads_clear(root)
    return info


def remove_confirmed(name):
    # rm -f waits for container termination. A failed confirmation MUST leave
    # the original registry stopped, rather than risk concurrent GC and writes.
    command('docker', 'rm', '-f', name)
    remaining = command('docker', 'ps', '-a', '--filter', 'name=^/' + name + '$',
                        '--format', '{{.ID}}')
    if remaining:
        raise RuntimeError('maintenance container still exists')


@contextmanager
def maintenance(client, root):
    info = preflight(root)  # before stopping, inventory or DELETE
    names = []
    with tempfile.TemporaryDirectory(prefix='registry-maintenance-') as directory:
        envfile = Path(directory) / 'registry.env'
        values = info['Config'].get('Env', [])
        if any('\n' in value or '\r' in value for value in values):
            raise ValueError('invalid container environment')
        envfile.touch(mode=0o600)
        envfile.write_text('\n'.join(values) + '\n')
        previous = {}
        try:
            command('docker', 'stop', '--time', '60', 'aads-registry')
            state = json.loads(command('docker', 'inspect', 'aads-registry'))[0]
            if state['State']['Running']:
                raise RuntimeError('registry stop not confirmed')
            uploads_clear(root)
            name = 'aads-registry-maint-' + uuid.uuid4().hex
            names.append(name)
            command('docker', 'run', '-d', '--name', name, '--env-file', str(envfile),
                    '--volumes-from', 'aads-registry', '-p', '127.0.0.1::5000',
                    '--entrypoint', '/bin/registry', info['Image'],
                    'serve', '/etc/docker/registry/config.yml')
            port = command('docker', 'port', name, '5000/tcp')
            if not re.fullmatch(r'127\.0\.0\.1:[0-9]+', port):
                raise ValueError('unexpected maintenance binding')
            private = Registry('http://' + port)
            wait_healthy(private)
            yield private, info, str(envfile), names
        finally:
            # Do not allow a second TERM/HUP to interrupt recovery.
            for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                previous[sig] = signal.signal(sig, signal.SIG_IGN)
            try:
                for name in reversed(names):
                    remove_confirmed(name)
                command('docker', 'start', 'aads-registry')
                wait_healthy(client)
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)


def garbage_collect(info, envfile, names, timeout):
    # Stop the maintenance HTTP server before running GC.
    remove_confirmed(names[-1])
    names.pop()
    name = 'aads-registry-gc-' + uuid.uuid4().hex
    names.append(name)  # also cleanup a timed-out docker run client
    command('docker', 'run', '--name', name, '--network', 'none',
            '--env-file', envfile, '--volumes-from', 'aads-registry',
            '--entrypoint', '/bin/registry', info['Image'],
            'garbage-collect', '/etc/docker/registry/config.yml', timeout=timeout)


def protection_matches(repo, images):
    return {value for digest, image in images.items()
            for value in [digest, repo + '@' + digest,
                          *(repo + ':' + tag for tag in image['tags']),
                          *(c for c in image.get('children', [])),
                          *(repo + '@' + c for c in image.get('children', []))]}


def delete_plan(entries, images):
    """삭제 순서: 인덱스(또는 단일 이미지) → 다른 보존 항목이 쓰지 않는 자식.

    보존 항목 자체와 그 자식은 절대 지우지 않는다. 같은 자식을 두 번 지우지 않는다.
    """
    kept = {d for d, _, reasons in entries if reasons}
    kept |= {c for d in kept for c in images[d].get('children', [])}
    steps, seen = [], set()
    for digest, _, reasons in entries:
        if reasons:
            continue
        steps.append((digest, [c for c in images[digest].get('children', [])
                               if c not in kept and not (c in seen or seen.add(c))]))
    return steps


def protection_repo(value):
    """repo:tag / repo@digest 항목의 저장소. 저장소를 알 수 없는 맨 digest 는 None."""
    if DIGEST.fullmatch(value):
        return None
    return value.split('@', 1)[0] if '@' in value else value.rsplit(':', 1)[0]


def unresolved_protection(protected, matched, failed_repos):
    """미매칭 보호 항목 중 삭제를 막아야 하는 것.

    inventory 가 실패한 저장소에 귀속된 항목은 제외한다 — 그 저장소는 어차피 삭제하지 않는다.
    맨 digest 는 어느 저장소 것인지 알 수 없으므로 미매칭이면 항상 남긴다(전체 거부).
    """
    return {value for value in protected - matched
            if protection_repo(value) not in failed_repos}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--gc', action='store_true')
    parser.add_argument('--gc-timeout', type=int, default=7200)
    parser.add_argument('--recover', action='store_true',
                        help='remove leftover maintenance/GC containers and start aads-registry')
    parser.add_argument('--protect-file')
    parser.add_argument('--url', default='http://127.0.0.1:5000')
    parser.add_argument('--storage', default='/srv/aads-registry')
    parser.add_argument('--lock', default='/var/lock/aads-registry-maintenance.lock')
    args = parser.parse_args(argv)
    protected = read_protection(args.protect_file, args.apply)
    if args.gc_timeout <= 0:
        raise ValueError('gc timeout must be positive')
    if args.apply and args.url != 'http://127.0.0.1:5000':
        raise ValueError('apply must target the local registry http://127.0.0.1:5000')
    client = Registry(args.url)
    # Dry run has no filesystem mutation or container operations.
    def execute(active):
        catalog, _ = active.request('_catalog')
        repos = catalog['repositories']
        if not isinstance(repos, list) or not repos:
            raise ValueError('invalid catalog')
        plans, matched, failed_repos = {}, set(), set()
        for repo in repos:
            try:
                images = active.inventory(repo)
                plans[repo] = (plan(repo, images, protected), images)
                matched.update(protection_matches(repo, images))
            except Exception as error:
                failed_repos.add(repo)
                print(json.dumps(dict(repository=repo, action='repository-aborted',
                                      reason=str(error))), file=sys.stderr)
        # 계획은 삭제 여부 판정보다 먼저 출력한다(거부되더라도 후보를 볼 수 있게).
        for repo, (entries, images) in plans.items():
            for digest, tags, reasons in entries:
                print(json.dumps(dict(repository=repo, digest=digest, tags=tags,
                                      children=len(images[digest].get('children', [])),
                                      reasons=reasons, action='keep' if reasons else 'delete-candidate')))
        if not args.apply:
            return 1 if failed_repos else 0
        pending = unresolved_protection(protected, matched, failed_repos)
        if pending:
            raise ValueError('unmatched protection entries; refusing all deletes: '
                             + ', '.join(sorted(pending)))
        failed = bool(failed_repos)
        for repo, (entries, images) in plans.items():
            for digest, children in delete_plan(entries, images):
                try:
                    active.delete(repo, digest)
                    print(json.dumps(dict(repository=repo, digest=digest, action='deleted')))
                    for child in children:
                        active.delete(repo, child)
                        print(json.dumps(dict(repository=repo, digest=child, parent=digest,
                                              action='deleted-child')))
                except Exception as error:
                    failed = True
                    print(json.dumps(dict(repository=repo, action='repository-aborted',
                                          reason=str(error))), file=sys.stderr)
                    break
        return 1 if failed else 0
    if args.recover:
        with open(args.lock, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            recover(client)
        return 0
    if args.apply:
        with open(args.lock, 'a') as lock, signal_guard():
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with maintenance(client, args.storage) as (active, info, envfile, names):
                status = execute(active)
                if args.gc and status == 0:
                    garbage_collect(info, envfile, names, args.gc_timeout)
                elif args.gc:
                    print(json.dumps(dict(action='gc-skipped', reason='inventory or delete failure')),
                          file=sys.stderr)
                return status
    return execute(client)


if __name__ == '__main__':
    sys.exit(main())
