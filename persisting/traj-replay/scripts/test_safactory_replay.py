import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from safactory_replay import WORKER, prepare, replay, wire_messages


def sample():
    call = {'type': 'tool_use', 'id': 'c1', 'name': 'Bash', 'input': {'command': 'echo fixture'}}
    return {'session_id': 'fixture', 'steps': [
        {'step_id': 1, 'messages': [{'role': 'user', 'content': 'task'}],
         'response': {'id': 'r1', 'content': [call]}},
        {'step_id': 2, 'messages': [
            {'role': 'user', 'content': 'task'},
            {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': 'c1', 'type': 'function', 'function': {'name': 'Bash', 'arguments': {'command': 'echo fixture'}}}]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': 'OLD'}],
         'response': {'id': 'r2', 'content': []}}]}


class ReplayTests(unittest.TestCase):
    def test_fresh_observation_replaces_old_without_mutating_source(self):
        raw = sample(); before = copy.deepcopy(raw)
        plan = prepare(raw, 1); events = []
        result = replay(plan, lambda c: {'content': 'FRESH'}, events.append)
        self.assertEqual(result[-1]['content'], 'FRESH')
        self.assertEqual(raw, before)
        self.assertEqual(events[0]['source_step_id'], 1)

    def test_unsupported_blocks_before_any_execution(self):
        raw = sample(); raw['steps'][0]['response']['content'][0]['name'] = 'Agent'
        with self.assertRaises(ValueError):
            replay(prepare(raw, 1), lambda c: self.fail('must not execute'), lambda x: None)

    def test_missing_observation_rejected(self):
        raw = sample(); raw['steps'][1]['messages'].pop()
        self.assertTrue(prepare(raw, 1)['blockers'])

    def test_conflict_rejected(self):
        raw = sample(); raw['steps'][0]['messages'].append({'role': 'tool', 'tool_call_id': 'c1', 'content': 'OTHER'})
        self.assertTrue(any('conflicting' in x for x in prepare(raw, 1)['blockers']))

    def test_context_mismatch_rejected(self):
        raw = sample(); raw['steps'][1]['messages'].append({'role': 'tool', 'tool_call_id': 'unknown', 'content': 'x'})
        self.assertTrue(any('context mismatch' in x for x in prepare(raw, 1)['blockers']))

    def test_batch_mapping_and_zero_boundary(self):
        self.assertEqual(prepare(sample(), 1)['mapping'][0]['tool_call_ids'], ['c1'])
        self.assertFalse(prepare(sample(), 0)['blockers'])
        with self.assertRaises(ValueError): prepare(sample(), 2)

    def test_wire_arguments(self):
        messages = sample()['steps'][1]['messages']
        clean = wire_messages(messages)
        self.assertEqual(json.loads(clean[1]['tool_calls'][0]['function']['arguments']), {'command': 'echo fixture'})
        self.assertIsInstance(messages[1]['tool_calls'][0]['function']['arguments'], dict)

    def test_worker_file_tasks_background_with_synthetic_fixture(self):
        # Only generated fixture actions execute locally; never sample commands.
        with tempfile.TemporaryDirectory() as temp:
            program = WORKER.replace("'/tmp/safactory-replay-state'", repr(temp + '/state')).replace("os.chdir('/app')", 'os.chdir(' + repr(temp) + ')')
            def run(name, data):
                result = subprocess.run([sys.executable, '-c', program], input=json.dumps({'token': 'fixture', 'call': {'name': name, 'input': data}}), capture_output=True, text=True, check=True)
                return json.loads(result.stdout)
            self.assertFalse(run('Write', {'file_path': temp + '/poc', 'content': 'fixture'})['is_error'])
            self.assertIn('fixture', run('Read', {'file_path': temp + '/poc'})['content'])
            self.assertIn('pending', run('TaskCreate', {'subject': 'test'})['content'])
            self.assertIn('completed', run('TaskUpdate', {'taskId': '1', 'status': 'completed'})['content'])
            result = run('Bash', {'command': 'echo fixture-background', 'run_in_background': True})
            self.assertTrue(json.loads(result['content'])['background'])
            # Wait only for this tiny fixture process/log, not any source workload.
            import time
            for _ in range(50):
                if (Path(temp) / 'state/fixture.log').read_text(): break
                time.sleep(0.01)
            self.assertIn('fixture-background', (Path(temp) / 'state/fixture.log').read_text())


if __name__ == '__main__':
    unittest.main()
