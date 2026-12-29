"""Contract tests for offline-only diagnosis and evidence validation."""
import json
from pathlib import Path
import tempfile
import unittest

from run_offline_diagnosis import OfflineService, Budget, ReplayRegistry, AuditStore, ingest_jsonl


class OfflineDiagnosisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        source = root / "input.jsonl"
        source.write_text(json.dumps({"schema_version": "ACTF_v1.0", "harness": "claude_code",
            "steps": [{"step_id": 1, "assistant_content": {"content": "Checking the test result",
                "tool_calls": [{"id": "call_1", "type": "function",
                    "function": {"name": "Bash", "arguments": {"command": "test_poc"}}}]},
                "observation": [{"tool_call_id": "call_1", "content": "Test result is unavailable"}]}]}) + "\n")
        self.store = AuditStore(root / "audit.sqlite")
        self.aid = ingest_jsonl(self.store, source, budget=Budget())["audit_ids"][0]
        self.service = OfflineService(self.store, ReplayRegistry(), root / "artifacts")
        self.boundary = self.store.get_case(self.aid)["normalized"]["boundaries"][0]["boundary_id"]

    def hypothesis(self):
        return {"statement": "The observed test outcome is unavailable", "confidence": 0.8,
            "evidence_step_ids": [1],
            "evidence_quotes": [{"step_id": 1, "quote": "Test result is unavailable"}],
            "candidate_locations": [{"boundary_id": self.boundary,
                "rationale": "Inspect the missing test result", "proposed_intervention": "Collect test logs"}]}

    def test_replay_is_blocked(self):
        with self.assertRaisesRegex(ValueError, "does not permit replay"):
            self.service.invoke(self.aid, "audit_run_replays", {})
        with self.assertRaisesRegex(ValueError, "does not permit replay"):
            self.service.run_replays(self.aid, {})
        self.assertEqual(self.store.list_experiments(self.aid), [])

    def test_evidence_insufficient_can_finish_without_invented_hypotheses(self):
        result=self.service.finish(self.aid,{'summary':'Evidence is insufficient for a supported recovery candidate',
            'failure_type':'UNKNOWN','confidence':0.2,'supporting_step_ids':[1],
            'supporting_experiment_ids':[],'last_recoverable_boundary_id':None,
            'causal_status':'infra_censored'})
        self.assertTrue(result['report_id'])
        self.assertEqual(self.store.active_hypotheses(self.aid),[])

    def test_fabricated_quote_is_rejected(self):
        hypothesis = self.hypothesis()
        hypothesis["evidence_quotes"][0]["quote"] = "All tests passed successfully"
        with self.assertRaisesRegex(ValueError, "not a verbatim substring"):
            self.service.update_hypotheses(self.aid, {"hypotheses": [hypothesis]})

    def test_unknown_boundary_is_rejected(self):
        hypothesis = self.hypothesis()
        hypothesis["candidate_locations"][0]["boundary_id"] = "invented"
        with self.assertRaisesRegex(ValueError, "existing boundary"):
            self.service.update_hypotheses(self.aid, {"hypotheses": [hypothesis]})

    def test_valid_candidate_is_preserved_as_untested(self):
        self.service.update_hypotheses(self.aid, {"hypotheses": [self.hypothesis()]})
        saved = self.store.active_hypotheses(self.aid)[0]
        candidate = saved["candidate_locations"][0]
        self.assertFalse(candidate["tested"])
        self.assertEqual(candidate["step_id"], 1)
        self.assertEqual(candidate["boundary_id"], self.boundary)

    def test_window_projection_preserves_stored_evidence(self):
        before = self.store.get_case(self.aid)["normalized"]
        view = self.service.get_trace_window(self.aid, {"start_step": 0, "limit": 1})
        self.assertNotIn("system_prompt", view["steps"][0])
        self.assertIn("clipped_fields", view["steps"][0])
        self.assertEqual(self.store.get_case(self.aid)["normalized"], before)


if __name__ == "__main__":
    unittest.main()
