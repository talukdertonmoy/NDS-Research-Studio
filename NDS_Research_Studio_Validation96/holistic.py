"""Separate pre-dimension holistic labels and development-only composite weighting."""
import math, numpy as np
from itertools import combinations
from validation import compute
from reliability import icc

def label_valid(v):
 return isinstance(v,dict) and type(v.get('score')) is int and 0<=v['score']<=100 and isinstance(v.get('reason'),str) and len(v['reason'].strip())>=15

def mean_reference(annotations):
 if len(annotations)!=2:return None
 vs=[x.get('holistic') for x in annotations.values()]
 return round(sum(x['score'] for x in vs)/2,2) if all(label_valid(x) and x.get('pre_dimension') is True and not x.get('prior_exposure') for x in vs) else None

def fit_weights(rows):
 """Grouped CV of a fixed 0.05 simplex grid. Fit only full four-dimensional human scores.
    Equal weights remain the primary measurement; candidate is not an automated pipeline config.
 """
 groups=sorted(set(r['event_id'] for r in rows));n=len(rows)
 if n<20 or len(groups)<10:return {'status':'insufficient_evidence','n':n,'groups':len(groups),'reason':'Need at least 20 full 4D reference pairs across at least 10 events (planning minimum, not a validation guarantee).'}
 x=np.asarray([r['dimensions'] for r in rows],float)*25;y=np.asarray([r['holistic'] for r in rows],float)
 if np.linalg.matrix_rank(x[:,1:]-x[:,[0]])<3:return {'status':'insufficient_evidence','n':n,'groups':len(groups),'reason':'Dimension contrasts lack rank to estimate all three independent weights.'}
 if np.ptp(y)==0:return {'status':'insufficient_evidence','n':n,'groups':len(groups),'reason':'No variation in holistic labels.'}
 grid=np.asarray([(a,b,c,20-a-b-c) for a in range(21) for b in range(21-a) for c in range(21-a-b)],float)/20
 equal=np.repeat(.25,4);g=np.asarray([r['event_id'] for r in rows]);pred=np.zeros(n);folds=[]
 # Deterministic balanced event assignment, never splitting an event.
 group_sizes={i:int((g==i).sum()) for i in groups};buckets=[[] for _ in range(5)];loads=[0]*5
 for group in sorted(groups,key=lambda z:(-group_sizes[z],z)):
  k=min(range(5),key=lambda i:(loads[i],i));buckets[k].append(group);loads[k]+=group_sizes[group]
 def select(mask):
  err=np.mean((x[mask]@grid.T-y[mask,None])**2,axis=0);idx=np.flatnonzero(np.isclose(err,err.min(),atol=1e-9,rtol=0));return grid[idx[np.argmin(np.sum((grid[idx]-equal)**2,axis=1))]]
 for i,bucket in enumerate(buckets):
  test=np.isin(g,bucket);train=~test
  if np.linalg.matrix_rank(x[train][:,1:]-x[train][:,[0]])<3:return {'status':'insufficient_evidence','n':n,'groups':len(groups),'reason':'At least one training fold has rank-deficient contrasts.'}
  w=select(train);pred[test]=x[test]@w;folds.append({'fold':i+1,'validation_events':bucket,'n':int(test.sum()),'weights':dict(zip(['D1','D2','D3','D4'],map(float,w)))})
 w=select(np.ones(n,dtype=bool));base=x@equal
 def metrics(z):return {'MAE':float(np.mean(abs(z-y))),'RMSE':float(np.sqrt(np.mean((z-y)**2)))}
 return {'status':'provisional_development_candidate','n':n,'groups':len(groups),'weights':dict(zip(['D1','D2','D3','D4'],map(float,w))),'equal_weights_cv':metrics(base),'optimized_weights_cv':metrics(pred),'folds':folds,'training_fit':metrics(x@w),'objective':'minimize squared error; 0.05 simplex grid; tie nearest equal weights','warning':'Targets are means of two independent pre-dimension holistic ratings. Predictors are adjudicated human dimensions, not machine scores. Keep equal weighting primary pending held-out evaluation and automated-pipeline integration. Not a frozen config.'}
