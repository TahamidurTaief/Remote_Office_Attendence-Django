"""
Proposed schema and migration changes for NegativeNetPayPolicy.ZERO_OUT
("Zero Out and Carry Forward") — FOR REVIEW ONLY, DO NOT APPLY WITHOUT APPROVAL.

Audit finding:
  apps/payroll/models.py defines NegativeNetPayPolicy.ZERO_OUT ('zero_out', 'Zero Out and Carry Forward'),
  but EmployeePayrollCalculation currently has no field to persist the carried-forward
  negative balance for subsequent payroll runs.

Proposed Model Field on EmployeePayrollCalculation:
  - carry_forward_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Unrecovered negative net pay carried forward to the next payroll period.",
    )

Proposed Migration (apps/payroll/migrations/0007_employeepayrollcalculation_carry_forward.py):
"""
from decimal import Decimal
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("payroll", "0006_employeepayrollcalculation_payment_snapshot_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="employeepayrollcalculation",
            name="carry_forward_amount",
            field=models.DecimalField(
                decimal_places=2,
                default=Decimal("0.00"),
                help_text="Unrecovered negative net pay carried forward to the next payroll period.",
                max_digits=12,
            ),
        ),
    ]
