"""Starting configuration of a company. Only adds what is missing; everything can be edited in Settings > CRM."""
import uuid

from django.db import transaction

from .models import BusinessUnit, LeadSource, LostReason, PipelineStage

# name, probability, days allowed, needed before entering, outcome
HVAC = (('New Enquiry', 5, 1, []), ('Contacted', 10, 3, []), ('Site Survey Scheduled', 20, 7, []),
        ('Survey Done', 35, 5, ['survey']), ('Proposal / BOQ Sent', 50, 14, ['amount', 'quotation']),
        ('Negotiation', 75, 14, ['amount', 'expected_close']), ('Won', 100, None, [], 'won'), ('Lost', 0, None, [], 'lost'))
DISPLAY = (('New Quote Request', 10, 1, []), ('Model Suggested', 30, 3, []), ('Quote Sent', 50, 7, ['quotation']),
           ('Negotiation', 75, 7, ['amount']), ('Won', 100, None, [], 'won'), ('Lost', 0, None, [], 'lost'))
RETAIL = (('New', 20, 2, []), ('Quoted', 60, 7, ['quotation']), ('Won', 100, None, [], 'won'), ('Lost', 0, None, [], 'lost'))


def _q(key, label, kind='text', choices=None):
    return {'key': key, 'label': label, 'type': kind, **({'choices': choices} if choices else {})}


TERMS = 'Prices are in BDT.\nPayment: 50% with the work order, 50% on delivery.\nWarranty as stated per item.'
UNITS = (
    dict(code='hvac', name='HVAC', quote_prefix='HV', website='https://signtechlimited.com', won_needs_quote=True,
         creates_project=True, stages=HVAC, quote_terms=TERMS,
         lead_fields=[
             _q('site_type', 'Site type', 'choice', ['Office', 'Factory', 'Hospital', 'University', 'Hotel', 'Residence', 'Other']),
             _q('area_sft', 'Area (sft)', 'number'), _q('floors', 'Floors', 'number'),
             _q('system', 'System', 'choice', ['Chiller', 'VRF', 'Split', 'Package Unit', 'Ventilation', 'Not sure']),
             _q('capacity_tr', 'Capacity (TR)', 'number'), _q('timeline', 'Needed by')],
         survey_checklist=['Area and floor heights measured', 'Heat sources noted', 'Power supply checked',
                           'Outdoor unit position agreed', 'Duct and pipe routes checked', 'Drainage checked',
                           'Access for equipment checked']),
    dict(code='display', name='Display', quote_prefix='DS', website='https://display.signtechlimited.com', creates_project=True,
         stages=DISPLAY, quote_terms=TERMS,
         lead_fields=[
             _q('model', 'Model'), _q('size_inch', 'Screen size (inch)', 'number'), _q('quantity', 'Quantity', 'number'),
             _q('placement', 'Placement', 'choice', ['Indoor', 'Outdoor', 'Window']),
             _q('use', 'Used for', 'choice', ['Menu board', 'Advertising', 'Meeting room', 'Classroom', 'Video wall', 'Other'])],
         survey_checklist=['Wall or stand checked', 'Power point available', 'Network available', 'Viewing distance measured']),
    dict(code='emart', name='Emart', quote_prefix='EM', website='https://signtechemart.com', stages=RETAIL, quote_terms=TERMS,
         lead_fields=[_q('product', 'Product'), _q('quantity', 'Quantity', 'number'), _q('delivery_city', 'Deliver to')]),
    dict(code='electronics', name='Electronics', quote_prefix='EL', stages=RETAIL, quote_terms=TERMS,
         lead_fields=[_q('product', 'Product'), _q('home_size', 'Home size'), _q('showroom', 'Showroom visit', 'choice', ['Yes', 'No'])]),
)
SOURCES = (('website', 'Website'), ('display-website', 'Display website'), ('emart', 'Emart'), ('whatsapp', 'WhatsApp'),
           ('phone', 'Phone call'), ('showroom', 'Showroom'), ('referral', 'Referral'), ('facebook', 'Facebook'),
           ('exhibition', 'Exhibition'), ('tender', 'Tender'), ('import', 'Import'))
LOST = ('Price too high', 'Chose a competitor', 'No response', 'Budget cancelled', 'Not a fit', 'Delivery time', 'Duplicate')


@transaction.atomic
def _uid(tenant, *parts):
    """The same id on every server, so a backup restored on a fresh server finds its own units and stages."""
    return uuid.uuid5(uuid.NAMESPACE_URL, '/'.join(('fieldtrack-crm', tenant.slug, *parts)))


def ensure_defaults(tenant):
    if not BusinessUnit.objects.filter(tenant=tenant).exists():
        for order, data in enumerate(UNITS):
            data = dict(data)
            stages = data.pop('stages')
            unit = BusinessUnit.objects.create(tenant=tenant, uid=_uid(tenant, 'unit', data['code']), sort_order=order, **data)
            PipelineStage.objects.bulk_create([
                PipelineStage(tenant=tenant, uid=_uid(tenant, 'stage', unit.code, name), unit=unit, name=name, sort_order=index, probability=probability, sla_days=days,
                              required_fields=needs, is_won=outcome == ['won'], is_lost=outcome == ['lost'])
                for index, (name, probability, days, needs, *outcome) in enumerate(stages)])
    if not LeadSource.objects.filter(tenant=tenant).exists():
        LeadSource.objects.bulk_create([LeadSource(tenant=tenant, uid=_uid(tenant, 'source', code), code=code, name=name) for code, name in SOURCES])
    if not LostReason.objects.filter(tenant=tenant).exists():
        LostReason.objects.bulk_create([LostReason(tenant=tenant, uid=_uid(tenant, 'lost', name), name=name) for name in LOST])
