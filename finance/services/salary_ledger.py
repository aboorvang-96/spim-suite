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


def _attendance_figure(employee, month_date):
    """What the attendance-based calculation charges one employee for the
    payroll month: the same calls compute_cycle_salary_by_site makes."""
    from employees.views import (
        _compute_attendance_breakdown, compute_net_pay_for_record,
    )
    record = employee.salary_history.filter(
        month__year=month_date.year, month__month=month_date.month,
    ).first()
    base = Decimal(str(record.basic_salary if record else (employee.base_salary or 0)))
    try:
        earned, _ = _compute_attendance_breakdown(employee, month_date, base)
    except Exception:
        earned = base
    return compute_net_pay_for_record(earned, record)


def salary_by_cycle(admin_id, cycle_key, include_history=True):
    """{cycle_key: {site: [{'date', 'amount'}]}} with each salary counted once.

    Covers `cycle_key` and, with include_history, every cycle that has
    attendance or payroll rows. A cycle with neither is left out, so the
    no-attendance base-salary fallback cannot invent history.
    """
    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist
    from attendance.models import AttendanceRecord
    from attendance.site_utils import OFFICE_SITE_NAME
    from employees.models import Employee
    from employees.views import compute_cycle_salary_by_site

    attended = {
        (emp, get_salary_cycle(d)['month_key'])
        for emp, d in AttendanceRecord.objects
        .filter(employee__admin_id=admin_id, date__lte=today_ist())
        .values_list('employee_id', 'date')
        if d
    }

    def _cycle(ck):
        return get_salary_cycle(datetime.date(int(ck[:4]), int(ck[5:7]), 25))

    computed = {cycle_key}
    if include_history:
        computed |= {ck for _emp, ck in attended}

    out = {}
    for ck in computed:
        c = _cycle(ck)
        by_site = compute_cycle_salary_by_site(admin_id, c['start'], c['end'])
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

    employees = {e.pk: e for e in Employee.objects.filter(
        admin_id=admin_id, pk__in={emp for emp, _ck in only_record})}

    for (emp, ck), rows in only_record.items():
        try:
            end = _cycle(ck)['end']
        except ValueError:
            continue
        by_site = out.setdefault(ck, {})
        if ck in computed and emp in employees:
            fallback = _attendance_figure(employees[emp], end.replace(day=1))
            if fallback:
                by_site.setdefault(OFFICE_SITE_NAME, []).append(
                    {'date': end, 'amount': -fallback})
        for site, amount in rows:
            by_site.setdefault(site, []).append({'date': end, 'amount': amount})

    return out
