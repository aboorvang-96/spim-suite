"""
Slow-request log + request memo.

Any request taking more than SLOW_SECONDS is logged with its path, status,
duration, database query count and time spent in the database. No query
strings, SQL, user or other personal data are logged.
"""
import logging
import time

from django.db import connection

from .request_memo import request_memo

logger = logging.getLogger('spim.slow')

SLOW_SECONDS = 2.0


class _QueryCounter:
    """connection.execute_wrapper callable; works with DEBUG off."""

    def __init__(self):
        self.count = 0
        self.seconds = 0.0

    def __call__(self, execute, sql, params, many, context):
        start = time.monotonic()
        try:
            return execute(sql, params, many, context)
        finally:
            self.count += 1
            self.seconds += time.monotonic() - start


class SlowRequestMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        counter = _QueryCounter()
        start = time.monotonic()
        with connection.execute_wrapper(counter):
            if request.method in ('GET', 'HEAD'):
                with request_memo():
                    response = self.get_response(request)
            else:
                response = self.get_response(request)
        elapsed = time.monotonic() - start
        if elapsed >= SLOW_SECONDS:
            logger.warning(
                'SLOW %s %s status=%s time=%.2fs queries=%d db=%.2fs',
                request.method, request.path, response.status_code,
                elapsed, counter.count, counter.seconds,
            )
        return response
