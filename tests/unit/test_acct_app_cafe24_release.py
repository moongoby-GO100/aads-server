"""Behavioural tests for scripts/deploy_acct_app_cafe24.sh (ops target ACCT/app).

The script is sourced by a harness that replaces every cafe24 touchpoint (`ssh_c`, `pub_get_body`,
`pub_get_code`, `sleep`) with a small state machine kept in files. Nothing here reaches cafe24,
docker, a database or the public site; the harness records every "remote" call so the tests can
assert ordering (backup before migration), what was and was not mutated, and the exact build input.
"""

import importlib.util
import json
import os
import re
import shlex
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "scripts/deploy_acct_app_cafe24.sh"
MARKER = "downloadSignedContractPdf"
R8_IMAGE = "sha256:71e5e811c220efbe9bc527f36836e0cdc9638794ec01a6b1bbd5256ea5e8150e"
MIG_GPS = "20260930_obys_attendance_pwa_gps.sql"
MIG_HRDOC = "20261001_obys_hrdoc_expiry_integrity_superseded.sql"
MIG_CLOBE = "20261003_obys_clobe_collection.sql"
MIG_CLOBE_STORE = "20261008_obys_clobe_mcp_store.sql"
MIG_JOURNAL = "20261014_obys_journal_source_clobe.sql"
MIG_AUTH = "20261014_obys_auth_password_recovery.sql"
MIG_CORRECTIONS = "20261102_obys_attendance_corrections.sql"
MIG_SCHEDULES = "20261030_obys_work_schedules.sql"
MIG_SELF_ENTRY = "20261105_obys_attendance_self_entry.sql"
MIG_MONTH_CLOSE = "20261201_obys_attendance_month_close.sql"
MIG_APP_INSTALL = "20261105_obys_app_install_status.sql"

HARNESS = r'''#!/bin/bash
set -euo pipefail
source "$SCRIPT_UNDER_TEST"
D="$FAKE_DIR"

sleep() {
  if [[ -n ${FAKE_TERM_ON_WATCH_TICK:-} && ${1:-} == "$MONITOR_INTERVAL" ]]; then
    echo x >> "$D/watch_ticks"
    if (( $(wc -l < "$D/watch_ticks") == FAKE_TERM_ON_WATCH_TICK )); then kill -TERM $$; fi
  fi
  :
}
DEFAULT_BASE_CONFIG='{"Env":["PATH=/usr/bin","APP_X=a$b"],"WorkingDir":"/app","User":"appuser","Entrypoint":["/entry.sh"],"Cmd":["uvicorn","app:app"],"ExposedPorts":{"8000/tcp":{}},"Labels":{"org.opencontainers.image.revision":"base"},"StopSignal":"SIGINT","Healthcheck":{"Test":["CMD-SHELL","curl -f http://localhost:8000/health/live || exit 1"],"Interval":30000000000,"Retries":3}}'

fake_op() {
  local op=$1; shift
  local sql
  case $op in
    prev_info)
      cat <<EOT
PREV_RUNNING=true
PREV_IMAGE_ID=${FAKE_PREV_IMAGE:-sha256:71e5e811c220efbe9bc527f36836e0cdc9638794ec01a6b1bbd5256ea5e8150e}
PREV_NETMODE=container:nsid123
WORKDIR=/app
REV_LABELS=org.opencontainers.image.revision=$(cat "$D/base_rev");
NS_ID=nsid123
NS_RUNNING=true
${FAKE_NS_IP_LINE-NS_IP=172.18.0.5}
${FAKE_NS_IPS_LINE-NS_IPS=172.18.0.5}
${FAKE_NS_NETWORKS_LINE-NS_NETWORKS=acct_net=172.18.0.5}
${FAKE_NS_PUBLISHED_LINE-NS_PUBLISHED=0}
${FAKE_NS_LOOPBACK_LINE-NS_LOOPBACK=0}
PG_USER=obys
EOT
      ;;
    list_candidates) cat "$D/cands" ;;
    snapshot)
      cat "$D/unrelated"
      while IFS='|' read -r n _; do [[ -n $n ]] && echo "/$n id-$n true t0"; done < "$D/cands"
      ;;
    apache_upstream) echo "172.18.0.5 $(cat "$D/port")" ;;
    apache_switch)
      local site=$1 from=$2 to=$3
      if [[ -n ${FAKE_APACHE_FAIL:-} && $to != 8111 ]]; then echo "FAIL configtest"; return 1; fi
      if [[ $(cat "$D/port") != "$from" ]]; then echo "FAIL upstream mismatch"; return 1; fi
      echo "$to" > "$D/port"
      echo "APACHE_BACKUP=/root/fb-cutover-backups/vhost.bk.$to"
      echo "APPLIED upstream port $from -> $to"
      ;;
    apache_restore) echo 8111 > "$D/port" ;;
    cf_purge)
      printf '%s\n' "$@" > "$D/purge.args"
      case ${FAKE_PURGE:-ok} in
        ok) echo 'PURGE_RESULT {"purged": 16, "status": "ok", "urls": 16}' ;;
        skipped) echo 'PURGE_RESULT {"reason": "credentials_missing", "status": "skipped", "urls": 16}' ;;
        failed) echo 'PURGE_RESULT {"reason": "api_error", "status": "failed", "urls": 16}' ;;
        noresult) echo "python3: command not found" >&2; return 127 ;;
      esac
      ;;
    pg_backup)
      if [[ -n ${FAKE_BACKUP_FAIL:-} ]]; then echo "pg_dump failed" >&2; return 1; fi
      echo "BACKUP_PATH=/root/acct-release-backups/${3}_pre_x.dump"
      echo "BACKUP_BYTES=1234"
      ;;
    start_candidate)
      printf '%s\n' "$@" > "$D/start_candidate.args"
      if [[ -n ${FAKE_START_FAIL:-} ]]; then echo "run failed" >&2; return 1; fi
      echo "$1|true|$5|sha256:newimg|$7" >> "$D/cands"
      echo no > "$D/restart.$1"
      if [[ -n ${FAKE_MUTATE_OTHER:-} ]]; then echo "/shortflow-x idz true t9" >> "$D/unrelated"; fi
      echo "cid"
      ;;
    *) echo "unknown op $op" >&2; return 99 ;;
  esac
}

fake_cmd() {
  local c="${1% }" sql key tag port
  case $c in
    "docker image inspect -f "*Config.User*) printf '%s\n' "${FAKE_BASE_USER-appuser}" ;;
    "docker exec "*"tesseract --list-langs")
      printf 'List of available languages (3):\neng\n%s\nosd\n' "$([[ -n ${FAKE_NO_KOR:-} ]] && echo fra || echo kor)" ;;
    "docker image inspect -f "*RootFS.Layers*)
      tag="${c##* }"
      if [[ -f "$D/layers/${tag//:/_}" ]]; then cat "$D/layers/${tag//:/_}"
      else case $tag in
        acct-candidate-base:*) echo "${FAKE_BASE_LAYERS:-10}" ;;
        *) if [[ -f "$D/images/${tag//:/_}" ]]; then echo "${FAKE_IMAGE_LAYERS:-10}"; else return 1; fi ;;
      esac; fi ;;
    "docker image inspect -f "*json*Config*)
      echo "${FAKE_BASE_CONFIG:-$DEFAULT_BASE_CONFIG}" ;;
    "docker image inspect "*)
      tag="${c##* }"
      if [[ -f "$D/images/${tag//:/_}" ]]; then cat "$D/images/${tag//:/_}"; else return 1; fi ;;
    "docker build "*"acct-candidate-flatbase:"*)
      cat > "$D/Dockerfile.flat"
      echo x >> "$D/flat_build_count"
      if [[ -n ${FAKE_FLAT_FAIL:-} ]]; then return 1; fi
      tag="${c#*-t }"; tag="${tag%% *}"
      mkdir -p "$D/layers"
      echo "${FAKE_FLAT_LAYERS:-1}" > "$D/layers/${tag//:/_}" ;;
    "docker build "*)
      cat > "$D/build.tar"
      tar -xOf "$D/build.tar" ./Dockerfile > "$D/Dockerfile.built"
      echo x >> "$D/build_count"
      if [[ -n ${FAKE_BUILD_FAIL:-} ]]; then return 1; fi
      tag="${c#*-t }"; tag="${tag%% *}"
      local rev rel
      rev=$(sed -n 's/.*org.opencontainers.image.revision="\([^"]*\)".*/\1/p' "$D/Dockerfile.built" | head -1)
      rel=$(sed -n 's/.*acct.release.sha="\([^"]*\)".*/\1/p' "$D/Dockerfile.built" | head -1)
      mkdir -p "$D/images"
      echo "sha256:builtimg|$rel|$rev" > "$D/images/${tag//:/_}"
      from=$(sed -n 's/^FROM //p' "$D/Dockerfile.built" | head -1)
      mkdir -p "$D/layers"
      if [[ -f "$D/layers/${from//:/_}" ]]; then base_n=$(cat "$D/layers/${from//:/_}"); else base_n=${FAKE_BASE_LAYERS:-10}; fi
      echo $(( base_n + ${FAKE_ADDED_LAYERS:-4} )) > "$D/layers/${tag//:/_}" ;;
    "docker inspect "*RestartPolicy.Name*) name="${c##* }"; cat "$D/restart.$name" 2>/dev/null || echo no ;;
    "docker update --restart "*)
      read -ra parts <<< "$c"; name=${parts[4]}; policy=${parts[3]}
      if [[ ${FAKE_UPDATE_FAIL:-} == "$name" ]]; then return 1; fi
      echo "$policy" > "$D/restart.$name" ;;
    "docker inspect "*RestartCount*) echo "true 0" ;;
    "docker inspect "*) echo "true" ;;
    "docker logs "*) echo "fake log" ;;
    "docker rm "*) name="${c##* }"; grep -v "^$name|" "$D/cands" > "$D/cands.new" || true; mv "$D/cands.new" "$D/cands" ;;
    "docker start "*) : ;;
    "docker tag "*) echo "TAG ${c#docker tag }" >> "$D/ssh.log" ;;
    "docker exec -i "*)
      sql="$(cat)"
      if [[ $sql == */\*identity\*/* ]]; then echo t
      elif [[ $sql == */\*probe\*/* ]]; then
        if [[ $sql == *idx_obys_month_close_confirmed* ]]; then key=monthclose; elif [[ $sql == *idx_obys_correction_new_entry_pending* ]]; then key=selfentry; elif [[ $sql == *obys_app_install_status* ]]; then key=appinstall; elif [[ $sql == *obys_attendance_corrections* ]]; then key=corrections; elif [[ $sql == *yeoljeong_work_schedules* ]]; then key=schedules; elif [[ $sql == *yeoljeong_journal_vouchers_source_type_check* ]]; then key=journal; elif [[ $sql == *obys_password_reset_requests* ]]; then key=auth; elif [[ $sql == *idx_yeoljeong_attendance_pwa_open* ]]; then key=gps; elif [[ $sql == *clobe_mcp_connection* ]]; then key=clobe_store; elif [[ $sql == *obys_clobe_company_link* ]]; then key=clobe; else key=hrdoc; fi
        if [[ -f "$D/applied.$key" ]]; then echo t; else echo f; fi
      else
        if [[ $sql == *monthclose_t* ]]; then key=monthclose; elif [[ $sql == *selfentry_t* ]]; then key=selfentry; elif [[ $sql == *appinstall_t* ]]; then key=appinstall; elif [[ $sql == *corrections_t* ]]; then key=corrections; elif [[ $sql == *schedules_t* ]]; then key=schedules; elif [[ $sql == *journal_t* ]]; then key=journal; elif [[ $sql == *obys_password_reset_requests* ]]; then key=auth; elif [[ $sql == *attendance_t* ]]; then key=gps; elif [[ $sql == *clobe_mcp_t* ]]; then key=clobe_store; elif [[ $sql == *obys_clobe* ]]; then key=clobe; else key=hrdoc; fi
        echo "MIGAPPLY $key" >> "$D/ssh.log"
        if [[ ${FAKE_MIG_FAIL:-} == "$key" ]]; then return 1; fi
        touch "$D/applied.$key"
      fi ;;
    "curl -s -m 3 -o /dev/null "*)
      port="${c##*:}"; port="${port%/}"
      if [[ " ${FAKE_BUSY_PORTS:-} " == *" $port "* ]]; then return 0; fi
      return 7 ;;
    curl*http_code*) printf 200 ;;
    curl*health/live*)
      if [[ -n ${FAKE_CAND_UNHEALTHY:-} ]]; then return 7; fi
      printf '{"status":"ok"}' ;;
    curl*index.html*)
      if [[ -n ${FAKE_CAND_NO_MARKER:-} ]]; then printf '<html>old</html>'; else printf '<html>downloadSignedContractPdf</html>'; fi ;;
    *) echo "unexpected remote command: $c" >&2; return 98 ;;
  esac
}

ssh_c() {
  local cmd="$*"
  if [[ $cmd == ACCT_REMOTE_OP=* ]]; then
    local op="${cmd%% *}"; op="${op#ACCT_REMOTE_OP=}"
    local -a w
    read -ra w <<<"$cmd"
    echo "OP $op" >> "$D/ssh.log"
    cat > "$D/stdin.$op"
    fake_op "$op" "${w[@]:4}"
    return $?
  fi
  echo "CMD ${cmd% }" >> "$D/ssh.log"
  fake_cmd "$cmd"
}

pub_state() { # pub_state -> echoes "fail" when this public call must fail
  local port; port=$(cat "$D/port")
  [[ $port == 8111 ]] && { echo ok; return; }
  if [[ -n ${FAKE_PUB_FAIL:-} ]]; then echo fail; return; fi
  if [[ -n ${FAKE_PUB_FAIL_AFTER:-} ]]; then
    echo x >> "$D/pubcount"
    if (( $(wc -l < "$D/pubcount") > FAKE_PUB_FAIL_AFTER )); then echo fail; return; fi
  fi
  echo ok
}
pub_get_body() {
  [[ $(pub_state) == ok ]] || return 1
  case $1 in
    */health/live) printf '{"status":"ok"}' ;;
    */index.html) if [[ $(cat "$D/port") != 8111 || -n ${FAKE_ALREADY_ACTIVE:-} ]]; then printf 'downloadSignedContractPdf'; else printf 'old'; fi ;;
    *) printf 'x' ;;
  esac
}
pub_get_code() { [[ $(pub_state) == ok ]] || return 1; printf 200; }

if [[ ${1:-} == --call ]]; then shift; "$@"; else main "$@"; fi
'''


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


MIG_BODY = "BEGIN;\nCREATE TABLE IF NOT EXISTS {t} (id int);\nCOMMIT;\n"


class Box:
    def __init__(self, tmp):
        self.tmp = tmp
        self.repo = tmp / "repo"
        self.fake = tmp / "fake"
        self.fake.mkdir()
        (self.fake / "images").mkdir()
        self._make_repo()
        (self.fake / "port").write_text("8111\n")
        (self.fake / "cands").write_text(f"acct-app-candidate-r8|true|8111|{R8_IMAGE}|\n")
        (self.fake / "restart.acct-app-candidate-r8").write_text("unless-stopped\n")
        (self.fake / "unrelated").write_text("/newtalk-a id1 true t1\n/acct-pg nsid123 true t2\n/jinah-pg id3 true t3\n")
        (self.fake / "base_rev").write_text(self.base[:8])
        self.harness = tmp / "harness.sh"
        self.harness.write_text(HARNESS)
        self.env = {
            **os.environ,
            "SCRIPT_UNDER_TEST": str(SCRIPT),
            "FAKE_DIR": str(self.fake),
            "AADS_DEPLOY_REPO_DIR": str(self.repo),
            "ACCT_APP_LOCK_FILE": str(tmp / "lock"),
            "ACCT_APP_RESULT_DIR": str(tmp / "results"),
            "MONITOR_SECONDS": "300",
            "MONITOR_INTERVAL": "10",
            "ACCT_HEALTH_WAIT_SECONDS": "6",
        }
        self.env.pop("ACCT_EXPECTED_PREV_IMAGE_ID", None)

    def _make_repo(self):
        r = self.repo
        for rel, text in {
            "app/main.py": "print('base')\n",
            "app/static/apps/obys/index.html": "<html>old</html>\n",
            f"migrations/{MIG_GPS}": MIG_BODY.format(t="attendance_t"),
            f"migrations/{MIG_HRDOC}": MIG_BODY.format(t="hrdoc_t"),
            f"migrations/{MIG_CLOBE}": MIG_BODY.format(t="obys_clobe_t"),
            f"migrations/{MIG_CLOBE_STORE}": MIG_BODY.format(t="clobe_mcp_t"),
            f"migrations/{MIG_JOURNAL}": MIG_BODY.format(t="journal_t"),
            f"migrations/{MIG_AUTH}": MIG_BODY.format(t="obys_password_reset_requests"),
            f"migrations/{MIG_CORRECTIONS}": MIG_BODY.format(t="corrections_t"),
            f"migrations/{MIG_SCHEDULES}": MIG_BODY.format(t="schedules_t"),
            f"migrations/{MIG_SELF_ENTRY}": MIG_BODY.format(t="selfentry_t"),
            f"migrations/{MIG_MONTH_CLOSE}": MIG_BODY.format(t="monthclose_t"),
            f"migrations/{MIG_APP_INSTALL}": MIG_BODY.format(t="appinstall_t"),
            "migrations/20260901_unrelated_aads.sql": "DROP TABLE aads_thing;\n",
            "deploy/obys/requirements.obys.lock": "fastapi==0.115\n",
        }.items():
            p = r / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "base")
        self.base = git(r, "rev-parse", "HEAD")
        (r / "app/static/apps/obys/index.html").write_text(f"<html>{MARKER}</html>\n")
        (r / "app/feature.py").write_text("print('release')\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "release")
        self.sha = git(r, "rev-parse", "HEAD")
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        git(r, "remote", "add", "origin", str(origin))
        git(r, "push", "-q", "origin", "main")

    def commit_release(self, files):
        for rel, text in files.items():
            p = self.repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "release2")
        self.sha = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", "-q", "origin", "main")

    def run(self, *args, sha=None, run_id="77", env=None, timeout=60):
        argv = list(args) if args else [sha or self.sha, run_id]
        return subprocess.run(
            ["bash", str(self.harness), *argv], env={**self.env, **(env or {})},
            capture_output=True, text=True, timeout=timeout,
        )

    def log(self):
        p = self.fake / "ssh.log"
        return p.read_text().splitlines() if p.exists() else []

    def mutations(self):
        verbs = r"docker (rm|stop|kill|restart|start|run|network|volume|image rm|system|compose)\b"
        return [x for x in self.log() if re.match(r"CMD " + verbs, x)]

    def port(self):
        return (self.fake / "port").read_text().strip()

    def cands(self):
        return [x.split("|")[0] for x in (self.fake / "cands").read_text().splitlines() if x]

    def policy(self, name):
        p = self.fake / f"restart.{name}"
        return p.read_text().strip() if p.exists() else "no"

    def builds(self):
        p = self.fake / "build_count"
        return len(p.read_text().splitlines()) if p.exists() else 0

    def result(self, proc):
        lines = [x for x in proc.stdout.splitlines() if x.startswith("ACCT_APP_RELEASE_RESULT ")]
        assert lines, proc.stdout + proc.stderr
        return json.loads(lines[-1].split(" ", 1)[1])


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def test_script_has_valid_bash_syntax():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_script_never_references_anthropic_api_key_or_hardcoded_secrets():
    text = SCRIPT.read_text()
    assert not re.search(r"sk-ant-[A-Za-z0-9]|AKIA[0-9A-Z]{12}|password\s*=", text)
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#") and "say " not in ln]
    assert not [ln for ln in code if re.search(r"/etc/nginx|nginx -[st]|systemctl|docker compose|supervisorctl", ln)]


# ---- happy path ---------------------------------------------------------------------------------
def test_happy_path_builds_once_migrates_with_backup_first_and_switches_port(box):
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    res = box.result(proc)
    assert res["status"] == "switched"
    assert res["previous"]["container"] == "acct-app-candidate-r8"
    assert res["previous"]["image_id"] == R8_IMAGE
    assert res["new"]["container"] == "acct-app-candidate-r9"
    assert res["new"]["port"] == "8112" and box.port() == "8112"
    assert res["new"]["image"] == f"acct-candidate:{box.sha[:8]}"
    assert res["new"]["image_reused"] is False
    assert res["backups"]["pg_dump"] == "/root/acct-release-backups/obys_pre_x.dump,/root/acct-release-backups/obys_auth_pre_x.dump"
    assert res["backups"]["apache_vhost"].startswith("/root/fb-cutover-backups/")
    assert res["migrations"]["applied"] == [MIG_CORRECTIONS, MIG_SCHEDULES, MIG_GPS, MIG_HRDOC, MIG_CLOBE, MIG_CLOBE_STORE, MIG_JOURNAL, MIG_SELF_ENTRY, MIG_MONTH_CLOSE, MIG_APP_INSTALL, MIG_AUTH]
    assert res["cutover_kst"].endswith("KST")
    assert res["rollback_command"].endswith("rollback acct-app-candidate-r8 77")
    assert "/root/acct-release-backups/obys_pre_x.dump" in proc.stdout and "/root/acct-release-backups/obys_auth_pre_x.dump" in proc.stdout
    assert box.builds() == 1

    log = box.log()
    assert log.index("OP pg_backup") < log.index("MIGAPPLY gps") < log.index("MIGAPPLY hrdoc") < log.index("MIGAPPLY clobe")
    assert log.index("MIGAPPLY clobe") < log.index("MIGAPPLY clobe_store")
    assert log.index("MIGAPPLY clobe_store") < log.index("MIGAPPLY journal") < log.index("MIGAPPLY auth") < log.index("OP start_candidate") < log.index("OP apache_switch")
    assert res["unrelated_containers_changed"] == []
    assert (box.tmp / "results" / "acct-app-77.json").exists()


def test_previous_and_unrelated_containers_are_never_mutated(box):
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.mutations() == []
    assert "acct-app-candidate-r8" in box.cands()
    for name in ("newtalk", "shortflow", "jinah-pg", "acct-pg"):
        assert not any(name in line for line in box.log() if line.startswith("CMD docker rm"))


def test_success_promotes_active_and_demotes_previous_without_stopping_it(box):
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.policy("acct-app-candidate-r9") == "unless-stopped"
    assert box.policy("acct-app-candidate-r8") == "no"
    assert "acct-app-candidate-r8|true|" in (box.fake / "cands").read_text()
    updates = [line for line in box.log() if line.startswith("CMD docker update")]
    assert updates == ["CMD docker update --restart unless-stopped acct-app-candidate-r9",
                       "CMD docker update --restart no acct-app-candidate-r8"]


@pytest.mark.parametrize("env", [{"FAKE_APACHE_FAIL": "1"}, {"FAKE_PUB_FAIL_AFTER": "3"}])
def test_failed_cutover_or_watch_preserves_previous_restart_policy(box, env):
    proc = box.run(env=env)
    assert proc.returncode in (9, 10)
    assert box.policy("acct-app-candidate-r8") == "unless-stopped"
    assert not [line for line in box.log() if line.startswith("CMD docker update")]


def test_policy_update_failure_warns_without_disrupting_release(box):
    proc = box.run(env={"FAKE_UPDATE_FAIL": "acct-app-candidate-r9"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.policy("acct-app-candidate-r8") == "unless-stopped"
    assert box.result(proc)["restart_policy_warnings"] == ["update_failed:acct-app-candidate-r9:unless-stopped"]
    assert "WARNING" in proc.stdout


def test_build_is_an_overlay_of_the_running_image_with_revision_label_and_no_secrets(box):
    assert box.run().returncode == 0
    dockerfile = (box.fake / "Dockerfile.built").read_text()
    base_ref = ("acct-candidate-base:" + R8_IMAGE.removeprefix("sha256:"))[:33]
    # BuildKit treats a bare "FROM sha256:<id>" as a registry name; the base is pinned under a local tag.
    assert dockerfile.startswith(f"FROM {base_ref}\n")
    assert any(line.startswith(f"TAG {R8_IMAGE} {base_ref}") for line in (box.fake / "ssh.log").read_text().splitlines())
    assert f'org.opencontainers.image.revision="{box.sha[:8]}"' in dockerfile
    assert f'acct.release.sha="{box.sha}"' in dockerfile
    assert re.findall(r"^COPY .*", dockerfile, re.M) == ["COPY app ./app", "COPY migrations ./migrations", "COPY deploy ./deploy"]
    assert not re.search(r"^(ENV|ARG|ADD) ", dockerfile, re.M)
    runs = re.findall(r"^RUN .*", dockerfile, re.M)
    assert len(runs) == 2, runs
    assert runs[1].startswith("RUN rm -f "), runs
    assert "apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-kor tesseract-ocr-eng " in runs[0]
    assert "$" not in runs[0].replace("DEBIAN_FRONTEND", "")
    with tarfile.open(box.fake / "build.tar") as tf:
        names = tf.getnames()
    assert "./Dockerfile" in names and "./app/feature.py" in names
    assert not [n for n in names if re.search(r"(^|/)\.env|\.pem$|\.key$|\.git/", n)]


def test_start_candidate_script_copies_env_via_tmpfs_envfile_and_shares_netns(box):
    assert box.run().returncode == 0
    body = (box.fake / "stdin.start_candidate").read_text()
    assert '--network "container:$NS"' in body
    assert "--env-file" in body and "/dev/shm" in body and "trap 'rm -f \"$envf\"' EXIT" in body
    assert "grep -v -e '^APP_PORT='" in body
    assert "-p " not in body and "--publish" not in body
    assert "docker stop" not in body and "docker rm" not in body


def _extra_env_snippet(box):
    body = (box.fake / "stdin.start_candidate").read_text()
    start = body.index("extra=/root/acct-app-extra.env")
    end = body.index("args=(run -d")
    return body[start:end]


def _run_extra_env(box, tmp_path, extra_lines, mode=0o600):
    snippet = _extra_env_snippet(box)
    extra = tmp_path / "extra.env"
    envf = tmp_path / "envf"
    envf.write_text("OBYS_PUBLIC_BASE_URL=https://old.example\nKEEP=1\n")
    if extra_lines is not None:
        extra.write_text(extra_lines)
        extra.chmod(mode)
    snippet = snippet.replace("extra=/root/acct-app-extra.env", f"extra={extra}")
    snippet = snippet.replace('"600 root"', '"600 $(id -un)"')
    proc = subprocess.run(
        ["bash", "-c", f'set -euo pipefail\nenvf={envf}\n{snippet}'],
        capture_output=True, text=True,
    )
    return proc, envf.read_text()


def test_start_candidate_extra_env_file_is_optional_and_overrides_only_allowed_names(box, tmp_path):
    assert box.run().returncode == 0
    proc, env = _run_extra_env(box, tmp_path, None)
    assert proc.returncode == 0 and env == "OBYS_PUBLIC_BASE_URL=https://old.example\nKEEP=1\n"
    # fixture key 는 형식만 흉내 낸 가짜 값이다.
    proc, env = _run_extra_env(box, tmp_path, "# comment\n\nOBYS_VAULT_KEY=fake-fixture-value\nOBYS_PUBLIC_BASE_URL=https://fb.newtalk.kr\n")
    assert proc.returncode == 0, proc.stderr
    lines = env.splitlines()
    assert "OBYS_VAULT_KEY=fake-fixture-value" in lines and "KEEP=1" in lines
    assert lines.count("OBYS_PUBLIC_BASE_URL=https://fb.newtalk.kr") == 1
    assert "OBYS_PUBLIC_BASE_URL=https://old.example" not in lines
    assert "fake-fixture-value" not in proc.stdout + proc.stderr


@pytest.mark.parametrize(
    "content,mode",
    [
        ("DATABASE_URL=postgres://x\n", 0o600),
        ("OBYS_VAULT_KEY=\n", 0o600),
        ("OBYS_VAULT_KEY=v\n", 0o644),
        ("OBYS_SMTP_PASSWORD=secret\n", 0o600),
    ],
)
def test_start_candidate_extra_env_file_refuses_unknown_names_empty_values_and_loose_modes(box, tmp_path, content, mode):
    assert box.run().returncode == 0
    proc, env = _run_extra_env(box, tmp_path, content, mode)
    assert proc.returncode == 93
    assert "DATABASE_URL=postgres" not in proc.stdout + proc.stderr


def test_start_candidate_extra_env_file_allows_new_mail_settings_but_still_refuses_smtp_password(box, tmp_path):
    assert box.run().returncode == 0
    # Test new mail config keys are allowed
    mail_settings = (
        "OBYS_SMTP_HOST=smtp.example.com\n"
        "OBYS_SMTP_PORT=587\n"
        "OBYS_SMTP_FROM=noreply@example.com\n"
        "OBYS_SMTP_FROM_NAME=System\n"
        "OBYS_SMTP_STARTTLS=true\n"
        "OBYS_APP_INSTALL_URL=https://app.example.com/install\n"
        "OBYS_DOCS_URL=https://docs.example.com\n"
        "OBYS_CONTRACT_SIGN_BASE_URL=https://sign.example.com\n"
        "OBYS_CONTRACT_NOTIFY_CHANNELS=email,sms\n"
    )
    proc, env = _run_extra_env(box, tmp_path, mail_settings)
    assert proc.returncode == 0, proc.stderr
    lines = env.splitlines()
    assert "OBYS_SMTP_HOST=smtp.example.com" in lines
    assert "OBYS_SMTP_PORT=587" in lines
    assert "OBYS_SMTP_FROM=noreply@example.com" in lines
    assert "OBYS_SMTP_FROM_NAME=System" in lines
    assert "OBYS_SMTP_STARTTLS=true" in lines
    assert "OBYS_APP_INSTALL_URL=https://app.example.com/install" in lines
    assert "OBYS_DOCS_URL=https://docs.example.com" in lines
    assert "OBYS_CONTRACT_SIGN_BASE_URL=https://sign.example.com" in lines
    assert "OBYS_CONTRACT_NOTIFY_CHANNELS=email,sms" in lines

    # Test OBYS_SMTP_PASSWORD is still refused
    proc, env = _run_extra_env(box, tmp_path, "OBYS_SMTP_PASSWORD=secret\n")
    assert proc.returncode == 93


# ---- egress proxy (opt-in) ---------------------------------------------------------------------
PROXY_URL = "http://acct-egress-proxy:8888"


def _start_candidate_args(box):
    return (box.fake / "start_candidate.args").read_text().replace("\\", "").splitlines()


def _run_proxy_snippet(box, tmp_path, proxy, noproxy, running="true", envf_text="KEEP=1\nHTTPS_PROXY=http://old:1\nno_proxy=old\n"):
    body = (box.fake / "stdin.start_candidate").read_text()
    start = body.index("egress_proxy=${9:-}")
    end = body.index("# 클로브 수집용")
    envf = tmp_path / "envf"
    envf.write_text(envf_text)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    docker = bindir / "docker"
    docker.write_text(f"#!/bin/bash\necho {running}\n")
    docker.chmod(0o755)
    script = f'set -euo pipefail\nenvf={envf}\nset -- a b c d e f g h {shlex.quote(proxy)} {shlex.quote(noproxy)}\n' if proxy else f'set -euo pipefail\nenvf={envf}\nset -- a b c d e f g h\n'
    proc = subprocess.run(
        ["bash", "-c", script + body[start:end]],
        capture_output=True, text=True, env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"},
    )
    return proc, envf.read_text()


def test_proxy_disabled_by_default_keeps_candidate_arguments_unchanged(box):
    proc = box.run()
    assert proc.returncode == 0 and "egress proxy" not in proc.stdout
    assert len(_start_candidate_args(box)) == 8


def test_proxy_enabled_passes_url_and_default_no_proxy_after_the_eight_original_arguments(box, tmp_path):
    other_dir = tmp_path / "plain"
    other_dir.mkdir()
    plain_box = Box(other_dir)
    assert plain_box.run().returncode == 0
    plain = _start_candidate_args(plain_box)
    proc = box.run(env={"ACCT_APP_EGRESS_PROXY_URL": PROXY_URL})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    args = _start_candidate_args(box)
    assert len(plain) == 8 and len(args) == 10
    assert args[:3] == plain[:3] and args[4:6] == plain[4:6]
    assert args[8] == PROXY_URL
    assert args[9] == "localhost,127.0.0.1,acct-pg"
    assert "egress proxy enabled" in proc.stdout


def test_proxy_no_proxy_is_overridable(box):
    proc = box.run(env={"ACCT_APP_EGRESS_PROXY_URL": PROXY_URL, "ACCT_APP_NO_PROXY": "localhost,127.0.0.1,acct-pg,10.0.0.5"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _start_candidate_args(box)[9] == "localhost,127.0.0.1,acct-pg,10.0.0.5"


def test_proxy_snippet_is_a_noop_when_disabled(box, tmp_path):
    assert box.run().returncode == 0
    proc, env = _run_proxy_snippet(box, tmp_path, None, None)
    assert proc.returncode == 0, proc.stderr
    assert env == "KEEP=1\nHTTPS_PROXY=http://old:1\nno_proxy=old\n"


def test_proxy_snippet_replaces_proxy_env_and_keeps_the_rest(box, tmp_path):
    assert box.run().returncode == 0
    proc, env = _run_proxy_snippet(box, tmp_path, PROXY_URL, "localhost,127.0.0.1,acct-pg")
    assert proc.returncode == 0, proc.stderr
    lines = env.splitlines()
    assert "KEEP=1" in lines
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        assert lines.count(f"{k}={PROXY_URL}") == 1
    for k in ("NO_PROXY", "no_proxy"):
        assert lines.count(f"{k}=localhost,127.0.0.1,acct-pg") == 1
    assert "HTTPS_PROXY=http://old:1" not in lines and "no_proxy=old" not in lines


@pytest.mark.parametrize(
    "proxy,noproxy,running",
    [
        ("https://acct-egress-proxy:8888", "localhost", "true"),
        ("http://acct-egress-proxy", "localhost", "true"),
        ("http://user:pw@acct-egress-proxy:8888", "localhost", "true"),
        (PROXY_URL, "local host;rm", "true"),
        (PROXY_URL, "localhost", "false"),
    ],
)
def test_proxy_snippet_refuses_bad_url_bad_no_proxy_and_a_stopped_proxy(box, tmp_path, proxy, noproxy, running):
    assert box.run().returncode == 0
    proc, env = _run_proxy_snippet(box, tmp_path, proxy, noproxy, running)
    assert proc.returncode == 94
    assert env == "KEEP=1\nHTTPS_PROXY=http://old:1\nno_proxy=old\n"


# ---- acct-pg published-port gate: loopback-only is allowed, anything else is not -----------------
def _collector_output(tmp_path, port_lines, port_rc=0):
    text = SCRIPT.read_text()
    start = text.index("read -r -d '' R_PREV_INFO <<'EOS'")
    body = text[text.index("\n", start) + 1 : text.index("\nEOS\n", start)]
    bindir = tmp_path / "bin_ports"
    bindir.mkdir(exist_ok=True)
    docker = bindir / "docker"
    docker.write_text(
        '#!/bin/bash\ncase $1 in\n  port) printf %s "$FAKE_PORTS"; exit ${FAKE_PORT_RC:-0} ;;\n  *) echo x ;;\nesac\n'
    )
    docker.chmod(0o755)
    proc = subprocess.run(
        ["bash", "-s", "--", "prev", "acct-pg"], input=body, capture_output=True, text=True,
        env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_PORTS": port_lines, "FAKE_PORT_RC": str(port_rc)},
    )
    assert proc.returncode == 0, proc.stderr
    return dict(ln.split("=", 1) for ln in proc.stdout.splitlines() if ln.startswith(("NS_PUBLISHED=", "NS_LOOPBACK=")))


@pytest.mark.parametrize(
    "ports,published,loopback",
    [
        ("", "0", "0"),
        ("5432/tcp -> 127.0.0.1:19433\n", "0", "1"),
        ("5432/tcp -> 127.0.0.1:19433\n5432/tcp -> [::1]:19433\n", "0", "2"),
        ("5432/tcp -> ::1:19433\n", "0", "1"),
        ("5432/tcp -> 0.0.0.0:5432\n", "1", "0"),
        ("5432/tcp -> [::]:5432\n", "1", "0"),
        ("5432/tcp -> :::5432\n", "1", "0"),
        ("5432/tcp -> 10.0.0.5:5432\n", "1", "0"),
        ("5432/tcp -> 127.0.0.1:19433\n5432/tcp -> 0.0.0.0:19433\n", "1", "1"),
        ("garbage\n", "1", "0"),
        ("5432/tcp -> 127.0.0.1\n", "1", "0"),
    ],
)
def test_collector_splits_published_ports_into_public_and_loopback(tmp_path, ports, published, loopback):
    got = _collector_output(tmp_path, ports)
    assert got == {"NS_PUBLISHED": published, "NS_LOOPBACK": loopback}


def test_loopback_only_acct_pg_passes_the_gate_with_a_warning(box):
    proc = box.run(env={"FAKE_NS_PUBLISHED_LINE": "NS_PUBLISHED=0", "FAKE_NS_LOOPBACK_LINE": "NS_LOOPBACK=1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "warn: acct-pg loopback-only port(s) 1" in proc.stdout


def test_no_published_ports_passes_without_a_warning(box):
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "loopback-only" not in proc.stdout


@pytest.mark.parametrize(
    "published_line,loopback_line",
    [
        ("NS_PUBLISHED=1", "NS_LOOPBACK=0"),
        ("NS_PUBLISHED=2", "NS_LOOPBACK=1"),
        ("NS_PUBLISHED=", "NS_LOOPBACK=0"),
        ("NS_PUBLISHED=abc", "NS_LOOPBACK=0"),
        ("", "NS_LOOPBACK=0"),
    ],
)
def test_public_or_unparseable_published_ports_still_block_with_exit_12(box, published_line, loopback_line):
    proc = box.run(env={"FAKE_NS_PUBLISHED_LINE": published_line, "FAKE_NS_LOOPBACK_LINE": loopback_line})
    assert proc.returncode == 12, proc.stdout + proc.stderr
    assert "publishes host ports" in proc.stderr
    assert box.mutations() == [] and box.builds() == 0


# ---- acct-pg on several networks: the apache upstream network (acct_net) decides the IP ----------
def _network_collector(tmp_path, nets, extra_env=None, ns_net=None):
    text = SCRIPT.read_text()
    start = text.index("read -r -d '' R_PREV_INFO <<'EOS'")
    body = text[text.index("\n", start) + 1 : text.index("\nEOS\n", start)]
    bindir = tmp_path / "bin_nets"
    bindir.mkdir(exist_ok=True)
    docker = bindir / "docker"
    docker.write_text(
        r"""#!/bin/bash
if [[ $1 == inspect && $2 == -f ]]; then
  fmt=$3
  if [[ $fmt == *'with index .NetworkSettings.Networks "'* ]]; then
    want=${fmt#*Networks \"}; want=${want%%\"*}
    for kv in $FAKE_NETS; do [[ ${kv%%=*} == "$want" ]] && echo "${kv#*=}"; done
  elif [[ $fmt == *'$k'* ]]; then
    for kv in $FAKE_NETS; do printf '%s ' "$kv"; done; echo
  elif [[ $fmt == *'.NetworkSettings.Networks'* ]]; then
    for kv in $FAKE_NETS; do printf '%s ' "${kv#*=}"; done; echo
  else echo x; fi
  exit 0
fi
[[ $1 == port ]] && exit 0
echo x
"""
    )
    docker.chmod(0o755)
    args = ["bash", "-s", "--", "prev", "acct-pg"] + ([ns_net] if ns_net else [])
    proc = subprocess.run(
        args, input=body, capture_output=True, text=True,
        env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_NETS": nets, **(extra_env or {})},
    )
    assert proc.returncode == 0, proc.stderr
    return dict(ln.split("=", 1) for ln in proc.stdout.splitlines() if ln.startswith(("NS_IP=", "NS_IPS=", "NS_NETWORKS=")))


def test_collector_single_network_reports_that_ip(tmp_path):
    got = _network_collector(tmp_path, "acct_net=172.28.50.2")
    assert got == {"NS_IP": "172.28.50.2", "NS_IPS": "172.28.50.2", "NS_NETWORKS": "acct_net=172.28.50.2"}


def test_collector_picks_acct_net_even_when_acct_egress_sorts_first(tmp_path):
    got = _network_collector(tmp_path, "acct_egress=172.21.0.2 acct_net=172.28.50.2")
    assert got["NS_IP"] == "172.28.50.2"
    assert got["NS_IPS"] == "172.21.0.2 172.28.50.2"
    assert got["NS_NETWORKS"] == "acct_egress=172.21.0.2 acct_net=172.28.50.2"


def test_collector_network_name_is_injected_and_missing_network_gives_empty_ip(tmp_path):
    got = _network_collector(tmp_path, "acct_egress=172.21.0.2 other=10.9.0.2", ns_net="other")
    assert got["NS_IP"] == "10.9.0.2"
    got = _network_collector(tmp_path, "acct_egress=172.21.0.2")
    assert got["NS_IP"] == "" and got["NS_NETWORKS"] == "acct_egress=172.21.0.2"


def test_two_networks_pass_on_the_acct_net_ip_with_an_extra_network_warning(box):
    proc = box.run(env={
        "FAKE_NS_IP_LINE": "NS_IP=172.18.0.5",
        "FAKE_NS_IPS_LINE": "NS_IPS=172.21.0.2 172.18.0.5",
        "FAKE_NS_NETWORKS_LINE": "NS_NETWORKS=acct_egress=172.21.0.2 acct_net=172.18.0.5",
    })
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "warn: acct-pg extra network(s): acct_egress=172.21.0.2" in proc.stdout


def test_single_network_has_no_extra_network_warning(box):
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "extra network" not in proc.stdout


def test_acct_pg_not_attached_to_the_upstream_network_exits_12(box):
    proc = box.run(env={
        "FAKE_NS_IP_LINE": "NS_IP=",
        "FAKE_NS_IPS_LINE": "NS_IPS=172.21.0.2",
        "FAKE_NS_NETWORKS_LINE": "NS_NETWORKS=acct_egress=172.21.0.2",
    })
    assert proc.returncode == 12, proc.stdout + proc.stderr
    assert "acct-pg is not attached to network acct_net" in proc.stderr
    assert box.mutations() == [] and box.builds() == 0


def test_upstream_ip_mismatch_exits_12_and_names_the_networks(box):
    proc = box.run(env={
        "FAKE_NS_IP_LINE": "NS_IP=172.28.50.2",
        "FAKE_NS_NETWORKS_LINE": "NS_NETWORKS=acct_egress=172.21.0.2 acct_net=172.28.50.2",
    })
    assert proc.returncode == 12, proc.stdout + proc.stderr
    assert "apache upstream ip 172.18.0.5 != acct-pg ip '172.28.50.2'" in proc.stderr
    assert "acct_egress=172.21.0.2 acct_net=172.28.50.2" in proc.stderr
    assert box.mutations() == [] and box.builds() == 0


def test_network_mode_checks_are_untouched_by_the_proxy_option(box):
    proc = box.run(env={"ACCT_APP_EGRESS_PROXY_URL": PROXY_URL})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    body = (box.fake / "stdin.start_candidate").read_text()
    assert '--network "container:$NS"' in body
    text = SCRIPT.read_text()
    assert '${INFO[PREV_NETMODE]:-} == "container:${INFO[NS_ID]}"' in text


def test_clobe_client_follows_environment_proxies():
    src = (ROOT / "app/services/clobe_mcp_client.py").read_text()
    assert "trust_env=False" not in src and "proxies=" not in src and "proxy=" not in src


# ---- image once per SHA -------------------------------------------------------------------------
def test_existing_image_for_the_sha_is_reused_without_rebuild(box):
    tag = f"acct-candidate_{box.sha[:8]}"
    (box.fake / "images" / tag).write_text(f"sha256:already|{box.sha}|{box.sha[:8]}\n")
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.builds() == 0
    res = box.result(proc)
    assert res["new"]["image_reused"] is True and res["new"]["image_id"] == "sha256:already"


# ---- layer depth (overlay2 limit 128) ----------------------------------------------------------
def test_shallow_base_keeps_the_existing_dockerfile_and_never_flattens(box):
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    res = box.result(proc)
    assert res["base_layers"] == 10 and res["flattened"] is False and res["image_layers"] == 14
    assert not (box.fake / "Dockerfile.flat").exists() and not (box.fake / "flat_build_count").exists()
    base_ref = ("acct-candidate-base:" + R8_IMAGE.removeprefix("sha256:"))[:33]
    assert (box.fake / "Dockerfile.built").read_text().startswith(f"FROM {base_ref}\n")


def test_base_at_threshold_is_flattened_with_scratch_copy_from_and_config_restored(box):
    proc = box.run(env={"FAKE_BASE_LAYERS": "100"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    flat_tag = ("acct-candidate-flatbase:" + R8_IMAGE.removeprefix("sha256:"))[:36]
    base_ref = ("acct-candidate-base:" + R8_IMAGE.removeprefix("sha256:"))[:33]
    flat = (box.fake / "Dockerfile.flat").read_text().splitlines()
    assert flat[:3] == [f"FROM {base_ref} AS src", "FROM scratch", "COPY --from=src / /"]
    assert 'ENV PATH="/usr/bin"' in flat and 'ENV APP_X="a\\$b"' in flat
    assert 'WORKDIR "/app"' in flat and 'USER "appuser"' in flat and 'STOPSIGNAL "SIGINT"' in flat
    assert 'ENTRYPOINT ["/entry.sh"]' in flat and 'CMD ["uvicorn", "app:app"]' in flat and "EXPOSE 8000/tcp" in flat
    assert 'LABEL "org.opencontainers.image.revision"="base"' in flat
    assert any(x.startswith("HEALTHCHECK --interval=30000000000ns --retries=3 CMD curl -f http://localhost:8000/health/live") for x in flat)
    assert not [x for x in flat if x.startswith("RUN ")]
    built = (box.fake / "Dockerfile.built").read_text()
    assert built.startswith(f"FROM {flat_tag}\n")
    assert [x for x in box.log() if "docker create" in x or "docker export" in x] == []
    res = box.result(proc)
    assert res["base_layers"] == 100 and res["flattened"] is True and res["image_layers"] == 5
    assert box.builds() == 1 and len((box.fake / "flat_build_count").read_text().splitlines()) == 1


def test_base_just_below_threshold_is_not_flattened(box):
    proc = box.run(env={"FAKE_BASE_LAYERS": "99"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (box.fake / "Dockerfile.flat").exists()
    assert box.result(proc)["flattened"] is False


def test_flatten_threshold_is_adjustable_by_environment(box):
    proc = box.run(env={"FAKE_BASE_LAYERS": "10", "ACCT_FLATTEN_LAYER_THRESHOLD": "5"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (box.fake / "Dockerfile.flat").exists() and box.result(proc)["flattened"] is True


def test_flatten_build_failure_exits_6_before_any_change(box):
    proc = box.run(env={"FAKE_BASE_LAYERS": "120", "FAKE_FLAT_FAIL": "1"})
    assert proc.returncode == 6, proc.stdout + proc.stderr
    assert "flatten build failed" in proc.stderr
    assert box.builds() == 0 and box.port() == "8111" and "OP pg_backup" not in box.log() and box.mutations() == []


def test_flatten_that_stays_deep_is_refused(box):
    proc = box.run(env={"FAKE_BASE_LAYERS": "120", "FAKE_FLAT_LAYERS": "110"})
    assert proc.returncode == 6 and "still has 110 layers" in proc.stderr
    assert box.builds() == 0


def test_existing_flattened_base_is_reused_without_another_flatten_build(box):
    flat_tag = ("acct-candidate-flatbase:" + R8_IMAGE.removeprefix("sha256:"))[:36]
    (box.fake / "layers").mkdir()
    (box.fake / "layers" / flat_tag.replace(":", "_")).write_text("1\n")
    proc = box.run(env={"FAKE_BASE_LAYERS": "120"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (box.fake / "flat_build_count").exists() and box.result(proc)["flattened"] is True


def test_deep_reusable_image_is_rebuilt_under_a_new_f_tag_and_old_tag_is_left_alone(box):
    old = f"acct-candidate:{box.sha[:8]}"
    (box.fake / "images" / old.replace(":", "_")).write_text(f"sha256:deep|{box.sha}|{box.sha[:8]}\n")
    (box.fake / "layers").mkdir()
    (box.fake / "layers" / old.replace(":", "_")).write_text("128\n")
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    res = box.result(proc)
    assert res["new"]["image"] == f"{old}-f1" and res["new"]["image_reused"] is False
    assert res["new"]["image_id"] == "sha256:builtimg" and box.builds() == 1
    assert "-t " + f"{old}-f1" in " ".join(x for x in box.log() if x.startswith("CMD docker build"))
    assert (box.fake / "images" / old.replace(":", "_")).read_text().startswith("sha256:deep")
    assert not [x for x in box.log() if re.match(r"CMD docker (image rm|rmi)", x)]
    assert res["image_layers"] == 14


def test_image_just_below_max_layers_is_still_reused(box):
    tag = f"acct-candidate:{box.sha[:8]}"
    (box.fake / "images" / tag.replace(":", "_")).write_text(f"sha256:ok|{box.sha}|{box.sha[:8]}\n")
    (box.fake / "layers").mkdir()
    (box.fake / "layers" / tag.replace(":", "_")).write_text("119\n")
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    res = box.result(proc)
    assert box.builds() == 0 and res["new"]["image_reused"] is True and res["image_layers"] == 119 and res["base_layers"] is None


def test_existing_shallow_f_tag_is_reused_instead_of_building_again(box):
    old = f"acct-candidate:{box.sha[:8]}"
    f1 = old + "-f1"
    (box.fake / "layers").mkdir()
    for tag, n, ident in ((old, "128", "deep"), (f1, "30", "flat1")):
        (box.fake / "images" / tag.replace(":", "_")).write_text(f"sha256:{ident}|{box.sha}|{box.sha[:8]}\n")
        (box.fake / "layers" / tag.replace(":", "_")).write_text(n + "\n")
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    res = box.result(proc)
    assert box.builds() == 0 and res["new"]["image"] == f1 and res["new"]["image_id"] == "sha256:flat1"


def test_deep_f_tag_wrong_revision_label_is_refused(box):
    old = f"acct-candidate:{box.sha[:8]}"
    (box.fake / "layers").mkdir()
    (box.fake / "images" / old.replace(":", "_")).write_text(f"sha256:deep|{box.sha}|{box.sha[:8]}\n")
    (box.fake / "layers" / old.replace(":", "_")).write_text("128\n")
    (box.fake / "images" / (old + "-f1").replace(":", "_")).write_text(f"sha256:bad|{box.sha}|deadbeef\n")
    proc = box.run()
    assert proc.returncode == 6 and box.builds() == 0 and "OP start_candidate" not in box.log()


def test_final_image_at_depth_limit_stops_before_migration_with_a_clear_message(box):
    proc = box.run(env={"FAKE_BASE_LAYERS": "90", "FAKE_ADDED_LAYERS": "35"})
    assert proc.returncode == 6, proc.stdout + proc.stderr
    assert "image layer depth 125 exceeds limit (125); flatten" in proc.stderr
    assert "OP pg_backup" not in box.log() and "OP start_candidate" not in box.log()
    assert box.port() == "8111" and box.mutations() == []


def test_final_image_just_below_depth_limit_proceeds(box):
    proc = box.run(env={"FAKE_BASE_LAYERS": "90", "FAKE_ADDED_LAYERS": "34"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.result(proc)["image_layers"] == 124


def test_layer_limit_environment_values_must_be_positive_integers(box):
    proc = box.run(env={"ACCT_FLATTEN_LAYER_THRESHOLD": "abc"})
    assert proc.returncode == 2 and "bad FLATTEN_LAYER_THRESHOLD" in proc.stderr


def test_existing_image_with_wrong_revision_label_is_refused_not_rebuilt(box):
    (box.fake / "images" / f"acct-candidate_{box.sha[:8]}").write_text(f"sha256:bad|{box.sha}|deadbeef\n")
    proc = box.run()
    assert proc.returncode == 6
    assert box.builds() == 0 and box.port() == "8111"
    assert "OP start_candidate" not in box.log()


def test_build_failure_exits_6_with_production_untouched(box):
    proc = box.run(env={"FAKE_BUILD_FAIL": "1"})
    assert proc.returncode == 6
    assert box.port() == "8111" and "OP pg_backup" not in box.log() and box.mutations() == []
    assert box.result(proc)["status"] == "failed"


def test_dependency_file_change_since_running_revision_blocks_overlay_build(box):
    box.commit_release({"deploy/obys/requirements.obys.lock": "fastapi==0.116\n"})
    proc = box.run()
    assert proc.returncode == 6, proc.stdout + proc.stderr
    assert "full image build" in proc.stderr
    assert box.builds() == 0 and "OP start_candidate" not in box.log()


def test_time_budget_exhaustion_exits_124_before_any_change(box):
    proc = box.run(env={"DEPLOY_BUDGET_SECONDS": "100"})
    assert proc.returncode == 124, proc.stdout + proc.stderr
    assert box.builds() == 0 and box.port() == "8111" and box.mutations() == []


def self_write(box, body):
    path = box.tmp / "scan_case.sql"
    path.write_text(body, encoding="utf-8")
    return str(path)


# ---- migrations ---------------------------------------------------------------------------------
def test_schedule_migration_targets_business_db_and_is_verified_before_cutover(box):
    assert box.run("--call", "migration_db", MIG_SCHEDULES).stdout.strip() == "obys"
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = box.log()
    assert log.index("OP pg_backup") < log.index("MIGAPPLY schedules") < log.index("OP start_candidate")
    sql = _probe_sql(MIG_SCHEDULES)
    assert "yeoljeong_work_schedules" in sql
    assert "idx_obys_work_schedules_active" in sql
    assert "has_table_privilege" in sql


def test_failed_schedule_migration_preserves_routing_and_never_starts_candidate(box):
    proc = box.run(env={"FAKE_MIG_FAIL": "schedules"})
    assert proc.returncode == 7, proc.stdout + proc.stderr
    assert box.port() == "8111"
    assert "OP start_candidate" not in box.log()
    assert "OP apache_switch" not in box.log()
    assert box.result(proc)["status"] == "failed"


def test_already_applied_migrations_are_skipped_without_backup(box):
    (box.fake / "applied.corrections").touch()
    (box.fake / "applied.schedules").touch()
    (box.fake / "applied.gps").touch()
    (box.fake / "applied.hrdoc").touch()
    (box.fake / "applied.clobe").touch()
    (box.fake / "applied.clobe_store").touch()
    (box.fake / "applied.journal").touch()
    (box.fake / "applied.selfentry").touch()
    (box.fake / "applied.monthclose").touch()
    (box.fake / "applied.appinstall").touch()
    (box.fake / "applied.auth").touch()
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    res = box.result(proc)
    assert res["migrations"]["applied"] == [] and res["migrations"]["already_applied"] == [MIG_CORRECTIONS, MIG_SCHEDULES, MIG_GPS, MIG_HRDOC, MIG_CLOBE, MIG_CLOBE_STORE, MIG_JOURNAL, MIG_SELF_ENTRY, MIG_MONTH_CLOSE, MIG_APP_INSTALL, MIG_AUTH]
    assert "OP pg_backup" not in box.log() and "MIGAPPLY hrdoc" not in box.log()
    assert res["backups"]["pg_dump"] == ""


def test_only_the_pending_migration_is_applied(box):
    (box.fake / "applied.hrdoc").touch()
    proc = box.run()
    assert proc.returncode == 0
    assert "MIGAPPLY hrdoc" not in box.log() and "MIGAPPLY clobe" in box.log()


def test_gps_migration_is_in_the_allowlist_and_applied_alone_when_it_is_the_only_pending_one(box):
    assert box.run("--call", "migration_allowed", MIG_GPS).returncode == 0
    for key in ("corrections", "schedules", "hrdoc", "clobe", "clobe_store", "journal", "selfentry", "monthclose", "appinstall", "auth"):
        (box.fake / f"applied.{key}").touch()
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    res = box.result(proc)
    assert res["migrations"]["applied"] == [MIG_GPS]
    assert res["migrations"]["already_applied"] == [MIG_CORRECTIONS, MIG_SCHEDULES, MIG_HRDOC, MIG_CLOBE, MIG_CLOBE_STORE, MIG_JOURNAL, MIG_SELF_ENTRY, MIG_MONTH_CLOSE, MIG_APP_INSTALL, MIG_AUTH]
    log = box.log()
    assert log.index("OP pg_backup") < log.index("MIGAPPLY gps") < log.index("OP start_candidate")


def test_gps_migration_probe_checks_every_added_column_and_the_runtime_role():
    sql = subprocess.run(
        ["bash", "-c", f'source <(sed -n "/^migration_probe_sql()/,/^}}/p" "{SCRIPT}"); migration_probe_sql {MIG_GPS}'],
        capture_output=True, text=True, check=True,
    ).stdout
    assert sql.startswith("/*probe*/")
    migration = (ROOT / "migrations" / MIG_GPS).read_text(encoding="utf-8")
    added = re.findall(r"ADD COLUMN IF NOT EXISTS (\w+) ", migration)
    assert len(added) == 16 and "= 16" in sql
    for column in added:
        assert f"'{column}'" in sql, column
    assert "geofence_result_check" in sql and "idx_yeoljeong_attendance_pwa_open" in sql
    assert "acct_business_runtime_r5" in sql
    assert "ALTER TABLE" not in sql and "INSERT INTO" not in sql


def test_real_gps_migration_passes_the_safety_scan_and_is_idempotent_and_role_guarded(box):
    path = ROOT / "migrations" / MIG_GPS
    assert box.run("--call", "migration_scan", str(path)).returncode == 0
    sql = path.read_text(encoding="utf-8")
    code = re.sub(r"--[^\n]*", "", sql)
    assert code.count("ADD COLUMN") == code.count("ADD COLUMN IF NOT EXISTS") == 16
    assert "CREATE INDEX IF NOT EXISTS" in code
    assert not re.search(r"\b(UPDATE|DELETE)\s+(FROM\s+)?yeoljeong_|NOT NULL|DEFAULT", code.replace("ON CONFLICT", ""))
    assert "pg_roles WHERE rolname = 'acct_business_runtime_r5'" in code
    assert re.search(r"GRANT SELECT, INSERT, UPDATE ON public\.yeoljeong_attendance_records TO acct_business_runtime_r5", code)


def test_backup_failure_exits_7_and_applies_nothing(box):
    proc = box.run(env={"FAKE_BACKUP_FAIL": "1"})
    assert proc.returncode == 7
    assert not [x for x in box.log() if x.startswith("MIGAPPLY")]
    assert box.port() == "8111" and "OP start_candidate" not in box.log()


def test_migration_failure_exits_7_without_candidate_or_cutover(box):
    proc = box.run(env={"FAKE_MIG_FAIL": "clobe"})
    assert proc.returncode == 7, proc.stdout + proc.stderr
    assert "OP start_candidate" not in box.log() and "OP apache_switch" not in box.log()
    assert box.port() == "8111" and box.mutations() == []
    res = box.result(proc)
    assert res["status"] == "failed" and res["backups"]["pg_dump"]


@pytest.mark.parametrize(
    "body",
    [
        "BEGIN;\nDROP TABLE x;\nCOMMIT;\n",
        "BEGIN;\nALTER TABLE x DROP COLUMN y;\nCOMMIT;\n",
        "BEGIN;\nDROP INDEX IF EXISTS i;\nCOMMIT;\n",
        "BEGIN;\nTRUNCATE x;\nCOMMIT;\n",
        "BEGIN;\nDELETE FROM x;\nCOMMIT;\n",
        "CREATE TABLE x (id int);\n",
        "BEGIN;\nCREATE TABLE x (id int);\n",
    ],
)
def test_destructive_or_non_transactional_allowlisted_migration_fails_closed_before_any_remote_call(box, body):
    box.commit_release({f"migrations/{MIG_CLOBE}": body})
    proc = box.run()
    assert proc.returncode == 5, proc.stdout + proc.stderr
    assert box.log() == [] and box.builds() == 0


def test_drop_inside_comment_is_not_a_false_positive(box):
    box.commit_release({f"migrations/{MIG_CLOBE}": "-- never DROP anything\nBEGIN;\nCREATE TABLE IF NOT EXISTS obys_clobe_t (id int); /* TRUNCATE no */\nCOMMIT;\n"})
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_drop_constraint_alone_is_allowed_but_other_drops_in_the_same_file_are_not(box):
    ok = "BEGIN;\nDO $$ BEGIN EXECUTE 'ALTER TABLE x DROP CONSTRAINT c'; END $$;\nCOMMIT;\n"
    assert box.run("--call", "migration_scan", self_write(box, ok)).returncode == 0
    bad = "BEGIN;\nALTER TABLE x DROP CONSTRAINT c;\nDROP TABLE x;\nCOMMIT;\n"
    assert box.run("--call", "migration_scan", self_write(box, bad)).returncode != 0


def test_migration_outside_the_allowlist_is_refused(box):
    proc = box.run("--call", "apply_migration", "20260901_unrelated_aads.sql")
    assert proc.returncode == 7
    assert "not in the allowlist" in proc.stdout
    assert box.log() == []
    assert box.run("--call", "migration_allowed", MIG_HRDOC).returncode == 0
    assert box.run("--call", "migration_allowed", "20260901_unrelated_aads.sql").returncode != 0


# ---- candidate gates ----------------------------------------------------------------------------
def test_unhealthy_candidate_is_removed_and_production_untouched(box):
    proc = box.run(env={"FAKE_CAND_UNHEALTHY": "1"})
    assert proc.returncode == 8, proc.stdout + proc.stderr
    assert "OP apache_switch" not in box.log() and box.port() == "8111"
    assert box.cands() == ["acct-app-candidate-r8"]
    assert box.mutations() == ["CMD docker rm -f acct-app-candidate-r9"]


def test_candidate_without_marker_is_rejected_and_removed(box):
    proc = box.run(env={"FAKE_CAND_NO_MARKER": "1"})
    assert proc.returncode == 8
    assert "OP apache_switch" not in box.log() and box.cands() == ["acct-app-candidate-r8"]


def test_candidate_without_tesseract_kor_is_rejected_and_removed(box):
    proc = box.run(env={"FAKE_NO_KOR": "1"})
    assert proc.returncode == 8, proc.stdout + proc.stderr
    assert "tesseract" in proc.stderr
    assert "OP apache_switch" not in box.log() and box.cands() == ["acct-app-candidate-r8"]
    assert box.port() == "8111"


def test_candidate_with_tesseract_kor_passes_the_ocr_check(box):
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CMD docker exec acct-app-candidate-r9 tesseract --list-langs" in box.log()


LEGACY_MOCKUPS = [f"app/static/apps/obys/{n}" for n in ("mockup-v2.html", "mockup-v3.html", "mockup-v4.html", "mockup-final.html")]
KEPT_OBYS_FILES = ["mockup-v4-1.html", "mockup-employee-contract-v1.html", "mockup-signup-v1.html", "index.html"]


def _release_exclude_paths():
    body = re.search(r"^RELEASE_EXCLUDE_PATHS=\(\n(.*?)^\)", SCRIPT.read_text(encoding="utf-8"), re.M | re.S).group(1)
    return body.split()


def test_release_exclude_list_is_exactly_the_four_legacy_mockups_and_keeps_live_screens():
    paths = _release_exclude_paths()
    assert paths == LEGACY_MOCKUPS
    for keep in KEPT_OBYS_FILES:
        assert f"app/static/apps/obys/{keep}" not in paths
        assert (ROOT / "app/static/apps/obys" / keep).is_file()


def test_legacy_mockups_are_excluded_from_the_archive_and_removed_inside_the_image(box):
    files = {rel: "<html>old</html>\n" for rel in LEGACY_MOCKUPS}
    files.update({f"app/static/apps/obys/{n}": "<html>keep</html>\n" for n in KEPT_OBYS_FILES})
    files["app/static/apps/obys/index.html"] = f"<html>{MARKER}</html>\n"
    box.commit_release(files)
    assert box.run().returncode == 0
    with tarfile.open(box.fake / "build.tar") as tf:
        names = tf.getnames()
    for rel in LEGACY_MOCKUPS:
        assert "./" + rel not in names
    for keep in KEPT_OBYS_FILES:
        assert f"./app/static/apps/obys/{keep}" in names
    dockerfile = (box.fake / "Dockerfile.built").read_text().splitlines()
    rm = [line for line in dockerfile if line.startswith("RUN rm -f ")]
    assert len(rm) == 1
    assert rm[0].split()[3:] == ["./" + p for p in LEGACY_MOCKUPS]
    assert dockerfile.index("COPY app ./app") < dockerfile.index(rm[0])
    assert dockerfile.index("USER root") < dockerfile.index(rm[0]) < dockerfile.index("USER appuser")


def test_yeoljeong_mockup_redirect_does_not_point_at_an_excluded_mockup():
    text = (ROOT / "app/static/apps/yeoljeong-finance/mockup-v2.html").read_text(encoding="utf-8")
    assert "mockup-final" not in text
    assert text.count("/static/apps/obys/index.html") >= 3
    assert "window.location.search+window.location.hash" in text


def test_dockerfile_skips_the_tesseract_install_when_already_present_and_restores_the_base_user(box):
    assert box.run().returncode == 0
    dockerfile = (box.fake / "Dockerfile.built").read_text().splitlines()
    run = next(line for line in dockerfile if line.startswith("RUN "))
    assert run.startswith("RUN if command -v tesseract ")
    assert "then echo 'tesseract already present; skip'; else " in run
    assert dockerfile.index("USER root") < dockerfile.index(run) < dockerfile.index("USER appuser")


def test_dockerfile_keeps_root_when_the_base_image_runs_as_root(box):
    assert box.run(env={"FAKE_BASE_USER": ""}).returncode == 0
    dockerfile = (box.fake / "Dockerfile.built").read_text().splitlines()
    assert "USER root" in dockerfile and not [line for line in dockerfile if line.startswith("USER ") and line != "USER root"]


def test_candidate_start_failure_exits_8_without_touching_the_previous_container(box):
    proc = box.run(env={"FAKE_START_FAIL": "1"})
    assert proc.returncode == 8
    assert box.port() == "8111" and "acct-app-candidate-r8" in box.cands()
    assert all("acct-app-candidate-r8" not in m for m in box.mutations())


def test_candidate_port_skips_busy_ports(box):
    proc = box.run(env={"FAKE_BUSY_PORTS": "8112 8113"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.result(proc)["new"]["port"] == "8114" and box.port() == "8114"


def test_marker_argument_is_checked_against_the_release_file(box):
    proc = box.run(box.sha, "77", "someMissingMarker")
    assert proc.returncode == 5
    assert box.log() == []


@pytest.mark.parametrize("before,after,changed", [
    ("/aads-ut-123-456 id true t1\n", "", False),
    ("", "/aads-ut-123-456 id true t1\n", False),
    ("/acct-pg id true t1\n", "/acct-pg id false t1\n", True),
    ("/acct-app-candidate-r8 id true t1\n", "", True),
    ("", "/acct-app-candidate-r9 id true t1\n", False),
    ("", "/aads-ut-other-service id true t1\n", False),
    ("", "/other-aads-ut-123 id true t1\n", True),
])
def test_unrelated_snapshot_filters_only_unit_test_prefix(tmp_path, before, after, changed):
    snapshot = tmp_path / "snapshot"
    snapshot.write_text("/newtalk-a id true t1\n" + before)
    command = r'''
source "$1"
SNAPSHOT_FILE=$2
rscript() { cat "$SNAPSHOT_FILE"; }
NEW_CONTAINER=acct-app-candidate-r9
SNAPSHOT_BEFORE="$(snapshot_unrelated)"
printf '%s' "$3" > "$2"
if check_unrelated_unchanged; then exit 0; else exit 1; fi
'''
    proc = subprocess.run(
        ["bash", "-c", command, "test", str(SCRIPT), str(snapshot),
         "/newtalk-a id true t1\n" + after],
        capture_output=True, text=True,
    )
    assert proc.returncode == int(changed), proc.stderr


def test_unrelated_container_change_blocks_cutover(box):
    proc = box.run(env={"FAKE_MUTATE_OTHER": "1"})
    assert proc.returncode == 11, proc.stdout + proc.stderr
    assert "OP apache_switch" not in box.log() and box.port() == "8111"
    assert box.cands() == ["acct-app-candidate-r8"]


# ---- cutover recovery ---------------------------------------------------------------------------
def test_apache_switch_failure_exits_9_and_keeps_previous_port(box):
    proc = box.run(env={"FAKE_APACHE_FAIL": "1"})
    assert proc.returncode == 9, proc.stdout + proc.stderr
    assert box.port() == "8111"
    assert box.cands() == ["acct-app-candidate-r8"]


def test_public_verification_failure_restores_previous_port(box):
    proc = box.run(env={"FAKE_PUB_FAIL": "1"})
    assert proc.returncode == 9, proc.stdout + proc.stderr
    assert box.port() == "8111"
    res = box.result(proc)
    assert res["status"] == "failed" and res["recovered_previous_port"] is True
    assert box.cands() == ["acct-app-candidate-r8"]
    assert all("acct-app-candidate-r8" not in m for m in box.mutations())


def test_monitor_failure_restores_previous_port_and_exits_10(box):
    proc = box.run(env={"FAKE_PUB_FAIL_AFTER": "3"})
    assert proc.returncode == 10, proc.stdout + proc.stderr
    assert box.port() == "8111"
    assert box.result(proc)["recovered_previous_port"] is True
    assert "watch miss 2/2" in proc.stdout
    assert all("acct-app-candidate-r8" not in m for m in box.mutations())


def test_monitor_runs_the_configured_number_of_ticks(box):
    proc = box.run(env={"MONITOR_SECONDS": "300", "MONITOR_INTERVAL": "15"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    running_checks = [
        x for x in box.log()
        if x.startswith("CMD docker inspect -f") and "RestartCount" not in x and x.endswith("acct-app-candidate-r9")
    ]
    assert len(running_checks) == 20


SHELL_HTML = (
    f"<html>{MARKER}\n"
    '<link rel="stylesheet" href="/static/apps/obys/modules/store-assistant-v2.css">\n'
    '<link rel="stylesheet" href="/static/apps/obys/modules/ledger-details.css?v=20261014-r1">\n'
    '<script src="/static/apps/obys/modules/app-config.js"></script>\n'
    '<script src="https://cdn.example.com/static/apps/obys/modules/x.js"></script>\n'
    '<script>fetch("/api/v1/obys/x?v=1")</script></html>\n'
)
SW_JS = 'const CACHE_VERSION = "obys-clock-shell-20261008-r2";\nconst CACHE_PREFIX = "obys-clock-shell-";\n'


def _built_file(box, name):
    with tarfile.open(box.fake / "build.tar") as tf:
        return tf.extractfile(name).read().decode()


def test_build_stamps_release_sha_into_shell_html_and_sw_but_not_the_checkout(box):
    box.commit_release({
        "app/static/apps/obys/index.html": SHELL_HTML,
        "app/static/apps/obys/sw.js": SW_JS,
    })
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    sha8 = box.sha[:8]
    html = _built_file(box, "./app/static/apps/obys/index.html")
    assert f"modules/store-assistant-v2.css?v={sha8}" in html
    assert f"modules/ledger-details.css?v={sha8}" in html and "20261014-r1" not in html
    assert f"modules/app-config.js?v={sha8}" in html
    assert 'cdn.example.com/static/apps/obys/modules/x.js"' in html and "/api/v1/obys/x?v=1" in html
    assert f'const CACHE_VERSION = "obys-clock-shell-{sha8}";' in _built_file(box, "./app/static/apps/obys/sw.js")
    assert 'obys-clock-shell-20261008-r2' not in _built_file(box, "./app/static/apps/obys/sw.js")
    assert (box.repo / "app/static/apps/obys/index.html").read_text() == SHELL_HTML
    res = box.result(proc)
    assert res["assets"] == {"version": sha8, "stamp": "stamped"}


def test_same_release_sha_gives_byte_identical_build_context_files(box):
    box.commit_release({"app/static/apps/obys/index.html": SHELL_HTML, "app/static/apps/obys/sw.js": SW_JS})
    assert box.run().returncode == 0
    first = _built_file(box, "./app/static/apps/obys/index.html"), _built_file(box, "./app/static/apps/obys/sw.js")
    (box.fake / "images").rename(box.fake / "images.old")
    (box.fake / "images").mkdir()
    (box.fake / "cands").write_text(f"acct-app-candidate-r8|true|8111|{R8_IMAGE}|\n")
    (box.fake / "port").write_text("8111\n")
    assert box.run().returncode == 0
    assert (_built_file(box, "./app/static/apps/obys/index.html"), _built_file(box, "./app/static/apps/obys/sw.js")) == first


def test_sw_without_cache_version_line_fails_the_build_closed(box):
    box.commit_release({"app/static/apps/obys/index.html": SHELL_HTML, "app/static/apps/obys/sw.js": "self.x = 1;\n"})
    proc = box.run()
    assert proc.returncode == 6, proc.stdout + proc.stderr
    assert box.mutations() == [] and box.port() == "8111"


def test_edge_purge_runs_right_after_cutover_with_files_only_and_result_records_it(box):
    box.commit_release({"app/static/apps/obys/index.html": SHELL_HTML, "app/static/apps/obys/sw.js": SW_JS})
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    res = box.result(proc)
    assert res["status"] == "switched" and res["edge_purge"]["status"] == "ok"
    log = box.log()
    assert log.index("OP apache_switch") < log.index("OP cf_purge")
    args = (box.fake / "purge.args").read_text().split()
    assert args[0] == "/root/.cloudflare_env"
    urls = [u.replace("\\", "") for u in args[1:]]  # the harness sees the shell-quoted form
    base = "https://fb.newtalk.kr/static/apps/obys"
    assert f"{base}/index.html" in urls and f"{base}/sw.js" in urls
    assert f"{base}/modules/store-assistant-v2.js" not in urls
    for ref in ("store-assistant-v2.css", "ledger-details.css", "app-config.js"):
        assert f"{base}/modules/{ref}" in urls and f"{base}/modules/{ref}?v={box.sha[:8]}" in urls
    assert all(u.startswith("https://fb.newtalk.kr/") for u in urls)
    script = (box.fake / "stdin.cf_purge").read_text()
    assert "purge_everything" not in script
    assert "purge --env-file" in script and not re.search(r"CF_API_KEY\s*=\s*\S", script)
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)


@pytest.mark.parametrize("mode,expected", [("skipped", "skipped"), ("failed", "failed"), ("noresult", "failed")])
def test_purge_problems_are_warnings_and_the_release_still_succeeds(box, mode, expected):
    box.commit_release({"app/static/apps/obys/index.html": SHELL_HTML, "app/static/apps/obys/sw.js": SW_JS})
    proc = box.run(env={"FAKE_PURGE": mode})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    res = box.result(proc)
    assert res["status"] == "switched" and box.port() == "8112"
    assert res["edge_purge"]["status"] == expected
    assert "WARNING: edge purge" in proc.stdout


def test_no_purge_when_the_switch_fails(box):
    proc = box.run(env={"FAKE_APACHE_FAIL": "1"})
    assert proc.returncode == 9
    assert "OP cf_purge" not in box.log()


def test_failed_watch_restores_the_port_and_purges_the_edge_again(box):
    proc = box.run(env={"FAKE_PUB_FAIL_AFTER": "3", "MONITOR_SECONDS": "300"})
    assert proc.returncode == 10, proc.stdout + proc.stderr
    assert box.port() == "8111"
    assert box.log().count("OP cf_purge") == 2


def test_reused_image_is_reported_as_not_stamped_by_this_run(box):
    (box.fake / "images" / f"acct-candidate_{box.sha[:8]}").write_text(f"sha256:builtimg|{box.sha}|{box.sha[:8]}\n")
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.result(proc)["assets"]["stamp"] == "image_reused"


def test_release_already_active_is_a_noop(box):
    (box.fake / "cands").write_text(
        f"acct-app-candidate-r8|true|8111|{R8_IMAGE}|{box.sha}\n"
    )
    (box.fake / "images" / R8_IMAGE.replace(":", "_")).write_text(
        f"{R8_IMAGE}|{box.sha}|{box.sha[:8]}\n"
    )
    proc = box.run(env={"FAKE_ALREADY_ACTIVE": "1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.result(proc)["monitor"]["status"] == "passed"
    assert box.result(proc)["monitor"]["ticks"] == 30
    assert box.result(proc)["status"] == "already_active"
    assert box.builds() == 0 and box.mutations() == []


def test_already_active_release_promotes_restart_policy(box):
    (box.fake / "cands").write_text(f"acct-app-candidate-r8|true|8111|{R8_IMAGE}|{box.sha}\n")
    (box.fake / "images" / R8_IMAGE.replace(":", "_")).write_text(f"{R8_IMAGE}|{box.sha}|{box.sha[:8]}\n")
    (box.fake / "restart.acct-app-candidate-r8").write_text("no\n")
    proc = box.run(env={"FAKE_ALREADY_ACTIVE": "1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.policy("acct-app-candidate-r8") == "unless-stopped"


def test_unexpected_running_image_is_refused(box):
    proc = box.run(env={"FAKE_PREV_IMAGE": "sha256:" + "0" * 64})
    assert proc.returncode == 12
    assert box.builds() == 0 and box.mutations() == []


# ---- rollback -----------------------------------------------------------------------------------
def test_rollback_points_apache_back_at_the_named_container(box):
    (box.fake / "port").write_text("8112\n")
    (box.fake / "cands").write_text(
        f"acct-app-candidate-r8|true|8111|{R8_IMAGE}|\nacct-app-candidate-r9|true|8112|sha256:new|abc\n"
    )
    proc = box.run("rollback", "acct-app-candidate-r8", "88")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.port() == "8111"
    assert box.result(proc)["status"] == "rolled_back"
    assert box.mutations() == []


@pytest.mark.parametrize("already_active", [False, True])
def test_rollback_syncs_only_candidate_restart_policies(box, already_active):
    (box.fake / "port").write_text("8111\n" if already_active else "8112\n")
    (box.fake / "cands").write_text(
        f"acct-app-candidate-r8|true|8111|{R8_IMAGE}|\n"
        "acct-app-candidate-r9|true|8112|sha256:new|abc\n"
        "acct-pg|true|8113|sha256:other|\n"
    )
    (box.fake / "restart.acct-app-candidate-r8").write_text("no\n")
    (box.fake / "restart.acct-app-candidate-r9").write_text("unless-stopped\n")
    proc = box.run("rollback", "acct-app-candidate-r8", "88")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.result(proc)["status"] == ("already_active" if already_active else "rolled_back")
    assert box.policy("acct-app-candidate-r8") == "unless-stopped"
    assert box.policy("acct-app-candidate-r9") == "no"
    assert all("acct-pg" not in line for line in box.log() if line.startswith("CMD docker update"))
    assert "acct-app-candidate-r9|true|" in (box.fake / "cands").read_text()


def test_rollback_refuses_unhealthy_target_and_leaves_apache_alone(box):
    (box.fake / "port").write_text("8112\n")
    (box.fake / "cands").write_text(
        f"acct-app-candidate-r8|true|8111|{R8_IMAGE}|\nacct-app-candidate-r9|true|8112|sha256:new|abc\n"
    )
    proc = box.run("rollback", "acct-app-candidate-r8", "88", env={"FAKE_CAND_UNHEALTHY": "1"})
    assert proc.returncode == 12
    assert box.port() == "8112" and "OP apache_switch" not in box.log()


def test_rollback_only_accepts_candidate_container_names(box):
    proc = box.run("rollback", "newtalk-a", "88")
    assert proc.returncode == 2
    assert box.log() == []


def test_rollback_starts_a_stopped_target_through_the_guard(box):
    (box.fake / "port").write_text("8112\n")
    (box.fake / "cands").write_text(
        f"acct-app-candidate-r8|false|8111|{R8_IMAGE}|\nacct-app-candidate-r9|true|8112|sha256:new|abc\n"
    )
    proc = box.run("rollback", "acct-app-candidate-r8", "88")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.mutations() == ["CMD docker start acct-app-candidate-r8"]
    assert box.port() == "8111"


# ---- guards -------------------------------------------------------------------------------------
@pytest.mark.parametrize("verb,name,rc", [
    ("rm", "acct-app-candidate-r8", 11),
    ("stop", "acct-app-candidate-r8", 11),
    ("rm", "newtalk-a", 11),
    ("rm", "acct-pg", 11),
    ("rm", "shortflow-x", 11),
    ("rm", "acct-app-candidate-r5x", 11),
    ("kill", "acct-app-candidate-r9", 11),
    ("rm", "acct-app-candidate-r9", 0),
])
def test_docker_mutation_guard(box, verb, name, rc):
    args = ["--call", "docker_mut", verb] + (["-f"] if verb == "rm" else []) + [name]
    proc = box.run(*args, env={"ACCT_PREV_CONTAINER": "acct-app-candidate-r8"})
    assert proc.returncode == rc, proc.stdout + proc.stderr
    assert (len(box.mutations()) == 1) == (rc == 0)


def test_docker_mutation_guard_refuses_rm_and_stop_while_the_previous_container_is_unknown(box):
    assert box.run("--call", "docker_mut", "rm", "-f", "acct-app-candidate-r9").returncode == 11
    assert box.run("--call", "docker_mut", "stop", "acct-app-candidate-r9").returncode == 11
    assert box.mutations() == []


# ---- previous container auto-detection ----------------------------------------------------------
def _set_cands(box, *lines):
    (box.fake / "cands").write_text("".join(x + "\n" for x in lines))


def test_autodetect_picks_the_single_running_candidate_on_the_upstream_port(box):
    _set_cands(box, "acct-app-candidate-r35|true|8110|sha256:old|", f"acct-app-candidate-r36|true|8111|{R8_IMAGE}|")
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "previous container auto-detected from apache upstream port 8111: acct-app-candidate-r36" in proc.stdout
    res = box.result(proc)
    assert res["previous"]["container"] == "acct-app-candidate-r36"
    assert res["new"]["container"] == "acct-app-candidate-r37"
    assert res["rollback_command"].endswith("rollback acct-app-candidate-r36 77")
    assert box.mutations() == []


def test_autodetect_with_no_matching_candidate_exits_12_and_lists_candidates(box):
    _set_cands(box, f"acct-app-candidate-r8|true|8200|{R8_IMAGE}|", "acct-app-candidate-r9|false|8111|sha256:n|")
    proc = box.run()
    assert proc.returncode == 12, proc.stdout + proc.stderr
    assert "apache upstream port 8111" in proc.stderr
    assert "acct-app-candidate-r8:8200:true" in proc.stderr and "acct-app-candidate-r9:8111:false" in proc.stderr
    assert "ACCT_PREV_CONTAINER" in proc.stderr
    assert box.builds() == 0 and box.mutations() == [] and box.port() == "8111"


def test_autodetect_with_two_matching_candidates_exits_12(box):
    _set_cands(box, f"acct-app-candidate-r8|true|8111|{R8_IMAGE}|", "acct-app-candidate-r9|true|8111|sha256:n|")
    proc = box.run()
    assert proc.returncode == 12, proc.stdout + proc.stderr
    assert "2 running candidate(s)" in proc.stderr and "ACCT_PREV_CONTAINER" in proc.stderr
    assert box.builds() == 0 and box.mutations() == []


def test_autodetect_ignores_a_stopped_candidate_on_the_upstream_port(box):
    _set_cands(box, f"acct-app-candidate-r8|false|8111|{R8_IMAGE}|")
    proc = box.run()
    assert proc.returncode == 12, proc.stdout + proc.stderr
    assert "0 running candidate(s)" in proc.stderr
    assert box.builds() == 0 and box.mutations() == []


def test_explicit_prev_container_skips_autodetect_and_keeps_the_old_checks(box):
    _set_cands(box, f"acct-app-candidate-r8|true|8111|{R8_IMAGE}|", "acct-app-candidate-r9|true|8112|sha256:n|")
    proc = box.run(env={"ACCT_PREV_CONTAINER": "acct-app-candidate-r9"})
    assert proc.returncode == 12, proc.stdout + proc.stderr
    assert "auto-detected" not in proc.stdout
    assert "is not the port" in proc.stderr
    proc = box.run(env={"ACCT_PREV_CONTAINER": "acct-app-candidate-r8"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "auto-detected" not in proc.stdout
    assert box.result(proc)["previous"]["container"] == "acct-app-candidate-r8"


def test_autodetected_r8_still_gets_the_pinned_r8_image_check(box):
    other = "sha256:" + "0" * 64
    _set_cands(box, f"acct-app-candidate-r8|true|8111|{other}|")
    proc = box.run(env={"FAKE_PREV_IMAGE": other})
    assert proc.returncode == 12, proc.stdout + proc.stderr
    assert "auto-detected" in proc.stdout and "!= expected " + R8_IMAGE in proc.stderr
    assert box.builds() == 0 and box.mutations() == []


def test_autodetect_refuses_when_listed_image_differs_from_inspected_image(box):
    _set_cands(box, "acct-app-candidate-r36|true|8111|sha256:listed|")
    proc = box.run(env={"FAKE_PREV_IMAGE": "sha256:inspected"})
    assert proc.returncode == 12, proc.stdout + proc.stderr
    assert "(container list)" in proc.stderr and box.builds() == 0


@pytest.mark.parametrize("args", [
    ["abc1234", "1"],
    ["z" * 40, "1"],
    ["a" * 40, "bad id;rm"],
])
def test_bad_arguments_exit_2_without_remote_calls(box, args):
    proc = box.run(*args)
    assert proc.returncode == 2
    assert box.log() == []


def test_concurrent_run_is_rejected_by_the_lock(box):
    holder = subprocess.Popen(["timeout", "30", "flock", str(box.tmp / "lock"), "sleep", "20"])
    try:
        for _ in range(50):
            if (box.tmp / "lock").exists():
                break
            subprocess.run(["sleep", "0.1"])
        subprocess.run(["sleep", "0.3"])
        proc = box.run()
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert box.log() == []
    finally:
        holder.kill()
        holder.wait()


# ---- release worktree ---------------------------------------------------------------------------
def test_unpushed_sha_is_rejected(box):
    (box.repo / "app/local_only.py").write_text("x = 1\n")
    git(box.repo, "add", "-A")
    git(box.repo, "commit", "-q", "-m", "local only")
    local = git(box.repo, "rev-parse", "HEAD")
    env = {"AADS_DEPLOY_REPO_DIR": "", "AADS_DEPLOY_SOURCE_REPO": str(box.repo), "ACCT_APP_RELEASE_ROOT": str(box.tmp / "wt")}
    proc = box.run(sha=local, env=env)
    assert proc.returncode == 5, proc.stdout + proc.stderr
    assert "not pushed" in proc.stderr
    assert box.log() == []


def test_release_runs_in_an_isolated_worktree_that_is_removed_afterwards(box):
    wt_root = box.tmp / "wt"
    (box.repo / "app/dirty.py").write_text("dirty = 1\n")  # untracked file in the source checkout stays untouched
    env = {"AADS_DEPLOY_REPO_DIR": "", "AADS_DEPLOY_SOURCE_REPO": str(box.repo), "ACCT_APP_RELEASE_ROOT": str(wt_root)}
    proc = box.run(env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "isolated release worktree" in proc.stdout
    assert list(wt_root.iterdir()) == []
    assert "worktree" not in git(box.repo, "worktree", "list").split("\n")[-1] or len(git(box.repo, "worktree", "list").splitlines()) == 1
    assert (box.repo / "app/dirty.py").read_text() == "dirty = 1\n"


# ---- 인증 DB 마이그레이션 -----------------------------------------------------------------------
def test_auth_migration_is_allowlisted_and_targets_only_the_auth_db(box):
    assert box.run("--call", "migration_allowed", MIG_AUTH).returncode == 0
    assert box.run("--call", "migration_db", MIG_AUTH).stdout.strip() == "obys_auth"
    assert box.run("--call", "migration_db", MIG_GPS).stdout.strip() == "obys"
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    applying = [x for x in box.log() if "psql" in x and "-d obys_auth" in x]
    assert applying, box.log()
    assert not [x for x in box.log() if "psql" in x and "-d obys " in x and "MIGAPPLY" in x]


def test_auth_migration_probe_checks_columns_tables_and_the_open_request_index():
    sql = subprocess.run(
        ["bash", "-c", f'source <(sed -n "/^migration_probe_sql()/,/^}}/p" "{SCRIPT}"); migration_probe_sql {MIG_AUTH}'],
        capture_output=True, text=True, check=True,
    ).stdout
    assert sql.startswith("/*probe*/")
    migration = (ROOT / "migrations" / MIG_AUTH).read_text(encoding="utf-8")
    columns = re.findall(r"ALTER TABLE public\.saas_users ADD COLUMN IF NOT EXISTS (\w+) ", migration)
    assert len(columns) == 3 and "= 3" in sql
    for column in columns:
        assert f"'{column}'" in sql, column
    assert "obys_password_reset_requests" in sql and "obys_password_reset_audit" in sql
    assert "uq_obys_pwreset_open_per_user_tenant_method" in sql
    assert "ALTER TABLE" not in sql and "INSERT INTO" not in sql


def test_real_auth_migration_passes_the_safety_scan_and_has_a_rollback(box):
    path = ROOT / "migrations" / MIG_AUTH
    assert box.run("--call", "migration_scan", str(path)).returncode == 0
    sql = path.read_text(encoding="utf-8")
    assert sql.count("IF NOT EXISTS") >= 8 and "DROP TABLE" not in sql and "DELETE FROM" not in sql
    down = (ROOT / "migrations" / "rollback" / MIG_AUTH.replace(".sql", ".down.sql")).read_text(encoding="utf-8")
    assert down.count("BEGIN;") == 1 and down.count("COMMIT;") == 1


def test_auth_db_equal_to_the_business_db_is_refused_before_any_migration(box):
    proc = box.run(env={"ACCT_AUTH_PG_DB": "obys"})
    assert proc.returncode == 7, proc.stdout + proc.stderr
    assert "must differ" in proc.stderr
    assert "MIGAPPLY" not in "\n".join(box.log()) and box.port() == "8111"


# ---- 전표 source_type 'clobe' 마이그레이션 ----------------------------------------------------------
def _probe_sql(name):
    return subprocess.run(
        ["bash", "-c", f'source <(sed -n "/^migration_probe_sql()/,/^}}/p" "{SCRIPT}"); migration_probe_sql {name}'],
        capture_output=True, text=True, check=True,
    ).stdout


def test_journal_source_clobe_migration_is_allowlisted_last_among_business_migrations_and_targets_the_business_db(box):
    assert box.run("--call", "migration_allowed", MIG_JOURNAL).returncode == 0
    assert box.run("--call", "migration_db", MIG_JOURNAL).stdout.strip() == "obys"
    script = SCRIPT.read_text(encoding="utf-8")
    block = re.search(r"ACCT_MIGRATION_ALLOWLIST=\(\n(.*?)\n\)", script, re.S).group(1).split()
    assert block == [MIG_CORRECTIONS, MIG_SCHEDULES, MIG_GPS, MIG_HRDOC, MIG_CLOBE, MIG_CLOBE_STORE, MIG_JOURNAL, MIG_SELF_ENTRY, MIG_MONTH_CLOSE, MIG_APP_INSTALL]


def test_journal_source_clobe_probe_requires_the_validated_clobe_constraint():
    sql = _probe_sql(MIG_JOURNAL)
    assert sql.startswith("/*probe*/")
    assert "yeoljeong_journal_vouchers_source_type_check" in sql
    assert "pg_get_constraintdef" in sql and "''clobe''" in sql
    assert "convalidated" in sql
    assert "ALTER TABLE" not in sql and "INSERT INTO" not in sql


def test_journal_source_clobe_migration_passes_the_safety_scan(box):
    path = ROOT / "migrations" / MIG_JOURNAL
    assert box.run("--call", "migration_scan", str(path)).returncode == 0
    code = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
    assert "DROP CONSTRAINT IF EXISTS yeoljeong_journal_vouchers_source_type_check" in code
    assert not re.search(r"\bDROP\s+(TABLE|COLUMN|INDEX)\b|\bTRUNCATE\b|\bDELETE\s+FROM\b", code, re.I)


# ---- registry -----------------------------------------------------------------------------------
def test_execution_target_registers_acct_app():
    spec = importlib.util.spec_from_file_location("acct_targets", ROOT / "app/services/deploy_adapters/targets.py")
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules["acct_targets"] = mod
    spec.loader.exec_module(mod)
    target = mod.get_execution_target("ACCT", "app")
    assert target is not None
    assert target.deploy_type == "container_replace" and target.executor == "local"
    assert target.supports_rollback is True and target.timeout_seconds == 1500
    assert target.command == ("bash", "/root/aads/aads-server/scripts/deploy_acct_app_cafe24.sh")
    assert target.route_url == "https://fb.newtalk.kr/health/live"
    assert mod.get_execution_target("ACCT", "fb-cutover").supports_rollback is False


# ---- 상태 디렉터리 루트 차단 ---------------------------------------------------------------------
UNSAFE_PATH_ENVS = {
    "ACCT_APP_RELEASE_ROOT": "WORKTREE_ROOT",
    "ACCT_APP_RESULT_DIR": "RESULT_DIR",
    "ACCT_PG_BACKUP_DIR": "PG_BACKUP_DIR",
    "ACCT_APACHE_BACKUP_DIR": "APACHE_BACKUP_DIR",
    "ACCT_APP_LOCK_FILE": "LOCK",
}
UNSAFE_PATH_VALUES = [
    "", "/", "//", "relative/dir", "./x", "/tmp", "/tmp/", "/root", "/etc", "/usr", "/var", "/home", "/home/",
    "/root/../etc", "/tmp/x/..", "/tmp/./x", "/var/lib/..", "/tmp/a b",
]


@pytest.mark.parametrize("value", UNSAFE_PATH_VALUES)
@pytest.mark.parametrize("name", UNSAFE_PATH_ENVS)
def test_unsafe_state_paths_exit_2_before_any_remote_call_or_mkdir(box, name, value):
    proc = box.run(env={name: value})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert f"unsafe {UNSAFE_PATH_ENVS[name]} " in proc.stderr
    assert box.log() == [] and not (box.tmp / "results").exists() and not (box.tmp / "lock").exists()


def test_home_directory_itself_is_refused_as_a_state_path(box):
    home = box.tmp / "fakehome"
    home.mkdir()
    proc = box.run(env={"HOME": str(home), "ACCT_APP_RELEASE_ROOT": str(home)})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "unsafe WORKTREE_ROOT " in proc.stderr and box.log() == []


def test_unsafe_paths_are_refused_in_rollback_mode_too(box):
    proc = box.run("rollback", "acct-app-candidate-r8", "77", env={"ACCT_APP_RESULT_DIR": "/etc"})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert box.log() == []


def test_default_state_paths_pass_the_guard(box):
    env = {k: v for k, v in box.env.items() if not k.startswith(("ACCT_APP_", "ACCT_PG_", "ACCT_APACHE_"))}
    proc = subprocess.run(
        ["bash", str(box.harness), "--call", "validate_state_paths", "WORKTREE_ROOT", "RESULT_DIR", "PG_BACKUP_DIR", "APACHE_BACKUP_DIR", "LOCK"],
        env=env, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_release_runs_normally_with_a_deep_custom_state_layout(box):
    proc = box.run(env={"ACCT_PG_BACKUP_DIR": "/srv-not-system/x/backups", "ACCT_APACHE_BACKUP_DIR": "/root/fb-cutover-backups"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert box.port() == "8112"


def _symlinked_parent(box):
    real = box.tmp / "real"
    real.mkdir()
    link = box.tmp / "link"
    link.symlink_to(real)
    return real, link


@pytest.mark.parametrize("name", UNSAFE_PATH_ENVS)
def test_existing_symlink_state_paths_exit_2_before_any_remote_call_or_mkdir(box, name):
    real, link = _symlinked_parent(box)
    proc = box.run(env={name: str(link)})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert f"unsafe {UNSAFE_PATH_ENVS[name]} " in proc.stderr and "symbolic link" in proc.stderr
    assert box.log() == [] and list(real.iterdir()) == []


@pytest.mark.parametrize("suffix", ["/state", "/state/", "/a/b/state", "//state", "/", "//"])
@pytest.mark.parametrize("name", UNSAFE_PATH_ENVS)
def test_state_path_below_a_symlinked_parent_exits_2_with_nothing_created(box, name, suffix):
    real, link = _symlinked_parent(box)
    proc = box.run(env={name: f"{link}{suffix}"})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert f"unsafe {UNSAFE_PATH_ENVS[name]} " in proc.stderr and "symbolic link" in proc.stderr
    assert box.log() == [] and list(real.iterdir()) == [] and not (box.tmp / "results").exists()


@pytest.mark.parametrize("name", UNSAFE_PATH_ENVS)
def test_state_path_below_a_dangling_symlink_exits_2_without_creating_the_target(box, name):
    link = box.tmp / "dangling"
    link.symlink_to(box.tmp / "missing")
    proc = box.run(env={name: f"{link}/state"})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert box.log() == [] and not (box.tmp / "missing").exists()


@pytest.mark.parametrize("name", UNSAFE_PATH_ENVS)
def test_state_path_with_a_symlink_in_the_middle_of_real_directories_is_refused(box, name):
    real, link = _symlinked_parent(box)
    outer = box.tmp / "outer"
    outer.mkdir()
    (outer / "hop").symlink_to(real)
    proc = box.run(env={name: f"{outer}/hop/state"})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert box.log() == [] and list(real.iterdir()) == []


def test_symlinked_parent_is_refused_in_rollback_mode_too(box):
    real, link = _symlinked_parent(box)
    proc = box.run("rollback", "acct-app-candidate-r8", "77", env={"ACCT_APP_RESULT_DIR": f"{link}/state"})
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert box.log() == [] and list(real.iterdir()) == []


def test_real_directories_below_a_real_parent_are_not_mistaken_for_symlinks(box):
    real = box.tmp / "real"
    real.mkdir()
    proc = box.run("--call", "unsafe_state_path", f"{real}/state/")
    assert proc.returncode == 1, proc.stdout + proc.stderr


class RemoteScript:
    """Runs R_PG_BACKUP / R_APACHE_SWITCH locally with fake docker, apache2ctl and curl on PATH."""

    def __init__(self, box):
        self.box = box
        self.bin = box.tmp / "fakebin"
        self.bin.mkdir()
        self.calls = box.tmp / "fakebin.calls"
        for name in ("docker", "apache2ctl", "curl"):
            f = self.bin / name
            f.write_text(f'#!/bin/bash\necho "{name} $*" >> "{self.calls}"\n[[ $1 == exec && $* == *pg_dump* ]] && echo dumpdata\nexit 0\n')
            f.chmod(0o755)

    def run(self, var, *args):
        text = subprocess.run(
            ["bash", "-c", f'source "{SCRIPT}"; printf %s "${var}"'], env=self.box.env, capture_output=True, text=True, check=True,
        ).stdout
        assert text.strip()
        env = {**self.box.env, "PATH": f"{self.bin}:{self.box.env['PATH']}"}
        return subprocess.run(["bash", "-s", "--", *map(str, args)], input=text, env=env, capture_output=True, text=True, timeout=30)

    def fake_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []


BACKUP_DIR_CASES = ["{link}", "{link}/", "{link}/state", "{link}/state/", "{link}//state", "{link}/a/b"]


@pytest.mark.parametrize("case", BACKUP_DIR_CASES)
def test_remote_pg_backup_refuses_a_symlinked_backup_dir_or_parent(box, case):
    real, link = _symlinked_parent(box)
    proc = RemoteScript(box)
    out = proc.run("R_PG_BACKUP", "acct-pg", "obys", "obys", case.format(link=link), "pre_x")
    assert out.returncode == 2, out.stdout + out.stderr
    assert "refusing symlinked backup dir" in out.stderr
    assert proc.fake_calls() == [] and list(real.iterdir()) == []


def test_remote_pg_backup_still_writes_the_dump_below_real_directories(box):
    proc = RemoteScript(box)
    target = box.tmp / "backups" / "deeper"
    out = proc.run("R_PG_BACKUP", "acct-pg", "obys", "obys", f"{target}/", "pre_x")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "BACKUP_PATH=" in out.stdout and len(list(target.glob("obys_pre_x_*.dump"))) == 1
    assert any("pg_dump" in c for c in proc.fake_calls())


@pytest.mark.parametrize("case", BACKUP_DIR_CASES)
def test_remote_apache_switch_refuses_a_symlinked_backup_dir_or_parent(box, case):
    real, link = _symlinked_parent(box)
    site = box.tmp / "vhost.conf"
    site.write_text("ProxyPass / http://172.18.0.5:8111/\n")
    proc = RemoteScript(box)
    out = proc.run("R_APACHE_SWITCH", site, "8111", "8112", case.format(link=link), "marker", "fb.example")
    assert out.returncode == 1, out.stdout + out.stderr
    assert "FAIL refusing symlinked backup dir" in out.stdout
    assert proc.fake_calls() == [] and list(real.iterdir()) == []
    assert site.read_text() == "ProxyPass / http://172.18.0.5:8111/\n"


def test_remote_apache_switch_guard_lets_a_real_backup_dir_through(box):
    site = box.tmp / "vhost.conf"
    site.write_text("ProxyPass / http://172.18.0.5:8111/\n")
    bk = box.tmp / "bk" / "deeper"
    out = RemoteScript(box).run("R_APACHE_SWITCH", site, "9999", "8112", f"{bk}/", "marker", "fb.example")
    assert "refusing symlinked" not in out.stdout + out.stderr
    assert "expected port 9999" in out.stdout and len(list(bk.glob("vhost.conf.app-release.*"))) == 1
    assert site.read_text() == "ProxyPass / http://172.18.0.5:8111/\n"


def _stray_dir(box, name):
    d = box.tmp / name
    d.mkdir()
    (d / "keep.txt").write_text("keep\n")
    return d


def _cleanup_wt(box, root, target):
    return subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}"; WORKTREE_ROOT={shlex.quote(str(root))}; SOURCE_REPO={shlex.quote(str(box.repo))}; '
                       f'release_wt={shlex.quote(str(target))}; cleanup_release_wt'],
        capture_output=True, text=True, env=box.env,
    )


def test_cleanup_release_wt_never_rm_rf_s_a_path_outside_the_release_root(box):
    outside = _stray_dir(box, "outside")
    root = box.tmp / "wt"
    root.mkdir()
    proc = _cleanup_wt(box, root, outside)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (outside / "keep.txt").read_text() == "keep\n"
    assert "not removing" in proc.stdout


def test_cleanup_release_wt_does_not_follow_dotdot_out_of_the_release_root(box):
    outside = _stray_dir(box, "outside")
    root = box.tmp / "wt"
    root.mkdir()
    proc = _cleanup_wt(box, root, f"{root}/../outside")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (outside / "keep.txt").exists()


RELEASE_TEMPDIR = "0123456789ab.Ab3Z9x"


def test_cleanup_release_wt_removes_a_mktemp_style_directory_below_the_release_root(box):
    root = box.tmp / "wt"
    target = root / RELEASE_TEMPDIR
    target.mkdir(parents=True)
    (target / "f").write_text("x")
    proc = _cleanup_wt(box, root, target)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not target.exists()


@pytest.mark.parametrize(
    "sub",
    ["inside", "inside/deeper", f"inside/{RELEASE_TEMPDIR}", "0123456789AB.Ab3Z9x", "0123456789ab.Ab3Z9", "0123456789a.Ab3Z9x", "0123456789ab"],
)
def test_cleanup_release_wt_keeps_directories_that_do_not_match_the_mktemp_pattern(box, sub):
    root = box.tmp / "wt"
    target = root / sub
    target.mkdir(parents=True)
    (target / "f").write_text("x")
    proc = _cleanup_wt(box, root, target)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (target / "f").exists() and "not removing" in proc.stdout


def test_cleanup_release_wt_never_removes_through_a_symlink(box):
    outside = _stray_dir(box, "outside")
    root = box.tmp / "wt"
    root.mkdir()
    link = root / RELEASE_TEMPDIR
    link.symlink_to(outside)
    proc = _cleanup_wt(box, root, link)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (outside / "keep.txt").read_text() == "keep\n"


@pytest.mark.parametrize("candidate", ["{root}", "{root}/", "{root}/../outside", "{root}/a/../../outside", "{root}x"])
def test_path_is_under_rejects_the_root_itself_traversal_and_sibling_prefixes(box, candidate):
    root = str(box.tmp / "wt")
    proc = box.run("--call", "path_is_under", candidate.format(root=root), root)
    assert proc.returncode != 0


# ---- 5분 감시 중 중단 신호 ----------------------------------------------------------------------
@pytest.mark.parametrize("tick", ["1", "2"])
def test_term_during_the_watch_restores_the_previous_port_and_exits_143(box, tick):
    proc = box.run(env={"FAKE_TERM_ON_WATCH_TICK": tick})
    assert proc.returncode == 143, proc.stdout + proc.stderr
    assert (box.fake / "watch_ticks").exists()
    assert box.port() == "8111"
    res = box.result(proc)
    assert res["status"] == "failed" and res["recovered_previous_port"] is True
    assert "acct-app-candidate-r8" in box.cands()
    assert all("acct-app-candidate-r8" not in m for m in box.mutations())
    assert box.mutations() == ["CMD docker rm -f acct-app-candidate-r9"]
    assert box.cands() == ["acct-app-candidate-r8"]


def test_term_during_the_watch_leaves_no_worktree_or_build_context(box):
    wt_root, tmpdir = box.tmp / "wt", box.tmp / "tmpdir"
    tmpdir.mkdir()
    env = {"AADS_DEPLOY_REPO_DIR": "", "AADS_DEPLOY_SOURCE_REPO": str(box.repo), "ACCT_APP_RELEASE_ROOT": str(wt_root),
           "TMPDIR": str(tmpdir), "FAKE_TERM_ON_WATCH_TICK": "2"}
    proc = box.run(env=env)
    assert proc.returncode == 143, proc.stdout + proc.stderr
    assert box.port() == "8111"
    assert list(wt_root.iterdir()) == [] and list(tmpdir.iterdir()) == []


# ---- 실패 종료 시 임시 자원 ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "env,rc",
    [
        ({"FAKE_BUILD_FAIL": "1"}, 6),
        ({"FAKE_BACKUP_FAIL": "1"}, 7),
        ({"FAKE_MIG_FAIL": "clobe"}, 7),
        ({"FAKE_START_FAIL": "1"}, 8),
        ({"FAKE_CAND_UNHEALTHY": "1"}, 8),
        ({"FAKE_CAND_NO_MARKER": "1"}, 8),
    ],
    ids=["build", "backup", "migration", "candidate-start", "candidate-unhealthy", "candidate-no-marker"],
)
def test_failed_release_leaves_no_worktree_build_context_or_git_registration(box, env, rc):
    wt_root, tmpdir = box.tmp / "wt", box.tmp / "tmpdir"
    tmpdir.mkdir()
    env = {**env, "AADS_DEPLOY_REPO_DIR": "", "AADS_DEPLOY_SOURCE_REPO": str(box.repo), "ACCT_APP_RELEASE_ROOT": str(wt_root), "TMPDIR": str(tmpdir)}
    proc = box.run(env=env)
    assert proc.returncode == rc, proc.stdout + proc.stderr
    assert "isolated release worktree" in proc.stdout
    assert list(wt_root.iterdir()) == []
    assert list(tmpdir.iterdir()) == []
    assert len(git(box.repo, "worktree", "list").splitlines()) == 1
    assert box.port() == "8111"


def test_build_context_exists_during_the_build_and_is_gone_afterwards(box):
    tmpdir = box.tmp / "tmpdir"
    tmpdir.mkdir()
    proc = box.run(env={"TMPDIR": str(tmpdir), "FAKE_BUILD_FAIL": "1"})
    assert proc.returncode == 6
    assert (box.fake / "build.tar").exists()  # 빌드 단계까지 실제로 도달했다
    assert list(tmpdir.iterdir()) == []


FAKE_DOCKER = r"""#!/bin/bash
case "$1" in
  inspect)
    shift
    fmt=""; [[ ${1:-} == -f ]] && { fmt=$2; shift 2; }
    case $fmt in
      "") exit 1 ;;
      *Config.Env*) printf 'KEEP=1
APP_PORT=8111
' ;;
      *RestartPolicy*) echo unless-stopped ;;
      *Config.User*) echo appuser ;;
      *HostConfig.Memory*) echo 0 ;;
      *Mounts*) : ;;
      *len\ .Config.Entrypoint*) echo 0 ;;
      *Config.Entrypoint*) printf 'uvicorn
app:app
--port
8111
' ;;
      *) echo true ;;
    esac ;;
  run)
    [[ -z ${FAKE_RUN_ARGS:-} ]] || printf '%s\n' "$@" > "$FAKE_RUN_ARGS"
    while [[ $# -gt 0 ]]; do [[ $1 == --env-file ]] && { echo "$2" > "$FAKE_ENVFILE_RECORD"; cp "$2" "$FAKE_ENVFILE_RECORD.content"; }; shift; done
    echo "run failed" >&2; exit 1 ;;
esac
"""


def test_candidate_remote_script_starts_with_restart_no(tmp_path):
    source = SCRIPT.read_text()
    body = source.split("read -r -d '' R_START_CANDIDATE <<'EOS' || true\n", 1)[1].split("\nEOS\n", 1)[0]
    docker = tmp_path / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    record = tmp_path / "args"
    proc = subprocess.run(
        ["bash", "-s", "--", "acct-app-candidate-r9", "acct-app-candidate-r8", "acct-pg", "image", "8112", "8111", "a" * 40, "77"],
        input=body, capture_output=True, text=True,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
             "FAKE_ENVFILE_RECORD": str(tmp_path / "envfile"), "FAKE_RUN_ARGS": str(record)},
    )
    assert proc.returncode == 1
    args = record.read_text().splitlines()
    assert args[args.index("--restart") + 1] == "no"
    assert "unless-stopped" not in args


def _run_start_candidate_body(box, tmp_path, old_port="8111"):
    body = (box.fake / "stdin.start_candidate").read_text()
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    record = tmp_path / "envfile.path"
    proc = subprocess.run(
        ["bash", "-s", "--", "acct-app-candidate-r9", "acct-app-candidate-r8", "acct-pg", "acct-candidate:abcd", "8112", old_port, "a" * 40, "77"],
        input=body, capture_output=True, text=True,
        env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_ENVFILE_RECORD": str(record)},
    )
    return proc, record


@pytest.mark.parametrize("old_port,rc", [("8111", 1), ("9999", 92)], ids=["docker-run-fails", "port-rewrite-fails"])
def test_start_candidate_remote_script_removes_its_envfile_when_it_fails(box, tmp_path, old_port, rc):
    assert box.run().returncode == 0
    proc, record = _run_start_candidate_body(box, tmp_path, old_port)
    assert proc.returncode == rc, proc.stdout + proc.stderr
    if rc == 1:
        envf = Path(record.read_text().strip())
        assert envf.parent == Path("/dev/shm") and envf.name.startswith("acct-app-env.")
        assert "APP_PORT=8112" in Path(str(record) + ".content").read_text()
        assert not envf.exists()


def test_correction_migration_safety_probe_and_business_db_without_release_side_effects():
    # Extract pure shell functions: no release harness, git writes, or remote commands.
    script = SCRIPT.read_text()
    functions = '\n'.join(re.search(r'^' + name + r'\(\).*?^}', script, re.M | re.S).group(0)
                          for name in ('migration_allowed', 'migration_db', 'migration_scan', 'migration_probe_sql'))
    arrays = '\n'.join(re.search(r'^' + name + r'=\(.*?^\)', script, re.M | re.S).group(0)
                       for name in ('ACCT_MIGRATION_ALLOWLIST', 'ACCT_AUTH_MIGRATION_ALLOWLIST'))
    command = arrays + '\n' + functions + '\nPG_DB=obys\nAUTH_PG_DB=obys_auth\n' + '''
set -e
migration_allowed "$1"
[[ $(migration_db "$1") == obys ]]
migration_scan "$2"
migration_probe_sql "$1"
'''
    result = subprocess.run(['bash','-c',command,'test',MIG_CORRECTIONS,str(ROOT/'migrations'/MIG_CORRECTIONS)],capture_output=True,text=True)
    assert result.returncode == 0, result.stderr
    assert 'idx_obys_correction_pending' in result.stdout
    assert 'has_table_privilege' in result.stdout


def _pure_migration_check(name):
    script = SCRIPT.read_text()
    functions = '\n'.join(re.search(r'^' + fn + r'\(\).*?^}', script, re.M | re.S).group(0)
                          for fn in ('migration_allowed', 'migration_db', 'migration_scan', 'migration_probe_sql'))
    arrays = '\n'.join(re.search(r'^' + arr + r'=\(.*?^\)', script, re.M | re.S).group(0)
                       for arr in ('ACCT_MIGRATION_ALLOWLIST', 'ACCT_AUTH_MIGRATION_ALLOWLIST'))
    command = arrays + '\n' + functions + '\nPG_DB=obys\nAUTH_PG_DB=obys_auth\n' + """
set -e
migration_allowed "$1"
[[ $(migration_db "$1") == obys ]]
migration_scan "$2"
migration_probe_sql "$1"
"""
    return subprocess.run(['bash', '-c', command, 'test', name, str(ROOT / 'migrations' / name)],
                          capture_output=True, text=True)


@pytest.mark.parametrize("name,needle", [
    (MIG_SELF_ENTRY, "idx_obys_correction_new_entry_pending"),
    (MIG_MONTH_CLOSE, "idx_obys_month_close_confirmed"),
    (MIG_APP_INSTALL, "has_table_privilege('acct_business_runtime_r5','public.obys_app_install_status'"),
])
def test_20261105_obys_migrations_are_allowlisted_scanned_and_probed_on_business_db(name, needle):
    result = _pure_migration_check(name)
    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.startswith("/*probe*/") and needle in result.stdout


def test_scan_allows_drop_not_null_but_still_rejects_other_drops(tmp_path):
    scan = re.search(r'^migration_scan\(\).*?^}', SCRIPT.read_text(), re.M | re.S).group(0)
    ok = tmp_path / "ok.sql"
    ok.write_text("BEGIN;\nALTER TABLE t ALTER COLUMN record_id DROP NOT NULL;\nCOMMIT;\n")
    bad = tmp_path / "bad.sql"
    bad.write_text("BEGIN;\nALTER TABLE t ALTER COLUMN record_id DROP NOT NULL;\nALTER TABLE t DROP COLUMN x;\nCOMMIT;\n")
    assert subprocess.run(['bash', '-c', scan + '\nmigration_scan "$1"', 'x', str(ok)]).returncode == 0
    res = subprocess.run(['bash', '-c', scan + '\nmigration_scan "$1"', 'x', str(bad)], capture_output=True, text=True)
    assert res.returncode != 0 and "DROP" in res.stdout


# ---- stopped candidate prune / port pool -------------------------------------------------------
def _cand_line(n, running, port=None):
    return f"acct-app-candidate-r{n}|{'true' if running else 'false'}|{port or 8100 + n % 80}|img|"


def test_prune_targets_keep_five_highest_stopped_and_never_running_new_or_prev(box):
    lines = [_cand_line(n, False) for n in range(1, 11)]
    lines += [_cand_line(20, True), _cand_line(21, True), _cand_line(22, True)]
    # NEW and PREV are running in practice; a stopped PREV must still be spared
    lines.append(_cand_line(0, False))
    p = box.run("--call", "prune_targets", "5", "acct-app-candidate-r22", "acct-app-candidate-r0", *lines)
    assert p.returncode == 0, p.stderr
    got = p.stdout.split()
    assert got == [f"acct-app-candidate-r{n}" for n in (5, 4, 3, 2, 1)]
    assert not {"acct-app-candidate-r20", "acct-app-candidate-r21", "acct-app-candidate-r22", "acct-app-candidate-r0"} & set(got)


def test_success_path_prunes_stopped_candidates_without_force_and_keeps_running(box):
    cands = "".join(_cand_line(n, False, 8120 + n) + "\n" for n in range(1, 8))
    with open(box.fake / "cands", "a") as f:
        f.write(cands)
    p = box.run()
    assert p.returncode == 0, p.stdout + p.stderr
    assert "stopped-candidate prune: removed 2" in p.stdout
    rm = [x for x in box.log() if x.startswith("CMD docker rm")]
    assert len(rm) == 2 and all(" -f" not in x for x in rm)
    left = box.cands()
    assert "acct-app-candidate-r8" in left and len(left) == 5 + 1 + 1


def test_prune_not_called_when_release_fails(box):
    with open(box.fake / "cands", "a") as f:
        f.write("".join(_cand_line(n, False, 8120 + n) + "\n" for n in range(1, 8)))
    p = box.run(env={"FAKE_PUB_FAIL_AFTER": "0", "FAKE_CAND_UNHEALTHY": "1"})
    assert p.returncode != 0
    assert "stopped-candidate prune" not in p.stdout
    assert not [x for x in box.log() if x.startswith("CMD docker rm") and "r1" in x.split()[-1][-3:]]


def test_prune_stopped_candidates_double_check_refuses_unowned_and_prev_containers(box):
    cmd = f'''
set -- --call
source "{box.harness}"
RUN_ID=1
PREV_CONTAINER="acct-app-candidate-r8"
NEW_CONTAINER="acct-app-candidate-r9"
prune_targets() {{
    echo "unrelated-container"
    echo "acct-app-candidate-r8"
    echo "acct-app-candidate-r9"
    echo "acct-app-candidate-r1"
}}
prune_stopped_candidates
'''
    p = subprocess.run(["bash", "-c", cmd], env=box.env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert "WARNING: stopped-candidate prune refusing unowned candidate name: unrelated-container" in p.stdout
    assert "WARNING: stopped-candidate prune refusing previous or new container: acct-app-candidate-r8" in p.stdout
    assert "WARNING: stopped-candidate prune refusing previous or new container: acct-app-candidate-r9" in p.stdout
    rm_calls = [x for x in box.log() if x.startswith("CMD docker rm")]
    assert "CMD docker rm unrelated-container" not in rm_calls
    assert "CMD docker rm acct-app-candidate-r8" not in rm_calls
    assert "CMD docker rm acct-app-candidate-r9" not in rm_calls
    assert rm_calls == ["CMD docker rm acct-app-candidate-r1"]


def test_no_free_port_exits_8_and_reports_stopped_count(box):
    with open(box.fake / "cands", "w") as f:
        f.write(f"acct-app-candidate-r1|true|8111|{R8_IMAGE}|\n")
        for i, port in enumerate(range(8112, 8200)):
            f.write(f"acct-app-candidate-r{i + 2}|{'false' if i % 4 else 'true'}|{port}|img|\n")
    p = box.run()
    assert p.returncode == 8, p.stdout + p.stderr
    assert "정지 candidate 66개가 포트를 점유 — 정리 필요" in p.stderr
    assert "running=" in p.stderr
    assert box.builds() == 0


def test_few_free_ports_only_warns(box):
    with open(box.fake / "cands", "w") as f:
        f.write(f"acct-app-candidate-r1|true|8111|{R8_IMAGE}|\n")
        for i, port in enumerate(range(8112, 8195)):
            f.write(f"acct-app-candidate-r{i + 2}|false|{port}|img|\n")
    p = subprocess.run(["bash", "-c", f'source "{SCRIPT}"; OLD_PORT=8111; CAND_LINES=(); while IFS= read -r l; do CAND_LINES+=("$l"); done < "{box.fake}/cands"; RUN_ID=1; check_port_pool'],
                       capture_output=True, text=True)
    assert p.returncode == 0 and "WARNING: only 5 candidate ports left" in p.stdout
