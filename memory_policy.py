"""Shared, local-only rule engine. Configuration is JSON data, never executable."""
from pathlib import Path
from collections import Counter,defaultdict
import os,re,unicodedata,hashlib,sys,json,base64,tempfile
FIRST='1798bc712205fc3731d114e9e4ca3f6ec2b8ccd3fb496b644beaab43e482bf67'
SECOND='c72475681d4316e4fd8b53989aff8487ebd547f97e5dbb25bfcca83b97f15e0a'
KEYS={'format','projects','business_terms','return_terms','no_implicit_return','patterns','extra_exclusions','max_characters','rescreen'}
NAMES={'OPTOUT','SYSTEM','SECRET','ASSIGN','DIRECT','CONTACT','INFRA','OPAQUE'}
VERSION=0
DIGEST=''
def need(ok):
 if not ok:raise ValueError('invalid memory policy')
def canonical(d):
 return json.dumps(d,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf8')
def unique(pairs):
 need(len(dict(pairs))==len(pairs))
 return dict(pairs)
def decode(blob):
 need(0<len(blob)<=65536)
 return json.loads(blob.decode('utf-8-sig'),object_pairs_hook=unique)
def project_group(name):
 return PROJECT_GROUPS.get(name)
def group(name):
 result=project_group(name)
 need(result is not None)
 return result
def pattern(s):
 need(type(s)==str and 0<len(s)<=10000 and '\0' not in s)
 p=re.compile(s)
 need(not p.search(''))
 return p
def activate(d,version):
 global PROJECT_GROUPS,MIX,TOPIC,NO_RETURN,MAX_CHARS,EXTRA,VERSION,DIGEST
 need(type(d)==dict and set(d)==KEYS and type(d['format'])==int and d['format']==1)
 need(type(version)==int and 0<version<2**63)
 need(d['rescreen']=='all_on_change' and type(d['max_characters'])==int and 100<=d['max_characters']<=120000)
 ps=d['patterns'];need(type(ps)==dict and set(ps)==NAMES)
 compiled={k:pattern(v) for k,v in ps.items()}
 need(compiled['DIRECT'].groups==compiled['ASSIGN'].groups==1)
 for key in ('projects','business_terms','return_terms'):
  tab=d[key];need(type(tab)==dict and len(tab)<=300)
  for k in tab:need(re.fullmatch('[a-zA-Z0-9_-]{1,60}',k))
 groups=d['business_terms'];need(d['projects'] and groups)
 for k in d['projects'].values():need(k in groups)
 need(set(d['return_terms'])<=set(groups))
 for x in [*groups.values(),*d['return_terms'].values()]:
  pattern(x);re.compile(x,re.I)
 need(type(d['no_implicit_return'])==list and set(d['no_implicit_return'])<=set(groups))
 need(type(d['extra_exclusions'])==list and len(d['extra_exclusions'])<=100)
 EXTRA=[pattern(s) for s in d['extra_exclusions']]
 PROJECT_GROUPS=d['projects'];MIX=groups;TOPIC=d['return_terms']
 NO_RETURN=set(d['no_implicit_return']);MAX_CHARS=d['max_characters']
 for key,p in compiled.items():globals()[key]=p
 DIGEST=hashlib.sha256(canonical(d)).hexdigest();VERSION=version
 for risky in ('MySQL 密码是example123','DB_PASS=sample','API_KEY=exampleValue','-----BEGIN PRIVATE KEY-----','Bearer example001','手机 13800000000','不共享','https://user:demo@example.invalid/'):
  need(unsafe(risky))
 return d
def load_rules(path):
 path=Path(path);need(path.is_file() and not path.is_symlink())
 d=decode(path.read_bytes())
 if type(d)==dict and set(d)=={'version','rules','sha256'}:
  rules=activate(d['rules'],d['version']);need(DIGEST==d['sha256'])
  return rules
 return activate(d,2 if hashlib.sha256(canonical(d)).hexdigest()==SECOND else 1)
def read_cache(path):
 d=decode(path.read_bytes());need(set(d)=={'version','rules','sha256'})
 activate(d['rules'],d['version']);need(DIGEST==d['sha256'])
 return d
def update(cache,wire):
 cache=Path(cache);need(not cache.is_symlink())
 old=read_cache(cache) if cache.exists() else None
 n,s=wire.strip().split('|')
 need(re.fullmatch('[1-9][0-9]{0,18}',n) and re.fullmatch('[0-9a-f]{2,131072}',s))
 d=decode(bytes.fromhex(s));v=int(n);activate(d,v)
 if v==1:need(DIGEST==FIRST)
 if v==2:need(DIGEST==SECOND)
 if old:
  need(v>=old['version'])
  if v==old['version']:
   need(DIGEST==old['sha256']);return old
 entry=dict(version=v,sha256=DIGEST,rules=d)
 blob=canonical(entry);need(len(blob)<=65536)
 with tempfile.NamedTemporaryFile(dir=cache.parent,delete=False) as f:
  f.write(blob);f.flush();os.fsync(f.fileno())
 try:os.replace(f.name,cache)
 finally:Path(f.name).unlink(missing_ok=True)
 return entry

def norm(text):
 return ''.join(c for c in unicodedata.normalize('NFKC',text) if unicodedata.category(c)!='Cf')


def literal(v):
 if v.startswith(('$env:', 'process.env.', 'os.environ', 'os.getenv(', 'System.getenv(', 'config.', 'settings.', 'props.', 'this.')):return False
 if re.fullmatch(r'(?i)(?:null|none|undefined|true|false|\*+|x{4,}|redacted|\[已隐藏\]|\[已脱敏\]|已脱敏|未配置|已配置|已隐藏|不显示|不回显|为空|留空|可选|必填)',v):return False
 return True

def sensitive_match(m):
 v=m[1];prefix=m[0][:-len(v)]
 if not literal(v) or v=="$":return False
 if prefix.endswith('是') and (v.startswith('否') or re.match(r'^(?:必填项?|可选项?|从(?:系统|后台|环境变量|数据库|配置)|由(?:系统|后台)|可以|需要|通过|不能|不需要|什么|多少|怎么|哪个|如何|用来|用于)',v)):return False
 if re.search('[:=]',prefix):return True
 if not re.search(r'[\w一-龥]',v) or re.fullmatch(r'\d\*{4,}\d',v):return False
 if '|' in prefix and re.search(r'[一-龥]',v) and not re.search(r'[a-zA-Z0-9]{4,}',v):return False
 if re.match(r'^[一-龥]+\]\(https?://',v):return False
 if re.search('[一-龥]',v) and not re.match(r'(?i)[a-z\d.!_@#$%^&-]{3,}',v):
  # Ordinary Chinese discussion after a space isn't an assignment.
  if not re.search(r'[:=为是]|改成|填入|换成|使用',prefix) and not re.search(r'[a-zA-Z0-9]{4,}',v):return False
 if re.fullmatch(r'(?i)[.*/:()\[\]_-]+|(?:配置|登录|加密|输入|认证|字段|按钮|使用|长度|校验|设置|为空|为空时|存在|启用|回显|更新|过期|生成|重置|管理|填写|支付|模式|状态|未设置|存储|验证|保存|掩码|过期时间|接口|格式|修改|不填|可用|有效期|无效|过期后|改动|清空|刷新|相关|请求|授权|刷新后|默认|检查|方式|敏感|明文|部分|参数|区域|的.*)',v):return False
 return True
def opaque(z):
 for match in OPAQUE.finditer(z):
  w=match[0]
  if re.fullmatch(r'[a-zA-Z_/-]+',w):continue
  if re.search(r'(?i)[a-f0-9]{32,}',w):return True
  if re.search(r'(?i)[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}',w):
   if re.search(r'(?i)\.(?:md|json|py|js|vue|tsx?|png|webp|jpe?g|mp4|svg|pdf|wav|ps1|txt)\b',z[match.end():match.end()+12]) or re.search('(?i)codex|visualizations|/work/|workspace',w):continue
   return True
  if '/' in w and not re.search('[+=]',w):
   # Path components are checked individually below.
   if max(map(len,w.split('/')))<24:continue
   if all(len(p)<24 or (re.fullmatch('[a-z0-9_-]+',p) and '-' in p and sum(c.isdigit() for c in p)<7) for p in w.split('/')):continue
   if re.search(r'(?i)(^|/)(?:src|work|admin|codex|components|java|static|assets|workspace|project-c|ui|images|pages|composables|views|audio|docs|admin|projects|visualizations)/',w) and not any(len(p)>=24 and sum(c.isdigit() for c in p)>=3 for p in w.split('/')):continue
  if len(w)>=40 or (sum(c.isdigit() for c in w)>=3 and sum(c.isalpha() for c in w)>=5):return True
 return False
def reason(text):
 return normalized_reason(norm(text))

def normalized_reason(z):
 if not z.strip() or len(z)>MAX_CHARS or SYSTEM.search(z):return 'structure'
 if any(p.search(z) for p in EXTRA):return "excluded"
 if OPTOUT.search(z):return 'private'
 if SECRET.search(z):return 'secret'
 for match in ASSIGN.finditer(z):
  if sensitive_match(match):return 'assignment'
 for match in DIRECT.finditer(z):
  if literal(match[1]) and (any(c.isdigit() for c in match[1]) or re.search(r'[^a-zA-Z_]',match[1])):return 'inline'
 if re.search(r'(?i)(?:mysql|数据库|服务器|ssh|root|redis|postgresql|登录)[ ]*(?:连接)?密码[a-zA-Z]{3,}',z):return 'inline'
 if CONTACT.search(z):return 'contact'
 if INFRA.search(z):return 'infrastructure'
 if opaque(z):return 'opaque'
 return ''
def unsafe(text):return bool(reason(text))

def is_mixed(name,text):
 return any(key!=group(name) and re.search(rule,text,re.I) for key,rule in MIX.items())
def visible(kind,raw):
 try:
  row=json.loads(raw)
  if row.get('type')!=kind:return
  if kind=='userMessage':
   if not row['content'] or any(i['type'] != 'text' for i in row['content']):return
   text='\n'.join(i['text'] for i in row['content'] if i['type']=='text')
   a=re.fullmatch(r'\s*<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>\s*',text,re.S)
   if a:
    qa=json.loads(a[1])
    if not qa or not isinstance(qa,list) or not all(isinstance(v.get('question'),str) and isinstance(v.get('answer'),str) for v in qa):return
    text='\n'.join('提问：'+v['question']+'\n本人回答：'+v['answer'] for v in qa)
  elif kind=='agentMessage' and row.get('phase') in (None,'final_answer','commentary'):
   text=row['text']
  else:return
  if type(text)==str and text.strip():return text
 except (ValueError,AttributeError,KeyError,TypeError):return
def read_turns(hist, tid):
    columns = {r[1] for r in hist.execute('pragma table_info(thread_items)')}
    start = 'i.started_at_ms' if 'started_at_ms' in columns else 'i.created_at_ms'
    turns = {k: [] for k, in hist.execute(
        "select turn_id from thread_turns where thread_id=? and status='completed'", (tid,))}
    rows = hist.execute(f"""select i.turn_id,i.rollout_ordinal,i.item_type,i.item_json,
        {start},i.item_id,i.created_at_ms from thread_items i
        where i.thread_id=? and i.item_type in ('userMessage','agentMessage')
        order by i.rollout_ordinal""", (tid,))
    for turn, pos, kind, raw, ms, key, created in rows:
        if turn not in turns:
            continue
        msg = json.loads(raw)
        need(msg.get('id', key) == key and key and ms == created)
        turns[turn].append((pos, kind, visible(kind, raw), ms, key, msg.get('phase')))
    return dict(sorted(turns.items(), key=lambda pair: pair[1][0][0] if pair[1] else -1))


def policy(name, turns, c, boundaries=None):
    c['turns'] += len(turns)
    chosen = []
    foreign = mixed = False
    home = group(name)
    blocked_values = set()
    for rows in turns.values():
        values = [norm(x[2] or '') for x in rows]
        text = '\n'.join(values)
        question = '\n'.join(v for v,x in zip(values, rows) if x[1] == 'userMessage')
        other_project = is_mixed(name, text)
        # Require the opening user and a concluding answer. Screen commentary too.
        incomplete = (not rows or rows[0][1] != 'userMessage' or not all(values)
                      or rows[-1][1] != 'agentMessage' or (len(rows[-1]) > 5 and rows[-1][5] not in (None, 'final_answer')))
        hold = next((r for v in values if (r := normalized_reason(v))), '')
        if not hold and len(values) > 1:
            hold = normalized_reason(text)
        if not hold and any(v in text for v in blocked_values):
            hold = 'repeat'
        if incomplete or hold or other_project:
            if other_project:
                mixed = True
                c['mixed_turns'] += 1
            else:
                c['unsupported' if incomplete else 'held_' + hold] += 1
            # A screened turn does not by itself imply a change of business.
            # Keep any existing boundary, plus explicit opt-out and cross-project limits.
            foreign = foreign or other_project or hold == 'private'
            # Labels in tables and diagrams (e.g. a one-digit cell or an AppID
            # heading) are not replay keys. An explicit assignment still counts.
            for match in ASSIGN.finditer(text):
                if not sensitive_match(match):
                    continue
                value = match[1]
                prefix = match[0][:-len(value)]
                explicit = re.search(r'[:=]|(?:是|为|改成|改为|设置为|填入|换成)[ \t]*$',prefix)
                if not explicit and (('|' in prefix and value.isdigit() and len(value) == 1) or re.fullmatch(
                        r'(?i)api|appid|mchid|app_id|mch_id|api_key|appsecret|openid|key',value)):
                    continue
                blocked_values.add(value)
            blocked_values.update(re.findall(r'(?<!\d)\d{6}(?!\d)', text))
            continue
        if foreign:
            if home in NO_RETURN or not re.search(MIX[home]+'|'+TOPIC.get(home,r'(?!)'), question, re.I):
                c['ambiguous_followup'] += 1
                continue
            foreign = False
        chosen.extend(rows)
        if boundaries is not None:
            boundaries.append(len(chosen))
        c['selected_turns'] += 1
    if mixed:
        c['mixed_threads'] += 1
    if chosen:
        c['selected_threads'] += 1
        c['selected_messages'] += len(chosen)
    return chosen


def main(args):
 mode,path=args[:2];path=Path(path)
 if mode=='accept':
  update(path,Path(args[2]).read_text(encoding='ascii'))
 elif mode=='status':read_cache(path)
 elif mode=='publish':
  d=decode(path.read_bytes());activate(d,1);data=canonical(d)
  need(len(data)<=18500)
  print(base64.b64encode(data).decode('ascii'));return
 elif mode=='seed':
  load_rules(path);need(VERSION==1 and DIGEST==FIRST)
 else:raise ValueError('unknown action')
 print(str(VERSION)+'|'+DIGEST)
if __name__=='__main__':
 try:main(sys.argv[1:])
 except Exception:
  print('Policy validation failed, upload paused.',file=sys.stderr);sys.exit(1)
