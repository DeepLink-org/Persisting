"""Read one SAfactory session JSON; emit ACTF plus explicit coverage/blockers.
No model calls, command execution, or invented native session/checkpoint data.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path


def convert(raw):
    if not isinstance(raw, dict) or not raw.get('session_id') or not isinstance(raw.get('steps'), list):
        raise ValueError('Expected SAfactory session_id and steps')
    rows = sorted(raw['steps'], key=lambda s: s['step_id'])
    if len({s['step_id'] for s in rows}) != len(rows):
        raise ValueError('Duplicate step_id')
    observations = {}
    conflicts = set()
    for row in rows:
        for m in row.get('messages', []):
            if m.get('role') == 'tool' and m.get('tool_call_id'):
                cid = m['tool_call_id']
                value = m.get('content', '')
                if cid in observations and observations[cid] != value:
                    conflicts.add(cid)
                observations[cid] = value
    steps, links, errors = [], [], []
    calls = matched = 0
    for row in rows:
        response = row.get('response') or {}
        if not isinstance(response, dict):
            raise ValueError('Unsupported response representation')
        if response.get('error'):
            errors.append({'source_step_id': row['step_id'], 'kind': 'request_error'})
            continue
        content = response.get('content', [])
        if not isinstance(content, list):
            raise ValueError('Expected Anthropic response.content list')
        tools = []
        obs = []
        for part in content:
            if part.get('type') != 'tool_use':
                continue
            cid = part['id']
            calls += 1
            tools.append({'id': cid, 'type': 'function', 'function': {'name': part['name'], 'arguments': part['input']}})
            if cid in observations and cid not in conflicts:
                matched += 1
                obs.append({'tool_call_id': cid, 'content': observations[cid]})
            links.append({'source_step_id': row['step_id'], 'tool_call_id': cid,
                          'observation_status': 'conflict' if cid in conflicts else 'present' if cid in observations else 'missing',
                          'pvisor_after_step': None})
        request = (row.get('meta_json') or {}).get('request') or {}
        users = [m.get('content', '') for m in row.get('messages', []) if m.get('role') == 'user']
        steps.append({'step_id': row['step_id'], 'system_prompt': request.get('system', []),
                      'user_content': users[-1] if users else '',
                      'assistant_content': {'content': '\n'.join(p.get('text', '') for p in content if p.get('type') == 'text'),
                                            'reasoning_content': '\n'.join(p.get('thinking', '') for p in content if p.get('type') == 'thinking'),
                                            'tool_calls': tools},
                      'observation': obs, 'tools': request.get('tools', []),
                      'metric': response.get('usage', {}),
                      'started_at': row.get('created_at'),
                      'finished_at': (row.get('meta_json') or {}).get('completed_at'),
                      'raw_event_refs': [{'source_step_id': row['step_id'], 'event_id': str(row.get('id', ''))}]})
    actf = {'schema_version': 'ACTF_v1.0', 'harness': 'claude_code', 'steps': steps}
    return {'schema_version': 'safactory-audit-conversion/v1', 'session_id': raw['session_id'],
            'source_sha256': hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest(),
            'audit_input': actf, 'action_map': links,
            'source_outcome': {k: raw.get(k) for k in ['completed', 'trainable', 'terminal_reward', 'category']},
            'request_errors': errors,
            'coverage': {'source_steps': len(rows), 'audit_steps': len(steps), 'tool_calls': calls,
                         'matched_observations': matched, 'observation_coverage': matched / calls if calls else None,
                         'conflicting_ids': sorted(conflicts)},
            'pvisor_request': None,
            'blockers': ['native Claude JSONL uuid/parentUuid/session chain required',
                         'audit boundary -> complete pvisor batch mapping required',
                         'workspace/state_dir/output_dir and environment required',
                         'fresh benchmark verifier required'],
            'notes': ['audit_input is ACTF; current audit ingestion assigns offline-only R4',
                      'source_outcome preserves original flags, not verified recovery evidence',
                      'Private artifact: may contain task text/secrets; audit normalization applies its redaction policy']}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('input', help='JSON file or - for stdin')
    ap.add_argument('--actf-only', action='store_true', help='Output one ACTF record accepted by audit JSONL ingestion')
    args = ap.parse_args()
    raw = json.load(sys.stdin) if args.input == '-' else json.loads(Path(args.input).read_text())
    result = convert(raw)
    json.dump(result['audit_input'] if args.actf_only else result, sys.stdout, ensure_ascii=False)
    print()

if __name__ == '__main__':
    main()
