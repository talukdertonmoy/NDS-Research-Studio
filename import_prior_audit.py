"""Conservative partial feature adapter for the actual prior pipeline audit.
D1 prominence and D4 prominence/role/context only. Uses unique exact normalized
span or source-name matches; never guesses ambiguous mappings. All other modules
require new feature instrumentation or separately audited feature extraction.
"""
import argparse,pathlib,json,zipfile,hashlib,re,unicodedata,collections
from calibration import ROOT

def norm(s):return ' '.join(unicodedata.normalize('NFKC',str(s)).translate(str.maketrans({'“':'"','”':'"','‘':"'",'’':"'"})).split()).casefold()
def terms(s):return {t for t in re.findall(r'(?u)\b[^\W\d_]{4,}\b',s.lower()) if t not in {'that','this','with','from','have','were','they','will','said','their','there','would','about','after','been','which'}}
def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--reference',required=True);p.add_argument('--run-zip',required=True);p.add_argument('--out',required=True);args=p.parse_args();refs=json.loads(pathlib.Path(args.reference).read_text());rows=[];counts=collections.Counter();skips=collections.Counter()
 with zipfile.ZipFile(args.run_zip) as z:
  names={pathlib.PurePosixPath(x).name:x for x in z.namelist() if '/evidence/' in x and x.endswith('.json')};manifest=json.loads(z.read(next(x for x in z.namelist() if x.endswith('/run_manifest.json'))));source_sha=hashlib.sha256((ROOT/'pipeline/nds_pipeline_corrected_v1.11.0.py').read_bytes()).hexdigest()
  if manifest.get('pipeline_source_sha256')!=source_sha:raise SystemExit('Prior run does not match bundled pipeline fingerprint.')
  for r in refs:
   if r['annotation']['scope']!='in_scope':continue
   pid=r['pair_id'];name=names.get(pid+'_evidence.json')
   if not name:skips['no_machine_evidence']+=1;continue
   e=json.loads(z.read(name));rec=r['annotation']['records'];d1=e['dimensions'].get('D1',{});d4=e['dimensions'].get('D4',{});src_map={}
   def add(module,rid,x):rows.append({'module':module,'pair_id':pid,'record_id':rid,'features':x});counts[module]+=1
   for h in rec['issues']:
    if h.get('eligible')!='yes':continue
    s=h['span'];matches=[m for m in d1.get('issues_'+s['side'],[]) if any(norm(ev.get('text'))==norm(s['text']) and ev.get('field')==s['field'] for ev in m.get('evidence',[]))]
    if len(matches)!=1:skips['D1_unaligned_or_ambiguous']+=1;continue
    m=matches[0];add('d1_prominence',h['id'],{'sentences':m['n_sentences'],'paragraphs':m['n_paragraphs'],'longest_words':m['longest_body_issue_span_words'],'primary':m['prominence']=='primary'})
   for h in rec['sources']:
    side=h['span']['side'];matches=[(i,m) for i,m in enumerate(d4.get('sources_'+side,[])) if norm(h['name']) in {norm(x) for x in m.get('surface_forms',[])}]
    if len(matches)!=1:skips['D4_source_unaligned_or_ambiguous']+=1;continue
    i,m=matches[0];src_map[h['id']]=(side,i,m);add('d4_prominence',h['id'],{'in_headline':m['in_headline'],'in_lead':m['in_lead'],'share':m['content_share'],'words':m['content_words'],'attributions':m['n_attributions']})
   mats=d4.get('role_similarity') or {}
   for link in rec['role_links']:
    a,b=src_map.get(link['left']),src_map.get(link['right'])
    if not a or not b or a[0]!='A' or b[0]!='B' or not mats:skips['D4_role_unaligned_or_no_matrix']+=1;continue
    i,j=a[1],b[1];ca=a[2].get('contribution_excerpt','');cb=b[2].get('contribution_excerpt','');ct=mats['contribution_matrix'][i][j];sh=len(terms(ca)&terms(cb));has=bool(ca and cb)
    add('d4_role',link['id'],{'descriptor':mats['descriptor_matrix'][i][j],'description':mats['role_description_matrix'][i][j],'contribution':ct,'shared_terms':sh,'has_content':has});add('d4_context',link['id'],{'contribution':ct,'shared_terms':sh,'has_content':has})
 result={'provenance':{'method':'Prior audit partial feature adapter; conditional on recovered machine clusters/sources; not full candidate recall','pipeline_source_sha256':source_sha,'model_revisions':manifest['models'],'candidate_sampling':'D4 complete saved matrices for uniquely matched source pairs, D1/D4 prominence for uniquely aligned records; failed/unseen candidates omitted and counted','text_mapping':'Unique exact normalized issue-span text + field; unique exact normalized source surface form; manually review mapping and omissions before import','run_zip_sha256':hashlib.sha256(pathlib.Path(args.run_zip).read_bytes()).hexdigest()},'rows':rows,'adapter_counts':dict(counts),'adapter_unaligned':dict(skips)}
 pathlib.Path(args.out).write_text(json.dumps(result,ensure_ascii=False,indent=2));print('Feature rows by module:',dict(counts),'Unaligned:',dict(skips),'Partial adapter only; no claim of full calibration.')
if __name__=='__main__':main()
