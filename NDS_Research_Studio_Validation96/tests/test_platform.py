import sys, pathlib, json, tempfile, copy
import pytest
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
import app as a
from fastapi.testclient import TestClient
from validation import blank,validate,compute
from training import EXAM,LESSONS,PRACTICAL,PILOT,PRACTICE
import academy
from holistic import fit_weights
from calibration import MODULES,BASE,PARAMETERS,predict,optimize,check_feature_set

@pytest.fixture()
def study(tmp_path,monkeypatch):
 monkeypatch.setattr(a,'DB',tmp_path/'db.sqlite3');a.init();creds=json.loads((tmp_path/'initial_credentials.json').read_text());clients={}
 for name,pw in creds.items():
  c=TestClient(a.app);r=c.post('/api/login',json={'username':name,'password':pw});assert r.status_code==200,r.text
  c.headers['x-csrf-token']=r.json()['csrf'];assert c.post('/api/password',json={'old':pw,'new':'private-test-password-2026'}).status_code==200;clients[name]=c
 yield clients
 for c in clients.values():c.close()
def span(p,s,field='headline',start=0,end=None):
 t=p['articles'][s][field];end=len(t) if end is None else end;return {'side':s,'field':field,'start':start,'end':end,'text':t[start:end]}
def annotation(p,score=0):
 d=blank()
 for s in 'AB':d['records']['issues'].append({'id':'i'+s,'span':span(p,s),'eligible':'yes','cluster':'i1','description':'Main issue','prominence':'primary','rationale':'Verified headline evidence.'})
 for k,v in d['dimensions'].items():v.update(status='valid',score=score if k=='D1' else 0 if k!='D2' else None,reviewed=True,rationale='Both sides reviewed; this is a synthetic test fixture.')
 d['dimensions']['D2']['status']='not_applicable'
 return d

def lock_holistic(c,pid,d=None,score=25):
 r=c.post('/api/pair/'+pid+'/holistic',json={'revision':0,'score':score,'reason':'Independent synthetic QA reading judgment.'});assert r.status_code==200,r.text
 if d is not None:d['holistic']=r.json()['data']['holistic']
 return r.json()['revision']
def post_pair(c,pid,d):
 d=copy.deepcopy(d);revision=lock_holistic(c,pid,d);return c.put('/api/pair/'+pid,json={'data':d,'revision':revision,'submit':True})
def complete_course(c):
 for i,(lid,*_) in enumerate(LESSONS):
  r=c.post('/api/lesson/'+lid,json={'answer':PRACTICE[i]['answer']});assert r.status_code==200 and r.json()['correct'],r.text
 for lid,q in academy.WORKED_CHECKS.items():
  r=c.post('/api/lesson/'+lid,json={'answer':q['answer']});assert r.status_code==200 and r.json()['correct'],r.text


def test_data_and_security(study):
 assert len(a.CORPUS)==96 and len(a.PAIRS)==115
 assert sum(x['group']=='A' for x in a.CORPUS)==48
 assert all(x['articles']['A']['body'].strip() and x['articles']['B']['body'].strip() for x in a.CORPUS)
 c=study['A1'];admin=study['admin'];assert c.get('/api/admin/overview').status_code==403
 assert c.get('/api/admin/keys').status_code==403
 assert c.get('/api/admin/export/raw').status_code==403
 ps=c.get('/api/pairs').json();assert len([p for p in ps if p['kind']=='production'])==48
 assert all(p['locked'] for p in ps if p['kind']=='production')
 assert a.SELECTION['production_counts']=={'FULL_4D':40,'PARTIAL_3D':30,'PARTIAL_2D':26}
 assert {x['pair_id'] for x in a.SELECTION['rows'] if x['machine_type']=='FULL_4D'}<={p['id'] for p in a.CORPUS}
 for g in ['A','B']:
  assert a.SELECTION['group_counts'][g]['FULL_4D']==20
 assert len(a.PILOT)==5
 assert c.get('/api/admin/export/selection').status_code==403
 assert c.get('/api/admin/export/production_selection').status_code==403
 assert admin.get('/api/admin/export/production_selection').status_code==200
 assert c.get('/api/admin/export/validation_comparison').status_code==403
 assert len(admin.get('/api/admin/export/validation_comparison').text.splitlines())==97
 other=next(p for p in a.CORPUS if p['group']=='B');assert c.get('/api/pair/'+other['id']).status_code==404
 assert c.post('/api/lesson/T01',headers={'x-csrf-token':'bad'},json={}).status_code==403
 assert c.get('/api/exam').status_code==409
 assert admin.get('/api/admin/overview').json()['pairs']==96
 assert c.get('/data/corpus.json').status_code==404

def test_score_rules():
 p=PRACTICAL[0];d=annotation(p);assert not validate(d,p,True);s=compute(d);assert s['type']=='FULL_D2_NA' and s['full']==0
 d['dimensions']['D3'].update(status='non_comparable',score=None);s=compute(d);assert s['type']=='PARTIAL_2D' and s['partial']==0 and s['full'] is None
 d['dimensions']['D4'].update(status='insufficient',score=None);assert compute(d)['type']=='DETECTION_ONLY'
 d=annotation(p);d['dimensions']['D2']['status']='valid'
 for s in 'AB':
  d['records']['actors'].append({'id':'a'+s,'span':span(p,s),'canonical':'owner','name':'owner','role':'management','rationale':'same test actor'})
  d['records']['portrayals'].append({'id':'p'+s,'span':span(p,s,'body',0,20),'actor':'a'+s,'eligible':'yes','provenance':'narrator','polarity':'positive' if s=='A' else 'negative','distinct':'yes','rationale':'test polarity'})
 d['records']['actor_links'].append({'id':'m','left':'aA','right':'aB','equivalent':'yes','rationale':'same actor'})
 assert not validate(d,p,True);assert compute(d)['scores']['D2']==4;assert compute(d)['full']==25
 d['records']['portrayals'][0]['span']['text']='fake';assert any('invalid evidence' in e for e in validate(d,p,True))

def test_workflow(study):
 admin=study['admin'];r=admin.post('/api/admin/protocol',json={'version':'QA-test-1','note':'Synthetic test protocol approval only, never research data.','confirmed':True});assert r.status_code==200,r.text
 assert admin.post('/api/admin/academy-approval',json={'note':'Synthetic reviewer approved draft materials for QA only.','confirmed':True}).status_code==200
 for u in a.USERS:
  c=study[u]
  complete_course(c)
  for pid in a.PRACTICE_IDS:assert post_pair(c,pid,annotation(a.PAIRS[pid])).status_code==200
  exam=c.get('/api/exam').json();assert all('answer' not in q for q in exam)
  r=c.post('/api/exam',json={'answers':{str(i):q['answer'] for i,q in enumerate(EXAM)}});assert r.status_code==200 and r.json()['passed']
  assert c.get('/api/exam').status_code==409
  for p in PRACTICAL:
   r=post_pair(c,p['id'],annotation(p));assert r.status_code==200,r.text
  r=admin.post('/api/admin/approve/'+u,json={'note':'Synthetic QA test review of practical records only.'});assert r.status_code==200,r.text
 assert admin.post('/api/admin/release/production',json={'note':'test before pilot completion','confirmed':True}).status_code==409
 assert admin.post('/api/admin/release/pilot',json={'note':'Synthetic testing of pilot release.'}).status_code==200
 for u in a.USERS:
  for p in PILOT:
   r=post_pair(study[u],p['id'],annotation(p));assert r.status_code==200,r.text
 assert admin.post('/api/admin/release/production',json={'note':'Synthetic test of release after common pilot.','confirmed':True}).status_code==200
 p=next(p for p in a.CORPUS if p['group']=='A');pid=p['id'];d=annotation(p)
 c=study['A1'];other=study['A2'];b=study['B1']
 assert b.get('/api/pair/'+pid).status_code==404
 assert c.put('/api/pair/'+pid,json={'data':d,'revision':0,'submit':False}).status_code==409
 rev=lock_holistic(c,pid,d);assert rev==1
 r=c.put('/api/pair/'+pid,json={'data':d,'revision':1,'submit':False});assert r.status_code==200,r.text
 assert c.put('/api/pair/'+pid,json={'data':d,'revision':1,'submit':False}).status_code==409
 assert other.get('/api/pair/'+pid).json()['annotation']['revision']==0
 pair_response=c.get('/api/pair/'+pid).json();assert not any(k.startswith('machine_') for k in pair_response['pair'])
 bad=copy.deepcopy(d);bad['records']['issue_links']=[{'id':'test'}]
 assert c.put('/api/pair/'+pid,json={'data':bad,'revision':2,'submit':False}).status_code==422
 assert c.put('/api/pair/'+pid,json={'data':d,'revision':2,'submit':True}).status_code==200
 assert c.put('/api/pair/'+pid,json={'data':d,'revision':3,'submit':False}).status_code==409
 assert admin.post('/api/admin/adjudicate/'+pid,json={'data':d,'rationale':'Synthetic test locked reference'}).status_code==409
 assert post_pair(other,pid,d).status_code==200
 assert admin.post('/api/admin/adjudicate/'+pid,json={'data':d,'rationale':'Synthetic test locked reference, no real data'}).status_code==200
 ref=admin.get('/api/admin/export/reference').json();assert len(ref)==1 and ref[0]['scores']['full']==0 and ref[0]['holistic_reference']==25
 assert admin.get('/api/admin/holistic').json()['raw'][0]['mean']==25
 import csv,io
 comp=list(csv.DictReader(io.StringIO(admin.get('/api/admin/export/validation_comparison').text)));record=next(x for x in comp if x['pair_id']==pid);assert record['reference_state']=='adjudicated' and record['holistic_reference']=='25.0'
 assert admin.get('/api/admin/reliability').json()['Production A']['D1']['joint_submissions']==1
 assert admin.post('/api/admin/calibrate',json={}).status_code==404

def test_calibration_gate_search():
 assert len(PARAMETERS)==33
 # synthetic only, independent event groups; avoid registering as real research features
 rows=[]
 for i in range(20):
  rows.append({'module':'d1_cluster','group':str(i),'y':'yes' if i<10 else 'no','x':{'similarity':.72 if i<10 else .64}})
 result=optimize({'rows':rows,'reference_sha256':'test','provenance':{}},['d1_cluster']);r=result['modules'][0];assert r['status']=='candidate_selected' and r['development_metric']==1
 assert result['config']['task_thresholds_status']=='PROVISIONAL_UNVALIDATED';assert result['config']['event_alignment']['threshold']==.68
 result=optimize({'rows':rows[:2],'reference_sha256':'test','provenance':{}},['d1_cluster']);assert result['modules'][0]['status']=='insufficient_evidence'


def test_academy_holistic_and_archive(study):
 c=study['A1'];admin=study['admin'];other=study['A2'];p=a.PAIRS['REAL-P01'];pid=p['id']
 assert not set(academy.RESERVED)&{x['id'] for x in a.CORPUS}
 assert c.get('/api/training').json()['worked']==[]
 assert c.get('/api/pair/'+pid).status_code==404
 assert c.post('/api/lesson/T02',json={'answer':0}).status_code==409
 wrong=(PRACTICE[0]['answer']+1)%len(PRACTICE[0]['options']);assert not c.post('/api/lesson/T01',json={'answer':wrong}).json()['correct']
 assert c.get('/api/training').json()['done']==[]
 complete_course(c);t=c.get('/api/training').json();assert t['course_ready'] and len(t['worked'])==2 and t['practice_count']==0
 assert all('answer' not in w['check'] for w in t['worked'])
 for w in t['worked']:
  assert w['full_nds']==sum(w['scores'].values())*6.25
  for detail in w['details']:
   for side,field,q in detail[-1]:assert q in w['articles'][side][field]
 assert c.get('/api/pair/'+pid).json()['annotation']['holistic_required']
 assert other.get('/api/pair/'+pid).status_code==404
 assert c.get('/api/exam').status_code==409
 assert c.post('/api/pair/'+pid+'/holistic',json={'revision':0,'score':31,'reason':'বাংলা উত্তর লেখা যাবে না।'}).status_code==400
 d=annotation(p);rev=lock_holistic(c,pid,d,31);assert not c.get('/api/pair/'+pid).json()['annotation']['holistic_required']
 assert c.post('/api/pair/'+pid+'/holistic',json={'revision':rev,'score':99,'reason':'Independent changed answer is forbidden.'}).status_code==409
 forged=copy.deepcopy(d);forged['holistic']['score']=99
 assert c.put('/api/pair/'+pid,json={'data':forged,'revision':rev,'submit':False}).status_code==409
 wrong=copy.deepcopy(d);wrong['dimensions']['D1']['rationale']='বাংলা কারণ'
 assert c.put('/api/pair/'+pid,json={'data':wrong,'revision':rev,'submit':False}).status_code==422
 assert c.put('/api/pair/'+pid,json={'data':d,'revision':rev,'submit':True}).status_code==200
 assert c.get('/api/training').json()['practice_count']==1
 assert admin.get('/api/admin/export/reference').json()==[]
 assert admin.get('/api/admin/export/raw').json()[0]['pair_kind']=='practice'
 # A previous protocol's legacy annotations on a now-reserved original ID remain in raw data,
 # but cannot be used in research exports or weight fitting.
 with a.db() as conn:
  source='TONMOY_E0046';conn.execute('INSERT INTO adjudications VALUES(?,?,?,?,?)',(source,json.dumps(annotation(a.PAIRS[source])), 'Legacy QA row',a.now(),'old'))
 assert admin.get('/api/admin/export/reference').json()==[]
 assert admin.get('/api/admin/holistic').json()['fit']['status']=='not_run'

def test_weight_fit():
 import numpy as np
 rng=np.random.default_rng(7);rows=[]
 for i in range(40):
  x=rng.integers(0,5,4).tolist();rows.append({'pair_id':str(i),'event_id':'e'+str(i//2),'dimensions':x,'holistic':25*sum(v*w for v,w in zip(x,[.1,.2,.3,.4]))})
 result=fit_weights(rows);assert result['status']=='provisional_development_candidate',result
 assert result['weights']==dict(zip(['D1','D2','D3','D4'],[.1,.2,.3,.4]))
 assert result['optimized_weights_cv']['MAE']<1e-8
 assert result['equal_weights_cv']['MAE']>0
 assert len(set(sum([x['validation_events'] for x in result['folds']],[])))==20
