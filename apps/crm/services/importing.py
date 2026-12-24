"""Import of leads, accounts, contacts and products from CSV or XLSX: read, match columns, check, save."""
import csv
import io
import json
import time
import uuid
import zipfile
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.validators import validate_email
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models.functions import Upper
from django.utils import timezone

from apps.audit.services import AuditService
from apps.employees.models import Employee
from apps.tenants.query import for_tenant

from ..models import Account, BusinessUnit, Contact, ContactPhone, Lead, LeadSource, Product, ProductCategory, ProductPrice
from ..phones import normalize_phone
from . import leads
from .notify import notify

MAX_BYTES, MAX_ROWS, MAX_COLUMNS = 5 * 1024 * 1024, 5000, 60
KEEP = timedelta(hours=24)
CHUNK, SECONDS = 50, 5  # rows saved together; time one request may take

FIELDS = {
    'leads': (('name', 'Name', True, ('contact name', 'customer', 'customer name', 'full name')), ('phone', 'Phone', False, ('mobile', 'phone number', 'contact number', 'cell')),
              ('email', 'Email', False, ('e-mail', 'email address')), ('company', 'Company', False, ('organisation', 'organization', 'company name')),
              ('unit', 'Business unit', False, ('unit', 'division')), ('source', 'Source', False, ('lead source', 'channel')),
              ('city', 'City', False, ('district', 'location')), ('address', 'Address', False, ()),
              ('requirement', 'Requirement', False, ('need', 'message', 'details', 'note', 'notes')), ('budget', 'Budget', False, ('amount', 'value'))),
    'accounts': (('name', 'Name', True, ('company', 'company name', 'account', 'account name', 'customer')), ('account_type', 'Type', False, ('type', 'category')),
                 ('phone', 'Phone', False, ('mobile', 'phone number')), ('email', 'Email', False, ('e-mail',)), ('city', 'City', False, ('district',)),
                 ('address', 'Address', False, ()), ('sector', 'Sector', False, ('industry',)), ('website', 'Website', False, ('web', 'url')),
                 ('tin', 'TIN', False, ()), ('bin', 'BIN', False, ()), ('notes', 'Notes', False, ('note', 'remarks'))),
    'contacts': (('name', 'Name', True, ('contact', 'contact name', 'full name')), ('phone', 'Phone', False, ('mobile', 'phone number')),
                 ('email', 'Email', False, ('e-mail',)), ('account', 'Company', False, ('account', 'account name', 'organisation', 'customer')),
                 ('designation', 'Designation', False, ('title', 'position', 'job title')), ('notes', 'Notes', False, ('note', 'remarks'))),
    'products': (('sku', 'Model / SKU', True, ('sku', 'model', 'model no', 'code')), ('name', 'Name', True, ('product', 'product name', 'title')),
                 ('unit', 'Business unit', False, ('division',)), ('category', 'Category', False, ('type',)), ('price', 'Price', False, ('unit price', 'rate', 'mrp')),
                 ('brand', 'Brand', False, ('make',)), ('description', 'Description', False, ('details',)), ('unit_label', 'Sold per', False, ('uom', 'unit of measure')),
                 ('tax_percent', 'VAT %', False, ('vat', 'tax')), ('warranty_months', 'Warranty (months)', False, ('warranty',))),
}
PERMISSION = {'leads': 'crm.add', 'accounts': 'crm.add', 'contacts': 'crm.add', 'products': 'crm_crm_products.add'}
LENGTHS = {'name': 150, 'company': 200, 'city': 80, 'address': 300, 'requirement': 5000, 'notes': 5000, 'designation': 100, 'sector': 80,
           'website': 200, 'tin': 40, 'bin': 40, 'sku': 60, 'brand': 80, 'description': 5000, 'unit_label': 20, 'category': 100}


# --- Reading -------------------------------------------------------------------------------------

def read(upload):
    """-> (header, rows) as text."""
    if upload.size > MAX_BYTES:
        raise ValidationError('The file is larger than 5 MB. Split it into parts.')
    raw, name = upload.read(), upload.name.lower()
    if name.endswith('.xlsx'):
        table = _read_xlsx(raw)
    elif name.endswith('.csv'):
        table = _read_csv(raw)
    else:
        raise ValidationError('Choose a CSV or XLSX file.')
    table = [row for row in table if any(row)]
    if len(table) < 2:
        raise ValidationError('The file has no rows below its heading.')
    if len(table) - 1 > MAX_ROWS:
        raise ValidationError(f'The file has {len(table) - 1:,} rows; {MAX_ROWS:,} fit in one import.')
    header = [text or f'Column {index + 1}' for index, text in enumerate(table[0])]
    return header, [(row + [''] * len(header))[:len(header)] for row in table[1:]]


def _text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).replace('\x00', '').strip()[:5000]
    # Our own exports put an apostrophe before text a spreadsheet could run as a formula.
    return text[1:] if text[:1] == "'" and text[1:2] in ('=', '+', '-', '@') else text


def _read_csv(raw):
    for encoding in ('utf-8-sig', 'utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else 'cp1252'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValidationError('The file could not be read. Save it as "CSV UTF-8".')
    try:
        dialect = csv.Sniffer().sniff(text[:4000], delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    try:
        return [[_text(cell) for cell in row[:MAX_COLUMNS]] for _, row in zip(range(MAX_ROWS + 2), csv.reader(io.StringIO(text), dialect))]
    except csv.Error:
        raise ValidationError('The file is not a readable CSV.')


def _read_xlsx(raw):
    from openpyxl import load_workbook
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:  # a small file can unpack to gigabytes
            if sum(item.file_size for item in archive.infolist()) > 100 * 1024 * 1024:
                raise ValidationError('The file unpacks to more than 100 MB.')
        sheet = load_workbook(io.BytesIO(raw), read_only=True, data_only=True).worksheets[0]
        return [[_text(cell) for cell in row] for row in sheet.iter_rows(max_row=MAX_ROWS + 2, max_col=MAX_COLUMNS, values_only=True)]
    except ValidationError:
        raise
    except Exception:  # openpyxl raises many kinds of errors for damaged files
        raise ValidationError('The file is not a readable XLSX.')


# --- Between the steps the rows wait in private storage --------------------------------------------

def _path(tenant, token):
    return f'crm/{tenant.pk}/imports/{uuid.UUID(str(token)).hex}.json'


def store(tenant, data):
    folder = f'crm/{tenant.pk}/imports'
    if default_storage.exists(folder):
        for name in default_storage.listdir(folder)[1]:
            if default_storage.get_modified_time(f'{folder}/{name}') < timezone.now() - KEEP:
                default_storage.delete(f'{folder}/{name}')
    token = uuid.uuid4()
    default_storage.save(_path(tenant, token), ContentFile(json.dumps(data).encode()))
    return str(token)


def load(tenant, token):
    path = _path(tenant, token)
    if not default_storage.exists(path):
        raise ValidationError('This import is not available any more. Upload the file again.')
    with default_storage.open(path) as handle:
        return json.loads(handle.read())


def forget(tenant, token):
    default_storage.delete(_path(tenant, token))
    default_storage.delete(_path(tenant, token) + '.run')


def progress(tenant, token):
    """How far a started import is, or None."""
    path = _path(tenant, token) + '.run'
    if not default_storage.exists(path):
        return None
    with default_storage.open(path) as handle:
        return json.loads(handle.read())


def _keep_progress(tenant, token, state):
    path = _path(tenant, token) + '.run'
    default_storage.delete(path)
    default_storage.save(path, ContentFile(json.dumps(state).encode()))


def start(tenant, token, **rules):
    if progress(tenant, token) is None:
        _keep_progress(tenant, token, {**rules, 'next': 0, 'created': 0, 'updated': 0, 'skipped': 0, 'errors': [], 'assigned': {}})


def advance(tenant, token, rows, importer, seconds=None):
    """Save rows for a few seconds and remember how far it came. Returns the state; it is done when ``next`` reaches the last row.

    A few rows and the note of them are saved together under a lock, so a second click or a repeated request takes the next rows and
    never the same ones.
    """
    limit = time.monotonic() + (SECONDS if seconds is None else seconds)
    while True:
        with transaction.atomic():
            get_user_model().objects.select_for_update(no_key=True).get(pk=importer.user.pk)
            state = progress(tenant, token)
            if state is None or state['next'] >= len(rows):
                return state
            first = state['next']
            result = importer.save_rows(rows[first:first + CHUNK], state['mapping'], first + 2)  # row 1 is the heading
            for name in ('created', 'updated', 'skipped'):
                state[name] += result[name]
            state['errors'] += [[number, reason] for number, reason, _ in result['errors']]
            for owner, count in importer.assigned.items():
                state['assigned'][str(owner)] = state['assigned'].get(str(owner), 0) + count
            importer.assigned.clear()
            state['next'] = min(first + CHUNK, len(rows))
            if state['next'] == len(rows):
                importer.finish(state)
            _keep_progress(tenant, token, state)
        if state['next'] >= len(rows) or time.monotonic() >= limit:
            return state


def guess_mapping(kind, header):
    """Field -> column index for headings we recognise."""
    names = {text.strip().lower().replace('_', ' '): index for index, text in reversed(list(enumerate(header)))}
    mapping = {}
    for key, label, _, others in FIELDS[kind]:
        found = next((names[name] for name in (key.replace('_', ' '), label.lower(), *others) if name in names), None)
        if found is not None and found not in mapping.values():
            mapping[key] = found
    return mapping


# --- Checking and saving -------------------------------------------------------------------------

def _money(text, label):
    try:
        value = Decimal(text.replace(',', '').replace('\u09f3', '').replace('BDT', '').strip())
    except InvalidOperation:
        raise ValidationError(f'{label} "{text[:30]}" is not a number.')
    if not value.is_finite() or value < 0 or value >= Decimal('1e12'):
        raise ValidationError(f'{label} "{text[:30]}" is not usable.')
    return value.quantize(Decimal('0.01'))


class Importer:
    def __init__(self, kind, tenant, user, employee, *, unit=None, source=None, policy='skip'):
        self.kind, self.tenant, self.user, self.employee, self.policy = kind, tenant, user, employee, policy
        self.unit, self.source = unit, source
        self.units = {text.lower(): unit for unit in BusinessUnit.objects.filter(tenant=tenant) for text in (unit.code, unit.name)}
        self.sources = {text.lower(): source for source in LeadSource.objects.filter(tenant=tenant) for text in (source.code, source.name)}
        self.assigned = {}

    def clean(self, row, mapping):
        data = {key: row[index] for key, index in mapping.items() if index < len(row)}
        for key, label, required, _ in FIELDS[self.kind]:
            if required and not data.get(key):
                raise ValidationError(f'{label} is missing.')
            if key in LENGTHS and len(data.get(key, '')) > LENGTHS[key]:
                raise ValidationError(f'{label} is longer than {LENGTHS[key]} characters.')
        if data.get('phone'):
            number = normalize_phone(data['phone'])
            if not number:
                raise ValidationError(f'Phone "{data["phone"][:30]}" is not a phone number.')
            data['phone'] = number
        if data.get('email'):
            data['email'] = data['email'].lower()
            try:
                validate_email(data['email'])
            except ValidationError:
                raise ValidationError(f'Email "{data["email"][:60]}" is not an address.')
        if self.kind in ('leads', 'contacts') and not data.get('phone') and not data.get('email'):
            raise ValidationError('A phone number or an email address is needed.')
        if self.kind in ('leads', 'products'):
            text = data.pop('unit', '')
            data['unit'] = self.units.get(text.lower()) if text else self.unit
            if data['unit'] is None:
                raise ValidationError(f'Business unit "{text[:40]}" does not exist.' if text else 'Choose a business unit.')
        if self.kind == 'leads':
            text = data.pop('source', '')
            data['source'] = self.sources.get(text.lower()) if text else self.source
            if text and data['source'] is None:
                raise ValidationError(f'Source "{text[:40]}" does not exist.')
            data['budget'] = _money(data['budget'], 'Budget') if data.get('budget') else None
        if self.kind == 'accounts':
            text = data.pop('account_type', '').lower()
            types = {name.lower(): key for key, label in Account.TYPES for name in (key, label)}
            if text and text not in types:
                raise ValidationError(f'Type "{text[:40]}" does not exist.')
            data['account_type'] = types.get(text, 'corporate')
            if data.get('website') and not data['website'].startswith(('http://', 'https://')):
                data['website'] = f"https://{data['website']}"
        if self.kind == 'products':
            data['price'] = _money(data['price'], 'Price') if data.get('price') else None
            data['tax_percent'] = _money(data['tax_percent'].replace('%', ''), 'VAT') if data.get('tax_percent') else Decimal('0')
            if data['tax_percent'] > 100:
                raise ValidationError('VAT is above 100%.')
            text = data.get('warranty_months') or '0'
            if not text.isdigit() or int(text) > 600:
                raise ValidationError(f'Warranty "{text[:20]}" is not a number of months.')
            data['warranty_months'] = int(text)
        return data

    def existing(self, data):
        """Record this row repeats, or None."""
        live = {'is_trashed': False}
        if self.kind == 'leads':
            return leads.find_repeat(self.tenant, data['unit'], data.get('phone', ''), data.get('email', ''))
        if self.kind == 'accounts':
            return for_tenant(Account, self.tenant).filter(name__iexact=data['name'], **live).first()
        if self.kind == 'contacts':
            rows = for_tenant(Contact, self.tenant).filter(**live)
            return (rows.filter(phones__number=data['phone']).first() if data.get('phone') else None) or \
                (rows.filter(email__iexact=data['email']).first() if data.get('email') else None)
        return for_tenant(Product, self.tenant).filter(sku__iexact=data['sku']).first()

    def save(self, data, existing):
        if existing is not None and getattr(existing, 'is_trashed', False):
            raise ValidationError('This one is in the trash. Restore it first.')
        return getattr(self, f'_save_{self.kind}')(data, existing)

    def _save_leads(self, data, existing):
        unit = data.pop('unit')
        if existing is None:
            lead, _ = leads.capture(self.tenant, unit, actor=self.user, merge_repeats=False, assign_now=False, **data)
            from .assignment import auto_assign
            owner = auto_assign(lead, quiet=True)
            if owner:
                self.assigned[owner.pk] = self.assigned.get(owner.pk, 0) + 1
            return
        fill(existing, {**data, 'budget': data.get('budget')})

    def _save_accounts(self, data, existing):
        if existing:
            fill(existing, data)
        else:
            Account.objects.create(tenant=self.tenant, created_by=self.user, owner=self.employee, **data)

    def _save_contacts(self, data, existing):
        phone, company = data.pop('phone', ''), data.pop('account', '')
        account = None
        if company:
            account = for_tenant(Account, self.tenant).filter(name__iexact=company[:200], is_trashed=False).first() or \
                Account.objects.create(tenant=self.tenant, name=company[:200], owner=self.employee, created_by=self.user)
        contact = existing
        if contact:
            fill(contact, {**data, 'account': account})
        else:
            contact = Contact.objects.create(tenant=self.tenant, account=account, created_by=self.user, **data)
        if phone:
            ContactPhone.objects.get_or_create(contact=contact, number=phone, defaults={
                'tenant': self.tenant, 'is_primary': not contact.phones.exists()})

    def _save_products(self, data, existing):
        price, category = data.pop('price'), data.pop('category', '')
        if category:
            data['category'] = ProductCategory.objects.get_or_create(tenant=self.tenant, unit=data['unit'], name=category)[0]
        data = {key: value for key, value in data.items() if value not in ('', None)}
        if existing:  # a price list is the newer truth, so it replaces what it names
            for name, value in data.items():
                setattr(existing, name, value)
            existing.save()
            product = existing
        else:
            product = Product.objects.create(tenant=self.tenant, created_by=self.user, **data)
        if price is not None and price != product.price_on():
            ProductPrice.objects.update_or_create(product=product, valid_from=timezone.localdate(),
                                                  defaults={'tenant': self.tenant, 'price': price})

    def check(self, rows, mapping):
        """What an import would do, without saving. Looks up many rows at once: thousands of single questions take half a minute."""
        result, seen = {'created': 0, 'updated': 0, 'skipped': 0, 'errors': []}, set()
        for start_at in range(0, len(rows), 500):
            good = []
            for number, row in enumerate(rows[start_at:start_at + 500], start_at + 2):
                try:
                    good.append((number, row, self._keys(self.clean(row, mapping))))
                except ValidationError as error:
                    result['errors'].append([number, ' '.join(error.messages), row])
            known = self._known(set().union(*(keys for *_, keys in good)))
            for number, row, keys in good:
                found = [known[key] for key in keys if key in known]
                again = bool(found) or bool(keys & seen)
                seen |= keys
                if again and self.policy == 'skip':
                    result['skipped'] += 1
                elif any(found):
                    result['errors'].append([number, 'This one is in the trash. Restore it first.', row])
                else:
                    result['updated' if again else 'created'] += 1
        result['errors'].sort(key=lambda error: error[0])
        return result

    def _known(self, keys):
        """{key: is it in the trash} for the keys that exist already."""
        texts = {key[1] if isinstance(key, tuple) else key for key in keys}
        upper = {text.upper() for text in texts}
        if self.kind == 'leads':
            rows = [*leads.repeats(self.tenant).filter(phone__in=texts).values_list('unit', 'phone'),
                    *leads.repeats(self.tenant).annotate(same=Upper('email')).filter(same__in=upper).values_list('unit', 'email')]
            return {(unit, text.lower()): False for unit, text in rows}
        if self.kind == 'accounts':
            rows = for_tenant(Account, self.tenant).annotate(same=Upper('name')).filter(same__in=upper, is_trashed=False)
            return {name.lower(): False for name in rows.values_list('name', flat=True)}
        if self.kind == 'contacts':
            rows = for_tenant(Contact, self.tenant).filter(is_trashed=False)
            return {('', text.lower()): False for text in [
                *rows.filter(phones__number__in=texts).values_list('phones__number', flat=True),
                *rows.annotate(same=Upper('email')).filter(same__in=upper).values_list('email', flat=True)]}
        rows = for_tenant(Product, self.tenant).annotate(same=Upper('sku')).filter(same__in=upper)
        return {sku.lower(): trashed for sku, trashed in rows.values_list('sku', 'is_trashed')}

    def save_rows(self, rows, mapping, first=2):
        """Save the good rows. Bad rows never stop the others."""
        result = {'created': 0, 'updated': 0, 'skipped': 0, 'errors': []}
        for number, row in enumerate(rows, first):
            try:
                with transaction.atomic():
                    data = self.clean(row, mapping)
                    existing = self.existing(data)
                    if existing and self.policy == 'skip':
                        result['skipped'] += 1
                        continue
                    self.save(data, existing)
                    result['updated' if existing else 'created'] += 1
            except ValidationError as error:
                result['errors'].append([number, ' '.join(error.messages), row])
        return result

    def finish(self, state):
        for owner in Employee.objects.filter(pk__in=state['assigned']):
            notify('crm_leads', [owner], f"{state['assigned'][str(owner.pk)]} imported lead(s) for you", 'Open your leads to see them.',
                   '/crm/leads/', skip_user=self.user)
        AuditService.log_event(action='imported', actor=self.user, module='crm', object_type=self.kind.capitalize(),
                               object_label=f"{state['created']} new, {state['updated']} updated")

    def _keys(self, data):
        if self.kind == 'products':
            return {data['sku'].lower()}
        if self.kind == 'accounts':
            return {data['name'].lower()}
        unit = data['unit'].pk if self.kind == 'leads' else ''
        return {(unit, value) for value in (data.get('phone'), data.get('email')) if value}


def fill(record, data):
    """Only empty fields are filled; what somebody typed in stays."""
    changed = False
    for name, value in data.items():
        if value and not getattr(record, name):
            setattr(record, name, value)
            changed = True
    if changed:
        record.save()
