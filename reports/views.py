from io import BytesIO
from django.shortcuts import render
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.db.models import Count, Min, Q, Sum
from django.db.models.functions import Lower, Trim
from finance.models import Transaction, Category
from finance.services.salary_ledger import (
    exclude_salary_incomes, exclude_salary_rows,
)
from finance.services.site_cards import (
    NO_SITE_LABEL, NO_SITE_VALUE, build_site_ledger, site_choices, site_key,
)
from income.models import Income
from branches.models import Branch
from accounts.views import get_admin_id
from accounts.cycle_utils import get_cycle_ending_in_month, get_salary_cycle
from accounts.date_utils import today_ist
from finance.views import _cycle_period_label, _parse_iso_date
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from xml.sax.saxutils import escape
import json


# ─── querysets ───────────────────────────────────────────────────────────────

def _base_qs(user):
    """Reports exclude salary rows (expense + income) by default — salary
    is viewable only on Attendance Register > Salary (2026-12)."""
    admin_id = get_admin_id(user)
    if user.is_admin:
        txn_qs = exclude_salary_rows(
            Transaction.objects.filter(admin_id=admin_id, type='expense'))
        inc_qs = exclude_salary_incomes(
            Income.objects.filter(admin_id=admin_id))
    else:
        txn_qs = exclude_salary_rows(
            Transaction.objects.filter(user=user, type='expense'))
        inc_qs = exclude_salary_incomes(
            Income.objects.filter(user=user))
    return txn_qs, inc_qs


def _apply_filters(txn_qs, inc_qs, branch_id, cat_param, min_amt, max_amt):
    """Apply filters. cat_param: 'f_<id>' finance.Category, 'i_<id>' IncomeCategory, 'e_<id>' ExpenseCategory."""
    if branch_id:
        try:
            txn_qs = txn_qs.filter(branch_id=int(branch_id))
        except (ValueError, TypeError):
            pass

    if cat_param:
        if cat_param.startswith('f_'):
            try:
                txn_qs = txn_qs.filter(category_id=int(cat_param[2:]))
            except (ValueError, TypeError):
                pass
        elif cat_param.startswith('i_'):
            try:
                inc_qs = inc_qs.filter(category_id=int(cat_param[2:]))
            except (ValueError, TypeError):
                pass
        elif cat_param.startswith('e_'):
            try:
                from categories.models import ExpenseCategory as ExpCat
                exp_cat = ExpCat.objects.get(pk=int(cat_param[2:]))
                txn_qs = txn_qs.filter(category__name__iexact=exp_cat.name)
            except Exception:
                pass
        else:
            try:
                txn_qs = txn_qs.filter(category_id=int(cat_param))
            except (ValueError, TypeError):
                pass

    if min_amt:
        try:
            v = float(min_amt)
            txn_qs = txn_qs.filter(amount__gte=v)
            inc_qs = inc_qs.filter(amount__gte=v)
        except (ValueError, TypeError):
            pass
    if max_amt:
        try:
            v = float(max_amt)
            txn_qs = txn_qs.filter(amount__lte=v)
            inc_qs = inc_qs.filter(amount__lte=v)
        except (ValueError, TypeError):
            pass

    return txn_qs, inc_qs


def _filter_site(qs, site, admin_id):
    """Narrow to one site, matching rows the way the site cards group them."""
    if not site:
        return qs
    key = site_key(site)
    qs = qs.annotate(_site=Lower(Trim('location_site')))
    if key:
        # The site's own rows plus rows recorded against its machines.
        from finance.services.site_resolver import get_resolver
        return qs.filter(_site__in=get_resolver(admin_id).aliases(site))
    return qs.filter(Q(_site__isnull=True)
                     | Q(_site__in=['', NO_SITE_LABEL.lower(), NO_SITE_VALUE.lower()]))


# ─── period selection ─────────────────────────────────────────────────────────

def _date(raw):
    d = _parse_iso_date(raw)
    return d if d and 2000 <= d.year <= 2100 else None


def _select_period(params):
    """(start, end, error). From/To dates override the cycle dropdown; with
    neither, the current 26→25 cycle."""
    start, end = _date(params.get('date_from')), _date(params.get('date_to'))
    if start or end:
        end = end or max(start, today_ist())
        start = start or get_salary_cycle(end)['start']
        error = ''
        if start > end:
            error = 'From date is after To date. Pick a From date on or before the To date.'
        return start, end, error
    first = _date(f"{params.get('cycle', '')}-01")
    cycle = get_cycle_ending_in_month(first) if first else get_salary_cycle()
    return cycle['start'], cycle['end'], ''


def _is_cycle(start, end):
    cycle = get_salary_cycle(end)
    return (start, end) == (cycle['start'], cycle['end'])


def _cycle_options(user):
    """Dropdown cycles, current first, back to the earliest data."""
    querysets = list(_base_qs(user))
    if user.is_admin:
        from attendance.models import AttendanceRecord
        querysets.append(AttendanceRecord.objects.filter(
            employee__admin_id=get_admin_id(user)))
    firsts = [qs.filter(date__year__gte=2000).aggregate(m=Min('date'))['m']
              for qs in querysets]
    cycle = get_salary_cycle()
    earliest = min([d for d in firsts if d] or [cycle['start']])
    options = []
    while True:
        options.append({
            'key': cycle['month_key'],
            'label': _cycle_period_label(cycle['start'], cycle['end']),
            'start': cycle['start'].isoformat(), 'end': cycle['end'].isoformat(),
        })
        if cycle['start'] <= earliest:
            return options
        cycle = get_salary_cycle(cycle['start'] - timedelta(days=1))


def _presets():
    """(name, start, end) shortcuts. The week is a calendar week; month,
    quarter, half and year are built from 26→25 cycles."""
    today = today_ist()
    cycle = get_salary_cycle(today)
    year, month = cycle['end'].year, cycle['end'].month

    def _span(first, length):
        return (get_cycle_ending_in_month(date(year, first, 1))['start'],
                get_cycle_ending_in_month(date(year, first + length - 1, 1))['end'])

    week = today - timedelta(days=today.weekday())
    return [
        ('Daily', today, today),
        ('Weekly', week, week + timedelta(days=6)),
        ('Monthly', cycle['start'], cycle['end']),
        ('Quarterly', *_span((month - 1) // 3 * 3 + 1, 3)),
        ('Half-Yearly', *_span((month - 1) // 6 * 6 + 1, 6)),
        ('Yearly', *_span(1, 12)),
    ]


# ─── aggregation ──────────────────────────────────────────────────────────────

def _by_day(qs, start, end):
    """{date: (amount, rows)} from one grouped query."""
    rows = (qs.filter(date__range=[start, end]).order_by()
            .values('date').annotate(s=Sum('amount'), n=Count('id')))
    return {r['date']: (r['s'] or Decimal('0'), r['n']) for r in rows}


def _buckets(start, end):
    """(label, first, last) breakdown rows: weeks of a cycle, days of a short
    range, otherwise 26→25 cycles cut to the range."""
    if _is_cycle(start, end):
        first, n = start, 1
        while first <= end:
            last = min(first + timedelta(days=6), end)
            yield (f"Week {n} ({first.strftime('%b %d')}–{last.strftime('%b %d')})",
                   first, last)
            first, n = last + timedelta(days=1), n + 1
    elif (end - start).days <= 31:
        day = start
        while day <= end:
            yield day.strftime('%a, %b %d'), day, day
            day += timedelta(days=1)
    else:
        first = start
        while first <= end:
            cycle = get_salary_cycle(first)
            last = min(cycle['end'], end)
            label = _cycle_period_label(cycle['start'], cycle['end'])
            if (first, last) != (cycle['start'], cycle['end']):
                label += f" ({first.strftime('%d %b')} - {last.strftime('%d %b')})"
            yield label, first, last
            first = last + timedelta(days=1)


def _total(values):
    return sum(values, Decimal('0'))


def _figures(income, expense, salary, transactions):
    total = income + expense
    return {
        'income': float(income), 'expense': float(expense),
        'net': float(income - expense), 'salary': float(salary),
        'transactions': transactions,
        'income_pct': float(round(income / total * 100, 1)) if total else 0,
    }


def _report(user, params, start, end):
    """The selected period's totals and breakdown. Expenses never include
    salary; salary is a counted-once reference figure.

    A whole cycle with no narrowing filter other than site takes its totals
    and Opening from the shared site ledger, like the Income page and Expense
    Manager. Anything else is summed for the exact dates, with no Opening.
    Non-admins see their own rows and no salary.
    """
    admin_id = get_admin_id(user)
    branch, category, min_amt, max_amt, site = (
        params.get(k, '') for k in
        ('branch', 'category', 'min_amount', 'max_amount', 'site'))
    key = site_key(site)
    # Salary has no branch, category or single amount, so those leave it out.
    # An income-category filter ('i_…') narrows income only.
    filtered = bool(branch or min_amt or max_amt
                    or (category and not category.startswith('i_')))

    txn_qs, inc_qs = _apply_filters(*_base_qs(user), branch, category, min_amt, max_amt)
    expense_days = _by_day(_filter_site(exclude_salary_rows(txn_qs), site, admin_id), start, end)
    income_days = _by_day(_filter_site(inc_qs, site, admin_id), start, end)

    salary_days = defaultdict(Decimal)
    totals = None
    if (user.is_admin and _is_cycle(start, end)
            and not (branch or category or min_amt or max_amt)):
        # Reports hide salary (2026-12): use the non-salary ledger.
        ledger = build_site_ledger(admin_id, start, end, include_salary_income=False)
        if site:
            totals = {f: ledger[f].get(key, Decimal('0'))
                      for f in ('credit', 'debit', 'opening')}
        else:
            totals = ledger['totals']
        # Salary is no longer part of Reports (2026-12). Kept empty so the
        # ledger-based report path still runs but surfaces nothing.
        pass

    detail = []
    for label, first, last in _buckets(start, end):
        inc = [v for d, v in income_days.items() if first <= d <= last]
        exp = [v for d, v in expense_days.items() if first <= d <= last]
        detail.append(dict(label=label, **_figures(
            _total(s for s, _ in inc),
            _total(s for s, _ in exp),
            _total(a for d, a in salary_days.items() if first <= d <= last),
            sum(n for _, n in inc + exp),
        )))

    if totals:
        income, expense, opening = totals['credit'], totals['debit'], totals['opening']
    else:
        income = _total(s for s, _ in income_days.values())
        expense = _total(s for s, _ in expense_days.values())
        opening = None
    name = next((n for n, a, b in _presets() if (a, b) == (start, end)), None)
    name = name or ('Monthly' if _is_cycle(start, end) else 'Custom')
    return {
        'key': name.lower(),
        'label': f'{name} Report',
        'sublabel': f"{start.strftime('%d %b %Y')} to {end.strftime('%d %b %Y')}",
        'detail': detail,
        'opening': None if opening is None else float(opening),
        'balance': None if opening is None else float(opening + income - expense),
        'salary_note': ('Salary is not shown with a category, branch or amount filter.'
                        if user.is_admin and filtered else ''),
        **_figures(income, expense, _total(salary_days.values()),
                   sum(n for _, n in [*income_days.values(), *expense_days.values()])),
    }


# ─── global categories ────────────────────────────────────────────────────────

def _all_categories(user):
    """Return a flat, alphabetically-sorted, deduplicated list of categories.

    Finance categories are preferred (directly linked to Transaction.category).
    Module categories fill in names not already covered by Finance.
    No groups / optgroups — clean names only.
    """
    from categories.models import IncomeCategory as IncomeCatModel, ExpenseCategory as ExpCatModel
    admin_id = get_admin_id(user)
    seen = {}   # lowercase name → {'id': str, 'name': str}

    for c in Category.objects.filter(admin_id=admin_id, type='expense').order_by('name'):
        seen[c.name.lower()] = {'id': f'f_{c.pk}', 'name': c.name}

    for c in Category.objects.filter(admin_id=admin_id, type='income').order_by('name'):
        key = c.name.lower()
        if key not in seen:
            seen[key] = {'id': f'f_{c.pk}', 'name': c.name}

    for c in IncomeCatModel.objects.filter(created_by__admin_id=admin_id).order_by('name'):
        key = c.name.lower()
        if key not in seen:
            seen[key] = {'id': f'i_{c.pk}', 'name': c.name}

    for c in ExpCatModel.objects.filter(created_by__admin_id=admin_id).order_by('name'):
        key = c.name.lower()
        if key not in seen:
            seen[key] = {'id': f'e_{c.pk}', 'name': c.name}

    return sorted(seen.values(), key=lambda c: c['name'].lower())


# ─── download generators ─────────────────────────────────────────────────────

def _header_lines(report, filter_text, today):
    """Lines printed above the table on the first page of both exports."""
    lines = [f"Period: {report['sublabel']}", f"Generated: {today.strftime('%B %d, %Y')}"]
    if filter_text:
        lines.append(f'Filters: {filter_text}')
    if report['opening'] is not None:
        lines.append(f"Opening (carried forward): ₹{report['opening']:,.2f}  |  "
                     f"Closing balance: ₹{report['balance']:,.2f}")
    if report['salary_note']:
        lines.append(report['salary_note'])
    return lines


def _generate_xlsx(report, filter_text, today):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = 'Financial Report'

    ws['A1'] = 'SPIM Suite – Financial Report'
    ws['A1'].font = Font(bold=True, size=14, color='0F172A')
    rows = report['detail']
    for line in _header_lines(report, filter_text, today):
        ws.append([line])
        ws.cell(row=ws.max_row, column=1).font = Font(size=10, color='475569')
    ws.append([])

    headers = ['Period', 'Income (₹)', 'Site Expenses (₹)', 'Net Balance (₹)', 'Transactions',
               'Salary, reference only (₹)']
    ws.append(headers)
    hdr_row  = ws.max_row
    hdr_fill = PatternFill(start_color='0F172A', end_color='0F172A', fill_type='solid')
    hdr_font = Font(color='FFFFFF', bold=True, size=10)
    thin     = Side(style='thin', color='E2E8F0')
    border   = Border(left=thin, right=thin, top=thin, bottom=thin)
    for col in range(1, 7):
        cell = ws.cell(row=hdr_row, column=col)
        cell.fill, cell.font = hdr_fill, hdr_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = border
    ws.row_dimensions[hdr_row].height = 22

    alt_fill = PatternFill(start_color='F8FAFC', end_color='F8FAFC', fill_type='solid')
    num_fmt  = '#,##0.00'
    for ri, r in enumerate(rows):
        ws.append([r['label'], round(r['income'],2), round(r['expense'],2), round(r['net'],2), r['transactions'],
                   round(r['salary'],2)])
        rn = ws.max_row
        fill = alt_fill if ri % 2 == 1 else None
        for col in range(1, 7):
            cell = ws.cell(row=rn, column=col)
            cell.border = border
            if fill:
                cell.fill = fill
        ws.cell(row=rn, column=1).alignment = Alignment(horizontal='left')
        for col in range(2, 7):
            ws.cell(row=rn, column=col).alignment = Alignment(horizontal='right')
        ws.cell(row=rn, column=6).number_format = num_fmt
        ws.cell(row=rn, column=2).font        = Font(color='059669', bold=True)
        ws.cell(row=rn, column=2).number_format = num_fmt
        ws.cell(row=rn, column=3).font        = Font(color='DC2626', bold=True)
        ws.cell(row=rn, column=3).number_format = num_fmt
        nc = '059669' if r['net'] >= 0 else 'DC2626'
        ws.cell(row=rn, column=4).font        = Font(color=nc, bold=True)
        ws.cell(row=rn, column=4).number_format = num_fmt

    if rows:
        ti = sum(r['income'] for r in rows)
        te = sum(r['expense'] for r in rows)
        tn = sum(r['net'] for r in rows)
        tt = sum(r['transactions'] for r in rows)
        ts = sum(r['salary'] for r in rows)
        ws.append(['TOTAL', round(ti,2), round(te,2), round(tn,2), tt, round(ts,2)])
        tr = ws.max_row
        tf = PatternFill(start_color='F1F5F9', end_color='F1F5F9', fill_type='solid')
        for col in range(1, 7):
            cell = ws.cell(row=tr, column=col)
            cell.fill, cell.font, cell.border = tf, Font(bold=True), border
            cell.alignment = Alignment(horizontal='right' if col > 1 else 'left')
        ws.cell(row=tr, column=2).font = Font(color='059669', bold=True)
        ws.cell(row=tr, column=2).number_format = num_fmt
        ws.cell(row=tr, column=3).font = Font(color='DC2626', bold=True)
        ws.cell(row=tr, column=3).number_format = num_fmt
        nc = '059669' if tn >= 0 else 'DC2626'
        ws.cell(row=tr, column=4).font = Font(color=nc, bold=True)
        ws.cell(row=tr, column=4).number_format = num_fmt
        ws.cell(row=tr, column=6).number_format = num_fmt

    for i, w in enumerate([26, 16, 18, 18, 14, 28], 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _generate_pdf(report, filter_text, today):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import cm
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4),
                            leftMargin=1.5*cm, rightMargin=1.5*cm,
                            topMargin=1.5*cm, bottomMargin=1.5*cm)
    story = []

    story.append(Paragraph('SPIM Suite – Financial Report', ParagraphStyle(
        'T', fontSize=16, fontName='Helvetica-Bold',
        textColor=colors.HexColor('#0f172a'), spaceAfter=4)))
    rows = report['detail']
    info = ParagraphStyle('S', fontSize=10, leading=14, fontName='Helvetica',
                          textColor=colors.HexColor('#475569'))
    for line in _header_lines(report, filter_text, today):
        story.append(Paragraph(escape(line), info))
    story.append(Spacer(1, 12))

    if not rows:
        story.append(Paragraph('No data available for this period.', getSampleStyleSheet()['Normal']))
    else:
        header = ['Period', 'Income (₹)', 'Site Expenses (₹)', 'Net Balance (₹)', 'Txns', 'Salary (ref.)']
        data = [header]
        for r in rows:
            net_str = f"₹{r['net']:.2f}" if r['net'] >= 0 else f"-₹{abs(r['net']):.2f}"
            data.append([r['label'], f"₹{r['income']:.2f}", f"₹{r['expense']:.2f}", net_str, str(r['transactions']),
                         f"₹{r['salary']:.2f}"])

        ti = sum(r['income'] for r in rows)
        te = sum(r['expense'] for r in rows)
        tn = sum(r['net'] for r in rows)
        tt = sum(r['transactions'] for r in rows)
        data.append(['TOTAL', f"₹{ti:.2f}", f"₹{te:.2f}",
                     f"₹{tn:.2f}" if tn >= 0 else f"-₹{abs(tn):.2f}", str(tt),
                     f"₹{sum(r['salary'] for r in rows):.2f}"])

        t = Table(data, colWidths=[6*cm, 4.5*cm, 4.5*cm, 5*cm, 2.5*cm, 4*cm], repeatRows=1)
        t.setStyle(TableStyle([
            ('BACKGROUND',  (0,0), (-1,0),  colors.HexColor('#0f172a')),
            ('TEXTCOLOR',   (0,0), (-1,0),  colors.white),
            ('FONTNAME',    (0,0), (-1,0),  'Helvetica-Bold'),
            ('FONTSIZE',    (0,0), (-1,0),  10),
            ('TOPPADDING',  (0,0), (-1,0),  8),
            ('BOTTOMPADDING',(0,0),(-1,0),  8),
            ('FONTNAME',    (0,1), (-1,-1), 'Helvetica'),
            ('FONTSIZE',    (0,1), (-1,-1), 9),
            ('ROWBACKGROUNDS',(0,1),(-1,-2),[colors.white, colors.HexColor('#f8fafc')]),
            ('TOPPADDING',  (0,1), (-1,-1), 6),
            ('BOTTOMPADDING',(0,1),(-1,-1), 6),
            ('BACKGROUND',  (0,-1),(-1,-1), colors.HexColor('#f1f5f9')),
            ('FONTNAME',    (0,-1),(-1,-1), 'Helvetica-Bold'),
            ('ALIGN',       (1,0), (-1,-1), 'RIGHT'),
            ('ALIGN',       (0,0), (0,-1),  'LEFT'),
            ('TEXTCOLOR',   (1,1), (1,-2),  colors.HexColor('#059669')),
            ('TEXTCOLOR',   (2,1), (2,-2),  colors.HexColor('#dc2626')),
            ('GRID',        (0,0), (-1,-1), 0.5, colors.HexColor('#e2e8f0')),
        ]))
        story.append(t)

    doc.build(story)
    return buf.getvalue()


# ─── views ───────────────────────────────────────────────────────────────────

def _filter_text(user, params):
    """The non-period filters in words, for the exports."""
    parts = []
    site = params.get('site', '')
    if site:
        parts.append(f'Site={site if site_key(site) else NO_SITE_LABEL}')
    branch = params.get('branch', '')
    if branch.isdigit():
        found = Branch.objects.filter(admin_id=get_admin_id(user), pk=branch).first()
        if found:
            parts.append(f'Branch={found.name}')
    category = params.get('category', '')
    if category:
        parts.extend(f"Category={c['name']}"
                     for c in _all_categories(user) if c['id'] == category)
    for field, label in (('min_amount', 'Min'), ('max_amount', 'Max')):
        if params.get(field):
            parts.append(f'{label}={params[field]}')
    return ' | '.join(parts)


@login_required
def reports_index(request):
    user = request.user
    start, end, error = _select_period(request.GET)
    periods = [] if error else [_report(user, request.GET, start, end)]

    iso = (start.isoformat(), end.isoformat())
    return render(request, 'reports/index.html', {
        'periods':      periods,
        'periods_json': json.dumps(periods),
        'date_error':   error,
        'cycles':       _cycle_options(user),
        'selected_cycle': get_salary_cycle(end)['month_key'] if _is_cycle(start, end) else '',
        'presets':      [{'name': n, 'start': a.isoformat(), 'end': b.isoformat(),
                          'active': (a.isoformat(), b.isoformat()) == iso}
                         for n, a, b in _presets()],
        'branches':     Branch.objects.filter(admin_id=get_admin_id(user)),
        'sites':        site_choices(get_admin_id(user)),
        'all_categories': _all_categories(user),
        'filters': {
            'site':       request.GET.get('site', ''),
            'branch':     request.GET.get('branch', ''),
            'category':   request.GET.get('category', ''),
            'min_amount': request.GET.get('min_amount', ''),
            'max_amount': request.GET.get('max_amount', ''),
            'date_from':  iso[0],
            'date_to':    iso[1],
        },
    })


@login_required
def reports_download(request):
    user  = request.user
    fmt   = request.GET.get('format', 'xlsx')
    today = today_ist()

    start, end, error = _select_period(request.GET)
    if error:
        return HttpResponse(error, status=400)
    report = _report(user, request.GET, start, end)
    filter_text = _filter_text(user, request.GET)
    fname = f"financial-report-{start.strftime('%Y%m%d')}-{end.strftime('%Y%m%d')}"

    # Task 6: real XLSX
    if fmt == 'xlsx':
        content = _generate_xlsx(report, filter_text, today)
        resp = HttpResponse(content, content_type=(
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'))
        resp['Content-Disposition'] = f'attachment; filename="{fname}.xlsx"'
        return resp

    # Task 5: real PDF via reportlab
    if fmt == 'pdf':
        content = _generate_pdf(report, filter_text, today)
        resp = HttpResponse(content, content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="{fname}.pdf"'
        return resp

    return HttpResponse('Unsupported format', status=400)
