"""
Picked up automatically by `gunicorn config.wsgi:application` run from the
project root (the Railway start command).

Gunicorn's default is one sync worker: one request at a time, so a slow page
also held up sw.js, icons and every other user. Workers x threads = how many
requests are served at once.
"""
import os

workers = int(os.environ.get('WEB_CONCURRENCY', '3'))
worker_class = 'gthread'
threads = 4
timeout = 120
