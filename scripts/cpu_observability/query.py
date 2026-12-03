#!/usr/bin/env python3
"""Bounded, read-only CPU inspection; explicit incident/action files are private."""
import argparse
import collections
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

SCHEMA_VERSION = 1
LOG_DIR = Path('/var/log/go100/cpu-observability')
STATE_DIR = Path('/var/lib/go100/cpu-observability')
CRITICAL_UNITS = ['go100.service', 'go100-kiwoom-realtime-capacity-manager.service',
    'go100-kiwoom-scalping.service', 'go100-background.service', 'go100-card119.service',
    'go100-mtf-materializer.service', 'go100-mtf-mirror.service', 'postgresql@16-main.service']
CPU_UNITS = ['go100-cpu-observer.service', 'go100-observability.slice', 'cron.service',
    'pgbouncer.service', 'go100-research.slice', 'go100-research-guard.service']
FILE_RE = re.compile(r'^(samples|events)-(\d{4}-\d{2}-\d{2})(?:-\d{4,8})?\.jsonl$')

def now():
    return dt.datetime.now(dt.timezone.utc)

def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        v = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        return v.astimezone(dt.timezone.utc) if v.tzinfo else None
    except ValueError:
        return None

def read_json(path, limit=2*1024*1024):
    p = Path(path)
    if p.is_symlink():
        raise ValueError('symlink_input_rejected')
    with p.open('rb') as f:
        raw = f.read(limit+1)
    if len(raw) > limit:
        raise ValueError('input_size_limit')
    return json.loads(raw)

def atomic_json(path, obj):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.cpu-query-', dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
            f.write('\n'); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def snapshot(state_dir=STATE_DIR):
    try:
        sample = read_json(state_dir/'latest.json')
        stamp = timestamp(sample.get('timestamp_utc'))
        age = (now()-stamp).total_seconds() if stamp else None
        interval = sample.get('interval_s', 10)
        return {'status': 'fresh' if age is not None and -5 <= age <= max(35, 3*interval) else 'stale',
                'checked_at_utc': now().isoformat(), 'sample_age_s': age, 'sample': sample}
    except (OSError, ValueError, TypeError) as e:
        return {'status':'unavailable','checked_at_utc':now().isoformat(),'error':type(e).__name__}

def history(minutes=30, log_dir=LOG_DIR, byte_budget=16*1024*1024):
    cutoff = now()-dt.timedelta(minutes=minutes)
    started = time.monotonic()
    records, samples, events, errors, used = [], [], [], [], 0
    paths=[]
    if log_dir.is_dir():
        for p in log_dir.iterdir():
            m=FILE_RE.fullmatch(p.name)
            if not m or p.is_symlink() or not p.is_file():
                continue
            if m[2] < (cutoff-dt.timedelta(days=1)).date().isoformat():
                continue
            paths.append(p)
    paths.sort(key=lambda p:(FILE_RE.fullmatch(p.name)[2], p.stat().st_mtime_ns), reverse=True)
    limited=len(paths)>64
    for p in paths[:64]:
        if used >= byte_budget or time.monotonic()-started > 4:
            limited=True; break
        try:
            size=p.stat().st_size
            take=min(size,byte_budget-used,4*1024*1024)
            with p.open('rb') as f:
                offset=max(0,size-take);f.seek(offset);raw=f.read(take)
            used+=len(raw)
            lines=raw.splitlines()
            if offset:
                lines=lines[1:];limited=True
            if len(lines)>2400:
                limited=True
            for line in lines[-2400:]:
                if len(line)>512*1024:
                    errors.append('oversized_record');continue
                try:r=json.loads(line)
                except ValueError:errors.append('partial_or_invalid_record');continue
                if not isinstance(r,dict):continue
                stamp=timestamp(r.get('timestamp_utc'))
                if stamp and cutoff <= stamp <= now()+dt.timedelta(seconds=5):
                    records.append(r)
        except OSError as e:
            errors.append(type(e).__name__)
    records.sort(key=lambda r:r.get('timestamp_utc',''))
    samples=[r for r in records if r.get('type')=='sample']
    events=[r for r in records if r.get('type')=='event']
    valid=[r['cpu']['execution_pct'] for r in samples if r.get('cpu',{}).get('valid') and isinstance(r.get('cpu',{}).get('execution_pct'),(float,int))]
    kinds=collections.defaultdict(lambda:{'observations':0,'max_one_logical_cpu_pct':0,'cpu_seconds':0})
    for r in samples:
        for p in r.get('top_processes',[]):
            name=p.get('job_kind') or p.get('process_family') or 'unknown'
            k=kinds[name];k['observations']+=1
            pct=p.get('cpu_one_logical_pct',0) or 0
            k['max_one_logical_cpu_pct']=max(k['max_one_logical_cpu_pct'],pct)
            k['cpu_seconds']+=pct/100*(r.get('observed_interval_s',0) or 0)
    return {'status':'bounded_partial' if limited else 'ok','requested_minutes':minutes,'checked_at_utc':now().isoformat(),
        'coverage':{'samples':len(samples),'valid_cpu_samples':len(valid),'invalid_cpu_samples':len(samples)-len(valid),
          'first_sample_utc':samples[0].get('timestamp_utc') if samples else None,'last_sample_utc':samples[-1].get('timestamp_utc') if samples else None,
          'bytes_read':used,'error_counts':dict(collections.Counter(errors))},
        'execution_cpu_summary':{'min':min(valid) if valid else None,'mean':sum(valid)/len(valid) if valid else None,'max':max(valid) if valid else None,
          'physical_host_capacity_verified':False},
        'top_observed_jobs':sorted((dict(job_kind=k,**v) for k,v in kinds.items()),key=lambda r:r['cpu_seconds'],reverse=True)[:20],
        'job_attribution_caveat':'Top-20-only CPU observations omit other, exited and between-sample processes; these are observed CPU seconds, not complete job totals. Unclassified Python jobs remain unknown.',
        'events':events[-100:],'recent_samples':samples[-6:]}

def bounded_command(args, timeout=4, limit=8*1024*1024):
    try:
        p=subprocess.run(args,capture_output=True,timeout=timeout)
        if len(p.stdout)>limit:
            return {'status':'output_limit','returncode':p.returncode},b''
        return {'status':'ok' if p.returncode==0 else 'command_failed','returncode':p.returncode},p.stdout
    except (OSError,subprocess.TimeoutExpired) as e:
        return {'status':type(e).__name__},b''

def unit_metadata():
    names=set(CRITICAL_UNITS+CPU_UNITS)
    snap=snapshot()
    for row in snap.get('sample',{}).get('cgroups',[]):
        leaf=row.get('path','').rsplit('/',1)[-1]
        if re.fullmatch(r'[A-Za-z0-9_.@:-]{1,160}\.service',leaf):names.add(leaf)
    status,raw=bounded_command(['systemctl','show',*sorted(names)[:64],
      '--property=Id,LoadState,ActiveState,SubState,MainPID,ExecMainStartTimestamp,ExecMainStatus,Result,ControlGroup,CPUQuotaPerSecUSec,CPUWeight,MemoryCurrent,NRestarts'])
    rows=[]
    for block in raw.decode(errors='replace').strip().split('\n\n'):
        r=dict(x.split('=',1) for x in block.splitlines() if '=' in x)
        if r:rows.append(r)
    return dict(status,units=rows)

def journal_summary(minutes):
    result=[]
    for name in ['go100-background.service','pgbouncer.service','go100-intraday-minute-gap-heal.service','go100-cpu-observer.service']:
        st,raw=bounded_command(['journalctl','-u',name,'--since',str(minutes)+' min ago','-n','100','--output=json','--no-pager'],timeout=3,limit=1024*1024)
        counts=collections.Counter();times=[]
        for line in raw.splitlines():
            try:r=json.loads(line)
            except ValueError:continue
            msg=r.get('MESSAGE','')
            if not isinstance(msg,str):continue
            lo=msg.lower()
            counts['returned_messages']+=1
            for label in ['error','failed','timeout','retry','login','deferred','partial','generation_sql_slot_busy']:
                if label in lo:counts[label]+=1
            t=r.get('__REALTIME_TIMESTAMP')
            if isinstance(t,str) and t.isdigit():times.append(int(t))
        result.append({'unit':name,'query_status':st,'bounded_limit':100,'counts':dict(counts),
            'first_message_epoch_us':min(times) if times else None,'last_message_epoch_us':max(times) if times else None,
            'raw_messages_stored':False,'rate_from_truncated_window_valid':False})
    return result

PG_SQL="""BEGIN READ ONLY; SET LOCAL statement_timeout='1500ms'; SET LOCAL lock_timeout='100ms';
SET LOCAL max_parallel_workers_per_gather=0;
SELECT json_build_object('sample_time_utc',clock_timestamp(),'postmaster_start',pg_postmaster_start_time(),
'sessions',(SELECT coalesce(json_agg(x),'[]'::json) FROM
(SELECT pid,md5(application_name) AS application_hash,backend_type,state,wait_event_type,wait_event,
round(extract(epoch from clock_timestamp()-query_start)::numeric,3) AS query_age_s,
round(extract(epoch from clock_timestamp()-xact_start)::numeric,3) AS transaction_age_s,
md5(query) AS query_hash,pg_blocking_pids(pid) AS blockers
FROM pg_stat_activity WHERE pid<>pg_backend_pid()
ORDER BY (state='active') DESC,query_start NULLS LAST LIMIT 60) x)); COMMIT;"""

def pg_metadata():
    try:policy=read_json(STATE_DIR/'policy.json')
    except (OSError,ValueError):policy={}
    db=policy.get('primary_database',{})
    if db.get('local_peer_verified') is not True or db.get('port')!=5432:
        return {'status':'local_primary_not_qualified','user_table_writes':0,'archive_tunnel_queried':False}
    if os.geteuid()!=0:
        return {'status':'requires_existing_local_peer_access','user_table_writes':0}
    st,raw=bounded_command(['runuser','-u','postgres','--','psql','-X','--no-psqlrc','-q','-t','-A','-v','ON_ERROR_STOP=1','-p','5432','-d','postgres','-c',PG_SQL],timeout=4,limit=128*1024)
    if st['status']=='ok':
        try:return {'status':'ok','direct_port':5432,'archive_tunnel_queried':False,'user_table_writes':0,'metadata':json.loads(raw)}
        except ValueError:st={'status':'metadata_parse_failed'}
    return dict(st,user_table_writes=0,query_text_exported=False)

def status(state_dir=STATE_DIR,log_dir=LOG_DIR):
    snap=snapshot(state_dir)
    try:policy=read_json(state_dir/'policy.json')
    except (OSError,ValueError):policy=None
    files=[]
    if log_dir.is_dir():
        for p in log_dir.iterdir():
            if FILE_RE.fullmatch(p.name) and p.is_file() and not p.is_symlink():
                s=p.stat();files.append({'name':p.name,'bytes':s.st_size,'mtime_utc':dt.datetime.fromtimestamp(s.st_mtime,dt.timezone.utc).isoformat()})
    return {'status':snap['status'],'snapshot_age_s':snap.get('sample_age_s'),'policy':policy,
            'managed_file_count':len(files),'managed_bytes':sum(p['bytes'] for p in files),'latest_files':sorted(files,key=lambda r:r['mtime_utc'],reverse=True)[:8],
            'units':unit_metadata(),'checked_at_utc':now().isoformat()}

def incident(minutes=30,with_db=False,state_dir=STATE_DIR,log_dir=LOG_DIR):
    obj={'schema_version':1,'type':'incident','incident_id':now().strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8],
      'timestamp_utc':now().isoformat(),'snapshot':snapshot(state_dir),'history':history(minutes,log_dir),
      'units':unit_metadata(),'journal_summary':journal_summary(min(minutes,30)),
      'database':pg_metadata() if with_db else {'status':'not_requested'},
      'mutations':{'signals':0,'service_restarts':0,'cpu_quota_changes':0,'broker_calls':0,'user_table_writes':0},
      'privacy':{'command_lines_stored':False,'environment_stored':False,'sql_text_stored':False,'journal_messages_stored':False}}
    directory=state_dir/'incidents';directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    path=directory/('incident-'+obj['incident_id']+'.json')
    atomic_json(path,obj)
    atomic_json(state_dir/'latest-incident.json',{'incident_id':obj['incident_id'],'timestamp_utc':obj['timestamp_utc'],'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()})
    old=sorted((p for p in directory.iterdir() if re.fullmatch(r'incident-\d{8}T\d{6}Z-[0-9a-f]{8}\.json',p.name) and p.is_file() and not p.is_symlink()),key=lambda p:p.stat().st_mtime,reverse=True)
    cutoff=(now()-dt.timedelta(days=7)).timestamp()
    total=0
    for idx,p in enumerate(old):
        st=p.stat();total+=st.st_size
        if idx>=20 or st.st_mtime<cutoff or total>64*1024*1024:
            if p!=path:p.unlink()
    return {'status':'incident_saved','incident_id':obj['incident_id'],'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
      'snapshot_status':obj['snapshot']['status'],'cpu_valid':obj['snapshot'].get('sample',{}).get('cpu',{}).get('valid'),
      'database_status':obj['database'].get('status'),'operating_mutations':0}

def record_action(args):
    if not re.fullmatch(r'\d{8}T\d{6}Z-[0-9a-f]{8}',args.incident_id):raise ValueError('invalid_incident_id')
    if args.reference_sha and not re.fullmatch(r'[0-9a-f]{64}',args.reference_sha):raise ValueError('invalid_reference_sha')
    incident_path=STATE_DIR/'incidents'/('incident-'+args.incident_id+'.json')
    if not incident_path.is_file() or incident_path.is_symlink():raise ValueError('incident_not_found')
    obj={'schema_version':1,'type':'action','timestamp_utc':now().isoformat(),'incident_id':args.incident_id,
        'category':args.category,'result':args.result,'reference_sha256':args.reference_sha,
        'performed_by_this_command':False,'note':'Operator-supplied action metadata; independent evidence is required.'}
    dest=STATE_DIR/'actions'/('action-'+now().strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]+'.json')
    atomic_json(dest,obj)
    directory=dest.parent
    own=sorted((p for p in directory.iterdir() if re.fullmatch(r'action-\d{8}T\d{6}Z-[0-9a-f]{8}\.json',p.name) and p.is_file() and not p.is_symlink()),key=lambda p:p.stat().st_mtime,reverse=True)
    cutoff=(now()-dt.timedelta(days=7)).timestamp()
    total=0
    for idx,p in enumerate(own):
        st=p.stat();total+=st.st_size
        if idx>=256 or st.st_mtime<cutoff or total>4*1024*1024:
            if p!=dest:p.unlink()
    return {'status':'action_recorded','path':str(dest),'record':obj}

def main(argv=None):
    p=argparse.ArgumentParser(description='Shared server CPU diagnostic entrypoint: snapshot/status/history/incident/record-action')
    sub=p.add_subparsers(dest='command',required=True)
    sub.add_parser('snapshot');sub.add_parser('status')
    h=sub.add_parser('history');h.add_argument('--minutes',type=int,default=30,choices=range(1,1441),metavar='1..1440')
    i=sub.add_parser('incident');i.add_argument('--minutes',type=int,default=30,choices=range(1,1441),metavar='1..1440');i.add_argument('--with-db',action='store_true')
    a=sub.add_parser('record-action');a.add_argument('--incident-id',required=True)
    a.add_argument('--category',required=True,choices=['observed','caller_attributed','noncritical_isolated','rate_limited','singleflight_fixed','rolled_back','owner_escalated','verified'])
    a.add_argument('--result',required=True,choices=['pending','applied','improved','unchanged','regressed','blocked'])
    a.add_argument('--reference-sha',default=None)
    args=p.parse_args(argv)
    try:
        if args.command=='snapshot':obj=snapshot()
        elif args.command=='status':obj=status()
        elif args.command=='history':obj=history(args.minutes)
        elif args.command=='incident':obj=incident(args.minutes,args.with_db)
        else:obj=record_action(args)
        print(json.dumps(obj,ensure_ascii=False,indent=2))
        return 2 if obj.get('status') in ['stale','unavailable'] else 0
    except (OSError,ValueError,TypeError) as e:
        print(json.dumps({'status':'error','error':type(e).__name__,'operating_mutations':0}))
        return 2

if __name__=='__main__':sys.exit(main())
