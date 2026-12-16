"""Machines / vehicles roll up to their parent Client/Site; cards and the
salary panel list real sites only."""
from django.test import TestCase

from finance.services.site_resolver import UNMAPPED_LABEL, SiteResolver
from projects.models import MachineLocation, ProjectClient, Site


class SiteResolverTests(TestCase):
    def setUp(self):
        client = ProjectClient.objects.create(admin_id='A1', name='SUZLON')
        self.site = Site.objects.create(admin_id='A1', client=client, name='UDUMALAPET')
        MachineLocation.objects.create(admin_id='A1', site=self.site, name='K161')
        other = ProjectClient.objects.create(admin_id='A2', name='OTHER')
        other_site = Site.objects.create(admin_id='A2', client=other, name='ELSEWHERE')
        MachineLocation.objects.create(admin_id='A2', site=other_site, name='VAR218')
        self.res = SiteResolver('A1')

    def test_site_resolves_to_itself_case_insensitively(self):
        self.assertEqual(self.res.name('udumalapet'), 'UDUMALAPET')
        self.assertEqual(self.res.kind('UDUMALAPET'), 'site')

    def test_machine_rolls_up_to_parent_site(self):
        self.assertEqual(self.res.name('k161'), 'UDUMALAPET')
        self.assertEqual(self.res.key('K161'), 'udumalapet')
        self.assertEqual(self.res.salary_name('K161'), 'UDUMALAPET')

    def test_blank_and_no_site_have_no_site(self):
        for raw in (None, '', '  ', '(No Site)'):
            self.assertEqual(self.res.key(raw), '')

    def test_unmapped_label_goes_to_no_site_and_is_recorded(self):
        self.assertEqual(self.res.key('Navy', 'expense'), '')
        self.assertEqual(self.res.salary_name('Navy'), UNMAPPED_LABEL)
        self.assertEqual(dict(self.res.unmapped['Navy']), {'expense': 1, 'salary': 1})

    def test_other_tenants_machines_do_not_resolve(self):
        self.assertEqual(self.res.name('VAR218'), '')

    def test_real_names_rolls_up_and_drops_unmapped(self):
        self.assertEqual(
            self.res.real_names(['K161', 'UDUMALAPET', 'Navy', '', 'OFFICE']),
            ['UDUMALAPET', 'OFFICE'])

    def test_aliases_include_machines(self):
        self.assertEqual(self.res.aliases('UDUMALAPET'), ['udumalapet', 'k161'])
