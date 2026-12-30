"""One locked cloud cycle. Run under the existing private cloud publisher account."""
from pathlib import Path
from types import SimpleNamespace
import os,sys,json,re,sqlite3,subprocess as sp,contextlib,argparse,datetime
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
import memory_policy as policy
import cloud_collect as collect
from cloud_collect import check,local,atomic,encode,Hold,sha
GET="""SELECT version,encode(convert_to(rules::text,'UTF8'),'hex') FROM am_policy.versions
WHERE current_user='am_writer' AND current_database()='agent_memory'
AND NOT has_any_column_privilege(current_user,'am_policy.versions','INSERT,UPDATE')
AND NOT has_table_privilege(current_user,'am_policy.versions','DELETE,TRUNCATE')
AND NOT has_schema_privilege(current_user,'am_policy','CREATE')
ORDER BY version DESC LIMIT 1"""


def cmd(argv,env,folder,step,timeout):
    p=sp.run([str(t) for t in argv],cwd=folder,env=env,capture_output=True,stdin=sp.DEVNULL,timeout=timeout)
    check(p.returncode==0,step)
    return p.stdout.decode('utf-8').strip()


def projection(buf, tid, label):
    events = [json.loads(line) for line in buf.splitlines()]
    check(events[0]['type'] == 'session_meta' and events[0]['payload']['id'] == tid,
          'invalid_source_id', tid)
    rows = []
    for i, event in enumerate(events[1:]):
        msg = event['payload']
        check(event['type'] == 'response_item' and msg['type'] == 'message'
              and msg['role'] in ('user','assistant') and len(msg['content']) == 1,
              'invalid_projection', tid)
        text = msg['content'][0]['text']
        rows.append([i, msg['role'], sha(text.encode()), collect.epoch(event['timestamp'])])
    check(rows and re.fullmatch('[a-zA-Z0-9_]{2,60}',label), 'project_mismatch', tid)
    return dict(project=label, start=collect.epoch(events[0]['timestamp']), rows=rows)


def legacy_index(config, tid, home):
    check(getattr(config,'legacy_staged_file',None) and getattr(config,'legacy_staged_sha256',None),
          'legacy_baseline_required')
    path = local(config.legacy_staged_file)
    check(not path.is_relative_to(home), 'legacy_profile_overlap')
    buf = path.read_bytes()
    check(sha(buf) == config.legacy_staged_sha256, 'legacy_changed', tid)
    return projection(buf, tid, 'project_b')


def local_index(avdir, sessions, state):
    ix = json.loads(local(state/'index.json').read_bytes())
    check((ix['rules_version'],ix['rules_sha256']) == (policy.VERSION,policy.DIGEST), 'wrong_rule_revision')
    expected = ix['sources']
    check(expected and all(collect.uid(k) for k in expected), 'no_approved_sources')
    result = {}
    with contextlib.closing(sqlite3.connect(local(avdir/'sessions.db').as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('pragma query_only=1')
        db.execute('begin')
        actual = dict(db.execute("select id,project from sessions"))
        check(set(actual) == {'codex:'+tid for tid in expected}, 'unexpected_or_missing_session')
        check(not db.execute('select 1 from tool_calls limit 1').fetchone(), 'unexpected_tools')
        check(not db.execute("""select 1 from messages where has_tool_use or has_thinking or is_system
                             or coalesce(thinking_text,'')<>'' or session_id not in (select id from sessions)
                             limit 1""").fetchone(), 'non_dialogue')
        for tid, entry in sorted(expected.items()):
            sid = 'codex:'+tid
            label = entry['project'].replace('-','_')
            check(actual[sid] == label, 'project_mismatch', tid)
            f = local(sessions/entry['file'])
            check(f.is_relative_to(sessions) and len(f.relative_to(sessions).parts)==4, 'projection_path')
            buf = f.read_bytes()
            check(sha(buf)==entry['sha256'], 'projection_changed',tid)
            item = projection(buf,tid,label)
            rows = [[i,role,sha(text.encode()),collect.epoch(ts)] for i,role,text,ts in db.execute(
                'select ordinal,role,content,timestamp from messages where session_id=? order by ordinal',(sid,))]
            check(len(rows)==entry['messages'] and rows==item['rows'], 'transcript_diff',tid)
            agent,start,end,deleted = db.execute(
                'select agent,started_at,ended_at,deleted_at from sessions where id=?',(sid,)).fetchone()
            check(agent=='codex' and deleted is None and collect.epoch(start)==item['start']
                  and collect.epoch(end)==rows[-1][-1], 'session_diff',tid)
            item['boundaries'] = entry.get('boundaries', [len(rows)])
            result[sid] = item
    return result


def remote_query(expected, machine):
    # All interpolated identifiers have constrained ASCII alphabets. No transcript leaves via psql.
    check(re.fullmatch('[a-zA-Z0-9_.-]{1,100}', machine), 'invalid_endpoint')
    check(all(s.startswith('codex:') and collect.uid(s[6:]) for s in expected), 'invalid_source_id')
    labels = sorted({item['project'] for item in expected.values()})
    check(all(re.fullmatch('[a-zA-Z0-9_]{2,60}',x) for x in labels), 'project_mismatch')
    ids = ','.join("'"+s+"'" for s in sorted(expected))
    projects = ','.join("'"+x+"'" for x in labels)
    return f"""SELECT json_build_array(s.id,s.project,s.machine,s.agent,
        s.deleted_at IS NOT NULL OR s.source_deleted_at IS NOT NULL,
        extract(epoch from s.started_at)*1000,extract(epoch from s.ended_at)*1000,s.message_count,
        (SELECT json_agg(json_build_array(m.ordinal,m.role,
          CASE WHEN NOT (m.has_thinking OR m.has_tool_use OR m.is_system) AND m.thinking_text=''
               THEN encode(sha256(convert_to(m.content,'UTF8')),'hex') END,
          extract(epoch from m.timestamp)*1000) ORDER BY m.ordinal)
         FROM agentsview.messages m WHERE m.session_id=s.id))
        FROM agentsview.sessions s WHERE s.id IN ({ids})
        OR (s.machine='{machine}' AND s.project IN ({projects}))"""


def remote_delta(query, expected, machine, protected, previous=None):
    previous = previous or {}
    remaining = set(expected)
    changed = set()
    for line in query(remote_query(expected,machine)).splitlines():
        sid,label,origin,agent,deleted,start,end,n,rows = json.loads(line)
        check(sid in remaining, 'unexpected_remote_session')
        remaining.remove(sid)
        item = expected[sid]
        check(label==item['project'] and origin==machine and agent=='codex' and deleted is False
              and start==item['start'] and rows and len(rows)==n and end==rows[-1][-1]
              and rows==item['rows'][:n], 'remote_conflict',sid)
        check(n >= previous.get(sid,0), 'remote_regression',sid)
        if n != len(item['rows']):
            check(sid not in protected and n in item['boundaries'], 'remote_conflict',sid)
            changed.add(sid)
    check(not remaining.intersection(protected), 'protected_remote_missing')
    check(not remaining.intersection(previous), 'remote_regression')
    return remaining | changed


def collect_local(config, paths, cache, entry, base, mode):
    source, sessions, projects, state = paths
    args = [sys.executable, '-I', '-B', HERE/'cloud_collect.py',
            '--source', source, '--sessions', sessions, '--projects', projects, '--state', state,
            '--map', config.project_map, '--rules', cache,
            '--skip-id', config.legacy_staged_id, '--skip-id', config.legacy_native_id]
    if mode == 'preview':
        args.append('--dry-run')
    p = sp.run(args, stdin=sp.DEVNULL, capture_output=True, env=base, cwd=state, timeout=420)
    if p.returncode:
        try:
            info = json.loads(p.stderr)
            code = info.get('hold', 'collect_failed')
            suffix = info.get('thread_suffix')
        except (ValueError, AttributeError):
            code, suffix = 'collect_failed', None
        raise Hold(code if re.fullmatch('[a-z_]{1,80}',code) else 'collect_failed',
                   suffix if suffix and re.fullmatch('[0-9a-f]{8}',suffix) else None)
    result = json.loads(p.stdout)
    check(result['rules_sha256']==entry['sha256'] and result['rules_version']==entry['version'],
          'different_policy')
    return result


def cycle(config, mode):
    c = SimpleNamespace(**config)
    home, avdir, source, sessions, projects, state = [
        local(p) for p in (c.filtered_home,c.av_data,c.source,c.sessions,c.projects,c.state)]
    av = local(c.agentsview)
    psql = Path(c.psql)
    # Debian's wrapper selects the binary by argv[0]. Keep the approved invocation path.
    if str(psql) == '/usr/bin/psql' and psql.is_symlink():
        check(psql.resolve(strict=True)==Path('/usr/share/postgresql-common/pg_wrapper'),'psql_wrapper')
    else:
        local(psql)
    legacy = collect.uid(c.legacy_staged_id.removeprefix('codex:'))
    check(legacy and collect.uid(c.legacy_native_id.removeprefix('codex:')) not in (None,legacy),
          'identify_original_legacy')
    check(not home.is_relative_to(source) and not source.is_relative_to(home) and home!=Path.home(),
          'native_home_overlap')
    check(avdir.is_relative_to(home) and sessions.is_relative_to(home) and sessions.parent!=source
          and projects.is_relative_to(home), 'profile_paths')
    check(not state.is_relative_to(home) and not state.is_relative_to(source)
          and not home.is_relative_to(state) and not source.is_relative_to(state),'state_location')
    check(re.fullmatch('[a-zA-Z0-9_.-]{1,100}',c.machine) and 1<=int(c.port)<=65535,'invalid_endpoint')
    baseline = legacy_index(c,legacy,home)
    cache = state/'policy-active.json'
    base = {'PATH':'/usr/local/bin:/usr/bin:/bin','LANG':'C.UTF-8','HOME':str(home),
            'XDG_DATA_HOME':str(home),'XDG_CONFIG_HOME':str(home),'AGENTSVIEW_DATA_DIR':str(avdir),
            'CODEX_HOME':str(sessions.parent),'CODEX_SESSIONS_DIR':str(sessions),
            'AGENTSVIEW_DISABLE_UPDATE_CHECK':'1','AGENTSVIEW_NO_DAEMON':'1',
            'AGENTSVIEW_PG_MACHINE':c.machine,'DO_NOT_TRACK':'1','NO_COLOR':'1','GIT_CONFIG_NOSYSTEM':'1'}
    check('v0.53.0' in cmd([av,'--version'],base,home,'av_version',20),'check_av_version')
    pg = {**base,'PGHOST':'127.0.0.1','PGPORT':str(int(c.port)),'PGDATABASE':'agent_memory',
          'PGUSER':'am_writer','PGCONNECT_TIMEOUT':'20','PGCLIENTENCODING':'UTF8','PGSSLMODE':'disable'}
    for key in ('PGPASSFILE','PGPASSWORD'):
        if os.environ.get(key):
            pg[key] = os.environ[key]
    if 'PGPASSWORD' not in pg and 'PGPASSFILE' not in pg and os.environ.get('AGENT_MEMORY_WRITER_PW'):
        pg['PGPASSWORD'] = os.environ['AGENT_MEMORY_WRITER_PW']
    check('PGPASSWORD' in pg or 'PGPASSFILE' in pg,'missing_existing_publisher_login')

    def query(q):
        return cmd([psql,'-X','-w','-qAt','-v','ON_ERROR_STOP=1','-c',q],pg,home,'postgres_check',90)

    entry = policy.update(cache,query(GET))
    check(entry['version']>=2,'policy_upgrade_required')
    result = collect_local(c,(source,sessions,projects,state),cache,entry,base,mode)
    frozen = result.pop('frozen_hashes', None)
    check(isinstance(frozen,list) and len(frozen)==result['counts']['frozen_threads'],
          'collector_version_mismatch')
    if mode=='preview':
        return dict(result,status='preview')
    checkpoint = local(state/'verified.json',new=True)
    previous = json.loads(checkpoint.read_bytes(),object_pairs_hook=policy.unique) if checkpoint.exists() else {}
    check(type(previous) is dict and all(type(n) is int and n>0 for n in previous.values()),
          'invalid_checkpoint')
    if not result['sessions']:
        check(not previous,'verified_source_missing')
        return dict(result,status='no_sources')
    cmd([av,'source','sync'],base,home,'source_sync',420)
    approved = local_index(avdir,sessions,state)
    check(previous.keys() <= approved.keys(), 'verified_source_missing')
    # Suffixes are for diagnostics only. Do not conflate two threads sharing one.
    by_hash = {sha(sid[6:].encode('ascii')):sid for sid in approved}
    check(len(set(frozen))==len(frozen) and set(frozen)<=by_hash.keys(),'unknown_frozen_source')
    protected = {by_hash[h] for h in frozen}
    for sid in protected:
        check(previous.get(sid)==len(approved[sid]['rows']), 'unverified_frozen_source',sid)
    if mode=='prepare':
        return dict(result,status='prepared')

    legacy_sid = 'codex:'+legacy
    check(legacy_sid not in approved,'legacy_duplicate')
    expected = {**approved,legacy_sid:baseline}
    protected.add(legacy_sid)
    delta = remote_delta(query,expected,c.machine,protected,previous)
    if delta:
        labels = ','.join(sorted({item['project'] for item in approved.values()}))
        check(policy.update(cache,query(GET))==entry,'version_changed_before_push')
        check(local_index(avdir,sessions,state)==approved,'index_changed')
        check(legacy_index(c,legacy,home)==baseline,'legacy_changed')
        pg['AGENTSVIEW_PG_URL'] = ('postgres://am_writer@127.0.0.1:'+str(int(c.port))
                                   +'/agent_memory?sslmode=disable&connect_timeout=25')
        cmd([av,'replica','pg','push','--projects',labels,'--no-vectors'],pg,home,'av_push',1800)
        check(not remote_delta(query,expected,c.machine,protected,previous),'pg_readback_diff')
        check(legacy_index(c,legacy,home)==baseline,'legacy_changed')
        result['status'] = 'verified'
    else:
        result['status'] = 'current'
    sizes = {sid:len(item['rows']) for sid,item in approved.items()}
    if sizes != previous:
        atomic(checkpoint,encode(sizes))
    return result


def main():
    import fcntl
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('config')
    parser.add_argument('mode',choices=['preview','prepare','sync'])
    a = parser.parse_args()
    config = json.loads(local(a.config).read_bytes())
    state = local(config['state'])
    with local(state/'cycle.lock',new=True).open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps(dict(status='held',reason='cycle_locked')))
            return 1
        try:
            value = cycle(config,a.mode)
        except Exception as exc:
            value = dict(status='held',reason=exc.args[0] if isinstance(exc,Hold) else type(exc).__name__)
            if isinstance(exc,Hold) and len(exc.args)>1 and exc.args[1]:
                value['thread_suffix'] = exc.args[1]
        value.update(checked=datetime.datetime.now(datetime.timezone.utc).isoformat(),mode=a.mode)
        atomic(state/('last-'+a.mode+'.json'),encode(value))
        print(json.dumps(value))
        # A successful cycle may contain per-thread warnings. Keep them in last-*.json.
        return int(value['status'] in ('held','no_sources') or not value.get('sessions'))


if __name__=='__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print('Cloud cycle not started: '+type(exc).__name__,file=sys.stderr)
        sys.exit(1)
