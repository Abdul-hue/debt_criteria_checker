"""An unknown mortgage, a missing bankruptcy figure and a missing property value
are INCOMPLETE checks -- never a pass, never £0, never "no mortgage" (2026-12-10).

The case-assessment tool (CAT) withholds a figure it cannot reliably identify:
`property_value: null` when a property is not valued, `bankruptcy_return: null`
with it, and `mortgage_balance: null` with `mortgage_balance_unknown: true` when
a mortgage cannot be linked to the property. Before, the engine read the
unknown mortgage as £0 (WATCH-22.2 then used the no-mortgage threshold and a
hard block became a pass), passed TIG-15.5 / WATCH-22.3 as "does not apply",
and reported the per-creditor equity check as "condition satisfied" when it
never ran.

B -- an unknown mortgage: no equity, `mortgage_balance_known` False, the
`mortgage_details` set aside; a rule decides only what holds whatever the
mortgage is, else reports it could not be completed.
C -- TIG-15.5 / WATCH-22.3 with no bankruptcy figure: incomplete (info).
D -- the per-creditor equity check with no property value (or an unknown
mortgage that could matter): CREDITOR-EQUITY-UNVERIFIED, never a pass.
"""
from django.test import SimpleTestCase, TestCase

from debt_app.engine.criteria import (
    _check_creditor_individual,
    _evolve_01,
    _parse_case,
    _tig_15_4,
    _tig_15_5,
    _tig_16,
    _watch_22_2,
    _watch_22_3,
    _watch_22_4,
)
from debt_app.models import CreditorCriteria

_CREDITORS = [{"creditor_name": "Lendable", "balance": 30000, "creditor_type": "unsecured_loan"}]


def _case(**extra):
    payload = {"creditors": _CREDITORS, "has_property": True,
               "financial_summary": {"net_balance": 510, "total_income": 2000}}
    payload.update(extra)
    return _parse_case(payload)


class UnknownMortgageTests(SimpleTestCase):
    """B: what CAT sends when a mortgage cannot be linked to the property."""

    UNKNOWN = {"property_value": None, "mortgage_balance": None, "mortgage_balance_unknown": True,
               "bankruptcy_return": None}

    def test_it_is_parsed_as_unknown_not_as_no_mortgage(self):
        c = _case(**self.UNKNOWN, mortgage_details=[{"balance": 70000}])
        self.assertTrue(c["mortgage_unknown"])
        self.assertFalse(c["mortgage_balance_known"])
        self.assertIsNone(c["available_equity"])

    def test_without_the_flag_a_null_mortgage_is_still_none_recorded(self):
        """Older payloads (and a case with no mortgage found) keep their meaning."""
        c = _case(property_value=None, mortgage_balance=None)
        self.assertFalse(c["mortgage_unknown"])
        self.assertTrue(c["mortgage_balance_known"])
        self.assertEqual(c["mortgage_balance"], 0.0)

    def test_the_flag_means_nothing_without_a_property(self):
        c = _case(has_property=False, mortgage_balance=None, mortgage_balance_unknown=True)
        self.assertFalse(c["mortgage_unknown"])

    def test_watch_22_2_between_the_thresholds_is_incomplete_not_a_pass(self):
        """70.9 months: a breach with a mortgage (72), a pass without (60)."""
        r = _watch_22_2(_case(**self.UNKNOWN))
        self.assertEqual((r.severity, r.triggered), ("info", False))
        self.assertIn("could not be completed", r.message)

    def test_watch_22_2_decides_when_both_thresholds_agree(self):
        block = _watch_22_2(_case(**self.UNKNOWN, financial_summary={"net_balance": 700, "total_income": 2000}))
        self.assertEqual(block.severity, "hard_block")  # 51.6 months: at or below both
        passed = _watch_22_2(_case(**self.UNKNOWN, financial_summary={"net_balance": 400, "total_income": 2000}))
        self.assertEqual(passed.severity, "pass")       # 90.4 months: above both

    def test_a_known_mortgage_is_unchanged(self):
        r = _watch_22_2(_case(property_value=380000, mortgage_balance=150000))
        self.assertEqual(r.severity, "hard_block")

    def test_equity_rules_report_incomplete(self):
        c = _case(**self.UNKNOWN)
        self.assertEqual(_watch_22_4(c).severity, "info")
        self.assertEqual(_evolve_01(c).severity, "info")
        r = _tig_16(c)
        self.assertEqual(r.severity, "flag")
        self.assertIn("could not be identified", r.message)
        self.assertNotIn("£0.00", r.message)

    def test_a_value_with_an_unknown_mortgage_decides_only_what_holds_either_way(self):
        high = _case(property_value=380000, mortgage_balance=None, mortgage_balance_unknown=True)
        self.assertEqual(_watch_22_4(high).severity, "info")
        self.assertEqual(_tig_16(high).severity, "flag")
        low = _case(property_value=20000, mortgage_balance=None, mortgage_balance_unknown=True)
        self.assertEqual(_watch_22_4(low).severity, "pass")
        self.assertEqual(_tig_16(low).severity, "pass")

    def test_tig_15_4_with_hmrc(self):
        c = _case(property_value=380000, mortgage_balance=None, mortgage_balance_unknown=True)
        c.update(hmrc_is_creditor=True, hmrc_balance=5000.0)
        r = _tig_15_4(c)
        self.assertEqual(r.severity, "info")
        self.assertIn("could not be identified", r.message)


class MissingBankruptcyFigureTests(SimpleTestCase):
    """C: no bankruptcy figure is an incomplete check, never "does not apply"."""

    def test_tig_15_5(self):
        r = _tig_15_5(_case(bankruptcy_return=None))
        self.assertEqual((r.severity, r.triggered), ("info", False))
        self.assertIn("could not be completed", r.message)

    def test_watch_22_3(self):
        r = _watch_22_3(_case(bankruptcy_return=None))
        self.assertEqual((r.severity, r.triggered), ("info", False))

    def test_a_figure_is_still_judged(self):
        self.assertEqual(_tig_15_5(_case(bankruptcy_return=0)).severity, "pass")
        self.assertEqual(_tig_15_5(_case(bankruptcy_return=500000)).severity, "hard_block")


class PerCreditorEquityTests(TestCase):
    """D: a creditor that rejects on equity is never "satisfied" unchecked."""

    def setUp(self):
        CreditorCriteria.objects.create(
            creditor_name="Equity Strict Test Lender", representative="NONE", status="ACCEPT",
            reject_if_equity_exceeds_debt=True, is_active=True,
        )

    def _codes(self, **extra):
        case = _case(creditors=[{"creditor_name": "Equity Strict Test Lender", "balance": 30000,
                                 "creditor_type": "unsecured_loan"}], **extra)
        case.update({"aryza_reference": "T", "client_name": "T"})
        return [f["code"] for f in _check_creditor_individual(case)[0]["findings"]]

    def test_no_property_value_is_unverified_not_satisfied(self):
        codes = self._codes(property_value=None, mortgage_balance=150000)
        self.assertIn("CREDITOR-EQUITY-UNVERIFIED", codes)
        self.assertNotIn("CREDITOR-EQUITY-PASS", codes)

    def test_an_unknown_mortgage_that_could_matter_is_unverified(self):
        codes = self._codes(property_value=380000, mortgage_balance=None, mortgage_balance_unknown=True)
        self.assertIn("CREDITOR-EQUITY-UNVERIFIED", codes)
        self.assertNotIn("CREDITOR-EQUITY-EXCEEDS-DEBT", codes)

    def test_known_figures_are_judged_as_before(self):
        self.assertIn("CREDITOR-EQUITY-EXCEEDS-DEBT",
                      self._codes(property_value=380000, mortgage_balance=150000))
        self.assertIn("CREDITOR-EQUITY-PASS",
                      self._codes(property_value=200000, mortgage_balance=180000))
