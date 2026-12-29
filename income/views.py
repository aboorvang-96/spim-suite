from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse, HttpResponse
from django.db.models import Q, Avg, Count
import json
from .models import Income
from .forms import IncomeForm
import csv
from accounts.views import is_admin_user, get_admin_id
from branches.models import LocationSite
from finance.models import Source, Transaction as FinanceTransaction
from finance.services.salary_ledger import exclude_salary_incomes, exclude_salary_rows


# Fixed 8-slot accent palette — same colours / ordering as
# finance.views.SITE_ACCENT_PALETTE so the same site renders with the same
# border accent in both the Expense Manager and Income module cards.
SITE_ACCENT_PALETTE = [
    '#2563eb', '#10b981', '#f59e0b', '#ef4444',
    '#8b5cf6', '#06b6d4', '#ec4899', '#84cc16',
]


def _site_color_index(name):
    """Stable 0..7 slot from a site name for the card border accent."""
    n = (name or '').strip().lower()
    if not n:
        return 0
    total = 0
    for ch in n:
        total += ord(ch)
    return total % len(SITE_ACCENT_PALETTE)


def _location_sites_json(user):
    # Shared site list (finance.services.site_cards) incl. "(No Site)" —
    # identical to the Expense page's list.
    from finance.services.site_cards import site_choice_names
    return json.dumps(site_choice_names(get_admin_id(user)))


def _shared_sources_json(user):
    admin_id = get_admin_id(user)
    names = list(Source.objects.filter(admin_id=admin_id, type='income').values_list('name', flat=True))
    return json.dumps(names)


def _shared_accounts_json(user):
    admin_id = get_admin_id(user)
    names = list(Source.objects.filter(admin_id=admin_id, type='account').values_list('name', flat=True))
    return json.dumps(names)


def _balance_by_combo(user, is_admin):
    """Return balance per (Income Source, Account) across income and expense records.
    Keys are normalised to lower-case so matching is case-insensitive; the display
    values ('source', 'account') keep the original casing from the income record."""
    admin_id = get_admin_id(user)
    if is_admin:
        income_qs  = Income.objects.filter(admin_id=admin_id)
        expense_qs = FinanceTransaction.objects.filter(admin_id=admin_id, type='expense')
    else:
        income_qs  = Income.objects.filter(user=user)
        expense_qs = FinanceTransaction.objects.filter(user=user, type='expense')
    # Salary rows (expense + income) are moved to Attendance > Salary;
    # Income Manager totals must not include either.
    income_qs  = exclude_salary_incomes(income_qs)
    expense_qs = exclude_salary_rows(expense_qs)

    combo_map = {}
    for i in income_qs:
        source  = (i.payment_by or '').strip()
        account = (i.payment_mode or '').strip()
        if source and account:
            k = f"{source.lower()}|||{account.lower()}"
            if k not in combo_map:
                combo_map[k] = {'source': source, 'account': account, 'income': 0, 'expense': 0}
            combo_map[k]['income'] += float(i.amount)

    for e in expense_qs:
        source  = (e.income_source or '').strip()
        account = (e.payment_mode or '').strip()
        if source and account:
            k = f"{source.lower()}|||{account.lower()}"
            if k not in combo_map:
                combo_map[k] = {'source': source, 'account': account, 'income': 0, 'expense': 0}
            combo_map[k]['expense'] += float(e.amount)

    result = []
    for v in combo_map.values():
        v['balance'] = v['income'] - v['expense']
        result.append(v)
    return sorted(result, key=lambda x: (-abs(x['balance']), x['source']))


@login_required
def shared_sources_api(request):
    """GET/POST income sources for the centralized shared registry."""
    admin_id = get_admin_id(request.user)

    if request.method == 'GET':
        names = list(Source.objects.filter(admin_id=admin_id, type='income').values_list('name', flat=True))
        return JsonResponse({'sources': names})

    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            name = (data.get('name') or '').strip()
            if not name:
                return JsonResponse({'error': 'Name is required'}, status=400)
            if not Source.objects.filter(admin_id=admin_id, name__iexact=name, type='income').exists():
                Source.objects.create(admin_id=admin_id, name=name, type='income', created_by=request.user)
            names = list(Source.objects.filter(admin_id=admin_id, type='income').values_list('name', flat=True))
            return JsonResponse({'success': True, 'sources': names})
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@login_required
def shared_accounts_api(request):
    """GET/POST shared accounts for the centralized shared registry."""
    admin_id = get_admin_id(request.user)

    if request.method == 'GET':
        names = list(Source.objects.filter(admin_id=admin_id, type='account').values_list('name', flat=True))
        return JsonResponse({'accounts': names})

    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            name = (data.get('name') or '').strip()
            if not name:
                return JsonResponse({'error': 'Name is required'}, status=400)
            if not Source.objects.filter(admin_id=admin_id, name__iexact=name, type='account').exists():
                Source.objects.create(admin_id=admin_id, name=name, type='account', created_by=request.user)
            names = list(Source.objects.filter(admin_id=admin_id, type='account').values_list('name', flat=True))
            return JsonResponse({'success': True, 'accounts': names})
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=500)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@login_required
def income_list(request):
    admin_id = get_admin_id(request.user)
    if is_admin_user(request.user):
        incomes = Income.objects.filter(admin_id=admin_id).select_related('category', 'user')
    else:
        incomes = Income.objects.filter(user=request.user).select_related('category')
    # Regular income view NEVER shows salary-income rows. Those are
    # segregated into the Salary Income side panel further down.
    try:
        incomes = incomes.filter(is_salary=False)
    except Exception:
        # Migration 0006 not yet applied — defer to the defensive fetch
        # branch below, which will still filter after load.
        pass
        
    # Filters — parity with Expense Manager. Multi-value site/category/
    # account/income_source read via getlist so ?site=A&site=B applies
    # OR-within-field. from_date / to_date range takes precedence over
    # month (mutually exclusive) and over date_from/date_to (legacy names
    # kept for back-compat).
    from finance.views import _clean_multi, _parse_iso_date, _cycle_label
    from accounts.date_utils import today_ist as _today_ist_fn
    from accounts.cycle_utils import get_cycle_ending_in_month
    import datetime as _dt
    cat_ids        = _clean_multi(request, 'category')
    accounts       = _clean_multi(request, 'account')
    income_sources = _clean_multi(request, 'income_source')
    sites          = _clean_multi(request, 'site')

    month      = (request.GET.get('month') or '').strip()
    search     = (request.GET.get('search') or '').strip()
    amount_min = (request.GET.get('amount_min') or '').strip()
    amount_max = (request.GET.get('amount_max') or '').strip()
    from_date  = _parse_iso_date(request.GET.get('from_date') or request.GET.get('date_from'))
    to_date    = _parse_iso_date(request.GET.get('to_date')   or request.GET.get('date_to'))

    # Month Year shortcut: fills From/To with the calendar month when the
    # user has not typed them. From = 1st, To = last day of the month.
    if not (from_date or to_date) and month:
        _first = _parse_iso_date(f'{month}-01')
        if _first:
            from_date = _first
            if _first.month == 12:
                to_date = _dt.date(_first.year + 1, 1, 1) - _dt.timedelta(days=1)
            else:
                to_date = _dt.date(_first.year, _first.month + 1, 1) - _dt.timedelta(days=1)

    if from_date or to_date:
        month = ''

    # Clamp future dates to today (IST). Typed values bypass the picker.
    _today_cap = _today_ist_fn()
    if from_date and from_date > _today_cap:
        from_date = _today_cap
    if to_date and to_date > _today_cap:
        to_date = _today_cap

    date_range_error = ''
    if from_date and to_date and to_date < from_date:
        date_range_error = 'To date is before From date — date range ignored.'
        from_date = None
        to_date = None

    # Default range = current month (1st → today IST) when nothing is set.
    if not (from_date or to_date):
        from_date = _today_cap.replace(day=1)
        to_date = _today_cap

    if cat_ids:
        incomes = incomes.filter(category_id__in=cat_ids)

    if from_date or to_date:
        if from_date: incomes = incomes.filter(date__gte=from_date)
        if to_date:   incomes = incomes.filter(date__lte=to_date)
    elif month:
        incomes = incomes.filter(date__startswith=month)

    if search:     incomes = incomes.filter(
        Q(title__icontains=search) | Q(source__icontains=search) | Q(description__icontains=search)
    )
    if amount_min: incomes = incomes.filter(amount__gte=amount_min)
    if amount_max: incomes = incomes.filter(amount__lte=amount_max)

    if accounts:
        aq = Q()
        for a in accounts:
            aq |= Q(payment_mode__iexact=a)
        incomes = incomes.filter(aq)

    if income_sources:
        sq = Q()
        for s in income_sources:
            sq |= Q(payment_by__iexact=s)
        incomes = incomes.filter(sq)

    if sites:
        from finance.services.site_resolver import get_resolver
        _site_resolver = get_resolver(get_admin_id(request.user))
        sq = Q()
        for s in sites:
            if s == 'UNASSIGNED':
                sq |= Q(location_site__isnull=True) | Q(location_site='')
            else:
                # The site's own rows plus rows recorded against its machines.
                for alias in _site_resolver.aliases(s):
                    sq |= Q(location_site__iexact=alias)
        incomes = incomes.filter(sq)

    from categories.models import IncomeCategory
    categories = IncomeCategory.objects.filter(created_by__admin_id=get_admin_id(request.user))

    # Defensive fetch: if migration 0005 (from_account / to_account /
    # remarks) hasn't been applied on this DB yet, the default `list(incomes)`
    # would 500 because the SELECT includes columns that don't exist.
    # Falling back to a deferred fetch + stubbed values in __dict__ prevents
    # the template from triggering lazy loads that would also fail.
    _NEW_INCOME_FIELDS = ('from_account', 'to_account', 'remarks')
    try:
        incomes_list = list(incomes)
    except Exception:
        incomes_list = list(incomes.defer(*_NEW_INCOME_FIELDS))
        for _i in incomes_list:
            for _f in _NEW_INCOME_FIELDS:
                _i.__dict__[_f] = ''
    total = sum(i.amount for i in incomes_list)
    count = len(incomes_list)
    average = total / count if count else 0

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        data = [{
            'id': i.id,
            'title': i.title,
            'amount': str(i.amount),
            'category': i.category.name if i.category else 'Uncategorized',
            'user': i.user.username if is_admin_user(request.user) else None,
            'date': str(i.date),
            'source': i.source,
            'payment_mode': i.get_payment_mode_display(),
        } for i in incomes_list]
        return JsonResponse({'incomes': data, 'total': str(total)})

    is_admin = is_admin_user(request.user)
    balance_combos = _balance_by_combo(request.user, is_admin)
    # Keyed by lower-case (source, account) so lookup is case-insensitive.
    combo_map = {(c['source'].lower(), c['account'].lower()): c for c in balance_combos}

    for i in incomes_list:
        src = (i.payment_by or '').strip().lower()
        acc = (i.payment_mode or '').strip().lower()
        i.combo_data = combo_map.get((src, acc)) if (src and acc) else None

    # Group the filtered incomes by Account for the legacy view (kept so
    # existing template code paths keep working). The NEW site-based card
    # view (Income/Expense restructure) is `sites_grouped` — one card per
    # location_site, with cross-module credit/debit/balance figures.
    # Shared site-name seed so Income cards match Expense: sites from
    # Projects/Attendance appear even with zero income rows. Site cards on
    # Income don't have a today-restriction — Income is a manual entry flow
    # and admins expect to see the full site universe.
    # Seed identical to /expenses/: single-source helper get_expense_card_seed.
    # Same admin, same cycle bounds → identical card set (names + order).
    # Any divergence between the two pages is a bug in the shared helper.
    from finance.services.site_cards import (
        site_key as _site_key, worked_sites_for_range, build_range_site_ledger,
    )
    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist
    _cycle = get_salary_cycle(today_ist())
    # Worked-sites-only rule: only sites with real attendance (present /
    # half_day) in the From/To range render as cards.
    _worked = worked_sites_for_range(admin_id, from_date, to_date)
    _selected_sites = [s for s in sites if s != 'UNASSIGNED']
    if _selected_sites:
        _wanted = {s.lower() for s in _selected_sites}
        seed_site_names = [n for n in _worked if n.lower() in _wanted]
    else:
        seed_site_names = _worked

    accounts_grouped = _group_incomes_by_account(incomes_list)
    # Range-based ledger (Opening = all history before From, Credit/Debit = in range).
    ledger = build_range_site_ledger(admin_id, from_date, to_date)
    _worked_keys = {_site_key(n) for n in seed_site_names if n}
    if sites:
        _picked = {('' if s == 'UNASSIGNED' else _site_key(s)) for s in sites}
        _restrict = _worked_keys & _picked if _worked_keys else _picked
    else:
        _restrict = _worked_keys
    # ?edit_income=<pk> (the Expense Manager's "Edit in Income" link): make
    # sure that row's site card is on the page even if it has no money now.
    _edit_pk = (request.GET.get('edit_income') or '').strip()
    from finance.services.site_resolver import get_resolver as _get_resolver
    _resolver = _get_resolver(admin_id)
    _extra_keys = {
        _resolver.key(i.location_site) for i in incomes_list if str(i.pk) == _edit_pk
    }
    sites_grouped = _group_incomes_by_site(
        incomes_list, request.user, seed_names=seed_site_names,
        cycle_start=from_date, cycle_end=to_date,
        restrict_keys=_restrict, ledger=ledger, extra_keys=_extra_keys,
    )

    # Salary Income side panel — mirrors the expense-side salary panel.
    # Rows are Income.objects with is_salary=True in the current salary
    # cycle. Each row shows the expense-side salary total for that site
    # in the same cycle (read-only Total Amount column).
    salary_panel_rows, salary_cycle = _build_salary_income_panel(
        request.user, admin_id, seed_site_names, ledger['salary_by_site'],
    )

    # No carry-forward on this page: cards show Credit / Debit / Balance
    # for the selected range only. Opening is zeroed and Balance recomputed
    # per card so every figure lives inside the range.
    from decimal import Decimal as _Dec
    for _g in sites_grouped:
        _g['opening'] = _Dec('0')
        _g['balance'] = (_g.get('credit') or _Dec('0')) - (_g.get('debit') or _Dec('0'))

    # Range-scoped KPI tiles (Total Credits / Total Debits / Net Balance) are
    # the sum of the site cards on this page, so a site filter narrows both.
    _cycle_credits = sum((c['credit'] for c in sites_grouped), _Dec('0'))
    _cycle_debits  = sum((c['debit']  for c in sites_grouped), _Dec('0'))
    _cycle_opening = _Dec('0')
    _cycle_net = _cycle_credits - _cycle_debits
    _cycle_range_label = _cycle_label(from_date, to_date)

    # Date-picker bounds for inline Add Row and inline Edit.
    # min = range start; max = min(range end, today IST); default = today
    # if today falls inside the selected range, otherwise the range start.
    _today_date = today_ist()
    _range_from = from_date
    _range_to = to_date if to_date <= _today_date else _today_date
    date_min_iso = _range_from.isoformat()
    date_max_iso = _range_to.isoformat()
    if _range_from <= _today_date <= _range_to:
        date_default_iso = _today_date.isoformat()
    else:
        date_default_iso = date_min_iso

    from django.utils import timezone as _tz
    return render(request, 'income/list.html', {
        'incomes':          incomes_list,
        'accounts_grouped': accounts_grouped,
        'sites_grouped':    sites_grouped,
        'categories':       categories,
        # Card cycle picker default — 26→25 cycle key ('YYYY-MM' of the
        # cycle END month), same as /expenses/.
        'current_month':    _cycle['month_key'],
        'total':            total,
        'count':            count,
        'average':          average,
        'total_balance':    sum(c['balance'] for c in balance_combos),
        'filters': {
            # Multi-value.
            'categories':     cat_ids,
            'accounts':       accounts,
            'income_sources': income_sources,
            'sites':          sites,
            # Scalars.
            'search':      search,
            'amount_min':  amount_min,
            'amount_max':  amount_max,
            'month':       month,
            'from_date':   from_date.isoformat() if from_date else '',
            'to_date':     to_date.isoformat() if to_date else '',
            'date_range_error': date_range_error,
            # Legacy scalar aliases — templates in the wild may still read
            # filters.category / filters.account / filters.income_source /
            # filters.date_from / filters.date_to. First selected value if any.
            'category':      cat_ids[0] if cat_ids else '',
            'account':       accounts[0] if accounts else '',
            'income_source': income_sources[0] if income_sources else '',
            'date_from':     from_date.isoformat() if from_date else '',
            'date_to':       to_date.isoformat() if to_date else '',
            'range_label':   _cycle_label(from_date, to_date),
        },
        'is_admin':            is_admin,
        'location_sites_json': _location_sites_json(request.user),
        'income_sources_json': _shared_sources_json(request.user),
        'accounts_json':       _shared_accounts_json(request.user),
        'balance_data':        balance_combos,
        'salary_panel_rows':   salary_panel_rows,
        'salary_sites_json':   json.dumps(sorted(list(seed_site_names)) if seed_site_names else []),
        'salary_cycle_label':  salary_cycle['label'],
        'salary_cycle_start':  salary_cycle['start'],
        'salary_cycle_end':    salary_cycle['end'],
        'cycle_credits':       _cycle_credits,
        'cycle_debits':        _cycle_debits,
        'cycle_net':           _cycle_net,
        'cycle_opening':       _cycle_opening,
        'cycle_range_label':   _cycle_range_label,
        # Month-Year selector value — empty means "Custom".
        'selected_month':      _selected_month_for_range_income(from_date, to_date),
        'today_ist_month':     today_ist().strftime('%Y-%m'),
        'today_ist_iso':       today_ist().isoformat(),
        'date_min_iso':        date_min_iso,
        'date_max_iso':        date_max_iso,
        'date_default_iso':    date_default_iso,
        # Date Additional entries are saved under (last day of the selected
        # month, capped at today / range end) — the range's max date.
        'additional_date_iso': date_max_iso,
    })


def _selected_month_for_range_income(start, end):
    """See finance.views._selected_month_for_range. Income-side copy so
    this module stays import-independent of finance.views."""
    import datetime as _dt
    from accounts.date_utils import today_ist as _ti
    if not (start and end):
        return ''
    if start.year != end.year or start.month != end.month or start.day != 1:
        return ''
    if start.month == 12:
        last_day = _dt.date(start.year + 1, 1, 1) - _dt.timedelta(days=1)
    else:
        last_day = _dt.date(start.year, start.month + 1, 1) - _dt.timedelta(days=1)
    today = _ti()
    if end == last_day:
        return start.strftime('%Y-%m')
    if start.year == today.year and start.month == today.month and end == today:
        return start.strftime('%Y-%m')
    return ''


def _salary_cycle_expense_totals(admin_id, cycle, by_site=None):
    """{site_lower: {'display': str, 'total': Decimal}} — expense-side
    salary sums per site for the given cycle.

    Sourced from finance.services.salary_ledger.salary_by_cycle so the
    Salary Income side panel seeds off the SAME numbers the Expense
    Manager's Salary Expenses side panel renders (both derived from
    AttendanceRecord + KPI residual reconciliation). Previously this
    read Transaction[AUTO-SAL:%] rows, which excluded pre-CUTOVER
    attendance and unresolved-site rows — leaving the income panel
    ~460k short of the Salary Manager Total Payout for cycle
    26 Jul → 25 Aug 2026."""
    from decimal import Decimal as _D
    from accounts.cycle_utils import get_salary_cycle
    from finance.services.salary_ledger import salary_by_cycle
    from finance.services.site_resolver import UNMAPPED_LABEL

    out = {}
    # `by_site` is this cycle's salary when the caller's ledger already has it.
    if by_site is None:
        try:
            key = get_salary_cycle(cycle['end'])['month_key']
            by_site = salary_by_cycle(admin_id, key, include_history=False).get(key, {})
        except Exception:
            by_site = {}
    for raw_site, entries in by_site.items():
        raw = (raw_site or '').strip()
        if not raw or raw == UNMAPPED_LABEL:
            continue    # no real site to enter salary income against
        k = raw.lower()
        total = _D('0')
        for e in entries:
            total += (e['amount'] or _D('0'))
        b = out.get(k)
        if b is None:
            out[k] = {'display': raw, 'total': total}
        else:
            b['total'] += total
    # Fold display names to canonical Projects.Site casing when available.
    try:
        from projects.utils import sites_for_admin
        for name in sites_for_admin(admin_id):
            k = (name or '').strip().lower()
            if k in out:
                out[k]['display'] = (name or '').strip()
    except Exception:
        pass
    return out


def _build_salary_income_panel(user, admin_id, seed_site_names, salary_by_site=None):
    """Return (rows, cycle_dict) for the Salary Income side panel.

    Site set: the SAME shared seed the expense cards + expense salary panel
    use (via `finance.services.cycle_sites.sites_for_cycle` — passed in by
    the caller as `seed_site_names`). Guarantees Income cards + Income
    salary panel + Expense cards + Expense salary panel are all 1:1 for
    a given cycle, and picks up the 2026-10-26 canonical-only cutover
    transitively.

    Every seed site gets a row, whether or not an Income salary row has
    been entered yet. The salary column pulls from
    `_salary_cycle_expense_totals` for that site; sites without salary
    show ₹0.
    """
    from decimal import Decimal as _D
    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist
    from projects.utils import client_site_label
    cycle = get_salary_cycle(today_ist())

    exp_totals = _salary_cycle_expense_totals(admin_id, cycle, salary_by_site)

    # Existing Income salary rows for this cycle, keyed by site (lower).
    # Should be at most one per site under the upsert rule; legacy
    # duplicates: pick the most recent and ignore the rest.
    existing = {}
    try:
        if is_admin_user(user):
            qs = Income.objects.filter(
                admin_id=admin_id, is_salary=True,
                date__gte=cycle['start'], date__lte=cycle['end'],
            )
        else:
            qs = Income.objects.filter(
                user=user, is_salary=True,
                date__gte=cycle['start'], date__lte=cycle['end'],
            )
        for i in qs.order_by('-date', '-created_at'):
            k = (i.location_site or '').strip().lower()
            if k and k not in existing:
                existing[k] = i
    except Exception:
        existing = {}

    # Driver = shared seed (parity with cards). Fold in any orphan
    # salary-only sites the seed happens to miss (defence in depth).
    driver = []
    seen = set()
    for name in (seed_site_names or []):
        n = (name or '').strip()
        if not n:
            continue
        k = n.lower()
        if k in seen:
            continue
        seen.add(k)
        driver.append((k, n))
    for k, bucket in exp_totals.items():
        if k in seen:
            continue
        seen.add(k)
        driver.append((k, bucket['display']))

    rows_out = []
    for key, site_name in driver:
        bucket = exp_totals.get(key)
        salary = (bucket['total'] if bucket else _D('0')) or _D('0')
        inc = existing.get(key)
        credit = (inc.amount if inc else _D('0')) or _D('0')
        try:
            label = client_site_label(admin_id, site_name) or site_name
        except Exception:
            label = site_name
        rows_out.append({
            'id':           inc.pk if inc else None,
            'site':         site_name,   # bare name — used by JS/data-attrs
            'label':        label,       # "CLIENT / SITE" display
            'from_account': (inc.from_account or '') if inc else '',
            'credit':       credit,
            'salary':       salary,
            'balance':      credit - salary,
            'remarks':      (inc.remarks or '') if inc else '',
        })
    rows_out.sort(key=lambda r: (r['label'] or r['site'] or '').lower())
    return rows_out, cycle


@login_required
def income_export_csv(request):
    """Export income entries to CSV — mirrors reference file's exportIncomeExcel()"""
    if is_admin_user(request.user):
        incomes = Income.objects.filter(admin_id=get_admin_id(request.user)).select_related('category', 'user')
    else:
        incomes = Income.objects.filter(user=request.user).select_related('category')
    # Downloads never include salary income (moved to Attendance > Salary).
    incomes = exclude_salary_incomes(incomes)

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="income-export.csv"'
    writer = csv.writer(response)
    writer.writerow(['Date', 'Title', 'Source', 'Category', 'Amount', 'Payment Mode', 'Description'])
    for i in incomes:
        writer.writerow([
            i.date, i.title, i.source or '',
            i.category.name if i.category else 'Uncategorized',
            i.amount, i.get_payment_mode_display(),
            i.description or '',
        ])
    return response


def _is_ajax(request):
    return (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('Accept', '')
    )


def _normalize_site_or_office(admin_id, raw, user=None):
    """Write-path site normalisation for Income rows (see comment below)."""
    # Superseded: Income now uses the ONE shared site create path
    # (finance.services.site_cards.ensure_site), same as Expense. Blank /
    # "(No Site)" → '' (the shared No Site bucket, not OFFICE); a new name
    # is registered as a projects.Site + LocationSite so it appears in
    # Expense, Attendance, Salary and Projects immediately.
    from finance.services.site_cards import ensure_site
    return ensure_site(admin_id, raw, user)


@login_required
def income_autocomplete_api(request):
    """Autocomplete for the inline row's From / To Account inputs.

    GET /income/api/autocomplete/?field=from_account|to_account&q=<prefix>
    Returns {'suggestions': [{'value': str, 'count': int}, ...]} ordered
    by usage count desc. Admin-scoped, case-insensitive dedup. No new
    model — just DISTINCT + COUNT over Income.
    """
    field = (request.GET.get('field') or '').strip()
    if field not in ('from_account', 'to_account'):
        return JsonResponse({'error': 'field must be from_account or to_account'}, status=400)
    q = (request.GET.get('q') or '').strip()
    admin_id = get_admin_id(request.user)

    qs = Income.objects.filter(admin_id=admin_id).exclude(**{f'{field}__exact': ''})
    if q:
        qs = qs.filter(**{f'{field}__icontains': q})

    # DISTINCT + COUNT via values+annotate. Values case-fold client-side
    # so "Bank A" and "bank a" collapse — keep the first-seen casing.
    counts = {}
    order = []
    for row in qs.values(field).annotate(n=Count('id')).order_by('-n')[:100]:
        raw = (row[field] or '').strip()
        if not raw:
            continue
        k = raw.lower()
        if k in counts:
            counts[k]['count'] += row['n']
        else:
            counts[k] = {'value': raw, 'count': row['n']}
            order.append(k)
    result = [counts[k] for k in order][:20]
    return JsonResponse({'suggestions': result})


def _group_incomes_by_account(qs):
    """
    Group an already-filtered Income queryset by `payment_mode` (the
    column that holds the Account name). Mirrors the expense-side helper
    in finance.views — see that docstring for full semantics.
    """
    import datetime as _dt
    from decimal import Decimal as _D
    groups = {}
    for i in qs:
        acc = (getattr(i, 'payment_mode', None) or '').strip()
        key = acc.lower()
        g = groups.get(key)
        if g is None:
            g = {
                'account':      acc or '(No Account)',
                'account_key':  key,
                'total':        _D('0'),
                'count':        0,
                'latest_date':  i.date,
                'transactions': [],
            }
            groups[key] = g
        g['total'] += i.amount
        g['count'] += 1
        g['transactions'].append(i)
        if i.date and (g['latest_date'] is None or i.date > g['latest_date']):
            g['latest_date'] = i.date
            g['account'] = acc or '(No Account)'
    for g in groups.values():
        g['transactions'].sort(
            key=lambda x: (x.date or _dt.date.min),
            reverse=True,
        )
    return sorted(
        groups.values(),
        key=lambda g: (g['latest_date'] or _dt.date.min),
        reverse=True,
    )


def _group_incomes_by_site(incomes, user, seed_names=None,
                           cycle_start=None, cycle_end=None, restrict_keys=None,
                           ledger=None, extra_keys=()):
    """Income site cards — built by the SAME helper as the Expense cards
    (finance.services.site_cards.build_site_cards), so both pages show the
    same card set, the same "(No Site)" bucket and the same Credit / Debit
    figures for the same 26→25 cycle:

      credit = Income rows in the cycle
      debit  = non-salary (manual) expenses in the cycle; salary is excluded

    Σ card debits == the "Total Debits" KPI. This function only groups the
    page's Income rows by site_key() so each card can list its rows; blank
    and "(No Site)" rows go to the "(No Site)" card (no more OFFICE fold).
    """
    import datetime as _dt
    from accounts.views import get_admin_id
    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist
    from finance.services.site_cards import build_site_cards
    from finance.services.site_resolver import get_resolver

    admin_id = get_admin_id(user)
    resolver = get_resolver(admin_id)
    if cycle_start is None or cycle_end is None:
        _c = get_salary_cycle(today_ist())
        cycle_start, cycle_end = _c['start'], _c['end']

    row_groups = {}
    for i in incomes:
        # Real sites only: a machine's income rows list under its parent site.
        k = resolver.key(getattr(i, 'location_site', None))
        g = row_groups.setdefault(k, {
            'site': resolver.name(getattr(i, 'location_site', None)),
            'site_key': k, 'count': 0, 'transactions': [], 'latest_date': None,
        })
        g['count'] += 1
        g['transactions'].append(i)
        if i.date and (g['latest_date'] is None or i.date > g['latest_date']):
            g['latest_date'] = i.date
    for g in row_groups.values():
        # Oldest first (date asc, id asc) so the panel lists every entry
        # once, in a predictable chronological order.
        g['transactions'].sort(
            key=lambda x: (x.date or _dt.date.min, int(x.pk or 0))
        )

    cards = build_site_cards(
        admin_id, cycle_start, cycle_end,
        seed_names=seed_names,
        row_groups=list(row_groups.values()),
        restrict_keys=restrict_keys,
        ledger=ledger,
        extra_keys=extra_keys,
    )

    # ONE ROW PER DATE (asc) — shared grouping with the Expense card and
    # with the per-card PDF/Excel. Each date row holds the summed amount
    # and distinct From / To / Remarks; multi-entry dates expose their
    # individual items so Edit/Del stay safe per record.
    from finance.services.additional_rows import is_additional as _is_add
    from finance.services.card_groups import group_card_rows as _grp
    from decimal import Decimal as _D
    for _c in cards:
        # Dated rows exclude [ADDITIONAL] entries; the last "Additional" row
        # (always present) holds them.
        _inc_items = [{
            'id':           t.pk,
            'date':         t.date,
            'amount':       t.amount or _D('0'),
            'from_account': getattr(t, 'from_account', '') or '',
            'to_account':   getattr(t, 'to_account', '') or '',
            'additional':   _is_add(getattr(t, 'remarks', '')),
            'remarks':      getattr(t, 'remarks', '') or getattr(t, 'description', '') or '',
        } for t in _c.get('transactions', [])]
        _g = _grp(None, _inc_items, income_per_entry=True)
        _c['entry_rows']   = _g['rows']
        _c['additional']   = _g['additional']
        _c['entry_credit'] = _g['credit_total']
    return cards


def _legacy_group_incomes_by_site(incomes, user, seed_names=None):
    """
    UNUSED since the shared site-card helper landed (kept one release for
    rollback reference; safe to delete).

    Site-based card view (Income/Expense restructure).

    Groups incomes by `location_site` (case-insensitive). For each site
    returns a dict with credit (sum of Income amounts for that site),
    debit (sum of expense Transaction amounts for the SAME site), and
    balance = credit - debit. The expense lookup is scoped to the same
    admin_id (tenant) so cross-tenant data never bleeds in.

    Sort order: most recent activity first (latest income date).

    Also builds the per-site monthly breakdown (credit/debit/balance keyed
    by 'YYYY-MM') and a `month_options` list for the card-level month
    dropdown (Issue 5 — replace the static latest_date span).
    """
    import datetime as _dt
    from decimal import Decimal as _D
    from accounts.views import get_admin_id, is_admin_user
    admin_id = get_admin_id(user)

    # Build the site → debit map (overall + per-month) in a single sweep
    # over expense Transactions for this tenant. Empty/None location_site
    # rows are folded into the "(No Site)" bucket so admins can still see
    # them.
    #
    # Defensive: the cross-module expense query is wrapped in try/except so
    # a transient Transaction-side failure (e.g. mid-deploy when one
    # migration has run and the other hasn't) degrades to an empty debit
    # map instead of 500-ing the Income page. `.only(...)` skips the new
    # `expense_category` column entirely so the SELECT works even if the
    # column hasn't been added yet on the Transaction table.
    debit_map = {}
    debit_by_month = {}
    expense_qs = None
    try:
        if is_admin_user(user):
            expense_qs = FinanceTransaction.objects.filter(admin_id=admin_id, type='expense')
        else:
            expense_qs = FinanceTransaction.objects.filter(user=user, type='expense')
        expense_qs = expense_qs.only('amount', 'location_site', 'date')
        for e in expense_qs:
            site = (e.location_site or '').strip()
            key  = site.lower()
            debit_map[key] = debit_map.get(key, _D('0')) + (e.amount or _D('0'))
            if e.date:
                mkey = e.date.strftime('%Y-%m')
                dm = debit_by_month.setdefault(key, {})
                dm[mkey] = dm.get(mkey, _D('0')) + (e.amount or _D('0'))
    except Exception:
        debit_map = {}
        debit_by_month = {}
        expense_qs = None

    groups = {}
    credit_by_month = {}

    # Seed with the canonical site list from Projects/Attendance so sites
    # with zero incomes still render as editable zero-row cards. Projects.Site
    # casing wins for display.
    seeded_keys = set()
    if seed_names:
        for n in seed_names:
            key = (n or '').strip().lower()
            if not key or key in groups:
                continue
            seeded_keys.add(key)
            groups[key] = {
                'site':         n,
                'site_key':     key,
                'credit':       _D('0'),
                'debit':        debit_map.get(key, _D('0')),
                'balance':      _D('0'),
                'count':        0,
                'latest_date':  None,
                'transactions': [],
            }

    # OFFICE is the roll-up bucket for any Income/Expense row whose
    # location_site isn't in the canonical seed set (orphan sites created
    # via the free-form form, or by legacy imports). The rewrite_income_sites
    # backfill actually mutates these rows to location_site="OFFICE"; this
    # presentation-layer fold makes the page correct even before the
    # backfill runs.
    OFFICE_KEY = 'office'

    def _office_group():
        g = groups.get(OFFICE_KEY)
        if g is None:
            g = {
                'site':         'OFFICE',
                'site_key':     OFFICE_KEY,
                'credit':       _D('0'),
                'debit':        debit_map.get(OFFICE_KEY, _D('0')),
                'balance':      _D('0'),
                'count':        0,
                'latest_date':  None,
                'transactions': [],
            }
            groups[OFFICE_KEY] = g
            seeded_keys.add(OFFICE_KEY)
        return g

    for i in incomes:
        site = (getattr(i, 'location_site', None) or '').strip()
        key  = site.lower()
        g = groups.get(key)
        if g is None:
            # Orphan (or blank): fold into OFFICE instead of minting a
            # standalone card. Preserves totals; hides orphan site names.
            g = _office_group()
            key = OFFICE_KEY
        g['credit'] += (i.amount or _D('0'))
        g['count']  += 1
        g['transactions'].append(i)
        if i.date:
            mkey = i.date.strftime('%Y-%m')
            cm = credit_by_month.setdefault(key, {})
            cm[mkey] = cm.get(mkey, _D('0')) + (i.amount or _D('0'))
        if i.date and (g['latest_date'] is None or i.date > g['latest_date']):
            g['latest_date'] = i.date

    # Also surface sites that have expenses but zero income — admin still
    # needs to see those in the site card list. Orphan expense sites (not
    # in the seed set) roll up under OFFICE too so the Income card grid
    # matches the canonical set.
    for key, debit in debit_map.items():
        if key in groups:
            continue
        if key not in seeded_keys:
            og = _office_group()
            og['debit'] = og.get('debit', _D('0')) + debit
            dm = debit_by_month.get(key, {})
            if dm:
                merged = debit_by_month.setdefault(OFFICE_KEY, {})
                for mk, mv in dm.items():
                    merged[mk] = merged.get(mk, _D('0')) + mv
            continue
        # Re-derive a display name from the most recent expense row of this site
        site_disp = ''
        latest = None
        if expense_qs is not None:
            try:
                latest = expense_qs.filter(location_site__iexact=key).order_by('-date').first()
            except Exception:
                latest = None
        if latest:
            site_disp = (latest.location_site or '').strip() or '(No Site)'
        groups[key] = {
            'site':         site_disp or '(No Site)',
            'site_key':     key,
            'credit':       _D('0'),
            'debit':        debit,
            'balance':      _D('0'),
            'count':        0,
            'latest_date':  latest.date if latest else None,
            'transactions': [],
        }

    today = _dt.date.today()
    current_month = today.strftime('%Y-%m')
    month_names = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']

    # Client / Site display label per group — matches expense-card headers.
    # Uses the shared client_site_label helper; grouping still keys by bare
    # site_name (data-attrs/JS untouched).
    try:
        from projects.utils import client_site_label as _cs_label
    except Exception:
        _cs_label = None

    for g in groups.values():
        g['balance'] = g['credit'] - g['debit']
        g['transactions'].sort(
            key=lambda x: (x.date or _dt.date.min),
            reverse=True,
        )
        if _cs_label and g.get('site_key'):
            try:
                g['label'] = _cs_label(admin_id, g['site']) or g['site']
            except Exception:
                g['label'] = g['site']
        else:
            g['label'] = g['site']
        # Per-site monthly breakdown — fed to the card via data-monthly so
        # the card's month dropdown can repaint the Credit/Debit/Balance
        # tiles without a round-trip.
        ck = g['site_key']
        cm = credit_by_month.get(ck, {})
        dm = debit_by_month.get(ck, {})
        all_months = set(cm.keys()) | set(dm.keys())
        all_months.add(current_month)
        monthly = {}
        for m in all_months:
            c = cm.get(m, _D('0'))
            d = dm.get(m, _D('0'))
            monthly[m] = {
                'credit':  float(c),
                'debit':   float(d),
                'balance': float(c - d),
            }
        g['monthly_json'] = json.dumps(monthly)
        g['totals_json']  = json.dumps({
            'credit':  float(g['credit']),
            'debit':   float(g['debit']),
            'balance': float(g['balance']),
        })
        opts = []
        for m in sorted(all_months, reverse=True):
            try:
                y, mo = m.split('-')
                label = '{} {}'.format(month_names[int(mo) - 1], y)
            except Exception:
                label = m
            opts.append({'key': m, 'label': label})
        g['month_options'] = opts
        # Per-site accent for the card border (Issue 4 — color palette).
        g['color_index'] = _site_color_index(g['site'])

    return sorted(
        groups.values(),
        key=lambda g: (g['latest_date'] or _dt.date.min),
        reverse=True,
    )


def _ensure_location_site(admin_id, name, created_by):
    """
    Idempotently register a location_site under the given tenant. Called
    whenever an Income row is saved with a non-blank location_site so
    the SPIM Suite LocationSite registry stays in sync — mirrors the
    behavior originally inlined in income_add / income_edit, and is
    reused by the SPIM Lite HR mobile endpoints so both paths behave
    identically. No return value; failure is silent by design (matches
    the original inline behavior).
    """
    if not admin_id:
        return
    from finance.services.site_cards import ensure_site
    ensure_site(admin_id, name, created_by)


def _income_to_dict(i):
    return {
        'id': i.pk,
        'date': i.date.isoformat() if i.date else '',
        'date_display': i.date.strftime('%d %b, %Y') if i.date else '',
        'amount': str(i.amount),
        'amount_display': '{:,.2f}'.format(float(i.amount)),
        'income_type': i.income_type or '',
        'location': i.location_site or '',
        'payment_by': i.payment_by or '',
        'payment_mode': i.payment_mode or '',
        'description': i.description or '',
        # New site-detail fields (Income/Expense restructure).
        'from_account': getattr(i, 'from_account', '') or '',
        'to_account':   getattr(i, 'to_account',   '') or '',
        'remarks':      getattr(i, 'remarks',      '') or '',
        'is_salary':    bool(getattr(i, 'is_salary', False)),
        'edit_url': f'/income/{i.pk}/edit/',
        'delete_url': f'/income/{i.pk}/delete/',
    }


def _income_combo_data(income, user, is_admin):
    """Return the combo balance dict for this income's (source, account) pair.
    Comparison is case-insensitive to match the normalised _balance_by_combo keys."""
    src = (income.payment_by or '').strip().lower()
    acc = (income.payment_mode or '').strip().lower()
    if not (src and acc):
        return None
    for c in _balance_by_combo(user, is_admin):
        if c['source'].lower() == src and c['account'].lower() == acc:
            return c
    return None


@login_required
def income_add(request):
    # Modal-only flow: any GET hit on /income/add/ bounces to the list.
    if request.method != 'POST':
        return redirect('income:list')

    ajax = _is_ajax(request)
    admin_id = get_admin_id(request.user)

    # Salary Income upsert path — the panel POSTs is_salary=1 with a site
    # that MUST be in this cycle's expense-side salary set. If an existing
    # Income row for (admin_id, site, is_salary=True, date in cycle) is
    # found, we UPDATE it instead of creating a new row.
    if _parse_is_salary(request.POST):
        return _salary_income_upsert(request, admin_id, ajax)

    # Inline row saves carry the on-screen From/To range. A date outside
    # that window is rejected so an inline Add can't slip an entry into a
    # different month than the one the user is looking at.
    _range_err = _check_range(request)
    if _range_err:
        if ajax:
            return JsonResponse({'success': False, 'message': _range_err,
                                 'errors': {'date': [_range_err]}}, status=400)
        messages.error(request, _range_err)
        return redirect('income:list')

    form = IncomeForm(request.user, request.POST)

    if form.is_valid():
        income = form.save(commit=False)
        income.user     = request.user
        income.admin_id = admin_id
        income.is_salary = False
        if (request.POST.get('additional') or '') == '1':
            # The card's "Additional" row: marker in remarks, dated the last
            # day of the selected month (capped at today / range end).
            from finance.services.additional_rows import additional_date, with_marker
            from finance.views import _parse_iso_date as _pid
            income.remarks = with_marker(income.remarks, 500)
            _rt = _pid(request.POST.get('range_to'))
            if _rt:
                income.date = additional_date(_rt)
        from finance.services.site_cards import (
            normalize_site_input, resolve_real_site_name,
        )
        raw_site = income.location_site
        canonical = resolve_real_site_name(income.admin_id, raw_site)
        if not canonical:
            msg = ('Please pick a site from the Projects list.'
                   if normalize_site_input(raw_site)
                   else 'Please pick a site.')
            if ajax:
                return JsonResponse({
                    'success': False, 'message': msg,
                    'errors': {'location_site': [msg]},
                }, status=400)
            messages.error(request, msg)
            return redirect('income:list')
        income.location_site = canonical
        income.save()
        _ensure_location_site(
            get_admin_id(request.user),
            income.location_site,
            request.user,
        )
        if ajax:
            d = _income_to_dict(income)
            d['combo'] = _income_combo_data(income, request.user, is_admin_user(request.user))
            return JsonResponse({'success': True, 'income': d})
        messages.success(request, f'Income "{income.title}" added successfully.')
        return redirect('income:list')

    if ajax:
        errors = {f: [str(e) for e in errs] for f, errs in form.errors.items()}
        first_error = next(iter(errors.values()), ['Invalid data.'])[0]
        return JsonResponse({'success': False, 'errors': errors, 'message': first_error}, status=400)

    messages.error(request, 'Could not save income. Please try again.')
    return redirect('income:list')


def _parse_is_salary(post):
    v = (post.get('is_salary') or '').strip().lower()
    return v in ('1', 'true', 'on', 'yes')


def _check_range(request):
    """Reject an income row whose date falls outside the inline row's
    on-screen From/To range. Returns an error string, or '' when the date
    is in range (or no range was supplied — legacy callers)."""
    from finance.views import _parse_iso_date as _pid
    r_from = _pid(request.POST.get('range_from'))
    r_to   = _pid(request.POST.get('range_to'))
    if not (r_from or r_to):
        return ''
    d = _pid(request.POST.get('date'))
    if d is None:
        return ''
    if r_from and d < r_from:
        return 'Date is outside the selected month.'
    if r_to and d > r_to:
        return 'Date is outside the selected month.'
    return ''


def _salary_income_upsert(request, admin_id, ajax):
    """One-row-per-site upsert for Salary Income panel writes.

    Site MUST be in this cycle's expense-side salary set (server-side
    re-validation of the seed set). Date defaults to cycle start.
    If a matching (admin_id, site, is_salary=True, date in cycle) row
    exists it is UPDATED; otherwise a new row is created.
    """
    from decimal import Decimal, InvalidOperation
    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist, validate_not_future
    from django.core.exceptions import ValidationError

    cycle = get_salary_cycle(today_ist())
    exp_totals = _salary_cycle_expense_totals(admin_id, cycle)

    raw_site = (request.POST.get('location_site') or '').strip()
    site_key = raw_site.lower()
    bucket = exp_totals.get(site_key)
    if bucket is None:
        msg = 'Site is not in this cycle’s salary expense set.'
        if ajax:
            return JsonResponse({'success': False, 'message': msg,
                                 'errors': {'location_site': [msg]}}, status=400)
        messages.error(request, msg)
        return redirect('income:list')
    site_display = bucket['display']

    amount_raw = (request.POST.get('amount') or '').strip()
    try:
        amount = Decimal(amount_raw)
    except (InvalidOperation, ValueError):
        amount = None
    if amount is None or amount <= 0:
        msg = 'Credit Amount must be greater than zero.'
        if ajax:
            return JsonResponse({'success': False, 'message': msg,
                                 'errors': {'amount': [msg]}}, status=400)
        messages.error(request, msg)
        return redirect('income:list')

    from_account = (request.POST.get('from_account') or '').strip()[:200]
    remarks      = (request.POST.get('remarks') or '').strip()[:500]

    # Date: use POST value if provided and in-cycle, else cycle start.
    date_raw = (request.POST.get('date') or '').strip()
    row_date = cycle['start']
    if date_raw:
        try:
            import datetime as _dt
            parsed = _dt.datetime.strptime(date_raw, '%Y-%m-%d').date()
            if cycle['start'] <= parsed <= cycle['end']:
                row_date = parsed
        except ValueError:
            pass
    try:
        validate_not_future(row_date, 'Income date')
    except ValidationError as e:
        msg = str(e.message if hasattr(e, 'message') else e)
        if ajax:
            return JsonResponse({'success': False, 'message': msg,
                                 'errors': {'date': [msg]}}, status=400)
        messages.error(request, msg)
        return redirect('income:list')

    existing = (Income.objects
                .filter(admin_id=admin_id, is_salary=True,
                        location_site__iexact=site_display,
                        date__gte=cycle['start'], date__lte=cycle['end'])
                .order_by('-date', '-created_at')
                .first())
    if existing is None:
        income = Income(
            user=request.user,
            admin_id=admin_id,
            amount=amount,
            date=row_date,
            location_site=site_display,
            from_account=from_account,
            remarks=remarks,
            income_type='SALARY',
            is_salary=True,
        )
    else:
        income = existing
        income.amount        = amount
        income.date          = row_date
        income.location_site = site_display
        income.from_account  = from_account
        income.remarks       = remarks
        income.is_salary     = True
    income.save()
    _ensure_location_site(admin_id, income.location_site, request.user)

    if ajax:
        d = _income_to_dict(income)
        d['salary'] = str(bucket['total'])
        d['balance'] = str((amount or Decimal('0')) - (bucket['total'] or Decimal('0')))
        return JsonResponse({'success': True, 'income': d})
    messages.success(request, f'Salary income saved for {site_display}.')
    return redirect('income:list')


@login_required
def income_edit(request, pk):
    if is_admin_user(request.user):
        income = get_object_or_404(Income, pk=pk, admin_id=get_admin_id(request.user))
    else:
        income = get_object_or_404(Income, pk=pk, user=request.user)

    # Modal-only flow: GET bounces to the list.
    if request.method != 'POST':
        return redirect('income:list')

    ajax = _is_ajax(request)

    # Salary Income upsert path — reuse the create-side helper so both
    # entry points share validation and one-per-site enforcement. The pk
    # in the URL is honoured only when it matches the resolved upsert
    # target; the helper's own query decides which row to update.
    if _parse_is_salary(request.POST):
        return _salary_income_upsert(request, get_admin_id(request.user), ajax)

    _range_err = _check_range(request)
    if _range_err:
        if ajax:
            return JsonResponse({'success': False, 'message': _range_err,
                                 'errors': {'date': [_range_err]}}, status=400)
        messages.error(request, _range_err)
        return redirect('income:list')

    from finance.services.additional_rows import is_additional, with_marker
    _was_additional = is_additional(income.remarks)   # form validation mutates the instance
    form = IncomeForm(request.user, request.POST, instance=income)

    if form.is_valid():
        income = form.save(commit=False)
        income.admin_id = get_admin_id(request.user)
        # An Additional entry stays one: its marker is hidden in the UI, so
        # re-attach it on every edit.
        if _was_additional or (request.POST.get('additional') or '') == '1':
            income.remarks = with_marker(income.remarks, 500)
            if (request.POST.get('additional') or '') == '1':
                from finance.services.additional_rows import additional_date
                from finance.views import _parse_iso_date as _pid
                _rt = _pid(request.POST.get('range_to'))
                if _rt and not _was_additional:
                    income.date = additional_date(_rt)
        # Preserve is_salary across edits: only overwrite if POST explicitly
        # supplied the flag. Prevents an inline edit from the standard site
        # panel from silently flipping a salary row into a regular row.
        if 'is_salary' in request.POST:
            income.is_salary = _parse_is_salary(request.POST)
        from finance.services.site_cards import (
            normalize_site_input, resolve_real_site_name,
        )
        raw_site = income.location_site
        canonical = resolve_real_site_name(income.admin_id, raw_site)
        if not canonical:
            msg = ('Please pick a site from the Projects list.'
                   if normalize_site_input(raw_site)
                   else 'Please pick a site.')
            if ajax:
                return JsonResponse({
                    'success': False, 'message': msg,
                    'errors': {'location_site': [msg]},
                }, status=400)
            messages.error(request, msg)
            return redirect('income:list')
        income.location_site = canonical
        income.save()
        _ensure_location_site(
            get_admin_id(request.user),
            income.location_site,
            request.user,
        )
        if ajax:
            d = _income_to_dict(income)
            d['combo'] = _income_combo_data(income, request.user, is_admin_user(request.user))
            return JsonResponse({'success': True, 'income': d})
        messages.success(request, f'Income "{income.title}" updated.')
        return redirect('income:list')

    if ajax:
        errors = {f: [str(e) for e in errs] for f, errs in form.errors.items()}
        first_error = next(iter(errors.values()), ['Invalid data.'])[0]
        return JsonResponse({'success': False, 'errors': errors, 'message': first_error}, status=400)

    messages.error(request, 'Could not update income. Please try again.')
    return redirect('income:list')


@login_required
def income_delete(request, pk):
    if is_admin_user(request.user):
        income = get_object_or_404(Income, pk=pk, admin_id=get_admin_id(request.user))
    else:
        income = get_object_or_404(Income, pk=pk, user=request.user)

    if request.method == 'POST':
        title = income.title
        income.delete()
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': True})
        messages.success(request, f'Income "{title}" deleted.')
        return redirect('income:list')
    return render(request, 'income/confirm_delete.html', {'income': income})


@login_required
def update_income_entry(request, pk):
    """Per-entry update for the Income card entries popup. Updates only
    amount, from_account, to_account and remarks on one Income row."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': 'POST required'}, status=405)
    if is_admin_user(request.user):
        income = get_object_or_404(Income, pk=pk, admin_id=get_admin_id(request.user))
    else:
        income = get_object_or_404(Income, pk=pk, user=request.user)
    from decimal import Decimal as _D, InvalidOperation
    try:
        amount = _D((request.POST.get('amount') or '').strip())
        if amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError):
        return JsonResponse({'success': False, 'message': 'Invalid amount.'}, status=400)
    from finance.services.additional_rows import keep_marker
    income.amount       = amount
    income.from_account = (request.POST.get('from_account') or '').strip()[:200]
    income.to_account   = (request.POST.get('to_account') or '').strip()[:200]
    # The popup hides the [ADDITIONAL] marker: re-attach it for such entries.
    income.remarks      = keep_marker(
        income.remarks, (request.POST.get('remarks') or '').strip()[:500], 500)
    income.save(update_fields=['amount', 'from_account', 'to_account', 'remarks'])
    return JsonResponse({'success': True})


def _income_safe_filename(s):
    import re
    s = re.sub(r'[^A-Za-z0-9._-]+', '_', (s or '').strip()).strip('_')
    return (s or 'site')[:80]


def _income_card_export_range(request):
    """Mirror income_list date precedence for the per-card download."""
    import datetime as _dt
    from accounts.date_utils import today_ist as _ti
    from finance.views import _parse_iso_date
    today = _ti()
    from_date = _parse_iso_date(request.GET.get('from_date'))
    to_date   = _parse_iso_date(request.GET.get('to_date'))
    if from_date and to_date:
        return min(from_date, today), min(to_date, today)
    month = (request.GET.get('month') or '').strip()
    if month:
        first = _parse_iso_date(f'{month}-01')
        if first:
            if first.month == 12:
                last_ = _dt.date(first.year + 1, 1, 1) - _dt.timedelta(days=1)
            else:
                last_ = _dt.date(first.year, first.month + 1, 1) - _dt.timedelta(days=1)
            return first, min(last_, today)
    if from_date:
        return from_date, today
    if to_date:
        return today.replace(day=1), to_date
    return today.replace(day=1), today


def _income_card_rows(admin_id, site_key, start, end):
    """Rows + figures for a single Income card export. Mirrors the card View:
    one row per non-salary Income entry in the range, sorted (date ASC,
    id ASC); opening/credit/debit/balance pulled from the shared ledger."""
    from decimal import Decimal as _D
    from finance.services.site_cards import (
        build_range_site_ledger, OTHER_ENTRIES_LABEL,
    )
    from finance.services.site_resolver import get_resolver

    resolver = get_resolver(admin_id)
    skey = (site_key or '').strip().lower()
    if skey == '':
        disp = OTHER_ENTRIES_LABEL
    else:
        try:
            from projects.models import Site as ProjSite
            disp = (
                ProjSite.objects
                .filter(admin_id=admin_id, name__iexact=skey)
                .values_list('name', flat=True)
                .first()
            ) or skey
        except Exception:
            disp = skey

    qs = exclude_salary_incomes(
        Income.objects
        .filter(admin_id=admin_id, date__gte=start, date__lte=end)
        .only('id', 'amount', 'date', 'description', 'location_site',
              'from_account', 'to_account', 'remarks', 'is_salary')
    )
    from finance.services.additional_rows import is_additional as _is_add
    from finance.services.card_groups import group_card_rows as _grp
    _items = [{
        'id':           i.pk,
        'date':         i.date,
        'amount':       i.amount or _D('0'),
        'from_account': i.from_account or '',
        'to_account':   i.to_account or '',
        'additional':   _is_add(i.remarks),
        'remarks':      i.remarks or i.description or '',
    } for i in qs if resolver.key(i.location_site) == skey]
    grouped = _grp(None, _items, income_per_entry=True)

    ledger = build_range_site_ledger(admin_id, start, end)
    credit  = ledger['credit'].get(skey, _D('0'))
    debit   = ledger['debit'].get(skey, _D('0'))
    # No carry-forward in per-card downloads: figures live inside the range.
    opening = _D('0')
    balance = credit - debit

    try:
        from projects.utils import client_site_label
        label = client_site_label(admin_id, disp) if skey else disp
    except Exception:
        label = disp

    return {
        'site_name':    disp, 'site_label': label or disp,
        'rows':         grouped['rows'],
        'additional':   grouped['additional'],
        'credit_total': grouped['credit_total'],
        'opening':      opening, 'credit': credit,
        'debit':        debit,   'balance': balance,
        'start':        start,   'end':     end,
    }


@login_required
def export_income_card_pdf(request, site_key=''):
    from decimal import Decimal as _D
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
    )
    from django.http import HttpResponse
    from django.utils.html import escape as _esc
    from io import BytesIO

    admin_id = get_admin_id(request.user)
    start, end = _income_card_export_range(request)
    data = _income_card_rows(admin_id, site_key, start, end)

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=10 * mm, rightMargin=10 * mm,
        topMargin=10 * mm, bottomMargin=10 * mm,
    )
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle('H1', parent=styles['Heading1'], fontSize=14, spaceAfter=4)
    small = ParagraphStyle('small', parent=styles['Normal'], fontSize=8, textColor=colors.grey)
    label = ParagraphStyle('label', parent=styles['Normal'], fontSize=9)

    story = [
        Paragraph(f'Income &mdash; {_esc(data["site_label"])}', h1),
        Paragraph(
            f'{data["start"].strftime("%d %b %Y")} &rarr; {data["end"].strftime("%d %b %Y")}',
            small,
        ),
        Spacer(1, 6),
        Paragraph(
            f"Credit Rs {float(data['credit']):,.2f} &nbsp;&middot;&nbsp; "
            f"Debit Rs {float(data['debit']):,.2f} &nbsp;&middot;&nbsp; "
            f"Balance Rs {float(data['balance']):,.2f}",
            label,
        ),
        Spacer(1, 6),
    ]

    header = ['Date', 'From', 'To', 'Amount', 'Remarks']
    rows = [header]
    _add = data.get('additional') or {}
    if not data['rows'] and not _add.get('entry_count'):
        rows.append(['No entries', '', '', '', ''])
    for r in data['rows']:
        rows.append([
            r['date'].strftime('%d %b %Y') if r['date'] else '',
            r['from_accounts'] or '-',
            r['to_accounts']   or '-',
            f"+Rs {float(r['credit']):,.2f}",
            r['remarks'] or '-',
        ])
    # The "Additional" row is always last, below the last dated row.
    rows.append([
        'Additional',
        _add.get('from_accounts') or '-',
        _add.get('to_accounts')   or '-',
        f"+Rs {float(_add.get('credit') or 0):,.2f}",
        _add.get('remarks') or '-',
    ])

    tbl = Table(rows, repeatRows=1)
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f1f5f9')),
        ('FONTNAME',   (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0, 0), (-1, -1), 8),
        ('GRID',       (0, 0), (-1, -1), 0.25, colors.HexColor('#cbd5e1')),
        ('VALIGN',     (0, 0), (-1, -1), 'MIDDLE'),
        ('FONTNAME',   (0, -1), (-1, -1), 'Helvetica-Bold'),
    ]))
    story.append(tbl)
    doc.build(story)

    fname = 'income_{site}_{f}_to_{t}.pdf'.format(
        site=_income_safe_filename(data['site_name']),
        f=data['start'].isoformat(), t=data['end'].isoformat(),
    )
    resp = HttpResponse(buf.getvalue(), content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="{fname}"'
    return resp


@login_required
def export_income_card_excel(request, site_key=''):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from django.http import HttpResponse
    from io import BytesIO

    admin_id = get_admin_id(request.user)
    start, end = _income_card_export_range(request)
    data = _income_card_rows(admin_id, site_key, start, end)

    wb = Workbook()
    ws = wb.active
    ws.title = _income_safe_filename(data['site_name'])[:31] or 'Site'

    bold = Font(bold=True)
    header_fill = PatternFill('solid', fgColor='F1F5F9')

    ws['A1'] = f'Income — {data["site_label"]}'
    ws['A1'].font = Font(bold=True, size=14)
    ws['A2'] = f'{data["start"].strftime("%d %b %Y")} → {data["end"].strftime("%d %b %Y")}'

    ws['A4'] = 'Credit';  ws['B4'] = float(data['credit'])
    ws['A5'] = 'Debit';   ws['B5'] = float(data['debit'])
    ws['A6'] = 'Balance'; ws['B6'] = float(data['balance'])
    for r in range(4, 7):
        ws.cell(row=r, column=1).font = bold
        ws.cell(row=r, column=2).number_format = '#,##0.00'

    header = ['Date', 'From', 'To', 'Amount', 'Remarks']
    hdr_row = 8
    for i, h in enumerate(header, start=1):
        c = ws.cell(row=hdr_row, column=i, value=h)
        c.font = bold
        c.fill = header_fill

    r = hdr_row
    _add = data.get('additional') or {}
    if not data['rows'] and not _add.get('entry_count'):
        r += 1
        ws.cell(row=r, column=1, value='No entries').font = Font(italic=True, color='94A3B8')
    for row in data['rows']:
        r += 1
        ws.cell(row=r, column=1,
                value=(row['date'].strftime('%d %b %Y') if row['date'] else ''))
        ws.cell(row=r, column=2, value=row['from_accounts'] or '')
        ws.cell(row=r, column=3, value=row['to_accounts']   or '')
        ws.cell(row=r, column=4, value=float(row['credit'])).number_format = '#,##0.00'
        ws.cell(row=r, column=5, value=row['remarks'] or '')
    # The "Additional" row is always last, below the last dated row.
    r += 1
    ws.cell(row=r, column=1, value='Additional')
    ws.cell(row=r, column=2, value=_add.get('from_accounts') or '')
    ws.cell(row=r, column=3, value=_add.get('to_accounts')   or '')
    ws.cell(row=r, column=4,
            value=float(_add.get('credit') or 0)).number_format = '#,##0.00'
    ws.cell(row=r, column=5, value=_add.get('remarks') or '')
    for col in range(1, 6):
        ws.cell(row=r, column=col).font = bold

    for i, w in enumerate((14, 22, 22, 14, 36), start=1):
        ws.column_dimensions[chr(64 + i)].width = w

    buf = BytesIO()
    wb.save(buf)
    fname = 'income_{site}_{f}_to_{t}.xlsx'.format(
        site=_income_safe_filename(data['site_name']),
        f=data['start'].isoformat(), t=data['end'].isoformat(),
    )
    resp = HttpResponse(
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="{fname}"'
    return resp


@login_required
def delete_incomes_by_sites(request):
    """Bulk-delete every Income row whose location_site matches one of the
    site names in `sites[]` (case-insensitive). Scope is strictly the
    current admin tenant — never touches projects.Site or
    attendance.AttendanceRecord. POST only, atomic, returns per-site counts."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    admin_id = get_admin_id(request.user)
    if not admin_id:
        return JsonResponse({'success': False, 'error': 'Forbidden'}, status=403)

    site_names = request.POST.getlist('sites') or request.POST.getlist('sites[]')
    site_names = [s.strip() for s in site_names if (s or '').strip()]
    if not site_names:
        return JsonResponse({'success': False, 'error': 'No sites selected'}, status=400)

    from django.db import transaction as _db_tx
    import logging as _logging
    _log = _logging.getLogger(__name__)

    # TODO remove debug logging after delete flow verified
    _log.info(
        "DEBUG delete_incomes_by_sites: admin_id=%r raw_body=%r POST=%r parsed_sites=%r",
        admin_id, request.body[:500], dict(request.POST.lists()), site_names,
    )

    # FIX 2 (belt-and-suspenders): also match against the internal-whitespace
    # collapsed form so "Foo  Bar" from a card matches a "Foo Bar" row.
    import re as _re
    site_q = Q()
    for name in site_names:
        stripped = name.strip()
        collapsed = _re.sub(r'\s+', ' ', stripped)
        site_q |= Q(location_site__iexact=stripped)
        if collapsed != stripped:
            site_q |= Q(location_site__iexact=collapsed)

    # Bulk delete ignores salary income rows — those live only on the
    # Attendance Register > Salary tab and are never editable from here.
    base_qs = exclude_salary_incomes(
        Income.objects.filter(admin_id=admin_id)
    ).filter(site_q)
    # Scope to the on-screen From/To range. Clamp future endpoints to today
    # and reject invalid ranges so a bulk delete never widens.
    from finance.views import _parse_iso_date as _pid
    from accounts.date_utils import today_ist as _ti
    _bd_from = _pid(request.POST.get('from_date'))
    _bd_to = _pid(request.POST.get('to_date'))
    _bd_today = _ti()
    if _bd_from and _bd_from > _bd_today:
        _bd_from = _bd_today
    if _bd_to and _bd_to > _bd_today:
        _bd_to = _bd_today
    if _bd_from and _bd_to and _bd_to < _bd_from:
        return JsonResponse({
            'success': False,
            'error': 'To date is before From date — nothing was deleted.',
        }, status=400)
    if _bd_from:
        base_qs = base_qs.filter(date__gte=_bd_from)
    if _bd_to:
        base_qs = base_qs.filter(date__lte=_bd_to)

    from finance.models import ModuleHiddenSite

    deleted_by_site = {}
    hidden_site_names = []
    with _db_tx.atomic():
        for name in site_names:
            deleted_by_site[name] = base_qs.filter(location_site__iexact=name).count()
        pre_delete_total = base_qs.count()  # TODO remove debug logging after delete flow verified
        deleted_count, _ = base_qs.delete()

        for name in site_names:
            stripped = name.strip()
            if not stripped:
                continue
            _, created = ModuleHiddenSite.objects.get_or_create(
                admin_id=admin_id,
                module='income',
                site_name=stripped,
                defaults={'hidden_by': request.user if request.user.is_authenticated else None},
            )
            hidden_site_names.append(stripped)

    _log.info(
        "Bulk income delete: admin_id=%s sites=%s pre_count=%s deleted=%s per_site=%s hidden=%s",
        admin_id, site_names, pre_delete_total, deleted_count, deleted_by_site, hidden_site_names,
    )

    return JsonResponse({
        'success': True,
        'deleted_row_count':  deleted_count,
        'hidden_site_count':  len(hidden_site_names),
        'hidden_site_names':  hidden_site_names,
        'deleted_by_site':    deleted_by_site,
        'deleted_count': deleted_count,
    })


@login_required
def debug_site_match_income(request):
    """Diagnostic-only endpoint. For each card-list site name reports how
    many Income rows this admin owns under that name. Gated by ?debug=1
    AND admin-scope. TODO remove after delete-flow verified."""
    if request.GET.get('debug') != '1':
        return JsonResponse({'error': 'not enabled'}, status=404)

    admin_id = get_admin_id(request.user)
    if not admin_id:
        return JsonResponse({'error': 'no admin scope'}, status=403)

    from finance.services.site_cards import get_active_site_names
    card_names = get_active_site_names(admin_id, restrict_today=False)

    raw_qs = Income.objects.filter(admin_id=admin_id)
    distinct_stored = sorted(
        set(
            (v or '') for v in raw_qs.values_list('location_site', flat=True).distinct()
        ),
        key=lambda s: s.lower(),
    )
    stored_lower_prefix = [(s, s.strip().lower()[:5]) for s in distinct_stored]

    per_card = []
    for name in card_names:
        stripped = (name or '').strip()
        prefix = stripped.lower()[:5]
        exact_ct    = raw_qs.filter(location_site=name).count()
        iexact_ct   = raw_qs.filter(location_site__iexact=stripped).count()
        icontain_ct = raw_qs.filter(location_site__icontains=stripped).count() if stripped else 0
        similar = [s for (s, p) in stored_lower_prefix if p and prefix and p == prefix][:3]
        per_card.append({
            'card_data_site_name': name,
            'stripped_for_match':  stripped,
            'exact_count':         exact_ct,
            'iexact_count':        iexact_ct,
            'icontains_count':     icontain_ct,
            'similar_stored_samples': similar,
        })

    top_rows = list(raw_qs.order_by('-created_at').values(
        'id', 'admin_id', 'location_site', 'amount', 'date',
    )[:3])

    return JsonResponse({
        'admin_id_in_scope':       admin_id,
        'total_income_rows':       raw_qs.count(),
        'distinct_location_sites_stored': distinct_stored,
        'card_names_from_union':   card_names,
        'per_card_match_counts':   per_card,
        'top_3_income_rows':       top_rows,
    }, json_dumps_params={'indent': 2})
