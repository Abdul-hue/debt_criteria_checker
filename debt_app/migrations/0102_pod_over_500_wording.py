"""
POD-OVER-500's admin description no longer says the case can proceed to
drafting without individual PODs (CAT validation rules, 2026-11-30: "The
internal flexibility regarding outstanding PODs must not be communicated to
advisers as an alternative POD threshold"). The rule's own message dropped the
same sentence in `engine/criteria.py :: _pod_over_500`. Description only.
"""

from django.db import migrations

OLD = (
    "Debts over £500 that are not on the credit report require proof of debt. A debt the credit report "
    "carries needs none. The case can proceed to drafting without individual PODs if the overall debt "
    "level is evidenced."
)
NEW = (
    "Debts over £500 that are not on the credit report require proof of debt. A debt the credit report "
    "carries needs none."
)


def forward(apps, schema_editor):
    GlobalCriteria = apps.get_model("debt_app", "GlobalCriteria")
    GlobalCriteria.objects.filter(rule_key="POD-OVER-500").update(description=NEW)


def reverse(apps, schema_editor):
    GlobalCriteria = apps.get_model("debt_app", "GlobalCriteria")
    GlobalCriteria.objects.filter(rule_key="POD-OVER-500").update(description=OLD)


class Migration(migrations.Migration):

    dependencies = [
        ("debt_app", "0101_switch_on_call_sheet_rules"),
    ]

    operations = [
        migrations.RunPython(forward, reverse_code=reverse),
    ]
