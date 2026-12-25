"""The "Additional" row of every Income / Expense site card.

Each card gets one extra row, always LAST, for extra / excess amounts. It has
no model of its own: an additional entry is an ordinary Transaction (expense)
or Income row dated the last day of the selected month (capped at today and at
the end of the selected range) whose text field starts with a reserved marker.

  * Expense: Transaction.description  -> "[ADDITIONAL] <remarks>"
  * Income:  Income.remarks           -> "[ADDITIONAL] <remarks>"

Marked rows are kept out of the dated rows and shown only in the Additional
row. They stay real rows in the database, so every ledger / tile / total
already counts them. Nothing here touches the mobile API: the text is simply
the stored description with a prefix.
"""
import calendar
import datetime

ADDITIONAL_MARKER = '[ADDITIONAL]'
ADDITIONAL_LABEL = 'Additional'


def is_additional(text):
    """True when a description / remarks value carries the Additional marker."""
    return (text or '').lstrip().startswith(ADDITIONAL_MARKER)


def strip_marker(text):
    """The user-visible text without the marker (safe for None)."""
    s = (text or '').lstrip()
    if s.startswith(ADDITIONAL_MARKER):
        s = s[len(ADDITIONAL_MARKER):]
    return s.strip()


def with_marker(text, limit=None):
    """Marker + text. `limit` caps the whole stored value (marker included)."""
    body = strip_marker(text)
    out = ADDITIONAL_MARKER + (' ' + body if body else '')
    return out[:limit] if limit else out


def keep_marker(old_text, new_text, limit=None):
    """Value to store when an entry is edited: the new text, re-prefixed with
    the marker if the entry being edited was an Additional entry."""
    if is_additional(old_text):
        return with_marker(new_text, limit)
    return new_text


def additional_date(range_end, today=None):
    """Date an Additional entry is saved under: the last day of the selected
    month, capped at today (current month) and at the end of the range."""
    if today is None:
        from accounts.date_utils import today_ist
        today = today_ist()
    last = calendar.monthrange(range_end.year, range_end.month)[1]
    month_end = datetime.date(range_end.year, range_end.month, last)
    return min(month_end, today, range_end)
