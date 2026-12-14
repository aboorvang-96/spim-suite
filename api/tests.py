import datetime

from django.test import TestCase

from employees.models import Employee
from projects.models import MachineLocation, WorkLog

from .models import MobileAuthToken


class MobileWorklogsGetTests(TestCase):
    """GET /api/mobile/worklogs/ once fell through without a response (500)."""

    URL = '/api/mobile/worklogs/'

    def setUp(self):
        self.emp = Employee.objects.create(
            name='Test Worker', employee_id='T001', admin_id='T1')
        self.token = MobileAuthToken.objects.create(employee=self.emp)

    def _get(self):
        return self.client.get(
            self.URL,
            HTTP_AUTHORIZATION=f'Bearer {self.token.key}',
            HTTP_APP_VERSION='2.0.0',
        )

    def test_no_work_logs_returns_empty_list(self):
        response = self._get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'worklogs': []})

    def test_returns_only_this_employees_work_logs(self):
        machine = MachineLocation.objects.create(admin_id='T1', name='G001')
        mine = WorkLog.objects.create(
            admin_id='T1', date=datetime.date(2026, 1, 5), location=machine,
            site='KKNPP', work_details='Painting', remarks='done', tmp=4)
        mine.employees.add(self.emp)
        WorkLog.objects.create(
            admin_id='T1', date=datetime.date(2026, 1, 6), location=machine)

        response = self._get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['worklogs'], [{
            'id': mine.id, 'date': '2026-01-05', 'location': 'G001',
            'site': 'KKNPP', 'work_details': 'Painting', 'remarks': 'done',
            'tmp': 4,
        }])
