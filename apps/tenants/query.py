from django.db import models


class TenantQuerySetMixin:
    """Mixin for querysets to support explicit tenant filtering."""
    def for_tenant(self, tenant):
        return self.filter(tenant=tenant)


def locked(record):
    """The current row of ``record``, locked until the transaction ends.

    Without select_related on purpose: when PostgreSQL has waited for the lock it checks the joins again, and a row whose
    stage or workflow was changed meanwhile is then "not found" or comes back without it.
    """
    return type(record)._base_manager.select_for_update().get(pk=record.pk)


def for_tenant(queryset_or_model, tenant):
    """
    Explicitly filters a queryset or model for a given tenant.
    Does not use automatic/magic global filters.
    """
    if hasattr(queryset_or_model, '_default_manager'):
        return queryset_or_model._default_manager.filter(tenant=tenant)
    return queryset_or_model.filter(tenant=tenant)
