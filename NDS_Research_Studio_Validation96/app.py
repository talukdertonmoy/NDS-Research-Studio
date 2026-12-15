"""NDS research platform: same-origin private annotation, server-side scoring and audit."""
import os,json,sqlite3,secrets,hashlib,hmac,time,datetime,pathlib,argparse,sys,csv,io,re,copy
from contextlib import contextmanager
from fastapi import FastAPI,Request,HTTPException
from fastapi.responses import JSONResponse,FileResponse,Response
from fastapi.staticfiles import StaticFiles
from schema import SCHEMA,VERSION,STATUSES,ANCHORS
from training import LESSONS,PRACTICE,EXAM,GUIDED,PRACTICAL,PILOT
from validation import blank,validate,compute
from reliability import compare
import academy
from holistic import label_valid, mean_reference
ROOT=pathlib.Path(__file__).resolve().parent
DB=pathlib.Path(os.getenv('NDS_DB',ROOT/'instance'/'nds_validation96.sqlite3'))
SECURE=os.getenv('NDS_SECURE_COOKIE','0')=='1'; USERS=['A1','A2','B1','B2']; SESSION=12*3600
app=FastAPI(title='NDS Research Platform',docs_url=None,redoc_url=None,openapi_url=None)
app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')
SELECTION=json.loads((ROOT/'data/selection_manifest.json').read_text(encoding='utf-8'))
ORIGINAL_CORPUS=json.loads((ROOT/'data/corpus.json').read_text(encoding='utf-8'))
CORPUS=[p for p in ORIGINAL_CORPUS if p['id'] not in academy.RESERVED]
PAIRS={p['id']:dict(p,kind='production') for p in CORPUS}
for p in ORIGINAL_CORPUS:
 if p['id'] in academy.RESERVED:
  PAIRS[p['id']]=dict(p,kind='archived')
  alias=academy.RESERVED[p['id']]
  PAIRS[alias]=dict(p,id=alias,source_id=p['id'],kind='worked' if alias.startswith('WORKED') else 'practice',group='P',event_id=p['event_id'],category='Real news learning case')
for p in GUIDED:PAIRS[p['id']]=dict(p,kind='archived')
for p in PRACTICAL+PILOT:PAIRS[p['id']]=p
PRACTICE_IDS={k for k,v in PAIRS.items() if v['kind']=='practice'}
COURSE_IDS={l[0] for l in LESSONS}|set(academy.WORKED)

def course_done(c,u):
 return {x[0].split(':',1)[1] for x in c.execute('SELECT lesson FROM lessons WHERE user=? AND lesson LIKE ?',(u,academy.VERSION+':%'))}
def course_ready(c,u):return COURSE_IDS<=course_done(c,u)
def practice_ready(c,u):return PRACTICE_IDS<={x[0] for x in c.execute("SELECT pair FROM annotations WHERE user=? AND state='submitted'",(u,))}
def prior_dimension_work(data):
 return any(data.get('records',{}).values()) or any(x.get('status') or x.get('score') is not None or x.get('rationale') or x.get('reviewed') for x in data.get('dimensions',{}).values())
def english_text(x):
 # Flag Bangla script in human-written explanations; do not reject original article evidence.
 return isinstance(x,str) and not re.search(r'[\u0980-\u09FF]',x)


def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()
def dump(x):return json.dumps(x,ensure_ascii=False,separators=(',',':'),allow_nan=False)
def sha(x):return hashlib.sha256(x.encode()).hexdigest()
def password_hash(password,salt=None):
 salt=salt or secrets.token_hex(16);return salt+':'+hashlib.scrypt(password.encode(),salt=bytes.fromhex(salt),n=16384,r=8,p=1,dklen=32).hex()
def password_ok(pw,stored):
 try:return hmac.compare_digest(password_hash(pw,stored.split(':')[0]),stored)
 except Exception:return False
@contextmanager
def db():
 if not DB.exists():raise HTTPException(503,'Initialize the application database with python app.py init.')
 c=sqlite3.connect(DB,timeout=30);c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA busy_timeout=30000')
 try:
  study=c.execute("SELECT value FROM settings WHERE key='study_id'").fetchone()
  if not study or json.loads(study[0])!='validation96-v1.3':raise HTTPException(409,'Use a fresh Validation96 database. Do not reuse earlier study databases.')
  yield c;c.commit()
 except Exception:c.rollback();raise
 finally:c.close()
def audit(c,user,action,subject='',detail=None):c.execute('INSERT INTO audit(ts,user,action,subject,detail) VALUES(?,?,?,?,?)',(now(),user,action,subject,dump(detail or {})))
def setting(c,k,default=None):
 r=c.execute('SELECT value FROM settings WHERE key=?',(k,)).fetchone();return json.loads(r[0]) if r else default
def set_setting(c,k,v):c.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(k,dump(v)))
def init():
 DB.parent.mkdir(parents=True,exist_ok=True)
 if DB.exists():raise SystemExit('Database already exists; refusing to overwrite.')
 c=sqlite3.connect(DB);c.executescript('''PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;
 CREATE TABLE users(id TEXT PRIMARY KEY, role TEXT NOT NULL, password TEXT NOT NULL, approved INTEGER DEFAULT 0, pilot_approved INTEGER DEFAULT 0, must_change INTEGER DEFAULT 1);
 CREATE TABLE sessions(token TEXT PRIMARY KEY, user TEXT REFERENCES users(id), csrf TEXT NOT NULL, expires REAL NOT NULL);
 CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
 CREATE TABLE annotations(user TEXT REFERENCES users(id),pair TEXT, revision INTEGER NOT NULL, state TEXT NOT NULL, data TEXT NOT NULL, updated TEXT NOT NULL, version TEXT NOT NULL, PRIMARY KEY(user,pair));
 CREATE TABLE revisions(user TEXT,pair TEXT,revision INTEGER,state TEXT,data TEXT,ts TEXT,version TEXT,PRIMARY KEY(user,pair,revision));
 CREATE TABLE adjudications(pair TEXT PRIMARY KEY,data TEXT NOT NULL, rationale TEXT NOT NULL, ts TEXT NOT NULL, version TEXT NOT NULL);
 CREATE TABLE lessons(user TEXT,lesson TEXT,ts TEXT,PRIMARY KEY(user,lesson));
 CREATE TABLE exams(user TEXT,attempt INTEGER,answers TEXT,result TEXT,ts TEXT,PRIMARY KEY(user,attempt));
 CREATE TABLE audit(id INTEGER PRIMARY KEY,ts TEXT,user TEXT,action TEXT,subject TEXT,detail TEXT);
 CREATE TABLE login_fail(key TEXT PRIMARY KEY,count INTEGER,until REAL);
 CREATE TABLE feature_sets(id INTEGER PRIMARY KEY,created TEXT,body TEXT,sha TEXT);
 CREATE TABLE calibration_runs(id INTEGER PRIMARY KEY,created TEXT,body TEXT);
 ''');credentials={}
 for u in ['admin']+USERS:
  pw=secrets.token_urlsafe(18);credentials[u]=pw;c.execute('INSERT INTO users(id,role,password) VALUES(?,?,?)',(u,'admin' if u=='admin' else 'annotator',password_hash(pw)))
 set_setting(c,'study_id','validation96-v1.3');set_setting(c,'protocol_approved',False);set_setting(c,'protocol_version',VERSION);set_setting(c,'protocol_note','Validation-only protocol, bilingual worked examples and real pilot require supervisor review.');set_setting(c,'pilot_released',False);set_setting(c,'production_released',False);c.commit();c.close()
 try:os.chmod(DB,0o600)
 except OSError:pass
 p=DB.parent/'initial_credentials.json';p.write_text(json.dumps(credentials,indent=2));
 try:os.chmod(p,0o600)
 except OSError:pass
 print('Created',DB,'\nUnique initial passwords:',p,'\nChange all passwords on first sign-in. Keep the credentials file private; delete after distribution.')
@app.middleware('http')
async def headers(request,call_next):
 if request.method in ('POST','PUT','PATCH','DELETE'):
  try:
   if int(request.headers.get('content-length','0'))>40_000_000:return JSONResponse({'detail':'Request too large'},413)
  except ValueError:return JSONResponse({'detail':'Invalid request'},400)
 r=await call_next(request);r.headers['X-Content-Type-Options']='nosniff';r.headers['X-Frame-Options']='DENY';r.headers['Referrer-Policy']='no-referrer';r.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'";r.headers['Cache-Control']='no-store';return r
@app.get('/')
def home():return FileResponse(ROOT/'static/index.html')
@app.get('/health')
def health():
 with db() as c:c.execute('SELECT 1 FROM users LIMIT 1').fetchone()
 return {'status':'ok'}
def auth(req,c,admin=False,change_ok=False):
 tok=req.cookies.get('nds_session',''); r=c.execute('SELECT u.*,s.csrf,s.expires FROM sessions s JOIN users u ON s.user=u.id WHERE s.token=?',(sha(tok),)).fetchone()
 if not r or r['expires']<time.time():raise HTTPException(401,'Sign in required')
 if req.method not in ('GET','HEAD','OPTIONS') and not hmac.compare_digest(req.headers.get('x-csrf-token',''),r['csrf']):raise HTTPException(403,'Invalid CSRF token')
 if admin and r['role']!='admin':raise HTTPException(403,'Administrator only')
 if r['must_change'] and not change_ok:raise HTTPException(403,'Change your initial password first')
 return r
@app.post('/api/login')
async def login(req:Request):
 b=await req.json();u=str(b.get('username','')).strip();pw=str(b.get('password',''));key=sha((req.client.host if req.client else '')+'|'+u)
 with db() as c:
  fail=c.execute('SELECT * FROM login_fail WHERE key=?',(key,)).fetchone()
  if fail and fail['count']>=8 and fail['until']>time.time():return JSONResponse({'detail':'Too many attempts; retry later.'},429)
  r=c.execute('SELECT * FROM users WHERE id=?',(u,)).fetchone()
  if not r or not password_ok(pw[:1024],r['password']):
   n=fail['count']+1 if fail and fail['until']>time.time() else 1;c.execute('INSERT OR REPLACE INTO login_fail VALUES(?,?,?)',(key,n,time.time()+900));return JSONResponse({'detail':'Invalid credentials'},401)
  c.execute('DELETE FROM login_fail WHERE key=?',(key,));token=secrets.token_urlsafe(32);csrf=secrets.token_urlsafe(24);c.execute('DELETE FROM sessions WHERE expires<?',(time.time(),));c.execute('INSERT INTO sessions VALUES(?,?,?,?)',(sha(token),u,csrf,time.time()+SESSION));audit(c,u,'login');res=JSONResponse({'user':u,'role':r['role'],'csrf':csrf,'must_change':bool(r['must_change'])});res.set_cookie('nds_session',token,max_age=SESSION,httponly=True,secure=SECURE,samesite='strict',path='/');return res
@app.get('/api/me')
def me(req:Request):
 with db() as c:
  r=auth(req,c,change_ok=True);return {'user':r['id'],'role':r['role'],'csrf':r['csrf'],'must_change':bool(r['must_change']),'approved':bool(r['approved']),'pilot_approved':bool(r['pilot_approved']),'protocol_approved':setting(c,'protocol_approved'),'pilot_released':setting(c,'pilot_released'),'production_released':setting(c,'production_released'),'protocol_version':setting(c,'protocol_version')}
@app.post('/api/password')
async def change_pw(req:Request):
 b=await req.json();new=b.get('new','')
 with db() as c:
  r=auth(req,c,change_ok=True)
  if not password_ok(str(b.get('old',''))[:1024],r['password']) or not isinstance(new,str) or not 14<=len(new)<=256:raise HTTPException(400,'Current password must match; new password must be 14–256 characters.')
  c.execute('UPDATE users SET password=?,must_change=0 WHERE id=?',(password_hash(new),r['id']));c.execute('DELETE FROM sessions WHERE user=? AND token!=?',(r['id'],sha(req.cookies['nds_session'])));audit(c,r['id'],'password_change');return {'ok':True}
@app.post('/api/logout')
def logout(req:Request):
 with db() as c:
  r=auth(req,c,change_ok=True);c.execute('DELETE FROM sessions WHERE token=?',(sha(req.cookies.get('nds_session','')),));audit(c,r['id'],'logout')
 res=JSONResponse({'ok':True});res.delete_cookie('nds_session');return res
@app.get('/api/schema')
def schema(req:Request):
 with db() as c:auth(req,c);return {'schema':SCHEMA,'anchors':ANCHORS,'statuses':STATUSES,'version':setting(c,'protocol_version')}
MAX_EXAM_ATTEMPTS=3
def exam_history(c,u):
 return [dict(json.loads(row['result']),attempt=row['attempt']) for row in c.execute('SELECT attempt,result FROM exams WHERE user=? ORDER BY attempt',(u,))]
def next_exam_attempt(c,u):
 history=exam_history(c,u)
 if any(x['passed'] for x in history):raise HTTPException(409,'Exam already passed.')
 attempt=history[-1]['attempt']+1 if history else 1
 if attempt>MAX_EXAM_ATTEMPTS:raise HTTPException(409,'All three attempts used. Contact coordinator.')
 return attempt
@app.get('/api/training')
def training(req:Request):
 with db() as c:
  r=auth(req,c);u=r['id'];done=course_done(c,u);e=c.execute('SELECT result FROM exams WHERE user=? ORDER BY attempt DESC LIMIT 1',(u,)).fetchone()
  worked=[]
  if {l[0] for l in LESSONS}<=done or r['role']=='admin':
   for pid,case in academy.WORKED.items():
    row=copy.deepcopy(case);q=academy.WORKED_CHECKS[pid];row.update(id=pid,articles=PAIRS[pid]['articles'],check={k:q[k] for k in ('prompt','prompt_bn','options')},full_nds=round(100*sum(case['scores'].values())/16,2));worked.append(row)
  return {'lessons':academy.course(),'done':sorted(done),'worked':worked,'course_ready':course_ready(c,u),'practice_ready':practice_ready(c,u),'practice_count':sum(x[0] in PRACTICE_IDS for x in c.execute("SELECT pair FROM annotations WHERE user=? AND state='submitted'",(u,))),'exam_result':json.loads(e[0]) if e else None,'exam_history':exam_history(c,u),'max_exam_attempts':MAX_EXAM_ATTEMPTS,'approved':bool(r['approved']),'protocol_approved':setting(c,'protocol_approved'),'course_version':academy.VERSION,'academy_approved':setting(c,'academy_approved',False)}
@app.post('/api/lesson/{lid}')
async def lesson(lid:str,req:Request):
 body=await req.json()
 with db() as c:
  r=auth(req,c);u=r['id'];done=course_done(c,u);ids=[x[0] for x in LESSONS]
  if lid in ids:
   i=ids.index(lid)
   if not set(ids[:i])<=done:raise HTTPException(409,'Finish the earlier lessons first.')
   q=PRACTICE[i];why_bn=academy.WHY_BN[i]
  elif lid in academy.WORKED:
   if not set(ids)<=done or (lid=='WORKED-02' and 'WORKED-01' not in done):raise HTTPException(409,'Finish earlier training first.')
   q=academy.WORKED_CHECKS[lid];why_bn=q['why_bn']
  else:raise HTTPException(404)
  if type(body.get('answer')) is not int or not 0<=body['answer']<len(q['options']):raise HTTPException(400,'Choose an answer.')
  correct=body['answer']==q['answer'];audit(c,u,'training_check',lid,{'correct':correct,'course':academy.VERSION})
  if correct:c.execute('INSERT OR IGNORE INTO lessons VALUES(?,?,?)',(u,academy.VERSION+':'+lid,now()))
  return {'ok':correct,'correct':correct,'explanation':q['why'],'explanation_bn':why_bn,'course_ready':course_ready(c,u)}
@app.post('/api/practice/{qid}')
async def practice(qid:int,req:Request):
 # Old v1.1 ungated quiz API retired. Training checks are now attached to lessons.
 with db() as c:auth(req,c);raise HTTPException(410,'Use the versioned training lesson checks.')
@app.get('/api/exam')
def exam(req:Request):
 with db() as c:
  r=auth(req,c)
  if not setting(c,'protocol_approved') or not setting(c,'academy_approved',False):raise HTTPException(409,'Administrator must approve the protocol and revised bilingual academy first.')
  if not course_ready(c,r['id']) or not practice_ready(c,r['id']):raise HTTPException(409,'Finish all lessons, both worked examples and both real-news practice pairs first.')
  next_exam_attempt(c,r['id'])
  return [{'id':i,'dim':q['dim'],'prompt':q['prompt'],'prompt_bn':academy.EXAM_BN[i],'options':q['options']} for i,q in enumerate(EXAM)]
@app.post('/api/exam')
async def submit_exam(req:Request):
 b=await req.json();answers=b.get('answers',{})
 with db() as c:
  r=auth(req,c);c.execute('BEGIN IMMEDIATE')
  if not setting(c,'protocol_approved') or not setting(c,'academy_approved',False) or not course_ready(c,r['id']) or not practice_ready(c,r['id']):raise HTTPException(409,'Training, practice or approval incomplete')
  attempt=next_exam_attempt(c,r['id'])
  if type(b.get('attempt',1)) is not int or b.get('attempt',1)!=attempt:raise HTTPException(409,'Exam attempt changed. Reload the examination before submitting.')
  if attempt>1 and b.get('reviewed_training') is not True:raise HTTPException(400,'Review the training before retrying.')
  if not isinstance(answers,dict) or set(answers)!=set(map(str,range(len(EXAM)))):raise HTTPException(400,'Answer all questions')
  totals={};correct=0;critical=[]
  for i,q in enumerate(EXAM):
   a=answers[str(i)]
   if type(a)!=int or not 0<=a<len(q['options']):raise HTTPException(400,'Invalid answer')
   good=a==q['answer'];correct+=good;d=totals.setdefault(q['dim'],[0,0]);d[0]+=good;d[1]+=1
   if not good and q['critical']:critical.append(i+1)
  scores={k:round(100*a/b,1) for k,(a,b) in totals.items()};overall=round(100*correct/len(EXAM),1);passed=overall>=85 and all(scores[k]>=80 for k in ['D1','D2','D3','D4']) and not critical
  result={'overall':overall,'sections':scores,'critical_items':critical,'passed':passed,'n':len(EXAM),'attempt':attempt,'reviewed_training':attempt>1};c.execute('INSERT INTO exams VALUES(?,?,?,?,?)',(r['id'],attempt,dump(answers),dump(result),now()));audit(c,r['id'],'exam_submitted','exam-'+str(attempt),result);return result

def accessible(c,r,p):
 if r['role']=='admin':return True
 kind=p['kind'];u=r['id']
 if kind in ('worked','archived'):return False
 if kind=='practice':return course_ready(c,u)
 if not course_ready(c,u) or not practice_ready(c,u):return False
 if not setting(c,'academy_approved',False):return False
 if kind=='qualification':return any(x['passed'] for x in exam_history(c,u))
 if kind=='pilot':return bool(r['approved'] and setting(c,'pilot_released'))
 return bool(r['approved'] and r['pilot_approved'] and setting(c,'production_released') and p['group']==u[0])
def public_pair(p,admin=False):return {k:v for k,v in p.items() if k in ('id','group','category','kind','articles','source_id') or admin and k in ('event_id','prior_gate')}
def get_annotation(c,u,pid):
 row=c.execute('SELECT * FROM annotations WHERE user=? AND pair=?',(u,pid)).fetchone()
 return {'data':json.loads(row['data']),'revision':row['revision'],'state':row['state'],'updated':row['updated'],'version':row['version']} if row else {'data':blank(),'revision':0,'state':'draft','updated':None,'version':setting(c,'protocol_version')}
@app.get('/api/pairs')
def pairs(req:Request):
 with db() as c:
  r=auth(req,c);saved={x['pair']:x['state'] for x in c.execute('SELECT pair,state FROM annotations WHERE user=?',(r['id'],))};return [{'id':p['id'],'kind':p['kind'],'group':p['group'],'category':p['category'],'title':('Practice locked' if p['kind']=='practice' and not accessible(c,r,p) else p['articles']['A']['headline']),'state':saved.get(p['id'],'not_started'),'locked':not accessible(c,r,p)} for p in PAIRS.values() if r['role']=='admin' or (p['kind'] not in ('archived','worked') and (p['kind']!='production' or p['group']==r['id'][0]))]
@app.get('/api/pair/{pid}')
def pair(pid:str,req:Request):
 with db() as c:
  r=auth(req,c);p=PAIRS.get(pid)
  if not p or not accessible(c,r,p):raise HTTPException(404,'Pair not available to your account')
  a=get_annotation(c,r['id'],pid);a['holistic_required']=r['role']=='annotator' and a['state']!='submitted' and not a['data'].get('holistic') and not prior_dimension_work(a['data']);return {'pair':public_pair(p,r['role']=='admin'),'annotation':a}
@app.post('/api/pair/{pid}/holistic')
async def save_holistic(pid:str,req:Request):
 b=await req.json()
 with db() as c:
  r=auth(req,c);p=PAIRS.get(pid);u=r['id']
  if not p or r['role']!='annotator' or not accessible(c,r,p):raise HTTPException(403,'Not assigned or locked')
  c.execute('BEGIN IMMEDIATE');old=get_annotation(c,u,pid);data=old['data']
  if old['state']=='submitted' or data.get('holistic') or prior_dimension_work(data):raise HTTPException(409,'Overall judgment is locked or dimension work has already begun.')
  if b.get('revision')!=old['revision']:raise HTTPException(409,'Reload the pair before saving.')
  reason=b.get('reason','');scope=b.get('scope_flag') is True
  if not english_text(reason) or len(reason.strip())<15 or len(reason)>2000:raise HTTPException(400,'Write a short reason in English (15–2000 characters).')
  if scope:
   data['scope']='flagged';data['scope_reason']=reason;data['holistic']={'score':None,'reason':reason.strip(),'pre_dimension':True,'scope_flag':True,'prior_exposure':b.get('prior_exposure') is True,'timestamp':now()}
  else:
   v={'score':b.get('score'),'reason':reason.strip(),'pre_dimension':True,'prior_exposure':b.get('prior_exposure') is True,'timestamp':now()}
   if not label_valid(v):raise HTTPException(400,'Choose a whole number from 0 to 100 and give a reason.')
   data['holistic']=v
  rev=old['revision']+1;ts=now();version=setting(c,'protocol_version');raw=dump(data)
  c.execute('INSERT OR REPLACE INTO annotations VALUES(?,?,?,?,?,?,?)',(u,pid,rev,'draft',raw,ts,version));c.execute('INSERT INTO revisions VALUES(?,?,?,?,?,?,?)',(u,pid,rev,'draft',raw,ts,version));audit(c,u,'holistic_locked',pid,{'scope_flag':scope,'revision':rev});return {'data':data,'revision':rev}
@app.put('/api/pair/{pid}')
async def save_pair(pid:str,req:Request):
 b=await req.json();payload=b.get('data');submit=b.get('submit') is True
 with db() as c:
  r=auth(req,c);p=PAIRS.get(pid)
  if not p or r['role']!='annotator' or not accessible(c,r,p):raise HTTPException(403,'Not assigned or locked')
  c.execute('BEGIN IMMEDIATE');old=get_annotation(c,r['id'],pid)
  if old['state']=='submitted':raise HTTPException(409,'Submitted annotation is locked')
  if b.get('revision')!=old['revision']:raise HTTPException(409,'Revision conflict. Reload before saving to avoid overwriting.')
  if not isinstance(payload,dict):raise HTTPException(400,'Invalid annotation')
  previous=old['data'].get('holistic')
  if previous is None and not prior_dimension_work(old['data']):raise HTTPException(409,'Complete the independent overall score first.')
  if payload.get('holistic')!=previous:raise HTTPException(409,'The independent overall judgment cannot be changed.')
  errors=validate(payload,p,submit)
  if errors:raise HTTPException(422,errors[:40])
  if previous and previous.get('scope_flag') and payload.get('scope')!='flagged':raise HTTPException(409,'The scope flag was locked before dimension work. Contact the coordinator to resolve it.')
  # Human answers stay English; frozen evidence may contain any original characters.
  for typ,records in payload.get('records',{}).items():
   if isinstance(records,list):
    for row in records:
     if isinstance(row,dict) and any(isinstance(v,str) and not english_text(v) for k,v in row.items() if k!='id'):errors.append('Write annotation answers and reasons in English.')
  for x in payload.get('dimensions',{}).values():
   if isinstance(x,dict) and not english_text(x.get('rationale','')):errors.append('Write score reasons in English.')
  if not english_text(payload.get('notes','')) or not english_text(payload.get('scope_reason','')):errors.append('Write notes in English.')
  if errors:raise HTTPException(422,errors[:40])
  version=setting(c,'protocol_version');rev=old['revision']+1;state='submitted' if submit else 'draft';ts=now();data=dump(payload)
  c.execute('INSERT OR REPLACE INTO annotations VALUES(?,?,?,?,?,?,?)',(r['id'],pid,rev,state,data,ts,version));c.execute('INSERT INTO revisions VALUES(?,?,?,?,?,?,?)',(r['id'],pid,rev,state,data,ts,version));audit(c,r['id'],'submit' if submit else 'save',pid,{'revision':rev});return {'revision':rev,'state':state,'scores':compute(payload),'updated':ts}
@app.get('/api/admin/overview')
def overview(req:Request):
 with db() as c:
  auth(req,c,True);out=[]
  for u in USERS:
   r=c.execute('SELECT id,approved,pilot_approved FROM users WHERE id=?',(u,)).fetchone();x=dict(r);x['lessons']=len(course_done(c,u));e=c.execute('SELECT result FROM exams WHERE user=? ORDER BY attempt DESC LIMIT 1',(u,)).fetchone();x['exam']=json.loads(e[0]) if e else None;x['exam_history']=exam_history(c,u)
   completed={a['pair'] for a in c.execute("SELECT pair FROM annotations WHERE user=? AND state='submitted'",(u,))};x.update({k:sum(PAIRS[p]['kind']==k for p in completed) for k in ['practice','qualification','pilot','production']});out.append(x)
  return {'users':out,'protocol_approved':setting(c,'protocol_approved'),'protocol_version':setting(c,'protocol_version'),'protocol_note':setting(c,'protocol_note'),'pilot_released':setting(c,'pilot_released'),'production_released':setting(c,'production_released'),'pairs':len(CORPUS),'selection_counts':SELECTION['production_counts'],'selection_groups':SELECTION['group_counts'],'group_word_counts':SELECTION['group_word_counts'],'pilot_count':len(PILOT),'exposure_note':SELECTION['exposure_note'],'excluded':json.loads((ROOT/'data/excluded.json').read_text(encoding='utf-8')),'scope_flags':[p['id'] for p in CORPUS if p['prior_gate']!='EVENT_ALIGNMENT_PASS'],'adjudicated':sum(x[0] in {p['id'] for p in CORPUS} for x in c.execute('SELECT pair FROM adjudications')),'reserved':academy.RESERVED,'academy_approved':setting(c,'academy_approved',False),'academy_note':setting(c,'academy_note','')}
@app.post('/api/admin/academy-approval')
async def approve_academy(req:Request):
 b=await req.json()
 with db() as c:
  r=auth(req,c,True);note=str(b.get('note','')).strip()
  if setting(c,'academy_approved',False):raise HTTPException(409,'Revised academy approval is already locked.')
  if b.get('confirmed') is not True or len(note)<30:raise HTTPException(400,'Confirm expert review of revised bilingual lessons and worked examples; give a note (30 characters).')
  set_setting(c,'academy_approved',True);set_setting(c,'academy_note',note);audit(c,r['id'],'academy_approved',academy.VERSION,{'note':note});return {'ok':True}
@app.post('/api/admin/protocol')
async def protocol(req:Request):
 b=await req.json()
 with db() as c:
  r=auth(req,c,True)
  if setting(c,'protocol_approved'):raise HTTPException(409,'Protocol is locked. Version changes require a new study instance.')
  note=str(b.get('note','')).strip();v=str(b.get('version','')).strip()
  if len(note)<30 or not v or b.get('confirmed') is not True:raise HTTPException(400,'Record supervisor approval and version; confirm review of rubric, examples and key.')
  set_setting(c,'protocol_approved',True);set_setting(c,'protocol_version',v);set_setting(c,'protocol_note',note);audit(c,r['id'],'protocol_approved',v,{'note':note});return {'ok':True}
@app.get('/api/admin/keys')
def keys(req:Request):
 with db() as c:auth(req,c,True);return EXAM
@app.post('/api/admin/approve/{u}')
async def approve(u:str,req:Request):
 b=await req.json()
 with db() as c:
  r=auth(req,c,True);e=c.execute('SELECT result FROM exams WHERE user=? ORDER BY attempt DESC LIMIT 1',(u,)).fetchone();note=str(b.get('note','')).strip();practical={x['pair'] for x in c.execute("SELECT pair FROM annotations WHERE user=? AND state='submitted'",(u,))}
  if u not in USERS or not setting(c,'protocol_approved') or not setting(c,'academy_approved',False) or not e or not json.loads(e[0])['passed'] or not course_ready(c,u) or not practice_ready(c,u) or not {x['id'] for x in PRACTICAL}<=practical or len(note)<20:raise HTTPException(409,'Passing exam, all three practical submissions and documented expert review required.')
  c.execute('UPDATE users SET approved=1 WHERE id=?',(u,));audit(c,r['id'],'qualification_approved',u,{'note':note});return {'ok':True}
@app.post('/api/admin/release/{phase}')
async def release(phase:str,req:Request):
 b=await req.json()
 with db() as c:
  r=auth(req,c,True);note=str(b.get('note','')).strip()
  if len(note)<20:raise HTTPException(400,'Document review rationale (20 characters minimum).')
  if not setting(c,'academy_approved',False):raise HTTPException(409,'Approve the revised academy first.')
  if phase=='pilot':
   if c.execute("SELECT COUNT(*) FROM users WHERE role='annotator' AND approved=1").fetchone()[0]!=4 or not all(course_ready(c,u) and practice_ready(c,u) for u in USERS):raise HTTPException(409,'All four must be qualified and finish the revised training and practice.')
   set_setting(c,'pilot_released',True)
  elif phase=='production':
   if not setting(c,'pilot_released'):raise HTTPException(409,'Pilot not released')
   for u in USERS:
    completed={x[0] for x in c.execute("SELECT pair FROM annotations WHERE user=? AND state='submitted'",(u,))}
    if not course_ready(c,u) or not practice_ready(c,u) or not {p['id'] for p in PILOT}<=completed:raise HTTPException(409,'All four must complete the common pilot.')
   if b.get('confirmed') is not True:raise HTTPException(400,'Confirm pilot reliability and approval.')
   c.execute("UPDATE users SET pilot_approved=1 WHERE role='annotator'");set_setting(c,'production_released',True)
  else:raise HTTPException(404)
  audit(c,r['id'],'release',phase,{'note':note});return {'ok':True}
def submitted(c,pid):return {x['user']:json.loads(x['data']) for x in c.execute("SELECT user,data FROM annotations WHERE pair=? AND state='submitted'",(pid,))}
@app.get('/api/admin/review')
def review(req:Request):
 with db() as c:
  auth(req,c,True);a={x[0] for x in c.execute('SELECT pair FROM adjudications')};return [{'id':p['id'],'kind':p['kind'],'group':p['group'],'submitted':list(submitted(c,p['id'])),'adjudicated':p['id'] in a} for p in PAIRS.values()]
@app.get('/api/admin/review/{pid}')
def review_pair(pid:str,req:Request):
 with db() as c:
  auth(req,c,True);p=PAIRS.get(pid)
  if not p:raise HTTPException(404)
  annotations=submitted(c,pid);gold=c.execute('SELECT * FROM adjudications WHERE pair=?',(pid,)).fetchone();return {'pair':public_pair(p,True),'annotations':annotations,'scores':{u:compute(x) for u,x in annotations.items()},'machine_reference':next((z for z in SELECTION['rows'] if z['pair_id']==pid),None) if p['kind']=='production' else None,'adjudicated':{'data':json.loads(gold['data']),'rationale':gold['rationale']} if gold else None}
@app.post('/api/admin/adjudicate/{pid}')
async def adjudicate(pid:str,req:Request):
 b=await req.json();p=PAIRS.get(pid)
 with db() as c:
  r=auth(req,c,True);c.execute('BEGIN IMMEDIATE')
  if not p or p['kind']!='production':raise HTTPException(400,'Only main corpus is the research reference')
  if c.execute('SELECT 1 FROM adjudications WHERE pair=?',(pid,)).fetchone():raise HTTPException(409,'Reference already locked; preserve provenance.')
  if set(submitted(c,pid))!={p['group']+'1',p['group']+'2'}:raise HTTPException(409,'Both independent submissions required')
  data=b.get('data');note=str(b.get('rationale','')).strip();errors=validate(data,p,True)
  if len(note)<20:errors.append('Document adjudication rationale')
  if errors:raise HTTPException(422,errors[:40])
  c.execute('INSERT INTO adjudications VALUES(?,?,?,?,?)',(pid,dump(data),note,now(),setting(c,'protocol_version')));audit(c,r['id'],'adjudicated',pid,{'note':note});return {'ok':True,'scores':compute(data)}
@app.get('/api/admin/reliability')
def reliability(req:Request):
 with db() as c:
  auth(req,c,True);units={p['id']:submitted(c,p['id']) for p in PAIRS.values()};out={}
  for g in ['A','B']:out['Production '+g]=compare([units[p['id']] for p in CORPUS if p['group']==g],[g+'1',g+'2'])
  import itertools
  for a,b in itertools.combinations(USERS,2):out['Pilot '+a+'/'+b]=compare([units[p['id']] for p in PILOT],[a,b])
  return out
@app.get('/api/admin/export/{kind}')
def export(kind:str,req:Request):
 with db() as c:
  auth(req,c,True)
  if kind=='selection':
   data=SELECTION
  elif kind=='production_selection':
   return FileResponse(ROOT/'data/production_selection.csv',filename='production_selection.csv',media_type='text/csv')
  elif kind=='validation_comparison':
   # Do not compare a machine partial composite against a different human dimension set.
   dimensions=['D1','D2','D3','D4'];buf=io.StringIO();w=csv.writer(buf)
   w.writerow(['pair_id','event_id','group','machine_type','machine_pattern','human_type','human_pattern','human_scope','prior_exposure_reported','prior_practice_exposure_possible','reference_state']+['machine_'+d for d in dimensions]+['human_'+d for d in dimensions]+['human_'+d+'_status' for d in dimensions]+['machine_full','machine_partial','human_full','human_partial','human_score_on_machine_pattern','holistic_reference'])
   for r in SELECTION['rows']:
    if r['partition']!='production':continue
    pid=r['pair_id'];a=submitted(c,pid);gold=c.execute('SELECT data FROM adjudications WHERE pair=?',(pid,)).fetchone();h=json.loads(gold[0]) if gold else None;result=compute(h) if h else {};hs=result.get('scores',{});ms=r['machine_scores'];required=[d for d in dimensions if ms.get(d) is not None];matched=round(25*sum(hs[d] for d in required)/len(required),2) if len(required)>=2 and all(d in hs for d in required) else None
    exposure=any((x.get('holistic') or {}).get('prior_exposure') for x in a.values())
    w.writerow([pid,r['event_id'],r['group'],r['machine_type'],r['machine_pattern'],result.get('type'),result.get('pattern'),h.get('scope') if h else None,exposure,r['prior_practice_exposure_possible'],'adjudicated' if gold else 'awaiting_reference']+[ms.get(d) for d in dimensions]+[hs.get(d) for d in dimensions]+[h['dimensions'][d]['status'] if h else None for d in dimensions]+[r['machine_full'],r['machine_partial'],result.get('full'),result.get('partial'),matched,mean_reference(a) if h and h.get('scope')=='in_scope' else None])
   return Response(buf.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="validation_comparison.csv"'})
  elif kind=='reference':
   data=[{'pair_id':x['pair'],'event_id':PAIRS[x['pair']]['event_id'],'annotation':json.loads(x['data']),'scores':compute(json.loads(x['data'])),'adjudication_rationale':x['rationale'],'version':x['version'],'timestamp':x['ts'],'prior_exposure_reported':any((a.get('holistic') or {}).get('prior_exposure') for a in submitted(c,x['pair']).values()),'holistic_reference':mean_reference(submitted(c,x['pair'])) if json.loads(x['data']).get('scope')=='in_scope' else None} for x in c.execute('SELECT * FROM adjudications ORDER BY pair') if PAIRS.get(x['pair'],{}).get('kind')=='production']
  elif kind=='raw':data=[dict(x,data=json.loads(x['data']),pair_kind=PAIRS.get(x['pair'],{}).get('kind','legacy_unknown')) for x in c.execute('SELECT * FROM annotations ORDER BY user,pair')]
  elif kind=='revisions':data=[dict(x,data=json.loads(x['data']),pair_kind=PAIRS.get(x['pair'],{}).get('kind','legacy_unknown')) for x in c.execute('SELECT * FROM revisions ORDER BY user,pair,revision')]
  elif kind=='audit':data=[dict(x) for x in c.execute('SELECT * FROM audit ORDER BY id')]
  elif kind=='scores':
   buf=io.StringIO();w=csv.writer(buf);w.writerow(['pair_id','event_id','scope','D1','D2','D3','D4','D1_status','D2_status','D3_status','D4_status','type','pattern','full','partial','lower','upper','holistic_reference','prior_exposure_reported','version'])
   for x in c.execute('SELECT * FROM adjudications ORDER BY pair'):
    if PAIRS.get(x['pair'],{}).get('kind')!='production':continue
    d=json.loads(x['data']);s=compute(d);w.writerow([x['pair'],PAIRS[x['pair']]['event_id'],d['scope']]+[s['scores'].get(k) for k in ['D1','D2','D3','D4']]+[d['dimensions'][k]['status'] for k in ['D1','D2','D3','D4']]+[s.get(k) for k in ['type','pattern','full','partial','lower','upper']]+[mean_reference(submitted(c,x['pair'])) if d.get('scope')=='in_scope' else None,any((a.get('holistic') or {}).get('prior_exposure') for a in submitted(c,x['pair']).values()),x['version']])
   return Response(buf.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="reference_scores.csv"'})
  else:raise HTTPException(404)
  return Response(json.dumps(data,ensure_ascii=False,indent=2),media_type='application/json',headers={'Content-Disposition':f'attachment; filename="{kind}.json"'})
@app.get('/api/admin/holistic')
def holistic_center(req:Request):
 with db() as c:
  auth(req,c,True);rows=[];raw=[]
  for p in CORPUS:
   aa=submitted(c,p['id']);ref=mean_reference(aa)
   if ref is None or any(x.get('scope')!='in_scope' for x in aa.values()):continue
   raw.append({'pair_id':p['id'],'event_id':p['event_id'],'group':p['group'],'ratings':{u:x['holistic']['score'] for u,x in aa.items()},'mean':ref})
   adj=c.execute('SELECT data FROM adjudications WHERE pair=?',(p['id'],)).fetchone()
   if not adj:continue
   result=compute(json.loads(adj[0]));scores=result.get('scores',{})
   if result['type']=='FULL_4D' and len(scores)==4:rows.append({'pair_id':p['id'],'event_id':p['event_id'],'dimensions':[scores[d] for d in ['D1','D2','D3','D4']],'holistic':ref})
  from reliability import icc
  reliability={}
  for group in ['A','B']:
   rr=[z for z in raw if z['group']==group];a=[z['ratings'][group+'1'] for z in rr];b=[z['ratings'][group+'2'] for z in rr];reliability[group]={'n':len(rr),'icc':icc(a,b),'mae':sum(abs(x-y) for x,y in zip(a,b))/len(rr) if rr else None}
  return {'raw':raw,'rows':rows,'reliability':reliability,'fit':{'status':'not_run','reason':'Calibration and weight optimization are deferred for this study.'},'note':'Independent holistic labels are locked before dimension work; collect for validation and later analysis. No weight fitting is performed.'}
@app.get('/api/document/{name}')
def document(name:str,req:Request):
 with db() as c:auth(req,c)
 allowed={'plan':'NDS_Final_Automated_Pipeline_Plan.docx','codebook':'NDS_Human_Annotation_Codebook_v0.1.docx'}
 if name not in allowed:raise HTTPException(404)
 return FileResponse(ROOT/'data'/allowed[name],filename=allowed[name])
# Calibration admin routes registered below; importing this file does not initialize a DB.
# Calibration routes deliberately not registered in the validation-only study.
if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('command',choices=['init','serve']);parser.add_argument('--host',default='127.0.0.1');parser.add_argument('--port',type=int,default=8000);args=parser.parse_args()
 if args.command=='init':init()
 else:
  import uvicorn
  uvicorn.run(app,host=args.host,port=args.port)
