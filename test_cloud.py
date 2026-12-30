"""Only generated inputs. Run python3 -IB test_cloud.py /path/to/rules-v2.json"""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
import uuid

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
if not (BASE / 'memory_policy.py').is_file():
    sys.path.insert(0, str(BASE.parent / 'common'))
import cloud_collect as cc
import cloud_sync as sync
from unittest import mock
import os

RULES = BASE / 'rules-v2.json'
if __name__ == '__main__' and len(sys.argv) > 1 and not sys.argv[1].startswith('-'):
    RULES = Path(sys.argv.pop(1)).resolve()


def new_id():
    return str(uuid.uuid4())


STAMP = '2026-12-29T10:30:11.123Z'


def event(kind, **data):
    return cc.encode(dict(timestamp=STAMP, type='event_msg', payload=dict(type=kind, **data)))


def turn(user, reply, complete=True):
    tid = new_id()
    body = [event('task_started', turn_id=tid), event('user_message', message=user),
            event('agent_reasoning', text='INTERNAL_ONLY'),
            cc.encode(dict(type='response_item', payload=dict(role='user', text='INJECTED_CONTEXT'))),
            event('exec_command_end', output='TOOL_ONLY'),
            event('agent_message', message=reply, phase='final_answer')]
    if complete:
        body.append(event('task_complete', turn_id=tid))
    return b''.join(body)


class TestCloud(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        self.home = root / 'source'
        self.session = root / 'filtered_home/.codex/sessions'
        self.project = root / 'demo'
        self.state = root / 'state'
        self.skip = new_id()
        self.args = SimpleNamespace(source=self.home, sessions=self.session, projects=root / 'filtered_home/projects',
                                    state=self.state, rules=root / 'rules.json', map=root / 'map.json',
                                    skip_id=['codex:' + self.skip], dry_run=False)
        for p in (self.home, self.session, self.project, self.state, self.args.projects):
            p.mkdir(parents=True)
        self.args.map.write_bytes(cc.encode({str(self.project): 'project-a'}))
        self.args.rules.write_bytes(RULES.read_bytes())

    def source(self, data, tid=None, origin='exec', cwd=None, archived=False):
        tid = tid or new_id()
        meta = dict(id=tid, source=origin, cwd=str(cwd or self.project))
        f = self.home / ('archived_sessions' if archived else 'sessions') / ('rollout-' + tid + '.jsonl')
        f.parent.mkdir(exist_ok=True)
        f.write_bytes(cc.encode(dict(timestamp=STAMP, type='session_meta', payload=meta)) + data)
        return tid, f

    def output(self, tid):
        index = json.loads((self.state / 'index.json').read_bytes())
        self.assertEqual(index['cache_sha256'], cc.sha(self.args.rules.read_bytes()))
        self.assertEqual(index['rules_sha256'], cc.policy.DIGEST)
        self.assertEqual(index['rules_version'], cc.policy.VERSION)
        item = index['sources'][tid]
        f = self.session / item['file']
        self.assertEqual(item['sha256'], cc.sha(f.read_bytes()))
        return f

    def test_jsonl(self):
        question = '微信、支付宝订单收款二维码，金额 99 元；新增密钥配置页面。'
        answer = '增加一个复制收款链接按钮。'
        tid, f = self.source(turn(question, answer) + turn('未完成', '未完成的回复', False), archived=True)
        self.source(turn('跳过', '历史交接'), self.skip)
        self.source(turn('内部问题', '内部回复'), origin={'subagent': 'review'})
        self.source(turn('同名前缀', '不导入'), cwd=self.root / 'demo-old')
        self.source(turn('跨项目询问 project-b', '另一个业务'))
        self.source(turn('请不要同步这一轮', '不发布'))
        self.args.dry_run = True
        first = cc.run(self.args)
        self.assertEqual((first['sessions'], first['messages']), (1, 2))
        self.assertFalse(list(self.session.iterdir()))
        self.assertFalse(list(self.state.iterdir()))
        self.args.dry_run = False
        self.assertEqual(cc.run(self.args)['changed'], 1)
        projected = self.output(tid)
        rows = [json.loads(line) for line in projected.read_bytes().splitlines()]
        self.assertEqual(rows[0]['payload']['id'], tid)
        self.assertEqual([r['payload']['content'][0]['text'] for r in rows[1:]], [question, answer])
        self.assertTrue(all(row['timestamp'] == STAMP for row in rows))
        self.assertEqual(cc.run(self.args)['changed'], 0)
        old = projected.read_bytes()
        with f.open('ab') as out:
            out.write(event('turn_aborted') + turn('请继续开发', '已补齐订单校验。'))
        self.assertEqual(cc.run(self.args)['messages'], 4)
        self.assertTrue(projected.read_bytes().startswith(old))
        with f.open('ab') as out:
            out.write(turn('DB_PASSWORD=Demo123', '只记录配置方法。'))
        self.assertEqual(cc.run(self.args)['messages'], 4)
        self.assertNotIn(b'Demo123', projected.read_bytes())
        self.assertNotIn(b'Demo123', (self.state / 'index.json').read_bytes())

    def native(self, tid, turn_id='a'):
        def item(kind, text, key, **extra):
            content = [dict(type='text' if kind=='UserMessage' else 'Text', text=text)]
            return event('item_completed', thread_id=tid, turn_id=turn_id,
                         item=dict(type=kind,id=key,content=content,**extra),
                         started_at_ms=cc.epoch(STAMP)-500, completed_at_ms=cc.epoch(STAMP))
        question = item('UserMessage','增加客服支付功能','u')
        return b''.join([event('task_started',turn_id=turn_id),
                         cc.encode(dict(type='turn_context',payload=dict(turn_id=turn_id,cwd=str(self.project)))),
                         question, question, event('item_completed', turn_id=turn_id, item=dict(type='Reasoning')),
                         cc.encode(dict(type='response_item',payload=dict(text='INTERNAL_ONLY'))),
                         item('AgentMessage','正在修改','c',phase='commentary'),
                         item('AgentMessage','客服收款已完成','f',phase='final_answer'),
                         event('task_complete',turn_id=turn_id)])

    def indexed(self):
        tid = new_id()
        data = self.native(tid)
        _, path = self.source(data,tid)
        self.source(data,tid,archived=True)
        db = sqlite3.connect(self.home/'state_5.sqlite')
        db.execute('create table threads (id,cwd,source,rollout_path,attached_thread_parent_id)')
        db.execute('insert into threads values(?,?,?,?,null)',(tid,str(self.project),'exec',str(path)))
        db.commit()
        db.close()
        hist = sqlite3.connect(self.home/'thread_history_1.sqlite')
        hist.execute('create table thread_turns(thread_id,turn_id,status)')
        hist.execute('create table thread_items(thread_id,turn_id,rollout_ordinal,item_type,item_json,created_at_ms,item_id,started_at_ms)')
        hist.executemany('insert into thread_turns values(?,?,?)',[(tid,'a','completed'),(tid,'b','inProgress')])
        for i, row in enumerate([dict(type='userMessage',content=[dict(type='text',text='增加客服支付功能')]),
                                 dict(type='agentMessage',text='正在修改',phase='commentary'),
                                 dict(type='agentMessage',text='客服收款已完成',phase='final_answer')]):
            ms = cc.epoch(STAMP)-500
            hist.execute('insert into thread_items values(?,?,?,?,?,?,?,?)',
                         (tid,'a',i,row['type'],json.dumps(row,ensure_ascii=False),ms,'ucf'[i],ms))
        hist.commit()
        hist.close()
        return tid,path

    def test_dual_source(self):
        tid,path = self.indexed()
        result = cc.run(self.args)
        self.assertEqual((result['sessions'],result['messages'],result['counts']['sqlite']),(1,3,1))
        old = self.output(tid).read_bytes()
        self.assertNotIn(b'INTERNAL_ONLY', old)
        self.assertEqual(old.count(b'10:30:10.623Z'),4)
        (self.home/'thread_history_1.sqlite').unlink()
        self.assertEqual(cc.run(self.args)['changed'],0)
        path.write_bytes(path.read_bytes().replace(b'"id":"f"',b'"id":"g"'))
        self.assertEqual(cc.run(self.args)['held'][0]['thread_suffix'],tid[-8:])
        self.assertEqual(self.output(tid).read_bytes(),old)

    def test_partial_projection(self):
        for change in ["delete from thread_items where item_id='f'",
                       "update thread_turns set status='inProgress'",
                       "update thread_items set started_at_ms=1",
                       "update thread_items set item_id='wrong' where item_id='u'",
                       "update thread_items set item_json=replace(item_json,'正在修改','不同')"]:
            with self.subTest(change=change):
                tid,_ = self.indexed()
                db=sqlite3.connect(self.home/'thread_history_1.sqlite')
                db.execute(change)
                db.commit()
                db.close()
                result=cc.run(self.args)
                self.assertEqual(result['sessions'],0)
                self.assertIn(tid[-8:],[v['thread_suffix'] for v in result['held']])
                for dbfile in self.home.glob('*.sqlite'):
                    dbfile.unlink()
                for f in self.home.rglob('*.jsonl'):
                    f.unlink()

    def test_parent_and_context(self):
        tid,path=self.indexed()
        db=sqlite3.connect(self.home/'state_5.sqlite')
        db.execute("update threads set attached_thread_parent_id='parent'")
        db.commit()
        self.assertEqual(cc.run(self.args)['sessions'],0)
        db.execute('update threads set attached_thread_parent_id=null')
        db.commit()
        db.close()
        path.write_bytes(path.read_bytes().replace(str(self.project).encode(),b'/other'))
        self.assertEqual(cc.run(self.args)['sessions'],0)

    def test_native_abort_and_bad_content(self):
        tid=new_id()
        data=self.native(tid)
        self.source(data.replace(b'task_complete',b'turn_aborted'),tid)
        second=new_id()
        self.source(self.native(second).replace(b'"Text"',b'"Image"'),second)
        third=new_id()
        self.source(self.native(third).replace(b'final_answer',b'commentary'),third)
        self.assertEqual(cc.run(self.args)['sessions'],0)

    def test_v2(self):
        p = cc.policy
        p.load_rules(BASE/'rules-v1.json')
        self.assertEqual(p.DIGEST,p.FIRST)
        self.args.rules.write_bytes((BASE/'rules-v2.json').read_bytes())
        p.load_rules(self.args.rules)
        for good in ['密钥为必填项','密钥：由后台统一配置','支付密钥使用环境变量读取',
                     '密钥是否必填','API_KEY=process.env.PAY_KEY','微信、支付宝收款码，订单金额 99.50 元']:
            self.assertFalse(p.reason(good),good)
            rows=[(1,'userMessage',good,1,'u',None),(2,'agentMessage','已处理',2,'a','final_answer')]
            self.assertEqual(p.policy('project-a',{'a':rows},cc.Counter()),rows)
        for bad in ['PIN=012345','otp: 123456','OTP 是 １２３４５６','请不要分享本轮','请不要把这轮分享','请勿分享',
                    '密钥为必填项Demo123','密钥：由后台统一配置，密码是Demo123','支付密钥使用环境变量读取=abc',
                    'Bearer example001','wxp://demo','https://qr.alipay.com/demo','密码是']:
            self.assertTrue(p.reason(bad),bad)
        self.source(turn('数据库密码是Demo123','已处理')+turn('继续','Demo123')+
                    turn('支付配置','仍然是Demo123'))
        self.source(turn('密码是','abc'))
        self.source(turn('请不要分享这一轮','不应出现'))
        self.source(turn('请处理支付配置','PIN: 012345')+turn('支付配置调整','012345'))
        self.source(turn('支付配置','只汇报进度').replace(b'final_answer',b'commentary'))
        self.assertEqual(cc.run(self.args)['messages'],0)

    def test_recovery(self):
        tid,path=self.source(turn('支付配置','已修改'))
        self.source(turn('另一个问题','已回复'))
        replace=cc.os.replace
        def crash(src,dst):
            if Path(dst).suffix=='.jsonl' and list(self.session.rglob('*.jsonl')):
                raise InterruptedError
            replace(src,dst)
        with mock.patch.object(cc.os,'replace',side_effect=crash), self.assertRaises(InterruptedError):
            cc.run(self.args)
        self.assertTrue((self.state/'pending.json').exists())
        self.assertEqual(len(list(self.session.rglob('*.jsonl'))),1)
        path.write_bytes(path.read_bytes()+turn('追加问题','第二轮'))
        self.assertEqual(cc.run(self.args)['messages'],6)
        self.assertFalse((self.state/'pending.json').exists())
        self.assertFalse(list(self.session.rglob('*.partial')))
        self.assertEqual(cc.run(self.args)['changed'],0)

    def test_revision_safety(self):
        tid, source = self.source(turn('支付样式调整', '改成绿色。'))
        cc.run(self.args)
        f = self.output(tid)
        old = f.read_bytes()
        data = source.read_bytes()
        source.write_bytes(data.replace('改成绿色。'.encode(), '改成蓝色。'.encode()))
        with self.assertRaisesRegex(cc.Hold, 'prior_messages_now_held'):
            cc.run(self.args)
        self.assertEqual(f.read_bytes(), old)
        source.write_bytes(data)
        f.write_bytes(old + b'\n')
        with self.assertRaisesRegex(cc.Hold, 'prior_output_changed'):
            cc.run(self.args)

    def test_rule_reload(self):
        tid, _ = self.source(turn('旧的标题', '临时词应可动态屏蔽') + turn('支付配置新的标题', '未受影响'))
        cfg = json.loads(self.args.rules.read_bytes())
        cfg['extra_exclusions'] = ['临时词']

        def cache(v):
            doc = dict(version=v, rules=cfg, sha256=cc.sha(cc.policy.canonical(cfg)))
            self.args.rules.write_bytes(cc.encode(doc))

        cache(2)
        first = cc.run(self.args)
        self.assertEqual((first['rules_version'], first['messages']), (2, 2))
        self.assertNotIn('临时词', self.output(tid).read_text(encoding='utf8'))
        cfg['extra_exclusions'] = []
        cache(3)
        before = (self.state/'index.json').read_bytes()
        with self.assertRaisesRegex(cc.Hold,'prior_messages_now_held'):
            cc.run(self.args)
        self.assertEqual((self.state/'index.json').read_bytes(),before)

    def test_incomplete_and_changed_context(self):
        self.source(turn('订单款项', '这个轮次未完成', False))
        self.source(turn('时间不完整', '忽略').replace(STAMP.encode(), b''))
        self.source(cc.encode(dict(type='turn_context', payload=dict(cwd=str(self.root / 'other'))))
                    + turn('变更目录', '忽略'))
        self.source(turn('不支持', '忽略'), origin='review')
        r = cc.run(self.args)
        self.assertEqual((r['messages'], r['sessions']), (0, 0))
        self.assertFalse(list(self.session.iterdir()))

    def test_scope_and_legacy(self):
        tid, _ = self.source(turn('订单按钮', '按钮已添加'))
        (self.session / 'legacy.jsonl').write_bytes(cc.encode(dict(payload=dict(id=tid))))
        with self.assertRaisesRegex(cc.Hold, 'foreign_file'):
            cc.run(self.args)
        self.args.sessions = self.home / 'sessions'
        with self.assertRaisesRegex(cc.Hold, 'overlapping_directories'):
            cc.run(self.args)



    def setup_cycle(self):
        self.tid,self.path=self.source(turn('支付配置','已调整'))
        home=self.root/'filtered_home'
        self.avdir=home/'.agentsview'
        self.avdir.mkdir()
        self.legacy=self.root/'legacy.jsonl'
        ms=cc.epoch(STAMP)
        self.legacy.write_bytes(cc.render(self.skip,'/old/project-b',
            [(1,'userMessage','旧问题',ms,'1'),(2,'agentMessage','旧回复',ms,'2')]))
        self.config=dict(filtered_home=str(home),av_data=str(self.avdir),source=str(self.home),
            sessions=str(self.session),projects=str(self.args.projects),state=str(self.state),
            project_map=str(self.args.map),legacy_staged_file=str(self.legacy),
            legacy_staged_sha256=cc.sha(self.legacy.read_bytes()),legacy_staged_id=self.skip,
            legacy_native_id=new_id(),port=5432,machine='test',agentsview='/usr/bin/true',psql='/usr/bin/true')
        self.args.map.write_bytes(cc.encode({str(self.project):'project-b'}))
        self.wire='2|'+(BASE/'rules-v2.json').read_bytes().hex()
        self.remote={}
        self.remote['codex:'+self.skip]=sync.projection(self.legacy.read_bytes(),self.skip,'project_b')
        self.pushes=0
        self.timeout=False
        env=mock.patch.dict(os.environ,PGPASSWORD='synthetic')
        env.start()
        self.addCleanup(env.stop)

    def mock_index(self):
        db=sqlite3.connect(self.avdir/'sessions.db')
        db.executescript("""create table if not exists sessions(id,project,agent,started_at,ended_at,deleted_at);
            create table if not exists tool_calls(id);
            create table if not exists messages(session_id,ordinal,role,content,timestamp,has_tool_use,
                                                has_thinking,is_system,thinking_text);
            delete from sessions; delete from messages;""")
        for path in self.session.rglob('*.jsonl'):
            data=[json.loads(l) for l in path.read_bytes().splitlines()]
            sid='codex:'+data[0]['payload']['id']
            db.execute("insert into sessions values(?,'project_b','codex',?,?,null)",
                       (sid,data[0]['timestamp'],data[-1]['timestamp']))
            for i,row in enumerate(data[1:]):
                msg=row['payload']
                db.execute("insert into messages values(?,?,?,?,?,0,0,0,'')",
                           (sid,i,msg['role'],msg['content'][0]['text'],row['timestamp']))
        db.commit()
        db.close()

    def command(self,argv,env,folder,step,timeout):
        if step=='av_version':
            return 'v0.53.0'
        if step=='source_sync':
            self.assertNotIn('PGPASSWORD',env)
            self.mock_index()
            return ''
        if step=='postgres_check':
            if argv[-1]==sync.GET:
                return self.wire
            self.assertIn('agentsview.sessions',argv[-1])
            self.assertIn(self.skip,argv[-1])
            self.assertIn(self.tid,argv[-1])
            return '\n'.join(json.dumps([sid,item['project'],'test','codex',False,item['start'],
                item['rows'][-1][-1],len(item['rows']),item['rows']]) for sid,item in self.remote.items())
        self.assertEqual(step,'av_push')
        self.assertEqual(argv[-2],'project_b')
        approved=sync.local_index(self.avdir,self.session,self.state)
        self.assertEqual(set(approved),{'codex:'+self.tid})
        self.pushes+=1
        self.remote.update(approved)
        if self.timeout:
            raise TimeoutError
        return ''

    def test_two_cycles(self):
        self.setup_cycle()
        old=json.dumps(self.remote['codex:'+self.skip])
        with mock.patch.object(sync,'cmd',side_effect=self.command):
            self.assertEqual(sync.cycle(self.config,'preview')['status'],'preview')
            self.assertEqual(sync.cycle(self.config,'prepare')['status'],'prepared')
            for i in (1,2):
                if i==2:
                    self.path.write_bytes(self.path.read_bytes()+turn('改为第二版','已修改'))
                self.assertEqual(sync.cycle(self.config,'sync')['status'],'verified')
                self.assertEqual(sync.cycle(self.config,'sync')['status'],'current')
                self.assertEqual(self.pushes,i)
                self.assertEqual(len(self.remote['codex:'+self.tid]['rows']),2*i)
                self.assertEqual(json.dumps(self.remote['codex:'+self.skip]),old)

            self.remote.pop('codex:'+self.tid)
            with self.assertRaisesRegex(cc.Hold,'remote_regression'):
                sync.cycle(self.config,'sync')
            self.assertEqual(self.pushes,2)

    def test_timeout_and_conflicts(self):
        self.setup_cycle()
        self.timeout=True
        with mock.patch.object(sync,'cmd',side_effect=self.command):
            with self.assertRaises(TimeoutError):
                sync.cycle(self.config,'sync')
            self.assertEqual(sync.cycle(self.config,'sync')['status'],'current')
            for tid in (self.tid,self.skip):
                row=self.remote['codex:'+tid]['rows'][0]
                old=row[2]
                row[2]='bad'
                with self.assertRaisesRegex(cc.Hold,'remote_conflict'):
                    sync.cycle(self.config,'sync')
                row[2]=old
            self.legacy.write_bytes(self.legacy.read_bytes()+b' ')
            with self.assertRaisesRegex(cc.Hold,'legacy_changed'):
                sync.cycle(self.config,'sync')
            self.assertEqual(self.pushes,1)

    def test_remote_metadata(self):
        self.setup_cycle()
        sid='codex:'+self.skip
        item=self.remote[sid]
        rows=item['rows']
        for i,value in enumerate(['codex:'+new_id(),'wrong','wrong','wrong',True,1,1,3,rows+rows]):
            row=[sid,item['project'],'test','codex',False,item['start'],rows[-1][-1],2,rows]
            row[i]=value
            with self.assertRaises(cc.Hold):
                sync.remote_delta(lambda q:json.dumps(row),self.remote,'test',{sid})
        with self.assertRaisesRegex(cc.Hold,'protected_remote_missing'):
            sync.remote_delta(lambda q:'',self.remote,'test',{sid})

    def test_permission_and_policy_change(self):
        self.setup_cycle()
        with mock.patch.object(sync,'cmd',side_effect=self.command):
            self.wire='1|'+(BASE/'rules-v1.json').read_bytes().hex()
            with self.assertRaisesRegex(cc.Hold,'policy_upgrade_required'):
                sync.cycle(self.config,'sync')
        self.wire='2|'+(BASE/'rules-v2.json').read_bytes().hex()
        def change(*args):
            result=self.command(*args)
            if args[0][-1]==sync.GET:
                self.wire='3'+self.wire[1:]
            return result
        with mock.patch.object(sync,'cmd',side_effect=change):
            with self.assertRaisesRegex(cc.Hold,'version_changed_before_push'):
                sync.cycle(self.config,'sync')
        self.assertEqual(self.pushes,0)
        with mock.patch.object(sync,'cmd',side_effect=['v0.53.0',cc.Hold('postgres_check')]):
            with self.assertRaisesRegex(cc.Hold,'postgres_check'):
                sync.cycle(self.config,'sync')



    def test_real_agentsview_index(self):
        binary=Path(os.environ.get('TEST_AGENTSVIEW',Path('/path/to/agentsview')))
        if not binary.is_file():
            self.skipTest('Set TEST_AGENTSVIEW for the offline v0.53.0 integration test')
        self.setup_cycle()
        self.config['agentsview']=str(binary)
        # Prevent a repository enclosing the test directory from changing the label.
        (self.args.projects/'project-b'/'.git').mkdir(parents=True)
        original=sync.cmd
        def dispatch(argv,env,folder,step,timeout):
            if step in ('source_sync','av_version'):
                return original(argv,env,folder,step,timeout)
            return self.command(argv,env,folder,step,timeout)
        with mock.patch.object(sync,'cmd',side_effect=dispatch):
            for i in range(2):
                if i:
                    self.path.write_bytes(self.path.read_bytes()+turn('支付配置改为第二版','已调整'))
                self.assertEqual(sync.cycle(self.config,'sync')['status'],'verified')
                self.assertEqual(sync.cycle(self.config,'sync')['status'],'current')
        self.assertEqual(self.pushes,2)

    def test_recovery_refuses_tampering(self):
        self.source(turn('支付配置','已调整'))
        with mock.patch.object(cc,'recover',side_effect=[None,InterruptedError()]):
            with self.assertRaises(InterruptedError):
                cc.run(self.args)
        self.args.dry_run=True
        with self.assertRaisesRegex(cc.Hold,'recovery_required'):
            cc.run(self.args)
        self.args.dry_run=False
        stage=next(self.state.glob('stage-*'))
        stage.write_bytes(b'changed')
        with self.assertRaisesRegex(cc.Hold,'pending_payload_conflict'):
            cc.run(self.args)
        self.assertTrue((self.state/'pending.json').exists())
        self.assertFalse((self.state/'index.json').exists())

    def test_unfinished_or_foreign_and_clean_thread(self):
        tid=new_id()
        self.source(self.native(tid).replace(str(self.project).encode(),b'/other'),tid)
        self.source(turn('请处理订单','已处理'))
        self.source(event('task_started',turn_id='a')+event('task_complete',turn_id='a'))
        self.source(turn('未结束','仍在进行',False))
        result=cc.run(self.args)
        self.assertEqual(result['counts']['held_threads'],2)
        self.assertEqual(result['counts']['no_completed_jsonl'],1)
        self.assertEqual(result['sessions'],1)

    def test_short_remote_and_longer_remote(self):
        self.setup_cycle()
        sid='codex:'+self.skip
        item=self.remote[sid]
        item['boundaries']=[2]
        rows=item['rows']
        for sample in (rows[:1],rows+rows):
            wire=json.dumps([sid,item['project'],'test','codex',False,item['start'],
                             sample[-1][-1],len(sample),sample])
            with self.assertRaisesRegex(cc.Hold,'remote_conflict'):
                sync.remote_delta(lambda q:wire,self.remote,'test',set())

    def test_pinned_v2(self):
        rules=json.loads((BASE/'rules-v2.json').read_bytes())
        self.assertEqual(cc.sha(cc.policy.canonical(rules)),cc.policy.SECOND)
        rules['extra_exclusions']=['unexpected']
        cache=self.state/'policy.json'
        with self.assertRaises(ValueError):
            cc.policy.update(cache,'2|'+cc.encode(rules).hex())
        self.assertFalse(cache.exists())


if __name__ == '__main__':
    unittest.main()
