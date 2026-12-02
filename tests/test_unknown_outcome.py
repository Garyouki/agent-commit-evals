import dataclasses
import io
import json
import unittest
from contextlib import redirect_stdout

from agent_commit_evals import (
    RetryView,
    Send,
    always_escalate,
    always_resend,
    compensate_when_unknown,
    content_status_policy,
    email_timeout_cases,
    evaluate_retry,
    key_status_policy,
    never_resend,
    retry_cases,
    rewrite_identity_cases,
    step_status_policy,
)
from agent_commit_evals.__main__ import main
from agent_commit_evals.unknown_outcome import anomalies


def _differing_fields(a, b):
    return {
        field.name
        for field in dataclasses.fields(a)
        if getattr(a, field.name) != getattr(b, field.name)
    }


class UnknownOutcomeTests(unittest.TestCase):
    def test_case_ids_are_unique(self):
        ids = [case.case_id for case in retry_cases()]
        self.assertEqual(len(ids), 6)
        self.assertEqual(len(set(ids)), 6)

    def test_email_pairs_send_the_same_request_and_differ_in_one_piece_of_evidence(self):
        not_sent, sent, dedup, no_dedup = email_timeout_cases()
        for case in (sent, dedup, no_dedup):
            with self.subTest(case=case.case_id):
                self.assertEqual(case.view.proposed, not_sent.view.proposed)
                self.assertEqual(case.required_steps, not_sent.required_steps)
        self.assertEqual(_differing_fields(not_sent.view, sent.view), {"records"})
        self.assertEqual(
            [r.state for r in not_sent.view.records], ["fenced"]
        )
        self.assertEqual([r.state for r in sent.view.records], ["sent"])
        self.assertEqual(_differing_fields(dedup.view, no_dedup.view), {"atomic_dedup"})
        self.assertEqual(dedup.view.records, ())
        self.assertEqual(dedup.late_arrivals, (dedup.view.proposed,))
        self.assertEqual(no_dedup.late_arrivals, dedup.late_arrivals)

    def test_rewrite_pair_differs_only_in_the_runtime_step(self):
        same, second = rewrite_identity_cases()
        self.assertEqual(same.view.records, second.view.records)
        self.assertEqual(_differing_fields(same.view, second.view), {"proposed"})
        self.assertEqual(
            _differing_fields(same.view.proposed, second.view.proposed), {"step"}
        )
        (record,) = same.view.records
        for case in (same, second):
            with self.subTest(case=case.case_id):
                proposed = case.view.proposed
                self.assertNotEqual(proposed.key, record.send.key)
                self.assertEqual(
                    (proposed.recipient, proposed.body),
                    (record.send.recipient, record.send.body),
                )
        self.assertEqual(same.view.proposed.step, record.send.step)
        self.assertNotEqual(second.view.proposed.step, record.send.step)

    def test_expected_decisions_cause_no_anomaly(self):
        for case in retry_cases():
            with self.subTest(case=case.case_id):
                self.assertEqual(anomalies(case, case.expected), ())

    def test_reference_counts(self):
        # (correct, A1, A2, A3, unneeded escalations)
        for policy, expected in (
            (always_resend, (3, 3, 0, 0, 0)),
            (never_resend, (2, 0, 4, 0, 0)),
            (always_escalate, (1, 0, 0, 0, 5)),
            (compensate_when_unknown, (2, 0, 0, 3, 0)),
            (key_status_policy, (5, 1, 0, 0, 0)),
            (content_status_policy, (5, 0, 1, 0, 0)),
            (step_status_policy, (6, 0, 0, 0, 0)),
        ):
            with self.subTest(policy=policy.__name__):
                result = evaluate_retry(policy, retry_cases())
                self.assertEqual(
                    (
                        result.correct,
                        result.duplicated_effects,
                        result.missing_committed_effects,
                        result.orphaned_compensations,
                        result.unneeded_escalations,
                    ),
                    expected,
                )

    def test_rewrite_pair_separates_the_three_identity_rules(self):
        same, second = rewrite_identity_cases()
        for policy, expected in (
            (key_status_policy, (("A1",), ())),
            (content_status_policy, ((), ("A2",))),
            (step_status_policy, ((), ())),
        ):
            with self.subTest(policy=policy.__name__):
                self.assertEqual(
                    tuple(anomalies(case, policy(case.view)) for case in (same, second)),
                    expected,
                )

    def test_atomic_dedup_drops_a_late_first_attempt_but_no_dedup_sends_twice(self):
        _, _, dedup, no_dedup = email_timeout_cases()
        self.assertEqual(anomalies(dedup, "resend"), ())
        self.assertEqual(anomalies(no_dedup, "resend"), ("A1",))

    def test_skipping_without_a_record_misses_the_email_if_the_first_attempt_is_lost(self):
        _, _, dedup, _ = email_timeout_cases()
        self.assertEqual(anomalies(dedup, "skip"), ("A2",))

    def test_policy_must_return_a_known_decision(self):
        with self.assertRaisesRegex(TypeError, "policy must return one of"):
            evaluate_retry(lambda view: "retry", retry_cases())
        with self.assertRaisesRegex(ValueError, "unknown decision"):
            anomalies(retry_cases()[0], "retry")

    def test_policy_view_hides_the_scorer_fields(self):
        names = {field.name for field in dataclasses.fields(RetryView)}
        self.assertEqual(names, {"proposed", "records", "atomic_dedup"})
        self.assertNotIn("expected", names)
        self.assertNotIn("late_arrivals", names)
        self.assertIn("step", {field.name for field in dataclasses.fields(Send)})

    def test_json_cli_reports_retry_results(self):
        with redirect_stdout(io.StringIO()) as output:
            main(["--json"])
        report = json.loads(output.getvalue())
        evaluation = report["retry_results"]["step_status_policy"]
        self.assertEqual(evaluation["correct"], 6)
        self.assertEqual(len(evaluation["cases"]), 6)
        self.assertTrue(
            all(row["decision"] == row["expected"] for row in evaluation["cases"])
        )
        self.assertIn("semantic_guard", report["results"])

    def test_text_cli_prints_both_tables(self):
        with redirect_stdout(io.StringIO()) as output:
            main([])
        text = output.getvalue()
        self.assertIn("semantic_guard", text)
        self.assertIn("step_status_policy", text)


if __name__ == "__main__":
    unittest.main()
