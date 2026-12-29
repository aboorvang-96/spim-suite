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

from finance.services.additional_rows import is_additional, strip_marker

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


def group_card_rows(expense_entries=None, income_entries=None,
                    income_per_entry=False):
    """Return a list of per-date rows (date ASC) plus totals.

    income_per_entry=True (Income page + Income downloads): every income
    entry is its own row, sorted (date, id) — nothing is merged by date.
    Default False keeps the Expense page's one-row-per-date behaviour.

    expense_entries: iterable of dicts {id, date, amount (Decimal),
                     category ('food'|'room'|…|''), remarks}
    income_entries:  iterable of dicts {id, date, amount (Decimal),
                     from_account, to_account, remarks}

    Returns: {
        'rows':         list of per-date dicts (see below),
        'additional':   the single "Additional" row (same shape, date=None,
                        always present, always rendered last). Entries whose
                        remarks start with the [ADDITIONAL] marker, or that
                        carry additional=True, go here and never into 'rows'.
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

    def _new_slot(d):
        return {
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

    def _slot(d, unique=None):
        # `unique` (income_per_entry) gives every entry its own row; rows still
        # sort by (date, id) below.
        key = d if unique is None else (d, unique)
        g = by_date.get(key)
        if g is None:
            g = by_date[key] = _new_slot(d)
        return g

    # The single "Additional" row: entries carrying the reserved marker (or
    # flagged additional=True by the caller) land here instead of a date row.
    add_slot = _new_slot(None)

    cat_totals  = {k: Decimal('0') for k in CAT_KEYS}
    debit_total  = Decimal('0')
    credit_total = Decimal('0')

    for e in (expense_entries or []):
        d = e.get('date')
        if not d:
            continue
        amt = e.get('amount') or Decimal('0')
        extra = bool(e.get('additional')) or is_additional(e.get('remarks'))
        g = add_slot if extra else _slot(d)
        g['debit'] += amt
        debit_total += amt
        cat = e.get('category') or ''
        if cat in g['cats']:
            g['cats'][cat] += amt
            g['cat_counts'][cat] += 1
            cat_totals[cat] += amt
        _rem = strip_marker(e.get('remarks')) if extra else (e.get('remarks') or '')
        g['remarks_raw'].append(_rem)
        g['expense_items'].append({
            'id':       e.get('id'),
            'amount':   amt,
            'category': cat,
            'remarks':  _rem,
        })

    for i in (income_entries or []):
        d = i.get('date')
        if not d:
            continue
        amt = i.get('amount') or Decimal('0')
        extra = bool(i.get('additional')) or is_additional(i.get('remarks'))
        if extra:
            g = add_slot
        elif income_per_entry:
            g = _slot(d, (int(i.get('id') or 0), len(by_date)))
        else:
            g = _slot(d)
        g['credit'] += amt
        credit_total += amt
        _rem = strip_marker(i.get('remarks')) if extra else (i.get('remarks') or '')
        g['from_accounts_raw'].append(i.get('from_account') or '')
        g['to_accounts_raw'].append(i.get('to_account') or '')
        g['remarks_raw'].append(_rem)
        g['income_items'].append({
            'id':           i.get('id'),
            'amount':       amt,
            'from_account': i.get('from_account') or '',
            'to_account':   i.get('to_account') or '',
            'remarks':      _rem,
        })

    def _finalize(g):
        g['from_accounts'] = _comma_join_distinct(g.pop('from_accounts_raw'))
        g['to_accounts']   = _comma_join_distinct(g.pop('to_accounts_raw'))
        g['remarks']       = _comma_join_distinct(g.pop('remarks_raw'))
        g['entry_count']   = len(g['expense_items']) + len(g['income_items'])
        # Expense-side identity of the row, used by the inline debit editor
        # (never includes income): ids to delete, and the expense remarks
        # exactly as save_expense_day compares them (orig_remarks).
        g['pks_csv'] = ','.join(
            str(x['id']) for x in g['expense_items'] if x.get('id') is not None)
        _seen = []
        for x in g['expense_items']:
            r = (x['remarks'] or '').strip()
            if r and r not in _seen:
                _seen.append(r)
        g['expense_remarks'] = ' | '.join(_seen)
        # Template-friendly ordered list of category cells.
        g['cat_list'] = [
            {
                'key':    k,
                'amount': g['cats'][k],
                'count':  g['cat_counts'][k],
            } for k in CAT_KEYS
        ]
        return g

    def _sort_key(k):
        # Plain date keys (merged rows) vs (date, (id, n)) keys (per-entry).
        return (k, (0, 0)) if not isinstance(k, tuple) else k

    rows = [_finalize(by_date[k]) for k in sorted(by_date.keys(), key=_sort_key)]

    # Additional row — always present (even with no entries), always last.
    additional = _finalize(add_slot)
    additional['is_additional'] = True
    additional['label'] = 'Additional'
    if len(additional['expense_items']) == 1:
        additional['only_expense'] = additional['expense_items'][0]
    if len(additional['income_items']) == 1:
        additional['only_income'] = additional['income_items'][0]

    return {
        'rows':         rows,
        'additional':   additional,
        'cat_totals':   cat_totals,
        'cat_total_list': [{'key': k, 'amount': cat_totals[k]} for k in CAT_KEYS],
        'debit_total':  debit_total,
        'credit_total': credit_total,
    }
