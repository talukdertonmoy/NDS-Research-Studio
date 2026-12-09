from statistics import median,mean
from schema import SCHEMA,STATUSES
from collections import defaultdict
import re,math
DIMS=['D1','D2','D3','D4']
def blank():return {'scope':'in_scope','scope_reason':'','records':{k:[] for k in SCHEMA},'dimensions':{k:{'status':'','score':None,'rationale':'','reviewed':False} for k in DIMS},'notes':''}
def check_span(s,pair):
 if not isinstance(s,dict) or s.get('side') not in ['A','B'] or s.get('field') not in ['headline','body']:return False
 t=pair['articles'][s['side']][s['field']]; a,b=s.get('start'),s.get('end')
 return type(a)==int and type(b)==int and 0<=a<b<=len(t) and t[a:b]==s.get('text') and bool(t[a:b].strip())
def side(r):return (r.get('span') or {}).get('side')
def validate(payload,pair,strict=False):
 if not isinstance(payload,dict):return ['Payload must be an object.']
 errors=[]; records=payload.get('records',{}); dims=payload.get('dimensions',{})
 if not isinstance(records,dict) or not isinstance(dims,dict) or set(records)!=set(SCHEMA) or set(dims)!=set(DIMS):return ['Schema mismatch.']
 calibration_only={'issue_links','duplicates','claim_links','context_links','role_links'}
 if any(records.get(k) for k in calibration_only):return ['Threshold-calibration comparison records are not part of this validation-only protocol.']
 index={}; 
 for typ,rs in records.items():
  if not isinstance(rs,list) or len(rs)>2000:return [f'Invalid record list: {typ}']
  for r in rs:
   if not isinstance(r,dict) or not isinstance(r.get('id'),str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}',r['id']) or r['id'] in index:return ['Invalid or duplicate record ID.']
   index[r['id']]=(typ,r)
 for typ,rs in records.items():
  for r in rs:
   pre=f'{typ}/{r["id"]}: '
   for f in SCHEMA[typ]['fields']:
    v=r.get(f['key']); k=f['kind']; missing=v is None or v==''
    if missing:
     if strict and f['required']:errors.append(pre+f['label']+' required')
     continue
    if k=='span' and not check_span(v,pair):errors.append(pre+'invalid evidence offset/text')
    elif isinstance(k,list) and v not in k:errors.append(pre+'invalid '+f['key'])
    elif isinstance(k,str) and k.startswith('@') and (not isinstance(v,str) or v not in index or index[v][0]!=k[1:]):errors.append(pre+'broken '+f['key']+' reference')
    elif k=='text' and (not isinstance(v,str) or len(v)>20000):errors.append(pre+'invalid text')
   if 'rationale' in r and not isinstance(r['rationale'],str):errors.append(pre+'rationale must be text')
   if not strict:continue
   def require(keys):
    for k in keys:
     if not r.get(k):errors.append(pre+k+' required for positive evidence')
   if typ=='issues' and r.get('eligible')=='yes':require(['cluster','description','prominence'])
   if typ=='claims' and r.get('eligible')=='yes':require(['cause','action','stance','provenance','explicitness','prominence'])
   if typ=='attributions' and r.get('resolution')=='resolved':require(['source','content'])
   if typ=='context_links' and r.get('link')=='yes':require(['claim','outcome'])
   if typ=='portrayals' and r.get('eligible')=='yes' and r.get('polarity')=='not_applicable':errors.append(pre+'eligible portrayal needs polarity or uncertainty')
   if typ=='portrayals' and r.get('eligible')=='no' and r.get('polarity') not in ('not_applicable','uncertain'):errors.append(pre+'ineligible portrayal cannot have a scored polarity')
   if typ in ['actor_links','role_links','issue_links','claim_links','duplicates'] and r.get('left')==r.get('right'):errors.append(pre+'self-link not permitted')
   if typ in ['actor_links','role_links'] and r.get('left') in index and r.get('right') in index and (side(index[r['left']][1])!='A' or side(index[r['right']][1])!='B'):errors.append(pre+'left must be A, right B')
   if typ in ['portrayals','attributions','context_links']:
    for key in ['actor','source','claim']:
     if r.get(key) in index and side(index[r[key]][1])!=side(r):errors.append(pre+'reference must be in the same article')
   if typ=='duplicates' and r.get('left') in index and r.get('right') in index:
    a,b=index[r['left']][1],index[r['right']][1]
    if r.get('duplicate')=='yes' and a.get('distinct')=='yes' and b.get('distinct')=='yes':errors.append(pre+'mark duplicate portrayal as not distinct')
    if side(a)!=side(b) or a.get('actor') not in index or b.get('actor') not in index or index[a['actor']][1].get('canonical')!=index[b['actor']][1].get('canonical'):errors.append(pre+'duplicates must concern same local actor')
   if typ=='attributions' and r.get('content') and side(r)!=r['content'].get('side'):errors.append(pre+'attributed content must be in same article')
 for d,x in dims.items():
  if not isinstance(x,dict):return errors+['Invalid dimension record']
  status=x.get('status'); v=x.get('score')
  if status and status not in STATUSES[d]:errors.append(d+': invalid status')
  if d!='D2' and v is not None and (type(v)!=int or not 0<=v<=4):errors.append(d+': expected ordinal integer 0–4')
  if status!='valid' and v is not None:errors.append(d+': unavailable score must be blank')
  if d=='D2' and v is not None:errors.append('D2 is derived; manual score must be blank')
  if not isinstance(x.get('rationale',''),str):errors.append(d+': rationale must be text')
 if payload.get('scope') not in ('in_scope','flagged'):errors.append('Invalid scope')
 if strict:
  if payload.get('scope')=='flagged':
   if not str(payload.get('scope_reason','')).strip():errors.append('Scope flag needs a reason')
   return errors
  for d,x in dims.items():
   if not x.get('reviewed') or not x.get('status') or not str(x.get('rationale','')).strip():errors.append(d+': review confirmation, status and rationale required')
   if d!='D2' and x.get('status')=='valid' and x.get('score') is None:errors.append(d+': numerical score required')
  if dims['D1'].get('status')=='valid':
   for s in ['A','B']:
    if not any(side(r)==s and r.get('eligible')=='yes' and r.get('prominence')=='primary' for r in records['issues']):errors.append('D1: primary issue evidence required for '+s)
  if dims['D3'].get('status')=='valid' and (dims['D3'].get('score') or 0)>0 and not any(r.get('eligible')=='yes' for r in records['claims']):errors.append('D3: positive divergence requires responsibility evidence')
  if dims['D4'].get('status')=='valid' and any(r.get('resolution')=='unresolved' for r in records['attributions']):errors.append('D4: unresolved attribution prevents valid score')
  if dims['D4'].get('status')=='valid' and (dims['D4'].get('score') or 0)>0 and not any(r.get('resolution')=='resolved' for r in records['attributions']):errors.append('D4: positive divergence requires attributed source evidence')
  d2,conflicts,shared=derive_d2(records)
  errors+=conflicts
  if dims['D2'].get('status')=='valid' and d2 is None:errors.append('D2: no comparable eligible actor portrayals')
  if dims['D2'].get('status')=='not_applicable' and shared:errors.append('D2: N/A conflicts with verified shared actors')
 return errors

def derive_d2(records):
 actors={r['id']:r for r in records.get('actors',[])}; values=defaultdict(list); seen=set(); errors=[]
 def key(a):return (side(a),a.get('canonical'))
 for p in records.get('portrayals',[]):
  a=actors.get(p.get('actor')); s=p.get('span') or {}; pol={'negative':-1,'neutral':0,'positive':1}.get(p.get('polarity'))
  if not a or pol is None or p.get('eligible')!='yes' or p.get('provenance')!='narrator' or p.get('distinct')!='yes':continue
  k=key(a); identity=(k,s.get('field'),s.get('start'),s.get('end'))
  if identity not in seen:values[k].append(pol);seen.add(identity)
 diffs=[]; useda=set(); usedb=set(); links=set(); shared=0
 for m in records.get('actor_links',[]):
  if m.get('equivalent')!='yes':continue
  a,b=actors.get(m.get('left')),actors.get(m.get('right'))
  if not a or not b:continue
  ka,kb=key(a),key(b)
  if (ka,kb) in links:continue
  links.add((ka,kb));shared+=1
  if ka in useda or kb in usedb:errors.append('D2: conflicting one-to-one actor identities');continue
  useda.add(ka);usedb.add(kb)
  if values[ka] and values[kb]:diffs.append(abs(median(values[ka])-median(values[kb])))
 return (round(2*mean(diffs),4) if diffs else None),errors,shared

def compute(payload):
 if payload.get('scope')=='flagged':return {'scores':{},'type':'SCOPE_REVIEW','full':None,'partial':None,'pattern':'','lower':None,'upper':None}
 dims=payload['dimensions']; d2,_,_=derive_d2(payload['records']); scores={}
 for d,x in dims.items():
  v=d2 if d=='D2' else x.get('score')
  if x.get('status')=='valid' and type(v) in (float,int) and math.isfinite(v) and 0<=v<=4:scores[d]=v
 n=len(scores); a=3 if dims['D2'].get('status')=='not_applicable' else 4; total=sum(scores.values()); full=n==a
 return {'scores':scores,'d2_derived':d2,'type':('FULL_D2_NA' if a==3 else 'FULL_4D') if full else (f'PARTIAL_{n}D' if n>=2 else 'DETECTION_ONLY' if n==1 else 'UNAVAILABLE'),'full':round(25*total/a,2) if full else None,'partial':round(25*total/n,2) if not full and n>=2 else None,'pattern':'+'.join(scores),'applicable':a,'coverage':n,'lower':round(25*total/a,2) if n else None,'upper':round(25*(total+4*(a-n))/a,2) if n else None}
