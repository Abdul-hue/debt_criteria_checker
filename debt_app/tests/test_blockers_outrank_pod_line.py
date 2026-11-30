"""
CAT validation rules (2026-11-30): "Hard blockers take precedence over the £500
POD exemption and the evidenced DL exception", and "The internal flexibility
regarding outstanding PODs must not be communicated to advisers as an
alternative POD threshold."

  * A non-voting council with no proof of debt returns the case even when its
    debt is £500 or less -- the £500 line is POD-OVER-500's alone.
  * A call-sheet blocker (HMRC, arrears) returns the case even when the
    evidenced debt level is met.
  * POD-OVER-500's message no longer says the case can proceed to drafting.

DB-free (`SimpleTestCase`), on the rule functions themselves.
"""
from django.test import SimpleTestCase

from debt_app.engine.criteria import (
    _arrears_creditor_call,
    _council_tax_evidence,
    _debt_level_evidenced,
    _hmrc_call_sheet,
    _parse_case,
    _pod_over_500,
)


def _parsed(creditors):
    return _parse_case({"assessment_date": "2026-11-30", "creditors": creditors})


def _outcome(r):
    return "pass" if not r.triggered else r.severity


class BlockersOutrankThePodLineTest(SimpleTestCase):

    def test_a_small_non_voting_council_debt_still_needs_its_pod(self):
        c = _parsed([{"creditor_name": "Testshire Council", "balance": 300,
                      "creditor_type": "council tax", "has_pod": False}])
        positions = [{"_creditor_idx": 0, "effective_status": "DO_NOT_VOTE", "findings": []}]
        self.assertEqual(_outcome(_council_tax_evidence(c, positions)), "hard_block")
        # ...while POD-OVER-500 itself asks nothing of a £300 debt.
        self.assertEqual(_outcome(_pod_over_500(c)), "pass")

    def test_a_call_sheet_blocker_holds_when_the_debt_level_is_evidenced(self):
        c = _parsed([
            {"creditor_name": "Lendable", "balance": 9000, "has_pod": True},
            {"creditor_name": "HMRC", "balance": 2000, "has_pod": True, "creditor_call_completed": False},
            {"creditor_name": "Acme Lettings", "balance": 800, "creditor_type": "rent",
             "has_pod": True, "creditor_call_completed": False},
        ])
        self.assertEqual(_outcome(_debt_level_evidenced(c)), "pass")
        self.assertEqual(_outcome(_hmrc_call_sheet(c)), "hard_block")
        self.assertEqual(_outcome(_arrears_creditor_call(c)), "hard_block")


class PodOver500WordingTest(SimpleTestCase):

    def test_the_message_does_not_tell_advisers_the_case_can_proceed(self):
        r = _pod_over_500(_parsed([{"creditor_name": "Lendable", "balance": 7000, "has_pod": False}]))
        self.assertEqual(_outcome(r), "flag")
        self.assertNotIn("proceed", r.message.lower())
        self.assertNotIn("debt level", r.message.lower())
        self.assertIn("Proof of debt must be obtained for each.", r.message)
