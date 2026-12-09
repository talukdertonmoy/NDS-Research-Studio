"""Raw independent judgments only. No adjudicated labels in reliability."""
import math
import numpy as np
from validation import compute,DIMS
from collections import Counter

def qwk(a,b):
 n=len(a)
 if not n:return None
 mat=np.zeros((5,5))
 for x,y in zip(a,b):mat[int(x),int(y)]+=1
 exp=np.outer(mat.sum(1),mat.sum(0))/n; w=(np.arange(5)[:,None]-np.arange(5)[None,:])**2
 den=(w*exp).sum();return float(1-(w*mat).sum()/den) if den else None

def icc(a,b):
 x=np.array([a,b],dtype=float).T;n,k=x.shape
 if n<2:return None
 grand=x.mean();r=x.mean(1);c=x.mean(0)
 msr=k*((r-grand)**2).sum()/(n-1);msc=n*((c-grand)**2).sum()/(k-1)
 mse=((x-r[:,None]-c[None,:]+grand)**2).sum()/((n-1)*(k-1));den=msr+(k-1)*mse+k*(msc-mse)/n
 return float((msr-mse)/den) if den else None

def alpha_nominal(units):
 # Pairwise disagreement with equal weight per coded observation, coincidence matrix.
 counts=Counter(); obs=0.; n=0
 for u in units:
  if len(u)<2:continue
  n+=len(u);counts.update(u);obs+=sum(a!=b for i,a in enumerate(u) for j,b in enumerate(u) if i!=j)/(len(u)-1)
 if n<2:return None
 expected=sum(v*(n-v) for v in counts.values())/(n-1)
 return float(1-obs/expected) if expected else None

def span_set(p,d):
 from schema import SCHEMA
 out=set()
 for t,rs in p['records'].items():
  if SCHEMA[t]['dim']!=d:continue
  for r in rs:
   if r.get('eligible')=='no' or r.get('resolution')=='excluded':continue
   s=r.get('span');
   if s:out.add((t,s['side'],s['field'],s['start'],s['end']))
 return out

def compare(units,users):
 # users are fixed within each group. Pilot all four, report pairwise separately.
 res={}
 for d in DIMS:
  paired=[];statuses=[];tp=fp=fn=0;count=0
  for u in units:
   if not all(x in u for x in users):continue
   a,b=[u[x] for x in users];count+=1
   statuses.append([('scope_flag' if p['scope']=='flagged' else p['dimensions'][d]['status']) for p in (a,b)])
   if a['scope']=='flagged' or b['scope']=='flagged':continue
   x,y=compute(a)['scores'].get(d),compute(b)['scores'].get(d)
   if x is not None and y is not None:paired.append((x,y))
   sa,sb=span_set(a,d),span_set(b,d);tp+=len(sa&sb);fp+=len(sa-sb);fn+=len(sb-sa)
  x=[p[0] for p in paired];y=[p[1] for p in paired];n=len(x)
  res[d]={'joint_submissions':count,'numeric_n':n,'agreement':icc(x,y) if d=='D2' else qwk(x,y),'metric':'ICC(A,1)' if d=='D2' else 'quadratic weighted kappa','mae':sum(abs(a-b) for a,b in paired)/n if n else None,'exact':sum(a==b for a,b in paired)/n if n else None,'status_alpha_nominal':alpha_nominal(statuses),'status_exact':sum(a==b for a,b in statuses)/count if count else None,'exact_span_f1':2*tp/(2*tp+fp+fn) if tp+fp+fn else None,'span_counts':{'overlap':tp,'left_only':fp,'right_only':fn}}
 return res
