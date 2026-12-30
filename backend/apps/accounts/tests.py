from io import StringIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Role

User = get_user_model()


class AuthApiTests(TestCase):
    def setUp(self):
        Role.objects.create(key='ADMIN', name='Admin')
        self.user = User.objects.create_user(
            username='admin@feraco.id',
            email='admin@feraco.id',
            password='password',
        )
        self.user.role = Role.objects.get(key='ADMIN')
        self.user.save()

    def test_login_sets_session(self):
        res = self.client.post(
            reverse('login'),
            {'email': 'admin@feraco.id', 'password': 'password'},
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['email'], 'admin@feraco.id')
        self.assertIn('_auth_user_id', self.client.session)

    def test_login_invalid(self):
        res = self.client.post(
            reverse('login'),
            {'email': 'admin@feraco.id', 'password': 'wrong'},
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 400)

    def test_me_requires_auth(self):
        res = self.client.get(reverse('me'))
        self.assertEqual(res.status_code, 403)

    def test_me_returns_current_user(self):
        self.client.login(username='admin@feraco.id', password='password')
        res = self.client.get(reverse('me'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['role'], 'ADMIN')

class UserAdminApiTests(TestCase):
    def setUp(self):
        Role.objects.get_or_create(key='ADMIN', defaults={'name': 'Admin'})
        Role.objects.get_or_create(key='HR_STAFF', defaults={'name': 'HR Staff'})
        self.admin = User.objects.create_user(username='admin2@feraco.id', email='admin2@feraco.id', password='password')
        self.admin.role = Role.objects.get(key='ADMIN')
        self.admin.save()
        self.client.force_login(self.admin)

    def test_list_users(self):
        res = self.client.get(reverse('user-list'))
        self.assertEqual(res.status_code, 200)

    def test_create_user(self):
        res = self.client.post(reverse('user-list'), {
            'username': 'staff@feraco.id', 'email': 'staff@feraco.id', 'password': 'pass12345',
            'role': Role.objects.get(key='HR_STAFF').id,
        }, content_type='application/json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data['role_key'], 'HR_STAFF')

    def test_update_user(self):
        u = User.objects.create_user(username='tmp@feraco.id', email='tmp@feraco.id', password='password')
        res = self.client.patch(reverse('user-detail', args=[u.pk]), {'first_name': 'Tmp'}, content_type='application/json')
        self.assertEqual(res.status_code, 200)
        u.refresh_from_db()
        self.assertEqual(u.first_name, 'Tmp')

    def test_delete_self_rejected(self):
        res = self.client.delete(reverse('user-detail', args=[self.admin.pk]))
        self.assertEqual(res.status_code, 400)

    def test_non_admin_denied(self):
        hr = User.objects.create_user(username='hr@feraco.id', email='hr@feraco.id', password='password')
        hr.role = Role.objects.get(key='HR_STAFF')
        hr.save()
        self.client.force_login(hr)
        res = self.client.get(reverse('user-list'))
        self.assertEqual(res.status_code, 403)

class UserEmployeeRoleValidationTests(TestCase):
    """Backend must reject role/employee combinations that don't match Position.role."""

    def setUp(self):
        from apps.personnel.models import Department, Employee, Position

        Role.objects.get_or_create(key='ADMIN', defaults={'name': 'Admin'})
        Role.objects.get_or_create(key='EMPLOYEE', defaults={'name': 'Employee'})
        Role.objects.get_or_create(key='MANAGEMENT', defaults={'name': 'Management'})
        self.admin = User.objects.create_user(username='admin@test.com', email='admin@test.com', password='password')
        self.admin.role = Role.objects.get(key='ADMIN')
        self.admin.save()
        self.client.force_login(self.admin)

        self.dept = Department.objects.create(name='Ops')
        self.emp_pos = Position.objects.create(name='Staff', department=self.dept, role=Position.ROLE_EMPLOYEE)
        self.mgr_pos = Position.objects.create(name='Manager', department=self.dept, role=Position.ROLE_MANAGEMENT)
        self.emp = Employee.objects.create(employee_id='E1', full_name='Emp One', position=self.emp_pos)
        self.mgr = Employee.objects.create(employee_id='E2', full_name='Mgr One', position=self.mgr_pos)
        self.no_pos = Employee.objects.create(employee_id='E3', full_name='No Pos')

    def _create(self, role_key, employee_id):
        return self.client.post(reverse('user-list'), {
            'username': f'{role_key.lower()}x@test.com',
            'email': f'{role_key.lower()}x@test.com',
            'password': 'Feraco#2026x',
            'role': Role.objects.get(key=role_key).id,
            'employee': employee_id,
        }, content_type='application/json')

    def test_employee_role_with_employee_position_ok(self):
        res = self._create('EMPLOYEE', self.emp.id)
        self.assertEqual(res.status_code, 201)

    def test_management_role_with_management_position_ok(self):
        res = self._create('MANAGEMENT', self.mgr.id)
        self.assertEqual(res.status_code, 201)

    def test_employee_role_with_management_position_rejected(self):
        res = self._create('EMPLOYEE', self.mgr.id)
        self.assertEqual(res.status_code, 400)
        self.assertIn('employee', res.data)

    def test_management_role_with_employee_position_rejected(self):
        res = self._create('MANAGEMENT', self.emp.id)
        self.assertEqual(res.status_code, 400)
        self.assertIn('employee', res.data)

    def test_employee_without_position_rejected(self):
        res = self._create('EMPLOYEE', self.no_pos.id)
        self.assertEqual(res.status_code, 400)
        self.assertIn('employee', res.data)


class GeneralManagerUserBindingTests(TestCase):
    """GM role binds only to the General Manager employee (General Management dept, ACTIVE)."""

    def setUp(self):
        from apps.personnel.models import Department, Employee, Position

        Role.objects.get_or_create(key='ADMIN', defaults={'name': 'Admin'})
        Role.objects.get_or_create(key='GENERAL_MANAGER', defaults={'name': 'General Manager'})
        Role.objects.get_or_create(key='EMPLOYEE', defaults={'name': 'Employee'})
        Role.objects.get_or_create(key='MANAGEMENT', defaults={'name': 'Management'})
        self.admin = User.objects.create_user(username='admin@test.com', email='admin@test.com', password='password')
        self.admin.role = Role.objects.get(key='ADMIN')
        self.admin.save()
        self.client.force_login(self.admin)

        self.gm_dept = Department.objects.create(name='General Management')
        self.other_dept = Department.objects.create(name='Ops')
        self.gm_pos = Position.objects.create(name='General Manager', department=self.gm_dept, role=Position.ROLE_MANAGEMENT)
        self.mgr_pos = Position.objects.create(name='Manager', department=self.other_dept, role=Position.ROLE_MANAGEMENT)
        self.emp_pos = Position.objects.create(name='Staff', department=self.other_dept, role=Position.ROLE_EMPLOYEE)

        self.gm_emp = Employee.objects.create(employee_id='G1', full_name='Pak Ferry', department=self.gm_dept, position=self.gm_pos, employment_status='ACTIVE')
        self.mgr_emp = Employee.objects.create(employee_id='G2', full_name='Mgr', department=self.other_dept, position=self.mgr_pos, employment_status='ACTIVE')
        self.emp_emp = Employee.objects.create(employee_id='G3', full_name='Staff', department=self.other_dept, position=self.emp_pos, employment_status='ACTIVE')
        self.gm_inactive = Employee.objects.create(employee_id='G4', full_name='Old GM', department=self.gm_dept, position=self.gm_pos, employment_status='INACTIVE')

    def _create(self, role_key, employee_id):
        return self.client.post(reverse('user-list'), {
            'username': f'{role_key.lower()}{employee_id}@test.com',
            'email': f'{role_key.lower()}{employee_id}@test.com',
            'password': 'Feraco#2026x',
            'role': Role.objects.get(key=role_key).id,
            'employee': employee_id,
        }, content_type='application/json')

    def test_gm_role_with_gm_employee_ok(self):
        res = self._create('GENERAL_MANAGER', self.gm_emp.id)
        self.assertEqual(res.status_code, 201, res.data)

    def test_gm_role_with_other_employee_rejected(self):
        for emp in (self.mgr_emp, self.emp_emp, self.gm_inactive):
            with self.subTest(employee=emp.full_name):
                res = self._create('GENERAL_MANAGER', emp.id)
                self.assertEqual(res.status_code, 400)
                self.assertIn('employee', res.data)

    def test_gm_role_without_employee_rejected(self):
        res = self.client.post(reverse('user-list'), {
            'username': 'gmnoemp@test.com',
            'email': 'gmnoemp@test.com',
            'password': 'Feraco#2026x',
            'role': Role.objects.get(key='GENERAL_MANAGER').id,
        }, content_type='application/json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('employee', res.data)

    def test_existing_roles_unaffected(self):
        res = self._create('MANAGEMENT', self.mgr_emp.id)
        self.assertEqual(res.status_code, 201)
        res = self._create('EMPLOYEE', self.emp_emp.id)
        self.assertEqual(res.status_code, 201)


class PresenceTests(TestCase):
    """Online / last seen: login + heartbeat, threshold, permissions."""

    def setUp(self):
        from django.test import Client

        self.admin_role, _ = Role.objects.get_or_create(key='ADMIN', defaults={'name': 'Admin'})
        self.hr_role, _ = Role.objects.get_or_create(key='HR_STAFF', defaults={'name': 'HR Staff'})
        self.admin = User.objects.create_user(username='admin.p@feraco.id', email='admin.p@feraco.id', password='password')
        self.admin.role = self.admin_role
        self.admin.save()
        self.staff = User.objects.create_user(username='staff.p@feraco.id', email='staff.p@feraco.id', password='password')
        self.staff.role = self.hr_role
        self.staff.save()
        self.Client = Client

    def _users_by_id(self):
        self.client.force_login(self.admin)
        res = self.client.get(reverse('user-list'))
        self.assertEqual(res.status_code, 200)
        return {u['id']: u for u in res.json()}

    def test_login_sets_last_seen_at(self):
        self.assertIsNone(self.staff.last_seen_at)
        res = self.client.post(reverse('login'), {'email': 'staff.p@feraco.id', 'password': 'password'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 200)
        self.staff.refresh_from_db()
        self.assertIsNotNone(self.staff.last_seen_at)

    def test_failed_login_does_not_touch_last_seen(self):
        self.client.post(reverse('login'), {'email': 'staff.p@feraco.id', 'password': 'wrong'},
                         content_type='application/json')
        self.staff.refresh_from_db()
        self.assertIsNone(self.staff.last_seen_at)

    def test_heartbeat_updates_own_last_seen(self):
        from datetime import timedelta

        from django.utils import timezone

        old = timezone.now() - timedelta(minutes=10)
        User.objects.filter(pk=self.staff.pk).update(last_seen_at=old)
        self.client.force_login(self.staff)
        res = self.client.post(reverse('heartbeat'))
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['is_online'])
        self.staff.refresh_from_db()
        self.assertGreater(self.staff.last_seen_at, old)
        # Other users untouched.
        self.admin.refresh_from_db()
        self.assertIsNone(self.admin.last_seen_at)

    def test_heartbeat_ignores_other_user_id(self):
        self.client.force_login(self.staff)
        self.client.post(reverse('heartbeat'), {'user': self.admin.pk, 'id': self.admin.pk},
                         content_type='application/json')
        self.admin.refresh_from_db()
        self.assertIsNone(self.admin.last_seen_at)

    def test_heartbeat_requires_login(self):
        res = self.client.post(reverse('heartbeat'))
        self.assertEqual(res.status_code, 403)

    def test_heartbeat_requires_csrf(self):
        client = self.Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(client.post(reverse('heartbeat')).status_code, 403)
        self.staff.refresh_from_db()
        self.assertIsNone(self.staff.last_seen_at)

    def test_heartbeat_get_not_allowed(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('heartbeat')).status_code, 405)

    def test_heartbeat_write_throttled(self):
        self.client.force_login(self.staff)
        self.client.post(reverse('heartbeat'))
        self.staff.refresh_from_db()
        first = self.staff.last_seen_at
        self.client.post(reverse('heartbeat'))  # < 15s later: no extra write
        self.staff.refresh_from_db()
        self.assertEqual(self.staff.last_seen_at, first)

    def test_online_offline_threshold(self):
        from datetime import timedelta

        from django.utils import timezone

        now = timezone.now()
        User.objects.filter(pk=self.staff.pk).update(last_seen_at=now - timedelta(seconds=100))
        u = self._users_by_id()[self.staff.pk]
        self.assertTrue(u['is_online'])
        self.assertGreaterEqual(u['last_seen_seconds'], 100)

        User.objects.filter(pk=self.staff.pk).update(last_seen_at=now - timedelta(seconds=125))
        u = self._users_by_id()[self.staff.pk]
        self.assertFalse(u['is_online'])

        User.objects.filter(pk=self.staff.pk).update(last_seen_at=now - timedelta(minutes=18))
        u = self._users_by_id()[self.staff.pk]
        self.assertFalse(u['is_online'])
        self.assertGreaterEqual(u['last_seen_seconds'], 18 * 60)

    def test_never_logged_in(self):
        u = self._users_by_id()[self.staff.pk]
        self.assertIsNone(u['last_seen_at'])
        self.assertIsNone(u['last_seen_seconds'])
        self.assertFalse(u['is_online'])

    def test_presence_independent_of_is_active(self):
        from django.utils import timezone

        User.objects.filter(pk=self.staff.pk).update(is_active=True, last_seen_at=None)
        self.assertFalse(self._users_by_id()[self.staff.pk]['is_online'])
        User.objects.filter(pk=self.staff.pk).update(is_active=False, last_seen_at=timezone.now())
        self.assertTrue(self._users_by_id()[self.staff.pk]['is_online'])

    def test_last_seen_not_writable_via_user_admin(self):
        self.client.force_login(self.admin)
        res = self.client.patch(reverse('user-detail', args=[self.staff.pk]),
                                {'last_seen_at': '2020-01-01T00:00:00Z'}, content_type='application/json')
        self.assertEqual(res.status_code, 200)
        self.staff.refresh_from_db()
        self.assertIsNone(self.staff.last_seen_at)

    def test_presence_list_denied_for_non_admin(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('user-list')).status_code, 403)


class EmployeeSelfAccountTests(TestCase):
    """EMPLOYEE role can change own password via /api/auth/me/account/."""

    def setUp(self):
        role, _ = Role.objects.get_or_create(key='EMPLOYEE', defaults={'name': 'Employee'})
        self.emp = User.objects.create_user(username='emp.self@feraco.id', email='emp.self@feraco.id', password='lama12345')
        self.emp.role = role
        self.emp.save()
        self.client.force_login(self.emp)

    def test_employee_can_read_own_account(self):
        res = self.client.get(reverse('me-account'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['email'], 'emp.self@feraco.id')

    def test_employee_can_change_password(self):
        res = self.client.patch(reverse('me-account'), {'password': 'baru12345', 'current_password': 'lama12345'},
                                content_type='application/json')
        self.assertEqual(res.status_code, 200)
        self.emp.refresh_from_db()
        self.assertTrue(self.emp.check_password('baru12345'))

    def test_wrong_current_password_rejected(self):
        res = self.client.patch(reverse('me-account'), {'password': 'baru12345', 'current_password': 'salah'},
                                content_type='application/json')
        self.assertEqual(res.status_code, 400)
        self.emp.refresh_from_db()
        self.assertTrue(self.emp.check_password('lama12345'))

    def test_session_survives_password_change_and_role_kept(self):
        """Real login session (not force_login): after changing the password
        the same session stays valid and /me/ still reports EMPLOYEE."""
        from django.test import Client

        client = Client()
        res = client.post(reverse('login'), {'email': 'emp.self@feraco.id', 'password': 'lama12345'},
                          content_type='application/json')
        self.assertEqual(res.status_code, 200)
        res = client.patch(reverse('me-account'), {'password': 'baru12345', 'current_password': 'lama12345'},
                           content_type='application/json')
        self.assertEqual(res.status_code, 200)
        me = client.get(reverse('me'))
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data['role'], 'EMPLOYEE')

    def test_username_unchanged_when_only_password_sent(self):
        self.emp.username = 'budi.santoso'
        self.emp.save()
        res = self.client.patch(reverse('me-account'), {'password': 'baru12345', 'current_password': 'lama12345'},
                                content_type='application/json')
        self.assertEqual(res.status_code, 200)
        self.emp.refresh_from_db()
        self.assertEqual(self.emp.username, 'budi.santoso')

    def test_duplicate_username_returns_field_error(self):
        User.objects.create_user(username='taken@feraco.id', email='taken@feraco.id', password='x')
        res = self.client.patch(reverse('me-account'), {'username': 'taken@feraco.id'},
                                content_type='application/json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('username', res.json())

    def test_employee_still_denied_admin_users_api(self):
        self.assertEqual(self.client.get(reverse('user-list')).status_code, 403)


class PasswordStrengthTests(TestCase):
    """AUTH_PASSWORD_VALIDATORS apply on every password change path."""

    def setUp(self):
        admin_role, _ = Role.objects.get_or_create(key='ADMIN', defaults={'name': 'Admin'})
        emp_role, _ = Role.objects.get_or_create(key='EMPLOYEE', defaults={'name': 'Employee'})
        self.admin = User.objects.create_user(username='adm.pw@feraco.id', email='adm.pw@feraco.id', password='Lama#2026x')
        self.admin.role = admin_role
        self.admin.save()
        self.emp = User.objects.create_user(username='emp.pw@feraco.id', email='emp.pw@feraco.id', password='Lama#2026x')
        self.emp.role = emp_role
        self.emp.save()
        self.emp_role = emp_role

    def test_self_service_rejects_weak_passwords(self):
        self.client.force_login(self.emp)
        for weak, msg in (('abc12', 'minimal 8'), ('password', 'terlalu umum'), ('12345678', 'terlalu umum')):
            with self.subTest(weak=weak):
                res = self.client.patch(reverse('me-account'), {'password': weak, 'current_password': 'Lama#2026x'},
                                        content_type='application/json')
                self.assertEqual(res.status_code, 400)
                self.assertTrue(any(msg in m for m in res.data['password']), res.data)
        self.emp.refresh_from_db()
        self.assertTrue(self.emp.check_password('Lama#2026x'))

    def test_admin_reset_and_create_reject_weak_password(self):
        self.client.force_login(self.admin)
        res = self.client.patch(reverse('user-detail', args=[self.emp.pk]), {'password': 'password'},
                                content_type='application/json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('password', res.data)
        res = self.client.post(reverse('user-list'), {
            'username': 'new.pw@feraco.id', 'email': 'new.pw@feraco.id', 'password': '123',
            'role': self.emp_role.id,
        }, content_type='application/json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('password', res.data)

    def test_strong_password_and_blank_edit_still_work(self):
        self.client.force_login(self.admin)
        res = self.client.patch(reverse('user-detail', args=[self.emp.pk]), {'password': 'Baru#Feraco2026'},
                                content_type='application/json')
        self.assertEqual(res.status_code, 200, res.data)
        self.emp.refresh_from_db()
        self.assertTrue(self.emp.check_password('Baru#Feraco2026'))
        # Blank password on edit = unchanged.
        res = self.client.patch(reverse('user-detail', args=[self.emp.pk]), {'first_name': 'X', 'password': ''},
                                content_type='application/json')
        self.assertEqual(res.status_code, 200, res.data)
        self.emp.refresh_from_db()
        self.assertTrue(self.emp.check_password('Baru#Feraco2026'))


class SeedRolesAdminPasswordTests(TestCase):
    """seed_roles runs on every container start: it must not reset a
    password the admin changed."""

    def test_seed_keeps_changed_admin_password(self):
        from django.core.management import call_command

        call_command('seed_roles', stdout=StringIO())
        admin = User.objects.get(username='admin@feraco.id')
        self.assertTrue(admin.check_password('password'))  # initial password on create
        admin.set_password('Admin#Feraco2026')
        admin.save()
        call_command('seed_roles', stdout=StringIO())
        admin.refresh_from_db()
        self.assertTrue(admin.check_password('Admin#Feraco2026'))
        self.assertEqual(admin.role.key, 'ADMIN')


class LoginLockoutTests(TestCase):
    """Max 5 failed logins per 15 minutes per email and per IP."""

    def setUp(self):
        role, _ = Role.objects.get_or_create(key='EMPLOYEE', defaults={'name': 'Employee'})
        self.user = User.objects.create_user(username='lock@feraco.id', email='lock@feraco.id', password='Benar#2026x')
        self.user.role = role
        self.user.save()

    def _login(self, password, email='lock@feraco.id', ip='10.0.0.1'):
        return self.client.post(reverse('login'), {'email': email, 'password': password},
                                content_type='application/json', HTTP_X_REAL_IP=ip)

    def test_remaining_attempts_message_then_lock(self):
        for left in (4, 3, 2, 1):
            res = self._login('salah')
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.data['remaining_attempts'], left)
            self.assertIn(f'Sisa {left} percobaan', res.data['detail'])
        res = self._login('salah')  # 5th failure -> locked
        self.assertEqual(res.status_code, 429)
        self.assertIn('coba lagi dalam 15 menit', res.data['detail'])
        self.assertEqual(res['Retry-After'], str(res.data['retry_after']))
        # Even the correct password is refused while locked.
        res = self._login('Benar#2026x')
        self.assertEqual(res.status_code, 429)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_lock_expires_after_window(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import LoginAttempt

        for _ in range(5):
            self._login('salah')
        self.assertEqual(self._login('Benar#2026x').status_code, 429)
        LoginAttempt.objects.update(created_at=timezone.now() - timedelta(minutes=16))
        self.assertEqual(self._login('Benar#2026x').status_code, 200)

    def test_lock_per_ip_across_emails(self):
        for i in range(5):
            self._login('salah', email=f'x{i}@feraco.id', ip='10.0.0.9')
        # Same IP, another (valid) account: locked by IP.
        self.assertEqual(self._login('Benar#2026x', ip='10.0.0.9').status_code, 429)
        # Different IP: allowed.
        self.assertEqual(self._login('Benar#2026x', ip='10.0.0.2').status_code, 200)

    def test_lock_per_email_across_ips(self):
        for i in range(5):
            self._login('salah', ip=f'10.0.1.{i}')
        self.assertEqual(self._login('Benar#2026x', ip='10.0.2.1').status_code, 429)

    def test_success_clears_email_failures(self):
        for _ in range(4):
            self._login('salah')
        self.assertEqual(self._login('Benar#2026x').status_code, 200)
        self.client.logout()
        res = self._login('salah', ip='10.0.0.3')
        self.assertEqual(res.data['remaining_attempts'], 4)

    def test_spoofed_forwarded_for_does_not_bypass(self):
        for i in range(5):
            self.client.post(reverse('login'), {'email': 'lock@feraco.id', 'password': 'salah'},
                             content_type='application/json', HTTP_X_FORWARDED_FOR=f'1.2.3.{i}')
        res = self._login('Benar#2026x', ip='10.9.9.9')
        self.assertEqual(res.status_code, 429)  # email limit still applies


class EmployeeContractDocumentSelfServiceTests(TestCase):
    """Employee downloads the document of their OWN contracts only."""

    def setUp(self):
        from datetime import date

        from apps.personnel.models import Employee, EmployeeContract, EmployeeDocument

        role, _ = Role.objects.get_or_create(key='EMPLOYEE', defaults={'name': 'Employee'})
        self.user = User.objects.create_user(username='kontrak@feraco.id', email='kontrak@feraco.id', password='x12345678')
        self.user.role = role
        self.user.save()
        me = Employee.objects.create(employee_id='K001', full_name='Saya', user=self.user)
        other = Employee.objects.create(employee_id='K002', full_name='Orang Lain')
        self.mine = EmployeeContract.objects.create(employee=me, contract_type='PKWT', start_date=date(2026, 1, 1),
                                                    end_date=date(2026, 6, 30), status='EXPIRED')
        self.theirs = EmployeeContract.objects.create(employee=other, contract_type='PKWT', start_date=date(2026, 1, 1),
                                                      end_date=date(2026, 6, 30), status='EXPIRED')
        self.no_doc = EmployeeContract.objects.create(employee=me, contract_type='PKWT', start_date=date(2025, 1, 1),
                                                      end_date=date(2025, 6, 30), status='EXPIRED')
        EmployeeDocument.objects.create(employee=me, contract=self.mine, name='kontrak.pdf', storage_path='a/kontrak.pdf')
        EmployeeDocument.objects.create(employee=other, contract=self.theirs, name='lain.pdf', storage_path='b/lain.pdf')
        self.client.force_login(self.user)

    def _get(self, contract):
        from unittest import mock

        from django.http import HttpResponse

        with mock.patch('apps.personnel.storage.is_configured', return_value=True), \
                mock.patch('apps.personnel.storage.stream_file_response', return_value=HttpResponse(b'pdf')) as stream:
            res = self.client.get(reverse('me-employee-contract-document', args=[contract.pk]))
        return res, stream

    def test_own_contract_document_streams_as_attachment(self):
        res, stream = self._get(self.mine)
        self.assertEqual(res.status_code, 200)
        stream.assert_called_once_with('employee-documents', 'a/kontrak.pdf', 'kontrak.pdf', attachment=True)

    def test_other_employees_contract_is_hidden(self):
        res, stream = self._get(self.theirs)
        self.assertEqual(res.status_code, 404)
        stream.assert_not_called()

    def test_contract_without_document_404(self):
        res, _ = self._get(self.no_doc)
        self.assertEqual(res.status_code, 404)


@override_settings(HRIS_PUBLIC_URL='https://hris.example.test', PASSWORD_RESET_LIMIT=3, PASSWORD_RESET_IP_LIMIT=10)
class PasswordResetTests(TestCase):
    """Lupa password: same answer for every email, one-time link, link never stored."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        role, _ = Role.objects.get_or_create(key='EMPLOYEE', defaults={'name': 'Employee'})
        self.user = User.objects.create_user(username='lupa@feraco.id', email='lupa@feraco.id', password='Lama#2026x')
        self.user.role = role
        self.user.save()

    def _request(self, email, ip='10.0.0.9'):
        return self.client.post(reverse('password-reset'), {'email': email},
                                content_type='application/json', HTTP_X_REAL_IP=ip)

    def _link_parts(self):
        from urllib.parse import parse_qs, urlparse

        from django.core import mail

        body = mail.outbox[-1].body
        url = next(line for line in body.splitlines() if line.startswith('https://hris.example.test/reset-password?'))
        qs = parse_qs(urlparse(url).query)
        return qs['uid'][0], qs['token'][0]

    def _confirm(self, uid, token, password):
        return self.client.post(reverse('password-reset-confirm'), {'uid': uid, 'token': token, 'password': password},
                                content_type='application/json')

    def test_same_answer_for_known_and_unknown_email(self):
        from django.core import mail

        known = self._request('LUPA@feraco.id')
        unknown = self._request('tidak-ada@feraco.id')
        self.assertEqual(known.status_code, 200)
        self.assertEqual(unknown.status_code, 200)
        self.assertEqual(known.data, unknown.data)
        self.assertEqual([m.to for m in mail.outbox], [['lupa@feraco.id']])

    def test_link_is_not_stored_and_not_resendable(self):
        from apps.notifications.models import NotificationDeliveryLog
        from apps.notifications.services import can_resend

        self._request('lupa@feraco.id')
        uid, token = self._link_parts()
        log = NotificationDeliveryLog.objects.get(event='PASSWORD_RESET')
        self.assertEqual(log.status, 'SENT')
        self.assertEqual((log.body, log.html_body), ('', ''))
        self.assertNotIn(token, log.key + log.subject + log.detail)
        self.assertFalse(can_resend(log))

    def test_reset_changes_password_once_and_logs_out_other_sessions(self):
        from django.core import mail

        other = self.client_class()
        other.force_login(self.user)
        self._request('lupa@feraco.id')
        uid, token = self._link_parts()
        self.assertEqual(self.client.post(reverse('password-reset-validate'), {'uid': uid, 'token': token},
                                          content_type='application/json').status_code, 200)
        res = self._confirm(uid, token, 'Baru#2026xyz')
        self.assertEqual(res.status_code, 200, res.data)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('Baru#2026xyz'))
        # Security notice to the account email.
        self.assertIn('telah diubah', mail.outbox[-1].subject)
        # The link works once.
        self.assertEqual(self._confirm(uid, token, 'Lagi#2026xyz').status_code, 400)
        # Existing sessions are no longer valid.
        self.assertIn(other.get(reverse('me')).status_code, (401, 403))

    def test_invalid_link_and_weak_password(self):
        self.assertEqual(self._confirm('xx', 'yy', 'Baru#2026xyz').status_code, 400)
        self._request('lupa@feraco.id')
        uid, token = self._link_parts()
        res = self._confirm(uid, token, '123')
        self.assertEqual(res.status_code, 400)
        self.assertIn('password', res.data)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('Lama#2026x'))

    def test_inactive_account_gets_nothing(self):
        from django.core import mail

        self.user.is_active = False
        self.user.save()
        self.assertEqual(self._request('lupa@feraco.id').status_code, 200)
        self.assertEqual(mail.outbox, [])

    def test_limit_per_account(self):
        from django.core import mail

        for _ in range(5):
            self.assertEqual(self._request('lupa@feraco.id').status_code, 200)
        self.assertEqual(len(mail.outbox), 3)
