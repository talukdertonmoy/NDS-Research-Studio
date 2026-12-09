"""Evidence-level calibration on explicitly aligned machine feature observations.
All searches are development-only. Local gate results do not establish end-to-end validation.
"""
import json,math,hashlib,copy,itertools,random,time,pathlib
from collections import Counter,defaultdict
from fastapi import Request,HTTPException
from fastapi.responses import Response
ROOT=pathlib.Path(__file__).resolve().parent
BASE=json.loads((ROOT/'data/prior_config.json').read_text())
# Module: parameter names, label source, required features. Booleans encoded as 0/1.
def m(dim,keys,record,field,features,objective='binary',note=''):
 return {'dim':dim,'keys':keys.split(),'record':record,'field':field,'features':features.split(),'objective':objective,'note':note}
MODULES={
 'd1_cluster':m('D1','within_article_merge_threshold','issue_links','equivalent','similarity',note='Centroid candidate gate. A fixed candidate table cannot replace greedy reclustering.'),
 'd1_match':m('D1','issue_match_threshold context_min_shared_lemmas context_min_lemma_overlap','issue_links','equivalent','similarity context_present shared_entity shared_lemmas overlap',note='Joint local match gate; replay cluster and assignment changes.'),
 'd1_prominence':m('D1','developed_clause_min_words','issues','prominence','sentences paragraphs longest_words primary','macro'),
 'd2_span':m('D2','min_scored_span_words','portrayals','eligible','words other_gates'),
 'd2_identity':m('D2','identity_min_shared_event_terms identity_min_event_overlap identity_min_shared_role_terms','actor_links','equivalent','name_candidate shared_event overlap shared_role categories_conflict'),
 'd2_duplicate':m('D2','near_duplicate_jaccard','duplicates','duplicate','jaccard'),
 'd3_nli':m('D3','entailment_min contradiction_min','claim_links','directional','entailment contradiction','macro','Directional NLI gate only; the full responsibility rule also needs same-outcome and contextual incompatibility.'),
 'd3_outcome':m('D3','outcome_match_threshold outcome_match_high_semantic_threshold outcome_match_min_token_overlap distinct_outcome_max_similarity','claim_links','outcome','similarity overlap specific informative disjoint','macro'),
 'd3_cause':m('D3','cause_match_threshold','claim_links','cause','similarity'),
 'd3_cluster':m('D3','within_article_outcome_match_threshold','claim_links','outcome','similarity overlap specific cause_similarity','binary','Within-article outcome AND cause grouping gate; replay ordered grouping.'),
 'd3_candidate':m('D3','hybrid_candidate_entailment_min hybrid_candidate_neutral_margin','claims','eligible','entailment neutral contradiction slots deterministic'),
 'd3_context':m('D3','hybrid_context_entailment_min hybrid_context_margin','context_links','link','entailment margin top unique deterministic eligible'),
 'd3_implicit':m('D3','hybrid_implicit_outcome_entailment_min hybrid_implicit_outcome_neutral_margin','context_links','implicit','entailment neutral contradiction eligible selected'),
 'd4_role':m('D4','role_match_threshold descriptor_weight description_weight','role_links','equivalent','descriptor description contribution shared_terms has_content',note='Local weighted similarity + contextual gate; replay one-to-one assignment.'),
 'd4_context':m('D4','role_context_min_similarity role_context_strong_similarity role_context_min_shared_terms','role_links','context','contribution shared_terms has_content'),
 'd4_prominence':m('D4','dominant_share_min supporting_min_words supporting_min_attributions','sources','prominence','in_headline in_lead share words attributions','macro'),
}
PARAMETERS={f'{m["dim"]}.{k}':BASE[m['dim']][k] for m in MODULES.values() for k in m['keys']}
assert len(PARAMETERS)==33

def predict(module,x,cfg):
 c=cfg[MODULES[module]['dim']]
 def out(v):return 'yes' if v else 'no'
 if module=='d1_cluster':return out(x['similarity']>=c['within_article_merge_threshold'])
 if module=='d1_match':return out(x['similarity']>=c['issue_match_threshold'] and x['context_present'] and (x['shared_entity'] or x['shared_lemmas']>=c['context_min_shared_lemmas'] or x['overlap']>=c['context_min_lemma_overlap']))
 if module=='d1_prominence':return 'primary' if x['primary'] else 'substantive' if x['sentences']>=c['substantive_min_sentences'] or x['paragraphs']>=c['substantive_min_paragraphs'] or x['longest_words']>=c['developed_clause_min_words'] else 'passing'
 if module=='d2_span':return out(x['other_gates'] and x['words']>=c['min_scored_span_words'])
 if module=='d2_identity':
  k=c['identity_min_shared_event_terms'];return out(x['name_candidate'] and x['shared_event']>=k and (x['overlap']>=c['identity_min_event_overlap'] or x['shared_event']>=2*k) and (not x['categories_conflict'] or x['shared_role']>=c['identity_min_shared_role_terms']))
 if module=='d2_duplicate':return out(x['jaccard']>=c['near_duplicate_jaccard'])
 if module=='d3_nli':
  e=x['entailment']>=c['entailment_min'];q=x['contradiction']>=c['contradiction_min'];return 'entailment' if e and not q else 'contradiction' if q and not e else 'neutral' if not e and not q else 'conflict'
 if module=='d3_outcome':
  if x['specific'] and (x['similarity']>=c['outcome_match_high_semantic_threshold'] or (x['similarity']>=c['outcome_match_threshold'] and x['overlap']>0 and x['overlap']>=c['outcome_match_min_token_overlap'])):return 'same'
  if x['specific'] and x['informative'] and x['disjoint'] and x['similarity']<=c['distinct_outcome_max_similarity']:return 'different'
  return 'unresolved'
 if module=='d3_cause':return out(x['similarity']>=c['cause_match_threshold'])
 if module=='d3_cluster':return out(x['specific'] and x['cause_similarity']>=c['cause_match_threshold'] and (x['similarity']>=c['outcome_match_high_semantic_threshold'] or (x['similarity']>=c['within_article_outcome_match_threshold'] and x['overlap']>=c['outcome_match_min_token_overlap'])))
 if module=='d3_candidate':return out(x['deterministic'] or (x['slots'] and x['entailment']>=c['hybrid_candidate_entailment_min'] and x['entailment']-max(x['neutral'],x['contradiction'])>=c['hybrid_candidate_neutral_margin']))
 if module=='d3_context':return out(x['eligible'] and (x['deterministic'] or (x['top'] and x['entailment']>=c['hybrid_context_entailment_min'] and (x['unique'] or x['margin']>=c['hybrid_context_margin']))))
 if module=='d3_implicit':return out(x['eligible'] and x['selected'] and x['entailment']>=c['hybrid_implicit_outcome_entailment_min'] and x['entailment']-max(x['neutral'],x['contradiction'])>=c['hybrid_implicit_outcome_neutral_margin'])
 if module=='d4_role':
  s=(c['descriptor_weight']*x['descriptor']+c['description_weight']*x['description'])/(c['descriptor_weight']+c['description_weight']);return out(x['has_content'] and s>=c['role_match_threshold'] and (x['contribution']>=c['role_context_strong_similarity'] or (x['contribution']>=c['role_context_min_similarity'] and x['shared_terms']>=c['role_context_min_shared_terms'])))
 if module=='d4_context':return out(x['has_content'] and (x['contribution']>=c['role_context_strong_similarity'] or (x['contribution']>=c['role_context_min_similarity'] and x['shared_terms']>=c['role_context_min_shared_terms'])))
 if module=='d4_prominence':return 'dominant' if x['in_headline'] or x['in_lead'] or (x['share']>=c['dominant_share_min'] and x['attributions']>=2) else 'supporting' if x['words']>=c['supporting_min_words'] or x['attributions']>=c['supporting_min_attributions'] else 'passing'
 raise ValueError(module)

def metric(y,p,objective):
 labels=['yes'] if objective=='binary' else sorted(set(y))
 def f(l):
  tp=sum(a==l and b==l for a,b in zip(y,p));fp=sum(a!=l and b==l for a,b in zip(y,p));fn=sum(a==l and b!=l for a,b in zip(y,p));return 2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else 0
 return sum(f(l) for l in labels)/len(labels) if labels else 0

def grids(module,cfg):
 m=MODULES[module];keys=[k for k in m['keys'] if k!='description_weight'];base=cfg[m['dim']];values=[]
 for k in keys:
  v=base[k]
  if k=='descriptor_weight':xs=[i/10 for i in range(11)]
  elif isinstance(v,int):xs=sorted({max(1,v-2),max(1,v-1),v,v+1,v+2} if v<10 else {max(1,v-10),max(1,v-5),v,v+5,v+10})
  else:xs=sorted({round(max(0,min(1,v+d)),3) for d in [-.15,-.075,0,.075,.15]})
  values.append(xs)
 for vs in itertools.product(*values):
  p=dict(zip(keys,vs));
  if 'descriptor_weight' in p:p['description_weight']=round(1-p['descriptor_weight'],6)
  c=base|p
  if m['dim']=='D3' and not c['distinct_outcome_max_similarity']<c['outcome_match_threshold']<=c['outcome_match_high_semantic_threshold']:continue
  if m['dim']=='D4' and c['role_context_min_similarity']>c['role_context_strong_similarity']:continue
  yield p

def label_for(module,r,direction=None):
 m=MODULES[module];v=r.get(m['field'])
 if m['field']=='directional':v=r.get(direction) if direction in ('ab','ba') else None
 if module=='d3_cluster':v=('yes' if v=='same' and r.get('cause')=='yes' else 'no' if v=='different' or r.get('cause')=='no' else None)
 if module=='d3_context':v={'yes':'yes','no':'no','no_link':'no','ambiguous':'no'}.get(v)
 if v in (None,'uncertain',''):return None
 return v

def check_feature_set(body,refs,pairs):
 if not isinstance(body,dict) or not isinstance(body.get('rows'),list) or len(body['rows'])>50000:raise ValueError('Expected object with rows (max 50,000).')
 provenance=body.get('provenance');
 if not isinstance(provenance,dict) or not all(provenance.get(k) for k in ('method','pipeline_source_sha256','model_revisions','candidate_sampling','text_mapping')):raise ValueError('Provenance must include method, pipeline_source_sha256, model_revisions, candidate_sampling and text_mapping.')
 actual=hashlib.sha256((ROOT/'pipeline/nds_pipeline_corrected_v1.11.0.py').read_bytes()).hexdigest()
 if provenance['pipeline_source_sha256']!=actual:raise ValueError('Feature source fingerprint does not match bundled pipeline.')
 rows=[];seen=set();skipped=0
 for i,o in enumerate(body['rows']):
  module=o.get('module');pid=o.get('pair_id');rid=o.get('record_id');direction=o.get('direction');x=o.get('features');m=MODULES.get(module)
  if not m or pid not in refs or pairs[pid]['kind']!='production' or refs[pid]['scope']!='in_scope':raise ValueError(f'Row {i+1}: invalid module or unadjudicated/scope-excluded pair.')
  rs={r['id']:r for r in refs[pid]['records'][m['record']]};r=rs.get(rid)
  if not r:raise ValueError(f'Row {i+1}: reference record ID not found in {m["record"]}.')
  ident=(module,pid,rid,direction)
  if ident in seen:raise ValueError(f'Row {i+1}: duplicate observation.')
  seen.add(ident)
  if not isinstance(x,dict) or set(m['features'])-set(x) or any(type(x[k]) not in (int,float,bool) or not math.isfinite(float(x[k])) for k in m['features']):raise ValueError(f'Row {i+1}: invalid features; requires {m["features"]}')
  y=label_for(module,r,direction)
  if y is None:skipped+=1;continue
  # Check side for local vs cross comparison when references expose source spans.
  if module in ('d1_cluster','d1_match','d3_cluster','d3_outcome'):
   kind='issues' if module.startswith('d1') else 'claims'; lookup={z['id']:z for z in refs[pid]['records'][kind]};a=lookup.get(r.get('left'));b=lookup.get(r.get('right'))
   if not a or not b or ((a['span']['side']==b['span']['side'])!=(module in ('d1_cluster','d3_cluster'))):raise ValueError(f'Row {i+1}: wrong within/cross article comparison.')
  rows.append({'module':module,'pair_id':pid,'record_id':rid,'direction':direction,'group':pairs[pid]['event_id'],'y':y,'x':{k:x[k] for k in m['features']}})
 return {'provenance':provenance,'rows':rows,'skipped_uncertain':skipped,'reference_sha256':hashlib.sha256(json.dumps(refs,sort_keys=True,ensure_ascii=False).encode()).hexdigest()}

def optimize(dataset,selected=None):
 """Grouped fold selection and outer-fold evaluation. Sequential stages; no false freeze."""
 cfg=copy.deepcopy(BASE);results=[];selected=set(selected or MODULES)
 for module,m in MODULES.items():
  if module not in selected:continue
  rows=[r for r in dataset['rows'] if r['module']==module];groups=sorted(set(r['group'] for r in rows));counts=Counter(r['y'] for r in rows)
  if len(groups)<5 or len(counts)<2 or min(counts.values(),default=0)<5:
   results.append({'module':module,'status':'insufficient_evidence','rows':len(rows),'groups':len(groups),'labels':dict(counts)});continue
  # Fixed deterministic event grouping. Ensure each training fold contains all observed classes.
  random.Random(13).shuffle(groups);folds={g:i%5 for i,g in enumerate(groups)};train=[[i for i,r in enumerate(rows) if folds[r['group']]!=f] for f in range(5)];test=[[i for i,r in enumerate(rows) if folds[r['group']]==f] for f in range(5)]
  if any(len({rows[i]['y'] for i in idx})!=len(counts) for idx in train):results.append({'module':module,'status':'insufficient_class_support_in_folds','rows':len(rows),'groups':len(groups),'labels':dict(counts)});continue
  candidates=list(grids(module,cfg));base={k:cfg[m['dim']][k] for k in m['keys']};candidates.insert(0,base)
  y=[r['y'] for r in rows];obj=m['objective'];best_outer=[(-1,None,None)]*5;best=(-1,None,None);history=[]
  for params in candidates:
   cc=cfg|{m['dim']:cfg[m['dim']]|params};pred=[predict(module,r['x'],cc) for r in rows];s=metric(y,pred,obj);history.append({'parameters':params,'development_metric':round(s,6)})
   # First candidate is default; ties retain earliest, not arbitrarily highest threshold.
   if s>best[0]+1e-12:best=(s,params,pred)
   for f,idx in enumerate(train):
    score=metric([y[i] for i in idx],[pred[i] for i in idx],obj)
    if score>best_outer[f][0]+1e-12:best_outer[f]=(score,params,pred)
  oof=['']*len(rows);fold_info=[]
  for f,(_,p,pred) in enumerate(best_outer):
   for i in test[f]:oof[i]=pred[i]
   fold_info.append({'fold':f,'test_groups':[g for g in groups if folds[g]==f],'parameters':p,'metric':metric([y[i] for i in test[f]],[pred[i] for i in test[f]],obj)})
  # Sequential local gates do not constitute nested validation of the whole sequence.
  cfg[m['dim']].update(best[1]);results.append({'module':module,'status':'candidate_selected','rows':len(rows),'groups':len(groups),'labels':dict(counts),'default':base,'candidate':best[1],'default_metric':history[0]['development_metric'],'development_metric':best[0],'local_grouped_oof_metric':metric(y,oof,obj),'folds':fold_info,'history':history,'note':m['note']})
 cfg['task_thresholds_status']='PROVISIONAL_UNVALIDATED';cfg['task_thresholds_validation']=None;cfg['task_thresholds_version']=None;cfg['task_thresholds_note']='Local evidence-gate search only. Full actual pipeline replay and independent evaluation required.'
 return {'status':'PROVISIONAL_CANDIDATES','config':cfg,'modules':results,'reference_sha256':dataset['reference_sha256'],'provenance':dataset['provenance'],'limitations':['Local candidate-gate optimization, not full pipeline calibration or independent test performance.','Earlier selected modules can affect later local folds; do not report local OOF as nested end-to-end evaluation.','Unobserved candidates and upstream clustering/assignment changes require actual pipeline replay.','No parameter is certified by this report; use genuine pipeline validation and freeze-config.']}

def register_routes(app,db,auth,audit,setting,pairs):
 @app.get('/api/admin/calibration')
 def center(req:Request):
  with db() as c:
   auth(req,c,True);f=c.execute('SELECT id,created,sha FROM feature_sets ORDER BY id DESC LIMIT 1').fetchone();run=c.execute('SELECT id,created,body FROM calibration_runs ORDER BY id DESC LIMIT 1').fetchone();return {'parameters':PARAMETERS,'modules':MODULES,'feature_set':dict(f) if f else None,'run':{'id':run['id'],'created':run['created'],'report':json.loads(run['body'])} if run else None,'reference_count':sum(pairs.get(x[0],{}).get('kind')=='production' for x in c.execute('SELECT pair FROM adjudications')),'event_threshold':BASE['event_alignment']['threshold']}
 @app.post('/api/admin/features')
 async def features(req:Request):
  body=await req.json()
  with db() as c:
   r=auth(req,c,True);refs={x['pair']:json.loads(x['data']) for x in c.execute('SELECT pair,data FROM adjudications') if pairs.get(x['pair'],{}).get('kind')=='production'}
   try:d=check_feature_set(body,refs,pairs)
   except (ValueError,TypeError,KeyError,AttributeError) as e:raise HTTPException(422,str(e))
   raw=json.dumps(d,ensure_ascii=False);h=hashlib.sha256(raw.encode()).hexdigest();x=c.execute('INSERT INTO feature_sets(created,body,sha) VALUES(?,?,?)',(time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),raw,h));audit(c,r['id'],'feature_import',str(x.lastrowid),{'rows':len(d['rows']),'sha256':h});return {'id':x.lastrowid,'rows':len(d['rows']),'skipped_uncertain':d['skipped_uncertain']}
 @app.post('/api/admin/calibrate')
 def run(req:Request):
  with db() as c:
   r=auth(req,c,True);f=c.execute('SELECT * FROM feature_sets ORDER BY id DESC LIMIT 1').fetchone()
   if not f:raise HTTPException(409,'Import actual machine features aligned to adjudicated reference records first.')
   d=json.loads(f['body']);refs={x['pair']:json.loads(x['data']) for x in c.execute('SELECT pair,data FROM adjudications') if pairs.get(x['pair'],{}).get('kind')=='production'};h=hashlib.sha256(json.dumps(refs,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
   if h!=d['reference_sha256'] or any(row.get('pair_id') not in refs for row in d.get('rows',[])):raise HTTPException(409,'Reference changed since import. Regenerate features.')
   user=r['id'];fid=f['id']
  report=optimize(d)
  with db() as c:
   r=auth(req,c,True);report['feature_set_id']=fid;res=c.execute('INSERT INTO calibration_runs(created,body) VALUES(?,?)',(time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),json.dumps(report)));audit(c,user,'calibration_local_search',str(res.lastrowid),{'feature_set':fid});return {'id':res.lastrowid,'modules':len(report['modules'])}
 @app.get('/api/admin/calibration/export/{kind}')
 def export(kind:str,req:Request):
  with db() as c:
   auth(req,c,True);r=c.execute('SELECT body FROM calibration_runs ORDER BY id DESC LIMIT 1').fetchone()
   if not r:raise HTTPException(404,'No search run')
   report=json.loads(r['body']);fs=c.execute('SELECT body FROM feature_sets WHERE id=?',(report.get('feature_set_id'),)).fetchone();refs={x['pair']:json.loads(x['data']) for x in c.execute('SELECT pair,data FROM adjudications') if pairs.get(x['pair'],{}).get('kind')=='production'}
   if not fs or json.loads(fs[0]).get('reference_sha256')!=hashlib.sha256(json.dumps(refs,sort_keys=True,ensure_ascii=False).encode()).hexdigest():raise HTTPException(409,'Prior calibration is stale; regenerate features and rerun.')
   data=report['config'] if kind=='config' else report if kind=='report' else None
   if data is None:raise HTTPException(404)
   return Response(json.dumps(data,indent=2),media_type='application/json',headers={'Content-Disposition':f'attachment; filename="provisional_{kind}.json"'})
