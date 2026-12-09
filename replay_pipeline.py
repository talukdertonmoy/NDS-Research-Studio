"""Run the exact bundled NDS pipeline against adjudicated references.
No scores are simulated. Run in a separate model-enabled environment; original alignment
JSON is required. Optional paired config comparisons do not certify parameters.
"""
import argparse,copy,hashlib,importlib.util,json,pathlib,sys,csv,math
from validation import compute
from reliability import qwk,icc
ROOT=pathlib.Path(__file__).resolve().parent
PIPE=ROOT/'pipeline/nds_pipeline_corrected_v1.11.0.py'
spec=importlib.util.spec_from_file_location('nds_original',PIPE);nds=importlib.util.module_from_spec(spec);sys.modules[spec.name]=nds;spec.loader.exec_module(nds)

def write(path,x):nds.write_json(path,x)
def sha_file(p):return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()
def status_of(d):
 a=d.get('availability');s=d.get('status')
 if a=='SCORED' or (s=='OK' and d.get('score') is not None):return 'valid'
 if a=='VALID_NOT_APPLICABLE' or d.get('qc_code')=='D2_NA_VALID':return 'not_applicable'
 if a=='NON_COMPARABLE' or s=='NON_COMPARABLE':return 'non_comparable'
 if a in ('INSUFFICIENT_COMPARABLE_EVIDENCE','UNRESOLVED_ATTRIBUTIONS'):return 'insufficient'
 return 'unavailable_or_failure'

def evaluate(rows):
 summary={};all_diffs=[];full_diff=[]
 for dim in ['D1','D2','D3','D4']:
  paired=[];stat=[];missed=0;extra=0
  for row in rows:
   h=row['human'];a=row['machine'];v=h['scores'].get(dim);m=a.get('dimensions',{}).get(dim,{})
   status=status_of(m);hs=row['human_status'][dim];stat.append(status==hs)
   pred=m.get('score') if status=='valid' else None
   if v is not None and pred is not None:paired.append((v,pred))
   elif v is not None:missed+=1
   elif pred is not None:extra+=1
  x=[a for a,b in paired];y=[b for a,b in paired];n=len(x)
  summary[dim]={'n_joint':n,'human_scored':n+missed,'machine_scored':n+extra,'missed_human_scored':missed,'extra_machine_scored':extra,'status_exact':sum(stat)/len(stat) if stat else None,'mae':sum(abs(a-b) for a,b in paired)/n if n else None,'agreement':icc(x,y) if dim=='D2' else qwk(x,y)}
  all_diffs.extend(abs(a-b) for a,b in paired)
 for row in rows:
  h=row['human'];a=row['machine'];
  if h.get('full') is not None and a.get('NDS_FULL') is not None and h['type']==a.get('NDS_TYPE'):full_diff.append(abs(h['full']-a['NDS_FULL']))
 return {'pairs':len(rows),'dimensions':summary,'nds_mae':sum(full_diff)/len(full_diff) if full_diff else None,'full_joint_n':len(full_diff),'human_full_n':sum(r['human'].get('full') is not None for r in rows),'machine_full_n':sum(r['machine'].get('NDS_FULL') is not None for r in rows)}

def run(cfg,corpus,reference,out,registry=None):
 out.mkdir(parents=True,exist_ok=False);reg=registry or nds.ModelRegistry(cfg);nds.preflight_models(cfg,reg);pipeline=nds.NDSPipeline(cfg,reg,allow_provisional=True);rows=[]
 for ref in reference:
  if ref['annotation']['scope']!='in_scope':continue
  pid=ref['pair_id'];p=corpus[pid];a,b=[nds.freeze_article(side,pid+'_'+side,p['articles'][side]['headline'],p['articles'][side]['body'],cfg) for side in ['A','B']]
  result=pipeline.score_pair(pid,a,b,evidence_dir=out/'evidence');result.pop('_evidence',None)
  rows.append({'pair_id':pid,'event_id':ref['event_id'],'human':compute(ref['annotation']),'human_status':{d:v['status'] for d,v in ref['annotation']['dimensions'].items()},'machine':result})
  print(pid,result.get('processing_status'),flush=True)
 metrics=evaluate(rows);write(out/'comparison.json',rows);write(out/'evaluated_config.json',cfg)
 manifest={'pipeline_source_sha256':sha_file(PIPE),'scoring_config_sha256':nds.scoring_config_sha256(cfg),'models':reg.loaded_descriptions(),'event_threshold':cfg['event_alignment']['threshold'],'stage':'actual_model_backed_development_replay'};write(out/'run_manifest.json',manifest)
 return metrics,manifest

def main():
 ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--reference',required=True,help='Coordinator adjudicated reference JSON');ap.add_argument('--config',required=True,help='Pinned candidate configuration');ap.add_argument('--threshold-json',required=True,help='Original calibrated event alignment result.json');ap.add_argument('--corpus',default=str(ROOT/'data/corpus.json'));ap.add_argument('--out',required=True);ap.add_argument('--allow-unpinned-development',action='store_true');args=ap.parse_args()
 ref=json.loads(pathlib.Path(args.reference).read_text());corpus={p['id']:p for p in json.loads(pathlib.Path(args.corpus).read_text())};prior=json.loads((ROOT/'data/prior_config.json').read_text());cfg=nds.build_config(args.config)
 if not args.allow_unpinned_development and not cfg.get('model_revisions_pinned'):raise SystemExit('Pin exact model revisions using original pipeline pin-models first.')
 if sha_file(args.threshold_json)!=prior['event_alignment']['threshold_json_sha256']:raise SystemExit('Original event calibration JSON fingerprint differs from prior manifest; investigate provenance. No event recalibration performed.')
 cfg=nds.resolve_event_threshold(cfg,args.threshold_json,None,allow_unpinned_model=args.allow_unpinned_development)
 if not math.isclose(cfg['event_alignment']['threshold'],.68):raise SystemExit('Event threshold is locked to 0.68.')
 if cfg['composite']['weights']!='equal' or cfg['D2']['scale_multiplier']!=2:raise SystemExit('Equal composite weighting and D2 scaling are locked.')
 if not ref or len({r['pair_id'] for r in ref})!=len(ref):raise SystemExit('Empty or duplicate reference pairs.')
 if not all(r['pair_id'] in corpus for r in ref):raise SystemExit('Reference IDs do not match provided corpus.')
 out=pathlib.Path(args.out);metrics,manifest=run(cfg,corpus,ref,out)
 report={**metrics,**manifest,'dataset_sha256':sha_file(args.reference),'corpus_sha256':sha_file(args.corpus),'notes':'Development replay only. Review evidence-level errors, class support, and selection bias. This report alone is not independent validation or permission to freeze.',**{d.lower()+'_agreement':m['agreement'] for d,m in metrics['dimensions'].items()}}
 write(out/'validation_report.json',report);print(json.dumps(metrics,indent=2))
if __name__=='__main__':main()
