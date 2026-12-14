"""
Request-scoped memo for lookups a page repeats many times.

Active only while a GET/HEAD request is being handled (see
config/middleware.py), so nothing is shared between requests or users and a
page that writes always reads fresh.
"""
from contextlib import contextmanager
from contextvars import ContextVar

_memo = ContextVar('spim_request_memo', default=None)


@contextmanager
def request_memo():
    token = _memo.set({})
    try:
        yield
    finally:
        _memo.reset(token)


def current():
    """The memo dict, or None outside a memoised request."""
    return _memo.get()
