import collections as C, datetime as D, hashlib as H, json as J, re, subprocess as S, sys, tarfile
from pathlib import Path
from ingest.sources.clectw import BLOCKED_WORKS
from ingest.sources.htmltext import extract_main_text, extract_clectw_transcript
cli, exporter, mode = sys.argv[1:]
d=Path('release-work'); d.mkdir()
repo='Centurybbx/clec-corpus'
def call(*a,**kw): return S.run(a,check=True,**kw)
def get(url,to,github=False):
    call('curl','-fsS','--max-time','90','--max-filesize','150000000',*(['-L','--retry','2'] if github else []),url,'-o',str(to))
def need(ok,msg):
    if not ok: raise ValueError(msg)
def load(p): return J.loads(p.read_text())
def rows(p): return [J.loads(line) for line in p.open()]
def export(index,p):
    with p.open('w') as f: call(exporter,index/'index',stdout=f)
    return rows(p)
def counts(rs):
    return dict(works=len({x['work_id'] for x in rs}),sources=len({x['source_id'] for x in rs}),passages=len(rs),by_kind=dict(C.Counter(x['kind'] for x in rs)),by_quality=dict(C.Counter(str(x['quality']) for x in rs)),by_year=dict(C.Counter(x['date'][:4] for x in rs if x['date'])))
tag='corpus-2026-12-06.1'
if mode!='test':
    get(f'https://api.github.com/repos/{repo}/releases/latest',d/'release.json',True)
    tag=load(d/'release.json')['tag_name']
need(re.fullmatch(r'corpus-[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[.][0-9]+)?',tag),'invalid release tag')
for n in ('manifest.json','corpus.tar.zst'):
    get(f'https://github.com/{repo}/releases/download/{tag}/{n}',d/n,True)
old=load(d/'manifest.json'); archive=d/'corpus.tar.zst'
need(old['schema_version']==2 and tag=='corpus-'+old['pack_version'] and archive.stat().st_size==old['size_bytes'] and H.sha256(archive.read_bytes()).hexdigest()==old['sha256'],'bad base pack')
with (d/'old.tar').open('wb') as f: call('zstd','-dc',archive,stdout=f)
with tarfile.open(d/'old.tar') as t:
    for m in t.getmembers(): need(m.name.startswith('index/') and '..' not in Path(m.name).parts and (m.isfile() or m.isdir()),'invalid archive member')
    t.extractall(d/'old',filter='data')
index=d/'old/index'; base=export(index,d/'base.jsonl')
need(counts(base)==old['counts'],'baseline count mismatch')
site='https://clectw.com'; candidates={'talk-00054'}
if mode!='test':
    get(site+'/videos',d/'listing')
    candidates=set(re.findall(r'/ep/((?:ep|talk|short|origin)-[0-9]{5})',(d/'listing').read_text()))
    need(candidates,'empty listing')
ids=candidates-{x['work_id'] for x in base}-set(BLOCKED_WORKS)
need(len(ids)<=20,'unexpected backlog')
if not ids: sys.exit(0)
for k in sorted(ids):
    import time
    time.sleep(1)
    url=f'{site}/ep/{k}'; get(url,d/'page')
    raw=(d/'page').read_text(); summary=extract_main_text(raw); tr=extract_clectw_transcript(raw)
    need(summary and tr,f'missing episode content: {k}')
    for rel,s in [('text/ep',f'来源: {url}\n\n'+summary),('transcripts',tr)]:
        p=d/'source/web/clectw'/rel/(k+'.txt'); p.parent.mkdir(parents=True,exist_ok=True); p.write_text(s+'\n')
day=D.datetime.now(D.timezone.utc).date().isoformat()
v=day+'.'+str(int(old['pack_version'].split('.')[-1])+1 if old['pack_version'].startswith(day+'.') else 1)
call(sys.executable,'-m','etl.build_corpus','--source-dir',d/'source','--out-dir',d/'delta','--pack-version',v)
delta=rows(d/'delta/corpus.jsonl')
need({r['work_id'] for r in delta}==ids,'delta mismatch')
for k in ids:
    group=[r for r in delta if r['work_id']==k]
    need({r['kind'] for r in group}=={'summary','transcript'} and all(r['origin_url']==f'{site}/ep/{k}' and r['license_mode']=='full' for r in group),'invalid delta')
for key in ('source_id','body'): need(not({r[key] for r in base}&{r[key] for r in delta}),f'baseline collision: {key}')
merged=sorted(base+delta,key=lambda r:(r['source_id'],r['ordinal']))
byid={r['doc_id']:r for r in merged}; need(len(byid)==len(merged),'duplicate ID')
with (d/'merged.jsonl').open('w') as f:
    for row in merged: print(J.dumps(row,ensure_ascii=False),file=f)
out=d/'dist'; out.mkdir()
meta=load(index/'meta.json'); meta.update(pack_version=v,counts=counts(merged),latest_date=max(r['date'] for r in merged if r['date']),built_at=D.datetime.now(D.timezone.utc).isoformat())
(out/'meta.json').write_text(J.dumps(meta))
call(cli,'build','--input',d/'merged.jsonl','--meta',out/'meta.json','--synonyms',index/'synonyms.json','--output',d/'new','--pack-zst',out/'corpus.tar.zst')
back=export(d/'new',d/'again.jsonl'); need(len(back)==len(merged) and {r['doc_id']:r for r in back}==byid,'roundtrip mismatch')
def query(q,k=None):
    args=[cli,'search',q,'--index',d/'new','--limit','1','--json']
    if k: args+=['--work',k]
    hit=J.loads(S.check_output(args))['hits'][0]
    p=J.loads(S.check_output([cli,'read',hit['doc_id'],'--index',d/'new','--context','0','--json']))['passages'][0]['passage']
    need(p['body'] and all(p[x]==hit[x] for x in ('doc_id','work_id','origin_url')),'CLI read mismatch')
    if k: need(p['origin_url']==f'{site}/ep/{k}','wrong origin')
query('4%法则')
for k in ids:
    r=next(r for r in delta if r['work_id']==k and r['kind']=='transcript')
    query('資產配置' if k=='talk-00054' else re.findall(r'[\u3400-\u9fff]{2,}',r['body'])[0][:16],k)
call(sys.executable,'-m','etl.publish_manifest','--archive',out/'corpus.tar.zst','--meta',out/'meta.json','--previous-manifest',d/'manifest.json','--out',out/'manifest.json')
(out/'notes.md').write_text(f'Added {len(delta)} passages: {", ".join(sorted(ids))}. Verified {len(base)} existing passages unchanged and CLI search/read. Historical raw-source audit was not rerun.\n')
