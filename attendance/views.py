from django.shortcuts import render
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, HttpResponseForbidden
from django.core.exceptions import MultipleObjectsReturned, ValidationError
from django.db import transaction
from django.db.models import Count
from employees.models import Employee
from accounts.views import get_admin_id
from accounts.date_utils import validate_not_future
from projects.models import MachineLocation, ProjectClient, Site
from .models import AttendanceRecord
from .services import apply_worklog_sideeffect, cleanup_worklog_on_delete
from .utils import display_status
import datetime
import json
import logging

_log = logging.getLogger(__name__)


# Map every casing / spacing variant the client might POST to the model
# enum. Extended for the payroll rules — holiday / week_off / no_week_off
# are distinct; 'half day' preserved for back-compat.
#
# 'absent' is retained here (mapped to 'no_week_off') strictly as an
# inbound-compat shim for older SPIM Lite APKs still POSTing the retired
# status. The web UI never emits 'absent'; the mapping is a coercion so
# a stale client cannot 400 on us. Remove once the APK rollout is complete.
_STATUS_MAP = {
    'present':      'present',
    'absent':       'no_week_off',
    'half day':     'half_day',
    'half_day':     'half_day',
    'half-day':     'half_day',
    'leave':        'leave',
    'holiday':      'holiday',
    'week off':     'week_off',
    'week_off':     'week_off',
    'weekly off':   'week_off',
    'no week off':  'no_week_off',
    'no_week_off':  'no_week_off',
}


def _resolve_employee(admin_id, emp_id, emp_pk):
    """Same three-step resolution used by save/delete/unlock — kept in one
    place so the fallback order stays consistent across all write paths."""
    emp = None
    if emp_id:
        try:
            emp = Employee.objects.get(employee_id=emp_id, admin_id=admin_id)
        except (Employee.DoesNotExist, MultipleObjectsReturned):
            emp = None
    if emp is None and emp_pk:
        try:
            emp = Employee.objects.get(pk=emp_pk, admin_id=admin_id)
        except (Employee.DoesNotExist, MultipleObjectsReturned, ValueError, TypeError):
            emp = None
    if emp is None and emp_id:
        try:
            emp = Employee.objects.get(id=emp_id, admin_id=admin_id)
        except (Employee.DoesNotExist, MultipleObjectsReturned, ValueError):
            emp = None
    return emp


@login_required
def index(request):
    try:
        admin_id = get_admin_id(request.user)
        employees = Employee.objects.filter(admin_id=admin_id)
    except AttributeError:
        # Prevent multi-tenant data leakage - require valid admin_id
        return HttpResponseForbidden("User must have valid admin context to access attendance")

    emp_list = []
    for emp in employees:
        # EMP ID must come from the employee_id column only — never the PK.
        # Employees missing an employee_id surface as blank so admins can
        # spot and backfill them via the (now unlocked) Edit form.
        # `pk` is a separate, internal-only field used by the client so
        # save/edit/delete still resolve to the right Employee row when
        # `employee_id` happens to be blank. It is never displayed as
        # the EMP ID.
        emp_list.append({
            'id': emp.employee_id or '',
            'pk': emp.pk,
            'name': emp.name,
            'dept': emp.department or '',
            'role': emp.designation or '',
            'mainLocation': emp.location or '',
            'site': emp.site or '',
            'leave': '0',
            'baseSalary': float(emp.base_salary) if emp.base_salary else 0,
            'salaryType': emp.salary_type or 'base_salary',
            # Vehicles ride the same Employee table with is_vehicle=True.
            # The Monthly Attendance Register's new Vehicle download reads
            # this flag to pick its row pool; marking/saving is unaffected.
            'isVehicle':  bool(getattr(emp, 'is_vehicle', False)),
            # Contract Employees are listed in their own section; marking and
            # calculations are identical to regular employees.
            'isContract': bool(emp.is_contract),
            # Paint Team: its own section after Contract; no salary figures.
            'isPaintTeam': bool(emp.is_paint_team),
        })

    # Read-only Projects registry for the Add-Machine modal's site dropdown
    # (grouped by client). Embedded at render — no extra endpoint needed.
    project_clients = list(
        ProjectClient.objects.filter(admin_id=admin_id, is_active=True)
        .values('id', 'name').order_by('name')
    )
    project_sites = list(
        Site.objects.filter(admin_id=admin_id, is_active=True)
        .values('id', 'name', 'client_id').order_by('name')
    )
    # Tenant-scoped machines for the Summary tab's Site/Machine filters.
    # Returned flat so the Summary tab can disambiguate shared names by
    # appending the parent site in brackets on the client side.
    project_machines = list(
        MachineLocation.objects.filter(admin_id=admin_id)
        .values('id', 'name', 'site_id').order_by('name')
    )

    context = {
        'employees_json': json.dumps(emp_list),
        # UX-only gate — the "+ Add machine" affordance in the row-level
        # autocomplete hides for non-admins. The authoritative check still
        # lives on /projects/machines/add/ via @admin_required.
        'is_admin':       bool(getattr(request.user, 'is_admin', False)),
        'project_clients_json':  json.dumps(project_clients),
        'project_sites_json':    json.dumps(project_sites),
        'project_machines_json': json.dumps(project_machines),
        # Shared site list (finance.services.site_cards) for the bulk-entry
        # "All Locations/Sites" filter; "(No Site)" is appended client-side
        # with the shared sentinel value.
        'shared_site_names_json': json.dumps(_shared_site_names(admin_id)),
    }
    return render(request, 'attendance/index.html', context)


def _shared_site_names(admin_id):
    from finance.services.site_cards import site_choices
    try:
        return [c['value'] for c in site_choices(admin_id, include_no_site=False)]
    except Exception:
        return []


@login_required
def save_attendance(request):
    """
    Bulk upsert AttendanceRecord rows.

    Per-record atomic transactions: each record's attendance write + its
    optional projects.WorkLog side-effect (see attendance.services) succeed
    or fail together. A failure on one row does not roll back the others —
    failed rows are surfaced in the `failures` list so the client can
    highlight them for the admin.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request'})

    try:
        # Prefer JSON body; fall back to form-POST field named 'data'/'records'.
        content_type = request.content_type or ''
        if 'application/json' in content_type:
            data = json.loads(request.body)
        else:
            try:
                data = json.loads(request.body)
            except (json.JSONDecodeError, ValueError):
                raw = request.POST.get('data') or request.POST.get('records') or '[]'
                data = json.loads(raw)
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'Malformed payload: {e}'})

    admin_id = get_admin_id(request.user)
    saved = 0
    saved_rows = []
    failures = []

    for idx, record in enumerate(data):
        emp_id = record.get('empId')
        emp_pk = record.get('pk')
        emp    = _resolve_employee(admin_id, emp_id, emp_pk)
        if emp is None:
            # Was a silent `continue` — the client then showed the row as
            # marked although nothing reached the DB. Report it instead.
            failures.append({
                'rowIndex':   idx,
                'employeeId': emp_id or '',
                'error':      'Employee not found for this organisation.',
            })
            continue

        date_val = record.get('date')
        # Reject malformed / future dates up front (IST-anchored) so the
        # row fails with the standard message instead of surfacing whatever
        # update_or_create happens to raise. Model.save() still re-checks
        # as a backstop for any other write path.
        try:
            validate_not_future(date_val, "Attendance date")
        except ValidationError as e:
            failures.append({
                'rowIndex':   idx,
                'employeeId': emp_id or '',
                'error':      '; '.join(e.messages),
            })
            continue
        # Hand the ORM a real date: on create, update_or_create keeps the raw
        # payload string on the instance, which broke the salary-expense
        # post_save signal for every newly marked day.
        if isinstance(date_val, str):
            date_val = datetime.date.fromisoformat(date_val.strip())
        # Only treat status as authoritative when the payload actually
        # carries it. Previously, a partial update (e.g. remarks-only) that
        # omitted `status` fell through the `or 'Present'` default and
        # SILENTLY OVERWROTE the row to Present — the "edit didn't stick /
        # got flipped to Present" bug class. When absent, we skip the write
        # so update_or_create leaves the existing status intact.
        status_in_payload = 'status' in record and record.get('status') is not None
        raw_status = (record.get('status') or 'Present').lower()
        model_status = _STATUS_MAP.get(raw_status, 'present')
        # Inbound compat shim: legacy 'absent' → 'no_week_off'. Logged so we
        # can track APK-rollout adoption and remove the mapping later.
        if status_in_payload and raw_status == 'absent':
            _log.warning(
                "attendance.save_attendance coerced legacy status='absent' "
                "to 'no_week_off' emp_id=%s date=%s admin_id=%s",
                emp_id, record.get('date'), admin_id,
            )

        # Optional per-record fields. Only persisted when supplied so an
        # admin bulk save that omits them doesn't clobber a value set
        # earlier by SPIM Lite.
        site_val         = (record.get('site')        or '').strip()
        working_site_val = (record.get('workingSite') or record.get('working_site') or '').strip()

        # New (2026-07): machine FK + work_details free-text.
        machine_id_raw = record.get('machineId') or record.get('machine_id')
        try:
            machine_id = int(machine_id_raw) if machine_id_raw else None
        except (TypeError, ValueError):
            machine_id = None

        # Client/Site FK pair (2026-07 Client/Site column).
        def _as_id(*keys):
            for k in keys:
                if k in record:
                    try:
                        return int(record.get(k) or 0) or None, True
                    except (TypeError, ValueError):
                        return None, True
            return None, False

        client_id, client_in_payload = _as_id('clientId', 'client_id')
        site_id,   site_in_payload   = _as_id('siteId')

        work_details_val = record.get('workDetails')
        if work_details_val is None:
            work_details_val = record.get('work_details')
        work_details_val = (work_details_val or '').strip()

        defaults = {
            'admin_id':   admin_id,
            'source':     'admin',
            'created_by': request.user,
        }
        # Only overwrite status when the payload explicitly carries it —
        # otherwise a partial (remarks-only, machine-only) update would
        # clobber the saved status back to 'present'.
        if status_in_payload:
            defaults['status'] = model_status
        if site_val:
            defaults['site'] = site_val
        if working_site_val:
            defaults['working_site'] = working_site_val

        # `machineId` present in payload → authoritative for this save
        # (including clearing to null via explicit "" / null / 0).
        if 'machineId' in record or 'machine_id' in record:
            defaults['machine'] = None
            if machine_id:
                machine_obj = MachineLocation.objects.filter(
                    pk=machine_id, admin_id=admin_id,
                ).first()
                if not machine_obj:
                    failures.append({
                        'rowIndex':   idx,
                        'employeeId': emp_id or '',
                        'error':      'Machine not found for this tenant.',
                    })
                    continue
                defaults['machine'] = machine_obj

        # work_details: non-blank values are authoritative; a missing key
        # OR a blank value both mean "leave the stored value unchanged".
        # Previously an empty string blanked the record — the 2026-12
        # Attendance Register no longer exposes the Work Details column
        # inline, so a page save that omits the field (or a drawer save
        # that echoes a blank base) must never clobber a prior value.
        if ('workDetails' in record or 'work_details' in record) and work_details_val:
            defaults['work_details'] = work_details_val

        # Site FK — presence in payload is authoritative (null clears).
        # Validated against the tenant; when a Site is resolved, the
        # legacy `site` CharField is refreshed with its name AND the
        # client FK is derived from site.client automatically so the
        # pair stays consistent (2026-12: attendance page sends only
        # siteId; client follows the site).
        site_obj = None
        if site_in_payload:
            defaults['site_ref'] = None
            if site_id:
                site_obj = Site.objects.filter(
                    pk=site_id, admin_id=admin_id,
                ).select_related('client').first()
                if not site_obj:
                    failures.append({
                        'rowIndex':   idx,
                        'employeeId': emp_id or '',
                        'error':      'Site not found for this tenant.',
                    })
                    continue
                defaults['site_ref'] = site_obj
                defaults['site']     = site_obj.name
                # Derive client from the picked site so a site-only payload
                # keeps the client FK in sync (spec: 2026-12 Site column).
                defaults['client'] = site_obj.client if site_obj.client_id else None
            else:
                # Site explicitly cleared — client follows unless the
                # payload also carries its own explicit client value.
                if not client_in_payload:
                    defaults['client'] = None
        if client_in_payload:
            # Explicit client in payload still wins (legacy callers / SPIM
            # Lite). Fresh attendance saves from this page omit it.
            defaults['client'] = None
            if client_id:
                client_obj = ProjectClient.objects.filter(
                    pk=client_id, admin_id=admin_id,
                ).first()
                if not client_obj:
                    failures.append({
                        'rowIndex':   idx,
                        'employeeId': emp_id or '',
                        'error':      'Client not found for this tenant.',
                    })
                    continue
                defaults['client'] = client_obj

        # Defense against tampering: a machine pick must agree with the
        # site pick. The UI enforces this (Flow 1 filter / Flow 2 confirm);
        # a mismatching payload is rejected rather than silently repaired.
        if defaults.get('machine') and site_id \
                and defaults['machine'].site_id != site_id:
            _m = defaults['machine']
            _m_site = (
                Site.objects.filter(pk=_m.site_id).values_list('name', flat=True).first()
                or 'another site'
            )
            _sel_site = (
                site_obj.name if site_obj is not None else 'the selected site'
            )
            _log.warning(
                "attendance.save_attendance machine/site mismatch emp=%s date=%s "
                "admin_id=%s machine=%s(site=%s) selected_site=%s",
                emp.pk, date_val, admin_id, _m.pk, _m.site_id, site_id,
            )
            failures.append({
                'rowIndex':     idx,
                'employeeId':   emp_id or '',
                'employeeName': emp.name,
                'error': (
                    f'Machine "{_m.name}" belongs to {_m_site}, not {_sel_site}. '
                    f'Pick a machine under {_sel_site}, or change the site to {_m_site}.'
                ),
            })
            continue

        # Remarks: persist when supplied, and lock the row once a non-empty
        # remark is stored. Locked rows silently ignore incoming remark
        # changes until the admin explicitly unlocks.
        remarks_raw = record.get('remarks')
        remarks_val = (remarks_raw or '').strip() if remarks_raw is not None else None

        existing_snapshot = AttendanceRecord.objects.filter(
            employee=emp, date=date_val,
        ).only('remarks', 'remarks_locked', 'machine_id').first()

        if remarks_val is not None:
            if existing_snapshot and existing_snapshot.remarks_locked:
                pass  # keep existing; block the bulk overwrite
            else:
                defaults['remarks'] = remarks_val
                defaults['remarks_locked'] = bool(remarks_val)

        prev_machine_id = existing_snapshot.machine_id if existing_snapshot else None

        try:
            with transaction.atomic():
                rec, _ = AttendanceRecord.objects.update_or_create(
                    employee=emp,
                    date=date_val,
                    defaults=defaults,
                )
                # WorkLog side-effect. Raises on cross-tenant machine, DB
                # errors, etc. — atomic block rolls back the attendance row
                # AND any partial M2M write.
                apply_worklog_sideeffect(rec, prev_machine_id, request.user)
        except ValidationError as e:
            # Model.save() raises this for future dates (and any other
            # clean() rule). Surface the joined message rather than the
            # repr so the UI shows a clean sentence.
            _log.warning(
                "attendance.save_attendance validation failed emp=%s (%s) "
                "date=%s admin_id=%s: %s",
                emp.pk, emp_id, date_val, admin_id, '; '.join(e.messages),
            )
            failures.append({
                'rowIndex':     idx,
                'employeeId':   emp_id or '',
                'employeeName': emp.name,
                'error':        '; '.join(e.messages),
            })
            continue
        except Exception as e:
            # Full traceback in the server log (Railway) with employee id
            # and date; the UI gets the readable reason.
            _log.exception(
                "attendance.save_attendance row failed emp_pk=%s emp_id=%s "
                "date=%s admin_id=%s",
                emp.pk, emp_id, date_val, admin_id,
            )
            failures.append({
                'rowIndex':     idx,
                'employeeId':   emp_id or '',
                'employeeName': emp.name,
                'error':        str(e) or e.__class__.__name__,
            })
            continue

        # Regression guard: attendance must never appear marked unless the DB confirmed the save — see Nov 2026 recurrence.
        # A swallowed DB error inside the atomic block (e.g. in a side-effect
        # helper) makes Postgres silently ROLL BACK on commit while no
        # exception reaches us. Re-read the committed row before reporting it.
        persisted = AttendanceRecord.objects.filter(pk=rec.pk)
        if status_in_payload:
            persisted = persisted.filter(status=model_status)
        if not persisted.exists():
            _log.error(
                "attendance.save_attendance: row not persisted after commit "
                "emp=%s date=%s admin_id=%s", emp.pk, date_val, admin_id,
            )
            failures.append({
                'rowIndex':   idx,
                'employeeId': emp_id or '',
                'error':      'Save did not reach the database. Please retry.',
            })
            continue

        saved += 1
        saved_rows.append(idx)

    return JsonResponse({
        'success':   True,
        'saved':     saved,
        'savedRows': saved_rows,
        'failures':  failures,
    })


@login_required
def load_attendance(request):
    """Return DB attendance records for this org so all linked admins share visibility."""
    admin_id = get_admin_id(request.user)
    date_from = request.GET.get('date_from', '')
    date_to   = request.GET.get('date_to', '')

    qs = (
        AttendanceRecord.objects
        .filter(admin_id=admin_id)
        .select_related('employee', 'machine', 'client', 'site_ref', 'site_ref__client')
    )
    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)

    # Build a per-tenant duplicate-name set so the hydrated label matches
    # the Site autocomplete convention: bare site name for uniques, and
    # "name (Client)" for duplicates only.
    _dup_site_names = {
        row['name'] for row in (
            Site.objects
            .filter(admin_id=admin_id, is_active=True)
            .values('name')
            .annotate(c=Count('id'))
            .filter(c__gt=1)
        )
    }

    def _site_label(r):
        if not r.site_ref_id:
            return ''
        name = r.site_ref.name
        if name in _dup_site_names and r.site_ref.client_id:
            return f'{name} ({r.site_ref.client.name})'
        return name

    # STATUS_DISPLAY + Sunday-remap live in attendance.utils.display_status,
    # so this view and the SPIM Lite HR mobile endpoint call the same helper
    # (no duplicated Sunday logic).
    records = [{
        'empId':   r.employee.employee_id or '',
        'empPk':   r.employee.pk,  # internal lookup key — never displayed as EMP ID
        'empName': r.employee.name,
        'date':    r.date.isoformat(),
        'status':  display_status(r),
        # Site / Working Site — defensive getattr so this view stays alive
        # even before migration 0004 has been applied to the Suite DB.
        'site':        getattr(r, 'site',         '') or '',
        'workingSite': getattr(r, 'working_site', '') or '',
        'remarks':        getattr(r, 'remarks', '') or '',
        'remarksLocked':  bool(getattr(r, 'remarks_locked', False)),
        # New (2026-07): machine FK + work_details for the Attendance ↔
        # Projects integration. `machineId` is null when the row isn't
        # linked to a machine; `machineName` is a display convenience
        # so the client doesn't need a second lookup.
        'machineId':   r.machine_id,
        'machineName': r.machine.name if r.machine_id else '',
        'workDetails': getattr(r, 'work_details', '') or '',
        # Client/Site FK pair (2026-07). Null for rows saved before the
        # Client/Site column existed. Label is precomputed server-side so
        # the client hydrates the input without a second lookup.
        'clientId':        r.client_id,
        'siteId':          r.site_ref_id,
        # Site-only label (2026-12). "name (Client)" only when another
        # saved site under this tenant shares the name; uniques stay bare.
        'clientSiteLabel': _site_label(r),
    } for r in qs]

    return JsonResponse({'success': True, 'records': records})


@login_required
def cycle_summary(request):
    """Paid days / earnings for one employee + 26→25 cycle, straight from
    employees.paid_days.calculate_paid_days (the single source of truth).
    The calendar drawer uses this for its footer, per-cell ₹ weights and
    per-day rate so it always matches the Salary page.

    GET params: empId and/or pk, cycle_end=YYYY-MM-DD (any date in the
    cycle's end month)."""
    from accounts.cycle_utils import get_cycle_ending_in_month
    from employees.paid_days import PAY_WEIGHTS, calculate_paid_days
    from .utils import STATUS_DISPLAY

    admin_id = get_admin_id(request.user)
    emp = _resolve_employee(admin_id, request.GET.get('empId'), request.GET.get('pk'))
    if emp is None:
        return JsonResponse({'success': False, 'error': 'Employee not found'}, status=404)
    try:
        end_ref = datetime.datetime.strptime(request.GET.get('cycle_end', ''), '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Invalid cycle_end'}, status=400)

    cycle = get_cycle_ending_in_month(end_ref)
    s = calculate_paid_days(emp, cycle['start'], cycle['end'])
    weights = {
        STATUS_DISPLAY[status]: float(w)
        for status, w in PAY_WEIGHTS[s['is_daily']].items()
    }
    return JsonResponse({
        'success':             True,
        'is_daily':            s['is_daily'],
        'rate':                float(s['rate']),
        'per_day_rate':        float(s['per_day_rate']),
        'cycle_days':          s['cycle_days'],
        'paid_days':           float(s['paid_days']),
        'attendance_earnings': float(s['attendance_earnings']),
        'weights':             weights,
    })


@login_required
def delete_attendance(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request'})
    try:
        data = json.loads(request.body)
        admin_id = get_admin_id(request.user)
        emp_id = data.get('empId')
        emp_pk = data.get('pk')
        date_val = data.get('date')
        if not emp_id and not emp_pk:
            return JsonResponse({'success': False, 'error': 'Employee ID is required'})
        emp = _resolve_employee(admin_id, emp_id, emp_pk)
        if emp is None:
            return JsonResponse({'success': False, 'error': 'Employee not found'})

        # Snapshot machine_id BEFORE the row is gone so we can peel the
        # employee off the linked WorkLog's M2M. Never delete the WorkLog
        # itself — pruning empty WorkLogs is a Projects-side concern.
        qs = AttendanceRecord.objects.filter(
            employee=emp, date=date_val, admin_id=admin_id,
        )
        machine_ids = list(qs.values_list('machine_id', flat=True))

        with transaction.atomic():
            qs.delete()
            for mid in machine_ids:
                if mid:
                    cleanup_worklog_on_delete(admin_id, date_val, mid, emp)

        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@login_required
def unlock_remarks(request):
    """Clear the remarks_locked flag on a single (employee, date) row so
    the admin can edit the remark. The remark text itself is preserved."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request'})
    try:
        data     = json.loads(request.body or '{}')
        admin_id = get_admin_id(request.user)
        emp_id   = data.get('empId')
        emp_pk   = data.get('pk')
        date_val = data.get('date')
        if not date_val:
            return JsonResponse({'success': False, 'error': 'Date is required'})

        emp = _resolve_employee(admin_id, emp_id, emp_pk)
        if emp is None:
            return JsonResponse({'success': False, 'error': 'Employee not found'})

        updated = AttendanceRecord.objects.filter(
            employee=emp, date=date_val, admin_id=admin_id,
        ).update(remarks_locked=False)
        return JsonResponse({'success': True, 'updated': updated})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@login_required
def machine_suggest(request):
    """
    GET /attendance/machines/suggest/?q=<query>[&site_id=<id>]

    Returns up to 10 tenant-scoped MachineLocation matches for the given
    substring (case-insensitive, ordered by name). When `q` is empty,
    returns the first 10 by name so the input can offer options on focus
    before the user types anything.

    `site_id` (optional) narrows matches to machines assigned to that Site —
    used by the attendance table once a row's Client/Site is chosen. Each
    row also carries the machine's site_id + client_id so the client can
    auto-fill Client/Site when a machine is picked first (Flow 2).
    """
    admin_id = get_admin_id(request.user)
    q = (request.GET.get('q') or '').strip()
    qs = MachineLocation.objects.filter(admin_id=admin_id)
    try:
        site_id = int(request.GET.get('site_id') or 0) or None
    except (TypeError, ValueError):
        site_id = None
    # A machine is identified by name + site, and a name may repeat across
    # sites. By default `site_id` only means "list this site's machines
    # first" — every site of the tenant is still searched. `only_site=1`
    # restores the strict per-site filter (used to validate / auto-link).
    only_site = (request.GET.get('only_site') or '') == '1'
    if site_id and only_site:
        qs = qs.filter(site_id=site_id)
    # Collapse runs of whitespace so "D  314" and "D 314" search the same.
    q = ' '.join(q.split())
    exact = (request.GET.get('exact') or '') == '1'
    if q:
        qs = qs.filter(name__icontains=q)
    qs = qs.select_related('site', 'site__client').order_by('name')
    if exact and q:
        # Exact (case-/extra-space-insensitive) name match, used by the
        # Attendance page to auto-link a typed machine on Save.
        qs = [m for m in qs if ' '.join((m.name or '').split()).lower() == q.lower()]
    else:
        qs = list(qs[:200])
        if site_id:
            # Row's own site first, then the rest (stable name order).
            qs.sort(key=lambda m: (m.site_id != site_id,))
        qs = qs[:15]

    # Site label mirrors the Site autocomplete convention: bare site name,
    # or "name (Client)" when another saved site under this tenant shares
    # the name. Computed once per request so a ten-row suggest stays cheap.
    _dup_site_names = {
        row['name'] for row in Site.objects
            .filter(admin_id=admin_id, is_active=True)
            .values('name')
            .annotate(c=Count('id'))
            .filter(c__gt=1)
    }

    def _label(m):
        if not m.site_id:
            return ''
        name = m.site.name
        if name in _dup_site_names and m.site.client_id:
            return f'{name} ({m.site.client.name})'
        return name

    rows = [{
        'id':          m.pk,
        'name':        m.name,
        'site_id':     m.site_id,
        'client_id':   m.site.client_id if m.site_id else None,
        'site_label':  _label(m),
        # Display label: "MACHINE - SITE" (site names are unique per tenant,
        # so this is unambiguous).
        'label':       f'{m.name} - {_label(m)}' if m.site_id else m.name,
    } for m in qs]
    return JsonResponse(rows, safe=False)


@login_required
def client_site_suggest(request):
    """
    GET /attendance/client-sites/suggest/?q=<query>

    Returns up to 10 active Sites from the Projects registry, matched
    case-insensitively against the site name. Label is the site name
    alone; when two sites share a name within this tenant, the client
    is appended in brackets for those entries only so admins can tell
    duplicates apart ("Yard A (Acme)"). Ordered by usage frequency
    (count of attendance rows linked to the site) descending, then
    label — so alphabetical until usage accrues.
    """
    admin_id = get_admin_id(request.user)
    q = (request.GET.get('q') or '').strip().lower()
    sites = list(
        Site.objects
        .filter(admin_id=admin_id, is_active=True, client__is_active=True)
        .select_related('client')
        .annotate(usage=Count('attendance_entries'))
    )
    # Count how often each site-name occurs so duplicates can be
    # disambiguated with "name (Client)" and uniques stay bare.
    name_counts = {}
    for s in sites:
        name_counts[s.name] = name_counts.get(s.name, 0) + 1

    rows = []
    for s in sites:
        if q and q not in s.name.lower():
            continue
        if name_counts.get(s.name, 0) > 1 and s.client_id:
            label = f'{s.name} ({s.client.name})'
        else:
            label = s.name
        rows.append({
            'client_id': s.client_id,
            'site_id':   s.pk,
            'label':     label,
            'usage':     s.usage,
        })
    rows.sort(key=lambda r: (-r['usage'], r['label'].lower()))
    return JsonResponse(
        [{k: r[k] for k in ('client_id', 'site_id', 'label')} for r in rows[:10]],
        safe=False,
    )


# ═════════ Salary tab (admin-only, view-only) ═════════
# Salary Income and Salary Expenses were removed from Income/Expense Manager
# in 2026-12 and moved here. This endpoint renders one HTML fragment the
# Attendance Register's Salary tab loads via fetch(). No add/edit/delete.
@login_required
def salary_tab(request):
    """Return the Salary Income and Salary Expenses panels for the
    Attendance Register's Salary tab. Admin only (server-enforced).

    Query params:
      cycle=YYYY-MM-DD_YYYY-MM-DD   cycle start_end (defaults to current)
    """
    if not bool(getattr(request.user, 'is_admin', False)):
        return HttpResponseForbidden('Admin only')

    admin_id = get_admin_id(request.user)

    from accounts.cycle_utils import get_salary_cycle
    from accounts.date_utils import today_ist

    # Pick the cycle by ?cycle=YYYY-MM-DD_YYYY-MM-DD, else active cycle.
    cycle_param = (request.GET.get('cycle') or '').strip()
    cycle_start = cycle_end = None
    if cycle_param and '_' in cycle_param:
        try:
            a, b = cycle_param.split('_', 1)
            cycle_start = datetime.date.fromisoformat(a)
            cycle_end   = datetime.date.fromisoformat(b)
        except Exception:
            cycle_start = cycle_end = None
    if not (cycle_start and cycle_end):
        c = get_salary_cycle(today_ist())
        cycle_start = c['start']
        cycle_end   = c['end']
    cycle_label = f"{cycle_start.strftime('%d %b %Y')} – {cycle_end.strftime('%d %b %Y')}"

    # Salary expenses: reuse the exact ledger Dashboard + Salary Management
    # read so the figures match 1:1. The panel shape mirrors build_salary_panel
    # but is assembled inline here (no site-cards dependency, since the
    # Salary tab has no card list of its own).
    from decimal import Decimal as _D
    from finance.services.site_cards import build_site_ledger, site_key as _sk
    ledger = build_site_ledger(admin_id, cycle_start, cycle_end)
    total_salary_expense = float(ledger['totals']['salary'])

    salary_expenses_panel = []
    for raw_site, entries in (ledger.get('salary_by_site') or {}).items():
        by_date = {}
        for e in entries:
            d = e.get('date')
            by_date[d] = by_date.get(d, _D('0')) + (e.get('amount') or _D('0'))
        rows = [{'date': d, 'amount': a} for d, a in by_date.items()]
        rows.sort(key=lambda r: (r['date'] or cycle_start), reverse=True)
        k = _sk(raw_site)
        label = ledger.get('display', {}).get(k) or raw_site or '(No Site)'
        salary_expenses_panel.append({
            'label': label,
            'site':  raw_site or '',
            'total': sum(by_date.values(), _D('0')),
            'rows':  rows,
        })
    salary_expenses_panel.sort(key=lambda s: (s['label'] or '').lower())

    # Salary income: Income.objects with is_salary=True in this cycle.
    from income.models import Income
    salary_income_qs = (
        Income.objects.filter(
            admin_id=admin_id, is_salary=True,
            date__gte=cycle_start, date__lte=cycle_end,
        ).order_by('location_site', 'date')
    )
    salary_income_rows = []
    total_salary_income = 0.0
    for i in salary_income_qs:
        amt = float(i.amount or 0)
        total_salary_income += amt
        salary_income_rows.append({
            'id':           i.id,
            'date':         i.date,
            'site':         i.location_site or '(No Site)',
            'from_account': i.from_account or '',
            'to_account':   i.to_account or '',
            'amount':       amt,
            'description':  i.description or '',
        })

    # Cycle picker — reuse finance's _available_cycles if present, else
    # last 8 cycles computed inline so the tab is self-sufficient.
    try:
        from finance.views import _available_cycles
        available_cycles = _available_cycles(n=8)
    except Exception:
        available_cycles = []
    active_cycle_key = f"{cycle_start.isoformat()}_{cycle_end.isoformat()}"

    return render(request, 'attendance/salary_tab.html', {
        'cycle_start':           cycle_start,
        'cycle_end':             cycle_end,
        'cycle_label':           cycle_label,
        'active_cycle_key':      active_cycle_key,
        'available_cycles':      available_cycles,
        'salary_expenses_panel': salary_expenses_panel,
        'total_salary_expense':  total_salary_expense,
        'salary_income_rows':    salary_income_rows,
        'total_salary_income':   total_salary_income,
    })


# ═════════ Monthly Register — per-employee salary for the Salary column ═════
# The Monthly Attendance Register's download adds a per-row Salary and a
# Total Salary footer. The numbers come from the ONE shared helper used
# by the Salary Management dashboard and its PDF/Excel exports
# (employees.salary_data.employee_cycle_net_pay for a full 26→25 cycle,
# employee_range_attendance_earnings otherwise) so the register never
# diverges from Salary Management.
#
# Root cause of the 346,131.78 vs 350,966.67 mismatch fixed here:
# the previous implementation summed compute_daily_salary_for_attendance
# per attendance row. That helper looks up the cycle for each record
# individually via get_cycle_ending_in_month(att.date). For the
# 26 Nov → 25 Dec 2026 cycle (30 days) it mis-routed Nov 26–30 records
# into the Oct 26 → Nov 25 cycle (31 days), so those 5 days used the
# wrong /31 divisor while Dec 1–25 correctly used /30. Salary Management
# computes on the whole cycle at once (single divisor), so it never hits
# the boundary. Doing the same here lines the two totals up exactly.
#
# The attendance → auto-salary-expense sync in attendance/signals.py
# still routes through compute_daily_salary_for_attendance per row and
# has the same calendar-month-divisor behaviour, so the posted "AUTO-SAL"
# expense rows can drift from Salary Management's cycle total at a cycle
# boundary. Left alone per spec.
#
# Admin-only; silently 403 for non-admins so the download skips the
# Salary column entirely for everyone else.
@login_required
def register_salary(request):
    """Return per-employee salary for the Monthly Attendance Register's
    Salary column, matching Salary Management 1:1.

    GET params:
      from=YYYY-MM-DD, to=YYYY-MM-DD (required)

    Response:
      {
        success: True,
        is_full_cycle: bool,      # True for a canonical 26→25 cycle
        note: str,                # disclaimer under Total Salary, if any
        rows: [{empId, empPk, salary}],
        total: "X.XX"
      }
    """
    from accounts.date_utils import today_ist
    from employees.salary_data import (
        SalaryData, is_full_26_to_25_cycle,
        employee_cycle_net_pay, employee_range_attendance_earnings,
    )
    from decimal import Decimal as _D, ROUND_HALF_UP

    if not bool(getattr(request.user, 'is_admin', False)):
        return HttpResponseForbidden('Admin only')

    admin_id = get_admin_id(request.user)
    try:
        start = datetime.datetime.strptime(request.GET.get('from', ''), '%Y-%m-%d').date()
        end   = datetime.datetime.strptime(request.GET.get('to',   ''), '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Invalid from/to'}, status=400)

    # Classify the cycle from the USER-SELECTED window first — a 26→25
    # cycle whose end is still in the future (the running cycle) was
    # being misclassified as "partial" because the today-clamp below
    # pushed `end` back to today (day != 25). Decide full-vs-partial on
    # the original inputs, then apply the clamp purely for the compute
    # window.
    full_cycle = is_full_26_to_25_cycle(start, end)

    # Clamp future endpoints to today IST so the register never pays for
    # days that haven't happened yet. Then bail out gracefully on an
    # empty or inverted window.
    today = today_ist()
    if end > today:
        end = today
    if start > today:
        start = today
    if end < start:
        return JsonResponse({
            'success': True, 'is_full_cycle': False, 'note': '',
            'rows': [], 'total': '0.00',
        })

    def _q(x):
        return _D(str(x or 0)).quantize(_D('0.01'), rounding=ROUND_HALF_UP)

    # Batch-load this tenant's employees, attendance records and
    # SalaryUpdate snapshots in 3 queries up front. Per-employee compute
    # then runs against in-memory lookups so the register endpoint stays
    # under a tight budget — the 69e747c version made N queries per
    # employee (salary_history lookup + attendance aggregate per row),
    # which on a slow Railway cold-start could time out and leave the
    # client with no salary payload, silently dropping the Salary column.
    try:
        data = SalaryData(admin_id)
    except Exception as exc:
        _log.exception('register_salary: SalaryData load failed: %s', exc)
        return JsonResponse({
            'success': False,
            'error':   'Could not load salary data. Please retry in a moment.',
        }, status=500)

    rows_out = []
    grand = _D('0.00')
    failed = []  # list of "EMPID / NAME" labels whose compute raised
    # Iterate EVERY employee under this tenant (vehicles included, since
    # the Employee row carries is_vehicle=True — Salary Management counts
    # them in Total Payout the same way). Employees with no attendance
    # records in the window still appear so the two totals line up: for a
    # full cycle they get the monthly "no attendance → full salary"
    # fall-back that _compute_attendance_breakdown applies; for a partial
    # range they correctly show ₹0 — genuine zeroes stay 0.00 in the
    # output. Only EXCEPTIONS get collected into `failed` so the admin
    # download is cancelled with the offending employee IDs rather than
    # silently masked as ₹0.
    for emp in data.employees:
        try:
            if full_cycle:
                amt = employee_cycle_net_pay(emp, end, data=data)
            else:
                amt = employee_range_attendance_earnings(emp, start, end, data=data)
        except Exception as exc:
            _log.exception(
                'register_salary: compute failed for emp pk=%s id=%r name=%r: %s',
                emp.pk, emp.employee_id, emp.name, exc,
            )
            failed.append(f"{emp.employee_id or ('pk:' + str(emp.pk))} / {emp.name or ''}".strip())
            continue
        amt = _q(amt)
        rows_out.append({
            'empId':  emp.employee_id or '',
            'empPk':  emp.pk,
            'salary': f"{amt:.2f}",
        })
        grand += amt

    if failed:
        # One or more employees could not be computed. Do NOT return
        # partial totals as success — that would push a wrong "Total
        # Salary" into the register. The client cancels the download and
        # surfaces this message to the admin verbatim.
        preview = ', '.join(failed[:10])
        if len(failed) > 10:
            preview += f', …(+{len(failed) - 10} more)'
        return JsonResponse({
            'success':      False,
            'error':        (f'Salary calculation failed for {len(failed)} '
                             f'employee(s): {preview}. Check server logs and retry.'),
            'failed_count': len(failed),
            'failed':       failed,
        }, status=500)

    note = ('' if full_cycle
            else 'Partial / non-cycle range: attendance earnings only, '
                 'at base × paid days / 30. No OT, advance, PF or food.')

    return JsonResponse({
        'success':       True,
        'is_full_cycle': full_cycle,
        'note':          note,
        'rows':          rows_out,
        'total':         f"{grand:.2f}",
    })
