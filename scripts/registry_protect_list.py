#!/usr/bin/env python3
"""레지스트리 보호 목록 자동 생성 (registry-protect-list).

116 에서 실행한다. registry_retention.py --apply 직전마다 새로 만들어 쓴다.
고정 목록은 배포할 때마다 낡는다 — 2026-12-02 실측에서 11/30 에 만든 목록의
aads-server·aads-dashboard digest 가 116 실행본(8237328a·b44d31ad)과 달랐다.
낡은 목록으로 --apply 하면 지금 실행 중인 이미지를 지울 수 있다.

수집 대상
  1) 116 실행 슬롯 4개(aads-server, aads-server-green, aads-dashboard,
     aads-dashboard-green)의 이미지. containerd 저장소라 이미지 ID 가 곧
     레지스트리 manifest digest 다(digest 로 pull 한 뒤 tag 하므로).
  2) deploy_runs 의 최근 성공 원격 빌드 배포(remote_digest), 컴포넌트별 --recent 개.

출력 형식은 registry_retention.read_protection 과 같다: 한 줄에 repo@sha256:... + 주석.

안전 원칙(fail-closed) — 하나라도 어긋나면 파일을 쓰지 않고 종료코드 1.
  - 슬롯 조회 실패, DB 조회 실패, digest 형식 오류, 레지스트리 응답 이상(404 외 오류).
  - 남은 항목이 0건.
  파일이 없거나 비어 있으면 registry_retention.py --apply 는 실행을 거부한다.
  레지스트리에 없는 digest(404 — 116 로컬 빌드 폴백 이미지 등)는 목록에서 빼고
  주석으로만 남긴다. 레지스트리에 없으면 지워질 것도 없고, 넣어 두면 retention 이
  "unmatched protection entries" 로 모든 삭제를 거부하기 때문이다.

이 스크립트는 읽기만 한다(docker inspect, SELECT, 레지스트리 HEAD). 42 반영·삭제·
cron 등록은 하지 않는다. 사용 예(42 반영은 별도 승인):
  python3 scripts/registry_protect_list.py --output /tmp/registry-protected.txt
"""
import argparse
import datetime as dt
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
SLOTS = {
    'aads-server': 'aads-server',
    'aads-server-green': 'aads-server',
    'aads-dashboard': 'aads-dashboard',
    'aads-dashboard-green': 'aads-dashboard',
}
COMPONENT_REPO = {'api': 'aads-server', 'dashboard': 'aads-dashboard'}
ACCEPT = ', '.join(['application/vnd.oci.image.index.v1+json',
                    'application/vnd.oci.image.manifest.v1+json',
                    'application/vnd.docker.distribution.manifest.list.v2+json',
                    'application/vnd.docker.distribution.manifest.v2+json'])
KST = dt.timezone(dt.timedelta(hours=9))


class ProtectError(Exception):
    pass


def run(args, timeout=20):
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProtectError('command failed: %s (%s)' % (args[0], exc)) from None
    if out.returncode != 0:
        raise ProtectError('command failed rc=%d: %s %s' % (
            out.returncode, ' '.join(args[:3]), out.stderr.strip()[:200]))
    return out.stdout


def checked_digest(value, where):
    value = (value or '').strip()
    if not DIGEST.fullmatch(value):
        raise ProtectError('invalid digest from %s: %r' % (where, value[:80]))
    return value


def slot_digests(runner=run, slots=SLOTS):
    """실행 슬롯마다 (repo, digest, 출처). 슬롯 하나라도 조회 실패면 예외."""
    result = []
    for name, repo in slots.items():
        image = runner(['docker', 'inspect', '-f', '{{.Image}}', name])
        result.append((repo, checked_digest(image, 'slot ' + name), 'slot ' + name))
    return result


def recent_sql(recent):
    return (
        "SELECT component, request_payload->>'remote_digest', id FROM ("
        " SELECT component, request_payload, id,"
        " row_number() OVER (PARTITION BY component ORDER BY id DESC) AS rn"
        " FROM deploy_runs WHERE project='AADS' AND status='success'"
        " AND request_payload->>'build_path'='remote42'"
        " AND coalesce(request_payload->>'remote_digest','')<>''"
        " AND component IN ('api','dashboard')) s"
        " WHERE rn <= %d ORDER BY component, id DESC" % int(recent))


def recent_digests(recent, runner=run):
    """최근 성공 배포마다 (repo, digest, 출처). DB 조회 실패면 예외."""
    out = runner(['docker', 'exec', 'aads-postgres', 'psql', '-U', 'aads', '-d', 'aads',
                  '-qAt', '-F', '\t', '-v', 'ON_ERROR_STOP=1', '-c', recent_sql(recent)],
                 timeout=30)
    result = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split('\t')
        if len(parts) != 3 or parts[0] not in COMPONENT_REPO:
            raise ProtectError('unexpected deploy_runs row: %r' % line[:120])
        component, digest, run_id = parts
        result.append((COMPONENT_REPO[component],
                       checked_digest(digest, 'deploy_runs ' + run_id),
                       'deploy_runs %s %s success' % (run_id, component)))
    return result


def registry_has(url, repo, digest, timeout=10):
    """레지스트리에 manifest 가 있으면 True, 404 면 False, 그 밖의 응답·연결 오류는 예외."""
    path = '%s/v2/%s/manifests/%s' % (url.rstrip('/'), urllib.parse.quote(repo, safe='/'), digest)
    request = urllib.request.Request(path, method='HEAD', headers={'Accept': ACCEPT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise ProtectError('registry HEAD %s@%s -> %d' % (repo, digest, response.status))
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise ProtectError('registry HEAD %s@%s -> %d' % (repo, digest, exc.code)) from None
    except (urllib.error.URLError, OSError) as exc:
        raise ProtectError('registry unreachable: %s' % exc) from None


def build(sources, exists, now=None):
    """출처 목록을 보호 파일 본문으로. 반환: (본문, 항목 수, 빠진 항목 수)."""
    merged = {}
    for repo, digest, origin in sources:
        merged.setdefault(repo + '@' + digest, []).append(origin)
    now = now or dt.datetime.now(KST)
    lines = ['# registry_protect_list.py generated_at=%s' % now.isoformat(timespec='seconds'),
             '# 출처: 116 실행 슬롯 + deploy_runs 최근 성공 원격 빌드. 손으로 고치지 말고 다시 생성한다.']
    kept = missing = 0
    for entry in sorted(merged):
        repo, digest = entry.split('@', 1)
        note = ', '.join(merged[entry])
        if exists(repo, digest):
            lines.append('%s  # %s' % (entry, note))
            kept += 1
        else:
            lines.append('# 레지스트리에 없음(404), 제외: %s  # %s' % (entry, note))
            missing += 1
    if kept == 0:
        raise ProtectError('no protection entries found in registry; refusing to write')
    return '\n'.join(lines) + '\n', kept, missing


def write_atomic(path, text):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main(argv=None, runner=run, exists=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output', help='보호 파일 경로. 생략하면 표준출력')
    parser.add_argument('--recent', type=int, default=3, help='컴포넌트별 최근 성공 배포 수')
    parser.add_argument('--registry-url', default='http://127.0.0.1:5000')
    args = parser.parse_args(argv)
    if args.recent < 1:
        parser.error('--recent must be >= 1')
    if exists is None:
        def exists(repo, digest):
            return registry_has(args.registry_url, repo, digest)
    try:
        sources = slot_digests(runner) + recent_digests(args.recent, runner)
        text, kept, missing = build(sources, exists)
    except ProtectError as exc:
        print('registry_protect_list: ' + str(exc), file=sys.stderr)
        return 1
    if args.output:
        write_atomic(args.output, text)
    else:
        sys.stdout.write(text)
    print('registry_protect_list: entries=%d excluded_404=%d' % (kept, missing), file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
