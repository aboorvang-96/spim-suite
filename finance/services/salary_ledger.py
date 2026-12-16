"""
Count each salary once.

Salary exists in two forms: the attendance-based accrual
(employees.views.compute_cycle_salary_by_site) and stored payroll rows
(reference "SAL-..." from "generate salary expenses", plus the
"[AUTO-SAL:...]" per-day shadow). This module is the one place that decides
which of them counts. Read-only: nothing is written, edited or deleted.

Rule, per employee per 26→25 cycle:
  * the employee has attendance in the cycle → attendance figure; their
    SAL- rows are ignored.
  * no attendance, but SAL-{emp}-{YYYY-MM} rows exist → those rows count,
    and the employee's attendance-based figure (the full-base fallback) is
    taken out.
  * neither → whatever the attendance-based calculation says.

The cycle of a SAL- row is the payroll month in its reference, not its
date: it is dated on the last day of the month, which falls in the NEXT
cycle. SAL-BACKFILL- rows were summed from attendance, so never count.
"""
import datetime
import re
from collections import defaultdict
from decimal import Decimal

from django.db.models import Q

from finance.models import Transaction

AUTO_SAL_PREFIX = '[AUTO-SAL:'
PAYROLL_PREFIX = 'SAL-'
# SAL-{employee_pk}-{YYYY-MM} with an optional -{site} suffix.
_PAYROLL_REF = re.compile(r'^SAL-(\d+)-(\d{4}-\d{2})(?:-|$)')


def exclude_salary_rows(qs):
    """Drop every stored salary row, leaving the non-salary expenses. Salary
    is totalled by salary_by_cycle() instead."""
    return qs.exclude(Q(reference__startswith=AUTO_SAL_PREFIX)
                      | Q(reference__startswith=PAYROLL_PREFIX))


def is_salary_transaction(txn):
    """True when a finance.Transaction row is a salary shadow / payroll run."""
    ref = (getattr(txn, 'reference', '') or '')
    return ref.startswith(AUTO_SAL_PREFIX) or ref.startswith(PAYROLL_PREFIX)


def exclude_salary_incomes(qs):
    """Drop every salary Income row (is_salary=True). The 2026-12 move of
    the salary views into Attendance Register leaves is_salary rows DB-
    only: everywhere outside Attendance's Salary tab / Dashboard / Salary
    Management must filter them out through this helper so the Income and
    Expense Manager, Transactions, and Reports screens stay non-salary."""
    try:
        return qs.filter(is_salary=False)
    except Exception:
        # Pre-0006 DB — treat the whole queryset as non-salary.
        return qs


def is_salary_income(income):
    """True when an income.Income row is a salary entry."""
    return bool(getattr(income, 'is_salary', False))


def _attendance_figure(data, employee, month_date):
    """What the attendance-based calculation charges one employee for the
    payroll month: the same calls compute_cycle_salary_by_site makes."""
    from employees.utils import compute_net_pay_for_record
    record = data.salary_record(employee, month_date)
    base = Decimal(str(record.basic_salary if record else (employee.base_salary or 0)))
    try:
        earned = data.earnings(employee, month_date, base)
    except Exception:
        earned = base
    return compute_net_pay_for_record(earned, record)


def salary_lines(admin_id, start=None, end=None, per_cycle=True):
    """The counted-once salary dated within start..end (None = open-ended),
    for exports, reports and the mobile API.

    [{'site', 'date', 'cycle', 'amount'}], one line per (site, cycle), or per
    (site, date) with per_cycle=False.
    """
    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist
    from finance.services.site_cards import site_key

    key = get_salary_cycle(end or today_ist())['month_key']
    one_cycle = bool(start and end and get_salary_cycle(start)['month_key'] == key)

    lines = {}
    cycles = salary_by_cycle(admin_id, key, include_history=not one_cycle)
    for ck, by_site in cycles.items():
        for site, rows in by_site.items():
            for r in rows:
                d = r['date']
                if not d or (start and d < start) or (end and d > end):
                    continue
                line = lines.setdefault(
                    (site_key(site), ck if per_cycle else d),
                    {'site': site, 'date': d, 'cycle': ck, 'amount': Decimal('0')})
                line['date'] = max(line['date'], d)
                line['amount'] += r['amount'] or Decimal('0')
    return sorted((l for l in lines.values() if l['amount']),
                  key=lambda l: (l['site'].lower(), l['date']))


def salary_by_cycle(admin_id, cycle_key, include_history=True, resolver=None):
    """{cycle_key: {site: [{'date', 'amount'}]}} with each salary counted once.

    Covers `cycle_key` and, with include_history, every cycle that has
    attendance or payroll rows. A cycle with neither is left out, so the
    no-attendance base-salary fallback cannot invent history.

    Sites are REAL sites only: a machine / vehicle label is rolled up to its
    parent site (Projects: Site > MachineLocation) and a label that maps to
    no site is gathered in one "(Unmapped)" line. Amounts are only regrouped.
    """
    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist
    from attendance.site_utils import OFFICE_SITE_NAME
    from employees.salary_data import SalaryData
    from employees.views import compute_cycle_salary_by_site
    from finance.services.site_resolver import get_resolver

    resolver = resolver or get_resolver(admin_id)
    data = SalaryData(admin_id)     # read once, shared by every cycle below
    today = today_ist()
    attended = {
        (r.employee_id, get_salary_cycle(r.date)['month_key'])
        for r in data.records
        if r.date and r.date <= today
    }

    def _cycle(ck):
        return get_salary_cycle(datetime.date(int(ck[:4]), int(ck[5:7]), 25))

    computed = {cycle_key}
    if include_history:
        computed |= {ck for _emp, ck in attended}

    out = {}
    for ck in computed:
        c = _cycle(ck)
        by_site = compute_cycle_salary_by_site(
            admin_id, c['start'], c['end'], data=data, resolver=resolver)
        out[ck] = {site: list(rows) for site, rows in by_site.items()}

    # Payroll rows that are the only salary record for (employee, cycle).
    only_record = defaultdict(list)
    for ref, amount, site in (
        Transaction.objects
        .filter(admin_id=admin_id, type='expense', reference__startswith=PAYROLL_PREFIX)
        .values_list('reference', 'amount', 'location_site')
    ):
        m = _PAYROLL_REF.match(ref or '')
        if not m:
            continue
        key = (int(m.group(1)), m.group(2))
        if key in attended or not (include_history or key[1] == cycle_key):
            continue
        only_record[key].append((site or '', amount or Decimal('0')))

    employees = {e.pk: e for e in data.employees}

    for (emp, ck), rows in only_record.items():
        try:
            end = _cycle(ck)['end']
        except ValueError:
            continue
        by_site = out.setdefault(ck, {})
        if ck in computed and emp in employees:
            fallback = _attendance_figure(data, employees[emp], end.replace(day=1))
            if fallback:
                by_site.setdefault(OFFICE_SITE_NAME, []).append(
                    {'date': end, 'amount': -fallback})
        for site, amount in rows:
            by_site.setdefault(site, []).append({'date': end, 'amount': amount})

    # Regroup under real sites. Every row is kept, so totals are unchanged.
    rolled = {}
    for ck, by_site in out.items():
        merged = {}
        for raw, rows in by_site.items():
            merged.setdefault(resolver.salary_name(raw), []).extend(rows)
        rolled[ck] = merged
    return rolled
