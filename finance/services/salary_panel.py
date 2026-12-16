"""
Salary Expenses panel data builder.

Feeds the togglable side panel on the Expense Manager. Sources per-site
salary directly from AttendanceRecord (via
employees.views.compute_cycle_salary_by_site) so the panel's per-site
totals sum to the same figure the KPI tile / Salary Report PDF show —
including pre-CUTOVER attendance that never emitted [AUTO-SAL:*]
Transaction rows.

The site list is the Expense site cards' own list, so both surfaces agree.
"""
from decimal import Decimal

from finance.services.site_cards import site_key
from finance.services.site_resolver import UNMAPPED_KEY, UNMAPPED_LABEL


def build_salary_panel(cycle_start, salary_by_site, card_sites):
    """Return one entry per site card, so every site shown on the page (and
    therefore every site with salary in the cycle) is listed here too. Sites
    without salary appear with total = ₹0, rows = [].

    `salary_by_site` is build_site_ledger()['salary_by_site'];
    `card_sites` is the list build_site_cards() returned.
    Ordering: alphabetical by label.

    Shape:
        [
          {
            'label':  'UNIT 1 & 2 SPECTRO / KKNPP',
            'site':   'KKNPP',
            'total':  Decimal('39000.00'),
            'rows':   [{'date': date(2026, 8, 4),
                        'amount': Decimal('12000')}, ...],
          },
          ...
        ]
    """
    rows_by_site = {}
    for raw_site, entries in salary_by_site.items():
        by_date = rows_by_site.setdefault(site_key(raw_site), {})
        for entry in entries:
            d = entry['date']
            by_date[d] = by_date.get(d, Decimal('0')) + (entry['amount'] or Decimal('0'))

    out = []
    for card in card_sites:
        if not card['site_key']:
            continue
        by_date = rows_by_site.get(card['site_key'], {})
        rows = [{'date': d, 'amount': amt} for d, amt in by_date.items()]
        rows.sort(key=lambda r: (r['date'] or cycle_start), reverse=True)
        out.append({
            'label': card['label'],
            'site':  card['site'],
            'total': sum(by_date.values(), Decimal('0')),
            'rows':  rows,
        })

    out.sort(key=lambda b: b['label'].lower())

    # Salary whose label maps to no real site (or has none) is kept in ONE
    # extra line, so the panel still adds up to the Salary (reference) total.
    leftover = {}
    for k in ('', UNMAPPED_KEY):
        for d, amt in rows_by_site.get(k, {}).items():
            leftover[d] = leftover.get(d, Decimal('0')) + amt
    if any(leftover.values()):
        rows = [{'date': d, 'amount': amt} for d, amt in leftover.items()]
        rows.sort(key=lambda r: (r['date'] or cycle_start), reverse=True)
        out.append({
            'label': UNMAPPED_LABEL,
            'site':  UNMAPPED_LABEL,
            'total': sum(leftover.values(), Decimal('0')),
            'rows':  rows,
        })
    return out
