"""
One tenant's salary inputs, read once and reused for every cycle.

The salary-by-site and count-once calculations used to query once or twice
per employee per 26→25 cycle. This loads the same rows in three queries and
answers those lookups from memory. It only reads; the pay rules stay in
employees/paid_days.py, employees/utils.py and employees/views.py.
"""
import datetime
from collections import defaultdict
from decimal import Decimal


class SalaryData:
    def __init__(self, admin_id):
        from attendance.models import AttendanceRecord
        from .models import Employee, SalaryUpdate

        self.employees = list(Employee.objects.filter(admin_id=admin_id).exclude(employment_type='PAINT_TEAM'))

        # Model default ordering, as the per-cycle queries used.
        self.records = list(
            AttendanceRecord.objects
            .filter(employee__admin_id=admin_id)
            .select_related('employee', 'site_ref', 'machine__site')
        )
        self._days = defaultdict(list)      # employee_id -> [(date, status)]
        for r in self.records:
            self._days[r.employee_id].append((r.date, r.status))

        # First row per (employee, month) in the model's ordering: what
        # salary_history.filter(month__year, month__month).first() returned.
        self._salary = {}
        for s in (SalaryUpdate.objects
                  .filter(employee__admin_id=admin_id)
                  .order_by('-month', 'pk')):
            self._salary.setdefault(
                (s.employee_id, s.month.year, s.month.month), s)

    def records_between(self, start, end):
        return [r for r in self.records if r.date and start <= r.date <= end]

    def salary_record(self, employee, month_date):
        return self._salary.get(
            (employee.pk, month_date.year, month_date.month))

    def earnings(self, employee, month_date, basic_salary):
        """Same result as _compute_attendance_breakdown()[0]."""
        from accounts.cycle_utils import get_cycle_ending_in_month
        from .paid_days import is_daily_basis, summarize_paid_days, paid_window

        cycle = get_cycle_ending_in_month(month_date)
        start, end = cycle['start'], cycle['end']
        win = paid_window(employee, start, end)
        today = datetime.date.today()
        counts = defaultdict(int)
        for d, status in self._days.get(employee.pk, ()):
            if d and win['count_from'] <= d <= end and d <= today:
                counts[status] += 1
        return summarize_paid_days(
            counts,
            is_daily=is_daily_basis(employee),
            rate=Decimal(str(basic_salary)),
            cycle_days=(end - start).days + 1,
            has_records=sum(counts.values()) > 0,
            fallback_days=win['fallback_days'],
            zero_all=win['zero_all'],
        )['attendance_earnings']


# ────────────────────────────────────────────────────────────────────────
# Shared per-employee salary helpers.
#
# ONE source of truth so the Salary Management dashboard, its PDF / Excel
# exports, AND the Monthly Attendance Register's Salary column all show
# the same figure for the same cycle. The register bug fixed here was
# that it summed `compute_daily_salary_for_attendance(att)` per row — a
# helper that looks up each record's OWN month cycle via
# `get_cycle_ending_in_month(att.date)`. For the 26 Nov → 25 Dec 2026
# cycle (30 days) that mis-routes Nov 26–30 records through the Oct→Nov
# cycle (31 days), so per-day amounts use the wrong divisor. SM computes
# on the WHOLE cycle at once and never hits the boundary.
# ────────────────────────────────────────────────────────────────────────

def is_full_26_to_25_cycle(start, end):
    """True iff [start, end] is a canonical SPIM 26→25 salary cycle."""
    from accounts.cycle_utils import get_cycle_ending_in_month
    if not (start and end):
        return False
    if start.day != 26 or end.day != 25:
        return False
    c = get_cycle_ending_in_month(end)
    return c['start'] == start and c['end'] == end


def employee_cycle_net_pay(employee, cycle_end, data=None):
    """Per-employee NET PAY for the 26→25 cycle ending in `cycle_end`'s
    month — the same figure the Salary Management dashboard and downloads
    show (basic + OT + extra - advance - PF - food adj, attendance-
    prorated). Returns Decimal; cycle math lives in paid_days.py.

    Pass `data=SalaryData(admin_id)` to answer from in-memory lookups
    (no per-employee queries). With no `data`, falls back to the direct
    queries the Salary dashboard uses — same math either way.

    Mirrors the salary_dashboard / salary_report_download flow exactly:
    pick the month's SalaryUpdate snapshot, resolve gross_base, run the
    paid-days math through summarize_paid_days, then wrap with
    compute_net_pay_for_record. Do NOT copy this formula elsewhere.
    """
    from accounts.cycle_utils import get_cycle_ending_in_month
    from .paid_days import is_daily_basis, summarize_paid_days, paid_window
    from .utils import compute_net_pay_for_record

    if data is not None:
        # Fully in-memory path — no DB hits here. `salary_record` is the
        # pre-cached SalaryUpdate (or None). Attendance counts come from
        # the pre-cached list via records_between().
        cycle = get_cycle_ending_in_month(cycle_end)
        c_start, c_end = cycle['start'], cycle['end']
        salary_record = data.salary_record(employee, cycle_end)
        gross_base = Decimal(str(
            salary_record.basic_salary if salary_record else (employee.base_salary or 0)
        ))
        win = paid_window(employee, c_start, c_end)
        today = datetime.date.today()
        counts = defaultdict(int)
        for d, status in data._days.get(employee.pk, ()):
            if d and win['count_from'] <= d <= c_end and d <= today:
                counts[status] += 1
        earn_dec = summarize_paid_days(
            counts,
            is_daily=is_daily_basis(employee),
            rate=gross_base,
            cycle_days=(c_end - c_start).days + 1,
            has_records=sum(counts.values()) > 0,
            fallback_days=win['fallback_days'],
            zero_all=win['zero_all'],
        )['attendance_earnings']
    else:
        from .views import _compute_attendance_breakdown
        salary_record = employee.salary_history.filter(
            month__year=cycle_end.year, month__month=cycle_end.month,
        ).first()
        gross_base = Decimal(str(
            salary_record.basic_salary if salary_record else (employee.base_salary or 0)
        ))
        try:
            earn_dec, _ = _compute_attendance_breakdown(employee, cycle_end, gross_base)
        except Exception:
            earn_dec = gross_base
    return Decimal(str(compute_net_pay_for_record(earn_dec, salary_record)))


def employee_range_attendance_earnings(employee, start, end, data=None):
    """Attendance earnings for ANY date range at a fixed /30 rate.
    No OT / advance / PF / food — those only apply over a full 26→25
    cycle (payslip inputs are monthly). For daily-basis employees the
    /30 is a no-op (per_day = rate) so this just pays Σ weights × rate.
    Future-dated records are excluded (same rule as paid_days).

    Pass `data=SalaryData(admin_id)` to answer from in-memory lookups.
    """
    from .paid_days import is_daily_basis, summarize_paid_days

    today = datetime.date.today()
    rate = Decimal(str(employee.base_salary or 0))
    counts = defaultdict(int)
    if data is not None:
        for d, status in data._days.get(employee.pk, ()):
            if d and start <= d <= end and d <= today:
                counts[status] += 1
    else:
        from attendance.models import AttendanceRecord
        qs = (AttendanceRecord.objects
              .filter(employee=employee, date__gte=start, date__lte=min(end, today))
              .values('status'))
        for r in qs:
            counts[r['status']] += 1
    return summarize_paid_days(
        counts,
        is_daily=is_daily_basis(employee),
        rate=rate,
        cycle_days=30,
        has_records=True,   # partial range → 0 on no records, never full salary
    )['attendance_earnings']
