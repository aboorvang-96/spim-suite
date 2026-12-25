from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db.models import Sum, Q
from django.utils import timezone
from django.http import JsonResponse
import json
import datetime
from finance.services.salary_ledger import exclude_salary_rows
from .models import Transaction, Category, Source
from .forms import TransactionForm, CategoryForm
from branches.models import LocationSite
from accounts.views import get_admin_id
from accounts.date_utils import today_ist, validate_not_future
from accounts.cycle_utils import get_cycle_ending_in_month, get_salary_cycle


# Marker prefix that attendance/signals.py stamps on every auto-generated
# salary expense. Grep target for the "salary vs non-salary" split.
AUTO_SAL_PREFIX = '[AUTO-SAL:'  # see finance.services.salary_ledger


def _cycle_label(start, end):
    """Human label like '26 Jul → 25 Aug 2026'. Same year → year printed once."""
    if start.year == end.year:
        return f"{start.day:02d} {start.strftime('%b')} → {end.day:02d} {end.strftime('%b %Y')}"
    return (
        f"{start.day:02d} {start.strftime('%b %Y')} → "
        f"{end.day:02d} {end.strftime('%b %Y')}"
    )


def _cycle_period_label(start, end):
    """'26 Nov - 25 Dec 2026', for reports and exports (plain hyphen)."""
    return _cycle_label(start, end).replace('→', '-')


def _cycle_key_label(key):
    """Period label for a cycle key ('YYYY-MM' of the cycle's end month)."""
    c = get_cycle_ending_in_month(datetime.date.fromisoformat(f'{key}-01'))
    return _cycle_period_label(c['start'], c['end'])


def _selected_month_for_range(start, end):
    """If [start, end] is the whole of a calendar month, or the current
    calendar month-to-date (1st → today IST), return 'YYYY-MM'. Otherwise
    return '' — the Month Year picker renders empty and the template
    treats the active window as Custom."""
    if not (start and end):
        return ''
    if start.year != end.year or start.month != end.month or start.day != 1:
        return ''
    # Last day of start's month
    if start.month == 12:
        last_day = datetime.date(start.year + 1, 1, 1) - datetime.timedelta(days=1)
    else:
        last_day = datetime.date(start.year, start.month + 1, 1) - datetime.timedelta(days=1)
    today = today_ist()
    if end == last_day:
        return start.strftime('%Y-%m')
    # Current month-to-date: 1st → today
    if (start.year == today.year and start.month == today.month and end == today):
        return start.strftime('%Y-%m')
    return ''


def _available_cycles(n=8):
    """Return the last N salary cycles (most-recent first, including current).

    Each entry: {'start': date, 'end': date, 'label': str, 'key': 'YYYY-MM-DD_YYYY-MM-DD'}
    Reused by the top filter dropdown and every per-card cycle picker.
    """
    from dateutil.relativedelta import relativedelta
    out = []
    current = get_salary_cycle(today_ist())
    ref = current['start']
    for _ in range(n):
        c = get_salary_cycle(ref)
        out.append({
            'start': c['start'],
            'end':   c['end'],
            'label': _cycle_label(c['start'], c['end']),
            'key':   f"{c['start'].isoformat()}_{c['end'].isoformat()}",
        })
        ref = c['start'] - datetime.timedelta(days=1)
    return out


def _resolve_active_cycle(request):
    """Pick the active cycle from ?cycle=<start_iso>_<end_iso> or fall back
    to the current cycle (today IST). Returns (start, end, label)."""
    raw = (request.GET.get('cycle') or '').strip()
    if raw and '_' in raw:
        try:
            s, e = raw.split('_', 1)
            start = datetime.date.fromisoformat(s)
            end   = datetime.date.fromisoformat(e)
            return start, end, _cycle_label(start, end)
        except (ValueError, TypeError):
            pass
    current = get_salary_cycle(today_ist())
    return current['start'], current['end'], _cycle_label(current['start'], current['end'])


def _location_sites_json(user):
    # Shared site list (finance.services.site_cards) incl. "(No Site)" —
    # identical to the Income page's list.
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


def _balance_by_combo_expense(user):
    """Return balance per (Income Source, Account) for the expense page.
    Keys are normalised to lower-case so matching is case-insensitive; the display
    values ('source', 'account') keep the original casing from the income record.

    Defensive: each cross-module query is wrapped + uses `.only(...)` so a
    transient migration mismatch on either side doesn't 500 the page.
    """
    admin_id = get_admin_id(user)
    combo_map = {}

    try:
        from income.models import Income
        from finance.services.salary_ledger import exclude_salary_incomes
        income_qs = exclude_salary_incomes(
            Income.objects.filter(admin_id=admin_id).only(
                'amount', 'payment_by', 'payment_mode', 'is_salary',
            )
        )
        for i in income_qs:
            source  = (i.payment_by or '').strip()
            account = (i.payment_mode or '').strip()
            if source and account:
                k = f"{source.lower()}|||{account.lower()}"
                if k not in combo_map:
                    combo_map[k] = {'source': source, 'account': account, 'income': 0, 'expense': 0}
                combo_map[k]['income'] += float(i.amount)
    except Exception:
        pass

    try:
        # Salary is reference-only: it never reduces an income balance.
        expense_qs = exclude_salary_rows(Transaction.objects.filter(
            admin_id=admin_id, type='expense',
        )).only('amount', 'income_source', 'payment_mode')
        for e in expense_qs:
            source  = (e.income_source or '').strip()
            account = (e.payment_mode or '').strip()
            if source and account:
                k = f"{source.lower()}|||{account.lower()}"
                if k not in combo_map:
                    combo_map[k] = {'source': source, 'account': account, 'income': 0, 'expense': 0}
                combo_map[k]['expense'] += float(e.amount)
    except Exception:
        pass

    result = []
    for v in combo_map.values():
        v['balance'] = v['income'] - v['expense']
        result.append(v)
    return sorted(result, key=lambda x: (-abs(x['balance']), x['source']))


def _is_ajax(request):
    return (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('Accept', '')
    )


# Fixed 8-slot accent palette — assigned per site by hashing the site name so
# the same site always renders with the same border accent in both the Expense
# Manager and Income module cards. Kept readable on the light theme.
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


def _group_expenses_by_site(expenses, user, seed_names=None, income_date_filter=None):
    """
    Site-based card view for the Expense page (Income/Expense restructure).

    Groups expense Transactions by `location_site` (case-insensitive). For
    each site returns credit (sum of Income amounts for the SAME site —
    pulled live from income.Income, never duplicated), debit (sum of
    Transaction amounts), and balance = credit - debit. Sort order: most
    recent expense activity first.

    Sites that have income but zero expense are still surfaced so the
    admin can see the credit balance even before any expense is logged.

    Defensive: the cross-module Income query is wrapped in try/except so a
    transient Income-side failure (e.g. mid-deploy when one migration has
    run and the other hasn't) degrades to an empty credit map instead of
    blowing up the entire Expense page.
    """
    import datetime as _dt
    from decimal import Decimal as _D
    from accounts.views import get_admin_id
    from finance.services.additional_rows import is_additional as _is_additional
    admin_id = get_admin_id(user)

    # Normalise the (raw -> key, display) for a site value so the "(No Site)"
    # bucket collapses every shape an empty/no-site record can take: NULL,
    # empty string, whitespace, or the literal string "(No Site)" that
    # earlier site-detail Add-Row submissions wrote back into location_site.
    # This is what fixes the "two (No Site) cards" symptom — the grouping
    # key is now identical regardless of how the row was created.
    from finance.services.site_resolver import get_resolver
    _resolver = get_resolver(admin_id)

    def _site_key_display(raw):
        # Real sites only: a machine / vehicle label groups under its parent
        # site; a blank or unmapped label under "(No Site)".
        name = _resolver.name(raw)
        k = _resolver.key(raw)
        return (k, name) if k else ('', '(No Site)')

    def _cycle_key_for(d):
        """Cycle bucket key for a date. Uses SPIM 26→25 cycle month_key
        ('YYYY-MM' of the cycle's END month) so per-card breakdown
        aggregates by payroll cycle instead of calendar month."""
        try:
            return get_salary_cycle(d)['month_key']
        except Exception:
            return d.strftime('%Y-%m')

    # Credit map: site → total income amount for that tenant. Built in a
    # single sweep so site_card render stays O(N) over expenses + incomes.
    # credit_by_cycle[site_key][cycle_key] = Decimal — feeds the card-level
    # cycle dropdown so each card can show per-cycle Credit/Debit/Balance.
    credit_map  = {}
    site_disp   = {}
    income_dates = {}
    credit_by_cycle = {}
    # Per-card Credit table rows — non-salary Income entries of every cycle,
    # each tagged with its cycle so the card's cycle dropdown can filter
    # them. Salary-income rows live in the separate Salary Income panel on
    # /income/ and must not appear here.
    income_rows_by_site = {}
    try:
        from income.models import Income
        from finance.services.salary_ledger import exclude_salary_incomes
        # Expense Manager hides salary income (2026-12): the per-card Credit
        # totals and Credit tables never include is_salary rows.
        income_qs = exclude_salary_incomes(
            Income.objects.filter(admin_id=admin_id).only(
                'id', 'amount', 'location_site', 'date',
                'from_account', 'to_account', 'is_salary', 'remarks',
            )
        )
        for i in income_qs:
            key, disp = _site_key_display(i.location_site)
            credit_map[key] = credit_map.get(key, _D('0')) + (i.amount or _D('0'))
            if key not in site_disp or not site_disp[key]:
                site_disp[key] = disp
            if i.date:
                ckey = _cycle_key_for(i.date)
                cb = credit_by_cycle.setdefault(key, {})
                cb[ckey] = cb.get(ckey, _D('0')) + (i.amount or _D('0'))
                prev = income_dates.get(key)
                if prev is None or i.date > prev:
                    income_dates[key] = i.date
            # Per-card Credit table row — non-salary only.
            if (
                not i.is_salary and i.date
                and (income_date_filter is None or income_date_filter(i.date))
            ):
                income_rows_by_site.setdefault(key, []).append({
                    'id':           i.id,
                    'date':         i.date,
                    'amount':       i.amount or _D('0'),
                    'from_account': (i.from_account or ''),
                    'to_account':   (i.to_account or ''),
                    # Raw remarks: only read to spot the [ADDITIONAL] marker.
                    'remarks':      (i.remarks or ''),
                })
    except Exception:
        # Income table unavailable (e.g. migration not yet applied). Render
        # the Expense page with zero credit rather than 500-ing.
        credit_map  = {}
        site_disp   = {}
        income_dates = {}
        credit_by_cycle = {}
        income_rows_by_site = {}

    # Stable ordering per card: date asc, id asc. The
    # template needs the id for its "Edit in Income" link.
    for _lst in income_rows_by_site.values():
        _lst.sort(key=lambda r: (r['date'], r['id']))

    debit_by_cycle = {}
    groups = {}

    # Seed with the canonical site list from Projects/Attendance/WorkLog so
    # sites with zero transactions still render as editable zero-row cards.
    # Projects.Site casing wins for display — matches the source-of-truth rule.
    seeded_keys = set()
    if seed_names:
        for n in seed_names:
            key = (n or '').strip().lower()
            if not key or key in groups:
                continue
            seeded_keys.add(key)
            site_disp[key] = n
            groups[key] = {
                'site':         n,
                'site_key':     key,
                'credit':       credit_map.get(key, _D('0')),
                'debit':        _D('0'),
                'balance':      _D('0'),
                'count':        0,
                'latest_date':  income_dates.get(key),
                'transactions': [],
            }

    for e in expenses:
        key, disp = _site_key_display(getattr(e, 'location_site', None))
        g = groups.get(key)
        if g is None:
            g = {
                'site':         site_disp.get(key) or disp,
                'site_key':     key,
                'credit':       credit_map.get(key, _D('0')),
                'debit':        _D('0'),
                'balance':      _D('0'),
                'count':        0,
                'latest_date':  e.date,
                'transactions': [],
            }
            groups[key] = g
        g['debit'] += (e.amount or _D('0'))
        g['count'] += 1
        g['transactions'].append(e)
        if e.date:
            ckey = _cycle_key_for(e.date)
            db = debit_by_cycle.setdefault(key, {})
            db[ckey] = db.get(ckey, _D('0')) + (e.amount or _D('0'))
        if e.date and (g['latest_date'] is None or e.date > g['latest_date']):
            g['latest_date'] = e.date
            # Don't overwrite the canonical display with a blank — keep the
            # first non-empty real-site spelling, otherwise leave "(No Site)".
            # Also never overwrite when the group came from a seed (Projects.Site
            # casing wins over whatever ad-hoc string the expense row carries).
            if key and key not in seeded_keys:
                g['site'] = disp

    # Surface income-only sites (credit > 0, no expense yet) so the card
    # list reflects every site the tenant is tracking — admin still needs
    # to see the positive balance.
    for key, credit in credit_map.items():
        if key in groups:
            continue
        groups[key] = {
            'site':         site_disp.get(key) or '(No Site)',
            'site_key':     key,
            'credit':       credit,
            'debit':        _D('0'),
            'balance':      credit,
            'count':        0,
            'latest_date':  income_dates.get(key),
            'transactions': [],
        }

    today = today_ist()
    current_cycle = get_salary_cycle(today)
    current_cycle_key = current_cycle['month_key']

    # Preload a lookup of cycle_key → (start, end, label) covering the last
    # 24 cycles so option labels don't recompute per-card. 24 keeps two
    # full years addressable in the picker.
    cycle_meta = {}
    for c in _available_cycles(n=24):
        cs = c['start']
        ce = c['end']
        cycle_meta[ce.strftime('%Y-%m')] = {
            'start': cs, 'end': ce, 'label': c['label'],
        }

    for g in groups.values():
        g['balance'] = g['credit'] - g['debit']
        g['transactions'].sort(
            key=lambda x: (x.date or _dt.date.min),
            reverse=True,
        )
        # Attach per-card Credit table rows (non-salary Income only). Empty list when the site has no qualifying rows.
        g['income_rows'] = income_rows_by_site.get(g['site_key'], [])
        # Legacy "card_rows" (one row per (site, date), category-merged) is
        # retained only so existing inline-edit JS that hunts for .site-day-row
        # keeps parsing; the template now renders `entry_rows` below instead.
        _by_date = {}
        for _t in g['transactions']:
            if _is_additional(_t.description):
                continue   # shown only in the Additional row
            _by_date.setdefault(_t.date, []).append(_t)
        _incomes = {}
        for _inc in g['income_rows']:
            if _is_additional(_inc.get('remarks')):
                continue
            _incomes.setdefault(_inc['date'], []).append(_inc)
        _combined = []
        for _d in sorted(set(_by_date) | set(_incomes), key=lambda d: d or _dt.date.min):
            _combined.append({
                'kind':    'expense' if _d in _by_date else 'income',
                'date':    _d,
                'incomes': _incomes.get(_d, []),
                'credit':  sum((i['amount'] for i in _incomes.get(_d, [])), _D('0')),
                'day':     _build_day_row(_d, _by_date.get(_d, [])),
            })
        g['card_rows'] = _combined

        # ONE ROW PER DATE (asc) — shared grouping between screen and
        # downloads. Per-category sums land in their own columns; income
        # on the same date fills Credit / From / To; multi-entry dates
        # expand to individual Edit/Del rows. Database entries stay
        # separate — this is a display/export group.
        from finance.services.card_groups import group_card_rows as _grp
        _exp_items = [{
            'id':       _t.pk,
            'date':     _t.date,
            'amount':   _t.amount or _D('0'),
            'category': _day_row_cat(getattr(_t, 'expense_category', '') or ''),
            'remarks':  _t.description or '',
        } for _t in g['transactions']]
        _inc_items = [{
            'id':           _inc.get('id'),
            'date':         _inc['date'],
            'amount':       _inc.get('amount') or _D('0'),
            'from_account': _inc.get('from_account') or '',
            'to_account':   _inc.get('to_account') or '',
            # Income remarks never show on the dated expense rows; they are
            # passed only for Additional entries (marker detection + display).
            'remarks':      (_inc.get('remarks') or '')
                            if _is_additional(_inc.get('remarks')) else '',
        } for _inc in g['income_rows']]
        _grouped = _grp(_exp_items, _inc_items)
        g['entry_rows']      = _grouped['rows']
        g['additional']      = _grouped['additional']
        g['cat_totals']      = _grouped['cat_totals']
        g['cat_total_list']  = _grouped['cat_total_list']
        g['entry_debit']     = _grouped['debit_total']
        g['entry_credit']    = _grouped['credit_total']
        # Per-site cycle breakdown — fed to the card via data-monthly so
        # the card's cycle dropdown can repaint Credit/Debit/Balance tiles
        # without a round-trip. Key kept as 'YYYY-MM' (the cycle END month)
        # so the existing repaint JS works unchanged.
        ck = g['site_key']
        cm = credit_by_cycle.get(ck, {})
        dm = debit_by_cycle.get(ck, {})
        all_cycles = set(cm.keys()) | set(dm.keys())
        all_cycles.add(current_cycle_key)
        by_cycle = {}
        for m in all_cycles:
            c = cm.get(m, _D('0'))
            d = dm.get(m, _D('0'))
            by_cycle[m] = {
                'credit':  float(c),
                'debit':   float(d),
                'balance': float(c - d),
            }
        # `monthly_json` name preserved so existing card-repaint JS keeps
        # working; the values inside are now per-cycle aggregates.
        g['monthly_json'] = json.dumps(by_cycle)
        g['totals_json']  = json.dumps({
            'credit':  float(g['credit']),
            'debit':   float(g['debit']),
            'balance': float(g['balance']),
        })
        # Pretty cycle options for the dropdown — sorted most-recent first.
        opts = []
        for m in sorted(all_cycles, reverse=True):
            meta = cycle_meta.get(m)
            if meta:
                label = meta['label']
            else:
                # Fall back to computing on-demand for cycles older than
                # the 24-cycle preload window.
                try:
                    y, mo = m.split('-')
                    end = datetime.date(int(y), int(mo), 25)
                    start = get_salary_cycle(end)['start']
                    label = _cycle_label(start, end)
                except Exception:
                    label = m
            opts.append({'key': m, 'label': label})
        g['month_options'] = opts
        # Per-site accent for the card border (Issue 4 — color palette).
        g['color_index'] = _site_color_index(g['site'])

    # Attach "CLIENT / SITE" display label per group. Grouping still keys by
    # site_name (unique per admin, so equivalent to a (client, site) pair).
    try:
        from projects.utils import client_site_label as _cs_label
        for g in groups.values():
            if g['site_key']:
                g['label'] = _cs_label(admin_id, g['site'])
            else:
                g['label'] = g['site']
    except Exception:
        for g in groups.values():
            g['label'] = g['site']

    return sorted(
        groups.values(),
        key=lambda g: (g['latest_date'] or _dt.date.min),
        reverse=True,
    )


def _dynamic_site_options(admin_id, month_yyyy_mm=None, exact_date=None):
    """Site NAMES to surface in the Expense-page site filter dropdown.

    Projects-only: names come solely from projects.Site rows the tenant
    actually used in the scope — via attendance.site_ref (FK), machine
    parent site (FK), WorkLog.site (FK), or a Transaction.location_site
    string that matches a projects.Site name case-insensitively. Free-text
    attendance / transaction site labels that have no matching
    projects.Site row never appear.

    Scope is EITHER a single date (`exact_date`, higher priority) OR a
    month string 'YYYY-MM'. Returns [{'name': <display>}] sorted A→Z, or
    [] when scope is empty.
    """
    if not exact_date and not month_yyyy_mm:
        return []

    def _scope_filter(qs, date_field):
        if exact_date is not None:
            return qs.filter(**{date_field: exact_date})
        return qs.filter(**{f"{date_field}__startswith": month_yyyy_mm})

    # Canonical projects.Site names for this tenant (lower → display).
    try:
        from projects.models import Site as ProjSite
        canon = {
            n.strip().lower(): n.strip()
            for n in ProjSite.objects.filter(admin_id=admin_id)
                .values_list('name', flat=True)
            if n
        }
    except Exception:  # noqa: BLE001
        canon = {}
    if not canon:
        return []

    keys = set()

    try:
        from attendance.models import AttendanceRecord
        att_qs = _scope_filter(
            AttendanceRecord.objects.filter(admin_id=admin_id),
            'date',
        )
        for n in att_qs.filter(site_ref__isnull=False) \
                       .values_list('site_ref__name', flat=True).distinct():
            if n and n.strip().lower() in canon:
                keys.add(n.strip().lower())
        for n in att_qs.filter(machine__isnull=False, machine__site__isnull=False) \
                       .values_list('machine__site__name', flat=True).distinct():
            if n and n.strip().lower() in canon:
                keys.add(n.strip().lower())
    except Exception:  # noqa: BLE001
        pass

    try:
        from projects.models import WorkLog
        for n in _scope_filter(
            WorkLog.objects.filter(admin_id=admin_id, site__isnull=False),
            'date',
        ).values_list('site__name', flat=True).distinct():
            if n and n.strip().lower() in canon:
                keys.add(n.strip().lower())
    except Exception:  # noqa: BLE001
        pass

    for n in _scope_filter(
        Transaction.objects.filter(admin_id=admin_id), 'date',
    ).exclude(location_site__isnull=True).exclude(location_site='') \
     .values_list('location_site', flat=True).distinct():
        if n and n.strip().lower() in canon:
            keys.add(n.strip().lower())

    return sorted(
        ({'name': canon[k]} for k in keys),
        key=lambda o: o['name'].lower(),
    )


def _group_expenses_by_account(qs):
    """
    Group an already-filtered Transaction queryset by `payment_mode` (the
    column that holds the Account name, e.g. "MURUGAN NALLAKANNU").

    Returns a list of dicts, sorted by latest_date descending:
        {
            'account':      <display name, casing of the most recent row>,
            'account_key':  <lower-cased account, the dedup key>,
            'total':        Decimal — sum of all amounts in this group,
            'count':        int — number of transactions,
            'latest_date':  date — most recent transaction date,
            'transactions': [Transaction, ...] — sorted by date desc,
        }

    Records with a blank account fall under the "(No Account)" bucket so
    they are still visible to the admin (instead of silently disappearing).
    Lower-cased keys mirror the case-insensitive matching used by
    `_balance_by_combo_expense` above — two rows with "Cash" / "CASH"
    collapse into one card.
    """
    import datetime as _dt
    from decimal import Decimal as _D
    groups = {}
    for t in qs:
        acc = (getattr(t, 'payment_mode', None) or '').strip()
        key = acc.lower()
        g = groups.get(key)
        if g is None:
            g = {
                'account':      acc or '(No Account)',
                'account_key':  key,
                'total':        _D('0'),
                'count':        0,
                'latest_date':  t.date,
                'transactions': [],
            }
            groups[key] = g
        g['total'] += t.amount
        g['count'] += 1
        g['transactions'].append(t)
        if t.date and (g['latest_date'] is None or t.date > g['latest_date']):
            g['latest_date'] = t.date
            # Refresh display casing to the most recent row's spelling.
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


def _expense_combo_data(t, user):
    """Return the combo balance dict for this transaction's (income_source, account) pair.
    Comparison is case-insensitive to match the normalised _balance_by_combo_expense keys."""
    src = (t.income_source or '').strip().lower()
    acc = (t.payment_mode or '').strip().lower()
    if not (src and acc):
        return None
    for c in _balance_by_combo_expense(user):
        if c['source'].lower() == src and c['account'].lower() == acc:
            return c
    return None


# ── Site-detail "one row per (site, date)" ───────────────────────────────
# Column order of the Expense Manager site panel. Each Transaction stores a
# single expense_category; the panel shows a day's records side by side.
DAY_ROW_CATEGORIES = ('food', 'room', 'diesel', 'travel', 'ticket', 'other')
DAY_ROW_LABELS = {
    'food': 'Food', 'room': 'Room', 'diesel': 'Diesel',
    'travel': 'Travel', 'ticket': 'Ticket', 'other': 'Misc./Others',
}


def _day_row_cat(code):
    """Panel column for a stored expense_category. Legacy 'fuel' → diesel;
    blank / unknown codes → other (same rule the old per-row template used)."""
    c = (code or '').strip().lower()
    if c == 'fuel':
        return 'diesel'
    return c if c in DAY_ROW_CATEGORIES else 'other'


def _build_day_row(date, txns):
    """Fold one (site, date)'s expense Transactions into a single row dict.
    count > 1 in a column means several records share that category on the
    same day — the UI shows the sum and keeps that cell read-only."""
    from decimal import Decimal as _D
    from finance.services.additional_rows import strip_marker
    txns = sorted(txns, key=lambda t: t.pk)
    cats = {c: {'key': c, 'amount': _D('0'), 'count': 0} for c in DAY_ROW_CATEGORIES}
    remarks = []
    for t in txns:
        slot = cats[_day_row_cat(t.expense_category)]
        slot['amount'] += (t.amount or _D('0'))
        slot['count'] += 1
        d = strip_marker(t.description)
        if d and d not in remarks:
            remarks.append(d)
    return {
        'date':     date,
        'cat_list': [cats[c] for c in DAY_ROW_CATEGORIES],
        'pks':      [t.pk for t in txns],
        'pks_csv':  ','.join(str(t.pk) for t in txns),
        'remarks':  ' | '.join(remarks),
        'count':    len(txns),
    }


def _day_row_json(day):
    return {
        'date':    day['date'].isoformat() if day['date'] else '',
        'cats':    {c['key']: {'amount': str(c['amount']), 'count': c['count']}
                    for c in day['cat_list']},
        'pks':     day['pks'],
        'remarks': day['remarks'],
        'count':   day['count'],
    }


def _day_expense_txns(admin_id, skey, date, lock=False, additional=False, window=None):
    """Every non-salary expense Transaction for (tenant, site key, date) —
    the same population the site panel renders. Site matching uses the
    shared site_key() so '', NULL and '(No Site)' land in one bucket.

    Dated rows never include [ADDITIONAL] entries. With additional=True the
    result is instead ONLY the marked entries of the site inside `window`
    (start, end) — the population of the card's Additional row."""
    from finance.services.additional_rows import ADDITIONAL_MARKER, is_additional
    from finance.services.site_resolver import get_resolver
    resolver = get_resolver(admin_id)
    qs = Transaction.objects.filter(admin_id=admin_id, type='expense')
    if additional:
        w0, w1 = window or (date, date)
        qs = qs.filter(date__gte=w0, date__lte=w1,
                       description__startswith=ADDITIONAL_MARKER)
    else:
        qs = qs.filter(date=date)
    qs = exclude_salary_rows(qs.order_by('pk'))
    if lock:
        qs = qs.select_for_update()
    return [t for t in qs
            if resolver.key(t.location_site) == skey
            and is_additional(t.description) == bool(additional)]


def _parse_day_amount(raw):
    """'' / None → 0. Returns Decimal, or None when the value is invalid."""
    from decimal import Decimal as _D, InvalidOperation
    s = str(raw if raw is not None else '').replace(',', '').strip()
    if not s:
        return _D('0')
    try:
        v = _D(s).quantize(_D('0.01'))
    except (InvalidOperation, ValueError):
        return None
    if v < 0 or v >= _D('10000000000'):
        return None
    return v


@login_required
def save_expense_day(request):
    """Upsert the site panel's (site, date) row.

    POST: site, date, cat_<food|room|diesel|travel|ticket|other>,
          orig_<cat> (value the row showed when editing began),
          remarks, orig_remarks; or action=delete + pks.

    Per category: unchanged → untouched. Changed → update the single
    existing record, delete it when set to 0, or create one when none
    exists. Never overwrites a column the user didn't change, and refuses
    (409) when the DB no longer matches what the row showed, or when the
    column holds more than one record — nothing is silently merged.
    """
    from decimal import Decimal
    from django.db import transaction as db_tx
    from django.core.exceptions import ValidationError
    from finance.services.site_cards import ensure_site, site_key
    from finance.services.site_resolver import get_resolver

    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': 'POST required.'}, status=405)

    from finance.services.additional_rows import (
        ADDITIONAL_MARKER, additional_date, strip_marker, with_marker,
    )

    admin_id = get_admin_id(request.user)
    raw_site = request.POST.get('site', '')
    skey = get_resolver(admin_id).key(raw_site)
    # additional=1: the card's "Additional" row. The date is decided here
    # (last day of the selected month, capped at today / range end) and the
    # row's population is every [ADDITIONAL] entry of the site in the range.
    additional = (request.POST.get('additional') or '') == '1'
    range_from = _parse_iso_date(request.POST.get('range_from'))
    range_to = _parse_iso_date(request.POST.get('range_to'))
    window = None
    if additional:
        date = additional_date(range_to or today_ist())
        window = (range_from or date.replace(day=1), range_to or date)
        if window[0] > window[1]:
            window = (date, date)
    else:
        date = _parse_iso_date(request.POST.get('date'))
    if date is None:
        return JsonResponse({'success': False, 'message': 'Please enter a valid date.'}, status=400)
    try:
        validate_not_future(date, 'Expense date')
    except ValidationError as exc:
        return JsonResponse({'success': False, 'message': ' '.join(exc.messages)}, status=400)

    # Inline row saves carry the on-screen From/To range. A date outside
    # that window is rejected so the inline Add / Edit can't slip an entry
    # into a different month than the one the user is looking at.
    if range_from and date < range_from:
        return JsonResponse({
            'success': False,
            'message': 'Date is outside the selected month.',
        }, status=400)
    if range_to and date > range_to:
        return JsonResponse({
            'success': False,
            'message': 'Date is outside the selected month.',
        }, status=400)

    def _row_txns(lock=False):
        return _day_expense_txns(admin_id, skey, date, lock=lock,
                                 additional=additional, window=window)

    if (request.POST.get('action') or '') == 'delete':
        wanted = {int(x) for x in request.POST.get('pks', '').split(',') if x.strip().isdigit()}
        with db_tx.atomic():
            txns = _row_txns(lock=True)
            for t in txns:
                if t.pk in wanted:
                    t.delete()
            remaining = _row_txns()
        return JsonResponse({'success': True, 'day': _day_row_json(_build_day_row(date, remaining))})

    new_vals, orig_vals = {}, {}
    for c in DAY_ROW_CATEGORIES:
        nv = _parse_day_amount(request.POST.get(f'cat_{c}'))
        ov = _parse_day_amount(request.POST.get(f'orig_{c}'))
        if nv is None or ov is None:
            return JsonResponse({'success': False,
                                 'message': f'Invalid amount in {DAY_ROW_LABELS[c]}.'}, status=400)
        new_vals[c], orig_vals[c] = nv, ov
    # Additional entries store "[ADDITIONAL] <remarks>" so the text budget
    # for the user's own remarks is the column size minus the marker.
    _rlim = 300 - len(ADDITIONAL_MARKER) - 1 if additional else 300
    remarks = strip_marker(request.POST.get('remarks') or '')[:_rlim]
    # 'new' = the +Add Row template: its remarks belong only to the records
    # it creates, never to entries already saved for that date.
    is_new_row = (request.POST.get('mode') or '') == 'new'
    remarks_changed = (not is_new_row) and (
        remarks != strip_marker(request.POST.get('orig_remarks') or '')[:_rlim])
    create_desc = remarks if (is_new_row or remarks_changed) else ''
    if additional:
        # Every record created for the row must carry the marker, even when
        # it has no remarks — that is what keeps it out of the dated rows.
        create_desc = with_marker(create_desc, 300)
        stored_remarks = with_marker(remarks, 300)
    else:
        stored_remarks = remarks

    # Resolve/register the site before taking row locks (ensure_site has
    # its own atomic block and never raises).
    stored_site = ensure_site(admin_id, raw_site, request.user)
    date_disp = date.strftime('%d %b %Y')

    with db_tx.atomic():
        txns = _row_txns(lock=True)
        by_cat = {c: [] for c in DAY_ROW_CATEGORIES}
        for t in txns:
            by_cat[_day_row_cat(t.expense_category)].append(t)

        ops, problems = [], []
        for c in DAY_ROW_CATEGORIES:
            if new_vals[c] == orig_vals[c]:
                continue
            recs = by_cat[c]
            current = sum((t.amount for t in recs), Decimal('0'))
            label = DAY_ROW_LABELS[c]
            if len(recs) > 1:
                problems.append(
                    f'{label} has {len(recs)} separate entries on {date_disp} '
                    f'(total ₹{current}). They were not changed.')
            elif current != orig_vals[c]:
                problems.append(
                    f'{label} is already ₹{current} on {date_disp} for this site. '
                    f'Edit that date\'s row instead (reload if you don\'t see it).')
            else:
                ops.append((c, recs[0] if recs else None, new_vals[c]))
        if problems:
            return JsonResponse({'success': False, 'message': '\n'.join(problems)}, status=409)

        if not ops and not remarks_changed:
            return JsonResponse({'success': True, 'day': _day_row_json(_build_day_row(date, txns))})
        if not txns and not any(new for _c, _r, new in ops if new > 0):
            return JsonResponse({'success': False,
                                 'message': 'Please enter an amount in one of the category columns.'},
                                status=400)

        for c, rec, new in ops:
            if rec is not None and new == 0:
                rec.delete()
            elif rec is not None:
                rec.amount = new
                rec.modified_by = request.user
                rec.save(update_fields=['amount', 'modified_by', 'updated_at'])
            elif new > 0:
                Transaction.objects.create(
                    user=request.user, type='expense', expense_category=c,
                    amount=new, date=date, location_site=stored_site,
                    description=create_desc, payment_mode='',
                    admin_id=admin_id, created_by=request.user,
                    modified_by=request.user,
                )

        remaining = _row_txns()
        if remarks_changed:
            for t in remaining:
                if (t.description or '') != stored_remarks:
                    t.description = stored_remarks
                    t.modified_by = request.user
                    t.save(update_fields=['description', 'modified_by', 'updated_at'])

    return JsonResponse({'success': True, 'day': _day_row_json(_build_day_row(date, remaining))})


def _expense_to_dict(t):
    return {
        'id': t.pk,
        'date': t.date.isoformat() if t.date else '',
        'date_display': t.date.strftime('%d %b, %Y') if t.date else '',
        'amount': str(t.amount),
        'amount_display': '{:,.2f}'.format(float(t.amount)),
        'category': t.category.name if t.category else 'General',
        'category_id': t.category_id,
        # Fixed-choice category for the site-detail panel (Income/Expense
        # restructure). Stored on the row as a code ('food', 'fuel', …);
        # the display label is resolved via Transaction.get_expense_category_display().
        'expense_category':         getattr(t, 'expense_category', '') or '',
        'expense_category_display': t.get_expense_category_display() if getattr(t, 'expense_category', '') else '',
        'expense_type': t.purpose or '',
        'location': t.location_site or '',
        'payment_by': t.payment_by or '',
        'payment_to': t.vendor or '',
        'payment_mode': t.payment_mode or '',
        'income_source': t.income_source or '',
        'description': t.description or '',
        'edit_url': f'/expenses/{t.pk}/edit/',
        'delete_url': f'/expenses/{t.pk}/delete/',
    }

FILTER_PARAM_KEYS = (
    'date', 'month', 'from_date', 'to_date',
    'site', 'income_source', 'category', 'search', 'account',
)


def _clean_multi(request, key):
    """Read a multi-value querystring param. Accepts ?key=X&key=Y (native
    <select multiple>) and also ?key=X,Y (comma-separated). Empty entries
    stripped. Returns a list of non-empty strings."""
    raw = request.GET.getlist(key)
    out = []
    for item in raw:
        if item is None:
            continue
        for part in str(item).split(','):
            p = part.strip()
            if p:
                out.append(p)
    # Dedup preserving order (case-insensitive for string-name filters).
    seen = set()
    dedup = []
    for x in out:
        k = x.lower()
        if k in seen:
            continue
        seen.add(k)
        dedup.append(x)
    return dedup


def _parse_iso_date(raw):
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return datetime.date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def _apply_expense_filters(request, admin_id, all_cycles=False):
    """
    Parse the Expense page's querystring filters and apply them to a
    Transaction queryset. Returns (qs, filters, has_explicit_filter,
    exact_date, month, today_default_active).

    Multi-value filters (site / category / account / income_source): read
    with getlist so ?site=A&site=B applies OR-within-field. AND across
    fields (chained .filter calls).

    Date precedence: from_date/to_date range takes precedence over the
    month picker. If either is set, month is ignored.

    Rule: if the user has set ANY filter param, honour it verbatim. If not
    (fresh landing on /expenses/), narrow to today's active sites — a soft
    default the moment any filter is touched.
    """
    qs = (
        Transaction.objects
        .filter(admin_id=admin_id, type='expense')
        .select_related('category', 'branch')
    )

    cat_ids        = _clean_multi(request, 'category')
    accounts       = _clean_multi(request, 'account')
    income_sources = _clean_multi(request, 'income_source')
    sites          = _clean_multi(request, 'site')

    month     = (request.GET.get('month') or '').strip()
    search    = (request.GET.get('search') or '').strip()
    from_date = _parse_iso_date(request.GET.get('from_date'))
    to_date   = _parse_iso_date(request.GET.get('to_date'))

    # The Month Year picker is a calendar-month shortcut: it fills From/To
    # only when the user has not typed those directly. From = 1st of month,
    # To = last day of month (clamped to today IST for the current month).
    if not (from_date or to_date) and month:
        _first = _parse_iso_date(f'{month}-01')
        if _first:
            from_date = _first
            if _first.month == 12:
                to_date = datetime.date(_first.year + 1, 1, 1) - datetime.timedelta(days=1)
            else:
                to_date = datetime.date(_first.year, _first.month + 1, 1) - datetime.timedelta(days=1)

    # from/to takes precedence over month.
    if from_date or to_date:
        month = ''

    # Clamp future dates to today (IST). Typed values can bypass the picker.
    _today_cap = today_ist()
    if from_date and from_date > _today_cap:
        from_date = _today_cap
    if to_date and to_date > _today_cap:
        to_date = _today_cap

    # Invalid range (to < from) — ignore both and surface an error via filters.
    date_range_error = ''
    if from_date and to_date and to_date < from_date:
        date_range_error = 'To date is before From date — date range ignored.'
        from_date = None
        to_date = None

    has_explicit_filter = any((
        cat_ids, accounts, income_sources, sites,
        month, search, from_date, to_date,
        (request.GET.get('date') or '').strip(),
    ))

    exact_date = _parse_iso_date(request.GET.get('date'))
    # Clamp ?date=YYYY-MM-DD (rare, typed) to today as well.
    if exact_date and exact_date > _today_cap:
        exact_date = _today_cap

    # Default date window = current month (1st of month → today IST) when no
    # date params were supplied at all. The user can then pick any past range.
    if not (exact_date or from_date or to_date):
        from_date = _today_cap.replace(day=1)
        to_date = _today_cap

    # Fallback: when nothing above set a window, use the current calendar
    # month (1st → today IST). cycle_start / cycle_end are kept as names
    # for template back-compat but they now hold a calendar range.
    if exact_date:
        cycle_start = cycle_end = exact_date
    elif from_date and to_date:
        cycle_start, cycle_end = from_date, to_date
    elif from_date:
        cycle_start, cycle_end = from_date, _today_cap
    elif to_date:
        cycle_start, cycle_end = _today_cap.replace(day=1), to_date
    else:
        cycle_start = _today_cap.replace(day=1)
        cycle_end   = _today_cap
    cycle_label = _cycle_label(cycle_start, cycle_end)
    cycle_scope_active = False

    if cat_ids:
        qs = qs.filter(category_id__in=cat_ids)

    if exact_date:
        qs = qs.filter(date=exact_date)
    elif from_date or to_date:
        if from_date:
            qs = qs.filter(date__gte=from_date)
        if to_date:
            qs = qs.filter(date__lte=to_date)
    else:
        if not all_cycles:
            qs = qs.filter(date__gte=cycle_start, date__lte=cycle_end)
        cycle_scope_active = True

    # Legacy alias — the template gates the banner on `today_default_active`.
    # It now means "cycle scope is in effect" (fresh landing or explicit
    # cycle pick). Renamed in-context below without breaking the template.
    today_default_active = cycle_scope_active

    if search:
        qs = qs.filter(
            Q(description__icontains=search) | Q(vendor__icontains=search) | Q(reference__icontains=search)
        )

    if accounts:
        aq = Q()
        for a in accounts:
            aq |= Q(payment_mode__iexact=a)
        qs = qs.filter(aq)

    if income_sources:
        sq = Q()
        for s in income_sources:
            sq |= Q(income_source__iexact=s)
        qs = qs.filter(sq)

    if sites:
        from finance.services.site_resolver import get_resolver
        _site_resolver = get_resolver(admin_id)
        sq = Q()
        for s in sites:
            if s == 'UNASSIGNED':
                sq |= Q(location_site__isnull=True) | Q(location_site='')
            else:
                # The site's own rows plus rows recorded against its machines.
                for alias in _site_resolver.aliases(s):
                    sq |= Q(location_site__iexact=alias)
        qs = qs.filter(sq)

    filters = {
        # Multi-value lists — template iterates these for `selected` state.
        'categories':    cat_ids,
        'accounts':      accounts,
        'income_sources': income_sources,
        'sites':         sites,
        # Scalars.
        'month':         month,
        'search':        search,
        'from_date':     from_date.isoformat() if from_date else '',
        'to_date':       to_date.isoformat() if to_date else '',
        'date':          exact_date.isoformat() if exact_date else '',
        'date_range_error': date_range_error,
        'cycle':         f"{cycle_start.isoformat()}_{cycle_end.isoformat()}",
        # Back-compat scalar aliases — legacy template bits still read these
        # (e.g. the Grouped-by-Site "no expenses for {{ filters.date }}"
        # empty-state copy). First selected value if present, else ''.
        'category':      cat_ids[0] if cat_ids else '',
        'account':       accounts[0] if accounts else '',
        'income_source': income_sources[0] if income_sources else '',
        'site':          sites[0] if sites else '',
    }
    return (qs, filters, has_explicit_filter, exact_date, month,
            today_default_active, cycle_start, cycle_end, cycle_label)


def _all_site_options(admin_id):
    """Canonical site names for the Expense filter dropdown.

    Drawn from projects.Site ∪ Attendance-used sites via
    projects.utils.sites_for_admin — legacy Transaction.location_site
    orphans are deliberately excluded. Returned as [{'name': <display>}]
    sorted A→Z (already deduped case-insensitively by the helper).
    """
    from projects.utils import sites_for_admin
    return [{'name': n} for n in sites_for_admin(admin_id)]


@login_required
def transaction_list(request):
    admin_id = get_admin_id(request.user)
    (qs, filters, has_explicit_filter, exact_date, month,
     today_default_active, cycle_start, cycle_end, cycle_label) = \
        _apply_expense_filters(request, admin_id)

    # This-cycle split — salary vs non-salary. The cycle window is
    # already applied to `qs`; split by the AUTO-SAL marker prefix.
    # Both querysets are ALSO consumed downstream (site cards / inline
    # list uses `non_salary_qs` via non_salary_display_qs), so keep them
    # as querysets and derive the aggregate from the same query.
    salary_qs     = qs.filter(reference__startswith=AUTO_SAL_PREFIX)
    non_salary_qs = exclude_salary_rows(qs)
    total_non_salary_expense = non_salary_qs.aggregate(t=Sum('amount'))['t'] or 0

    # Site cards + tiles follow the main From/To range (defaulted to the
    # current month). Opening = all history before `from_date`, so switching
    # the range updates the whole card set consistently.
    from finance.services.site_cards import (
        build_range_site_ledger, worked_sites_for_range,
    )
    _range_start = _parse_iso_date(filters.get('from_date')) or cycle_start
    _range_end = _parse_iso_date(filters.get('to_date')) or cycle_end
    _exact_iso = filters.get('date')
    if _exact_iso:
        _ex = _parse_iso_date(_exact_iso)
        if _ex:
            _range_start = _range_end = _ex
    ledger = build_range_site_ledger(admin_id, _range_start, _range_end)
    total_salary_expense = 0.0

    # Total Expenses = non-salary Transactions + true cycle salary accrual,
    # shown with both parts labelled. The salary part is informational: no
    # site card or balance includes it.
    total_expense = float(total_non_salary_expense or 0) + total_salary_expense

    balance_combos = _balance_by_combo_expense(request.user)
    # Keyed by lower-case (source, account) so lookup is case-insensitive.
    combo_map = {(c['source'].lower(), c['account'].lower()): c for c in balance_combos}

    # Defensive fetch: if migration 0008 (expense_category) hasn't been
    # applied on this DB yet, the default `list(qs[:200])` would 500 because
    # the SELECT includes a column that doesn't exist. Falling back to a
    # deferred fetch + a stubbed value in __dict__ prevents the template
    # from triggering a lazy load that would also fail.
    # The site cards + inline list explicitly EXCLUDE salary rows — those
    # get a dedicated panel (`salary_panel`). Auto-salary transactions are
    # a per-day payroll shadow of Attendance, not something the admin edits
    # inline like a food / diesel receipt.
    non_salary_display_qs = non_salary_qs
    try:
        transactions_list = list(non_salary_display_qs[:200])
    except Exception:
        transactions_list = list(non_salary_display_qs.defer('expense_category')[:200])
        for _t in transactions_list:
            _t.__dict__['expense_category'] = ''

    for t in transactions_list:
        src = (t.income_source or '').strip().lower()
        acc = (t.payment_mode or '').strip().lower()
        t.combo_data = combo_map.get((src, acc)) if (src and acc) else None

    # ── Serialize to JSON for client-side JS rendering ──
    _mode_display = dict(Transaction.PAYMENT_MODE)
    transactions_json = json.dumps([{
        'id':          t.pk,
        'date':        t.date.isoformat() if t.date else '',
        'type':        t.type,
        'desc':        t.description or '',
        'amount':      float(t.amount),
        'catId':       t.category_id,
        'catName':     t.category.name if t.category else 'General',
        'catColor':    t.category.color if t.category else '#94a3b8',
        'branchId':    t.branch_id,
        'branchName':  t.branch.name if t.branch else '',
        'mode':        _mode_display.get(t.payment_mode, t.payment_mode or ''),
        'account':     t.payment_mode or '',
        'vendor':      t.vendor or '',
        'ref':         t.reference or '',
        'incomeSource': t.income_source or '',
    } for t in transactions_list])

    # Compute the site-name seed list for the site cards. Rules:
    #   * today_default_active (fresh landing, no filters) → today's active
    #     Attendance/WorkLog sites only, plus Projects.Site master + legacy
    #     Transaction distincts (the helper always includes those).
    #   * Explicit site filter → just that one site.
    #   * Any other filter → full union across Projects/Attendance/Transaction.
    from finance.services.site_cards import has_unassigned_transactions
    selected_sites = [s for s in filters.get('sites') or [] if s != 'UNASSIGNED']
    # Only sites really WORKED (attendance present/half_day) in the range show.
    _worked = worked_sites_for_range(admin_id, _range_start, _range_end)
    if selected_sites:
        _wanted = {s.lower() for s in selected_sites}
        seed_site_names = [n for n in _worked if n.lower() in _wanted]
    else:
        seed_site_names = _worked

    # Group the filtered transactions by Account (legacy) and Site (new
    # site-based card view). Card rows cover every cycle (unless a date
    # filter is set) so the card's cycle dropdown can show any of them.
    accounts_grouped = _group_expenses_by_account(transactions_list)
    card_rows_qs = exclude_salary_rows(
        _apply_expense_filters(request, admin_id, all_cycles=True)[0])
    try:
        card_txns = list(card_rows_qs)
    except Exception:
        card_txns = list(card_rows_qs.defer('expense_category'))
        for _t in card_txns:
            _t.__dict__['expense_category'] = ''

    _exact = _parse_iso_date(filters.get('date'))
    _from = _parse_iso_date(filters.get('from_date'))
    _to = _parse_iso_date(filters.get('to_date'))
    _month = filters.get('month') or ''

    def _income_date_filter(d):
        if _exact:
            return d == _exact
        if _from or _to:
            return (not _from or d >= _from) and (not _to or d <= _to)
        return not _month or cycle_start <= d <= cycle_end

    sites_grouped = _group_expenses_by_site(
        card_txns, request.user, seed_names=seed_site_names,
        income_date_filter=_income_date_filter,
    )

    # Card figures + card set come from the SAME helper /income/ uses
    # (finance.services.site_cards.build_site_cards). The grouping above
    # only supplies each card's row lists.
    from finance.services.site_cards import build_site_cards, site_key as _sk
    _site_filter = filters.get('sites') or []
    # Worked-sites-only rule: regardless of other finance activity, only
    # sites with real attendance in the range render as cards.
    _worked_keys = {_sk(n) for n in seed_site_names if n}
    if _site_filter:
        _picked = {('' if s == 'UNASSIGNED' else _sk(s)) for s in _site_filter}
        _restrict = _worked_keys & _picked if _worked_keys else _picked
    else:
        _restrict = _worked_keys
    sites_grouped = build_site_cards(
        admin_id, _range_start, _range_end,
        seed_names=seed_site_names,
        row_groups=sites_grouped,
        restrict_keys=_restrict,
        ledger=ledger,
    )
    has_unassigned = has_unassigned_transactions(admin_id, txn_type='expense')

    # Site dropdown — full universe of sites the tenant has ever used, so
    # the filter never looks broken.
    site_options = _all_site_options(admin_id)

    # Unique Credit From / Credit To values across this tenant's expense
    # rows — feeds the inline-edit dropdowns (datalists) in the site detail
    # panel. No model fields added; we just surface what's already stored.
    payment_by_options = list(
        Transaction.objects.filter(admin_id=admin_id, type='expense')
        .exclude(payment_by__isnull=True).exclude(payment_by='')
        .values_list('payment_by', flat=True).distinct().order_by('payment_by')
    )
    vendor_options = list(
        Transaction.objects.filter(admin_id=admin_id, type='expense')
        .exclude(vendor__isnull=True).exclude(vendor='')
        .values_list('vendor', flat=True).distinct().order_by('vendor')
    )

    # Structured option lists for the checkbox-dropdown widget (Account,
    # Source, Category, Site). Each entry is {value, display}. Site adds an
    # optional "Unassigned" bucket when legacy null-location rows exist.
    _cat_qs = Category.objects.filter(admin_id=admin_id, type='expense')
    _acct_names = list(
        Source.objects.filter(admin_id=admin_id, type='account').values_list('name', flat=True)
    )
    _src_names = list(
        Source.objects.filter(admin_id=admin_id, type='income').values_list('name', flat=True)
    )
    account_options  = [{'value': n, 'display': n} for n in _acct_names if n]
    source_options   = [{'value': n, 'display': n} for n in _src_names if n]
    category_options = [{'value': str(c.pk), 'display': c.name} for c in _cat_qs]
    # Site filter dropdown labels — show "CLIENT / SITE" but submit by site_name.
    from projects.utils import client_site_label as _cs_label
    site_ms_options  = [
        {'value': s['name'], 'display': _cs_label(admin_id, s['name']) or s['name']}
        for s in site_options
    ]
    if has_unassigned:
        site_ms_options.append({'value': 'UNASSIGNED', 'display': '— Unassigned —'})

    # Salary panel — kept callable but empty in range mode (salary is
    # reference-only and lives on Attendance Register > Salary now).
    salary_panel = []

    # Available cycles for the top filter dropdown AND every per-card
    # cycle picker (they share the same list).
    available_cycles = _available_cycles(n=8)
    active_cycle_key = f"{_range_start.isoformat()}_{_range_end.isoformat()}"
    current_cycle_month_key = get_salary_cycle(today_ist())['month_key']

    # Human label for the active From/To range — shown in the "THIS CYCLE"
    # tile and the info banner instead of a fixed salary-cycle label.
    _range_label = _cycle_label(_range_start, _range_end)

    # Month-Year selector value: 'YYYY-MM' if the active range covers a
    # whole calendar month, or a current-month-to-date window. Empty when
    # the range is custom — the template then renders "Custom".
    selected_month = _selected_month_for_range(_range_start, _range_end)

    # No carry-forward on this page: cards show Credit / Debit / Balance
    # for the selected range only. The shared ledger helper keeps Opening
    # populated for other consumers; we zero it here and recompute Balance
    # as Credit - Debit so every card figure lives inside the range.
    from decimal import Decimal as _Dec
    from finance.services.card_groups import group_card_rows as _empty_grp
    for _g in sites_grouped:
        _g['opening'] = _Dec('0')
        _g['balance'] = (_g.get('credit') or _Dec('0')) - (_g.get('debit') or _Dec('0'))
        # Every card shows an Additional row, even one built without rows
        # (ledger-only cards such as "Other entries").
        if not _g.get('additional'):
            _g['additional'] = _empty_grp()['additional']

    # Date-picker bounds for inline Add Row, Edit and the Add Expense modal.
    # min = range start; max = min(range end, today IST); default = today
    # if today falls inside the selected range, otherwise the range start.
    _today_date = today_ist()
    date_min_iso = _range_start.isoformat()
    _max_date = _range_end if _range_end <= _today_date else _today_date
    date_max_iso = _max_date.isoformat()
    if _range_start <= _today_date <= _max_date:
        date_default_iso = _today_date.isoformat()
    else:
        date_default_iso = date_min_iso

    return render(request, 'finance/list.html', {
        'transactions':        transactions_list,
        'transactions_json':   transactions_json,
        'accounts_grouped':    accounts_grouped,
        'sites_grouped':       sites_grouped,
        'total_expense':       total_expense,
        # Range-scoped totals (top "This Cycle" tile reads these now).
        'total_salary_expense':     total_salary_expense,
        'total_non_salary_expense': total_non_salary_expense,
        'cycle_start':          _range_start,
        'cycle_end':            _range_end,
        'cycle_label':          _range_label,
        'range_start':          _range_start,
        'range_end':            _range_end,
        'range_label':          _range_label,
        'active_cycle_key':     active_cycle_key,
        'available_cycles':     available_cycles,
        # Month-Year selector value — empty means "Custom".
        'selected_month':       selected_month,
        'today_ist_month':      today_ist().strftime('%Y-%m'),
        'salary_panel':         salary_panel,
        'categories':          Category.objects.filter(admin_id=admin_id, type='expense'),
        'filters':               filters,
        'site_options':          site_options,
        'has_unassigned':        has_unassigned,
        'today_default_active':  today_default_active,
        'is_date_scoped':        bool(exact_date),
        'today_ist_iso':         timezone.localdate().isoformat(),
        'date_min_iso':          date_min_iso,
        'date_max_iso':          date_max_iso,
        'date_default_iso':      date_default_iso,
        # Date Additional entries are saved under (display only: the server
        # recomputes it from the posted range).
        'additional_date_iso':   date_max_iso,
        'location_sites_json':  _location_sites_json(request.user),
        'income_sources_json':  _shared_sources_json(request.user),
        'accounts_json':        _shared_accounts_json(request.user),
        # JSON-encoded selected values (legacy — no longer read by the
        # checkbox-dropdown widget, kept in case any embedded JS still needs them).
        'selected_accounts_json':       json.dumps(filters.get('accounts') or []),
        'selected_income_sources_json': json.dumps(filters.get('income_sources') or []),
        # Widget option lists + selected values (for _multiselect.html).
        'account_options':         account_options,
        'source_options':          source_options,
        'category_options':        category_options,
        'site_ms_options':         site_ms_options,
        'selected_accounts':       filters.get('accounts') or [],
        'selected_income_sources': filters.get('income_sources') or [],
        'selected_categories':     filters.get('categories') or [],
        'selected_sites':          filters.get('sites') or [],
        'balance_data':         balance_combos,
        # Per-card default selection — matches the page-level active cycle
        # so cards land showing the same window as the top summary. Value
        # is the cycle's END month key ('YYYY-MM'), stored in the option
        # `value` and matched against `data-monthly` bucket keys by JS.
        # Legacy variable name kept for template compatibility.
        'current_month':        current_cycle_month_key,
        # Unique values for the inline-edit Credit From / Credit To dropdowns.
        'payment_by_options':   payment_by_options,
        'vendor_options':       vendor_options,
    })

@login_required
def add_transaction(request):
    # Default any GET hit on /expenses/add/ back to the list page (modal-only flow).
    if request.method != 'POST':
        return redirect('expenses:list')

    # Force the type to expense regardless of what the client sent.
    post_data = request.POST.copy()
    post_data['type'] = 'expense'

    form = TransactionForm(request.user, post_data)
    ajax = _is_ajax(request)

    if form.is_valid():
        t = form.save(commit=False)
        t.user     = request.user
        t.type     = 'expense'
        t.admin_id = get_admin_id(request.user)
        # Web add: site must be a real projects.Site for this tenant. The
        # raw value is normalised (strips "CLIENT / " labels and "(No Site)"
        # literals) before lookup; a mismatch is rejected rather than
        # auto-created, which is how junk sites used to enter the system.
        from finance.services.site_cards import (
            normalize_site_input, resolve_real_site_name,
        )
        raw_site = t.location_site
        canonical = resolve_real_site_name(t.admin_id, raw_site)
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
            return redirect('expenses:list')
        t.location_site = canonical
        t.save()
        if ajax:
            d = _expense_to_dict(t)
            d['combo'] = _expense_combo_data(t, request.user)
            return JsonResponse({'success': True, 'expense': d})
        messages.success(request, "Expense recorded.")
        return redirect('expenses:list')

    if ajax:
        errors = {f: [str(e) for e in errs] for f, errs in form.errors.items()}
        first_error = next(iter(errors.values()), ['Invalid data.'])[0]
        return JsonResponse({'success': False, 'errors': errors, 'message': first_error}, status=400)

    # Non-AJAX fallback: still keep user on the list page; surface the error in flash.
    messages.error(request, "Could not save expense. Please try again.")
    return redirect('expenses:list')

@login_required
def edit_transaction(request, pk):
    t = get_object_or_404(Transaction, pk=pk, admin_id=get_admin_id(request.user))

    # Modal-only flow: any GET hit on /expenses/<pk>/edit/ bounces to the list.
    if request.method != 'POST':
        return redirect('expenses:list')

    post_data = request.POST.copy()
    post_data['type'] = 'expense'

    _old_desc = t.description   # form validation mutates the instance
    form = TransactionForm(request.user, post_data, instance=t)
    ajax = _is_ajax(request)

    if form.is_valid():
        obj = form.save(commit=False)
        obj.user     = request.user
        obj.type     = 'expense'
        obj.admin_id = get_admin_id(request.user)
        from finance.services.additional_rows import keep_marker
        obj.description = keep_marker(_old_desc, obj.description, 300)
        from finance.services.site_cards import (
            normalize_site_input, resolve_real_site_name,
        )
        raw_site = obj.location_site
        canonical = resolve_real_site_name(obj.admin_id, raw_site)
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
            return redirect('expenses:list')
        obj.location_site = canonical
        obj.save()
        if ajax:
            d = _expense_to_dict(obj)
            d['combo'] = _expense_combo_data(obj, request.user)
            return JsonResponse({'success': True, 'expense': d})
        messages.success(request, "Expense updated.")
        return redirect('expenses:list')

    if ajax:
        errors = {f: [str(e) for e in errs] for f, errs in form.errors.items()}
        first_error = next(iter(errors.values()), ['Invalid data.'])[0]
        return JsonResponse({'success': False, 'errors': errors, 'message': first_error}, status=400)

    messages.error(request, "Could not update expense. Please try again.")
    return redirect('expenses:list')

@login_required
def delete_transaction(request, pk):
    t = get_object_or_404(Transaction, pk=pk, admin_id=get_admin_id(request.user))
    if request.method == 'POST':
        t.delete()
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': True})
        messages.success(request, "Deleted.")
    return redirect('expenses:list')


@login_required
def update_expense_entry(request, pk):
    """Per-entry update for the Expense Manager card entries popup.
    Updates only amount, expense_category and description on one Transaction
    row — never touches site, date, type or salary flags."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': 'POST required'}, status=405)
    t = get_object_or_404(
        Transaction, pk=pk, admin_id=get_admin_id(request.user), type='expense'
    )
    from decimal import Decimal as _D, InvalidOperation
    try:
        amount = _D((request.POST.get('amount') or '').strip())
        if amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError):
        return JsonResponse({'success': False, 'message': 'Invalid amount.'}, status=400)
    cat = (request.POST.get('expense_category') or '').strip().lower()[:20]
    remarks = (request.POST.get('description') or '').strip()[:500]
    # An Additional entry stays one: re-attach the marker the popup hides.
    from finance.services.additional_rows import keep_marker
    remarks = keep_marker(t.description, remarks, 300)
    t.amount = amount
    if cat:
        t.expense_category = cat
    t.description = remarks
    t.save(update_fields=['amount', 'expense_category', 'description'])
    return JsonResponse({'success': True})


@login_required
def delete_expenses_by_sites(request):
    """Bulk-delete every expense Transaction whose location_site matches
    one of the site names in `sites[]` (case-insensitive). Scope is
    strictly the current admin tenant — never touches Projects.Site or
    AttendanceRecord rows. POST only, atomic, returns per-site counts."""
    from django.views.decorators.http import require_POST as _require_POST  # local import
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
        "DEBUG delete_expenses_by_sites: admin_id=%r raw_body=%r POST=%r parsed_sites=%r",
        admin_id, request.body[:500], dict(request.POST.lists()), site_names,
    )

    # Case-insensitive OR across site names, scoped to this admin + expenses.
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

    base_qs = Transaction.objects.filter(admin_id=admin_id, type='expense').filter(site_q)
    # Scope to the From/To window that's on screen (if sent). Clamp future
    # endpoints to today (IST) and reject obviously-invalid ranges so a bulk
    # delete never acts beyond what the user is looking at.
    _bd_from = _parse_iso_date(request.POST.get('from_date'))
    _bd_to = _parse_iso_date(request.POST.get('to_date'))
    _bd_today = today_ist()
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
        # Count per-site FIRST (for the response), then delete in one shot.
        for name in site_names:
            deleted_by_site[name] = base_qs.filter(location_site__iexact=name).count()
        pre_delete_total = base_qs.count()  # TODO remove debug logging after delete flow verified
        deleted_count, _ = base_qs.delete()

        # Hide the site from Expense Manager view for this admin, whether or
        # not any rows actually got deleted. Projects/Attendance untouched.
        for name in site_names:
            stripped = name.strip()
            if not stripped:
                continue
            _, created = ModuleHiddenSite.objects.get_or_create(
                admin_id=admin_id,
                module='expense',
                site_name=stripped,
                defaults={'hidden_by': request.user if request.user.is_authenticated else None},
            )
            hidden_site_names.append(stripped)

    _log.info(
        "Bulk expense delete: admin_id=%s sites=%s pre_count=%s deleted=%s per_site=%s hidden=%s",
        admin_id, site_names, pre_delete_total, deleted_count, deleted_by_site, hidden_site_names,
    )

    return JsonResponse({
        'success': True,
        'deleted_row_count':  deleted_count,
        'hidden_site_count':  len(hidden_site_names),
        'hidden_site_names':  hidden_site_names,
        'deleted_by_site':    deleted_by_site,
        # Back-compat alias for older JS callers still on this key.
        'deleted_count': deleted_count,
    })


@login_required
def debug_site_match(request):
    """Diagnostic-only endpoint. For each card-list site name reports how
    many Transaction rows this admin actually owns under that name (exact,
    iexact, icontains) plus up to 3 similar samples from the raw distinct
    location_site set. Gated by ?debug=1 AND admin-scope so it can be
    reached in production without polluting the URL surface.

    TODO remove after delete-flow verified.
    """
    if request.GET.get('debug') != '1':
        return JsonResponse({'error': 'not enabled'}, status=404)

    admin_id = get_admin_id(request.user)
    if not admin_id:
        return JsonResponse({'error': 'no admin scope'}, status=403)

    from finance.services.site_cards import get_active_site_names
    card_names = get_active_site_names(admin_id, restrict_today=False)

    raw_qs = Transaction.objects.filter(admin_id=admin_id, type='expense')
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

    # Sanity — first 3 raw rows: are admin_id + type as expected?
    top_rows = list(raw_qs.order_by('-created_at').values(
        'id', 'admin_id', 'type', 'location_site', 'amount', 'date',
    )[:3])

    return JsonResponse({
        'admin_id_in_scope':       admin_id,
        'total_transaction_rows':  Transaction.objects.filter(admin_id=admin_id).count(),
        'total_expense_rows':      raw_qs.count(),
        'distinct_location_sites_stored': distinct_stored,
        'card_names_from_union':   card_names,
        'per_card_match_counts':   per_card,
        'top_3_expense_rows':      top_rows,
    }, json_dumps_params={'indent': 2})

# ═══════════════════════════════════════════════════════════════════════
# Export — PDF + Excel. Both reuse `_apply_expense_filters` so the report
# reflects the exact filter state the user has on screen (querystring is
# forwarded from the Download links).
# ═══════════════════════════════════════════════════════════════════════
EXPORT_CATEGORIES = ['food', 'room', 'diesel', 'travel', 'ticket', 'other']
EXPORT_CATEGORY_LABELS = {
    'food':   'Food',
    'room':   'Room',
    'diesel': 'Diesel',
    'travel': 'Travel',
    'ticket': 'Ticket',
    'other':  'Misc/Others',
}


def _filter_summary(filters):
    def _join(v):
        return ', '.join(v) if isinstance(v, (list, tuple)) else str(v)
    parts = []
    if filters.get('period_label'):  parts.append(f"Period={filters['period_label']}")
    if filters.get('date'):          parts.append(f"Date={filters['date']}")
    if filters.get('from_date') or filters.get('to_date'):
        parts.append(f"Range={filters.get('from_date') or '…'}→{filters.get('to_date') or '…'}")
    if filters.get('sites'):         parts.append(f"Site={_join(filters['sites'])}")
    if filters.get('income_sources'): parts.append(f"Source={_join(filters['income_sources'])}")
    if filters.get('accounts'):      parts.append(f"Account={_join(filters['accounts'])}")
    if filters.get('categories'):    parts.append(f"Category={_join(filters['categories'])}")
    if filters.get('search'):        parts.append(f"Search={filters['search']}")
    return ' | '.join(parts) if parts else 'None'


def _row_category_amounts(t):
    """Return dict {food, room, diesel, travel, ticket, other} — amount in
    the row's expense_category slot, 0 elsewhere. Diesel absorbs 'fuel';
    an unset category falls into 'other' so nothing goes missing."""
    cat = (getattr(t, 'expense_category', '') or '').strip().lower()
    if cat == 'fuel':
        cat = 'diesel'
    if cat not in EXPORT_CATEGORIES:
        cat = 'other'
    amt = float(t.amount or 0)
    return {c: (amt if c == cat else 0.0) for c in EXPORT_CATEGORIES}


def _export_data(request):
    """What the PDF and Excel exports print, built to match the screen: the
    filtered non-salary rows per site, and separately the counted-once salary
    as one reference line per site and cycle.

    Salary is never part of a site's debit, balance or the totals. It follows
    the date window and the site filter. It has no category, account, source
    or description, so those filters leave it out. With only the cycle (and
    optionally sites) selected, Opening and Credit come from the same ledger
    as the site cards.

    Returns (filters, sites, totals, salary_ref).
    """
    from decimal import Decimal as _D
    from finance.services.salary_ledger import salary_lines
    from finance.services.site_cards import (
        OTHER_ENTRIES_LABEL, build_site_ledger, site_key,
    )
    from income.models import Income

    admin_id = get_admin_id(request.user)
    result = _apply_expense_filters(request, admin_id)
    qs, filters = exclude_salary_rows(result[0]), result[1]
    cycle_start, cycle_end = result[6], result[7]

    exact = _parse_iso_date(filters['date'])
    from_date = _parse_iso_date(filters['from_date'])
    to_date = _parse_iso_date(filters['to_date'])
    # A picked month is already the active cycle (_apply_expense_filters).
    start, end = cycle_start, cycle_end
    if exact:
        start = end = exact
    elif from_date or to_date:
        start, end = from_date, to_date
    cycle_scope = not (exact or from_date or to_date)
    if cycle_scope:
        filters['period_label'] = _cycle_period_label(start, end)
    plain = not any(filters[k] for k in
                    ('categories', 'accounts', 'income_sources', 'search'))
    wanted = {('' if s == 'UNASSIGNED' else site_key(s))
              for s in filters['sites']} or None

    try:
        rows = list(qs.order_by('location_site', 'date'))
    except Exception:
        rows = list(qs.defer('expense_category').order_by('location_site', 'date'))
        for _t in rows:
            _t.__dict__.setdefault('expense_category', '')

    # Salary (reference) lines removed from Expense downloads (2026-12).
    # Salary totals live on the Attendance Register > Salary tab only.
    salary_ref = []

    sites = {}

    from finance.services.site_resolver import get_resolver
    _resolver = get_resolver(admin_id)

    def _group(raw):
        # Real sites only: machine rows group under their parent site.
        key = _resolver.key(raw)
        g = sites.get(key)
        if g is None:
            g = sites[key] = {
                'site': _resolver.name(raw) if key else OTHER_ENTRIES_LABEL,
                'rows': [], 'opening': _D('0'), 'credit': _D('0'),
                'debit': _D('0'),
                # [ADDITIONAL] entries: kept out of 'rows', printed as one
                # last "Additional" row per site.
                'add_txns': [], 'add_incomes': [],
            }
        return g

    from finance.services.additional_rows import (
        ADDITIONAL_MARKER, is_additional as _is_add, strip_marker as _strip,
    )
    for t in rows:
        g = _group(t.location_site)
        if _is_add(t.description):
            g['add_txns'].append(t)
        else:
            g['rows'].append(t)
        g['debit'] += t.amount or _D('0')

    # Additional incomes (credit side of the Additional row) in the window.
    _rs0 = start or cycle_start
    _re0 = end or cycle_end
    try:
        from finance.services.salary_ledger import exclude_salary_incomes
        _add_inc = exclude_salary_incomes(
            Income.objects.filter(admin_id=admin_id, date__gte=_rs0, date__lte=_re0,
                                  remarks__startswith=ADDITIONAL_MARKER)
            .only('amount', 'location_site', 'date', 'from_account',
                  'to_account', 'remarks', 'is_salary')
        )
        for _i in _add_inc:
            if not _is_add(_i.remarks):
                continue
            if wanted is not None and _resolver.key(_i.location_site) not in wanted:
                continue
            _group(_i.location_site)['add_incomes'].append(_i)
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "_export_data: additional incomes failed admin=%s", admin_id)

    # Range-based ledger — opening (history before From) and credit (in range).
    # Replaces the cycle-only / credit-only legacy branches so downloads match
    # what the site cards render for any From/To the user picked.
    from finance.services.site_cards import build_range_site_ledger
    _rs = start or cycle_start
    _re = end or cycle_end
    rledger = build_range_site_ledger(admin_id, _rs, _re)
    for field in ('opening', 'credit'):
        for key, amount in rledger[field].items():
            if amount and (wanted is None or key in wanted):
                _group(rledger['display'].get(key) or key)[field] = amount

    def _join_distinct(values):
        out = []
        for v in values:
            v = (v or '').strip()
            if v and v not in out:
                out.append(v)
        return ', '.join(out)

    for g in sites.values():
        g['rows'].sort(key=lambda x: x.date or datetime.date.min)
        g['balance'] = g['opening'] + g['credit'] - g['debit']
        # One "Additional" row per site, printed after the last dated row.
        _cats = {c: 0.0 for c in EXPORT_CATEGORIES}
        _txns = g.pop('add_txns')
        for _t in _txns:
            for _c, _v in _row_category_amounts(_t).items():
                _cats[_c] += _v
        _incs = g.pop('add_incomes')
        g['additional'] = {
            'cats':    _cats,
            'credit':  sum((_i.amount or _D('0') for _i in _incs), _D('0')),
            'from':    _join_distinct(_i.from_account for _i in _incs),
            'to':      _join_distinct(_i.to_account for _i in _incs),
            'remarks': _join_distinct(
                [_strip(_t.description) for _t in _txns]
                + [_strip(_i.remarks) for _i in _incs]),
        }
    ordered = sorted(sites.values(), key=lambda g: g['site'].lower())
    totals = {
        field: sum((float(g[field]) for g in ordered), 0.0)
        for field in ('opening', 'credit', 'debit', 'balance')
    }
    return filters, ordered, totals, salary_ref


SALARY_REFERENCE_TITLE = 'Salary (reference only, not part of any site balance)'


@login_required
def export_expenses_pdf(request):
    from django.http import HttpResponse
    try:
        return _render_expenses_pdf(request)
    except Exception as exc:
        # Surface the traceback in the browser instead of a raw 500 —
        # Railway prod is where this gets tested, and grabbing the
        # traceback out of the platform logs is friction. plain/text
        # response keeps the browser from trying to render HTML.
        import traceback
        tb = traceback.format_exc()
        body = (
            'Expense PDF export failed.\n\n'
            f'Exception: {type(exc).__name__}: {exc}\n\n'
            'Traceback (most recent call last):\n'
            f'{tb}\n'
        )
        resp = HttpResponse(body, content_type='text/plain; charset=utf-8', status=500)
        resp['X-Export-Error'] = '1'
        return resp


def _render_expenses_pdf(request):
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak,
    )
    from django.http import HttpResponse
    from django.utils.html import escape as _esc
    from io import BytesIO
    from decimal import Decimal as _D

    filters, sites_grouped, totals, salary_ref = _export_data(request)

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

    story = []
    ts = timezone.localtime().strftime('%d %b %Y, %H:%M IST')
    admin_name = (
        request.user.get_full_name() or request.user.username or request.user.email or 'Admin'
    )
    story.append(Paragraph('SPIM Suite — Expense Report', h1))
    story.append(Paragraph(_esc(f'Generated {ts} · {admin_name}'), small))
    story.append(Paragraph(f'<b>Filters:</b> {_esc(_filter_summary(filters))}', label))
    story.append(Spacer(1, 6))

    header_cells = ['Date', 'Credit', 'From', 'To'] + \
        [EXPORT_CATEGORY_LABELS[c] for c in EXPORT_CATEGORIES] + ['Remarks']

    for g in sites_grouped:
        story.append(Spacer(1, 6))
        story.append(Paragraph(
            f"<b>{_esc(g['site'])}</b> &nbsp;&middot;&nbsp; "
            f"Opening Rs {float(g['opening']):,.2f} &nbsp;&middot;&nbsp; "
            f"Credit Rs {float(g['credit']):,.2f} &nbsp;&middot;&nbsp; "
            f"Debit Rs {float(g['debit']):,.2f} &nbsp;&middot;&nbsp; "
            f"Balance Rs {float(g['balance']):,.2f}",
            label,
        ))
        data = [header_cells]
        for t in g['rows']:
            cats = _row_category_amounts(t)
            data.append([
                t.date.strftime('%d %b %Y') if t.date else '',
                f"{float(g['credit']):,.2f}" if g['credit'] else '',
                (t.payment_by or '')[:24],
                (t.vendor or '')[:24],
                *(f"{cats[c]:,.2f}" if cats[c] else ''
                  for c in EXPORT_CATEGORIES),
                (t.description or '')[:60],
            ])
        # "Additional" row — always last for the site.
        _a = g.get('additional') or {}
        _ac = _a.get('cats') or {}
        data.append([
            'Additional',
            f"{float(_a['credit']):,.2f}" if _a.get('credit') else '',
            (_a.get('from') or '')[:24],
            (_a.get('to') or '')[:24],
            *(f"{_ac[c]:,.2f}" if _ac.get(c) else '' for c in EXPORT_CATEGORIES),
            (_a.get('remarks') or '')[:60],
        ])
        tbl = Table(data, repeatRows=1, colWidths=[
            22 * mm, 20 * mm, 26 * mm, 26 * mm,
            18 * mm, 18 * mm, 18 * mm, 18 * mm, 18 * mm, 22 * mm,
            48 * mm,
        ])
        tbl.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f1f5f9')),
            ('TEXTCOLOR',  (0, 0), (-1, 0), colors.HexColor('#334155')),
            ('FONTNAME',   (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE',   (0, 0), (-1, -1), 8),
            ('GRID',       (0, 0), (-1, -1), 0.25, colors.HexColor('#cbd5e1')),
            ('VALIGN',     (0, 0), (-1, -1), 'MIDDLE'),
            ('ALIGN',      (4, 1), (9, -1), 'RIGHT'),
            ('ALIGN',      (1, 1), (1, -1), 'RIGHT'),
            ('FONTNAME',   (0, -1), (-1, -1), 'Helvetica-Bold'),
        ]))
        story.append(tbl)

    story.append(Spacer(1, 10))
    story.append(Paragraph(
        f"<b>Grand Total</b> &nbsp;&middot;&nbsp; Opening Rs {totals['opening']:,.2f} &nbsp;&middot;&nbsp; "
        f"Income Rs {totals['credit']:,.2f} &nbsp;&middot;&nbsp; "
        f"Expense Rs {totals['debit']:,.2f} &nbsp;&middot;&nbsp; Balance Rs {totals['balance']:,.2f}",
        label,
    ))
    if not sites_grouped:
        story.append(Paragraph('<i>No transactions match the current filter.</i>', label))

    if salary_ref:
        story.append(Spacer(1, 12))
        story.append(Paragraph(f'<b>{SALARY_REFERENCE_TITLE}</b>', label))
        data = [['Site', 'Date', 'Cycle', 'Salary']]
        data += [[l['site'][:48], l['date'].strftime('%d %b %Y'), l['cycle'],
                  f"{float(l['amount']):,.2f}"] for l in salary_ref]
        data.append(['Total salary (reference)', '', '',
                     f"{sum(float(l['amount']) for l in salary_ref):,.2f}"])
        tbl = Table(data, repeatRows=1,
                    colWidths=[90 * mm, 30 * mm, 48 * mm, 30 * mm])
        tbl.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f1f5f9')),
            ('FONTNAME',   (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTNAME',   (0, -1), (-1, -1), 'Helvetica-Bold'),
            ('FONTSIZE',   (0, 0), (-1, -1), 8),
            ('GRID',       (0, 0), (-1, -1), 0.25, colors.HexColor('#cbd5e1')),
            ('ALIGN',      (3, 1), (3, -1), 'RIGHT'),
        ]))
        story.append(tbl)

    doc.build(story)
    fname = 'spim_expenses_' + timezone.localtime().strftime('%Y-%m-%d_%H%M%S') + '.pdf'
    resp = HttpResponse(buf.getvalue(), content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="{fname}"'
    return resp


@login_required
def export_expenses_excel(request):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    from django.http import HttpResponse
    from io import BytesIO

    filters, sites_grouped, totals, salary_ref = _export_data(request)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Expenses'

    ts = timezone.localtime().strftime('%d %b %Y, %H:%M IST')
    ws.cell(row=1, column=1, value=f'SPIM Suite — Expense Report  (Generated {ts})').font = Font(bold=True, size=13)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=12)
    ws.cell(row=2, column=1, value=f'Filters: {_filter_summary(filters)}').font = Font(italic=True, color='64748B')
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=12)

    headers = ['Site', 'Date', 'Credit', 'From', 'To'] + \
        [EXPORT_CATEGORY_LABELS[c] for c in EXPORT_CATEGORIES] + ['Remarks']
    header_fill = PatternFill('solid', fgColor='F1F5F9')
    for i, h in enumerate(headers, start=1):
        c = ws.cell(row=4, column=i, value=h)
        c.font = Font(bold=True, color='334155')
        c.fill = header_fill
        c.alignment = Alignment(horizontal='center', vertical='center')

    r = 5
    for g in sites_grouped:
        for t in g['rows']:
            cats = _row_category_amounts(t)
            ws.cell(row=r, column=1,  value=g['site'])
            ws.cell(row=r, column=2,  value=t.date.strftime('%Y-%m-%d') if t.date else '')
            ws.cell(row=r, column=3,  value='')
            ws.cell(row=r, column=4,  value=t.payment_by or '')
            ws.cell(row=r, column=5,  value=t.vendor or '')
            for i, k in enumerate(EXPORT_CATEGORIES):
                value = cats[k] or None
                cell = ws.cell(row=r, column=6 + i, value=value)
                if value:
                    cell.number_format = '#,##0.00'
            ws.cell(row=r, column=12, value=t.description or '')
            r += 1
        # "Additional" row — always the site's last row.
        _a = g.get('additional') or {}
        _ac = _a.get('cats') or {}
        ws.cell(row=r, column=1, value=g['site'])
        ws.cell(row=r, column=2, value='Additional')
        if _a.get('credit'):
            ws.cell(row=r, column=3, value=float(_a['credit'])).number_format = '#,##0.00'
        ws.cell(row=r, column=4, value=_a.get('from') or '')
        ws.cell(row=r, column=5, value=_a.get('to') or '')
        for i, k in enumerate(EXPORT_CATEGORIES):
            if _ac.get(k):
                ws.cell(row=r, column=6 + i, value=_ac[k]).number_format = '#,##0.00'
        ws.cell(row=r, column=12, value=_a.get('remarks') or '')
        for col in range(1, 13):
            ws.cell(row=r, column=col).font = Font(bold=True)
        r += 1

    ws.freeze_panes = 'A5'
    for i in range(1, 13):
        col = get_column_letter(i)
        max_len = 10
        for row_cells in ws[col]:
            v = row_cells.value
            if v is None:
                continue
            max_len = max(max_len, min(40, len(str(v)) + 2))
        ws.column_dimensions[col].width = max_len

    summary_row = r + 1
    for offset, (caption, field) in enumerate((
            ('Opening (carried forward)', 'opening'),
            ('Total Income', 'credit'),
            ('Site Expense', 'debit'),
            ('Balance', 'balance'))):
        ws.cell(row=summary_row + offset, column=1, value=caption).font = Font(bold=True)
        ws.cell(row=summary_row + offset, column=2,
                value=totals[field]).number_format = '#,##0.00'

    if salary_ref:
        r = summary_row + 6
        ws.column_dimensions['C'].width = max(ws.column_dimensions['C'].width or 0, 28)
        ws.cell(row=r, column=1, value=SALARY_REFERENCE_TITLE).font = Font(bold=True)
        r += 1
        for i, h in enumerate(('Site', 'Date', 'Cycle', 'Salary'), start=1):
            c = ws.cell(row=r, column=i, value=h)
            c.font = Font(bold=True, color='334155')
            c.fill = header_fill
        for line in salary_ref:
            r += 1
            ws.cell(row=r, column=1, value=line['site'])
            ws.cell(row=r, column=2, value=line['date'].strftime('%Y-%m-%d'))
            ws.cell(row=r, column=3, value=line['cycle'])
            ws.cell(row=r, column=4,
                    value=float(line['amount'])).number_format = '#,##0.00'
        r += 1
        ws.cell(row=r, column=1, value='Total salary (reference)').font = Font(bold=True)
        ws.cell(row=r, column=4, value=sum(
            float(l['amount']) for l in salary_ref)).number_format = '#,##0.00'

    buf = BytesIO()
    wb.save(buf)
    fname = 'spim_expenses_' + timezone.localtime().strftime('%Y-%m-%d_%H%M%S') + '.xlsx'
    resp = HttpResponse(
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="{fname}"'
    return resp


def _safe_filename_fragment(s):
    """Lowercase, keep A-Z a-z 0-9 _- ., map everything else to _, cap."""
    import re
    s = (s or '').strip()
    s = re.sub(r'[^A-Za-z0-9._-]+', '_', s).strip('_')
    return (s or 'site')[:80]


def _card_download_rows(admin_id, site_key, start, end):
    """Rows + figures for a single-site export, matching the card View.

    Builds the exact per-entry row list the Expense card renders: one row
    per expense Transaction, one row per non-salary Income in the range,
    sorted (date ASC, id ASC). Salary is excluded. Pulls the figures
    (opening, credit, debit, balance) from the shared range ledger so the
    total block matches the card tile byte-for-byte.
    """
    from decimal import Decimal as _D
    from finance.services.site_cards import (
        build_range_site_ledger, OTHER_ENTRIES_LABEL,
    )
    from finance.services.site_resolver import get_resolver
    from income.models import Income
    from finance.services.salary_ledger import exclude_salary_incomes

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

    exp_qs = exclude_salary_rows(
        Transaction.objects
        .filter(admin_id=admin_id, type='expense',
                date__gte=start, date__lte=end)
        .only('id', 'amount', 'date', 'description', 'location_site',
              'expense_category')
    )
    inc_qs = exclude_salary_incomes(
        Income.objects
        .filter(admin_id=admin_id, date__gte=start, date__lte=end)
        .only('id', 'amount', 'date', 'description', 'location_site',
              'from_account', 'to_account', 'is_salary', 'remarks')
    )

    from finance.services.additional_rows import is_additional as _is_add
    from finance.services.card_groups import group_card_rows as _grp
    _exp_items = [{
        'id':       t.pk,
        'date':     t.date,
        'amount':   t.amount or _D('0'),
        'category': _day_row_cat(getattr(t, 'expense_category', '') or ''),
        'remarks':  t.description or '',
    } for t in exp_qs if resolver.key(t.location_site) == skey]
    # Additional incomes carry their marker in Income.remarks; dated rows keep
    # showing the description exactly as before.
    _inc_items = [{
        'id':           i.pk,
        'date':         i.date,
        'amount':       i.amount or _D('0'),
        'from_account': i.from_account or '',
        'to_account':   i.to_account or '',
        'additional':   _is_add(i.remarks),
        'remarks':      (i.remarks if _is_add(i.remarks) else i.description) or '',
    } for i in inc_qs if resolver.key(i.location_site) == skey]
    grouped = _grp(_exp_items, _inc_items)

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
        'site_name':     disp,
        'site_label':    label or disp,
        'rows':          grouped['rows'],
        'additional':    grouped['additional'],
        'cat_totals':    grouped['cat_totals'],
        'debit_total':   grouped['debit_total'],
        'credit_total':  grouped['credit_total'],
        'opening':       opening, 'credit': credit,
        'debit':         debit,   'balance': balance,
        'start':         start,   'end':     end,
    }


@login_required
def export_card_pdf(request, site_key):
    """PDF for a single site card (expense page). Mirrors the card View:
    date range, Opening/Credit/Debit/Balance, one row per entry, totals row."""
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
    start, end = _card_export_range(request)
    data = _card_download_rows(admin_id, site_key, start, end)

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
        Paragraph(f'Expense &mdash; {_esc(data["site_label"])}', h1),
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

    header = ['Date', 'Credit', 'From', 'To',
              'Food', 'Room', 'Diesel', 'Travel', 'Ticket', 'Misc./Others',
              'Remarks']
    cats = ('food', 'room', 'diesel', 'travel', 'ticket', 'other')
    rows = [header]
    _add = data.get('additional') or {}
    if not data['rows'] and not _add.get('entry_count'):
        rows.append(['No entries'] + [''] * (len(header) - 1))

    def _pdf_row(r, date_disp):
        credit_cell = (f"+Rs {float(r['credit']):,.2f}"
                       if r.get('credit') else '-')
        row = [date_disp,
               credit_cell,
               r.get('from_accounts') or '-',
               r.get('to_accounts')   or '-']
        for c in cats:
            v = (r.get('cats') or {}).get(c) or 0
            row.append(f"-Rs {float(v):,.2f}" if v else '-')
        row.append(r.get('remarks') or '-')
        return row

    for r in data['rows']:
        rows.append(_pdf_row(r, r['date'].strftime('%d %b %Y') if r['date'] else ''))
    # The "Additional" row is always last, below the last dated row.
    rows.append(_pdf_row(_add, 'Additional'))

    tbl = Table(rows, repeatRows=1)
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f1f5f9')),
        ('TEXTCOLOR',  (0, 0), (-1, 0), colors.HexColor('#334155')),
        ('FONTNAME',   (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE',   (0, 0), (-1, -1), 8),
        ('GRID',       (0, 0), (-1, -1), 0.25, colors.HexColor('#cbd5e1')),
        ('VALIGN',     (0, 0), (-1, -1), 'MIDDLE'),
        # Additional row (always the last row) in bold.
        ('FONTNAME',   (0, -1), (-1, -1), 'Helvetica-Bold'),
    ]))
    story.append(tbl)
    doc.build(story)

    fname = 'expense_{site}_{f}_to_{t}.pdf'.format(
        site=_safe_filename_fragment(data['site_name']),
        f=data['start'].isoformat(), t=data['end'].isoformat(),
    )
    resp = HttpResponse(buf.getvalue(), content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="{fname}"'
    return resp


@login_required
def export_card_excel(request, site_key):
    """Excel sibling of export_card_pdf."""
    from decimal import Decimal as _D
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill
    from django.http import HttpResponse
    from io import BytesIO

    admin_id = get_admin_id(request.user)
    start, end = _card_export_range(request)
    data = _card_download_rows(admin_id, site_key, start, end)

    wb = Workbook()
    ws = wb.active
    ws.title = _safe_filename_fragment(data['site_name'])[:31] or 'Site'

    bold = Font(bold=True)
    header_fill = PatternFill('solid', fgColor='F1F5F9')

    ws['A1'] = f'Expense — {data["site_label"]}'
    ws['A1'].font = Font(bold=True, size=14)
    ws['A2'] = f'{data["start"].strftime("%d %b %Y")} → {data["end"].strftime("%d %b %Y")}'

    ws['A4'] = 'Credit';  ws['B4'] = float(data['credit'])
    ws['A5'] = 'Debit';   ws['B5'] = float(data['debit'])
    ws['A6'] = 'Balance'; ws['B6'] = float(data['balance'])
    for r in range(4, 7):
        ws.cell(row=r, column=1).font = bold
        ws.cell(row=r, column=2).number_format = '#,##0.00'

    header = ['Date', 'Credit', 'From', 'To',
              'Food', 'Room', 'Diesel', 'Travel', 'Ticket', 'Misc./Others',
              'Remarks']
    hdr_row = 8
    for i, h in enumerate(header, start=1):
        c = ws.cell(row=hdr_row, column=i, value=h)
        c.font = bold
        c.fill = header_fill

    r = hdr_row
    cats = ('food', 'room', 'diesel', 'travel', 'ticket', 'other')
    _add = data.get('additional') or {}
    if not data['rows'] and not _add.get('entry_count'):
        r += 1
        ws.cell(row=r, column=1, value='No entries').font = Font(italic=True, color='94A3B8')

    def _xl_row(row, date_label, bold_row=False):
        ws.cell(row=r, column=1, value=date_label)
        if row.get('credit'):
            ws.cell(row=r, column=2, value=float(row['credit'])).number_format = '#,##0.00'
        ws.cell(row=r, column=3, value=row.get('from_accounts') or '')
        ws.cell(row=r, column=4, value=row.get('to_accounts')   or '')
        for i, c in enumerate(cats, start=5):
            v = (row.get('cats') or {}).get(c) or 0
            if v:
                ws.cell(row=r, column=i, value=float(v)).number_format = '#,##0.00'
        ws.cell(row=r, column=11, value=row.get('remarks') or '')
        if bold_row:
            for col in range(1, 12):
                ws.cell(row=r, column=col).font = bold

    for row in data['rows']:
        r += 1
        _xl_row(row, row['date'].strftime('%d %b %Y') if row['date'] else '')
    # The "Additional" row is always last, below the last dated row.
    r += 1
    _xl_row(_add, 'Additional', bold_row=True)

    for i, w in enumerate((14, 14, 22, 22, 10, 10, 10, 10, 10, 14, 30), start=1):
        ws.column_dimensions[chr(64 + i)].width = w

    buf = BytesIO()
    wb.save(buf)
    fname = 'expense_{site}_{f}_to_{t}.xlsx'.format(
        site=_safe_filename_fragment(data['site_name']),
        f=data['start'].isoformat(), t=data['end'].isoformat(),
    )
    resp = HttpResponse(
        buf.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="{fname}"'
    return resp


def _card_export_range(request):
    """Resolve the (start, end) the active screen is showing. Mirrors
    `_apply_expense_filters` precedence: exact date > from/to > month >
    current calendar month."""
    today = today_ist()
    exact = _parse_iso_date(request.GET.get('date'))
    if exact:
        if exact > today:
            exact = today
        return exact, exact
    from_date = _parse_iso_date(request.GET.get('from_date'))
    to_date   = _parse_iso_date(request.GET.get('to_date'))
    if from_date and to_date:
        return min(from_date, today), min(to_date, today)
    month = (request.GET.get('month') or '').strip()
    if month:
        first = _parse_iso_date(f'{month}-01')
        if first:
            if first.month == 12:
                last = datetime.date(first.year + 1, 1, 1) - datetime.timedelta(days=1)
            else:
                last = datetime.date(first.year, first.month + 1, 1) - datetime.timedelta(days=1)
            return first, min(last, today)
    if from_date:
        return from_date, today
    if to_date:
        return today.replace(day=1), to_date
    return today.replace(day=1), today


@login_required
def category_list(request):
    return redirect('categories:expense_list')

@login_required
def delete_category(request, pk):
    c = get_object_or_404(Category, pk=pk, admin_id=get_admin_id(request.user))
    if request.method == 'POST':
        c.delete()
        messages.success(request, "Category removed.")
    return redirect('expenses:categories')
