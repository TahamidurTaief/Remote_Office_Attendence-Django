"""
Proposed database constraints and migration for EmployeeSalaryAssignment
(FOR REVIEW ONLY — DO NOT APPLY WITHOUT APPROVAL).

Assessment:
  - Application-level serialization via Employee.objects.select_for_update()
    protects against concurrent overlap races in PostgreSQL, while
    EmployeeSalaryAssignment.clean() enforces finite nonnegative amounts,
    valid payment_mode, active salary_structure, and effective_to >= effective_from.
  - Database-level constraints below provide defense-in-depth on PostgreSQL:
      1. CheckConstraint: gross_salary >= 0
      2. CheckConstraint: bank_limit >= 0
      3. CheckConstraint: effective_to IS NULL OR effective_to >= effective_from
      4. ExclusionConstraint (requires btree_gist extension):
         prevents overlapping [effective_from, effective_to] ranges per employee_id.

Proposed Migration (apps/payroll/migrations/0007_salary_assignment_constraints.py):
"""
from decimal import Decimal
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.contrib.postgres.operations import BtreeGistExtension
from django.db import migrations, models
from django.db.models import F, Func, Q, Value


class Migration(migrations.Migration):
    dependencies = [
        ("payroll", "0006_employeepayrollcalculation_payment_snapshot_and_more"),
    ]

    operations = [
        BtreeGistExtension(),
        migrations.AddConstraint(
            model_name="employeesalaryassignment",
            constraint=models.CheckConstraint(
                condition=Q(gross_salary__gte=Decimal("0.00")),
                name="salary_assign_gross_nonneg",
            ),
        ),
        migrations.AddConstraint(
            model_name="employeesalaryassignment",
            constraint=models.CheckConstraint(
                condition=Q(bank_limit__gte=Decimal("0.00")),
                name="salary_assign_bank_limit_nonneg",
            ),
        ),
        migrations.AddConstraint(
            model_name="employeesalaryassignment",
            constraint=models.CheckConstraint(
                condition=Q(effective_to__isnull=True) | Q(effective_to__gte=F("effective_from")),
                name="salary_assign_dates_ordered",
            ),
        ),
        migrations.AddConstraint(
            model_name="employeesalaryassignment",
            constraint=ExclusionConstraint(
                name="salary_assign_no_overlap",
                expressions=[
                    (
                        Func(
                            F("effective_from"),
                            Func(
                                F("effective_to"),
                                Value("infinity"),
                                function="COALESCE",
                                output_field=models.DateField(),
                            ),
                            Value("[]"),
                            function="daterange",
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                    ("employee", RangeOperators.EQUAL),
                ],
            ),
        ),
    ]
