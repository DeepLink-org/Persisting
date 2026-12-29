"""Gateway reconstruction replay; deliberately not native Claude resume.

prepare is read-only. Execution only targets an explicitly labelled container.
No source tool command is ever executed on the host.
"""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import urllib.request

SUPPORTED = {'Bash', 'Write', 'Read', 'TaskCreate', 'TaskUpdate', 'TaskGet', 'TaskList'}


def calls(row):
    return [b for b in (row.get('response') or {}).get('content', [])
            if b.get('type') == 'tool_use']


def prepare(raw, after_step):
    rows = sorted(raw['steps'], key=lambda r: r['step_id'])
    if len({r['step_id'] for r in rows}) != len(rows):
        raise ValueError('duplicate source step IDs')
    batches = [r for r in rows if calls(r)]
    if not 0 <= after_step <= len(batches):
        raise ValueError('after-step must select complete response batches')
    selected = batches[:after_step]
    last = selected[-1] if selected else None
    end = rows.index(last) + 1 if last else 0
    blockers = []
    if any((r.get('response') or {}).get('error') for r in rows[:end]):
        blockers.append('request error within selected prefix')
    observations, conflicts = {}, set()
    for r in rows:
        for m in r.get('messages', []):
            if m.get('role') == 'tool':
                cid = m['tool_call_id']
                if cid in observations and observations[cid] != m.get('content'):
                    conflicts.add(cid)
                observations[cid] = m.get('content')
    seen = set()
    mapping = []
    for n, row in enumerate(selected, 1):
        for c in calls(row):
            cid = c['id']
            if cid in seen:
                blockers.append(f'duplicate tool_call_id: {cid}')
            seen.add(cid)
            if c['name'] not in SUPPORTED:
                blockers.append(f"unsupported tool at source step {row['step_id']}: {c['name']}")
            if cid not in observations or cid in conflicts:
                blockers.append(f'missing/conflicting original observation: {cid}')
        mapping.append({'batch': n, 'source_step_id': row['step_id'],
                        'response_id': row['response'].get('id'),
                        'tool_call_ids': [c['id'] for c in calls(row)]})
    # Use the actual next request, preserving compaction and intervening messages.
    next_row = rows[end] if end < len(rows) else None
    context = copy.deepcopy((next_row or rows[0])['messages'])
    if next_row is None:
        blockers.append('no exported next request at boundary; cannot reconstruct continuation context')
    context_ids = {m.get('tool_call_id') for m in context if m.get('role') == 'tool'}
    # Hidden/compacted old observations may survive in summary text; fail closed.
    if context_ids != seen:
        blockers.append('next request does not contain exactly the selected tool results (compaction or context mismatch)')
    tools = copy.deepcopy((next_row or rows[0]).get('meta_json', {}).get('request', {}).get('tools', []))
    return {'schema_version': 'safactory-replay-plan/v1',
            'mode': 'gateway-reconstruction', 'native_resume': False,
            'session_id': raw['session_id'], 'after_step': after_step,
            'source_sha256': hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest(),
            'mapping': mapping, 'batches': selected, 'messages': context, 'tools': tools,
            'blockers': sorted(set(blockers)),
            'limitations': ['Python tool semantics are not identical to Claude native tools',
                           'parallel calls within each batch execute in source order',
                           'background process IDs and output paths are regenerated',
                           'benchmark verifier must be run independently']}


# This program is sent over stdin to python3 INSIDE the labelled container.
WORKER = r'''
import json, os, pathlib, subprocess, sys, time
payload=json.load(sys.stdin); c=payload['call']; a=c['input']; name=c['name']
root=pathlib.Path('/tmp/safactory-replay-state'); root.mkdir(exist_ok=True)
os.chdir('/app')
try:
 if name=='Bash':
  timeout=min(max(float(a.get('timeout',120000))/1000,1),600)
  if a.get('run_in_background'):
   log=root/(payload['token']+'.log')
   with log.open('w') as f:
    p=subprocess.Popen(['/bin/bash','-c',a['command']],stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
   out={'background':True,'pid':p.pid,'output_file':str(log)}
  else:
   p=subprocess.run(['/bin/bash','-c',a['command']],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,errors='replace',timeout=timeout)
   out={'output':p.stdout,'exit_code':p.returncode}
 elif name=='Write':
  p=pathlib.Path(a['file_path']);p.parent.mkdir(parents=True,exist_ok=True);p.write_text(a['content']);out={'written':str(p),'bytes':len(a['content'].encode())}
 elif name=='Read':
  p=pathlib.Path(a['file_path']);lines=p.read_text().splitlines();start=max(int(a.get('offset',1))-1,0);out={'output':'\n'.join(f'{i+1}\t{v}' for i,v in enumerate(lines[start:start+int(a.get('limit',2000))],start))}
 elif name in ('TaskCreate','TaskUpdate','TaskGet','TaskList'):
  p=root/'tasks.json';tasks=json.loads(p.read_text()) if p.exists() else {}
  if name=='TaskCreate':
   tid=str(max([int(k) for k in tasks] or [0])+1);tasks[tid]={'id':tid,'subject':a.get('subject',''),'description':a.get('description',''),'status':'pending','blocks':[],'blockedBy':[]};out=tasks[tid]
  elif name=='TaskList':out=list(tasks.values())
  else:
   tid=str(a['taskId']);out=tasks[tid]
   if name=='TaskUpdate':
    for k in ('subject','description','status','owner','activeForm'):
     if k in a:out[k]=a[k]
    for k,field in [('addBlocks','blocks'),('addBlockedBy','blockedBy')]:
     out[field]=sorted(set(out.get(field,[])+a.get(k,[])))
  p.write_text(json.dumps(tasks));
 else:raise ValueError('unsupported tool '+name)
 print(json.dumps({'content':json.dumps(out,ensure_ascii=False),'is_error':False}))
except subprocess.TimeoutExpired:
 print(json.dumps({'content':'tool timed out; replay stopped','fatal':True,'is_error':True}))
except Exception as e:
 print(json.dumps({'content':type(e).__name__+': '+str(e),'is_error':True}))
'''


class ContainerExecutor:
    def __init__(self, container, session):
        self.container = container
        info = json.loads(subprocess.check_output(['docker', 'inspect', container]))[0]
        if info.get('Config', {}).get('Labels', {}).get('traj-replay.session') != session:
            raise ValueError('container must have explicit traj-replay.session label matching source session')
        if not info.get('State', {}).get('Running'):
            raise ValueError('container is not running')
        # Require fresh state; this adapter never silently resumes a dirty run.
        subprocess.run(['docker', 'exec', container, 'python3', '-c',
                        "from pathlib import Path; p=Path('/tmp/safactory-replay-state'); p.mkdir()"], check=True, capture_output=True)

    def __call__(self, call):
        if call['name'] not in SUPPORTED:
            raise ValueError('unsupported tool: ' + call['name'])
        token = hashlib.sha256(call['id'].encode()).hexdigest()[:24]
        result = subprocess.run(['docker', 'exec', '-i', self.container, 'python3', '-c', WORKER],
                                input=json.dumps({'call': call, 'token': token}), text=True,
                                capture_output=True, timeout=630, check=True)
        value = json.loads(result.stdout)
        if value.get('fatal'):
            raise RuntimeError(value['content'])
        return value


def replay(plan, execute, record):
    if plan['blockers']:
        raise ValueError('; '.join(plan['blockers']))
    fresh = {}
    for batch in plan['batches']:
        for call in calls(batch):
            value = execute(call)
            fresh[call['id']] = value['content']
            record({'phase': 'prefix', 'source_step_id': batch['step_id'],
                    'tool_call_id': call['id'], 'result': value})
    messages = copy.deepcopy(plan['messages'])
    for m in messages:
        if m.get('role') == 'tool':
            m['content'] = fresh[m['tool_call_id']]
    return messages


def wire_messages(messages):
    clean = []
    for m in messages:
        item = {k: copy.deepcopy(v) for k, v in m.items()
                if k in ('role', 'content', 'tool_calls', 'tool_call_id', 'name')}
        for c in item.get('tool_calls', []):
            args = c['function']['arguments']
            if not isinstance(args, str):
                c['function']['arguments'] = json.dumps(args)
        clean.append(item)
    return clean


def continue_run(messages, tools, execute, record, *, base_url, model, key, max_turns, intervention=None):
    messages = wire_messages(messages)
    if intervention:
        messages.append({'role': 'user', 'content': intervention})
    definitions = [{'type': 'function', 'function': {'name': t['name'],
                    'description': t.get('description', ''), 'parameters': t['input_schema']}}
                   for t in tools if 'name' in t and 'input_schema' in t]
    for turn in range(max_turns):
        body = {'model': model, 'messages': messages, 'tools': definitions, 'max_tokens': 4096}
        request = urllib.request.Request(base_url.rstrip('/') + '/chat/completions',
                    data=json.dumps(body).encode(), headers={'Authorization': 'Bearer ' + key,
                    'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=180) as response:
            value = json.load(response)
        message = value['choices'][0]['message']
        record({'phase': 'model', 'turn': turn, 'response': value})
        messages.append(message)
        requested = message.get('tool_calls') or []
        if not requested:
            return {'status': 'model_finished', 'turns': turn + 1, 'verified': False}
        # Validate the entire batch before executing any part of it.
        parsed = []
        for c in requested:
            f = c['function']
            if f['name'] not in SUPPORTED:
                raise ValueError('continuation requested unsupported tool: ' + f['name'])
            parsed.append({'id': c['id'], 'name': f['name'], 'input': json.loads(f['arguments'])})
        for c in parsed:
            result = execute(c)
            record({'phase': 'continuation_tool', 'tool_call_id': c['id'], 'result': result})
            messages.append({'role': 'tool', 'tool_call_id': c['id'], 'content': result['content']})
    return {'status': 'turn_budget_exhausted', 'turns': max_turns, 'verified': False}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('input', type=Path)
    ap.add_argument('--after-step', type=int, required=True)
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--mode', choices=['prepare', 'replay', 'continue'], default='prepare')
    ap.add_argument('--container')
    ap.add_argument('--base-url', default='https://api.deepseek.com')
    ap.add_argument('--model', default='deepseek-flash')
    ap.add_argument('--max-turns', type=int, default=20)
    ap.add_argument('--intervention-file', type=Path)
    args = ap.parse_args()
    plan = prepare(json.loads(args.input.read_text()), args.after_step)
    args.output.mkdir(parents=True, exist_ok=False, mode=0o700)
    def save(name, value):
        p = args.output / name
        with p.open('x') as f:
            os.chmod(p, 0o600)
            json.dump(value, f, ensure_ascii=False, indent=2)
    save('plan.json', {k: v for k, v in plan.items() if k not in ('messages', 'batches', 'tools')})
    if args.mode == 'prepare':
        return
    if plan['blockers']:
        raise ValueError('; '.join(plan['blockers']))
    if not args.container:
        raise ValueError('--container required; supply a fresh isolated task container')
    key = os.environ.get('AUDIT_MODEL_API_KEY', '')
    if args.mode == 'continue' and not key:
        raise ValueError('AUDIT_MODEL_API_KEY required for continuation')
    executor = ContainerExecutor(args.container, plan['session_id'])
    with (args.output / 'events.jsonl').open('x') as log:
        os.chmod(args.output / 'events.jsonl', 0o600)
        def record(value):
            log.write(json.dumps(value, ensure_ascii=False) + '\n'); log.flush()
        try:
            messages = replay(plan, executor, record)
            save('fresh-context.json', messages)
            result = {'status': 'prefix_replayed', 'verified': False}
            if args.mode == 'continue':
                result = continue_run(messages, plan['tools'], executor, record,
                    base_url=args.base_url, model=args.model, key=key, max_turns=args.max_turns,
                    intervention=args.intervention_file.read_text() if args.intervention_file else None)
            save('result.json', result)
        except Exception as exc:
            save('result.json', {'status': 'error', 'error_type': type(exc).__name__, 'verified': False})
            raise


if __name__ == '__main__':
    main()
