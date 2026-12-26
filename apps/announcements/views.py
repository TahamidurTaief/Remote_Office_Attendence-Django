import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.nav_badges import invalidate
from apps.audit.services import AuditService
from apps.notifications import outbox
from apps.tenants.context import get_request_tenant
from fieldtrack.hx import hx
from fieldtrack.media_access import sanitize_download_filename, stream_private_file

from . import access, services
from .forms import AnnouncementForm
from .models import Announcement, Receipt

PAGE, PEOPLE_PAGE = 12, 25
READ_STATES = (('unread', 'Unread'), ('read', 'Read'))
WHO = (('all', 'Everybody'), ('unread', 'Not read'), ('read', 'Read'), ('no_email', 'No email address'))


def _find(request, pk):
    """(announcement, receipt of this person, whether they look after it). 404 for everybody else: not even its existence is told."""
    tenant = get_request_tenant(request)
    item = get_object_or_404(Announcement.objects.select_related('author__employee_master', 'author__employee_profile', 'tenant'), pk=pk, tenant=tenant)
    looks_after = access.looked_after(request.user, tenant).filter(pk=pk).exists()
    receipt = item.receipts.filter(user=request.user).first() if item.status == Announcement.PUBLISHED and not item.is_expired else None
    if receipt is None and not looks_after:
        raise Http404
    return item, receipt, looks_after


def _picked(request, name, choices):
    value = request.GET.get(name, '')
    return value if value in {str(key) for key, _ in choices} else ''


@login_required
@require_GET
def board(request):
    user, tenant = request.user, get_request_tenant(request)
    if not access.can(user, access.VIEW).allowed:
        raise PermissionDenied
    writes = bool(access.can(user, access.ADD).allowed or access.can(user, access.EDIT).allowed)
    tab = 'mine' if request.GET.get('tab') == 'mine' and (writes or user.announcements.exists()) else 'inbox'
    filters = [('kind', 'Kind', Announcement.KINDS), ('type', 'Type of notice', Announcement.TYPES), ('priority', 'Priority', Announcement.PRIORITIES),
               ('state', 'Status', Announcement.STATUSES) if tab == 'mine' else ('state', 'Read or unread', READ_STATES)]
    used = {name: _picked(request, name, choices) for name, _, choices in filters}
    used['q'] = request.GET.get('q', '').strip()[:100]

    if tab == 'mine':
        items = access.looked_after(user, tenant).order_by('-updated_at', '-pk').annotate(
            people_count=Count('receipts'), read_count=Count('receipts', filter=Q(receipts__read_at__isnull=False)))
        if used['state']:
            items = items.filter(status=used['state'])
    else:
        mine = Receipt.objects.filter(announcement=OuterRef('pk'), user=user, read_at__isnull=True)
        items = Announcement.objects.for_reader(user).filter(tenant=tenant).annotate(is_new=Exists(mine)).order_by('-is_new', '-priority', '-published_at', '-pk')
        if used['state']:
            items = items.filter(is_new=used['state'] == 'unread')
    if used['kind']:
        items = items.filter(kind=used['kind'])
    if used['type']:
        items = items.filter(kind=Announcement.NOTICE, type=used['type'])
    if used['priority']:
        items = items.filter(priority=used['priority'])
    if used['q']:
        items = items.filter(Q(title__icontains=used['q']) | Q(body__icontains=used['q']))
    page = Paginator(items.select_related('author__employee_master', 'author__employee_profile').defer('problem', 'site'), PAGE).get_page(request.GET.get('page'))
    return render(request, 'announcements/board.html', {
        'page_obj': page, 'tab': tab, 'used': used, 'filtered': any(used.values()), 'has_tabs': writes or tab == 'mine' or user.announcements.exists(),
        'filters': [{'name': name, 'label': label, 'choices': [(str(key), text) for key, text in choices], 'value': used[name]} for name, label, choices in filters],
        'may_add': access.can(user, access.ADD).allowed, 'unread_total': services.unread(user, tenant).count()})


@login_required
def detail(request, pk):
    item, receipt, looks_after = _find(request, pk)
    context = {'item': item, 'receipt': receipt, 'looks_after': looks_after,
               'may_edit': access.may_edit(request.user, item), 'may_delete': access.may_delete(request.user, item)}
    if looks_after:
        everybody = access.readers(request.user, item)
        counts = everybody.aggregate(all=Count('pk'), read=Count('pk', filter=Q(read_at__isnull=False)), no_email=Count('pk', filter=Q(email=Receipt.NO_ADDRESS)))
        counts['unread'] = counts['all'] - counts['read']
        who = _picked(request, 'who', WHO) or 'all'
        shown = everybody.filter(**{'all': {}, 'read': {'read_at__isnull': False}, 'unread': {'read_at__isnull': True}, 'no_email': {'email': Receipt.NO_ADDRESS}}[who])
        shown = shown.select_related('user__employee_master__branch', 'user__employee_profile__branch').order_by(F('read_at').desc(nulls_first=True), 'pk')
        context.update(
            counts=counts, who=who, percent=round(100 * counts['read'] / counts['all']) if counts['all'] else 0,
            who_tabs=[(key, label, counts[key]) for key, label in WHO if key != 'no_email' or counts['no_email']],
            page_obj=Paginator(shown, PEOPLE_PAGE).get_page(request.GET.get('page')),
            may_remind=counts['unread'] and access.may_remind(request.user, item), worker_is_off=item.is_waiting and not outbox.state()['alive'])
    return render(request, 'announcements/detail.html', context)


@login_required
def write(request, pk=None):
    user, tenant = request.user, get_request_tenant(request)
    if pk is None:
        if not access.can(user, access.ADD).allowed:
            raise PermissionDenied
        item = Announcement(tenant=tenant, author=user)
    else:
        item, _, _ = _find(request, pk)
        if not access.may_edit(user, item):
            raise PermissionDenied
    # A plan is not published behind the back of its author, whose rights decide who gets it.
    may_publish = not item.is_public and access.can(user, access.ADD).allowed and item.author_id == user.pk
    form = AnnouncementForm(request.POST or None, request.FILES or None, instance=item, user=user, tenant=tenant)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            if pk is not None and not item.is_public:
                # The worker may have published it while this form was open: then the audience is fixed and the form is out of date.
                now = Announcement.objects.select_for_update().get(pk=pk)
                if now.is_public:
                    messages.error(request, 'It was published in the meantime, so your changes were not saved.')
                    return redirect(item)
            publish = may_publish and request.POST.get('action') == 'publish'
            if may_publish and not publish:
                item.status = Announcement.DRAFT
            form.save()
            if publish:
                services.submit(item, request.build_absolute_uri('/'))
            elif item.is_public:
                services.after_change(item)
            AuditService.log_event(actor=user, action='created' if pk is None else 'updated', instance=item, after={'title': item.title, 'status': item.status}, request=request)
            if form.dropped_file:
                old = form.dropped_file
                transaction.on_commit(lambda: old.storage.delete(old.name))
        if publish:
            messages.success(request, 'It is on its way.' if item.is_waiting else 'It is scheduled.')
        else:
            messages.success(request, 'Saved.' if item.is_public or not may_publish else 'Saved as a draft. Nobody has been told yet.')
        return redirect(item)
    return render(request, 'announcements/form.html', {'form': form, 'item': item, 'is_new': pk is None, 'may_publish': may_publish})


@login_required
@require_POST
def delete(request, pk):
    item, _, _ = _find(request, pk)
    if not access.may_delete(request.user, item):
        raise PermissionDenied
    services.remove(item, request.user)
    messages.success(request, 'It was deleted.')
    return redirect('announcements:board')


@login_required
@require_POST
def remind(request, pk):
    item, _, _ = _find(request, pk)
    if not access.may_remind(request.user, item):
        raise PermissionDenied
    try:
        count = services.remind(item, request.user)
        messages.success(request, f'{count} {"person was" if count == 1 else "people were"} reminded.')
    except ValidationError as problem:
        messages.warning(request, problem.messages[0])
    return redirect(item)


@login_required
@require_GET
def attachment(request, pk):
    item, _, _ = _find(request, pk)
    if not item.attachment or not item.attachment.storage.exists(item.attachment.name):
        raise Http404
    return stream_private_file(item.attachment.open('rb'), filename=sanitize_download_filename(item.attachment_name, item.attachment.name), as_attachment=True)


def _next_unread(request, step=1):
    waiting = services.unread(request.user, get_request_tenant(request)).select_related('author__employee_master', 'author__employee_profile')
    left = waiting.count()
    return {'item': waiting.first() if left else None, 'left': left}


@login_required
@require_GET
def unread(request):
    """The dialog of the dashboards. Empty when there is nothing new."""
    response = render(request, 'announcements/_unread.html', _next_unread(request))
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
@require_POST
def read(request, pk):
    """"Got it". The dialog gets the next one, the detail page goes on where it was."""
    item, receipt, _ = _find(request, pk)
    if receipt is None:
        raise Http404
    services.mark_read(item, request.user)
    if request.headers.get('HX-Request') != 'true':
        return redirect(item)
    invalidate(request.user.pk)
    from apps.accounts.templatetags.ui_tags import sidebar_state
    context = _next_unread(request)
    shell = 'staff' if request.META.get('HTTP_X_FT_SHELL') == 'staff' or request.POST.get('shell') == 'staff' else 'admin'
    response = render(request, 'announcements/_current.html', context)
    if not context['item']:
        # Closed at the very end: static/js/app_shell.js opens the dialog in #modal-container after every answer that is put there.
        response['HX-Reswap'] = 'none'
        response['HX-Trigger-After-Settle'] = json.dumps({'ft:close-modal': {'id': 'unread-announcements'}})
    return hx(response,
              trigger={'ft:badges': sidebar_state(request, shell)[1], 'ft:counts': {'announcements': context['left']},
                       'ft:bell': {'unread': request.user.notifications.filter(is_read=False).count()}})
