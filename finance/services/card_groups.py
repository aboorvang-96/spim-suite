"""Shared date-grouping for Expense / Income site-card detail tables.

ONE ROW PER DATE (ascending). Used by both the screen (finance/income
templates) and the downloads (per-card PDF/Excel, top PDF/Excel).

An expense row carries per-category sums. An income entry on the same
date lands in Credit / From / To cells of the same row. Multiple
From / To / Remarks values on a date are rendered as the distinct
values joined by ", ". Database rows stay separate — the grouping is
display and export only.
"""
from collections import OrderedDict
from decimal import Decimal

CAT_KEYS = ('food', 'room', 'diesel', 'travel', 'ticket', 'other')


def _comma_join_distinct(values):
    seen, out = set(), []
    for v in values:
        v = (v or '').strip()
        if not v or v in seen:
            continue
        seen.add(v)
        out.append(v)
    return ', '.join(out)


def group_card_rows(expense_entries=None, income_entries=None):
    """Return a list of per-date rows (date ASC) plus totals.

    expense_entries: iterable of dicts {id, date, amount (Decimal),
                     category ('food'|'room'|…|''), remarks}
    income_entries:  iterable of dicts {id, date, amount (Decimal),
                     from_account, to_account, remarks}

    Returns: {
        'rows':         list of per-date dicts (see below),
        'cat_totals':   {'food': Decimal, 'room': …},
        'debit_total':  Decimal,
        'credit_total': Decimal,
    }

    Each per-date row:
      {
        'date':          datetime.date,
        'credit':        Decimal,
        'debit':         Decimal,
        'from_accounts': 'A, B',
        'to_accounts':   'X, Y',
        'remarks':       'r1, r2',
        'cats':          {'food': Decimal, …},  # per-category sum (0 if absent)
        'cat_counts':    {'food': int,     …},  # entries per category
        'expense_items': [{id, amount, category, remarks}, …],
        'income_items':  [{id, amount, from_account, to_account, remarks}, …],
        'entry_count':   int,   # len(expense_items) + len(income_items)
      }
    """
    by_date = OrderedDict()

    def _slot(d):
        g = by_date.get(d)
        if g is None:
            g = {
                'date':          d,
                'credit':        Decimal('0'),
                'debit':         Decimal('0'),
                'from_accounts_raw': [],
                'to_accounts_raw':   [],
                'remarks_raw':       [],
                'cats':       {k: Decimal('0') for k in CAT_KEYS},
                'cat_counts': {k: 0 for k in CAT_KEYS},
                'expense_items': [],
                'income_items':  [],
            }
            by_date[d] = g
        return g

    cat_totals  = {k: Decimal('0') for k in CAT_KEYS}
    debit_total  = Decimal('0')
    credit_total = Decimal('0')

    for e in (expense_entries or []):
        d = e.get('date')
        if not d:
            continue
        amt = e.get('amount') or Decimal('0')
        g = _slot(d)
        g['debit'] += amt
        debit_total += amt
        cat = e.get('category') or ''
        if cat in g['cats']:
            g['cats'][cat] += amt
            g['cat_counts'][cat] += 1
            cat_totals[cat] += amt
        g['remarks_raw'].append(e.get('remarks') or '')
        g['expense_items'].append({
            'id':       e.get('id'),
            'amount':   amt,
            'category': cat,
            'remarks':  e.get('remarks') or '',
        })

    for i in (income_entries or []):
        d = i.get('date')
        if not d:
            continue
        amt = i.get('amount') or Decimal('0')
        g = _slot(d)
        g['credit'] += amt
        credit_total += amt
        g['from_accounts_raw'].append(i.get('from_account') or '')
        g['to_accounts_raw'].append(i.get('to_account') or '')
        g['remarks_raw'].append(i.get('remarks') or '')
        g['income_items'].append({
            'id':           i.get('id'),
            'amount':       amt,
            'from_account': i.get('from_account') or '',
            'to_account':   i.get('to_account') or '',
            'remarks':      i.get('remarks') or '',
        })

    rows = []
    for d in sorted(by_date.keys()):
        g = by_date[d]
        g['from_accounts'] = _comma_join_distinct(g.pop('from_accounts_raw'))
        g['to_accounts']   = _comma_join_distinct(g.pop('to_accounts_raw'))
        g['remarks']       = _comma_join_distinct(g.pop('remarks_raw'))
        g['entry_count']   = len(g['expense_items']) + len(g['income_items'])
        # Template-friendly ordered list of category cells.
        g['cat_list'] = [
            {
                'key':    k,
                'amount': g['cats'][k],
                'count':  g['cat_counts'][k],
            } for k in CAT_KEYS
        ]
        rows.append(g)

    return {
        'rows':         rows,
        'cat_totals':   cat_totals,
        'cat_total_list': [{'key': k, 'amount': cat_totals[k]} for k in CAT_KEYS],
        'debit_total':  debit_total,
        'credit_total': credit_total,
    }
