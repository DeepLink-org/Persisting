"""Run the remaining nine recorded sessions through the existing audit agent.
Only diagnoses; no source commands, replay jobs or verifier calls.
"""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
OUTPUT=ROOT/'runs/offline-nine-20261104'
os.umask(0o077)
OUTPUT.mkdir(parents=True,exist_ok=False)
key=ROOT/'.private/deepseek_api_key'
env=dict(os.environ)
env['AUDIT_MODEL_API_KEY']=key.read_text().strip()
if not env['AUDIT_MODEL_API_KEY']:raise ValueError('missing credential')
proxy='http://httpproxy-headless.kubebrain.svc.pjlab.local:3128'
env.update(HTTPS_PROXY=env.get('HTTPS_PROXY') or proxy,HTTP_PROXY=env.get('HTTP_PROXY') or proxy)
env['NO_PROXY']='localhost,127.0.0.1,::1,'+env.get('NO_PROXY','')
inputs=sorted(p for p in (ROOT/'attachments/claude-code-2610180120-liudongrui-0914').glob('*.json') if '3ebb4737' not in p.name)
if len(inputs)!=9:raise ValueError('expected exactly nine remaining sessions')
results=[]
def run(source):
    prefix=source.stem.split('__')[-1][:8]
    case=OUTPUT/prefix;case.mkdir()
    started=time.monotonic()
    with (case/'stdout.json').open('w') as stdout,(case/'stderr.jsonl').open('w') as stderr:
        command=[sys.executable,'-B',str(ROOT/'scripts/run_offline_diagnosis.py'),str(source),
            '--output-dir',str(case),'--max-tokens','1000000','--max-turns','48','--timeout','1800',
            '--pi-bin',str(ROOT/'.runtime/node_modules/.bin/pi'),'--base-url','https://api.deepseek.com','--model','deepseek-flash']
        try:
            proc=subprocess.run(command,cwd=ROOT,env=env,stdout=stdout,stderr=stderr,timeout=1860)
            status='completed' if proc.returncode==0 else 'failed'
            result={'prefix':prefix,'source_file':source.name,'status':status,'exit_code':proc.returncode}
        except subprocess.TimeoutExpired:
            result={'prefix':prefix,'source_file':source.name,'status':'timeout'}
    result['elapsed_seconds']=round(time.monotonic()-started,2)
    diagnosis=case/'diagnosis.json'
    if diagnosis.exists():
        data=json.loads(diagnosis.read_text())
        result.update(audit_id=data.get('audit_id'),hypotheses=len(data.get('hypotheses',[])),
            candidates=len(data.get('candidate_locations',[])),source=data.get('source'),
            final=data.get('result',{}).get('final'),replay_executed=False)
    (case/'batch-result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    return result

with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    for f in concurrent.futures.as_completed([pool.submit(run,p) for p in inputs]):
        value=f.result();results.append(value)
        (OUTPUT/'summary.json').write_text(json.dumps(results,ensure_ascii=False,indent=2))
        print(json.dumps({k:value[k] for k in ('prefix','status','elapsed_seconds','hypotheses','candidates') if k in value}),flush=True)
print('all_nine_finished',flush=True)
