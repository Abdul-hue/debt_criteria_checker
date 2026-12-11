"""
Bamboo fails the whole case (manager, 2026-12-10).

"If Bamboo is a listed creditor, DL must be £9,600 as a minimum and DI should
indicate that the debt can not be paid in less than 96 months. Credit report
should indicate that the debt was taken out more than 3 months. Example: DL is
£12,647/96 (months) = £131.73. So DI will be need to be less than £131.73. If
these are not met, autofail."

Fields: reject_if_total_debt_below, reject_if_debt_repayable_within_months,
account_age_months, and fail_case_on_debt_checks (migration 0103).
"""
from decimal import Decimal

from django.test import TestCase

from debt_app.engine.criteria import _check_creditor_individual, _parse_case, assess_case
from debt_app.models import CreditorCriteria


def _codes(pos):
    return {f["code"] for f in pos["findings"]}


def _case_fail_codes(pos):
    return {f["code"] for f in pos["findings"] if f.get("fails_case")}


def _creditor_blocks(result):
    return [r for r in result["hard_blocks"] if r.rule_id == "CREDITOR-BLOCKED"]


class BambooRowTests(TestCase):
    def test_migration_sets_bamboo(self):
        bamboo = CreditorCriteria.objects.get(creditor_name__iexact="Bamboo")
        self.assertEqual(bamboo.reject_if_total_debt_below, Decimal("9600.00"))
        self.assertTrue(bamboo.fail_case_on_debt_checks)
        self.assertEqual(bamboo.reject_if_debt_repayable_within_months, 96)
        self.assertEqual(bamboo.account_age_months, 3)

    def test_plata_is_not_changed(self):
        for plata in CreditorCriteria.objects.filter(creditor_name__icontains="Plata"):
            self.assertFalse(plata.fail_case_on_debt_checks)
            self.assertIsNone(plata.reject_if_total_debt_below)


class BambooPositionTests(TestCase):
    """Per creditor: each failed check is a REJECT marked fails_case."""

    def setUp(self):
        CreditorCriteria.objects.update_or_create(
            creditor_name="Bamboo",
            defaults=dict(is_active=True, reject_if_total_debt_below=Decimal("9600"),
                          reject_if_debt_repayable_within_months=96, account_age_months=3,
                          fail_case_on_debt_checks=True),
        )

    def _position(self, total_debt, di, age=12):
        bamboo = {"creditor_name": "Bamboo", "balance": 3620}
        if age is not None:
            bamboo["account_age_months"] = age
        other = {"creditor_name": "Bamboo Test Other Lender", "balance": total_debt - 3620}
        case = _parse_case({"creditors": [bamboo, other], "monthly_di": di})
        case.update({"aryza_reference": "T", "client_name": "T"})
        return next(p for p in _check_creditor_individual(case, estimated_dividend_pence=50)
                    if p["creditor_name"] == "Bamboo")

    def test_manager_example_di_at_the_limit_fails(self):
        # £12,647 / 96 = £131.739... -> limit £131.73; DI must be LESS than it.
        pos = self._position(12647, 131.73)
        self.assertEqual(_case_fail_codes(pos), {"CREDITOR-REPAYABLE-TOO-SOON-REJECT"})
        self.assertEqual(pos["effective_status"], "REJECT")
        reason = next(f["reason"] for f in pos["findings"]
                      if f["code"] == "CREDITOR-REPAYABLE-TOO-SOON-REJECT")
        self.assertIn("DI of £131.73 is not less than £131.73 (total debt £12,647.00 / 96)", reason)

    def test_manager_example_di_under_the_limit_passes(self):
        pos = self._position(12647, 131.72)
        self.assertEqual(_case_fail_codes(pos), set())
        self.assertIn("CREDITOR-REPAYABLE-PASS", _codes(pos))
        self.assertIn("CREDITOR-MIN-TOTAL-DEBT-PASS", _codes(pos))
        self.assertIn("CREDITOR-LOAN-AGE-PASS", _codes(pos))

    def test_no_di_cannot_repay_so_no_fail(self):
        pos = self._position(12647, 0)
        self.assertNotIn("CREDITOR-REPAYABLE-TOO-SOON-REJECT", _codes(pos))

    def test_total_debt_under_9600_fails(self):
        pos = self._position(9599.99, 50)
        self.assertIn("CREDITOR-MIN-TOTAL-DEBT-REJECT", _case_fail_codes(pos))
        self.assertEqual(pos["effective_status"], "REJECT")

    def test_total_debt_of_exactly_9600_passes(self):
        pos = self._position(9600, 50)
        self.assertNotIn("CREDITOR-MIN-TOTAL-DEBT-REJECT", _codes(pos))

    def test_loan_under_3_months_fails(self):
        pos = self._position(12647, 100, age=2)
        self.assertEqual(_case_fail_codes(pos), {"CREDITOR-LOAN-TOO-RECENT-REJECT"})

    def test_unknown_loan_age_is_flagged_not_failed(self):
        pos = self._position(12647, 100, age=None)
        self.assertIn("CREDITOR-LOAN-AGE-UNVERIFIED", _codes(pos))
        self.assertEqual(_case_fail_codes(pos), set())

    def test_description_mentions_the_rules(self):
        pos = self._position(12647, 100)
        self.assertIn("It will reject if the customer's total debt is under £9,600.00.", pos["checks_description"])
        self.assertIn("the whole case fails", pos["checks_description"])


class MinimumDebtWithoutCaseFailTests(TestCase):
    """reject_if_total_debt_below alone is a NO vote, never a case fail."""

    def test_reject_vote_only(self):
        CreditorCriteria.objects.update_or_create(
            creditor_name="Bamboo Test Minimum Lender",
            defaults=dict(is_active=True, status="ACCEPT", representative="NONE",
                          reject_if_total_debt_below=Decimal("9600")),
        )
        case = _parse_case({"creditors": [{"creditor_name": "Bamboo Test Minimum Lender", "balance": 5000}]})
        case.update({"aryza_reference": "T", "client_name": "T"})
        pos = _check_creditor_individual(case, estimated_dividend_pence=50)[0]
        self.assertIn("CREDITOR-MIN-TOTAL-DEBT-REJECT", _codes(pos))
        self.assertEqual(pos["effective_status"], "REJECT")
        self.assertEqual(_case_fail_codes(pos), set())


class BambooAssessCaseTests(TestCase):
    """The whole assessment: a failed check is a CREDITOR-BLOCKED hard block."""

    def setUp(self):
        CreditorCriteria.objects.update_or_create(
            creditor_name="Bamboo",
            defaults=dict(is_active=True, reject_if_total_debt_below=Decimal("9600"),
                          reject_if_debt_repayable_within_months=96, account_age_months=3,
                          fail_case_on_debt_checks=True),
        )
        CreditorCriteria.objects.update_or_create(
            creditor_name="Bamboo Test Other Lender",
            defaults=dict(is_active=True, status="ACCEPT", representative="NONE"),
        )

    def _assess(self, total_debt, di, age=12, bamboo_name="BAMBOO LIMITED"):
        return assess_case({
            "application_id": "BAMBOO",
            "assessment_date": "2026-12-10",
            "monthly_di": di,
            "creditors": [
                {"name": bamboo_name, "balance": 3620.0, "creditor_type": "personal_loan",
                 "account_age_months": age},
                {"name": "Bamboo Test Other Lender", "balance": total_debt - 3620.0,
                 "creditor_type": "personal_loan"},
            ],
        }, set())

    def test_failed_term_blocks_the_case(self):
        result = self._assess(12647.0, 140.0)
        blocks = _creditor_blocks(result)
        self.assertEqual(len(blocks), 1)
        self.assertIn("Bamboo is a creditor on this case and its criteria are not met, so the case fails.",
                      blocks[0].message)
        self.assertIn("DI of £140.00 is not less than £131.73", blocks[0].message)
        self.assertNotIn("BAMBOO LIMITED:", blocks[0].message)
        self.assertEqual(result["overall"], "blocked")
        # Judged per creditor, so the case-level flag does not repeat it.
        self.assertFalse([r for r in result["flags"] if r.rule_id == "DEBT-REPAYABILITY-REJECT"])

    def test_two_failed_checks_are_one_hard_block(self):
        result = self._assess(9000.0, 120.0, age=1)
        blocks = _creditor_blocks(result)
        self.assertEqual(len(blocks), 1)
        self.assertIn("total debt is £9,000.00", blocks[0].message)
        self.assertIn("loan is 1 month(s) old", blocks[0].message)
        self.assertIn("DI of £120.00", blocks[0].message)

    def test_all_checks_met_no_hard_block(self):
        result = self._assess(12647.0, 120.0)
        self.assertEqual(_creditor_blocks(result), [])

    def test_no_bamboo_no_block(self):
        result = assess_case({
            "application_id": "NO-BAMBOO",
            "assessment_date": "2026-12-10",
            "monthly_di": 500.0,
            "creditors": [{"name": "Bamboo Test Other Lender", "balance": 5000.0,
                           "creditor_type": "personal_loan"}],
        }, set())
        self.assertEqual(_creditor_blocks(result), [])

    def test_other_creditors_keep_the_case_level_flag(self):
        CreditorCriteria.objects.update_or_create(
            creditor_name="Bamboo Test 84 Month Lender",
            defaults=dict(is_active=True, status="ACCEPT", representative="NONE",
                          reject_if_debt_repayable_within_months=84),
        )
        result = assess_case({
            "application_id": "TERM-FLAG",
            "assessment_date": "2026-12-10",
            "monthly_di": 500.0,
            "creditors": [{"name": "Bamboo Test 84 Month Lender", "balance": 12000.0,
                           "creditor_type": "personal_loan"}],
        }, set())
        self.assertTrue([r for r in result["flags"] if r.rule_id == "DEBT-REPAYABILITY-REJECT"])
        self.assertEqual(_creditor_blocks(result), [])
