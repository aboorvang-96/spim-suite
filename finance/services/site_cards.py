"""
Shared source-of-truth for the site names that render as site cards on both
the Expense Manager and Income Manager pages. The rule: a site card appears
if the site exists in Projects, in Attendance, in WorkLog, or in a legacy
Transaction/Income row — not only when someone has already entered money
against it. That way any site an admin adds in Attendance or Projects shows
up immediately as an editable zero-row card in Expense + Income.
"""


from finance.models import Transaction


def get_active_site_names(admin_id, restrict_today=False, today=None, module=None):
    """
    Canonical site-name strings for site cards. Delegates to
    projects.utils.sites_for_admin which unions:
      * projects.Site.name              (source of truth — casing wins)
      * attendance.AttendanceRecord.site   (CharField back-compat)
      * attendance.AttendanceRecord.site_ref__name (FK)

    Does NOT include legacy Transaction.location_site or Income.location_site
    distincts — those are considered orphans.

    `restrict_today=True` scopes the attendance contribution to `today`
    (a date). Projects.Site is always included.

    `module` ('expense' | 'income') applies the per-admin hide list from
    finance.ModuleHiddenSite: any name hidden for that (admin_id, module)
    is dropped from the result (case-insensitive). Pass None (default) to
    return the full union.
    """
    from projects.utils import sites_for_admin

    restrict_date = today if restrict_today and today is not None else None
    names = sites_for_admin(admin_id, restrict_attendance_to=restrict_date)

    if module in ('expense', 'income'):
        try:
            from finance.models import ModuleHiddenSite
            hidden_lower = {
                (n or '').strip().lower()
                for n in ModuleHiddenSite.objects
                    .filter(admin_id=admin_id, module=module)
                    .values_list('site_name', flat=True)
            }
            if hidden_lower:
                names = [n for n in names if n.strip().lower() not in hidden_lower]
        except Exception:
            pass

    return names


def get_expense_card_seed(admin_id, selected_sites=None, restrict_today=False,
                          today=None, cycle_start=None, cycle_end=None,
                          include_salary_sites=False):
    """Real Client/Site names for the card seed. The raw union (Projects
    sites plus attendance label strings, which include machine / vehicle
    names) is passed through the Projects hierarchy: machines roll up to
    their parent site and labels that map to no site are dropped. Used by
    Expense Manager, Income and the Salary Expenses panel alike."""
    from finance.services.site_resolver import get_resolver
    names = _raw_card_seed(
        admin_id, selected_sites=selected_sites, restrict_today=restrict_today,
        today=today, cycle_start=cycle_start, cycle_end=cycle_end,
        include_salary_sites=include_salary_sites)
    return get_resolver(admin_id).real_names(names)


def _raw_card_seed(admin_id, selected_sites=None, restrict_today=False,
                   today=None, cycle_start=None, cycle_end=None,
                   include_salary_sites=False):
    """Single source of truth for the site-card seed list rendered on
    /expenses/ AND /income/.

    Both pages must render the identical card set for the same tenant —
    same names, same order — so this helper encapsulates the full rule:

      * If `selected_sites` is provided (user picked cards / filter),
        return the intersection with the canonical universe (case-
        insensitive), falling back to the raw picked names when the
        picks aren't in the universe.
      * Otherwise, return the cycle-scoped Client/Site universe.
        When `include_salary_sites=True` (Expense Manager path), the
        shared `finance.services.cycle_sites.sites_for_cycle` union is
        used — it also surfaces salary-only sites so the cards match
        the Salary Expenses panel 1:1. Income keeps the legacy union
        (default False) to avoid inheriting salary-only rows.

    Returns list[str] of site_name for backward compatibility.
    """
    from finance.models import Transaction

    if selected_sites:
        universe = get_active_site_names(admin_id, restrict_today=False, module='expense')
        wanted = {s.lower() for s in selected_sites}
        seed = [n for n in universe if n.lower() in wanted]
        return seed if seed else list(selected_sites)

    if include_salary_sites and cycle_start and cycle_end:
        from finance.services.cycle_sites import sites_for_cycle
        return [
            d['site_name']
            for d in sites_for_cycle(
                admin_id, cycle_start, cycle_end,
                restrict_today=restrict_today,
                today=today,
                module='expense',
            )
        ]

    seed = get_active_site_names(
        admin_id,
        restrict_today=restrict_today,
        today=today,
        module='expense',
    )
    if cycle_start and cycle_end:
        cycle_txn_sites = (
            Transaction.objects
            .filter(admin_id=admin_id, type='expense',
                    date__gte=cycle_start, date__lte=cycle_end)
            .exclude(location_site__isnull=True).exclude(location_site='')
            .values_list('location_site', flat=True).distinct()
        )
        seen = {(n or '').strip().lower() for n in seed if n}
        for n in cycle_txn_sites:
            k = (n or '').strip().lower()
            if k and k not in seen:
                seed.append(n.strip())
                seen.add(k)
    return seed


# ─────────────────────────────────────────────────────────────────────────
# Shared site list / "(No Site)" bucket / site-card figures.
#
# ONE place that defines:
#   * how a raw location_site value maps to a card key (site_key) — NULL,
#     '', whitespace, the literal "(No Site)" and the selector sentinel
#     NO_SITE_VALUE all collapse to the same '' key, so a null site and a
#     "No Site" value can never render as two cards;
#   * the selector list every module offers (site_choices), which always
#     ends with the virtual "(No Site)" option — no DB row is created;
#   * the single create path for a site typed in Income or Expense
#     (ensure_site), which registers it in projects.Site (what the cards,
#     Attendance and Projects read) AND branches.LocationSite (what the
#     legacy Salary / Employee dropdowns read);
#   * the per-site Credit / Debit figures for a 26→25 cycle that BOTH the
#     Income and Expense site cards render (build_site_cards).
# ─────────────────────────────────────────────────────────────────────────

NO_SITE_LABEL = '(No Site)'
NO_SITE_VALUE = '__NO_SITE__'
_NO_SITE_ALIASES = {'', '(no site)', NO_SITE_VALUE.lower()}
AUTO_SAL_PREFIX = '[AUTO-SAL:'
DEFAULT_SITE_CLIENT = 'GENERAL'

# Display label for the single catch-all card that shows manual rows with
# no site OR a site that is not in projects.Site. Rendered by build_site_cards.
OTHER_ENTRIES_LABEL = 'Other entries'
# Carry-forward rule, set here only. True: a cycle's surplus AND overspend
# open the next cycle. False: only surplus carries; overspend starts at zero.
CARRY_NEGATIVE = True


def site_key(raw):
    """Card/grouping key for a raw site value. '' means "(No Site)"."""
    s = (raw or '').strip()
    return '' if s.lower() in _NO_SITE_ALIASES else s.lower()


def is_no_site(raw):
    return site_key(raw) == ''


def normalize_site_input(raw):
    """Normalise a raw site value coming from a write path (web form, mobile
    payload, import). Strips trailing / leading whitespace, drops the
    "(No Site)" literal and the NO_SITE_VALUE sentinel, and unwraps any
    "CLIENT / SITE" display label down to the bare SITE token. Never raises.

    Returns the bare site name or '' for No Site. The caller decides whether
    to accept '' (web rejects; mobile may auto-register the non-empty return
    through ensure_site).
    """
    s = (raw or '').strip()
    if not s:
        return ''
    if s.lower() in _NO_SITE_ALIASES:
        return ''
    # Unwrap "CLIENT / SITE". The label is built by projects.utils.client_site_label
    # as "{client} / {site}" with a single " / " separator; strip the client
    # prefix so the row stores the bare site name.
    if ' / ' in s:
        parts = [p.strip() for p in s.split(' / ') if p.strip()]
        if parts:
            s = parts[-1]
    # A lone "—" (used as the "no client" placeholder) is noise.
    if s == '—':
        return ''
    return s[:150]


def resolve_real_site_name(admin_id, raw):
    """Resolve a raw site string against the tenant's projects.Site table.

    Returns the canonical projects.Site.name (case-fixed) when `raw`
    (after normalize_site_input) matches an existing active or inactive
    Site for `admin_id`. Returns '' when the normalised value is blank or
    has no matching Site. NEVER creates. Used by web add/edit paths that
    must reject unknown site input, and by server-side normalisation of
    mobile payloads.
    """
    name = normalize_site_input(raw)
    if not name or not admin_id:
        return ''
    try:
        from projects.models import Site
        hit = (
            Site.objects
            .filter(admin_id=admin_id, name__iexact=name)
            .values_list('name', flat=True)
            .first()
        )
        if hit:
            return hit.strip()
    except Exception:
        pass
    return ''


def site_choices(admin_id, include_no_site=True):
    """Shared selector list for Income / Expense / Attendance / Salary /
    Projects: canonical site names (projects.Site active ∪ recent
    attendance sites, via sites_for_admin) ∪ branches.LocationSite names,
    then the virtual "(No Site)" option last.
    Returns list[{'value': str, 'label': str}]."""
    from projects.utils import sites_for_admin
    names = {}
    try:
        for n in sites_for_admin(admin_id):
            names.setdefault(n.strip().lower(), n.strip())
    except Exception:
        pass
    try:
        from branches.models import LocationSite
        for n in LocationSite.objects.filter(admin_id=admin_id).values_list('name', flat=True):
            n = (n or '').strip()
            if n and not is_no_site(n):
                names.setdefault(n.lower(), n)
    except Exception:
        pass
    out = [{'value': n, 'label': n}
           for n in sorted(names.values(), key=lambda s: s.lower())]
    if include_no_site:
        out.append({'value': NO_SITE_VALUE, 'label': NO_SITE_LABEL})
    return out


def site_choice_names(admin_id, extra=()):
    """Flat name list for string-valued selectors (Salary filter, Projects
    datalist): shared site names ∪ `extra` (module-local values), with
    "(No Site)" last. Selecting "(No Site)" is understood by site_filter_q."""
    names = {}
    for c in site_choices(admin_id, include_no_site=False):
        names.setdefault(c['value'].lower(), c['value'])
    for n in extra or ():
        n = (n or '').strip()
        if n and not is_no_site(n):
            names.setdefault(n.lower(), n)
    return sorted(names.values(), key=lambda s: s.lower()) + [NO_SITE_LABEL]


def site_filter_q(field, value, contains=False):
    """Q for filtering a site CharField by a selector value. "(No Site)" /
    NO_SITE_VALUE match NULL or blank — the same rows the shared
    "(No Site)" card holds. Returns None when value is empty (no filter)."""
    from django.db.models import Q
    raw = (value or '').strip()
    if not raw:
        return None
    if is_no_site(raw):
        return (Q(**{f'{field}__isnull': True}) | Q(**{field: ''})
                | Q(**{f'{field}__iexact': NO_SITE_LABEL}))
    lookup = 'icontains' if contains else 'exact'
    return Q(**{f'{field}__{lookup}': raw})


def ensure_site(admin_id, raw, user=None):
    """THE create path for a site typed in Income or Expense.

    Returns the value to store in location_site:
      * '' for blank / "(No Site)" / NO_SITE_VALUE (the No Site bucket —
        no record is created);
      * otherwise the canonical projects.Site name, creating the Site
        (under the tenant's GENERAL client) and the LocationSite registry
        row if missing. Idempotent and case-insensitive.
    Never raises: on any failure the trimmed name is returned unchanged
    so the money row still saves.
    """
    name = normalize_site_input(raw)
    if not name:
        return ''
    if not admin_id:
        return name
    from django.db import transaction
    try:
        with transaction.atomic():
            from projects.models import ProjectClient, Site
            site = Site.objects.filter(admin_id=admin_id, name__iexact=name).first()
            if site is None:
                client, _ = ProjectClient.objects.get_or_create(
                    admin_id=admin_id, name=DEFAULT_SITE_CLIENT,
                    defaults={'is_active': True},
                )
                site = Site.objects.create(
                    admin_id=admin_id, name=name, client=client, is_active=True,
                )
            name = site.name
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "ensure_site: projects.Site create failed admin=%s name=%r", admin_id, name)
    try:
        with transaction.atomic():
            from branches.models import LocationSite
            if not LocationSite.objects.filter(admin_id=admin_id, name__iexact=name).exists():
                LocationSite.objects.create(admin_id=admin_id, name=name, created_by=user)
    except Exception:
        pass
    return name


def _cycle_options(cycle_keys):
    """[{'key': 'YYYY-MM', 'label': '26 Oct → 25 Nov 2026'}] most recent first."""
    import datetime as _dt
    from accounts.cycle_utils import get_salary_cycle
    from finance.views import _cycle_label
    opts = []
    for m in sorted(cycle_keys, reverse=True):
        try:
            y, mo = m.split('-')
            c = get_salary_cycle(_dt.date(int(y), int(mo), 25))
            label = _cycle_label(c['start'], c['end'])
        except Exception:
            label = m
        opts.append({'key': m, 'label': label})
    return opts


def _next_cycle_key(key):
    y, m = int(key[:4]), int(key[5:7])
    return f'{y + 1}-01' if m == 12 else f'{y}-{m + 1:02d}'


def build_site_ledger(admin_id, cycle_start, cycle_end, include_salary_income=True):
    """THE source of site and cycle money totals. Income + Expense site cards,
    both pages' top tiles, the Salary Expenses panel and the Dashboard read
    this, so they cannot disagree. Computed live; nothing is stored.

    Per site and 26→25 cycle:
      credit = every Income row dated in the cycle
      debit  = every non-salary (manually entered) expense Transaction in
               the cycle
      opening = closing balance of the previous cycle (surplus, and
                overspend while CARRY_NEGATIVE is True)
      balance = opening + credit - debit

    Salary is reference-only. It is never part of a site's debit, balance or
    carry-forward. It is returned on its own, each salary counted once
    (finance.services.salary_ledger):
      salary_by_site   — the active cycle's salary per site, for the panel
      salary_by_cycle  — {cycle_key: total}
      totals['salary'] / all_time['salary']
      salary_keys      — sites with salary up to the active cycle; they keep
                         their card (and panel entry), with no salary in it

    All site maps are keyed by site_key().
    """
    from collections import defaultdict
    from decimal import Decimal as D
    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist
    from finance.services.salary_ledger import (
        exclude_salary_rows, salary_by_cycle,
    )
    from finance.services.site_resolver import UNMAPPED_KEY, get_resolver

    # Every raw label is resolved to its REAL parent site (machines roll up,
    # labels with no site go to "(No Site)"). Only the grouping changes; each
    # amount is added exactly once, so the totals are unaffected.
    resolver = get_resolver(admin_id)
    resolver.unmapped.clear()

    zero = D('0')
    credit = defaultdict(lambda: defaultdict(lambda: zero))
    manual = defaultdict(lambda: defaultdict(lambda: zero))
    salary_totals = defaultdict(lambda: zero)   # reference only, per cycle
    salary_keys = set()
    display, latest = {}, {}
    _ck_cache = {}

    def _ck(d):
        k = _ck_cache.get(d)
        if k is None:
            k = _ck_cache[d] = get_salary_cycle(d)['month_key']
        return k

    def _seen(k, raw, d):
        if k and k not in display:
            display[k] = (raw or '').strip()
        if d and (latest.get(k) is None or d > latest[k]):
            latest[k] = d

    active_key = _ck(cycle_end)
    current_key = _ck(today_ist())

    try:
        from income.models import Income
        from finance.services.salary_ledger import exclude_salary_incomes
        _inc_qs = Income.objects.filter(admin_id=admin_id).only('amount', 'location_site', 'date', 'is_salary')
        if not include_salary_income:
            # Income/Expense Manager + Reports + Transactions must see the
            # non-salary ledger only (2026-12). Dashboard + SPIM Lite keep
            # the default `True` so their figures stay unchanged.
            _inc_qs = exclude_salary_incomes(_inc_qs)
        for i in _inc_qs:
            k = resolver.key(i.location_site, 'income')
            _seen(k, resolver.name(i.location_site), i.date)
            if i.date:
                credit[k][_ck(i.date)] += i.amount or zero
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "build_site_ledger: income read failed admin=%s", admin_id)

    expenses = Transaction.objects.filter(admin_id=admin_id, type='expense')
    for t in exclude_salary_rows(expenses).only('amount', 'location_site', 'date'):
        k = resolver.key(t.location_site, 'expense')
        _seen(k, resolver.name(t.location_site), t.date)
        if t.date:
            manual[k][_ck(t.date)] += t.amount or zero

    salary_by_site = {}
    try:
        cycles = salary_by_cycle(admin_id, active_key, resolver=resolver)
        salary_by_site = cycles.get(active_key, {})
        for ck, by_site in cycles.items():
            for raw, rows in by_site.items():
                amt = sum((r['amount'] or zero) for r in rows)
                if amt:
                    k = site_key(raw)
                    salary_totals[ck] += amt
                    if k and k != UNMAPPED_KEY and ck <= active_key:
                        salary_keys.add(k)
                    _seen(k, raw, max((r['date'] for r in rows if r.get('date')), default=None))
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "build_site_ledger: salary-by-site failed admin=%s", admin_id)

    by_cycle = {}
    active = {'credit': {}, 'debit': {}, 'opening': {}}
    totals = dict.fromkeys(('credit', 'debit', 'opening'), zero)
    totals['salary'] = salary_totals.get(active_key, zero)
    all_time = dict.fromkeys(('credit', 'debit'), zero)
    all_time['salary'] = sum(salary_totals.values(), zero)

    for k in set(credit) | set(manual):
        used = set(credit.get(k, {})) | set(manual.get(k, {}))
        ck = min(used | {active_key})
        last = max(used | {active_key, current_key})
        running, rows = zero, {}
        while ck <= last:
            c = credit.get(k, {}).get(ck, zero)
            m = manual.get(k, {}).get(ck, zero)
            rows[ck] = {'opening': running, 'credit': c, 'debit': m,
                        'balance': running + c - m}
            running = rows[ck]['balance']
            if not CARRY_NEGATIVE:
                running = max(running, zero)
            all_time['credit'] += c
            all_time['debit'] += m
            ck = _next_cycle_key(ck)
        by_cycle[k] = rows
        for field in ('credit', 'debit', 'opening'):
            active[field][k] = rows[active_key][field]
            totals[field] += rows[active_key][field]

    return {
        'credit': active['credit'], 'debit': active['debit'],
        'opening': active['opening'],
        'display': display, 'latest': latest,
        'by_cycle': by_cycle, 'active_key': active_key,
        'totals': totals, 'all_time': all_time,
        'salary_by_site': salary_by_site,
        'salary_by_cycle': dict(salary_totals),
        'salary_keys': salary_keys,
        # labels that map to no real site: {label: {'income'|'expense'|'salary': rows}}
        'unmapped': {k: dict(v) for k, v in resolver.unmapped.items()},
    }


def _accent_index(name, palette_len=8):
    n = (name or '').strip().lower()
    return (sum(ord(c) for c in n) % palette_len) if n else 0


def build_site_cards(admin_id, cycle_start, cycle_end, seed_names=None,
                     row_groups=None, restrict_keys=None, show_no_site=False,
                    ledger=None, extra_keys=()):
    """Site cards for /income/ AND /expenses/ — one card set, one figure rule.

    * Card set = seed sites ∪ every site with a non-zero Opening, Credit or
      Debit in the cycle. A non-zero site is never dropped, so Σ card figures
      always equals the KPI totals. Sites with salary also get a card, so the
      Salary Expenses panel lists them; the card itself carries no salary.
    * Blank / "(No Site)" rows form exactly one "(No Site)" card
      (key ''), shown when it has money or rows, or when show_no_site.
    * `row_groups` — the page's own grouped row dicts (each with a
      'site_key' computed via site_key()); their row lists are kept and
      their figures are overwritten with the ledger's.
    * `restrict_keys` — optional set of site_key()s (site filter).
    Returns list[dict] sorted by latest activity (desc).
    """
    import datetime as _dt
    import json as _json
    from decimal import Decimal as D

    ledger = ledger or build_site_ledger(admin_id, cycle_start, cycle_end)
    groups = {g['site_key']: g for g in (row_groups or [])}

    seed_disp = {}
    for n in seed_names or []:
        k = site_key(n)
        if k:
            seed_disp.setdefault(k, n.strip())

    # Card set depends ONLY on (seed, cycle figures) — never on which rows a
    # page happened to load — so /income/ and /expenses/ always render the
    # identical card set for the same cycle.
    keys = set(seed_disp) | set(extra_keys) | set(ledger['salary_keys'])
    for field in ('opening', 'credit', 'debit'):
        keys |= {k for k, v in ledger[field].items() if v}
    if show_no_site:
        keys.add('')
    # Always surface the catch-all "Other entries" card when it holds any
    # money for the cycle — regardless of the seed/worked-site restriction.
    # This is what keeps Σ(card figures) == page totals when a row's
    # location_site is blank or isn't in projects.Site.
    other_has_money = any(
        ledger[field].get('') for field in ('opening', 'credit', 'debit')
    )
    if restrict_keys is not None:
        keys &= set(restrict_keys)
    if other_has_money:
        keys.add('')

    try:
        from projects.utils import client_site_label
    except Exception:
        client_site_label = None

    cards = []
    for k in keys:
        g = groups.get(k) or {
            'count': 0, 'transactions': [], 'income_rows': [], 'card_rows': [],
        }
        if k:
            disp = seed_disp.get(k) or ledger['display'].get(k) or g.get('site') or k
        else:
            # Single catch-all card for No Site + unmapped rows.
            disp = OTHER_ENTRIES_LABEL
        c = ledger['credit'].get(k, D('0'))
        d = ledger['debit'].get(k, D('0'))
        g['site'] = disp
        g['site_key'] = k
        o = ledger['opening'].get(k, D('0'))
        g['opening'] = o
        g['credit'] = c
        g['debit'] = d
        g['balance'] = o + c - d
        g['latest_date'] = ledger['latest'].get(k) or g.get('latest_date')
        label = disp
        if k and client_site_label:
            try:
                label = client_site_label(admin_id, disp) or disp
            except Exception:
                label = disp
        g['label'] = label
        bc = dict(ledger['by_cycle'].get(k, {}))
        bc.setdefault(ledger['active_key'],
                      {'opening': o, 'credit': c, 'debit': d, 'balance': o + c - d})
        g['monthly_json'] = _json.dumps({
            m: {field: float(amount) for field, amount in v.items()}
            for m, v in bc.items()
        })
        # "All Cycles" option = sum over every cycle in the dropdown.
        tc = sum((v['credit'] for v in bc.values()), D('0'))
        td = sum((v['debit'] for v in bc.values()), D('0'))
        g['totals_json'] = _json.dumps({
            'opening': 0.0, 'credit': float(tc), 'debit': float(td),
            'balance': float(tc - td),
        })
        g['month_options'] = _cycle_options(bc.keys())
        g['active_cycle_key'] = ledger['active_key']
        g['color_index'] = _accent_index(disp)
        cards.append(g)

    cards.sort(key=lambda g: (g['latest_date'] or _dt.date.min), reverse=True)
    return cards


def worked_sites_for_range(admin_id, start, end):
    """Site names that were REALLY WORKED in [start, end] for this admin.

    "Worked" = at least one AttendanceRecord row in the date range with a
    working status (present or half_day). Site is resolved the same way
    attendance expense attribution does:
        1. site_ref.name           (admin-picked Client/Site)
        2. machine.site.name       (parent site of the machine)
        3. working_site / site     (CharField free-text)
    Resulting names are deduped case-insensitively; Projects.Site canonical
    casing wins when available. Returns a flat list[str] (sorted A→Z).

    Carried-forward balance, an active Projects.Site, legacy Transaction
    or Income rows, and old auto-salary rows do NOT qualify a site on
    their own — this helper looks only at attendance.
    """
    if not admin_id or not start or not end:
        return []
    names = {}

    def _add(n):
        if not n:
            return
        s = n.strip()
        if not s:
            return
        k = s.lower()
        if k not in names:
            names[k] = s

    try:
        from attendance.models import AttendanceRecord
        qs = AttendanceRecord.objects.filter(
            admin_id=admin_id,
            date__gte=start,
            date__lte=end,
            status__in=('present', 'half_day'),
        )
        # 1) site_ref FK
        for n in (
            qs.filter(site_ref__isnull=False)
              .values_list('site_ref__name', flat=True).distinct()
        ):
            _add(n)
        # 2) machine.site FK — a machine's rows roll up to its parent site
        for n in (
            qs.filter(machine__isnull=False, machine__site__isnull=False)
              .values_list('machine__site__name', flat=True).distinct()
        ):
            _add(n)
        # 3) working_site / site CharField text (fallbacks only when 1+2 blank)
        for n in (
            qs.exclude(working_site__isnull=True).exclude(working_site='')
              .values_list('working_site', flat=True).distinct()
        ):
            _add(n)
        for n in (
            qs.exclude(site__isnull=True).exclude(site='')
              .values_list('site', flat=True).distinct()
        ):
            _add(n)
    except Exception:
        return []

    # Only names that exist in projects.Site qualify. Attendance-only
    # free-text labels ("v18", "SAFETY", "DRIVER", a machine code typed
    # straight into the site field) no longer become cards or filter
    # options. Projects.Site casing wins for display.
    try:
        from projects.models import Site as ProjSite
        canon = {
            n.strip().lower(): n.strip()
            for n in ProjSite.objects.filter(admin_id=admin_id)
                .values_list('name', flat=True)
            if n
        }
        names = {k: canon[k] for k in list(names) if k in canon}
    except Exception:
        names = {}

    return sorted(names.values(), key=lambda s: s.lower())


def build_range_site_ledger(admin_id, start, end):
    """Date-range per-site ledger (NOT cycle-based).

    For every site_key():
      opening = Σ Income(credits) dated < start  minus  Σ manual expenses dated < start
      credit  = Σ Income dated in [start, end]
      debit   = Σ non-salary expense Transactions in [start, end]
      balance = opening + credit - debit

    Salary expenses are reference-only and never reduce balance.

    Returns a dict with the same shape build_site_cards() consumes:
      credit, debit, opening   — {site_key: Decimal}
      display, latest          — {site_key: str/date}
      by_cycle, active_key     — stubs (populated so the card's data-monthly
                                 still has a single bucket for the whole range)
      totals, all_time         — totals dicts
      salary_by_site, salary_by_cycle, salary_keys — empty (salary hidden)
      unmapped                 — {}
    """
    from collections import defaultdict
    from decimal import Decimal as D
    from finance.services.salary_ledger import (
        exclude_salary_rows, exclude_salary_incomes,
    )
    from finance.services.site_resolver import get_resolver

    resolver = get_resolver(admin_id)
    try:
        resolver.unmapped.clear()
    except Exception:
        pass

    zero = D('0')
    opening_credit = defaultdict(lambda: zero)
    opening_debit  = defaultdict(lambda: zero)
    credit = defaultdict(lambda: zero)
    debit  = defaultdict(lambda: zero)
    display, latest = {}, {}

    def _seen(k, raw, d):
        if k and k not in display:
            display[k] = (raw or '').strip()
        if d and (latest.get(k) is None or d > latest[k]):
            latest[k] = d

    # Income — credits
    try:
        from income.models import Income
        inc_qs = exclude_salary_incomes(
            Income.objects.filter(admin_id=admin_id)
            .only('amount', 'location_site', 'date', 'is_salary')
        )
        for i in inc_qs:
            if not i.date:
                continue
            k = resolver.key(i.location_site, 'income')
            _seen(k, resolver.name(i.location_site), i.date)
            amt = i.amount or zero
            if i.date < start:
                opening_credit[k] += amt
            elif i.date <= end:
                credit[k] += amt
    except Exception:
        pass

    # Expense Transactions — non-salary (manual) only.
    exp_qs = exclude_salary_rows(
        Transaction.objects.filter(admin_id=admin_id, type='expense')
        .only('amount', 'location_site', 'date')
    )
    for t in exp_qs:
        if not t.date:
            continue
        k = resolver.key(t.location_site, 'expense')
        _seen(k, resolver.name(t.location_site), t.date)
        amt = t.amount or zero
        if t.date < start:
            opening_debit[k] += amt
        elif t.date <= end:
            debit[k] += amt

    # Per-site opening = cumulative credit before start - cumulative debit before start.
    opening = {}
    for k in set(opening_credit) | set(opening_debit):
        val = opening_credit.get(k, zero) - opening_debit.get(k, zero)
        if not CARRY_NEGATIVE and val < zero:
            val = zero
        opening[k] = val

    # Totals aggregate across visible range.
    totals = {
        'credit':  sum(credit.values(), zero),
        'debit':   sum(debit.values(), zero),
        'opening': sum(opening.values(), zero),
        'salary':  zero,
    }
    all_time = {
        'credit': totals['credit'] + sum(opening_credit.values(), zero),
        'debit':  totals['debit']  + sum(opening_debit.values(), zero),
        'salary': zero,
    }

    # Single-bucket by_cycle — the card's data-monthly JSON keeps one entry
    # for the whole range so existing repaint JS stays valid.
    active_key = 'range'
    by_cycle = {}
    all_keys = set(opening) | set(credit) | set(debit)
    for k in all_keys:
        o = opening.get(k, zero)
        c = credit.get(k, zero)
        d_ = debit.get(k, zero)
        by_cycle[k] = {active_key: {
            'opening': o, 'credit': c, 'debit': d_, 'balance': o + c - d_,
        }}

    return {
        'credit':  {k: credit.get(k, zero)  for k in all_keys},
        'debit':   {k: debit.get(k, zero)   for k in all_keys},
        'opening': {k: opening.get(k, zero) for k in all_keys},
        'display': display, 'latest': latest,
        'by_cycle': by_cycle, 'active_key': active_key,
        'totals': totals, 'all_time': all_time,
        'salary_by_site': {}, 'salary_by_cycle': {}, 'salary_keys': set(),
        'unmapped': {},
    }


def has_unassigned_transactions(admin_id, txn_type=None):
    """True if any Transaction row for this tenant has a null/empty
    location_site. Used to decide whether to render the "(No Site)" bucket
    — we don't want an empty Unassigned card cluttering the UI."""
    from django.db.models import Q
    qs = Transaction.objects.filter(admin_id=admin_id)
    if txn_type:
        qs = qs.filter(type=txn_type)
    return qs.filter(Q(location_site__isnull=True) | Q(location_site='')).exists()
