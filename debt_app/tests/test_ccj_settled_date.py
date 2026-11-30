"""An Experian judgment paid off prints its settled DATE (2026-11-27).

CAT case 439440: the Experian report printed

    Type: Judgement - Satisfied Judgement
    Amount: £1272.0
    Settled: 2023-09-14

Only "Settled: Y" counted as settled, so the date read as NOT settled and CAT
asked for proof of debt on a "CCJ (Undeclared) £1,272" paid two years before.
"""
from django.test import SimpleTestCase

from debt_app.integrations.credit_report import _experian_settled, extract_public_information


def _record(type_text, settled_line):
    """One printed Experian judgment, as the 439440 report prints it."""
    return ("Applicant - Current Address\n"
            "• Name: MISS A CLIENT\n"
            "• Address: 1, A ROAD, A TOWN, AB1 2CD\n"
            "• Date: 13-10-2021\n"
            f"• Type: {type_text}\n"
            "• Amount: £1272.0\n"
            + (f"• {settled_line}\n" if settled_line else "")
            + "• Source: REGISTRY TRUST LTD\n"
            "• Court Name: H8GC2E2H\n"
            "• Court Plaintif Number: NCCMCC\n"
            "• Court Order Number: 2302499942\n"
            "• House Match: Exact Match\n")


def _settled(type_text, settled_line):
    info = extract_public_information("Public Information\n• Number: 1\n"
                                      + _record(type_text, settled_line))
    [ccj] = info["ccjs"]
    return ccj["settled"]


class SettledDateTests(SimpleTestCase):

    def test_case_439440_satisfied_with_a_date_is_settled(self):
        self.assertIs(_settled("Judgement - Satisfied Judgement", "Settled: 2023-09-14"), True)

    def test_a_date_alone_is_settled(self):
        self.assertIs(_settled("Judgement - Judgement", "Settled: 2023-09-14"), True)
        self.assertIs(_settled("Judgement - Judgement", "Settled: 14-09-2023"), True)

    def test_satisfied_type_alone_is_settled(self):
        self.assertIs(_settled("Judgement - Satisfied Judgement", None), True)

    def test_unpaid_judgment_is_not_settled(self):
        self.assertIs(_settled("Judgement - Judgement", "Settled: N"), False)

    def test_yes_is_still_settled(self):
        self.assertIs(_settled("Judgement - Judgement", "Settled: Y"), True)

    def test_nothing_printed_is_unknown(self):
        self.assertIsNone(_settled("Judgement - Judgement", None))

    def test_unsatisfied_is_not_read_as_satisfied(self):
        self.assertIs(_experian_settled("N", "Type: Judgement - Unsatisfied Judgement"), False)
        self.assertIsNone(_experian_settled("", "Type: Judgement - Unsatisfied Judgement"))

    def test_the_other_fields_are_unchanged(self):
        info = extract_public_information(
            "Public Information\n• Number: 1\n"
            + _record("Judgement - Satisfied Judgement", "Settled: 2023-09-14"))
        [ccj] = info["ccjs"]
        self.assertEqual(ccj["amount_pence"], 127200)
        self.assertEqual(ccj["date"], "13-10-2021")
        self.assertEqual(ccj["case_number"], "2302499942")
        self.assertEqual(ccj["court_name"], "H8GC2E2H")


class TwoReportsOneJudgmentTests(SimpleTestCase):
    """439440's two reports, as the engine reads them: the Aryza search (paid)
    and the Experian report printed differently. One judgment, paid."""

    ARYZA = {"amount_pence": 127200, "settled": True, "date": "2021-10-13",
             "case_number": "H8GC2E2H", "court_name": "Civil National Business Centre"}
    EXPERIAN = {"amount_pence": 127200, "settled": False, "date": "13-10-2021",
                "case_number": "2302499942", "court_name": "H8GC2E2H"}

    def _merged(self, first, second):
        from debt_app.integrations.credit_report import merge_public_signals
        return merge_public_signals([
            {"has_ccj": True, "public_information": {"has_ccj": True, "ccj_count": 1, "ccjs": [first]}},
            {"has_ccj": True, "public_information": {"has_ccj": True, "ccj_count": 1, "ccjs": [second]}},
        ])["public_information"]

    def test_one_judgment_and_it_is_paid_whichever_report_comes_first(self):
        for first, second in ((self.EXPERIAN, self.ARYZA), (self.ARYZA, self.EXPERIAN)):
            with self.subTest(first=first["date"]):
                info = self._merged(first, second)
                self.assertEqual(1, info["ccj_count"])
                self.assertEqual(127200, info["ccj_total_pence"])
                self.assertIs(True, info["ccjs"][0]["settled"])

    def test_the_input_records_are_not_changed(self):
        self._merged(dict(self.EXPERIAN), self.ARYZA)
        self.assertIs(False, self.EXPERIAN["settled"])

    def test_two_numbers_at_one_court_are_two_judgments(self):
        from debt_app.integrations.credit_report import unique_judgments
        a = {"amount_pence": 50000, "date": "02-01-2024", "case_number": "K1AB",
             "court_name": "Civil National Business Centre"}
        self.assertEqual(2, len(unique_judgments([a, dict(a, case_number="K2CD")])))
