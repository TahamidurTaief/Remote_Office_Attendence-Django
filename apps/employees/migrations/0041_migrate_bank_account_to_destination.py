import re
from django.db import migrations


WALLET_RE = re.compile(r'^01[3-9]\d{8}$')


def migrate_bank_accounts_to_destinations(apps, schema_editor):
    Employee = apps.get_model('employees', 'Employee')
    PayrollPaymentDestination = apps.get_model('payroll', 'PayrollPaymentDestination')
    Tenant = apps.get_model('tenants', 'Tenant')
    TenantMembership = apps.get_model('tenants', 'TenantMembership')

    from apps.employees.bank_crypto import encrypt_account_number, normalize_account_number

    default_tenant = Tenant.objects.order_by('id').first()

    for emp in Employee.objects.exclude(bank_account='').exclude(bank_account__isnull=True).select_related('user'):
        raw_val = (emp.bank_account or '').strip()
        if not raw_val:
            continue

        tenant = None
        if emp.user_id:
            mem = TenantMembership.objects.filter(user_id=emp.user_id, is_active=True).select_related('tenant').first()
            if mem:
                tenant = mem.tenant
        if not tenant:
            tenant = default_tenant
        if not tenant:
            continue

        pm = (emp.payment_method or '').strip().lower()
        if pm == 'mobile':
            pm = 'mfs'
        if pm not in ('bank', 'cash', 'mfs', 'split'):
            pm = 'bank'

        cleaned = normalize_account_number(raw_val)
        digits_only = re.sub(r'[\s\-]', '', raw_val)

        # Garbage detection: letters only, no digits, or too short (< 6 chars)
        is_garbage = (not re.search(r'\d', raw_val)) or len(cleaned) < 6

        dest, _ = PayrollPaymentDestination.objects.get_or_create(
            employee=emp,
            defaults={
                'tenant': tenant,
                'payment_type': pm,
                'bank_name': emp.bank_name or '',
                'account_holder_name': f"{emp.first_name or ''} {emp.last_name or ''}".strip(),
            },
        )

        if is_garbage:
            flag_note = f"needs review: {raw_val}"
            existing_notes = (dest.notes or '').strip()
            if flag_note not in existing_notes:
                dest.notes = f"{existing_notes}\n{flag_note}".strip() if existing_notes else flag_note
            dest.save(update_fields=['notes'])
        elif pm == 'mfs' and WALLET_RE.match(digits_only):
            dest.payment_type = 'mfs'
            dest.wallet_number_encrypted = encrypt_account_number(digits_only)
            dest.wallet_number_last4 = digits_only[-4:]
            dest.save(update_fields=['payment_type', 'wallet_number_encrypted', 'wallet_number_last4'])
        else:
            dest.payment_type = pm if pm in ('bank', 'split') else 'bank'
            if not dest.bank_name and emp.bank_name:
                dest.bank_name = emp.bank_name
            dest.account_number_encrypted = encrypt_account_number(cleaned)
            dest.account_number_last4 = cleaned[-4:] if len(cleaned) >= 4 else cleaned
            dest.save(update_fields=['payment_type', 'bank_name', 'account_number_encrypted', 'account_number_last4'])

        emp.bank_account = ''
        emp.save(update_fields=['bank_account'])


class Migration(migrations.Migration):

    dependencies = [
        ('employees', '0040_backfill_missing_employee_profiles'),
        ('payroll', '0011_employeepayrollcalculation_mfs_payable'),
        ('tenants', '0004_companyconfiguration'),
    ]

    operations = [
        migrations.RunPython(migrate_bank_accounts_to_destinations, reverse_code=migrations.RunPython.noop),
    ]
