"""
One place that decides which REAL site a raw site label belongs to.

Hierarchy (Projects module): ProjectClient > Site > MachineLocation.
Money rows (Income / Transaction .location_site) and attendance
(.working_site, .machine) carry free-text labels that can be a Site name, a
machine / vehicle name, or something that is neither. Site cards, the Salary
Expenses panel, the Dashboard, Reports and exports must list real Sites only,
so every raw label is resolved here through the Projects relationships:

    label == Site.name              -> that Site            (kind 'site')
    label == MachineLocation.name   -> the machine's Site   (kind 'machine')
    blank / "(No Site)"             -> no site              (kind 'blank')
    anything else                   -> unmapped             (kind 'unmapped')

Matching is exact on the name (case-insensitive), against the tenant's own
Projects rows. There is no substring or pattern guessing.

Where an unmapped label goes:
  * income / manual expenses -> the one existing "(No Site)" bucket
  * salary reference         -> one "(Unmapped)" line (salary has no card)
The labels are collected (resolver.unmapped) so they can be listed.

Read-only. Two small queries per tenant; reused for the whole request.
"""
from collections import defaultdict

UNMAPPED_LABEL = '(Unmapped)'
UNMAPPED_KEY = '(unmapped)'


def _norm(raw):
    return (raw or '').strip()


class SiteResolver:
    def __init__(self, admin_id):
        from attendance.site_utils import OFFICE_SITE_NAME
        from projects.models import MachineLocation, Site

        self.admin_id = admin_id
        self._sites = {}      # lower name -> canonical Site name
        self._machines = {}   # lower machine name -> parent Site name
        self._site_machines = defaultdict(list)   # lower site name -> [machine names]
        # labels that resolved to nothing: {label: {'income': n, 'expense': n, 'salary': n}}
        self.unmapped = defaultdict(lambda: defaultdict(int))

        try:
            for name in Site.objects.filter(admin_id=admin_id).values_list('name', flat=True):
                n = _norm(name)
                if n:
                    self._sites.setdefault(n.lower(), n)
            # OFFICE is the system fallback site for attendance with no site.
            self._sites.setdefault(OFFICE_SITE_NAME.lower(), OFFICE_SITE_NAME)
            owners = defaultdict(set)   # lower machine name -> {lower site names}
            for mname, sname in (MachineLocation.objects.filter(admin_id=admin_id)
                                 .values_list('name', 'site__name')):
                m, s = _norm(mname), _norm(sname)
                if m and s and m.lower() not in self._sites:
                    owners[m.lower()].add(s.lower())
                    self._machines.setdefault(m.lower(), self._sites.get(s.lower(), s))
                    self._site_machines[s.lower()].append(m)
            # A machine name that exists under several sites says nothing
            # about which site a bare label means: leave it unresolved
            # instead of guessing the first one.
            for mkey, sites in owners.items():
                if len(sites) > 1:
                    self._machines.pop(mkey, None)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "SiteResolver: Projects lookup failed admin=%s", admin_id)

    # -- lookups -----------------------------------------------------
    def kind(self, raw):
        from finance.services.site_cards import site_key
        k = site_key(raw)
        if not k:
            return 'blank'
        if k in self._sites:
            return 'site'
        if k in self._machines:
            return 'machine'
        return 'unmapped'

    def is_site(self, raw):
        return self.kind(raw) == 'site'

    def name(self, raw, source=None):
        """Canonical Site name for a raw label, or '' for blank / unmapped
        (the "(No Site)" bucket). `source` ('income' | 'expense') records an
        unmapped label for reporting."""
        from finance.services.site_cards import site_key
        k = site_key(raw)
        if not k:
            return ''
        hit = self._sites.get(k) or self._machines.get(k)
        if hit:
            return hit
        if source:
            self.unmapped[_norm(raw)][source] += 1
        return ''

    def key(self, raw, source=None):
        """site_key() of the canonical Site ('' = "(No Site)")."""
        from finance.services.site_cards import site_key
        return site_key(self.name(raw, source))

    def salary_name(self, raw):
        """Canonical Site name for a salary label; unmapped labels collapse
        into the single UNMAPPED_LABEL line (salary has no "(No Site)" card)."""
        from finance.services.site_cards import site_key
        k = site_key(raw)
        if not k:
            return ''
        hit = self._sites.get(k) or self._machines.get(k)
        if hit:
            return hit
        self.unmapped[_norm(raw)]['salary'] += 1
        return UNMAPPED_LABEL

    def aliases(self, site_name):
        """Lower-case labels whose rows belong to `site_name`: the site's own
        name plus its machines."""
        k = _norm(site_name).lower()
        return [k] + [m.lower() for m in self._site_machines.get(k, ())]

    def real_names(self, names):
        """Map names to canonical real Site names: machines roll up to their
        parent, blank / unmapped names are dropped. Order-preserving, no dups."""
        out, seen = [], set()
        for n in names or ():
            canon = self.name(n)
            if canon and canon.lower() not in seen:
                seen.add(canon.lower())
                out.append(canon)
        return out


def get_resolver(admin_id):
    """The request's resolver for a tenant (memoised while a GET is being
    handled, so every helper on one page shares a single load)."""
    from config.request_memo import current
    memo = current()
    if memo is None:
        return SiteResolver(admin_id)
    key = ('site_resolver', admin_id)
    res = memo.get(key)
    if res is None:
        res = memo[key] = SiteResolver(admin_id)
    return res
