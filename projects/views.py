from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.http import JsonResponse
from django.contrib import messages
from .models import (
    Project, Task, MachineLocation, WorkLog, WorkStatus,
    ProjectClient, Site, WorkDetailSuggestion,
)
from .forms import ProjectForm, TaskForm
from .decorators import admin_required
from .utils import bump_work_detail_suggestion, script_json
from accounts.views import get_admin_id
from employees.models import Employee
from branches.models import LocationSite
from datetime import date as date_type
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.db.models.functions import Trim
from django.utils import timezone
import json

# Statuses that allow an employee's machine work to surface in reports.
# Matches the mobile rule in SPIM Lite (dashboard / machines / attendance
# screens): present + half_day are working; everything else hides machine
# display without deleting the underlying worklog row.
_WORKING_ATTENDANCE_STATUSES = ('present', 'half_day')


# Types that never appear in the regular "Employees" column. Contract is
# hidden everywhere in Projects; Paint Team has its own read-only column fed
# directly from attendance (never from the WorkLog M2M).
_HIDDEN_EMP_TYPES = ('CONTRACT', 'PAINT_TEAM')


def _paint_team_map(admin_id, machine_ids=None, date_from=None, date_to=None):
    """{(machine_id, date): [names]} — Paint Team employees with a working
    attendance record (present / half-day) at a machine, name-ordered."""
    from attendance.models import AttendanceRecord  # deferred: circular safety
    qs = AttendanceRecord.objects.filter(
        admin_id=admin_id,
        employee__employment_type='PAINT_TEAM',
        status__in=_WORKING_ATTENDANCE_STATUSES,
        machine_id__isnull=False,
    )
    if machine_ids is not None:
        qs = qs.filter(machine_id__in=list(machine_ids))
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)
    out = {}
    for mid, d, name in qs.order_by('employee__name').values_list('machine_id', 'date', 'employee__name'):
        out.setdefault((mid, d), []).append(name)
    return out


def _attendance_qualified_emps(emps, on_date):
    """
    Filter `emps` (iterable of Employee) to those whose AttendanceRecord
    for `on_date` is in {'present', 'half_day'}, OR who have no attendance
    record for that date at all (permissive default — matches mobile).

    Single batched query per call, so cost stays O(1) per worklog row.
    Returns a list in the original order.
    """
    from attendance.models import AttendanceRecord  # deferred: circular safety
    # Contract employees never appear anywhere in Projects.
    emp_list = [e for e in emps if e.employment_type not in _HIDDEN_EMP_TYPES]
    if not emp_list:
        return emp_list
    att_map = dict(
        AttendanceRecord.objects
        .filter(employee_id__in=[e.pk for e in emp_list], date=on_date)
        .values_list('employee_id', 'status')
    )
    return [
        e for e in emp_list
        if att_map.get(e.pk) is None
        or att_map[e.pk] in _WORKING_ATTENDANCE_STATUSES
    ]

def _validate_contract_entry(admin_id, entry_date, location, employee_ids, work_details):
    """Projects rules for Contract Employees (Regular employees: no change).

    * A row whose employees are ALL contract carries no work details.
    * Every contract employee on a row must be marked present/half-day in
      Attendance on that date, on THIS machine (which fixes the site too).
    Raises ValueError with a user-facing message.
    """
    if not employee_ids:
        return
    emps = list(Employee.objects.filter(pk__in=employee_ids, admin_id=admin_id))
    contract = [e for e in emps if e.is_contract]
    if not contract:
        return
    if len(contract) == len(emps) and (work_details or '').strip():
        raise ValueError('Work details are not used for contract employees.')
    from attendance.models import AttendanceRecord     # deferred: circular safety
    from attendance.services import _WORKING_STATUSES
    att = {
        r['employee_id']: r for r in AttendanceRecord.objects.filter(
            admin_id=admin_id, date=entry_date, employee_id__in=[e.pk for e in contract],
            status__in=_WORKING_STATUSES,
        ).values('employee_id', 'machine_id')
    }
    for e in contract:
        rec = att.get(e.pk)
        if rec is None:
            raise ValueError(f'{e.name}: mark attendance first (contract employees can be logged only on '
                             f'the site and machine they are marked present at).')
        if location is None or rec['machine_id'] != location.pk:
            raise ValueError(f'{e.name} is marked present on a different site/machine on '
                             f'{entry_date:%d-%m-%Y}. Use the machine from attendance.')


# ─── Tenant-scoping helpers (Project / Task) ────────────────────────────────
# Project and Task both have an admin_id column on the DB (added by
# migration 0002). Admins see every project/task in their own org;
# non-admin users continue to see only the projects they personally own.
def _tenant_project_qs(user):
    if user.is_admin:
        return Project.objects.filter(admin_id=get_admin_id(user))
    return Project.objects.filter(owner=user, admin_id=get_admin_id(user))

def _tenant_task_qs(user):
    if user.is_admin:
        return Task.objects.filter(admin_id=get_admin_id(user))
    return Task.objects.filter(project__owner=user, admin_id=get_admin_id(user))


@login_required
def project_list(request):
    qs = _tenant_project_qs(request.user)
    return render(request, 'projects/list.html', {'projects': qs.select_related('client','owner')})

@login_required
def project_detail(request, pk):
    qs = _tenant_project_qs(request.user)
    p  = get_object_or_404(qs, pk=pk)
    return render(request, 'projects/detail.html', {
        'project': p, 'tasks': p.tasks.select_related('assigned_to'), 'task_form': TaskForm()
    })

@login_required
def add_project(request):
    form = ProjectForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        p = form.save(commit=False)
        p.owner    = request.user
        # Stamp the tenant so the row is isolated for every subsequent
        # admin_id-scoped query (list / detail / edit / delete / tasks).
        p.admin_id = get_admin_id(request.user)
        p.save()
        messages.success(request, "Project created.")
        return redirect('projects:detail', pk=p.pk)
    return render(request, 'projects/form.html', {'form': form, 'title': 'New Project'})

@login_required
def edit_project(request, pk):
    qs = _tenant_project_qs(request.user)
    p  = get_object_or_404(qs, pk=pk)
    form = ProjectForm(request.POST or None, instance=p)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, "Project updated.")
        return redirect('projects:detail', pk=p.pk)
    return render(request, 'projects/form.html', {'form': form, 'title': 'Edit Project', 'obj': p})

@login_required
def delete_project(request, pk):
    qs = _tenant_project_qs(request.user)
    p  = get_object_or_404(qs, pk=pk)
    if request.method == 'POST':
        p.delete()
        messages.success(request, "Deleted.")
    return redirect('projects:list')

@login_required
def add_task(request, project_pk):
    qs      = _tenant_project_qs(request.user)
    project = get_object_or_404(qs, pk=project_pk)
    form    = TaskForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        t = form.save(commit=False)
        t.project  = project
        # Inherit tenancy from the parent project so list / status / delete
        # queries scoped to admin_id pick this task up.
        t.admin_id = project.admin_id
        t.save()
        messages.success(request, "Task added.")
    return redirect('projects:detail', pk=project_pk)

@login_required
def update_task_status(request, pk):
    task_qs = _tenant_task_qs(request.user)
    task    = get_object_or_404(task_qs, pk=pk)
    ns   = request.POST.get('status')
    if ns in dict(Task.STATUS):
        task.status = ns
        task.save()
    return redirect('projects:detail', pk=task.project_id)

@login_required
def delete_task(request, pk):
    task_qs = _tenant_task_qs(request.user)
    task    = get_object_or_404(task_qs, pk=pk)
    pid  = task.project_id
    if request.method == 'POST':
        task.delete()
        messages.success(request, "Task removed.")
    return redirect('projects:detail', pk=pid)


# ── Work Log Views ──────────────────────────────────────────────────────────

@login_required
def work_log_dashboard(request):
    """
    Main entry point for /projects/ — Daily Work Log & Work Summary.
    AJAX JSON requests (format=json) return filtered data.
    Normal GET requests render the two-tab dashboard template.
    """
    admin_id = get_admin_id(request.user)

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.GET.get('format') == 'json':
        tab = request.GET.get('tab', 'log')
        if tab == 'summary':
            return _work_summary_json(request, admin_id)
        return _work_log_json(request, admin_id)

    # Flat lists — still needed for the Work Summary tab, exports, and
    # legacy autocomplete of statuses.
    machines     = list(MachineLocation.objects.filter(admin_id=admin_id).values('id', 'name', 'site__name'))
    employees    = list(Employee.objects.filter(admin_id=admin_id, status='active').exclude(employment_type__in=_HIDDEN_EMP_TYPES).values('id', 'employee_id', 'name', 'employment_type'))
    statuses     = list(WorkStatus.objects.filter(admin_id=admin_id).values('id', 'name'))

    # 3-level tree for the Daily Work Log tab: Client → Site → Machines.
    # Only clients that have at least one site are surfaced; only sites
    # that have at least one machine are shown as expandable rows. Empty
    # clients / sites still exist in the DB so the Add-Site / Add-Machine
    # modals can attach to them.
    tree = _build_projects_tree(admin_id)
    clients_flat = list(
        ProjectClient.objects.filter(admin_id=admin_id, is_active=True)
        .values('id', 'name').order_by('name')
    )
    sites_flat = list(
        Site.objects.filter(admin_id=admin_id, is_active=True)
        .values('id', 'name', 'client_id').order_by('name')
    )

    return render(request, 'projects/work_log.html', {
        'machines_json':  script_json(machines),
        'employees_json': script_json(employees),
        'statuses_json':  script_json(statuses),
        'tree_json':      script_json(tree),
        'clients_json':   script_json(clients_flat),
        'sites_json':     script_json(sites_flat),
        # Shared site list (incl. "(No Site)") for the Site filter inputs.
        'site_choice_names': _shared_site_names(admin_id),
        # UX-only gate for the tree's Edit/Delete icon buttons. The
        # authoritative check stays on the endpoints via @admin_required.
        'is_admin':       bool(getattr(request.user, 'is_admin', False)),
    })


def _shared_site_names(admin_id):
    from finance.services.site_cards import site_choice_names
    try:
        return site_choice_names(admin_id)
    except Exception:
        return []


def _build_projects_tree(admin_id):
    """Return a list of {id, name, sites: [{id, name, machines: [...]}]}."""
    clients = list(
        ProjectClient.objects
        .filter(admin_id=admin_id, is_active=True)
        .order_by('name')
    )
    sites = list(
        Site.objects
        .filter(admin_id=admin_id, is_active=True)
        .order_by('name')
    )
    machines = list(
        MachineLocation.objects
        .filter(admin_id=admin_id)
        .order_by('name')
    )

    machines_by_site = {}
    for m in machines:
        machines_by_site.setdefault(m.site_id, []).append(
            {'id': m.id, 'name': m.name}
        )
    sites_by_client = {}
    for s in sites:
        sites_by_client.setdefault(s.client_id, []).append({
            'id':            s.id,
            'name':          s.name,
            'machines':      machines_by_site.get(s.id, []),
            'machine_count': len(machines_by_site.get(s.id, [])),
        })

    tree = []
    for c in clients:
        c_sites = sites_by_client.get(c.id, [])
        tree.append({
            'id':         c.id,
            'name':       c.name,
            'sites':      c_sites,
            'site_count': len(c_sites),
        })
    return tree


# apply_worklog_sideeffect creates every WorkLog with tmp=1. When the employee
# later leaves the machine that 1 stays behind, so on an unlocked row with no
# text and no employees it is not evidence of real content.
_ATTENDANCE_STUB_TMP = 1


def _worklog_has_content(log, qualified_emps):
    """True when a WorkLog holds something a person entered, as opposed to the
    empty row left behind after its employee was moved / marked absent / deleted."""
    return bool(
        getattr(log, 'locked', False)
        or (log.work_details or '').strip()
        or (log.remarks or '').strip()
        or qualified_emps
        or (log.tmp or 0) > _ATTENDANCE_STUB_TMP
    )


def _work_log_json(request, admin_id):
    """
    JSON for the Daily Work Log tab. Read-only: never creates or deletes rows.

    `entries` are the saved WorkLogs. The date-driven view is described by:
      tree                 full Client → Site → Machine registry (fresh)
      visible_machine_ids  machines used on the date (attendance or content)
      prefill              unsaved rows for machines that attendance references
                           but that have no WorkLog yet
      no_machine_sites     {site_id: [employee names]} — site without a machine
      attendance_count     attendance rows of any status on the date
    """
    from attendance.models import AttendanceRecord     # deferred: circular safety
    from attendance.services import _WORKING_STATUSES  # same rule as the sync

    qs = WorkLog.objects.filter(admin_id=admin_id).select_related('location').prefetch_related('employees')

    f_date     = request.GET.get('date', '').strip()
    f_location = request.GET.get('location', '').strip()
    f_site     = request.GET.get('site', '').strip()
    f_remarks  = request.GET.get('remarks', '').strip()

    on_date = None
    if f_date:
        try:
            on_date = date_type.fromisoformat(f_date)
        except ValueError:
            return JsonResponse({'error': 'Invalid date.'}, status=400)
        qs = qs.filter(date=on_date)
    if f_location:
        qs = qs.filter(location_id=f_location)
    if f_site:
        from finance.services.site_cards import site_filter_q
        qs = qs.filter(site_filter_q('site', f_site, contains=True))
    if f_remarks:
        qs = qs.filter(remarks__icontains=f_remarks)

    # Daily Work Log renders exactly one row per MachineLocation. If the
    # DB still holds duplicate WorkLog rows for the same (admin_id, date,
    # location) — possible before migration 0007 runs — the client's
    # `logMap[e.location_id] = e` collapse would silently keep the LAST
    # iterated row (oldest, per Meta.ordering), which is typically the
    # empty stub from a legacy work_log_add / mobile race. Collapse here
    # instead so the JSON carries at most one canonical entry per
    # location: the FIRST hit under Meta.ordering `['-date','-created_at']`
    # — i.e. the newest, which is the row Work Summary displays. Rows
    # whose location was SET_NULL'd (location_id IS NULL) are omitted
    # because they cannot be attached to any machine row on this tab.
    logs_by_loc = {}
    for log in qs:
        if log.location_id and log.location_id not in logs_by_loc:
            logs_by_loc[log.location_id] = log
    logs = list(logs_by_loc.values())

    # Attendance status of every linked employee, in one query (same rule as
    # _attendance_qualified_emps: working status, or no record at all).
    linked_ids = {e.pk for log in logs for e in log.employees.all() if e.employment_type not in _HIDDEN_EMP_TYPES}
    status_map = {}
    if linked_ids:
        status_map = {
            (emp_id, d): status
            for emp_id, d, status in AttendanceRecord.objects.filter(
                employee_id__in=linked_ids, date__in={log.date for log in logs},
            ).values_list('employee_id', 'date', 'status')
        }

    # Attendance on the selected date: machine → [(employee id, name)].
    # One record per employee + date is guaranteed by unique_together.
    att_rows = []
    if on_date:
        att_rows = list(
            AttendanceRecord.objects
            .filter(admin_id=admin_id, date=on_date)
            .exclude(employee__employment_type__in=_HIDDEN_EMP_TYPES)
            .order_by('employee__name')
            .values('employee_id', 'employee__name', 'status',
                    'machine_id', 'site_ref_id', 'working_site')
        )
    working_rows = [r for r in att_rows if r['status'] in _WORKING_STATUSES]
    att_by_machine = {}
    for r in working_rows:
        if r['machine_id']:
            att_by_machine.setdefault(r['machine_id'], []).append(
                (r['employee_id'], r['employee__name'])
            )

    # Paint Team (read-only column): machine → names, for the selected date;
    # (machine, date) → names for every saved row shown.
    paint_dates = {log.date for log in logs}
    if on_date:
        paint_dates.add(on_date)
    paint_map = _paint_team_map(
        admin_id, date_from=min(paint_dates) if paint_dates else None,
        date_to=max(paint_dates) if paint_dates else None,
    ) if paint_dates else {}
    paint_by_machine = {m: n for (m, d), n in paint_map.items() if on_date and d == on_date}

    used_machine_ids = set(att_by_machine) | set(paint_by_machine)
    shown_emp_ids    = set()   # employees already listed on a visible machine
    entries_by_loc   = {}
    for loc_key, log in logs_by_loc.items():
        qualified_emps = [
            e for e in log.employees.all()
            if e.employment_type not in _HIDDEN_EMP_TYPES
            and status_map.get((e.pk, log.date)) in (None, *_WORKING_STATUSES)
        ]
        emp_pairs = [(e.pk, e.name) for e in qualified_emps]
        seen      = {pk for pk, _ in emp_pairs}
        emp_pairs += [p for p in att_by_machine.get(loc_key, []) if p[0] not in seen]
        emp_ids   = [pk for pk, _ in emp_pairs]
        emp_names = [name for _, name in emp_pairs]
        if _worklog_has_content(log, qualified_emps):
            used_machine_ids.add(loc_key)
        if loc_key in used_machine_ids:
            shown_emp_ids.update(emp_ids)
        entries_by_loc[loc_key] = {
            'id':            log.pk,
            'date':          log.date.strftime('%d-%m-%Y'),
            'date_iso':      log.date.isoformat(),
            'location_id':   loc_key,
            'location_name': log.location.name if log.location else '—',
            'site':          log.site or '',
            'work_details':  log.work_details or '',
            'tmp':           len(emp_pairs),
            'remarks':       log.remarks or '',
            'employee_ids':  emp_ids,
            'employee_names': emp_names,
            'paint_team_names': paint_map.get((loc_key, log.date), []),
            'locked':        bool(getattr(log, 'locked', False)),
        }
    entries = [{'sl': i, **e} for i, e in enumerate(entries_by_loc.values(), start=1)]

    tree = _build_projects_tree(admin_id)
    machine_info = {}   # machine id → (name, site name); active registry only
    site_id_by_name = {}
    for c in tree:
        for s in c['sites']:
            site_id_by_name[s['name'].strip().lower()] = s['id']
            for m in s['machines']:
                machine_info[m['id']] = (m['name'], s['name'])
    tree_site_ids = set(site_id_by_name.values())

    prefill = []
    for machine_id in list(att_by_machine) + [m for m in paint_by_machine if m not in att_by_machine]:
        pairs = att_by_machine.get(machine_id, [])
        if machine_id in entries_by_loc or machine_id not in machine_info:
            continue
        name, site_name = machine_info[machine_id]
        shown_emp_ids.update(pk for pk, _ in pairs)
        prefill.append({
            'id':             None,
            'date':           on_date.strftime('%d-%m-%Y'),
            'date_iso':       on_date.isoformat(),
            'location_id':    machine_id,
            'location_name':  name,
            'site':           site_name,
            'work_details':   '',
            'tmp':            len(pairs),
            'remarks':        '',
            'employee_ids':   [pk for pk, _ in pairs],
            'employee_names': [n for _, n in pairs],
            'paint_team_names': paint_by_machine.get(machine_id, []),
            'locked':         False,
        })

    # Site entered but no machine. Employees already listed on a machine (e.g.
    # logged from SPIM Lite) are skipped. Mobile rows carry the site only as
    # `working_site` text, so fall back to matching that against the registry.
    no_machine_sites = {}
    for r in working_rows:
        if r['machine_id'] or r['employee_id'] in shown_emp_ids:
            continue
        site_id = r['site_ref_id'] or site_id_by_name.get(
            (r['working_site'] or '').strip().lower()
        )
        if site_id in tree_site_ids:
            no_machine_sites.setdefault(site_id, []).append(r['employee__name'])

    locations = list(MachineLocation.objects.filter(admin_id=admin_id).values('id', 'name', 'site__name'))
    statuses  = list(WorkStatus.objects.filter(admin_id=admin_id).values('id', 'name'))
    # Include since-deactivated employees who worked on this date, otherwise
    # their chips would render blank.
    employees = list(
        Employee.objects
        .filter(admin_id=admin_id)
        .exclude(employment_type__in=_HIDDEN_EMP_TYPES)
        .filter(Q(status='active') | Q(pk__in=shown_emp_ids))
        .values('id', 'employee_id', 'name', 'employment_type')
    )
    sites = list(
        WorkLog.objects.filter(admin_id=admin_id)
        .values_list('site', flat=True)
        .exclude(site='').distinct().order_by('site')
    )

    return JsonResponse({
        'entries':   entries,
        'locations': locations,
        'sites':     sites,
        'statuses':  statuses,
        'employees': employees,
        'tree':                tree,
        'prefill':             prefill,
        'visible_machine_ids': sorted(used_machine_ids & set(machine_info)),
        'no_machine_sites':    no_machine_sites,
        'attendance_count':    len(att_rows),
        # employee id -> machine id they are marked present at on the date;
        # contract employees may only be picked on that machine.
        'contract_machine':    {str(r['employee_id']): r['machine_id'] for r in working_rows if r['machine_id']},
    })


def _work_summary_json(request, admin_id):
    """Return filtered summary data as JSON for the Work Summary tab."""
    qs = (
        WorkLog.objects
        .filter(admin_id=admin_id)
        .select_related('location', 'location__site', 'location__site__client')
        .prefetch_related('employees')
        # Oldest date first (Meta default is '-date'); same-date tiebreak
        # keeps the Meta's '-created_at'. SL numbers follow this order, and
        # the tab's PDF/Excel buttons export these rows as-is.
        .order_by('date', '-created_at')
    )

    f_date_from = request.GET.get('date_from', '').strip()
    f_date_to   = request.GET.get('date_to', '').strip()
    f_site      = request.GET.get('site', '').strip()
    f_location  = request.GET.get('location', '').strip()
    f_remarks   = request.GET.get('remarks', '').strip()

    # Default range = current 26→25 payroll cycle (same helper the Expense
    # Manager uses). Applied only when the user sent NEITHER date, i.e. first
    # load and Reset; any user-entered date is honoured as-is.
    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist
    _cycle = get_salary_cycle(today_ist())
    if not f_date_from and not f_date_to:
        f_date_from = _cycle['start'].isoformat()
        f_date_to   = _cycle['end'].isoformat()

    if f_date_from:
        qs = qs.filter(date__gte=f_date_from)
    if f_date_to:
        qs = qs.filter(date__lte=f_date_to)
    if f_site:
        from finance.services.site_cards import site_filter_q
        qs = qs.filter(site_filter_q('site', f_site, contains=True))
    if f_location:
        qs = qs.filter(location_id=f_location)
    if f_remarks:
        qs = qs.filter(remarks__icontains=f_remarks)

    logs = list(qs)
    paint_map = _paint_team_map(
        admin_id, machine_ids={l.location_id for l in logs if l.location_id},
        date_from=min((l.date for l in logs), default=None),
        date_to=max((l.date for l in logs), default=None),
    ) if logs else {}
    rows = []
    total_tmp = 0
    for idx, log in enumerate(logs, start=1):
        # TMP = actual linked-employee count for this row, not the legacy
        # stored `tmp` integer (which mobile inserts default to 0).
        # Uses the prefetch_related cache — no extra query per row.
        # Then drop any employee whose attendance for this date is not
        # 'present' / 'half_day' so reports reflect the same business
        # rule the mobile UI uses for the Today's Machine card.
        emps = _attendance_qualified_emps(log.employees.all(), log.date)
        emp_count = len(emps)
        total_tmp += emp_count
        emp_names = ', '.join(e.name for e in emps) or '—'

        # Client / Site derived from the machine's registry FK chain.
        # Legacy rows (machine without a Site FK, or no machine at all)
        # fall back to the freeform WorkLog.site string so the column is
        # never blank for old data.
        machine = log.location
        reg_site = machine.site if machine and machine.site_id else None
        client_name = reg_site.client.name if reg_site and reg_site.client_id else ''
        site_name   = reg_site.name if reg_site else (log.site or '')
        if client_name and site_name:
            client_site_label = f'{client_name} / {site_name}'
        else:
            client_site_label = site_name or (log.site or '—')

        rows.append({
            'id':            log.pk,
            'locked':        bool(getattr(log, 'locked', False)),
            'sl':            idx,
            'date':          log.date.strftime('%d-%m-%Y'),
            # machineId used by the Work Summary "location cell" click →
            # Machine History modal. Nullable for legacy rows saved before
            # the Machine FK existed — client falls back to plain text.
            'machineId':     log.location_id,
            'location_name': log.location.name if log.location else '—',
            # `site` kept verbatim for back-compat consumers; the table
            # itself now renders `client_site_label`.
            'site':              log.site or '—',
            'client_name':       client_name,
            'site_name':         site_name,
            'client_site_label': client_site_label,
            'work_details':  log.work_details or '—',
            'tmp':           emp_count,
            'employees':     emp_names,
            'paint_team':    ', '.join(paint_map.get((log.location_id, log.date), [])) or '—',
            'remarks':       log.remarks or '—',
        })

    locations = list(MachineLocation.objects.filter(admin_id=admin_id).values('id', 'name', 'site__name'))

    return JsonResponse({
        'rows':          rows,
        'total_tmp':     total_tmp,
        'total_entries': len(rows),
        'locations':     locations,
        # Range actually applied + the current cycle, so the tab can prefill
        # Date From/To and show the "current cycle" banner.
        'date_from':     f_date_from,
        'date_to':       f_date_to,
        'cycle_start':   _cycle['start'].isoformat(),
        'cycle_end':     _cycle['end'].isoformat(),
    })


@login_required
@require_POST
def work_log_add(request):
    """AJAX: legacy create endpoint — now routes through the same upsert
    as `work_log_upsert` so the (admin_id, date, location) uniqueness and
    the locked-on-save invariant hold for every write path."""
    try:
        data         = json.loads(request.body)
        admin_id     = get_admin_id(request.user)
        date_str     = (data.get('date') or '').strip()
        location_id  = data.get('location_id') or None
        site         = (data.get('site') or '').strip()
        work_details = (data.get('work_details') or '').strip()
        tmp          = int(data.get('tmp') or 0)
        company_name = (data.get('company_name') or '').strip()
        remarks      = (data.get('remarks') or '').strip()

        if not date_str:
            return JsonResponse({'success': False, 'error': 'Date is required.'})

        location = None
        if location_id:
            location = get_object_or_404(MachineLocation, pk=location_id, admin_id=admin_id)

        existing = WorkLog.objects.filter(
            admin_id=admin_id, date=date_str, location=location,
        ).only('id', 'locked').first()
        if existing and getattr(existing, 'locked', False):
            return JsonResponse({
                'success': False,
                'error':   'Entry is locked. Unlock to edit.',
                'locked':  True,
                'id':      existing.pk,
            })

        log, _created = WorkLog.objects.update_or_create(
            admin_id=admin_id,
            date=date_str,
            location=location,
            defaults={
                'site':         site,
                'work_details': work_details,
                'tmp':          tmp,
                'company_name': company_name,
                'remarks':      remarks,
                'created_by':   request.user,
                'locked':       True,
            },
        )
        bump_work_detail_suggestion(admin_id, work_details, request.user)
        return JsonResponse({'success': True, 'id': log.pk})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@login_required
@require_POST
def work_log_edit(request, pk):
    """AJAX: update an existing WorkLog entry."""
    try:
        admin_id    = get_admin_id(request.user)
        log         = get_object_or_404(WorkLog, pk=pk, admin_id=admin_id)
        if getattr(log, 'locked', False):
            return JsonResponse({'success': False, 'error': 'Entry is locked. Unlock to edit.', 'locked': True})
        data        = json.loads(request.body)
        location_id = data.get('location_id') or None
        location    = None
        if location_id:
            location = get_object_or_404(MachineLocation, pk=location_id, admin_id=admin_id)

        log.date         = data.get('date', log.date)
        log.location     = location
        log.site         = (data.get('site') or '').strip()
        log.work_details = (data.get('work_details') or '').strip()
        log.tmp          = int(data.get('tmp') or 0)
        log.company_name = (data.get('company_name') or '').strip()
        log.remarks      = (data.get('remarks') or '').strip()
        log.save()
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@login_required
@require_POST
def work_log_delete(request, pk):
    """Delete a WorkLog entry via AJAX or form POST."""
    admin_id = get_admin_id(request.user)
    log = get_object_or_404(WorkLog, pk=pk, admin_id=admin_id)
    if getattr(log, 'locked', False):
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'Entry is locked. Unlock to delete.', 'locked': True})
        return redirect('projects:list')
    log.delete()
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'success': True})
    return redirect('projects:list')


@admin_required
@require_POST
def work_log_summary_delete(request, pk):
    """
    AJAX: delete a WorkLog entry from the Work Summary tab.

    Distinct from `work_log_delete` in that this endpoint is admin-only
    (the Summary tab exposes cross-cycle history) and always returns JSON.
    Locked entries are refused with an actionable message pointing the
    admin at the Daily Work Log tab's Unlock control; the M2M links to
    employees are removed automatically by Django's cascade — employees
    themselves are not touched. AttendanceRecord rows referencing the
    same machine + date live in a separate module and are not modified.
    """
    admin_id = get_admin_id(request.user)
    log = get_object_or_404(WorkLog, pk=pk, admin_id=admin_id)
    if getattr(log, 'locked', False):
        return JsonResponse(
            {'success': False,
             'error': 'Cannot delete — this entry is locked. '
                      'Unlock it from the Daily Work Log tab first.'},
            status=400,
        )
    log.delete()
    return JsonResponse({'success': True, 'id': pk})


@login_required
@require_POST
def work_log_upsert(request):
    """AJAX: create or update a WorkLog entry for a specific machine + date (attendance-style save)."""
    try:
        data        = json.loads(request.body)
        admin_id    = get_admin_id(request.user)
        date_str    = (data.get('date') or '').strip()
        location_id = data.get('location_id') or None

        if not date_str:
            return JsonResponse({'success': False, 'error': 'Date is required.'})

        try:
            entry_date = date_type.fromisoformat(date_str)
        except ValueError:
            return JsonResponse({'success': False, 'error': 'Invalid date format.'})

        if entry_date > date_type.today():
            return JsonResponse({'success': False, 'error': 'Future dates are not allowed.'})

        location = None
        if location_id:
            location = get_object_or_404(
                MachineLocation.objects.select_related('site'),
                pk=location_id, admin_id=admin_id,
            )

        # Desktop UI no longer collects site — server derives it from the
        # machine's assigned Site so WorkLog.site stays populated for
        # mobile back-compat. If the client did send a `site` string
        # (legacy path / mobile crossover), it wins so we don't regress
        # anything unexpected. Falls back to '' when the machine has no
        # site (Unassigned parking) or when no machine is attached.
        site_raw = (data.get('site') or '').strip()
        if site_raw:
            site = site_raw
        elif location and location.site_id:
            site = location.site.name
        else:
            site = ''

        work_details = (data.get('work_details') or '').strip()
        tmp          = int(data.get('tmp') or 0)
        remarks      = (data.get('remarks') or '').strip()
        employee_ids = data.get('employee_ids') or []

        # Backend TMP enforcement
        if tmp > 0 and len(employee_ids) > tmp:
            return JsonResponse({
                'success': False,
                'error': f'Employee count ({len(employee_ids)}) exceeds TMP limit ({tmp}).',
            })

        # Contract Employees: no work details; site + machine from attendance.
        _validate_contract_entry(admin_id, entry_date, location, employee_ids, work_details)

        # Machine + date lock: once an entry exists and is locked, block
        # further save/edit until the admin explicitly unlocks it.
        existing = WorkLog.objects.filter(
            admin_id=admin_id, date=date_str, location=location,
        ).only('id', 'locked').first()
        if existing and getattr(existing, 'locked', False):
            return JsonResponse({
                'success': False,
                'error': 'Entry is locked. Unlock to edit.',
                'locked': True,
                'id': existing.pk,
            })

        log, created = WorkLog.objects.update_or_create(
            admin_id=admin_id,
            date=date_str,
            location=location,
            defaults={
                'site':         site,
                'work_details': work_details,
                'tmp':          tmp,
                'remarks':      remarks,
                'created_by':   request.user,
                'locked':       True,
            },
        )

        if employee_ids:
            emps = Employee.objects.filter(pk__in=employee_ids, admin_id=admin_id).exclude(employment_type__in=_HIDDEN_EMP_TYPES)
            log.employees.set(emps)
        else:
            log.employees.clear()

        bump_work_detail_suggestion(admin_id, work_details, request.user)
        return JsonResponse({'success': True, 'id': log.pk, 'created': created})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


def _upsert_one_worklog(row_data, admin_id, user):
    """Shared upsert logic for a single WorkLog row.

    Returns the saved WorkLog instance.  Raises ValueError on
    validation / lock errors, Http404 on missing machine.
    """
    date_str    = (row_data.get('date') or '').strip()
    location_id = row_data.get('location_id') or None

    if not date_str:
        raise ValueError('Date is required.')

    entry_date = date_type.fromisoformat(date_str)
    if entry_date > date_type.today():
        raise ValueError('Future dates are not allowed.')

    location = None
    if location_id:
        location = get_object_or_404(
            MachineLocation.objects.select_related('site'),
            pk=location_id, admin_id=admin_id,
        )

    site_raw = (row_data.get('site') or '').strip()
    if site_raw:
        site = site_raw
    elif location and location.site_id:
        site = location.site.name
    else:
        site = ''

    work_details = (row_data.get('work_details') or '').strip()
    tmp          = int(row_data.get('tmp') or 0)
    remarks      = (row_data.get('remarks') or '').strip()
    employee_ids = row_data.get('employee_ids') or []

    if tmp > 0 and len(employee_ids) > tmp:
        raise ValueError(
            f'Employee count ({len(employee_ids)}) exceeds TMP limit ({tmp}).'
        )

    # Contract Employees: no work details; site + machine from attendance.
    _validate_contract_entry(admin_id, entry_date, location, employee_ids, work_details)

    existing = WorkLog.objects.filter(
        admin_id=admin_id, date=date_str, location=location,
    ).only('id', 'locked').first()
    if existing and getattr(existing, 'locked', False):
        raise ValueError('Entry is locked. Unlock to edit.')

    log, _created = WorkLog.objects.update_or_create(
        admin_id=admin_id,
        date=date_str,
        location=location,
        defaults={
            'site':         site,
            'work_details': work_details,
            'tmp':          tmp,
            'remarks':      remarks,
            'created_by':   user,
            'locked':       True,
        },
    )

    if employee_ids:
        emps = Employee.objects.filter(pk__in=employee_ids, admin_id=admin_id).exclude(employment_type__in=_HIDDEN_EMP_TYPES)
        log.employees.set(emps)
    else:
        log.employees.clear()

    bump_work_detail_suggestion(admin_id, work_details, user)
    return log


@login_required
@require_POST
def work_log_bulk_upsert(request):
    """AJAX: save multiple WorkLog rows in one request (per-row atomic)."""
    try:
        data     = json.loads(request.body)
        rows     = data.get('rows') or []
        admin_id = get_admin_id(request.user)

        if not rows:
            return JsonResponse({'saved': 0, 'failures': []})

        saved    = 0
        failures = []

        for row_data in rows:
            loc_id   = row_data.get('location_id')
            loc_name = row_data.get('location_name', '')
            try:
                _upsert_one_worklog(row_data, admin_id, request.user)
                saved += 1
            except Exception as exc:
                if not loc_name and loc_id:
                    try:
                        loc_name = MachineLocation.objects.values_list(
                            'name', flat=True,
                        ).get(pk=loc_id, admin_id=admin_id)
                    except MachineLocation.DoesNotExist:
                        loc_name = f'Machine #{loc_id}'
                failures.append({
                    'location_id':   loc_id,
                    'location_name': loc_name or f'Machine #{loc_id}',
                    'reason':        str(exc),
                })

        return JsonResponse({'saved': saved, 'failures': failures})
    except Exception as e:
        return JsonResponse(
            {'saved': 0, 'failures': [], 'error': str(e)}, status=400,
        )


@login_required
@require_POST
def work_log_unlock(request, pk):
    """Clear the locked flag on a WorkLog row so the admin can edit/delete."""
    try:
        admin_id = get_admin_id(request.user)
        log = get_object_or_404(WorkLog, pk=pk, admin_id=admin_id)
        log.locked = False
        log.save(update_fields=['locked', 'updated_at'])
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@admin_required
@require_POST
def add_work_status(request):
    """AJAX: add a new WorkStatus option (e.g. Painting, Greasing).

    Retained for backward compatibility. The Work Log UI no longer surfaces
    a "+ Add Status" button — Work Details suggestions grow from actual
    usage via WorkDetailSuggestion. This endpoint stays reachable in case
    external callers or scripts still POST to it.
    """
    try:
        data     = json.loads(request.body)
        admin_id = get_admin_id(request.user)
        name     = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'success': False, 'error': 'Status name is required.'})
        ws, created = WorkStatus.objects.get_or_create(admin_id=admin_id, name=name)
        return JsonResponse({'success': True, 'id': ws.pk, 'name': ws.name, 'created': created})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


def _machine_in_site(admin_id, site_id, name, exclude_pk=None):
    """Machine of this tenant+site whose name equals `name`, ignoring case
    and extra whitespace — the one definition of "same machine" now that a
    name may repeat across sites."""
    key = ' '.join((name or '').split()).lower()
    if not key:
        return None
    qs = MachineLocation.objects.filter(admin_id=admin_id, site_id=site_id)
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    for m in qs.order_by('pk'):
        if ' '.join((m.name or '').split()).lower() == key:
            return m
    return None


@admin_required
@require_POST
def add_machine_location(request):
    """
    AJAX: add a machine under a site, or surface the existing one.

    Behaviour (2026-12 rewrite — shared by the Projects tree and the new
    Attendance "+ Add machine" inline flow):
      * `name` is trimmed; interior whitespace is kept as given.
      * A case-insensitive match (admin, site, trimmed name) returns the
        existing machine with `success=True` — the caller selects it in
        place of a fresh insert, so repeated clicks are idempotent.
      * The same name under a DIFFERENT site is a different machine and is
        created normally (`unique_together=(admin_id, site, name)`).
      * A missing or non-tenant `site_id` yields 400.
    """
    try:
        data     = json.loads(request.body)
        admin_id = get_admin_id(request.user)
        name     = (data.get('name') or '').strip()
        site_id  = data.get('site_id')
        if not name:
            return JsonResponse({'success': False, 'error': 'Machine number is required.'})
        if not site_id:
            return JsonResponse({'success': False, 'error': 'Site is required.'})
        site = get_object_or_404(Site, pk=site_id, admin_id=admin_id)
        # Same name under a DIFFERENT site is allowed (a machine is
        # identified by name + site). Only a same-site match (ignoring case
        # and extra spaces) is returned instead of creating a duplicate.
        same_site_match = _machine_in_site(admin_id, site.pk, name)
        if same_site_match:
            return JsonResponse({
                'success': True, 'id': same_site_match.pk,
                'name':    same_site_match.name,
                'site_id': site.pk, 'created': False,
            })
        name = ' '.join(name.split())
        try:
            with transaction.atomic():
                loc = MachineLocation.objects.create(
                    admin_id=admin_id, name=name, site=site,
                )
        except IntegrityError:
            # Raced with another request; re-read and return it.
            loc = _machine_in_site(admin_id, site.pk, name)
            if not loc:
                return JsonResponse(
                    {'success': False, 'error': 'Could not create machine. Please retry.'},
                    status=500,
                )
            return JsonResponse({
                'success': True, 'id': loc.pk, 'name': loc.name,
                'site_id': loc.site_id, 'created': False,
            })
        return JsonResponse({
            'success': True, 'id': loc.pk, 'name': loc.name,
            'site_id': site.pk, 'created': True,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


# ── New admin endpoints (Projects restructure) ─────────────────────────────

@admin_required
@require_POST
def add_project_client(request):
    """AJAX: create a ProjectClient (Work Log tree Level 1)."""
    try:
        data     = json.loads(request.body)
        admin_id = get_admin_id(request.user)
        name     = (data.get('name') or '').strip()
        is_active = bool(data.get('is_active', True))
        if not name:
            return JsonResponse({'success': False, 'error': 'Client name is required.'})
        existing = ProjectClient.objects.filter(admin_id=admin_id, name__iexact=name).first()
        if existing:
            return JsonResponse({
                'success': False,
                'error':   f'Client "{existing.name}" already exists.',
                'id':      existing.pk,
            })
        c = ProjectClient.objects.create(
            admin_id=admin_id, name=name, is_active=is_active,
        )
        return JsonResponse({
            'success': True, 'id': c.pk, 'name': c.name,
            'is_active': c.is_active, 'created': True,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@admin_required
@require_POST
def add_site(request):
    """AJAX: create a Site under a ProjectClient (Work Log tree Level 2)."""
    try:
        data      = json.loads(request.body)
        admin_id  = get_admin_id(request.user)
        name      = (data.get('name') or '').strip()
        client_id = data.get('client_id')
        if not name:
            return JsonResponse({'success': False, 'error': 'Site name is required.'})
        if not client_id:
            return JsonResponse({'success': False, 'error': 'Client is required.'})
        client = get_object_or_404(ProjectClient, pk=client_id, admin_id=admin_id)
        existing = Site.objects.filter(admin_id=admin_id, name__iexact=name).first()
        if existing:
            return JsonResponse({
                'success': False,
                'error':   f'Site "{existing.name}" already exists.',
                'id':      existing.pk,
            })
        s = Site.objects.create(
            admin_id=admin_id, name=name, client=client, is_active=True,
        )
        return JsonResponse({
            'success': True, 'id': s.pk, 'name': s.name,
            'client_id': client.pk, 'created': True,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@admin_required
@require_POST
def move_site(request, site_id):
    """
    Reassign a Site to a different (active) ProjectClient.

    Both source and target are tenant-scoped by admin_id. The site's
    machines follow implicitly because MachineLocation.site is unchanged
    — only the Client above the Site is swapped.

    Existing AttendanceRecord rows that reference this site via
    `site_ref` are updated to point at the new client too, so the
    Attendance Register does not keep showing the old client. Only
    AttendanceRecord.client is rewritten; .update() bypasses signals
    so attendance/signals.py does not re-run salary or finance logic.
    """
    try:
        data      = json.loads(request.body or b'{}')
        admin_id  = get_admin_id(request.user)
        client_id = data.get('client_id')
        if not client_id:
            return JsonResponse(
                {'success': False, 'error': 'Client is required.'}, status=400,
            )
        site = get_object_or_404(Site, pk=site_id, admin_id=admin_id)
        target = ProjectClient.objects.filter(
            pk=client_id, admin_id=admin_id, is_active=True,
        ).first()
        if not target:
            return JsonResponse(
                {'success': False, 'error': 'Target client not found or inactive.'},
                status=400,
            )
        if site.client_id == target.pk:
            return JsonResponse({
                'success': True, 'changed': False,
                'site_id': site.pk, 'client_id': target.pk,
            })
        with transaction.atomic():
            site.client = target
            site.save(update_fields=['client', 'updated_at'])
            # Sync attendance's cached client FK. UX-only field; signals
            # stay untouched because .update() bypasses them.
            from attendance.models import AttendanceRecord
            AttendanceRecord.objects.filter(
                admin_id=admin_id, site_ref_id=site.pk,
            ).update(client=target)
        return JsonResponse({
            'success': True, 'changed': True,
            'site_id': site.pk, 'client_id': target.pk,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


# ── Add New Site (from Attendance Register) ────────────────────────────────

UNKNOWN_CLIENT_NAME = 'UNKNOWN CLIENT'


@admin_required
@require_POST
def add_client_site(request):
    """AJAX: atomic "Add New Site" for the Attendance Register.

    Payload: {"site_name": "...", "client_name": "" | "..."}

    Rules:
      * site_name is required; trimmed; unique per tenant (case-insensitive).
      * client_name is optional; blank → the tenant's UNKNOWN CLIENT
        (created once, reactivated if inactive). Never renames or touches
        the GENERAL client used by Income/Expense.
      * Existing client (case-insensitive) is reused; reactivated if
        inactive.
      * If a site with that name already exists for this tenant: returned
        as-is with its current client. NEVER moved. If inactive,
        `inactive: true` is set so the UI can warn clearly.
      * Everything runs in ONE transaction so a failure leaves nothing
        half-created. The LocationSite registry row is created too
        (same path as finance.services.site_cards.ensure_site) so the
        legacy Salary / Employee dropdowns pick it up without any
        follow-up save.
    """
    try:
        data        = json.loads(request.body or b'{}')
        admin_id    = get_admin_id(request.user)
        site_name   = (data.get('site_name')   or '').strip()
        client_name = (data.get('client_name') or '').strip()
        if not site_name:
            return JsonResponse(
                {'success': False, 'error': 'Site name is required.'}, status=400,
            )

        with transaction.atomic():
            # 1) Site exists? Reuse without moving it.
            existing = (
                Site.objects
                .filter(admin_id=admin_id, name__iexact=site_name)
                .select_related('client')
                .first()
            )
            if existing:
                return JsonResponse({
                    'success':   True,
                    'created':   False,
                    'existed':   True,
                    'inactive':  (not existing.is_active),
                    'site_id':   existing.pk,
                    'site_name': existing.name,
                    'client_id':   existing.client_id,
                    'client_name': existing.client.name if existing.client_id else '',
                    'message':   (
                        f'Site "{existing.name}" is inactive. Reactivate it in '
                        f'Projects before using it.'
                        if not existing.is_active else
                        f'Site "{existing.name}" already exists under '
                        f'"{existing.client.name if existing.client_id else "—"}".'
                    ),
                })

            # 2) Resolve (or create) the client. Blank → UNKNOWN CLIENT.
            target_client_name = client_name or UNKNOWN_CLIENT_NAME
            client = (
                ProjectClient.objects
                .filter(admin_id=admin_id, name__iexact=target_client_name)
                .first()
            )
            if client is None:
                client = ProjectClient.objects.create(
                    admin_id=admin_id, name=target_client_name, is_active=True,
                )
                client_created = True
            else:
                client_created = False
                if not client.is_active:
                    client.is_active = True
                    client.save(update_fields=['is_active', 'updated_at'])

            # 3) Create the site under that client.
            site = Site.objects.create(
                admin_id=admin_id, name=site_name, client=client, is_active=True,
            )

            # 4) Register in branches.LocationSite so the shared site
            #    selectors (Income, Expense, Salary) pick it up. Same
            #    idempotent path ensure_site uses.
            if not LocationSite.objects.filter(
                admin_id=admin_id, name__iexact=site.name,
            ).exists():
                LocationSite.objects.create(
                    admin_id=admin_id, name=site.name, created_by=request.user,
                )

        return JsonResponse({
            'success':      True,
            'created':      True,
            'existed':      False,
            'inactive':     False,
            'site_id':      site.pk,
            'site_name':    site.name,
            'client_id':    client.pk,
            'client_name':  client.name,
            'client_created': client_created,
        })
    except IntegrityError:
        # Lost a race against a concurrent create — refetch and return it.
        existing = (
            Site.objects
            .filter(admin_id=admin_id, name__iexact=site_name)
            .select_related('client')
            .first()
        )
        if existing:
            return JsonResponse({
                'success':   True,
                'created':   False,
                'existed':   True,
                'inactive':  (not existing.is_active),
                'site_id':   existing.pk,
                'site_name': existing.name,
                'client_id':   existing.client_id,
                'client_name': existing.client.name if existing.client_id else '',
            })
        return JsonResponse(
            {'success': False, 'error': 'Could not create site. Please retry.'},
            status=400,
        )
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@admin_required
@require_POST
def move_machine(request, machine_id):
    """
    Reassign a MachineLocation to a different (active) Site.

    Historical WorkLog.site strings on this machine's past rows are
    intentionally NOT rewritten — they capture what the site was called
    at the time of the log entry. Only future upserts will populate
    WorkLog.site from the machine's new Site.name (see work_log_upsert).
    """
    try:
        data     = json.loads(request.body or b'{}')
        admin_id = get_admin_id(request.user)
        site_id  = data.get('site_id')
        if not site_id:
            return JsonResponse(
                {'success': False, 'error': 'Site is required.'}, status=400,
            )
        machine = get_object_or_404(MachineLocation, pk=machine_id, admin_id=admin_id)
        target = Site.objects.filter(
            pk=site_id, admin_id=admin_id, is_active=True,
        ).select_related('client').first()
        if not target:
            return JsonResponse(
                {'success': False, 'error': 'Target site not found or inactive.'},
                status=400,
            )
        if machine.site_id == target.pk:
            return JsonResponse({
                'success': True, 'changed': False,
                'machine_id': machine.pk, 'site_id': target.pk,
                'client_id': target.client_id,
            })
        clash = _machine_in_site(admin_id, target.pk, machine.name, exclude_pk=machine.pk)
        if clash:
            return JsonResponse({
                'success': False,
                'error': f'Site "{target.name}" already has a machine named '
                         f'"{clash.name}". Rename one of them first — machines '
                         f'are never merged automatically.',
            }, status=400)
        machine.site = target
        machine.save(update_fields=['site'])
        return JsonResponse({
            'success': True, 'changed': True,
            'machine_id': machine.pk, 'site_id': target.pk,
            'client_id': target.client_id,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@admin_required
@require_POST
def edit_project_client(request, client_id):
    """AJAX: rename a ProjectClient and/or toggle is_active."""
    try:
        data      = json.loads(request.body or b'{}')
        admin_id  = get_admin_id(request.user)
        name      = (data.get('name') or '').strip()
        is_active = bool(data.get('is_active', True))
        if not name:
            return JsonResponse(
                {'success': False, 'error': 'Client name is required.'}, status=400,
            )
        client = get_object_or_404(ProjectClient, pk=client_id, admin_id=admin_id)
        dup = (
            ProjectClient.objects
            .filter(admin_id=admin_id, name__iexact=name)
            .exclude(pk=client.pk)
            .first()
        )
        if dup:
            return JsonResponse(
                {'success': False,
                 'error': f'Client "{dup.name}" already exists.'},
                status=400,
            )
        client.name = name
        client.is_active = is_active
        client.save(update_fields=['name', 'is_active', 'updated_at'])
        return JsonResponse({
            'success': True, 'id': client.pk,
            'name': client.name, 'is_active': client.is_active,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@admin_required
@require_POST
def delete_project_client(request, client_id):
    """AJAX: delete a ProjectClient. Blocked while any sites exist under it."""
    try:
        admin_id = get_admin_id(request.user)
        client = get_object_or_404(ProjectClient, pk=client_id, admin_id=admin_id)
        site_count = client.sites.count()  # active AND inactive both block
        if site_count:
            return JsonResponse(
                {'success': False,
                 'error': f'Cannot delete — client has {site_count} site(s). '
                          f'Move or delete them first.'},
                status=400,
            )
        client.delete()
        return JsonResponse({'success': True, 'id': client_id})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@admin_required
@require_POST
def edit_site(request, site_id):
    """AJAX: rename a Site and/or toggle is_active."""
    try:
        data      = json.loads(request.body or b'{}')
        admin_id  = get_admin_id(request.user)
        name      = (data.get('name') or '').strip()
        is_active = bool(data.get('is_active', True))
        if not name:
            return JsonResponse(
                {'success': False, 'error': 'Site name is required.'}, status=400,
            )
        site = get_object_or_404(Site, pk=site_id, admin_id=admin_id)
        # Site names are unique per tenant globally (unique_together on
        # admin_id+name), not per client — validate accordingly.
        dup = (
            Site.objects
            .filter(admin_id=admin_id, name__iexact=name)
            .exclude(pk=site.pk)
            .first()
        )
        if dup:
            return JsonResponse(
                {'success': False, 'error': f'Site "{dup.name}" already exists.'},
                status=400,
            )
        site.name = name
        site.is_active = is_active
        site.save(update_fields=['name', 'is_active', 'updated_at'])
        return JsonResponse({
            'success': True, 'id': site.pk,
            'name': site.name, 'is_active': site.is_active,
            'client_id': site.client_id,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@admin_required
@require_POST
def delete_site(request, site_id):
    """AJAX: delete a Site. Blocked while any machines exist under it."""
    try:
        admin_id = get_admin_id(request.user)
        site = get_object_or_404(Site, pk=site_id, admin_id=admin_id)
        machine_count = site.machines.count()
        if machine_count:
            return JsonResponse(
                {'success': False,
                 'error': f'Cannot delete — site has {machine_count} machine(s). '
                          f'Move or delete them first.'},
                status=400,
            )
        client_id = site.client_id
        site.delete()
        return JsonResponse({'success': True, 'id': site_id, 'client_id': client_id})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@admin_required
@require_POST
def edit_machine(request, machine_id):
    """AJAX: rename a MachineLocation."""
    try:
        data     = json.loads(request.body or b'{}')
        admin_id = get_admin_id(request.user)
        name     = (data.get('name') or '').strip()
        if not name:
            return JsonResponse(
                {'success': False, 'error': 'Machine name is required.'}, status=400,
            )
        machine = get_object_or_404(MachineLocation, pk=machine_id, admin_id=admin_id)
        dup = _machine_in_site(admin_id, machine.site_id, name, exclude_pk=machine.pk)
        if dup:
            return JsonResponse(
                {'success': False,
                 'error': f'Machine "{dup.name}" already exists under this site.'},
                status=400,
            )
        name = ' '.join(name.split())
        machine.name = name
        machine.save(update_fields=['name'])
        return JsonResponse({
            'success': True, 'id': machine.pk,
            'name': machine.name, 'site_id': machine.site_id,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@admin_required
@require_POST
def delete_machine(request, machine_id):
    """AJAX: delete a MachineLocation. Blocked while any WorkLogs reference it."""
    try:
        admin_id = get_admin_id(request.user)
        machine = get_object_or_404(MachineLocation, pk=machine_id, admin_id=admin_id)
        log_count = machine.work_logs.count()  # any date, locked or not
        if log_count:
            noun = 'entry' if log_count == 1 else 'entries'
            return JsonResponse(
                {'success': False,
                 'error': f'Cannot delete — machine has {log_count} work log '
                          f'{noun}. Delete those first.'},
                status=400,
            )
        site_id = machine.site_id
        machine.delete()
        return JsonResponse({'success': True, 'id': machine_id, 'site_id': site_id})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@login_required
def work_details_suggest(request):
    """
    GET /projects/work-details/suggest/?q=<query>
    Returns up to 10 matches ordered by usage_count desc, last_used_at desc.
    Case-insensitive substring match. Also mounted at
    /api/projects/work-details/suggest/ for external callers.
    """
    admin_id = get_admin_id(request.user)
    q = (request.GET.get('q') or '').strip()
    qs = WorkDetailSuggestion.objects.filter(admin_id=admin_id)
    if q:
        qs = qs.filter(text__icontains=q)
    rows = list(
        qs.order_by('-usage_count', '-last_used_at')
          .values_list('text', flat=True)[:10]
    )
    return JsonResponse([{'text': t} for t in rows], safe=False)


@login_required
def machine_monthly_report(request):
    """
    Return machine-wise monthly work-attendance summary as JSON.
    Used by the Work Summary tab to generate downloadable PDF / XLSX reports.

    Required params: year, month, location (MachineLocation pk)
    Optional params: site (text filter)
    """
    import calendar
    from dashboard.models import CompanySettings

    admin_id  = get_admin_id(request.user)
    year_str  = request.GET.get('year',  '').strip()
    month_str = request.GET.get('month', '').strip()
    loc_id    = request.GET.get('location', '').strip()
    site_flt  = request.GET.get('site', '').strip()

    if not (year_str and month_str and loc_id):
        return JsonResponse({'success': False, 'error': 'Year, month, and location are required.'})

    try:
        year  = int(year_str)
        month = int(month_str)
        if not (1 <= month <= 12) or year < 2000:
            raise ValueError
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Invalid year or month.'})

    days_in_month = calendar.monthrange(year, month)[1]

    location = get_object_or_404(MachineLocation, pk=loc_id, admin_id=admin_id)

    qs = (
        WorkLog.objects
        .filter(admin_id=admin_id, location=location,
                date__year=year, date__month=month)
        .prefetch_related('employees')
        .order_by('date')
    )
    if site_flt:
        # Shared helper: "(No Site)" matches blank/NULL WorkLog.site.
        from finance.services.site_cards import site_filter_q
        qs = qs.filter(site_filter_q('site', site_flt, contains=True))

    # day (1–31) → {emp_id_set, work_details, site}
    # TMP is derived from len(emp_ids) at output time below — the stored
    # `tmp` column is mobile-inserted as 0 and no longer reliable.
    day_map = {}
    # ordered dict: emp_id → emp_name  (insertion order = first appearance)
    emp_registry = {}

    for log in qs:
        d = log.date.day
        if d not in day_map:
            day_map[d] = {
                'emp_ids':     set(),
                'work_details': log.work_details or '',
                'site':        log.site or '',
            }
        # Same attendance-aware gate as _work_summary_json: only count
        # employees whose attendance for that date is present/half_day
        # (or absent — i.e. no record yet — permissive default).
        qualified = _attendance_qualified_emps(log.employees.all(), log.date)
        day_map[d]['emp_ids'].update(e.pk for e in qualified)
        day_map[d]['work_details']= log.work_details or day_map[d]['work_details']
        for e in qualified:
            if e.pk not in emp_registry:
                emp_registry[e.pk] = e.name

    # Site header value
    site_header = site_flt or (day_map[min(day_map)]['site'] if day_map else '')

    # Build employee rows: each row has 'cells' list of '' or '✓' for days 1–N
    emp_rows = []
    for sl, (eid, ename) in enumerate(emp_registry.items(), start=1):
        cells = [
            '✓' if (d in day_map and eid in day_map[d]['emp_ids']) else ''
            for d in range(1, days_in_month + 1)
        ]
        emp_rows.append({'sl': sl, 'emp_id': eid, 'name': ename, 'cells': cells})

    # TMP totals row (one value per day) — derived from the unique linked
    # employee count for that day so it stays in sync with employee_names.
    tmp_row = [
        len(day_map[d]['emp_ids']) if d in day_map else ''
        for d in range(1, days_in_month + 1)
    ]

    # Work-details row (one value per day, for reference)
    wd_row = [
        day_map[d]['work_details'] if d in day_map else ''
        for d in range(1, days_in_month + 1)
    ]

    # Paint Team rows (same ✓ grid, from attendance at this machine).
    _pm = _paint_team_map(
        admin_id, machine_ids=[location.pk],
        date_from=date_type(year, month, 1),
        date_to=date_type(year, month, days_in_month),
    )
    _paint_days = {}
    for (_mid, _d), _names in _pm.items():
        for _n in _names:
            _paint_days.setdefault(_n, set()).add(_d.day)
    paint_rows = [
        {'sl': i, 'name': n,
         'cells': ['✓' if d in days else '' for d in range(1, days_in_month + 1)]}
        for i, (n, days) in enumerate(sorted(_paint_days.items()), start=1)
    ]

    company     = CompanySettings.get_settings(admin_id)
    month_names = [
        'January','February','March','April','May','June',
        'July','August','September','October','November','December',
    ]

    return JsonResponse({
        'success':       True,
        'company_name':  company.name if company else '',
        'location':      location.name,
        'site':          site_header,
        'year':          year,
        'month':         month,
        'month_name':    month_names[month - 1],
        'days_in_month': days_in_month,
        'dates':         list(range(1, days_in_month + 1)),
        'emp_rows':      emp_rows,
        'paint_rows':    paint_rows,
        'tmp_row':       tmp_row,
        'wd_row':        wd_row,
    })


# ─── Work Summary export (Task 5 / 2026-05-24) ───────────────────────────────
# Produces XLSX and PDF in the exact layout of the customer-supplied template:
#   Row 1: "Location  (machine nu)" | <machine#> | … | "Month" | <month>
#   Row 2: "Site "                  | <site>
#   Row 3: (blank)(blank) "Date "   repeated across day columns
#   Row 4: "Sl.no" | "Name/Emp Id"  | 1 .. N  (calendar-month days)
#   Row 5..: <sl> | <name>          | "Present" or "" per day
# ─────────────────────────────────────────────────────────────────────────────

def _build_work_summary_matrix(admin_id, year, month, location, site_flt):
    """Shared compute path for the export endpoints — mirrors the JSON view."""
    import calendar
    days_in_month = calendar.monthrange(year, month)[1]
    qs = (
        WorkLog.objects
        .filter(admin_id=admin_id, location=location,
                date__year=year, date__month=month)
        .prefetch_related('employees')
        .order_by('date')
    )
    if site_flt:
        # Shared helper: "(No Site)" matches blank/NULL WorkLog.site.
        from finance.services.site_cards import site_filter_q
        qs = qs.filter(site_filter_q('site', site_flt, contains=True))

    day_map      = {}
    emp_registry = {}
    for log in qs:
        d = log.date.day
        if d not in day_map:
            day_map[d] = {'emp_ids': set(), 'site': log.site or ''}
        # Mirror the attendance gate used by the JSON summary endpoints so
        # XLSX / PDF exports show the same employee set as the screen view.
        qualified = _attendance_qualified_emps(log.employees.all(), log.date)
        day_map[d]['emp_ids'].update(e.pk for e in qualified)
        for e in qualified:
            if e.pk not in emp_registry:
                emp_registry[e.pk] = (e.employee_id or '', e.name)

    site_header = site_flt or (day_map[min(day_map)]['site'] if day_map else '')
    rows = []
    for sl, (eid, (emp_code, ename)) in enumerate(emp_registry.items(), start=1):
        cells = [
            'Present' if (d in day_map and eid in day_map[d]['emp_ids']) else ''
            for d in range(1, days_in_month + 1)
        ]
        # "Name/Emp Id" column: name + emp code if known
        label = f"{ename} ({emp_code})" if emp_code else ename
        rows.append({'sl': sl, 'name': label, 'cells': cells})

    # Paint Team rows (from attendance at this machine), appended by the
    # exporters under a "Paint Team" separator.
    pm = _paint_team_map(
        admin_id, machine_ids=[location.pk],
        date_from=date_type(year, month, 1),
        date_to=date_type(year, month, days_in_month),
    )
    paint_days = {}
    for (_mid, d), names in pm.items():
        for n in names:
            paint_days.setdefault(n, set()).add(d.day)
    paint_rows = [
        {'sl': i, 'name': n,
         'cells': ['Present' if d in days else '' for d in range(1, days_in_month + 1)]}
        for i, (n, days) in enumerate(sorted(paint_days.items()), start=1)
    ]

    return days_in_month, site_header, rows, paint_rows


@login_required
def machine_monthly_report_export(request):
    """
    GET /projects/report/machine-monthly/export/?year=&month=&location=&site=&format=xlsx|pdf
    Returns the work summary as a downloadable file using the customer template.
    """
    from django.http import HttpResponse
    from io import BytesIO

    admin_id  = get_admin_id(request.user)
    fmt       = (request.GET.get('format') or 'xlsx').lower()
    year_str  = request.GET.get('year',  '').strip()
    month_str = request.GET.get('month', '').strip()
    loc_id    = request.GET.get('location', '').strip()
    site_flt  = request.GET.get('site', '').strip()

    if not (year_str and month_str and loc_id):
        return HttpResponse('Year, month, and location are required.', status=400)
    try:
        year  = int(year_str)
        month = int(month_str)
        if not (1 <= month <= 12) or year < 2000:
            raise ValueError
    except ValueError:
        return HttpResponse('Invalid year or month.', status=400)

    location = get_object_or_404(MachineLocation, pk=loc_id, admin_id=admin_id)
    days_in_month, site_header, rows, paint_rows = _build_work_summary_matrix(
        admin_id, year, month, location, site_flt,
    )
    month_names = ['January','February','March','April','May','June',
                   'July','August','September','October','November','December']
    month_name = month_names[month - 1]
    fname_base = f"work-summary-{location.name}-{year}-{month:02d}"

    if fmt == 'xlsx':
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = 'Work Summary'

        # Row 1: Location (machine nu) | <machine> | ... | Month | <month_name>
        ws.cell(row=1, column=1, value='Location  (machine nu)').font = Font(bold=True)
        ws.cell(row=1, column=2, value=f'{location.name} - {location.site.name}')
        ws.cell(row=1, column=6, value='Month').font = Font(bold=True)
        ws.cell(row=1, column=7, value=month_name)
        # Row 2: Site
        ws.cell(row=2, column=1, value='Site ').font = Font(bold=True)
        ws.cell(row=2, column=2, value=site_header)
        # Row 3: Date header label across day columns
        for i in range(days_in_month):
            ws.cell(row=3, column=3 + i, value='Date ').font = Font(bold=True)
        # Row 4: Sl.no | Name/Emp Id | day numbers
        ws.cell(row=4, column=1, value='Sl.no').font = Font(bold=True)
        ws.cell(row=4, column=2, value='Name/Emp Id').font = Font(bold=True)
        for i in range(days_in_month):
            ws.cell(row=4, column=3 + i, value=i + 1).font = Font(bold=True)
        # Rows 5+: employee rows
        thin   = Side(style='thin', color='CCCCCC')
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        for ri, r in enumerate(rows, start=5):
            ws.cell(row=ri, column=1, value=r['sl'])
            ws.cell(row=ri, column=2, value=r['name'])
            for ci, val in enumerate(r['cells']):
                ws.cell(row=ri, column=3 + ci, value=val)
        # Paint Team block (separate section under the employee rows)
        next_row = 5 + len(rows)
        if paint_rows:
            ws.cell(row=next_row, column=2, value='Paint Team').font = Font(bold=True)
            next_row += 1
            for r in paint_rows:
                ws.cell(row=next_row, column=1, value=r['sl'])
                ws.cell(row=next_row, column=2, value=r['name'])
                for ci, val in enumerate(r['cells']):
                    ws.cell(row=next_row, column=3 + ci, value=val)
                next_row += 1
        # Light border + sizing
        last_row = max(4, next_row - 1)
        last_col = 2 + days_in_month
        for rr in range(1, last_row + 1):
            for cc in range(1, last_col + 1):
                ws.cell(row=rr, column=cc).border = border
        ws.column_dimensions[get_column_letter(1)].width = 7
        ws.column_dimensions[get_column_letter(2)].width = 28
        for cc in range(3, last_col + 1):
            ws.column_dimensions[get_column_letter(cc)].width = 10

        buf = BytesIO()
        wb.save(buf)
        resp = HttpResponse(
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        resp['Content-Disposition'] = f'attachment; filename="{fname_base}.xlsx"'
        return resp

    if fmt == 'pdf':
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A3, landscape
        from reportlab.lib.units import cm
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
        buf = BytesIO()
        doc = SimpleDocTemplate(
            buf, pagesize=landscape(A3),
            leftMargin=1*cm, rightMargin=1*cm, topMargin=1*cm, bottomMargin=1*cm,
        )

        # Build table data mirroring the XLSX layout.
        header_top = ['Location  (machine nu)', f'{location.name} - {location.site.name}'] + ['']*(days_in_month + 0 - 4) + ['Month', month_name]
        # Pad to total columns = 2 + days_in_month
        total_cols = 2 + days_in_month
        if len(header_top) < total_cols:
            header_top += [''] * (total_cols - len(header_top))
        else:
            header_top = header_top[:total_cols]

        site_row = ['Site ', site_header] + [''] * (total_cols - 2)
        date_label_row = ['', ''] + ['Date '] * days_in_month
        day_num_row    = ['Sl.no', 'Name/Emp Id'] + list(range(1, days_in_month + 1))
        data = [header_top, site_row, date_label_row, day_num_row]
        for r in rows:
            data.append([r['sl'], r['name']] + r['cells'])
        paint_hdr_idx = None
        if paint_rows:
            paint_hdr_idx = len(data)
            data.append(['', 'Paint Team'] + [''] * days_in_month)
            for r in paint_rows:
                data.append([r['sl'], r['name']] + r['cells'])

        # Column widths: small for sl, wide for name, even for days
        col_widths = [1.2*cm, 5*cm] + [1.1*cm] * days_in_month
        t = Table(data, colWidths=col_widths, repeatRows=4)
        t.setStyle(TableStyle([
            ('FONTNAME',    (0,0), (-1,-1), 'Helvetica'),
            ('FONTSIZE',    (0,0), (-1,-1), 8),
            ('FONTNAME',    (0,0), (-1,3),  'Helvetica-Bold'),
            ('BACKGROUND',  (0,3), (-1,3),  colors.HexColor('#F1F5F9')),
            ('GRID',        (0,0), (-1,-1), 0.3, colors.HexColor('#CBD5E1')),
            ('ALIGN',       (2,3), (-1,-1), 'CENTER'),
            ('VALIGN',      (0,0), (-1,-1), 'MIDDLE'),
        ]))
        if paint_hdr_idx is not None:
            t.setStyle(TableStyle([
                ('FONTNAME',   (0, paint_hdr_idx), (-1, paint_hdr_idx), 'Helvetica-Bold'),
                ('BACKGROUND', (0, paint_hdr_idx), (-1, paint_hdr_idx), colors.HexColor('#F1F5F9')),
            ]))
        doc.build([t])
        resp = HttpResponse(buf.getvalue(), content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="{fname_base}.pdf"'
        return resp

    return HttpResponse('Unsupported format. Use ?format=xlsx or pdf.', status=400)


# ─── Machine history modal + downloads (2026-07) ───────────────────────────
# Backs the "click a machine name in Work Summary" flow. Full history for
# the machine across ALL dates, tenant-scoped, sorted date DESC then id
# DESC. The JSON endpoint caps at 500 rows (with a `truncated` flag) so a
# 5-year-old machine doesn't push a 20 MB payload to the browser; the
# downloads intentionally return the *full* history since a file is meant
# for offline archival.
_MACHINE_HISTORY_JSON_CAP = 500


def _machine_history_entries(admin_id, machine, cap=None):
    """
    Shared queryset builder for the machine-history modal + downloads.
    Returns (entries_list, total_count, truncated_bool). When `cap` is
    given and the total exceeds it, only the newest `cap` entries are
    materialised. Employee filtering matches _work_summary_json (only
    attendance-qualified names surface in the display list).
    """
    base_qs = (
        WorkLog.objects
        .filter(admin_id=admin_id, location=machine)
        .prefetch_related('employees')
        .order_by('-date', '-id')
    )
    total = base_qs.count()
    truncated = bool(cap and total > cap)
    qs = base_qs[:cap] if cap else base_qs

    qs = list(qs)
    paint_map = _paint_team_map(
        admin_id, machine_ids=[machine.pk],
        date_from=min((l.date for l in qs), default=None),
        date_to=max((l.date for l in qs), default=None),
    ) if qs else {}
    entries = []
    for log in qs:
        emps = _attendance_qualified_emps(log.employees.all(), log.date)
        entries.append({
            'id':           log.pk,
            'date':         log.date.strftime('%d-%m-%Y'),
            'date_iso':     log.date.isoformat(),
            'work_details': log.work_details or '',
            'tmp':          len(emps),
            'employees':    [e.name for e in emps],
            'paint_team':   paint_map.get((machine.pk, log.date), []),
            'remarks':      log.remarks or '',
            'locked':       bool(getattr(log, 'locked', False)),
        })
    return entries, total, truncated


@login_required
def machine_history_json(request, machine_id):
    """
    GET /projects/machine/<id>/history/
    Returns the machine's full WorkLog history (date DESC, cap 500).
    """
    admin_id = get_admin_id(request.user)
    machine = get_object_or_404(
        MachineLocation.objects.select_related('site', 'site__client'),
        pk=machine_id, admin_id=admin_id,
    )
    entries, total, truncated = _machine_history_entries(
        admin_id, machine, cap=_MACHINE_HISTORY_JSON_CAP,
    )
    payload = {
        'machine': {
            'id':          machine.pk,
            'name':        machine.name,
            'site_name':   machine.site.name if machine.site_id else '',
            'client_name': machine.site.client.name if machine.site_id and machine.site.client_id else '',
        },
        'entries': entries,
        'total':   total,
    }
    if truncated:
        payload['truncated'] = True
        payload['shown']     = len(entries)
    return JsonResponse(payload)


@login_required
def machine_history_download(request, machine_id):
    """
    GET /projects/machine/<id>/history/download/?format=xlsx|pdf
    Full history (no cap) rendered as an XLSX or PDF file. Uses the same
    openpyxl / reportlab libraries as machine_monthly_report_export so the
    project doesn't grow a new dependency for this one screen.
    """
    from django.http import HttpResponse
    from io import BytesIO
    from datetime import date as _date

    admin_id = get_admin_id(request.user)
    machine = get_object_or_404(
        MachineLocation.objects.select_related('site', 'site__client'),
        pk=machine_id, admin_id=admin_id,
    )
    fmt = (request.GET.get('format') or 'xlsx').lower()
    entries, total, _ = _machine_history_entries(admin_id, machine, cap=None)

    client_name = machine.site.client.name if machine.site_id and machine.site.client_id else ''
    site_name   = machine.site.name if machine.site_id else ''
    site_path   = f'{client_name} / {site_name}' if client_name and site_name else (client_name or site_name or '—')
    today_iso   = _date.today().strftime('%Y-%m-%d')
    # Filename-safe machine name (spaces + slashes + colons stripped).
    safe_name   = ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in machine.name).strip('_') or 'machine'
    fname_base  = f'{safe_name}_worklog_history_{today_iso}'

    if fmt == 'xlsx':
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = 'Machine History'

        thin   = Side(style='thin', color='CCCCCC')
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        header_fill = PatternFill('solid', fgColor='F1F5F9')

        # Title block (rows 1-3)
        ws.cell(row=1, column=1, value=f'Machine: {machine.name} - {machine.site.name}').font = Font(bold=True, size=13)
        ws.cell(row=2, column=1, value=f'Site: {site_path}').font = Font(bold=True)
        ws.cell(row=3, column=1, value=f'Generated: {today_iso}  •  Entries: {total}').font = Font(italic=True, color='64748B')

        # Column headers (row 5)
        headers = ['SL', 'Date', 'Work Details', 'TMP', 'Employees', 'Paint Team', 'Remarks']
        for ci, h in enumerate(headers, start=1):
            cell = ws.cell(row=5, column=ci, value=h)
            cell.font = Font(bold=True)
            cell.fill = header_fill
            cell.alignment = Alignment(vertical='center')

        # Data rows
        for ri, entry in enumerate(entries, start=6):
            ws.cell(row=ri, column=1, value=ri - 5)
            ws.cell(row=ri, column=2, value=entry['date'])
            ws.cell(row=ri, column=3, value=entry['work_details']).alignment = Alignment(wrap_text=True, vertical='top')
            ws.cell(row=ri, column=4, value=entry['tmp']).alignment = Alignment(horizontal='center')
            ws.cell(row=ri, column=5, value=', '.join(entry['employees'])).alignment = Alignment(wrap_text=True, vertical='top')
            ws.cell(row=ri, column=6, value=', '.join(entry['paint_team'])).alignment = Alignment(wrap_text=True, vertical='top')
            ws.cell(row=ri, column=7, value=entry['remarks']).alignment = Alignment(wrap_text=True, vertical='top')

        last_row = max(5, 5 + len(entries))
        for rr in range(5, last_row + 1):
            for cc in range(1, len(headers) + 1):
                ws.cell(row=rr, column=cc).border = border

        widths = [6, 14, 42, 8, 42, 30, 30]
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w

        buf = BytesIO()
        wb.save(buf)
        resp = HttpResponse(
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        resp['Content-Disposition'] = f'attachment; filename="{fname_base}.xlsx"'
        return resp

    if fmt == 'pdf':
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.units import cm
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.enums import TA_LEFT

        buf = BytesIO()
        doc = SimpleDocTemplate(
            buf, pagesize=landscape(A4),
            leftMargin=1*cm, rightMargin=1*cm, topMargin=1*cm, bottomMargin=1*cm,
        )
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            'TitleBold', parent=styles['Normal'],
            fontName='Helvetica-Bold', fontSize=14, spaceAfter=4, alignment=TA_LEFT,
        )
        sub_style = ParagraphStyle(
            'Sub', parent=styles['Normal'],
            fontName='Helvetica', fontSize=9, textColor=colors.HexColor('#475569'), spaceAfter=8,
        )
        cell_style = ParagraphStyle(
            'Cell', parent=styles['Normal'], fontName='Helvetica', fontSize=8, leading=10,
        )

        story = [
            Paragraph(f'Machine: {machine.name} - {machine.site.name} — Work Log History', title_style),
            Paragraph(f'Site: {site_path} &nbsp;•&nbsp; Generated: {today_iso} &nbsp;•&nbsp; Entries: {total}', sub_style),
            Spacer(1, 4),
        ]

        def _wrap(txt):
            # Paragraph handles wrap; escape angle brackets so reportlab
            # doesn't try to parse embedded markup in user text.
            safe = (txt or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            return Paragraph(safe or '—', cell_style)

        headers = ['SL', 'Date', 'Work Details', 'TMP', 'Employees', 'Paint Team', 'Remarks']
        data = [headers]
        for i, entry in enumerate(entries, start=1):
            data.append([
                str(i),
                entry['date'],
                _wrap(entry['work_details']),
                str(entry['tmp']),
                _wrap(', '.join(entry['employees'])),
                _wrap(', '.join(entry['paint_team'])),
                _wrap(entry['remarks']),
            ])
        col_widths = [1.0*cm, 2.4*cm, 7.0*cm, 1.2*cm, 6.5*cm, 4.5*cm, 5.0*cm]
        t = Table(data, colWidths=col_widths, repeatRows=1)
        t.setStyle(TableStyle([
            ('FONTNAME',   (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE',   (0, 0), (-1, 0), 9),
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#F1F5F9')),
            ('GRID',       (0, 0), (-1, -1), 0.3, colors.HexColor('#CBD5E1')),
            ('VALIGN',     (0, 0), (-1, -1), 'TOP'),
            ('ALIGN',      (0, 0), (1, -1), 'CENTER'),  # SL + Date center
            ('ALIGN',      (3, 0), (3, -1), 'CENTER'),  # TMP center
            ('FONTSIZE',   (0, 1), (-1, -1), 8),
        ]))
        story.append(t)
        if not entries:
            story.append(Paragraph('No work log entries yet for this machine.', sub_style))
        doc.build(story)
        resp = HttpResponse(buf.getvalue(), content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="{fname_base}.pdf"'
        return resp

    return HttpResponse('Unsupported format. Use ?format=xlsx or pdf.', status=400)


# ═══════════════════════════════════════════════════════════════════════════
# [TEMP-DEBUG-WORKLOG-PAGE]  Admin-only diagnostic — remove after RCA.
# Route: /projects/debug/worklog/
# ═══════════════════════════════════════════════════════════════════════════
@login_required
def _debug_worklog(request):
    from django.http import HttpResponse
    from django.utils.html import escape as _esc
    from datetime import date as _date_type
    import json as _json

    if not getattr(request.user, 'is_admin', False):
        return HttpResponse('Forbidden', status=403)

    admin_id = get_admin_id(request.user)

    q_date = (request.GET.get('date') or '').strip()
    q_loc  = (request.GET.get('location_id') or '').strip()

    machines_all = list(
        MachineLocation.objects.all().values('id', 'admin_id', 'name').order_by('admin_id', 'name')
    )

    def _fmt(v):
        if v is None:
            return '<em style="color:#888">NULL</em>'
        return _esc(str(v))

    body = []
    body.append('<!doctype html><meta charset="utf-8"><title>WorkLog Debug</title>')
    body.append('<style>body{font-family:monospace;padding:1rem;background:#0f172a;color:#e2e8f0}'
                'table{border-collapse:collapse;margin:0.5rem 0;background:#1e293b}'
                'th,td{border:1px solid #334155;padding:.35rem .6rem;vertical-align:top;font-size:12px}'
                'th{background:#334155;text-align:left}'
                'h2{margin-top:1.6rem;color:#93c5fd;border-bottom:1px solid #334155;padding-bottom:.25rem}'
                'code,pre{background:#020617;color:#a5f3fc;padding:.15rem .3rem;border-radius:3px}'
                'pre{padding:.75rem;white-space:pre-wrap;word-break:break-all}'
                '.warn{color:#fca5a5;font-weight:bold}'
                '.ok{color:#86efac}'
                'form{background:#1e293b;padding:1rem;border-radius:6px;margin-bottom:1rem}'
                'input,select,button{padding:.4rem .6rem;background:#0f172a;color:#e2e8f0;border:1px solid #475569;border-radius:4px;font-family:inherit}'
                'button{background:#3b82f6;cursor:pointer;border-color:#3b82f6}'
                '</style>')
    body.append('<h1>WorkLog Debug — TEMPORARY</h1>')
    body.append(f'<p><strong>request.user</strong>: pk={request.user.pk}, email={_esc(getattr(request.user,"email","") or "")}, '
                f'role={_esc(getattr(request.user,"role","") or "")}, '
                f'user.admin_id (field)={_fmt(getattr(request.user,"admin_id", None))}<br>'
                f'<strong>get_admin_id(request.user)</strong> = <code>{_esc(admin_id)}</code></p>')

    # Form
    body.append('<form method="get">')
    body.append(f'<label>Date <input type="date" name="date" value="{_esc(q_date)}" required></label> &nbsp; ')
    body.append('<label>Machine <select name="location_id" required>')
    body.append('<option value="">— select —</option>')
    for m in machines_all:
        sel = ' selected' if str(m['id']) == q_loc else ''
        body.append(f'<option value="{m["id"]}"{sel}>#{m["id"]} — {_esc(m["name"])} '
                    f'(admin_id={_esc(m["admin_id"])})</option>')
    body.append('</select></label> &nbsp; <button type="submit">Diagnose</button>')
    body.append('</form>')

    if not (q_date and q_loc):
        return HttpResponse(''.join(body))

    # === A. current admin_id ===
    body.append('<h2>A. Current admin_id</h2>')
    body.append(f'<pre>{_esc(admin_id)}</pre>')

    # === B. MachineLocation ===
    try:
        loc_pk = int(q_loc)
    except (TypeError, ValueError):
        body.append('<p class="warn">Invalid location_id.</p>')
        return HttpResponse(''.join(body))

    m_obj = MachineLocation.objects.filter(pk=loc_pk).first()
    body.append('<h2>B. MachineLocation</h2>')
    if not m_obj:
        body.append(f'<p class="warn">MachineLocation pk={loc_pk} DOES NOT EXIST.</p>')
    else:
        body.append('<table><tr><th>id</th><th>name</th><th>admin_id</th>'
                    '<th>tenant match with request?</th></tr>')
        tenant_match = (m_obj.admin_id == admin_id)
        cls = 'ok' if tenant_match else 'warn'
        body.append(f'<tr><td>{m_obj.pk}</td><td>{_esc(m_obj.name)}</td>'
                    f'<td>{_esc(m_obj.admin_id)}</td>'
                    f'<td class="{cls}">{"YES" if tenant_match else "NO — cross-tenant"}</td></tr></table>')
        siblings = MachineLocation.objects.filter(name=m_obj.name).exclude(pk=m_obj.pk)
        if siblings.exists():
            body.append('<p class="warn">Other MachineLocation rows with the same name:</p><table>'
                        '<tr><th>id</th><th>admin_id</th><th>name</th></tr>')
            for s in siblings:
                body.append(f'<tr><td>{s.pk}</td><td>{_esc(s.admin_id)}</td><td>{_esc(s.name)}</td></tr>')
            body.append('</table>')

    # === C. Every WorkLog row for (admin_id, date, location_id=loc_pk) ===
    body.append('<h2>C. WorkLog rows for (current admin_id, chosen date, chosen location)</h2>')
    match_qs = (
        WorkLog.objects
        .filter(admin_id=admin_id, date=q_date, location_id=loc_pk)
        .prefetch_related('employees')
        .order_by('pk')
    )
    match_count = match_qs.count()
    body.append(f'<p>Row count = <code>{match_count}</code></p>')
    if match_count:
        body.append('<table><tr>'
                    '<th>pk</th><th>admin_id</th><th>location_id</th><th>date</th>'
                    '<th>site</th><th>work_details</th><th>tmp</th><th>remarks</th>'
                    '<th>locked</th><th>created_at</th><th>updated_at</th><th>employees</th>'
                    '</tr>')
        for w in match_qs:
            emps = list(w.employees.values_list('pk', 'employee_id', 'name'))
            body.append('<tr>'
                        f'<td>{w.pk}</td>'
                        f'<td>{_esc(w.admin_id)}</td>'
                        f'<td>{_fmt(w.location_id)}</td>'
                        f'<td>{_esc(str(w.date))}</td>'
                        f'<td>{_esc(w.site)}</td>'
                        f'<td>{_esc(w.work_details)}</td>'
                        f'<td>{w.tmp}</td>'
                        f'<td>{_esc(w.remarks)}</td>'
                        f'<td>{_fmt(getattr(w,"locked","MISSING"))}</td>'
                        f'<td>{_esc(str(w.created_at))}</td>'
                        f'<td>{_esc(str(w.updated_at))}</td>'
                        f'<td>{_esc(str(emps))}</td>'
                        '</tr>')
        body.append('</table>')

    # Also list every WorkLog for this date across all locations and admin_ids
    body.append('<h2>C-extra. All WorkLog rows on this date (any admin_id, any location)</h2>')
    all_on_date = (
        WorkLog.objects.filter(date=q_date).prefetch_related('employees').order_by('pk')
    )
    body.append(f'<p>Row count on {_esc(q_date)} = <code>{all_on_date.count()}</code></p>')
    if all_on_date.exists():
        body.append('<table><tr>'
                    '<th>pk</th><th>admin_id</th><th>location_id</th><th>site</th>'
                    '<th>work_details</th><th>locked</th><th>created_at</th></tr>')
        for w in all_on_date:
            row_tenant = 'ok' if w.admin_id == admin_id else 'warn'
            row_loc    = 'ok' if w.location_id == loc_pk else 'warn'
            body.append('<tr>'
                        f'<td>{w.pk}</td>'
                        f'<td class="{row_tenant}">{_esc(w.admin_id)}</td>'
                        f'<td class="{row_loc}">{_fmt(w.location_id)}</td>'
                        f'<td>{_esc(w.site)}</td>'
                        f'<td>{_esc(w.work_details)}</td>'
                        f'<td>{_fmt(getattr(w,"locked","MISSING"))}</td>'
                        f'<td>{_esc(str(w.created_at))}</td>'
                        '</tr>')
        body.append('</table>')

    # === D. Exact JSON that _work_log_json would return ===
    body.append('<h2>D. Exact JSON _work_log_json returns for this date</h2>')
    try:
        from django.test import RequestFactory as _RF
        _rf = _RF()
        _fake = _rf.get('/projects/', {'format': 'json', 'tab': 'log', 'date': q_date})
        _fake.user = request.user
        _fake.headers = {'X-Requested-With': 'XMLHttpRequest'}
        _resp = _work_log_json(_fake, admin_id)
        _payload = _json.loads(_resp.content.decode())
    except Exception as _e:
        _payload = {'ERROR': str(_e)}
    body.append(f'<pre>{_esc(_json.dumps(_payload, indent=2, default=str))}</pre>')

    entries_for_loc = [e for e in _payload.get('entries', []) if e.get('location_id') == loc_pk]
    body.append(f'<p>Entries in payload matching location_id=<code>{loc_pk}</code>: '
                f'<code>{len(entries_for_loc)}</code></p>')

    # === E. Duplicate detection ===
    body.append('<h2>E. Duplicate rows for (admin_id, date, location_id)</h2>')
    if match_count > 1:
        body.append(f'<p class="warn">DUPLICATES DETECTED — {match_count} rows share this key.</p>')
    else:
        body.append('<p class="ok">No duplicates for this key.</p>')

    # === F. Which row _work_log_json selects as canonical ===
    body.append('<h2>F. Canonical row picked by _work_log_json</h2>')
    if entries_for_loc:
        body.append(f'<pre>{_esc(_json.dumps(entries_for_loc[0], indent=2, default=str))}</pre>')
    else:
        body.append('<p class="warn">_work_log_json returned NO entry for this location_id.</p>')

    # === G. Locked state ===
    body.append('<h2>G. Locked state of the matching row</h2>')
    if match_qs.exists():
        for w in match_qs:
            body.append(f'<p>pk={w.pk} → locked=<code>{_fmt(getattr(w,"locked","MISSING"))}</code></p>')
    else:
        body.append('<p>No matching row.</p>')

    # === H. Orphan rows (location_id IS NULL) on this date ===
    body.append('<h2>H. Orphan WorkLogs on this date (location_id IS NULL)</h2>')
    orphans = WorkLog.objects.filter(date=q_date, location__isnull=True)
    body.append(f'<p>count = <code>{orphans.count()}</code></p>')
    if orphans.exists():
        body.append('<table><tr><th>pk</th><th>admin_id</th><th>site</th><th>work_details</th>'
                    '<th>remarks</th><th>tmp</th><th>locked</th><th>created_at</th></tr>')
        for w in orphans:
            body.append('<tr>'
                        f'<td>{w.pk}</td><td>{_esc(w.admin_id)}</td><td>{_esc(w.site)}</td>'
                        f'<td>{_esc(w.work_details)}</td><td>{_esc(w.remarks)}</td>'
                        f'<td>{w.tmp}</td><td>{_fmt(getattr(w,"locked","MISSING"))}</td>'
                        f'<td>{_esc(str(w.created_at))}</td></tr>')
        body.append('</table>')

    # === I. Queryset count from the exact filter _work_log_json uses ===
    body.append('<h2>I. Exact queryset count used by _work_log_json (admin_id + date filter only)</h2>')
    daily_qs = WorkLog.objects.filter(admin_id=admin_id, date=q_date)
    body.append(f'<p>count = <code>{daily_qs.count()}</code></p>')
    if daily_qs.exists():
        body.append('<table><tr><th>pk</th><th>location_id</th><th>site</th>'
                    '<th>work_details</th><th>locked</th><th>created_at</th></tr>')
        for w in daily_qs.order_by('-created_at'):
            body.append('<tr>'
                        f'<td>{w.pk}</td><td>{_fmt(w.location_id)}</td><td>{_esc(w.site)}</td>'
                        f'<td>{_esc(w.work_details)}</td>'
                        f'<td>{_fmt(getattr(w,"locked","MISSING"))}</td>'
                        f'<td>{_esc(str(w.created_at))}</td></tr>')
        body.append('</table>')

    # === J. What Work Summary would show for this date ===
    body.append('<h2>J. Rows Work Summary would display for date_from=date_to=this date</h2>')
    try:
        _fake2 = _rf.get('/projects/', {'format': 'json', 'tab': 'summary',
                                        'date_from': q_date, 'date_to': q_date})
        _fake2.user = request.user
        _fake2.headers = {'X-Requested-With': 'XMLHttpRequest'}
        _resp2 = _work_summary_json(_fake2, admin_id)
        _sum_payload = _json.loads(_resp2.content.decode())
    except Exception as _e:
        _sum_payload = {'ERROR': str(_e)}
    body.append(f'<pre>{_esc(_json.dumps(_sum_payload, indent=2, default=str))}</pre>')

    sum_rows_for_loc = [
        r for r in _sum_payload.get('rows', [])
        if m_obj and r.get('location_name') == m_obj.name
    ]
    body.append(f'<p>Summary rows matching this location by name: '
                f'<code>{len(sum_rows_for_loc)}</code></p>')

    return HttpResponse(''.join(body))

