"""
Bamboo: three checks that fail the whole case (manager, 2026-12-10).

"If Bamboo is a listed creditor, DL must be £9,600 as a minimum and DI should
indicate that the debt can not be paid in less than 96 months. Credit report
should indicate that the debt was taken out more than 3 months. ... If these
are not met, autofail."

Two new CreditorCriteria fields:

- reject_if_total_debt_below: the minimum total unsecured debt (Bamboo £9,600).
- fail_case_on_debt_checks: when the minimum total debt, the repayment term
  (reject_if_debt_repayable_within_months) or the loan age
  (account_age_months) is not met, the engine raises a CREDITOR-BLOCKED hard
  block for the whole case, not only a REJECT vote for the creditor.

Bamboo gets £9,600 and the switch. Its 96-month term (0010) and 3-month loan
age are filled in only where they are still empty, so a value a manager has
already set is left as it is (the 0091 convention). Plata Loans (BAMBOO) is
NOT changed: the ruling names Bamboo only.
"""

from decimal import Decimal

from django.db import migrations, models

BAMBOO = "Bamboo"
MIN_TOTAL_DEBT = Decimal("9600.00")
REPAYABLE_WITHIN_MONTHS = 96
LOAN_AGE_MONTHS = 3


def forwards(apps, schema_editor):
    CreditorCriteria = apps.get_model("debt_app", "CreditorCriteria")
    rows = CreditorCriteria.objects.filter(creditor_name__iexact=BAMBOO)
    rows.update(reject_if_total_debt_below=MIN_TOTAL_DEBT, fail_case_on_debt_checks=True)
    rows.filter(reject_if_debt_repayable_within_months__isnull=True).update(
        reject_if_debt_repayable_within_months=REPAYABLE_WITHIN_MONTHS)
    rows.filter(account_age_months__isnull=True).update(account_age_months=LOAN_AGE_MONTHS)


def backwards(apps, schema_editor):
    # The two new columns go with the schema step. The term and the loan age
    # are left: they may have been set before this migration.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('debt_app', '0102_pod_over_500_wording'),
    ]

    operations = [
        migrations.AddField(
            model_name='creditorcriteria',
            name='fail_case_on_debt_checks',
            field=models.BooleanField(default=False, help_text="Fail the whole case (a CREDITOR-BLOCKED hard block), not just this creditor's vote, when its minimum total debt, its repayment term (reject_if_debt_repayable_within_months) or its loan age (account_age_months) is not met."),
        ),
        migrations.AddField(
            model_name='creditorcriteria',
            name='reject_if_total_debt_below',
            field=models.DecimalField(blank=True, decimal_places=2, help_text="Reject if the client's total unsecured debt is below this amount (£).", max_digits=10, null=True),
        ),
        migrations.RunPython(forwards, reverse_code=backwards),
    ]
