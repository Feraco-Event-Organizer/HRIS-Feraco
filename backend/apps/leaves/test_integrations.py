from datetime import date

from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.personnel.models import Employee

from .models import LeaveRequest, LeaveRequestDate, LeaveType

KEY = 'k' * 40
URL = '/api/integrations/crm/time-off/'


@override_settings(CRM_INTEGRATION_KEY=KEY)
class CrmTimeOffTests(TestCase):
    def setUp(self):
        self.annual = LeaveType.objects.create(name='Cuti Tahunan', code='ANNUAL', kind='LEAVE')
        self.sick = LeaveType.objects.create(name='Izin Sakit', code='SICK', kind='PERMISSION')

    def emp(self, code, **fields):
        return Employee.objects.create(employee_id=code, full_name=code, **fields)

    def leave(self, employee, start, end, leave_type=None, status='APPROVED', days=()):
        lr = LeaveRequest.objects.create(
            employee=employee, leave_type=leave_type or self.annual, start_date=start, end_date=end,
            status=status, reason='rahasia', total_days=1,
        )
        for day, portion, session in days:
            LeaveRequestDate.objects.create(leave_request=lr, date=day, portion=portion, half_session=session)
        return lr

    def ask(self, emails, key=KEY, date_from='2026-12-28', date_to='2027-01-14'):
        headers = {'Authorization': f'Bearer {key}'} if key is not None else {}
        return self.client.post(
            URL, {'date_from': date_from, 'date_to': date_to, 'emails': emails},
            content_type='application/json', headers=headers,
        )

    def result(self, email, **kwargs):
        res = self.ask([email], **kwargs)
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()['results'][0]

    def test_wrong_or_missing_key_is_refused(self):
        for key in (None, '', 'wrong', KEY + 'x', 'ké'):
            self.assertEqual(self.ask(['a@x.id'], key=key).status_code, 403, key)

    def test_browser_session_does_not_replace_the_key(self):
        self.client.force_login(User.objects.create_user(username='u@x.id', email='u@x.id', password='x'))
        self.assertEqual(self.ask(['a@x.id'], key=None).status_code, 403)

    def test_missing_or_short_key_setting_turns_the_endpoint_off(self):
        for value in ('', 'short'):
            with override_settings(CRM_INTEGRATION_KEY=value):
                self.assertEqual(self.ask(['a@x.id'], key=value).status_code, 404)

    def test_matches_personal_company_and_login_email_in_any_case(self):
        user = User.objects.create_user(username='login@x.id', email='login@x.id', password='x')
        self.emp('E1', personal_email='Pribadi@Gmail.com')
        self.emp('E2', company_email='kantor@x.id')
        self.emp('E3', user=user)
        for email in ('pribadi@gmail.com', 'KANTOR@x.id', 'login@x.id'):
            self.assertTrue(self.result(email)['matched'], email)

    def test_unknown_inactive_and_ambiguous_emails_do_not_match(self):
        self.leave(self.emp('E1', personal_email='keluar@x.id', employment_status='INACTIVE'),
                   date(2026, 12, 31), date(2026, 12, 31))
        self.emp('E2', personal_email='dua@x.id')
        self.emp('E3', company_email='dua@x.id')
        for email in ('tidak.ada@x.id', 'keluar@x.id', 'dua@x.id'):
            self.assertEqual(self.result(email), {'email': email, 'matched': False, 'days': []})

    def test_only_approved_days_inside_the_range(self):
        ani = self.emp('E1', personal_email='ani@x.id')
        self.leave(ani, date(2026, 12, 26), date(2026, 12, 29))
        self.leave(ani, date(2027, 1, 5), date(2027, 1, 5), status='PENDING')
        self.leave(ani, date(2027, 1, 6), date(2027, 1, 6), status='CANCELLED')
        self.assertEqual([d['date'] for d in self.result('ani@x.id')['days']], ['2026-12-28', '2026-12-29'])

    def test_only_picked_days_with_half_sessions(self):
        ani = self.emp('E1', personal_email='ani@x.id')
        self.leave(ani, date(2026, 12, 28), date(2027, 1, 4), days=[
            (date(2026, 12, 28), 'FULL', ''), (date(2026, 12, 30), 'HALF', 'MORNING'), (date(2027, 1, 4), 'HALF', ''),
        ])
        self.assertEqual(self.result('ani@x.id')['days'], [
            {'date': '2026-12-28', 'kind': 'LEAVE', 'session': 'FULL'},
            {'date': '2026-12-30', 'kind': 'LEAVE', 'session': 'MORNING'},
            {'date': '2027-01-04', 'kind': 'LEAVE', 'session': 'HALF'},
        ])

    def test_morning_and_afternoon_requests_make_a_full_day(self):
        ani, day = self.emp('E1', personal_email='ani@x.id'), date(2026, 12, 30)
        self.leave(ani, day, day, leave_type=self.sick, days=[(day, 'HALF', 'MORNING')])
        self.leave(ani, day, day, days=[(day, 'HALF', 'AFTERNOON')])
        self.assertEqual(self.result('ani@x.id')['days'], [{'date': '2026-12-30', 'kind': 'LEAVE', 'session': 'FULL'}])

    def test_no_type_reason_or_other_employee_in_the_answer(self):
        self.leave(self.emp('E1', personal_email='ani@x.id'), date(2026, 12, 31), date(2026, 12, 31), leave_type=self.sick)
        self.leave(self.emp('E2', personal_email='budi@x.id'), date(2026, 12, 31), date(2026, 12, 31))
        res = self.ask(['ani@x.id'])
        self.assertEqual(res.json()['results'], [
            {'email': 'ani@x.id', 'matched': True,
             'days': [{'date': '2026-12-31', 'kind': 'PERMISSION', 'session': 'FULL'}]},
        ])
        for secret in ('sakit', 'sick', 'rahasia', 'budi'):
            self.assertNotIn(secret, res.content.decode().lower())

    def test_bad_input_is_refused(self):
        self.assertEqual(self.ask(['bukan email']).status_code, 400)
        self.assertEqual(self.ask(['a@x.id'], date_from='2027-01-15').status_code, 400)
        self.assertEqual(self.ask(['a@x.id'], date_to='2027-06-01').status_code, 400)
        self.assertEqual(self.ask([f'a{i}@x.id' for i in range(501)]).status_code, 400)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(URL, headers={'Authorization': f'Bearer {KEY}'}).status_code, 405)
