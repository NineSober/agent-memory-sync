"""Synthetic only. Run alongside test_cloud.py with
python3 -IB test_recovery.py [/path/to/rules.json]   (raw rules or versioned cache; default rules-v2.json).
No network or live AgentsView/Codex profiles are used.
"""
from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_cloud as fixtures
from test_cloud import cc, sync, turn, new_id

RULES = HERE / 'rules-v2.json'
if __name__ == '__main__' and len(sys.argv) > 1 and not sys.argv[1].startswith('-'):
    RULES = Path(sys.argv.pop(1)).resolve()


def local_collect(c, paths, cache, entry, base, mode):
    source, sessions, projects, state = paths
    args = sync.SimpleNamespace(source=source, sessions=sessions, projects=projects, state=state,
                                map=c.project_map, rules=cache, skip_id=[c.legacy_staged_id, c.legacy_native_id],
                                dry_run=mode == 'preview')
    return cc.run(args)


class Recovery(unittest.TestCase):
    def use(self, obj, key, new):
        swap = patch.object(obj, key, new)
        self.addCleanup(swap.stop)
        swap.start()

    def setUp(self):
        f = self.f = fixtures.TestCloud()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.setup_cycle()
        binary = str(Path(sys.executable).resolve(strict=True))
        f.config.update(agentsview=binary, psql=binary)
        raw = json.loads(RULES.read_bytes().decode('utf-8-sig'))
        doc = raw.get('rules', raw)
        f.wire = '2|' + cc.encode(doc).hex()
        self.sid = 'codex:' + f.tid
        self.use(sync, 'cmd', self.command)
        self.use(sync, 'collect_local', local_collect)
        if os.name == 'nt':
            self.use(cc, 'sync_dir', lambda p: None)

    def command(self, argv, env, folder, step, timeout):
        f = self.f
        if step != 'av_push':
            return f.command(argv, env, folder, step, timeout)
        self.assertNotIn('--full', argv)
        self.assertEqual(argv[-2], 'project_b')
        approved = sync.local_index(f.avdir, f.session, f.state)
        for sid, item in approved.items():
            if item != f.remote.get(sid):
                f.remote[sid] = item
        f.pushes += 1
        return ''

    def cycle(self, mode='sync'):
        return sync.cycle(self.f.config, mode)

    def test_missing_and_append(self):
        f = self.f
        self.assertEqual(self.cycle()['status'], 'verified')
        old = json.dumps(f.remote[self.sid])
        orig = f.path.read_bytes()
        f.path.unlink()
        # A suffix collision must not freeze a different, clean source.
        other = new_id()[:-8] + f.tid[-8:]
        f.source(turn('新问题','新回复') + turn('不共享','禁止上传'), other)
        result = self.cycle()
        self.assertEqual(result['counts']['frozen_threads'], 1)
        self.assertEqual(result['counts']['held_threads'], 1)
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(len(f.remote['codex:' + other]['rows']), 2)
        self.assertEqual(json.dumps(f.remote[self.sid]), old)
        self.assertEqual(self.cycle()['status'], 'current')
        self.assertEqual(f.pushes, 2)
        f.path.write_bytes(orig + turn('追加调整','完成'))
        self.assertEqual(self.cycle()['counts']['held_threads'], 0)
        self.assertEqual(len(f.remote[self.sid]['rows']), 4)
        self.assertEqual(self.cycle()['status'], 'current')

    def test_rewrite_and_empty(self):
        f = self.f
        self.cycle()
        old = json.dumps(f.remote[self.sid])
        orig = f.path.read_bytes()
        for raw in (turn('支付配置','原文已改写'),turn('不共享','已取消')):
            f.path.write_bytes(raw)
            good, _ = f.source(turn('正常提问','正常回答'))
            result = self.cycle()
            self.assertEqual(result['status'], 'verified')
            self.assertEqual(result['counts']['frozen_threads'], 1)
            self.assertEqual(json.dumps(f.remote[self.sid]), old)
            self.assertIn('codex:' + good, f.remote)
        f.path.write_bytes(orig)
        self.assertEqual(self.cycle()['counts']['held_threads'], 0)

    def test_shortened_and_unreadable(self):
        f = self.f
        prefix = f.path.read_bytes()
        f.path.write_bytes(prefix + turn('调整方案','已更新'))
        _, bad = f.source(turn('另一条','已完成'))
        self.cycle()
        f.path.write_bytes(prefix)
        good, _ = f.source(turn('正常','应继续处理'))
        original = Path.open

        def failing(path, *args, **kwargs):
            if path == bad:
                raise PermissionError
            return original(path, *args, **kwargs)

        self.use(Path, 'open', failing)
        result = self.cycle()
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(result['counts']['frozen_threads'], 2)
        self.assertEqual({i['reason'] for i in result['held']}, {'source_shortened', 'source_read_error'})
        self.assertEqual(len(f.remote[self.sid]['rows']), 4)
        self.assertIn('codex:' + good, f.remote)

    def test_unverified_first_upload(self):
        f = self.f
        self.assertEqual(self.cycle('prepare')['status'], 'prepared')
        f.path.unlink()
        with self.assertRaisesRegex(cc.Hold, 'unverified_frozen_source'):
            self.cycle()
        self.assertFalse((f.state / 'verified.json').exists())
        self.assertEqual(f.pushes, 0)

    def test_unverified_append(self):
        f = self.f
        self.cycle()
        f.path.write_bytes(f.path.read_bytes() + turn('未确认','新回复'))
        self.cycle('prepare')
        f.path.unlink()
        f.source(turn('其他','新增'))
        with self.assertRaisesRegex(cc.Hold, 'unverified_frozen_source'):
            self.cycle()
        self.assertEqual(f.pushes, 1)
        self.assertEqual(json.loads((f.state / 'verified.json').read_bytes()), {self.sid: 2})

    def test_remote_missing_or_changed(self):
        f = self.f
        self.cycle()
        f.path.unlink()
        f.source(turn('新增','未推送'))
        old = f.remote.pop(self.sid)
        with self.assertRaisesRegex(cc.Hold, 'protected_remote_missing'):
            self.cycle()
        f.remote[self.sid] = old
        old['rows'][0][2] = 'wrong'
        with self.assertRaisesRegex(cc.Hold, 'remote_conflict'):
            self.cycle()
        self.assertEqual(f.pushes, 1)

    def test_changed_policy_or_staging(self):
        f = self.f
        self.cycle()
        f.path.unlink()
        rules = json.loads(bytes.fromhex(f.wire[2:]))
        rules['extra_exclusions'] = ['新排除词']
        f.wire = '4|' + cc.encode(rules).hex()
        with self.assertRaisesRegex(cc.Hold, 'held_requires_rescreen'):
            self.cycle()
        archive = next(f.session.rglob('*.jsonl'))
        archive.write_bytes(archive.read_bytes() + b' ')
        with self.assertRaisesRegex(cc.Hold, 'prior_output_changed'):
            self.cycle()
        self.assertEqual(f.pushes, 1)


if __name__ == '__main__':
    unittest.main()
