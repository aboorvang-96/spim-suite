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

        self.employees = list(Employee.objects.filter(admin_id=admin_id))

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
        from .paid_days import is_daily_basis, summarize_paid_days

        cycle = get_cycle_ending_in_month(month_date)
        start, end = cycle['start'], cycle['end']
        today = datetime.date.today()
        counts = defaultdict(int)
        for d, status in self._days.get(employee.pk, ()):
            if d and start <= d <= end and d <= today:
                counts[status] += 1
        return summarize_paid_days(
            counts,
            is_daily=is_daily_basis(employee),
            rate=Decimal(str(basic_salary)),
            cycle_days=(end - start).days + 1,
            has_records=sum(counts.values()) > 0,
        )['attendance_earnings']
