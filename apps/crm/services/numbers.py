"""Document numbers without gaps under load: HV-2026-0001."""
from django.db import transaction
from django.utils import timezone

from ..models import NumberSequence


@transaction.atomic
def next_number(tenant, prefix):
    """The row lock makes parallel requests wait for each other; UNIQUE constraints on the documents back it up."""
    year = timezone.localdate().year
    NumberSequence.objects.get_or_create(tenant=tenant, prefix=prefix, year=year)
    row = NumberSequence.objects.select_for_update().get(tenant=tenant, prefix=prefix, year=year)
    row.last += 1
    row.save(update_fields=['last', 'updated_at'])
    return f'{prefix}-{year}-{row.last:04d}'
