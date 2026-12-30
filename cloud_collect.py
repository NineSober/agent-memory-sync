"""One-way Linux Codex adapter. Local I/O only; no shell, network or database credentials."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import memory_policy as policy


class Hold(Exception):
    """Only controlled error codes and optional UUID suffixes may leave this module."""


def check(ok, code, tid=None):
    if not ok:
        raise Hold(code, tid[-8:] if tid else None)


def uid(raw):
    try:
        if isinstance(raw, str) and uuid.UUID(raw).int and str(uuid.UUID(raw)) == raw:
            return raw
    except ValueError:
        pass
    return None


def encode(v):
    return json.dumps(v, ensure_ascii=False, separators=(',', ':')).encode('utf-8') + b'\n'


def sha(b):
    return hashlib.sha256(b).hexdigest()


def instant(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def epoch(text):
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError
    return round(dt.timestamp() * 1000)


def local(path, new=False):
    p = Path(path)
    check(p.is_absolute() and '..' not in p.parts and p.resolve(strict=not new) == p, 'noncanonical_path')
    return p


def atomic(path, payload):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.partial', delete=False) as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)
    sync_dir(path.parent)


def project(cwd, mapping):
    if not isinstance(cwd, str):
        return None
    p = Path(cwd)
    if not p.is_absolute() or '..' in p.parts:
        return None
    for root, name in mapping:
        if p.is_relative_to(root) and p.resolve().is_relative_to(root):
            return name
    return None


def native_ok(meta):
    return (meta.get('source') in ('exec', 'cli', 'vscode')
            and not any(meta.get(k) for k in ('parent_thread_id', 'attached_thread_parent_id', 'agent_role', 'subagent', 'forked_from_id')))


def jsonl(stream, name, mapping, tid=None):
    turns = {}
    current = None
    for pos, line in enumerate(stream, 1):
        if not line.endswith(b'\n'):
            break
        event = json.loads(line)
        p = event['payload']
        if event['type'] == 'session_meta':
            raise ValueError
        if event['type'] == 'turn_context':
            if project(p.get('cwd'), mapping) != name or (current and p.get('turn_id', current) != current):
                raise ValueError
            continue
        if event['type'] != 'event_msg':
            continue
        kind = p.get('type')
        if tid and p.get('thread_id', tid) != tid:
            raise ValueError
        if kind in ('task_started', 'turn_started'):
            if current or not p.get('turn_id') or p['turn_id'] in turns:
                raise ValueError
            current = p['turn_id']
            rows = {}
            modern = None
            continue
        if not current:
            if kind in ('item_completed','task_complete','turn_completed','task_completed'):
                raise ValueError
            continue
        if p.get('turn_id', current) != current:
            raise ValueError
        if kind in ('turn_aborted','task_aborted','turn_failed','task_failed'):
            current = None
        elif kind in ('task_complete','task_completed','turn_completed'):
            if p['turn_id'] != current or not rows:
                raise ValueError
            if p.get('status','completed') == 'completed':
                turns[current] = list(rows.values())
            current = None
        elif kind in ('item_completed','user_message','agent_message'):
            native = kind == 'item_completed'
            if native:
                item = p['item']
                if item['type'] not in ('UserMessage','AgentMessage'):
                    if item['type'].lower().endswith('message'):
                        raise ValueError
                    continue
                key, ms = item['id'], p['started_at_ms']
                if not isinstance(key,str) or not key or p['turn_id'] != current:
                    raise ValueError
                user = item['type'] == 'UserMessage'
                parts = item['content']
                expected = ('text',) if user else ('Text','text')
                valid = parts and all(a['type'] in expected and isinstance(a['text'],str) for a in parts)
                value = '\n'.join(a['text'] for a in parts) if valid else None
            else:
                item = p
                key, ms = str(pos), epoch(event['timestamp'])
                user, value = kind == 'user_message', p['message']
            if modern is not None and modern != native:
                raise ValueError
            modern = native
            phase = item.get('phase')
            if user:
                msg = dict(type='userMessage', content=[dict(type='text',text=value)])
            else:
                msg = dict(type='agentMessage', text=value, phase=phase)
            text = policy.visible(msg['type'], encode(msg))
            if native and not user and phase is None:
                text = None
            row = (pos, msg['type'], text, ms, key, phase)
            if key in rows and rows[key][1:] != row[1:]:
                raise ValueError
            rows.setdefault(key, row)
    return turns


def database(stack, path):
    db = stack.enter_context(closing(sqlite3.connect(local(path).as_uri() + '?mode=ro', uri=True)))
    db.execute('pragma query_only=1')
    db.execute('pragma trusted_schema=off')
    db.execute('pragma temp_store=memory')
    db.execute('begin')
    return db


def signature(turns):
    return [(turn, [row[1:] for row in rows]) for turn, rows in turns.items()]


def sources(home, mapping, excluded, counts, held=None):
    held = {} if held is None else held
    owners, files = {}, {}
    state, history = home / 'state_5.sqlite', home / 'thread_history_1.sqlite'
    with ExitStack() as stack:
        hist = database(stack, history) if history.exists() else None
        if state.exists():
            db = database(stack, state)
            db.row_factory = sqlite3.Row
            for row in db.execute('select * from threads'):
                if uid(row['id']) and row['id'] not in excluded:
                    owners[row['id']] = dict(row)
        for sub in ('sessions','archived_sessions'):
            root = home / sub
            if not root.exists():
                continue
            for path in sorted(local(root).rglob('rollout-*.jsonl')):
                suffix = uid(path.stem[-36:])
                try:
                    if not path.is_file() or path.resolve() != path:
                        counts['untrusted_file'] += 1
                        if suffix and suffix not in excluded:
                            held[suffix] = 'untrusted_file'
                        continue
                    with path.open('rb') as stream:
                        meta = json.loads(next(stream))
                    data = meta['payload']
                    tid = uid(data['id'])
                    if not tid or meta['type'] != 'session_meta' or (suffix and tid != suffix):
                        raise ValueError
                    if tid not in excluded:
                        files.setdefault(tid, []).append((path,data))
                except OSError:
                    counts['unreadable_jsonl'] += 1
                    if suffix and suffix not in excluded:
                        held[suffix] = 'source_read_error'
                except (ValueError,KeyError,TypeError,StopIteration,RecursionError):
                    counts['unrecognized_jsonl'] += 1
                    if suffix and suffix not in excluded:
                        held[suffix] = 'invalid_header'
        for tid in sorted(owners.keys() | files.keys()):
            if tid in held:
                continue
            owner = owners.get(tid)
            copies = files.get(tid, [])
            meta = owner or copies[0][1]
            try:
                name = project(meta.get('cwd'), mapping)
                if not name or not native_ok(meta):
                    counts['unmapped_or_nonprimary'] += 1
                    if owner and any(native_ok(m) and project(m.get('cwd'),mapping) for _,m in copies):
                        held[tid] = 'owner_conflict'
                    continue
                if not copies or (owner and owner.get('rollout_path') and
                                  all(str(path) != owner['rollout_path'] for path,_ in copies)):
                    raise ValueError
                turns = None
                for path, data in copies:
                    if (not native_ok(data) or data['cwd'] != meta['cwd'] or data['source'] != meta['source']
                            or data.get('session_id',tid) != tid):
                        raise ValueError
                    with path.open('rb') as stream:
                        if json.loads(next(stream))['payload'] != data:
                            raise ValueError
                        candidate = jsonl(stream, name, mapping, tid)
                    if turns is not None and signature(turns) != signature(candidate):
                        raise ValueError
                    turns = candidate
                indexed = hist and hist.execute('select 1 from thread_turns where thread_id=? limit 1',
                                                 (tid,)).fetchone()
                if indexed and signature(policy.read_turns(hist,tid)) != signature(turns):
                    held[tid] = 'projection_conflict'
                    continue
            except (OSError, sqlite3.Error):
                held[tid] = 'source_read_error'
                continue
            except (ValueError,KeyError,TypeError,AttributeError,StopIteration,OverflowError,RecursionError):
                held[tid] = 'source_conflict_or_format'
                continue
            if not turns:
                counts['no_completed_jsonl'] += 1
                continue
            counts['sqlite' if indexed else 'jsonl'] += 1
            yield tid, name, turns



def render(tid, cwd, rows):
    contents = [encode(dict(timestamp=instant(rows[0][3]), type='session_meta',
                            payload=dict(id=tid, cwd=str(cwd), originator='codex_cli_rs', source='cli')))]
    for _, kind, text, ms, *_ in rows:
        check(kind in ('userMessage', 'agentMessage') and isinstance(ms, int) and ms > 0,
              'invalid_visible_item', tid)
        user = kind == 'userMessage'
        item = dict(type='input_text' if user else 'output_text', text=text)
        msg = dict(type='message', role='user' if user else 'assistant', content=[item])
        contents.append(encode(dict(timestamp=instant(ms), type='response_item', payload=msg)))
    return b''.join(contents)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def recover(state, sessions, manifest):
    pending = local(state / 'pending.json', new=True)
    if not pending.exists():
        return
    batch = json.loads(pending.read_bytes(), object_pairs_hook=policy.unique)
    target = batch['target']
    index = encode(target)
    current = manifest.read_bytes() if manifest.exists() else b''
    check(sha(current) == batch['base'] or current == index, 'pending_manifest_conflict')
    check(batch['sessions'] == str(sessions), 'pending_location')
    for tid, entry in target['sources'].items():
        check(uid(tid), 'invalid_manifest_id')
        path = local(sessions / entry['file'], new=True)
        check(path.is_relative_to(sessions) and path.name.endswith('-'+tid+'.jsonl'), 'invalid_manifest')
        digest = entry['sha256']
        check(re.fullmatch('[0-9a-f]{64}', digest), 'invalid_digest')
        existing = sha(path.read_bytes()) if path.exists() else None
        if existing == digest:
            continue
        check(tid in batch['writes'] and existing == batch['writes'][tid], 'pending_output_conflict', tid)
        payload = local(state / ('stage-' + digest)).read_bytes()
        check(sha(payload) == digest, 'pending_payload_conflict', tid)
        # Only this batch owns the deterministic scratch path.
        tmp = local(path.with_name('.'+digest+'.partial'), new=True)
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if tmp.exists():
            check(tmp.is_file() and payload.startswith(tmp.read_bytes()), 'pending_partial_conflict', tid)
            tmp.unlink()
        with tmp.open('xb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        sync_dir(path.parent)
        check(sha(path.read_bytes()) == digest, 'output_mismatch', tid)
    if current != index:
        atomic(manifest, index)
    pending.unlink()
    sync_dir(state)
    for tid in batch['writes']:
        digest = target['sources'][tid]['sha256']
        local(state / ('stage-' + digest), new=True).unlink(missing_ok=True)


def commit(state, sessions, manifest, previous, target, writes):
    base = manifest.read_bytes() if manifest.exists() else b''
    if not writes and base == encode(target):
        return
    prior = {}
    for tid, payload in writes:
        prior[tid] = previous.get(tid, {}).get('sha256')
        atomic(local(state / ('stage-' + sha(payload)), new=True), payload)
    atomic(state / 'pending.json', encode(dict(base=sha(base), sessions=str(sessions),
                                              writes=prior, target=target)))
    recover(state, sessions, manifest)


def run(args):
    home, sessions, projects, state = (local(p) for p in (args.source, args.sessions, args.projects, args.state))
    dirs = (home, sessions, projects, state)
    for p in dirs:
        check(p.is_dir() and p.parent != p, 'directory_required')
        check(not any(p.is_relative_to(q) for q in dirs if p != q), 'overlapping_directories')
    check(len(set(dirs)) == 4, 'overlapping_directories')
    rules = local(args.rules)
    version = sha(rules.read_bytes())
    policy.load_rules(rules)
    revision = dict(rules_sha256=policy.DIGEST, rules_version=policy.VERSION, cache_sha256=version)
    mapping = []
    for root, name in json.loads(local(args.map).read_bytes(), object_pairs_hook=policy.unique).items():
        path = local(root)
        check(path.is_dir() and path.parent != path and path != Path.home(), 'invalid_project_root')
        check(not any(p.is_relative_to(path) or path.is_relative_to(p) for p in dirs), 'overlapping_project')
        check(re.fullmatch(r'[A-Za-z0-9_-]{2,60}', name) and policy.project_group(name), 'unknown_project')
        mapping.append((path, name))
    check(mapping, 'empty_map')
    mapping.sort(key=lambda x: len(x[0].parts), reverse=True)
    skip = {uid(v.removeprefix('codex:')) for v in args.skip_id}
    check(skip and None not in skip, 'invalid_skip_id')

    manifest = local(state / 'index.json', new=True)
    if args.dry_run:
        check(not (state / 'pending.json').exists(), 'recovery_required')
    else:
        recover(state, sessions, manifest)
    old_index = json.loads(manifest.read_bytes()) if manifest.exists() else {}
    previous = old_index['sources'] if manifest.exists() else {}
    checkpoint = local(state / 'verified.json', new=True)
    verified = json.loads(checkpoint.read_bytes(), object_pairs_hook=policy.unique) if checkpoint.exists() else {}
    def keep_verified(tid):
        # Only a previous read-back under this policy may survive a rewritten source.
        # The synchronizer will independently match the complete PG transcript.
        check(verified.get('codex:' + tid, 0) > 0 and
              old_index['rules_sha256'] == policy.DIGEST, 'prior_messages_now_held', tid)
        held[tid] = 'history_changed'
    partition = sessions  # AgentsView expects sessions/YYYY/MM/DD/rollout-*.jsonl
    entries, writes, counts = {}, [], Counter()
    held = {}
    for tid, name, turns in sources(home, mapping, skip, counts, held):
        if any(type(r[3]) is not int or not 0 < r[3] < 253402300800000
               for turn in turns.values() for r in turn):
            held[tid] = 'invalid_timestamp'
            continue
        boundaries = []
        rows = policy.policy(name, turns, counts, boundaries)
        if not rows:
            if tid in previous:
                keep_verified(tid)
            continue
        before = previous.get(tid)
        payload = render(tid, projects / name, rows)
        day = instant(rows[0][3])[:19]
        filename = 'rollout-' + day.replace(':', '-') + '-' + tid + '.jsonl'
        if before:
            if before['project'] != name:
                keep_verified(tid)
                continue
            path = local(sessions / before['file'], new=True)
            check(path.is_relative_to(partition) and path.name.endswith('-' + tid + '.jsonl'), 'invalid_manifest')
            check(path.is_file(), 'prior_output_missing', tid)
            old = path.read_bytes()
            check(sha(old) == before['sha256'], 'prior_output_changed', tid)
            if not payload.startswith(old):
                if old.startswith(payload):
                    held[tid] = 'source_shortened'
                else:
                    keep_verified(tid)
                continue
            if payload != old:
                writes.append((tid, payload))
        else:
            path = local(partition / day[:10].replace('-', '/') / filename, new=True)
            if path.exists():
                check(path.read_bytes() == payload, 'untracked_collision', tid)
            else:
                writes.append((tid, payload))
        entries[tid] = dict(file=path.relative_to(sessions).as_posix(), project=name,
                            sha256=sha(payload), messages=len(rows),
                            boundaries=boundaries)
    # Staging does not prove a successful upload. cloud_sync verifies the checkpoint
    # and the complete remote transcript for each frozen ID before any push.
    frozen = []
    for tid, before in previous.items():
        check(uid(tid) and tid not in skip, 'invalid_manifest_id')
        if tid in entries:
            continue
        held.setdefault(tid, 'prior_source_missing_or_out_of_scope')
        path = local(sessions / before['file'], new=True)
        check(path.is_relative_to(sessions) and path.name.endswith('-' + tid + '.jsonl'),
              'invalid_manifest')
        check(path.is_file(), 'prior_output_missing', tid)
        check(sha(path.read_bytes()) == before['sha256'], 'prior_output_changed', tid)
        check(old_index['rules_sha256'] == policy.DIGEST, 'held_requires_rescreen', tid)
        entries[tid] = before
        frozen.append(sha(tid.encode('ascii')))
    expected = {sessions / entry['file'] for entry in entries.values()}
    for p in sessions.rglob('*'):
        check(not p.is_symlink() and (p.is_dir() or p in expected), 'foreign_file')
    check(sha(rules.read_bytes()) == version, 'rules_changed')
    if not args.dry_run:
        commit(state, sessions, manifest, previous, dict(**revision, sources=entries), writes)
    counts['held_threads'] = len(held)
    counts['frozen_threads'] = len(frozen)
    return dict(**revision, frozen_hashes=sorted(frozen), dry_run=args.dry_run, sessions=len(entries), changed=len(writes),
                held=[dict(thread_suffix=k[-8:], reason=v) for k,v in sorted(held.items())],
                messages=sum(i['messages'] for i in entries.values()), counts=dict(counts))


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ('source', 'map', 'rules', 'sessions', 'projects', 'state'):
        cli.add_argument('--' + name, required=True)
    cli.add_argument('--skip-id', required=True, action='append')
    cli.add_argument('--dry-run', action='store_true')
    try:
        print(json.dumps(run(cli.parse_args()), sort_keys=True))
    except Hold as exc:
        print(json.dumps(dict(hold=exc.args[0], thread_suffix=exc.args[1])), file=sys.stderr)
        return 1
    except Exception as exc:
        print(json.dumps(dict(hold='local_check_failed', category=type(exc).__name__)), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
