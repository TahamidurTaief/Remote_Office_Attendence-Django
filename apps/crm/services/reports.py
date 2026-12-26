"""Sales reports. Each returns one table; the page and every export show exactly that table."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.core.cache import cache
from django.db.models import Avg, Case, Count, DurationField, ExpressionWrapper, F, Max, Min, Q, Sum, When
from django.db.models.functions import TruncMonth
from django.utils import timezone

from apps.accounts.viewer import viewer_key

from ..models import AMCContract, Lead, Opportunity, Quotation
from ..scoping import visible

CACHE_SECONDS = 120
ZERO = Decimal('0')


@dataclass
class Report:
    key: str
    title: str
    help: str
    header: list
    rows: list
    kinds: list  # text, number, money, percent, hours, days
    total: list = None
    bar: int = None  # column drawn as a bar next to the first column
    notes: list = field(default_factory=list)

    @property
    def all_rows(self):
        return [*self.rows, self.total] if self.total else self.rows


@dataclass(frozen=True)
class Scope:
    user: object
    tenant: object
    first: object
    last: object
    unit: object = None
    owner: object = None

    def rows(self, model):
        rows = visible(model, self.user, self.tenant)
        if self.unit:
            rows = rows.filter(unit=self.unit)
        return rows.filter(owner=self.owner) if self.owner else rows

    def period(self, rows, name):
        start = timezone.make_aware(datetime.combine(self.first, time.min))
        end = timezone.make_aware(datetime.combine(self.last + timedelta(days=1), time.min))
        return rows.filter(**{f'{name}__gte': start, f'{name}__lt': end})


def percent(part, whole):
    return round(Decimal(part) * 100 / Decimal(whole), 1) if whole else ZERO


def hours(delta):
    return round(Decimal(delta.total_seconds()) / 3600, 1) if delta is not None else None


def days(delta):
    return round(Decimal(delta.total_seconds()) / 86400, 1) if delta is not None else None


def person(row, prefix='owner__'):
    return f"{row[prefix + 'first_name'] or ''} {row[prefix + 'last_name'] or ''}".strip() or 'Nobody'


def funnel(scope):
    leads = scope.period(scope.rows(Lead), 'created_at')
    counts = leads.aggregate(
        all=Count('pk'), answered=Count('pk', filter=Q(responded_at__isnull=False)),
        qualified=Count('pk', filter=Q(status__in=('qualified', 'converted'))),
        converted=Count('pk', filter=Q(status='converted')),
        quoted=Count('pk', filter=Q(opportunity__quotations__sent_at__isnull=False, opportunity__is_trashed=False,
                                    opportunity__quotations__is_trashed=False), distinct=True),
        won=Count('pk', filter=Q(opportunity__stage__is_won=True, opportunity__is_trashed=False)))
    steps = (('Leads received', 'all'), ('Contacted', 'answered'), ('Qualified', 'qualified'), ('Became a deal', 'converted'),
             ('Quotation sent', 'quoted'), ('Won', 'won'))
    return Report('funnel', 'Sales funnel', 'What became of the leads received in this period.', ['Step', 'Leads', 'Share of all leads'],
                  [[label, counts[key], percent(counts[key], counts['all'])] for label, key in steps], ['text', 'number', 'percent'], bar=1)


def win_loss(scope):
    closed = scope.period(scope.rows(Opportunity), 'closed_at')
    rows = [['Won', '', row['count'], row['amount'] or ZERO] for row in
            closed.filter(stage__is_won=True).order_by().values('stage__is_won').annotate(count=Count('pk'), amount=Sum('amount'))]
    rows += [['Lost', row['lost_reason__name'] or 'No reason given', row['count'], row['amount'] or ZERO] for row in
             closed.filter(stage__is_lost=True).order_by().values('lost_reason__name').annotate(count=Count('pk'), amount=Sum('amount')).order_by('-count')]
    all_count = sum(row[2] for row in rows)
    return Report('win-loss', 'Won and lost', 'Deals closed in this period and why they were lost.',
                  ['Result', 'Reason', 'Deals', 'Amount', 'Share'], [[*row, percent(row[2], all_count)] for row in rows],
                  ['text', 'text', 'number', 'money', 'percent'], bar=2,
                  total=['Total', '', all_count, sum((row[3] for row in rows), ZERO), Decimal('100') if all_count else ZERO] if rows else None)


def sources(scope):
    leads = scope.period(scope.rows(Lead), 'created_at').order_by().values('source__name').annotate(
        count=Count('pk'), converted=Count('pk', filter=Q(status='converted')),
        won=Count('pk', filter=Q(opportunity__stage__is_won=True, opportunity__is_trashed=False)),
        amount=Sum('opportunity__amount', filter=Q(opportunity__stage__is_won=True, opportunity__is_trashed=False))).order_by('-count')
    rows = [[row['source__name'] or 'Unknown', row['count'], row['converted'], row['won'], percent(row['won'], row['count']),
             row['amount'] or ZERO] for row in leads]
    count, won = sum(row[1] for row in rows), sum(row[3] for row in rows)
    return Report('sources', 'Lead sources', 'Which channel brings leads that turn into money.',
                  ['Source', 'Leads', 'Became a deal', 'Won', 'Win rate', 'Won amount'], rows,
                  ['text', 'number', 'number', 'number', 'percent', 'money'], bar=1,
                  total=['Total', count, sum(row[2] for row in rows), won, percent(won, count), sum((row[5] for row in rows), ZERO)] if rows else None)


def leaderboard(scope):
    people = defaultdict(lambda: {'name': '', 'leads': 0, 'won': 0, 'lost': 0, 'amount': ZERO, 'open': ZERO})
    names = ('owner_id', 'owner__first_name', 'owner__last_name')
    for row in scope.period(scope.rows(Lead), 'created_at').order_by().values(*names).annotate(count=Count('pk')):
        people[row['owner_id']].update(name=person(row), leads=row['count'])
    closed = scope.period(scope.rows(Opportunity), 'closed_at').order_by().values(*names).annotate(
        won=Count('pk', filter=Q(stage__is_won=True)), lost=Count('pk', filter=Q(stage__is_lost=True)),
        amount=Sum('amount', filter=Q(stage__is_won=True)))
    for row in closed:
        people[row['owner_id']].update(name=person(row), won=row['won'], lost=row['lost'], amount=row['amount'] or ZERO)
    for row in scope.rows(Opportunity).filter(closed_at=None).order_by().values(*names).annotate(amount=Sum('amount')):
        people[row['owner_id']].update(name=person(row), open=row['amount'] or ZERO)
    rows = [[item['name'], item['leads'], item['won'], item['lost'], percent(item['won'], item['won'] + item['lost']), item['amount'], item['open']]
            for item in sorted(people.values(), key=lambda item: (-item['amount'], -item['won'], item['name']))]
    return Report('leaderboard', 'Sales people', 'Leads and closed deals of this period; open pipeline as of now.',
                  ['Person', 'Leads', 'Won', 'Lost', 'Win rate', 'Won amount', 'Open pipeline'], rows,
                  ['text', 'number', 'number', 'number', 'percent', 'money', 'money'], bar=5)


def forecast(scope):
    deals = scope.rows(Opportunity).filter(closed_at=None)
    weighted = Sum(F('amount') * F('probability') / 100)
    by_month = deals.filter(expected_close__isnull=False).annotate(month=TruncMonth('expected_close')).order_by().values('month') \
        .annotate(count=Count('pk'), weighted=weighted, amount=Sum('amount')).order_by('month')
    this_month = timezone.localdate().replace(day=1)
    rows = [[f"{row['month']:%B %Y}" + (' (late)' if row['month'] < this_month else ''), row['count'], row['amount'] or ZERO,
             Decimal(row['weighted'] or 0).quantize(Decimal('0.01'))] for row in by_month]
    undated = deals.filter(expected_close=None).aggregate(count=Count('pk'), weighted=weighted, amount=Sum('amount'))
    if undated['count']:
        rows.append(['No date yet', undated['count'], undated['amount'] or ZERO, Decimal(undated['weighted'] or 0).quantize(Decimal('0.01'))])
    return Report('forecast', 'Forecast', 'Open deals by expected closing month. Weighted: amount times the chance of the stage.',
                  ['Month', 'Deals', 'Amount', 'Weighted'], rows, ['text', 'number', 'money', 'money'], bar=3,
                  total=['Total', *(sum((row[index] for row in rows), 0) for index in (1, 2, 3))] if rows else None)


def aging(scope):
    now = timezone.now()
    marks = ((7, '0 to 7 days'), (14, '8 to 14 days'), (30, '15 to 30 days'), (60, '31 to 60 days'), (None, 'More than 60 days'))
    cases = []
    for index, (limit, _) in enumerate(marks):
        test = {} if limit is None else {'stage_changed_at__gt': now - timedelta(days=limit + 1)}
        cases.append(When(**test, then=index) if test else When(pk__isnull=False, then=index))
    deals = scope.rows(Opportunity).filter(closed_at=None).annotate(bucket=Case(*cases)).order_by().values('stage__unit__name', 'stage__name', 'stage__sort_order', 'stage__unit__sort_order', 'bucket') \
        .annotate(count=Count('pk'), amount=Sum('amount'))
    table = {}
    for row in deals:
        key = (row['stage__unit__sort_order'], row['stage__sort_order'], row['stage__unit__name'], row['stage__name'])
        entry = table.setdefault(key, [[0] * len(marks), ZERO])
        entry[0][row['bucket']] = row['count']
        entry[1] += row['amount'] or ZERO
    rows = [[f'{key[2]}: {key[3]}', *entry[0], entry[1]] for key, entry in sorted(table.items())]
    return Report('aging', 'Deals standing still', 'How long open deals have been in their current stage.',
                  ['Stage', *[label for _, label in marks], 'Amount'], rows, ['text', *['number'] * len(marks), 'money'])


def turnaround(scope):
    quotes = scope.period(scope.rows(Quotation).filter(sent_at__isnull=False), 'created_at')
    took = ExpressionWrapper(F('sent_at') - F('created_at'), output_field=DurationField())
    names = ('owner_id', 'owner__first_name', 'owner__last_name')
    rows = [[person(row), row['count'], hours(row['average']), hours(row['fastest']), hours(row['slowest']),
             percent(row['accepted'], row['count'])] for row in quotes.annotate(took=took).order_by().values(*names).annotate(
        count=Count('pk'), average=Avg('took'), fastest=Min('took'), slowest=Max('took'),
        accepted=Count('pk', filter=Q(status='accepted'))).order_by('average')]
    return Report('turnaround', 'Quotation speed', 'Time from creating a quotation to sending it.',
                  ['Person', 'Sent', 'Average', 'Fastest', 'Slowest', 'Accepted'], rows, ['text', 'number', 'hours', 'hours', 'hours', 'percent'], bar=2)


def renewals(scope):
    contracts = scope.rows(AMCContract).filter(end_date__gte=scope.first, end_date__lte=scope.last).exclude(status='cancelled')
    rows = []
    for row in contracts.annotate(month=TruncMonth('end_date')).order_by().values('month').annotate(
            count=Count('pk'), renewed=Count('pk', filter=Q(status='renewed')),
            kept=Sum('value', filter=Q(status='renewed')), value=Sum('value')).order_by('month'):
        rows.append([f"{row['month']:%B %Y}", row['count'], row['renewed'], percent(row['renewed'], row['count']), row['value'] or ZERO, row['kept'] or ZERO])
    count, renewed = sum(row[1] for row in rows), sum(row[2] for row in rows)
    return Report('renewals', 'AMC renewals', 'Contracts that end in this period and how many were renewed.',
                  ['Ends in', 'Contracts', 'Renewed', 'Renewal rate', 'Value', 'Renewed value'], rows,
                  ['text', 'number', 'number', 'percent', 'money', 'money'], bar=1,
                  total=['Total', count, renewed, percent(renewed, count), sum((row[4] for row in rows), ZERO), sum((row[5] for row in rows), ZERO)] if rows else None)


def first_response(scope):
    leads = scope.period(scope.rows(Lead), 'created_at')
    took = ExpressionWrapper(F('responded_at') - F('created_at'), output_field=DurationField())
    in_time = Q(responded_at__isnull=False, responded_at__lte=F('response_due_at'))
    names = ('owner_id', 'owner__first_name', 'owner__last_name')
    rows = [[person(row), row['count'], row['answered'], hours(row['average']), row['in_time'], percent(row['in_time'], row['count'])]
            for row in leads.annotate(took=took).order_by().values(*names).annotate(
                count=Count('pk'), answered=Count('pk', filter=Q(responded_at__isnull=False)), average=Avg('took'),
                in_time=Count('pk', filter=in_time)).order_by('owner__first_name')]
    return Report('first-response', 'First response', 'How quickly new leads get a call or message. The average counts all hours, "in time" only working hours.',
                  ['Person', 'Leads', 'Answered', 'Average', 'In time', 'In time %'], rows, ['text', 'number', 'number', 'hours', 'number', 'percent'], bar=5)


REPORTS = {'funnel': funnel, 'win-loss': win_loss, 'sources': sources, 'leaderboard': leaderboard, 'forecast': forecast, 'aging': aging,
           'turnaround': turnaround, 'renewals': renewals, 'first-response': first_response}
TITLES = {'funnel': 'Sales funnel', 'win-loss': 'Won and lost', 'sources': 'Lead sources', 'leaderboard': 'Sales people',
          'forecast': 'Forecast', 'aging': 'Deals standing still', 'turnaround': 'Quotation speed', 'renewals': 'AMC renewals',
          'first-response': 'First response'}
NEEDS = {'turnaround': 'crm_crm_quotations.view', 'renewals': 'crm_crm_service.view'}


def build(key, scope):
    """Cached per person: two people with different access never share a result."""
    parts = (scope.tenant.pk, viewer_key(scope.user), key, scope.first, scope.last, getattr(scope.unit, 'pk', ''), getattr(scope.owner, 'pk', ''))
    cache_key = 'crm-report:v2:' + ':'.join(map(str, parts))
    report = cache.get(cache_key)
    if report is None:
        report = REPORTS[key](scope)
        cache.set(cache_key, report, CACHE_SECONDS)
    return report
