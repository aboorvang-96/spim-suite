"""Shared helpers for the Projects module.

Kept small so cross-module imports (e.g. from `attendance`) don't drag in
the full view layer just to reuse a couple of write-path utilities.
"""
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import WorkDetailSuggestion


def script_json(value):
    """JSON-encode `value` for embedding inside a <script> block.

    Escapes the four characters that can break out of a script context
    (`<`, `>`, `&`, line separators). Returns a `SafeString` so Django's
    template engine does not HTML-escape the JSON again.
    """
    import json as _json
    from django.utils.safestring import mark_safe
    s = _json.dumps(value).translate({
        ord('<'): '\\u003c',
        ord('>'): '\\u003e',
        ord('&'): '\\u0026',
        0x2028:   '\\u2028',
        0x2029:   '\\u2029',
    })
    return mark_safe(s)


def sites_for_admin(admin_id, restrict_attendance_to=None):
    """Canonical site-name list for a tenant.

    SOURCE OF TRUTH: projects.Site rows for `admin_id` with `is_active=True`.
    Attendance CharField strings and legacy Transaction.location_site values
    are NOT read here — they were how junk labels ("v18", "SAFETY", a driver
    name typed into the site field) used to leak into the site universe.

    Case-insensitive dedup; sorted A→Z. Blank / whitespace-only entries are
    dropped. Returns list[str].

    `restrict_attendance_to` is accepted for signature compatibility but
    IGNORED — the attendance leg no longer feeds this helper.
    """
    canonical = {}

    def _add(name):
        if not name:
            return
        n = name.strip()
        if not n:
            return
        k = n.lower()
        if k not in canonical:
            canonical[k] = n

    try:
        from .models import Site as ProjSite
        for n in (
            ProjSite.objects
            .filter(admin_id=admin_id, is_active=True)
            .values_list('name', flat=True)
        ):
            _add(n)
    except Exception:
        pass

    return sorted(canonical.values(), key=lambda s: s.lower())


def client_sites_for_admin(admin_id):
    """Client/Site rich list for a tenant.

    Source: projects.Site rows (join to ProjectClient) — active only.
    Attendance-only orphan names are no longer surfaced here; adding a site
    is a Projects-module action.

    Case-insensitive dedup on site_name. Sorted by label. Returns:
        [{'client_name': str, 'site_name': str, 'label': 'CLIENT / SITE',
          'site_id': int}, ...]
    """
    from .models import Site as ProjSite

    canonical = {}   # site_name_lower → dict

    try:
        rows = (
            ProjSite.objects
            .filter(admin_id=admin_id, is_active=True)
            .select_related('client')
            .values('id', 'name', 'client__name')
        )
        for r in rows:
            name = (r['name'] or '').strip()
            if not name:
                continue
            key = name.lower()
            if key in canonical:
                continue
            client_name = (r['client__name'] or '—').strip() or '—'
            canonical[key] = {
                'client_name': client_name,
                'site_name':   name,
                'label':       f"{client_name} / {name}",
                'site_id':     r['id'],
            }
    except Exception:
        pass

    return sorted(canonical.values(), key=lambda d: d['label'].lower())


def client_site_label(admin_id, site_name):
    """Return 'CLIENT / SITE' display label for a bare site_name.

    Lookup is case-insensitive against projects.Site rows for this admin.
    Because Site.name is unique per (admin_id, name), one match at most.
    Fallback: '— / SITE' when no Projects.Site row exists.
    """
    name = (site_name or '').strip()
    if not name:
        return ''
    try:
        from .models import Site as ProjSite
        from config.request_memo import current
        memo = current()
        if memo is None:
            matches = list(
                ProjSite.objects
                .filter(admin_id=admin_id, name__iexact=name)
                .select_related('client')
                .values_list('client__name', 'name')[:2]
            )
        else:
            # A page asks for one label per card, filter option and panel
            # row: read the tenant's sites once per request instead.
            key = ('site_labels', admin_id)
            if key not in memo:
                by_name = {}
                for client_name, site in (
                    ProjSite.objects.filter(admin_id=admin_id)
                    .values_list('client__name', 'name')
                ):
                    by_name.setdefault((site or '').lower(), []).append(
                        (client_name, site))
                memo[key] = by_name
            matches = memo[key].get(name.lower(), [])[:2]
        if len(matches) > 1:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "client_site_label: multiple Site rows for admin=%s name=%r",
                admin_id, name,
            )
            return f"Multiple / {name}"
        if matches:
            client_name = (matches[0][0] or '—').strip() or '—'
            display     = (matches[0][1] or name).strip()
            return f"{client_name} / {display}"
    except Exception:
        pass
    return f"— / {name}"


def bump_work_detail_suggestion(admin_id, text, user):
    """
    Insert or increment a WorkDetailSuggestion row for `text`.

    Case-insensitive; preserves the first-seen casing. No-op for blanks.
    Best-effort — swallows every exception so a suggestion-corpus hiccup
    can never take down the caller's write path.
    """
    # WorkDetailSuggestion.text is max_length=200 but attendance work_details
    # is an unbounded TextField. A longer entry raised DataError here.
    text = (text or '').strip()[:200]
    if not text:
        return
    try:
        # Own SAVEPOINT: this runs inside save_attendance's atomic block. A
        # swallowed DB error without a savepoint left the transaction aborted,
        # and Postgres silently rolled back the attendance row on COMMIT.
        with transaction.atomic():
            existing = (
                WorkDetailSuggestion.objects
                .filter(admin_id=admin_id, text__iexact=text)
                .first()
            )
            now = timezone.now()
            if existing:
                WorkDetailSuggestion.objects.filter(pk=existing.pk).update(
                    usage_count=F('usage_count') + 1,
                    last_used_at=now,
                )
            else:
                WorkDetailSuggestion.objects.create(
                    admin_id=admin_id,
                    text=text,
                    usage_count=1,
                    last_used_at=now,
                    created_by=user if getattr(user, 'is_authenticated', False) else None,
                )
    except Exception:
        return
