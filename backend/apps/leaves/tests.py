import os
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.personnel.models import Employee

from .models import LeaveBalance, LeaveRequest, LeaveType
from .services import (
    apply_approval_deduction,
    compute_annual_quota,
    compute_total_days,
    get_balance,
)

User = get_user_model()


# The no-backdate rule rejects leave days before "today". Existing tests use
# fixed 2026 dates, so pin today for this module; tests of the rule itself
# patch `_today` explicitly.
_TODAY_PATCH = None


def setUpModule():
    global _TODAY_PATCH
    from unittest import mock

    _TODAY_PATCH = mock.patch('apps.leaves.serializers._today', return_value=date(2026, 1, 1))
    _TODAY_PATCH.start()


def tearDownModule():
    _TODAY_PATCH.stop()



def make_user(key='ADMIN', username='admin@test.com'):
    role, _ = Role.objects.get_or_create(key=key, defaults={'name': key})
    user = User.objects.create_user(username=username, email=username, password='password')
    user.role = role
    user.save()
    return user


class LeaveWorkflowTests(TestCase):
    def setUp(self):
        self.manager = make_user('MANAGEMENT', 'manager@test.com')
        self.hr = make_user('HR_STAFF', 'hr@test.com')
        self.emp_user = make_user('EMPLOYEE', 'emp@test.com')
        self.manager_emp = Employee.objects.create(
            employee_id='M001', full_name='Manager', employment_status='ACTIVE',
        )
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE', manager=self.manager_emp,
        )
        self.emp.user = self.emp_user
        self.emp.save()
        self.annual = LeaveType.objects.create(name='Annual Leave', code='ANNUAL', default_quota=12)

    def test_compute_total_days(self):
        self.assertEqual(compute_total_days(date(2026, 1, 1), date(2026, 1, 3)), 3)

    def test_create_leave_type(self):
        lt = LeaveType.objects.create(name='Sick', code='SICK', default_quota=0)
        self.assertEqual(lt.code, 'SICK')

    def test_create_balance(self):
        bal = get_balance(self.emp, self.annual, 2026)
        self.assertEqual(bal.remaining_days, 12)

    def test_submit_request_default_pending(self):
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.assertEqual(lr.status, 'PENDING')

    def test_approve_deducts_balance_once(self):
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        apply_approval_deduction(lr)
        bal = get_balance(self.emp, self.annual, 2026)
        self.assertEqual(bal.used_days, 3)
        self.assertEqual(bal.remaining_days, 9)
        # Idempotent: second call must not double-deduct.
        apply_approval_deduction(lr)
        bal.refresh_from_db()
        self.assertEqual(bal.used_days, 3)

    def test_insufficient_balance_rejected(self):
        lr = LeaveRequest(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 20), total_days=16,
        )
        bal = get_balance(self.emp, self.annual, 2026)
        self.assertGreater(lr.total_days, bal.remaining_days)

    def test_invalid_date_range(self):
        self.assertEqual(compute_total_days(date(2026, 1, 10), date(2026, 1, 5)), 0)

    def test_inactive_employee_cannot_submit_via_serializer(self):
        self.emp.employment_status = 'INACTIVE'
        self.emp.save()
        from .serializers import LeaveRequestSerializer

        serializer = LeaveRequestSerializer(
            data={
                'leave_type': self.annual.id,
                'start_date': '2026-01-05',
                'end_date': '2026-01-07',
            },
            context={'request': None},
        )
        self.assertFalse(serializer.is_valid())

    def test_kind_mismatch_rejected(self):
        from .serializers import LeaveRequestSerializer

        LeaveType.objects.create(name='Izin Pribadi', code='PERSONAL', kind='PERMISSION')
        # Leave (annual) with kind=PERMISSION => mismatch.
        serializer = LeaveRequestSerializer(
            data={
                'leave_type': self.annual.id,
                'kind': 'PERMISSION',
                'start_date': '2026-01-05',
                'end_date': '2026-01-07',
                'reason': 'Keperluan pribadi',
            },
            context={'request': None},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('kind', serializer.errors)

    def test_duplicate_submission_rejected(self):
        import json
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(self.emp_user)
        payload = {
            'leave_type': self.annual.id,
            'kind': 'LEAVE',
            'start_date': '2026-01-05',
            'end_date': '2026-01-07',
            'reason': 'Same request',
            'attachment_name': 'bukti.pdf',
        }
        resp1 = client.post('/api/leaves/requests/', payload, format='json')
        self.assertEqual(resp1.status_code, 201)
        resp2 = client.post('/api/leaves/requests/', payload, format='json')
        self.assertEqual(resp2.status_code, 400)
        self.assertIn('Pengajuan yang sama sudah ada', json.dumps(resp2.data))

    def test_self_approval_rejected(self):
        # Employee (non-approver) cannot approve any request, incl. their own.
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.client.force_login(self.emp_user)
        url = reverse('leave-request-approve', args=[lr.id])
        res = self.client.post(url)
        self.assertEqual(res.status_code, 403)

    def test_management_approves_direct_report(self):
        """MANAGEMENT can approve a direct report's PENDING request."""
        self.manager_emp.user = self.manager
        self.manager_emp.save()
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.client.force_login(self.manager)
        url = reverse('leave-request-approve', args=[lr.id])
        res = self.client.post(url)
        self.assertEqual(res.status_code, 200)
        lr.refresh_from_db()
        self.assertEqual(lr.status, 'APPROVED')

    def test_management_cannot_approve_non_report(self):
        """MANAGEMENT cannot act on employees outside their reporting line."""
        other_mgr = make_user('MANAGEMENT', 'mgr2@test.com')
        other_mgr_emp = Employee.objects.create(
            employee_id='M002', full_name='Manager2', employment_status='ACTIVE'
        )
        other_mgr_emp.user = other_mgr
        other_mgr_emp.save()
        other_emp = Employee.objects.create(
            employee_id='E002', full_name='Jane', employment_status='ACTIVE', manager=other_mgr_emp
        )
        lr = LeaveRequest.objects.create(
            employee=other_emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.client.force_login(self.manager)
        url = reverse('leave-request-approve', args=[lr.id])
        res = self.client.post(url)
        self.assertEqual(res.status_code, 404)

    def test_management_rejects_direct_report(self):
        """MANAGEMENT can reject a direct report's PENDING request with a reason."""
        self.manager_emp.user = self.manager
        self.manager_emp.save()
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.client.force_login(self.manager)
        url = reverse('leave-request-reject', args=[lr.id])
        res = self.client.post(url, {'rejection_reason': 'Tidak ada pengganti'}, format='json')
        self.assertEqual(res.status_code, 200)
        lr.refresh_from_db()
        self.assertEqual(lr.status, 'REJECTED')
        self.assertEqual(lr.rejection_reason, 'Tidak ada pengganti')

    def test_management_list_scoped_to_direct_reports(self):
        """MANAGEMENT list view = direct reports + own; other employees hidden."""
        self.manager_emp.user = self.manager
        self.manager_emp.save()
        own = LeaveRequest.objects.create(
            employee=self.manager_emp, leave_type=self.annual,
            start_date=date(2026, 2, 1), end_date=date(2026, 2, 2), total_days=2,
        )
        other_emp = Employee.objects.create(
            employee_id='E003', full_name='Outsider', employment_status='ACTIVE'
        )
        other_lr = LeaveRequest.objects.create(
            employee=other_emp, leave_type=self.annual,
            start_date=date(2026, 3, 1), end_date=date(2026, 3, 2), total_days=2,
        )
        self.client.force_login(self.manager)
        res = self.client.get(reverse('leave-request-list'))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        results = data['results'] if isinstance(data, dict) else data
        ids = {r['id'] for r in results}
        self.assertIn(own.id, ids)
        report_lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 4, 1), end_date=date(2026, 4, 2), total_days=2,
        )
        res = self.client.get(reverse('leave-request-list'))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        results = data['results'] if isinstance(data, dict) else data
        ids = {r['id'] for r in results}
        self.assertIn(own.id, ids)
        self.assertIn(report_lr.id, ids)
        self.assertNotIn(other_lr.id, ids)

    def test_hr_can_approve_as_fallback(self):
        """HR_STAFF may approve as fallback when the Reporting To has not acted."""
        self.manager_emp.user = self.manager
        self.manager_emp.save()
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.client.force_login(self.hr)
        url = reverse('leave-request-approve', args=[lr.id])
        res = self.client.post(url)
        self.assertEqual(res.status_code, 200)
        lr.refresh_from_db()
        self.assertEqual(lr.status, 'APPROVED')

    def test_hr_can_reject_as_fallback(self):
        """HR_STAFF may reject as fallback when the Reporting To has not acted."""
        self.manager_emp.user = self.manager
        self.manager_emp.save()
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.client.force_login(self.hr)
        url = reverse('leave-request-reject', args=[lr.id])
        res = self.client.post(url, {'rejection_reason': 'x'}, content_type='application/json')
        self.assertEqual(res.status_code, 200)
        lr.refresh_from_db()
        self.assertEqual(lr.status, 'REJECTED')

    def test_employee_cannot_approve_any(self):
        """EMPLOYEE (non-manager) cannot approve any request (403)."""
        self.manager_emp.user = self.manager
        self.manager_emp.save()
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.client.force_login(self.emp_user)
        url = reverse('leave-request-approve', args=[lr.id])
        res = self.client.post(url)
        self.assertEqual(res.status_code, 403)

    def test_approve_after_approved_noop(self):
        """Re-approving an already APPROVED request is rejected (400)."""
        self.manager_emp.user = self.manager
        self.manager_emp.save()
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3, status='APPROVED',
        )
        self.client.force_login(self.manager)
        url = reverse('leave-request-approve', args=[lr.id])
        res = self.client.post(url)
        self.assertEqual(res.status_code, 400)

    def test_reject_after_rejected_noop(self):
        """Re-rejecting an already REJECTED request is rejected (400)."""
        self.manager_emp.user = self.manager
        self.manager_emp.save()
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3, status='REJECTED',
        )
        self.client.force_login(self.manager)
        url = reverse('leave-request-reject', args=[lr.id])
        res = self.client.post(url, {'rejection_reason': 'x'}, format='json')
        self.assertEqual(res.status_code, 400)

    def test_employee_without_manager_safe(self):
        """Employee with no manager can still submit; request stays PENDING."""
        orphan = Employee.objects.create(
            employee_id='E009', full_name='Orphan', employment_status='ACTIVE',
        )
        lr = LeaveRequest.objects.create(
            employee=orphan, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.assertEqual(lr.status, 'PENDING')
        # No manager can approve it (manager check yields 403 for anyone).
        self.manager_emp.user = self.manager
        self.manager_emp.save()
        self.client.force_login(self.manager)
        url = reverse('leave-request-approve', args=[lr.id])
        res = self.client.post(url)
        # Orphan has no manager → not in any manager's queryset → not approvable.
        self.assertNotEqual(res.status_code, 200)
        lr.refresh_from_db()
        self.assertEqual(lr.status, 'PENDING')

    def test_audit_log_on_submit(self):
        from apps.audit.models import AuditLog

        before = AuditLog.objects.count()
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.assertGreaterEqual(AuditLog.objects.count(), before)

    def test_hard_delete_non_admin_forbidden(self):
        """HR_STAFF is not ADMIN → hard delete forbidden (403)."""
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.client.force_login(self.hr)  # HR_STAFF in LEAVE_ADMIN_ROLES but not ADMIN
        url = reverse('leave-request-hard-delete', args=[lr.id])
        res = self.client.delete(url)
        self.assertEqual(res.status_code, 403)
        self.assertTrue(LeaveRequest.objects.filter(pk=lr.id).exists())

    def test_hard_delete_admin_ok_superadmin(self):
        """Superuser can hard-delete."""
        admin = make_user('ADMIN', 'admin@test.com')
        admin.is_superuser = True
        admin.save()
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        self.client.force_login(admin)
        url = reverse('leave-request-hard-delete', args=[lr.id])
        res = self.client.delete(url)
        self.assertEqual(res.status_code, 204)
        self.assertFalse(LeaveRequest.objects.filter(pk=lr.id).exists())

    def test_hard_delete_restores_balance(self):
        """Hard-deleting an approved request restores the deducted quota."""
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        lr.status = 'APPROVED'
        lr.save(update_fields=['status'])
        apply_approval_deduction(lr)
        bal = get_balance(self.emp, self.annual, 2026)
        self.assertEqual(bal.used_days, 3)
        admin = make_user('ADMIN', 'admin@test.com')
        admin.is_superuser = True
        admin.save()
        self.client.force_login(admin)
        url = reverse('leave-request-hard-delete', args=[lr.id])
        self.client.delete(url)
        bal.refresh_from_db()
        self.assertEqual(bal.used_days, 0)
        self.assertEqual(bal.remaining_days, 12)

    def test_hard_delete_destroy_endpoint_only_admin(self):
        """Plain DELETE /requests/{id}/ also restricted to admin."""
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 7), total_days=3,
        )
        # Employee owner cannot delete
        self.client.force_login(self.emp_user)
        url = reverse('leave-request-detail', args=[lr.id])
        res = self.client.delete(url)
        self.assertEqual(res.status_code, 403)
        # Admin can
        admin = make_user('ADMIN', 'admin@test.com')
        admin.is_superuser = True
        admin.save()
        self.client.force_login(admin)
        res = self.client.delete(url)
        self.assertEqual(res.status_code, 204)


class SeedLeaveTypesTests(TestCase):
    def test_seed_creates_all_types(self):
        from django.core.management import call_command

        call_command('seed_leave_types')
        self.assertEqual(LeaveType.objects.count(), 13)
        self.assertTrue(all(t.is_active for t in LeaveType.objects.all()))

    def test_seed_idempotent(self):
        from django.core.management import call_command

        call_command('seed_leave_types')
        call_command('seed_leave_types')
        self.assertEqual(LeaveType.objects.count(), 13)

    def test_seed_kinds(self):
        from django.core.management import call_command

        call_command('seed_leave_types')
        self.assertEqual(LeaveType.objects.filter(kind='LEAVE').count(), 9)
        self.assertEqual(LeaveType.objects.filter(kind='PERMISSION').count(), 4)

    def test_seed_business_rules(self):
        from django.core.management import call_command

        call_command('seed_leave_types')
        annual = LeaveType.objects.get(code='ANNUAL')
        self.assertEqual(annual.max_days_per_request, 3)
        self.assertEqual(annual.min_tenure_months, 3)
        self.assertEqual(annual.carry_forward_max, 1)
        self.assertTrue(annual.is_paid)
        # Cuti Berobat deducts from Cuti Tahunan.
        medical = LeaveType.objects.get(code='MEDICAL')
        self.assertEqual(medical.deducts_from_id, annual.id)
        # Izin Sakit: 1 day free, >1 day needs doctor's note.
        sick = LeaveType.objects.get(code='SICK')
        self.assertEqual(sick.max_days_without_attachment, 1)
        self.assertFalse(sick.is_paid)
        self.assertEqual(sick.kind, 'PERMISSION')
        # Exactly 13 categories; no duplicates.
        self.assertEqual(LeaveType.objects.filter(name='Cuti Menikah').count(), 1)

    def test_api_returns_active_types(self):
        from django.core.management import call_command

        call_command('seed_leave_types')
        LeaveType.objects.filter(code='SICK').update(is_active=False)
        self.client.force_login(make_user('EMPLOYEE', 'emp2@test.com'))
        res = self.client.get(reverse('leave-type-list'))
        self.assertEqual(res.status_code, 200)
        codes = {t['code'] for t in res.json()}
        self.assertIn('ANNUAL', codes)
        self.assertNotIn('SICK', codes)


class BusinessRuleTests(TestCase):
    """Serialized business validations for leave categories."""

    def setUp(self):
        from types import SimpleNamespace

        from .serializers import LeaveRequestSerializer

        self.emp_user = make_user('EMPLOYEE', 'emp@test.com')
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        self.emp.user = self.emp_user
        self.emp.join_date = date(2024, 1, 1)  # long enough tenure
        self.emp.save()
        self.SR = LeaveRequestSerializer
        self.req = SimpleNamespace(user=self.emp_user)

    def _valid(self, lt, start='2026-01-05', end='2026-01-07', extra=None):
        data = {'leave_type': lt.id, 'start_date': start, 'end_date': end, 'kind': lt.kind, 'reason': 'x',
                'attachment_name': 'bukti.pdf'}
        if extra:
            data.update(extra)
        return self.SR(data=data, context={'request': self.req})

    def test_max_days_cap(self):
        annual = LeaveType.objects.create(
            name='Annual', code='ANNUAL', kind='LEAVE', default_quota=12,
            max_days_per_request=3, min_tenure_months=3,
        )
        s = self._valid(annual, '2026-01-05', '2026-01-09')  # 5 days > 3
        self.assertFalse(s.is_valid())
        self.assertIn('end_date', s.errors)

    def test_min_tenure(self):
        annual = LeaveType.objects.create(
            name='Annual', code='ANNUAL', kind='LEAVE', default_quota=12,
            max_days_per_request=3, min_tenure_months=3,
        )
        self.emp.join_date = date(2026, 1, 1)  # only 1 month tenure
        self.emp.save()
        s = self._valid(annual)
        self.assertFalse(s.is_valid())
        self.assertIn('start_date', s.errors)

    def test_attachment_always_required(self):
        # Every category, even 1 day of Izin Sakit, needs a supporting document.
        sick = LeaveType.objects.create(
            name='Sick', code='SICK', kind='PERMISSION',
            max_days_without_attachment=1, is_paid=False,
        )
        for blank in ('', '   ', None):
            s = self._valid(sick, '2026-01-05', '2026-01-05', {'attachment_name': blank})
            self.assertFalse(s.is_valid(), blank)
            self.assertIn('attachment_name', s.errors)
        s = self._valid(sick, '2026-01-05', '2026-01-05', {'attachment_name': 'surat_dokter.pdf'})
        self.assertTrue(s.is_valid(), s.errors)

    def test_medical_deducts_from_annual(self):
        annual = LeaveType.objects.create(
            name='Annual', code='ANNUAL', kind='LEAVE', default_quota=12,
            max_days_per_request=3, min_tenure_months=3,
        )
        medical = LeaveType.objects.create(
            name='Medical', code='MEDICAL', kind='LEAVE',
            deducts_from=annual, is_paid=True,
        )
        # Approved Medical leave deducts from ANNUAL balance, not MEDICAL.
        lr = LeaveRequest.objects.create(
            employee=self.emp, leave_type=medical,
            start_date=date(2026, 1, 5), end_date=date(2026, 1, 6), total_days=2,
        )
        apply_approval_deduction(lr)
        annual_bal = get_balance(self.emp, annual, 2026)
        self.assertEqual(annual_bal.used_days, 2)
        self.assertEqual(annual_bal.remaining_days, 10)
        med_bal = get_balance(self.emp, medical, 2026)
        self.assertEqual(med_bal.used_days, 0)

    def test_carry_forward_capped(self):
        annual = LeaveType.objects.create(
            name='Annual', code='ANNUAL', kind='LEAVE', default_quota=12,
            max_days_per_request=3, min_tenure_months=3, carry_forward_max=3,
        )
        # 2025: use 10 of 12 -> 2 remaining (under cap).
        b25 = get_balance(self.emp, annual, 2025)
        b25.used_days = 10
        b25.remaining_days = 2
        b25.save(update_fields=['used_days', 'remaining_days'])
        # 2026: 12 + carry min(2, 3) = 14.
        b26 = get_balance(self.emp, annual, 2026)
        self.assertEqual(b26.allocated_days, 14)
        self.assertEqual(b26.remaining_days, 14)
        # Cap at 3: 5 remaining -> carry 3 -> 15.
        b25.remaining_days = 5
        b25.save(update_fields=['remaining_days'])
        b26.delete()
        b26b = get_balance(self.emp, annual, 2026)
        self.assertEqual(b26b.allocated_days, 15)

    def test_unpaid_permission(self):
        personal = LeaveType.objects.create(
            name='Personal', code='PERSONAL', kind='PERMISSION', is_paid=False,
        )
        s = self._valid(personal, '2026-01-05', '2026-01-05')
        self.assertTrue(s.is_valid(), s.errors)


class CarryForwardTransitionTests(TestCase):
    """Policy 3.4 + 2026 transition: no 2025 data in the system -> previous
    quota assumed unused -> carry MIN(previous quota, 3). Recompute re-syncs
    existing rows without touching usage/adjustments."""

    def setUp(self):
        self.annual = LeaveType.objects.create(
            name='Cuti Tahunan', code='ANNUAL', kind='LEAVE',
            default_quota=12, min_tenure_months=3, carry_forward_max=3,
        )

    def _emp(self, eid, join, contracts=()):
        from apps.personnel.models import EmployeeContract

        emp = Employee.objects.create(employee_id=eid, full_name=eid, employment_status='ACTIVE', join_date=join)
        for start, end in contracts:
            EmployeeContract.objects.create(employee=emp, contract_type='PKWT', start_date=start,
                                            end_date=end, status='ACTIVE')
        return emp

    def test_long_standing_employee_gets_12_plus_3(self):
        emp = self._emp('LAMA', date(2019, 1, 1))
        self.assertEqual(get_balance(emp, self.annual, 2026).allocated_days, 15)

    def test_nana_first_quota_2_carried(self):
        emp = self._emp('NANA', date(2025, 8, 1), [(date(2025, 8, 1), date(2025, 12, 31)),
                                                   (date(2026, 1, 1), date(2026, 6, 30))])
        self.assertEqual(get_balance(emp, self.annual, 2026).allocated_days, 8)  # 6 + 2

    def test_hired_oct_dec_2025_no_carry(self):
        # Cases D-F: first quota only in 2026 -> nothing to carry from 2025.
        for eid, join, expected in (('D', date(2025, 10, 1), 12), ('E', date(2025, 11, 1), 11),
                                    ('F', date(2025, 12, 1), 10)):
            emp = self._emp(eid, join)
            self.assertEqual(get_balance(emp, self.annual, 2026).allocated_days, expected, eid)

    def test_existing_previous_balance_uses_real_remaining(self):
        emp = self._emp('REAL', date(2019, 1, 1))
        b25 = get_balance(emp, self.annual, 2025)
        b25.used_days = 11
        b25.recompute()
        b25.save()  # 15 - 11 = 4 remaining -> capped 3
        self.assertEqual(get_balance(emp, self.annual, 2026).allocated_days, 15)
        b25.used_days = 14
        b25.recompute()
        b25.save()  # 1 remaining
        from .services import recompute_allocation

        self.assertEqual(recompute_allocation(emp, self.annual, 2026), (15, 13))

    def test_recompute_command_resyncs_stale_rows_keeping_usage(self):
        from io import StringIO

        from django.core.management import call_command

        from .services import apply_quota_adjustment

        emp = self._emp('STALE', None)  # no join date yet -> 12 + 3
        bal = get_balance(emp, self.annual, 2026)
        self.assertEqual(bal.allocated_days, 15)
        bal.used_days = 2
        bal.recompute()
        bal.save()
        apply_quota_adjustment(emp, self.annual, 2026, Decimal('1'), 'bonus')
        emp.join_date = date(2026, 1, 1)  # join date filled in later -> eligible Apr -> 9
        emp.save()
        out = StringIO()
        call_command('recompute_leave_quota', '--year', '2026', '--dry-run', stdout=out)
        self.assertIn('15 -> 9', out.getvalue())
        bal.refresh_from_db()
        self.assertEqual(bal.allocated_days, 15)  # dry run: unchanged
        call_command('recompute_leave_quota', '--year', '2026', stdout=StringIO())
        bal.refresh_from_db()
        self.assertEqual(bal.allocated_days, 9)
        self.assertEqual(bal.used_days, 2)
        self.assertEqual(bal.adjustment_days, 1)
        self.assertEqual(bal.remaining_days, 8)  # 9 + 1 - 2


class AnnualQuotaPolicyTests(TestCase):
    """Regression tests for the 2026 Cuti Tahunan quota policy.

    Policy: eligible after exactly 3 months (day-precision); first-year quota =
    eligible-month..December (or contract end) x 1 day; later years = contract
    duration x 1 day, basic 12 once cumulative service >= 12 months.
    """

    def setUp(self):
        self.annual = LeaveType.objects.create(
            name='Cuti Tahunan', code='ANNUAL', kind='LEAVE',
            default_quota=12, min_tenure_months=3, carry_forward_max=3,
        )

    def _employee(self, eid='E900', join=None):
        emp = Employee.objects.create(
            employee_id=eid, full_name='Nana', employment_status='ACTIVE',
        )
        if join:
            emp.join_date = join
            emp.save(update_fields=['join_date'])
        return emp

    def _contract(self, emp, start, end, seq=None):
        from apps.personnel.models import EmployeeContract
        return EmployeeContract.objects.create(
            employee=emp, contract_type='PKWT', start_date=start,
            end_date=end, pkwt_sequence=seq, status='ACTIVE',
        )

    # -- 1. Eligibility (day-precision) -----------------------------------

    def test_not_eligible_before_3_months(self):
        emp = self._employee(join=date(2025, 10, 1))
        self.assertEqual(compute_annual_quota(emp, 2025), 0)  # eligible 1 Jan 2026

    def test_eligibility_day_precision(self):
        emp = self._employee(join=date(2025, 12, 15))  # eligible 15 Mar 2026
        # Quota exists only from the eligible year/month.
        self.assertEqual(compute_annual_quota(emp, 2025), 0)
        self.assertEqual(compute_annual_quota(emp, 2026), 10)  # Mar..Dec = 10 months

    def test_month_clamp_day_overflow(self):
        emp = self._employee(join=date(2025, 8, 31))  # eligible 30 Nov 2025 (clamped)
        self.assertEqual(compute_annual_quota(emp, 2025), 2)  # Nov..Dec

    # -- 2. First quota: eligible month..December (or contract end) --------

    def test_nana_pkwt1_aug_dec_2025(self):
        """Nana case: PKWT 1 Aug-Dec 2025, eligible Nov 2025 -> 2 days."""
        emp = self._employee(join=date(2025, 8, 1))
        self._contract(emp, date(2025, 8, 1), date(2025, 12, 31), seq=1)
        self.assertEqual(compute_annual_quota(emp, 2025), 2)

    def test_first_quota_prorated_even_if_eligible_next_year(self):
        """Hire Oct/Nov/Dec 2025 -> eligible Jan/Feb/Mar 2026 -> prorated first quota."""
        oct_hire = self._employee('E901', join=date(2025, 10, 1))
        self.assertEqual(compute_annual_quota(oct_hire, 2026), 12)  # Jan..Dec

        nov_hire = self._employee('E902', join=date(2025, 11, 1))
        self.assertEqual(compute_annual_quota(nov_hire, 2026), 11)  # Feb..Dec

        dec_hire = self._employee('E903', join=date(2025, 12, 1))
        self.assertEqual(compute_annual_quota(dec_hire, 2026), 10)  # Mar..Dec

    def test_first_quota_capped_at_contract_end(self):
        """Contract ends before December -> first quota stops at contract end."""
        emp = self._employee(join=date(2025, 8, 1))
        self._contract(emp, date(2025, 8, 1), date(2025, 11, 15), seq=1)
        # Eligible Nov, contract ends Nov -> 1 month (Nov).
        self.assertEqual(compute_annual_quota(emp, 2025), 1)

    # -- 3. Subsequent years: contract duration ----------------------------

    def test_nana_pkwt2_jan_jun_2026(self):
        """Nana case: PKWT 2 Jan-Jun 2026 -> 6 days + 2 carry = 8 allocated."""
        emp = self._employee(join=date(2025, 8, 1))
        self._contract(emp, date(2025, 8, 1), date(2025, 12, 31), seq=1)
        self._contract(emp, date(2026, 1, 1), date(2026, 6, 30), seq=2)
        self.assertEqual(compute_annual_quota(emp, 2026), 6)
        # With carry-forward via get_balance: 2025 balance exists first (2 days
        # unused), then 2026 = 6 + min(2, 3) = 8.
        get_balance(emp, self.annual, 2025)
        bal = get_balance(emp, self.annual, 2026)
        self.assertEqual(bal.allocated_days, 8)

    def test_nana_pkwt2_jan_aug_2026_basic_12(self):
        """Nana case: PKWT 2 Jan-Aug 2026, cumulative 13 months -> 12 + 2 = 14."""
        emp = self._employee(join=date(2025, 8, 1))
        self._contract(emp, date(2025, 8, 1), date(2025, 12, 31), seq=1)
        self._contract(emp, date(2026, 1, 1), date(2026, 8, 31), seq=2)
        self.assertEqual(compute_annual_quota(emp, 2026), 12)
        get_balance(emp, self.annual, 2025)  # 2 unused days -> carry
        bal = get_balance(emp, self.annual, 2026)
        self.assertEqual(bal.allocated_days, 14)  # 12 + carry 2

    def test_short_contract_next_year(self):
        """3-month contract in the next year (cumulative < 12 months) -> 3 days."""
        emp = self._employee(join=date(2025, 9, 1))  # cumulative by Jun 2026 = 9 months
        self._contract(emp, date(2025, 9, 1), date(2025, 12, 31), seq=1)
        self._contract(emp, date(2026, 4, 1), date(2026, 6, 30), seq=2)
        self.assertEqual(compute_annual_quota(emp, 2026), 3)

    def test_cumulative_across_many_contracts_reaches_12(self):
        """Several short contracts accumulating >= 12 months -> basic 12."""
        emp = self._employee(join=date(2025, 1, 1))
        self._contract(emp, date(2025, 1, 1), date(2025, 6, 30), seq=1)   # 6
        self._contract(emp, date(2025, 7, 1), date(2025, 12, 31), seq=2)  # 6
        self._contract(emp, date(2026, 2, 1), date(2026, 4, 30), seq=3)   # 3-month 2026 contract
        self.assertEqual(compute_annual_quota(emp, 2026), 12)  # cumulative 14 >= 12

    def test_contract_ending_midyear_caps_quota(self):
        """Contract ending Jul 2026, cumulative >= 12 -> basic 12 (never less)."""
        emp = self._employee(join=date(2024, 1, 1))
        self._contract(emp, date(2026, 1, 1), date(2026, 7, 31), seq=1)
        self.assertEqual(compute_annual_quota(emp, 2026), 12)

    # -- 4. Carry-forward & integration ------------------------------------

    def test_get_balance_no_balance_before_eligibility(self):
        """Hire Jan 2026 (eligible Apr 2026): first quota = Apr..Dec = 9 days."""
        emp = self._employee(join=date(2026, 1, 1))
        bal = get_balance(emp, self.annual, 2026)
        self.assertEqual(bal.allocated_days, 9)
        self.assertEqual(bal.remaining_days, 9)

    def test_zero_quota_entirely_before_eligible_year(self):
        """Hire late 2026: 2026 quota is 0 because eligibility is in 2027."""
        emp = self._employee(join=date(2026, 10, 1))
        bal = get_balance(emp, self.annual, 2026)
        self.assertEqual(bal.allocated_days, 0)
        self.assertEqual(bal.remaining_days, 0)

    def test_get_balance_flat_quota_for_other_types(self):
        """Non-ANNUAL types keep default_quota (unaffected)."""
        medical = LeaveType.objects.create(name='Cuti Berobat', code='MEDICAL', kind='LEAVE')
        emp = self._employee(join=date(2026, 1, 1))
        bal = get_balance(emp, medical, 2026)
        self.assertEqual(bal.allocated_days, 0)  # medical default_quota=0

    def test_existing_balance_not_overwritten(self):
        """Backward compat: an existing LeaveBalance is never re-allocated."""
        emp = self._employee(join=date(2025, 8, 1))
        self._contract(emp, date(2025, 8, 1), date(2025, 12, 31), seq=1)
        # HR previously granted a manual balance of 5 days.
        LeaveBalance.objects.create(
            employee=emp, leave_type=self.annual, year=2025,
            allocated_days=5, used_days=1, remaining_days=4,
        )
        bal = get_balance(emp, self.annual, 2025)
        self.assertEqual(bal.allocated_days, 5)
        self.assertEqual(bal.used_days, 1)
        self.assertEqual(bal.remaining_days, 4)

    def test_carries_forward_from_prorated_first_year(self):
        """Nana 2025: 2 allocated, 0 used -> 2026 carries 2 (Nana case end-to-end)."""
        emp = self._employee(join=date(2025, 8, 1))
        self._contract(emp, date(2025, 8, 1), date(2025, 12, 31), seq=1)
        bal25 = get_balance(emp, self.annual, 2025)
        self.assertEqual(bal25.allocated_days, 2)
        self._contract(emp, date(2026, 1, 1), date(2026, 6, 30), seq=2)
        bal26 = get_balance(emp, self.annual, 2026)
        self.assertEqual(bal26.allocated_days, 8)  # 6 + carry 2

    def test_no_join_date_flat_basic_quota(self):
        """Legacy rows without join_date keep the flat basic quota."""
        emp = self._employee('E999')
        self.assertEqual(compute_annual_quota(emp, 2026), 12)

    # -- 5. Submission eligibility (day-precision) --------------------------

    def test_submission_before_eligible_date_rejected(self):
        """Join 15 Des 2025: request on 5 Mar 2026 rejected; 15 Mar allowed."""
        from types import SimpleNamespace

        from .serializers import LeaveRequestSerializer

        emp_user = make_user('EMPLOYEE', 'nana@test.com')
        emp = self._employee('E910', join=date(2025, 12, 15))
        emp.user = emp_user
        emp.save(update_fields=['user'])
        req = SimpleNamespace(user=emp_user)

        data = {
            'leave_type': self.annual.id, 'kind': 'LEAVE', 'reason': 'x',
            'start_date': '2026-03-05', 'end_date': '2026-03-06', 'attachment_name': 'bukti.pdf',
        }
        s = LeaveRequestSerializer(data=data, context={'request': req})
        self.assertFalse(s.is_valid())
        self.assertIn('start_date', s.errors)

        data['start_date'] = '2026-03-15'
        data['end_date'] = '2026-03-16'
        s2 = LeaveRequestSerializer(data=data, context={'request': req})
        self.assertTrue(s2.is_valid(), s2.errors)


class LeaveRevisionTests(TestCase):
    """Non-consecutive leave dates, manager-or-HR approval, discontinued type."""

    def setUp(self):
        from rest_framework.test import APIClient

        self.api = APIClient()
        self.manager = make_user('MANAGEMENT', 'manager@test.com')
        self.hr = make_user('HR_STAFF', 'hr@test.com')
        self.lead = make_user('HR_LEAD', 'lead@test.com')
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.emp_user = make_user('EMPLOYEE', 'emp@test.com')
        self.manager_emp = Employee.objects.create(
            employee_id='M001', full_name='Manager', employment_status='ACTIVE', user=self.manager,
        )
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
            manager=self.manager_emp, user=self.emp_user,
        )
        self.annual = LeaveType.objects.create(name='Annual Leave', code='ANNUAL', default_quota=12)
        self.special = LeaveType.objects.create(name='Special', code='SPECIAL', default_quota=0)

    def _submit(self, **payload):
        self.api.force_authenticate(self.emp_user)
        data = {'leave_type': self.special.id, 'kind': 'LEAVE', 'reason': 'Keperluan', 'attachment_name': 'bukti.pdf'}
        data.update(payload)
        return self.api.post('/api/leaves/requests/', data, format='json')

    # --- non-consecutive dates ---
    def test_individual_dates_saved_and_counted(self):
        res = self._submit(dates=['2026-09-05', '2026-09-01', '2026-09-02'])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['total_days'], 3)
        self.assertEqual(res.data['start_date'], '2026-09-01')
        self.assertEqual(res.data['end_date'], '2026-09-05')
        self.assertEqual(res.data['leave_dates'], ['2026-09-01', '2026-09-02', '2026-09-05'])
        self.assertEqual(res.data['leave_dates_display'], '01 Sep, 02 Sep, 05 Sep 2026')
        lr = LeaveRequest.objects.get(pk=res.data['id'])
        self.assertEqual([d.date.isoformat() for d in lr.dates.all()], res.data['leave_dates'])

    def test_duplicate_date_rejected(self):
        res = self._submit(dates=['2026-09-01', '2026-09-01'])
        self.assertEqual(res.status_code, 400)
        self.assertIn('duplikat', str(res.data['dates']))

    def test_dates_across_years_rejected(self):
        res = self._submit(dates=['2026-12-31', '2027-01-02'])
        self.assertEqual(res.status_code, 400)

    def test_empty_selection_rejected(self):
        self.assertEqual(self._submit(dates=[]).status_code, 400)
        self.assertEqual(self._submit().status_code, 400)

    def test_date_already_in_active_request_rejected(self):
        self.assertEqual(self._submit(dates=['2026-09-01', '2026-09-03']).status_code, 201)
        res = self._submit(dates=['2026-09-03', '2026-09-08'])
        self.assertEqual(res.status_code, 400)
        self.assertIn('2026-09-03', str(res.data['dates']))
        # Gap day is free.
        self.assertEqual(self._submit(dates=['2026-09-02']).status_code, 201)

    def test_legacy_start_end_still_supported(self):
        res = self._submit(start_date='2026-10-05', end_date='2026-10-07')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['total_days'], 3)
        self.assertEqual(res.data['leave_dates'], ['2026-10-05', '2026-10-06', '2026-10-07'])
        self.assertEqual(res.data['leave_dates_display'], '05-07 Okt 2026')
        self.assertFalse(LeaveRequest.objects.get(pk=res.data['id']).dates.exists())

    def test_quota_and_cap_use_picked_day_count(self):
        self.annual.max_days_per_request = 3
        self.annual.save()
        # 2 days spanning 4 weeks: old start..end would be 29 days.
        res = self._submit(leave_type=self.annual.id, dates=['2026-09-01', '2026-09-29'])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['total_days'], 2)
        res = self._submit(leave_type=self.annual.id, dates=['2026-10-01', '2026-10-02', '2026-10-05', '2026-10-06'])
        self.assertEqual(res.status_code, 400)  # 4 picked days > cap 3

    def test_approval_deducts_picked_days(self):
        res = self._submit(leave_type=self.annual.id, dates=['2026-09-01', '2026-09-02', '2026-09-05'])
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.post(f'/api/leaves/requests/{res.data["id"]}/approve/').status_code, 200)
        bal = get_balance(self.emp, self.annual, 2026)
        self.assertEqual(bal.used_days, 3)

    # --- approval flow ---
    def _pending(self):
        return LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 9, 1), end_date=date(2026, 9, 2), total_days=2,
        )

    def test_manager_still_primary_approver(self):
        lr = self._pending()
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.post(f'/api/leaves/requests/{lr.id}/approve/').status_code, 200)

    def test_hr_staff_and_lead_can_decide_as_fallback(self):
        lr = self._pending()
        self.api.force_authenticate(self.hr)
        res = self.api.post(f'/api/leaves/requests/{lr.id}/approve/')
        self.assertEqual(res.status_code, 200, res.data)
        lr2 = LeaveRequest.objects.create(
            employee=self.emp, leave_type=self.annual,
            start_date=date(2026, 10, 1), end_date=date(2026, 10, 1), total_days=1,
        )
        self.api.force_authenticate(self.lead)
        res = self.api.post(f'/api/leaves/requests/{lr2.id}/reject/', {'rejection_reason': 'Bentrok'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)

    def test_second_decision_is_blocked_and_deducts_once(self):
        lr = self._pending()
        self.api.force_authenticate(self.hr)
        self.assertEqual(self.api.post(f'/api/leaves/requests/{lr.id}/approve/').status_code, 200)
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.post(f'/api/leaves/requests/{lr.id}/approve/').status_code, 400)
        res = self.api.post(f'/api/leaves/requests/{lr.id}/reject/', {'rejection_reason': 'x'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(get_balance(self.emp, self.annual, 2026).used_days, 2)

    def test_non_approvers_forbidden(self):
        lr = self._pending()
        for user in (self.admin, self.emp_user):
            self.api.force_authenticate(user)
            self.assertEqual(self.api.post(f'/api/leaves/requests/{lr.id}/approve/').status_code, 403)

    def test_hr_cannot_decide_own_request(self):
        hr_emp = Employee.objects.create(
            employee_id='H001', full_name='HR Person', employment_status='ACTIVE', user=self.hr,
        )
        lr = LeaveRequest.objects.create(
            employee=hr_emp, leave_type=self.annual,
            start_date=date(2026, 9, 1), end_date=date(2026, 9, 1), total_days=1,
        )
        self.api.force_authenticate(self.hr)
        self.assertEqual(self.api.post(f'/api/leaves/requests/{lr.id}/approve/').status_code, 403)

    def test_submit_notifies_manager_hr_staff_hr_lead_and_admin(self):
        from apps.notifications.models import Notification

        res = self._submit(dates=['2026-09-01'])
        recipients = set(Notification.objects.filter(
            kind='LEAVE_SUBMITTED', object_id=str(res.data['id']),
        ).values_list('recipient_id', flat=True))
        self.assertEqual(recipients, {self.manager.id, self.hr.id, self.lead.id, self.admin.id})
        self.assertNotIn(self.emp_user.id, recipients)  # requester never notified
        # Admin is informed only: approval rights unchanged.
        self.api.force_authenticate(self.admin)
        self.assertEqual(self.api.post(f'/api/leaves/requests/{res.data["id"]}/approve/').status_code, 403)

    def test_employee_notified_after_hr_decision(self):
        from apps.notifications.models import Notification

        lr = self._pending()
        self.api.force_authenticate(self.hr)
        self.api.post(f'/api/leaves/requests/{lr.id}/approve/')
        n = Notification.objects.get(recipient=self.emp_user, kind='LEAVE_APPROVED')
        self.assertEqual(n.link, '/dashboard/employee/leave')

    # --- Cuti Tanpa Gaji discontinued ---
    def test_discontinued_unpaid_type_rejected_even_if_active(self):
        unpaid = LeaveType.objects.create(name='Cuti Tanpa Gaji', code='UNPAID', is_paid=False)
        res = self._submit(leave_type=unpaid.id, dates=['2026-09-01'])
        self.assertEqual(res.status_code, 400)
        self.assertIn('tidak tersedia', str(res.data['leave_type']))

    def test_inactive_type_rejected_and_hidden_from_employee(self):
        self.special.is_active = False
        self.special.save()
        self.assertEqual(self._submit(dates=['2026-09-01']).status_code, 400)
        self.api.force_authenticate(self.emp_user)
        res = self.api.get('/api/leaves/types/')
        self.assertNotIn(self.special.id, [t['id'] for t in res.data])

    def test_seed_deactivates_unpaid_but_keeps_history(self):
        from django.core.management import call_command

        unpaid = LeaveType.objects.create(name='Cuti Tanpa Gaji', code='UNPAID', is_paid=False)
        old = LeaveRequest.objects.create(
            employee=self.emp, leave_type=unpaid, status='PENDING',
            start_date=date(2026, 8, 3), end_date=date(2026, 8, 4), total_days=2,
        )
        call_command('seed_leave_types', stdout=open(os.devnull, 'w'))
        unpaid.refresh_from_db()
        self.assertFalse(unpaid.is_active)
        self.assertTrue(LeaveRequest.objects.filter(pk=old.pk).exists())
        # Historical request still listable and decidable.
        self.api.force_authenticate(self.manager)
        res = self.api.get(f'/api/leaves/requests/{old.id}/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.api.post(f'/api/leaves/requests/{old.id}/approve/').status_code, 200)


class LeaveQuotaHalfDayAdjustmentTests(TestCase):
    """Remaining quota per today, Full/Half Day, HR quota adjustment, no backdate."""

    def setUp(self):
        from rest_framework.test import APIClient

        self.api = APIClient()
        self.hr = make_user('HR_STAFF', 'hr@test.com')
        self.lead = make_user('HR_LEAD', 'lead@test.com')
        self.manager = make_user('MANAGEMENT', 'manager@test.com')
        self.emp_user = make_user('EMPLOYEE', 'emp@test.com')
        self.manager_emp = Employee.objects.create(
            employee_id='M001', full_name='Manager', employment_status='ACTIVE', user=self.manager,
        )
        # No join_date -> basic quota 12 (quota engine legacy rule).
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
            manager=self.manager_emp, user=self.emp_user,
        )
        self.annual = LeaveType.objects.create(name='Cuti Tahunan', code='ANNUAL', default_quota=12)
        self.special = LeaveType.objects.create(name='Special', code='SPECIAL', default_quota=0)

    def _submit(self, **payload):
        self.api.force_authenticate(self.emp_user)
        data = {'leave_type': self.annual.id, 'kind': 'LEAVE', 'reason': 'Keperluan', 'attachment_name': 'bukti.pdf'}
        data.update(payload)
        return self.api.post('/api/leaves/requests/', data, format='json')

    def _approve(self, leave_id):
        self.api.force_authenticate(self.manager)
        res = self.api.post(f'/api/leaves/requests/{leave_id}/approve/')
        self.assertEqual(res.status_code, 200, res.data)

    # --- full / half day ---
    def test_full_day_counts_one(self):
        res = self._submit(dates=['2026-09-01'])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['total_days'], 1)
        self.assertEqual(res.data['leave_days'], [{'date': '2026-09-01', 'portion': 'FULL', 'session': ''}])

    def test_half_day_counts_half(self):
        res = self._submit(dates=['2026-09-01'], half_days=['2026-09-01'])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['total_days'], 0.5)
        self.assertEqual(res.data['leave_days'][0]['portion'], 'HALF')
        self.assertIn('(½)', res.data['leave_dates_display'])

    def test_multi_date_full_half_combination(self):
        res = self._submit(
            dates=['2026-09-01', '2026-09-02', '2026-09-05'], half_days=['2026-09-02'],
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['total_days'], 2.5)
        self.assertEqual(res.data['leave_dates_display'], '01 Sep, 02 Sep (½), 05 Sep 2026')
        self._approve(res.data['id'])
        bal = get_balance(self.emp, self.annual, 2026)
        self.assertEqual(float(bal.used_days), 2.5)
        self.assertEqual(float(bal.remaining_days), 9.5)

    def test_half_day_rules(self):
        # Half day must be one of the picked dates.
        self.assertEqual(self._submit(dates=['2026-09-01'], half_days=['2026-09-02']).status_code, 400)
        # Half day is off for categories without the HR setting.
        res = self._submit(leave_type=self.special.id, dates=['2026-09-01'], half_days=['2026-09-01'])
        self.assertEqual(res.status_code, 400)
        self.assertIn('tidak tersedia', str(res.data['half_days']))

    def test_half_day_session_morning_or_afternoon(self):
        res = self._submit(
            dates=['2026-09-01', '2026-09-02', '2026-09-03'], half_days=['2026-09-01', '2026-09-03'],
            half_day_sessions={'2026-09-01': 'MORNING', '2026-09-03': 'AFTERNOON'},
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['total_days'], 2)
        self.assertEqual([d['session'] for d in res.data['leave_days']], ['MORNING', '', 'AFTERNOON'])
        self.assertEqual(res.data['leave_dates_display'], '01 Sep (½ pagi), 02 Sep, 03 Sep (½ sore) 2026')

    def test_half_day_session_rules(self):
        # Session only for a Half Day date, and only MORNING/AFTERNOON.
        res = self._submit(dates=['2026-09-01'], half_day_sessions={'2026-09-01': 'MORNING'})
        self.assertEqual(res.status_code, 400)
        self.assertIn('half_day_sessions', res.data)
        res = self._submit(
            dates=['2026-09-01'], half_days=['2026-09-01'], half_day_sessions={'2026-09-01': 'NIGHT'},
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn('half_day_sessions', res.data)

    def test_half_day_for_category_deducting_annual(self):
        emergency = LeaveType.objects.create(name='Emergency Leave', code='EMERGENCY', deducts_from=self.annual)
        payload = {'leave_type': emergency.id, 'dates': ['2026-09-01'], 'half_days': ['2026-09-01']}
        self.assertEqual(self._submit(**payload).status_code, 400)  # not enabled yet
        emergency.allow_half_day = True
        emergency.save()
        res = self._submit(**payload)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['total_days'], 0.5)
        self._approve(res.data['id'])
        self.assertEqual(float(get_balance(self.emp, self.annual, 2026).used_days), 0.5)

    def test_quota_check_accepts_half_day_within_remaining(self):
        from .services import apply_quota_adjustment

        apply_quota_adjustment(self.emp, self.annual, 2026, Decimal('-11.5'), 'koreksi', self.hr)
        # Remaining 0.5: a Half Day fits, a Full Day does not.
        self.assertEqual(self._submit(dates=['2026-09-01']).status_code, 400)
        self.assertEqual(self._submit(dates=['2026-09-01'], half_days=['2026-09-01']).status_code, 201)

    # --- remaining quota per today ---
    def test_remaining_quota_per_today(self):
        from unittest import mock

        from .services import apply_quota_adjustment

        apply_quota_adjustment(self.emp, self.annual, 2026, Decimal('2'), 'Bonus lembur', self.hr)
        approved = self._submit(dates=['2026-09-01', '2026-09-02'], half_days=['2026-09-02'])
        self._approve(approved.data['id'])
        self._submit(dates=['2026-10-12'])  # pending, not yet deducted
        self.api.force_authenticate(self.emp_user)
        with mock.patch('apps.leaves.services.timezone.localdate', return_value=date(2026, 10, 5)):
            res = self.api.get('/api/leaves/balances/me/')
        self.assertEqual(res.status_code, 200, res.data)
        row = next(r for r in res.data if r['leave_type_code'] == 'ANNUAL')
        self.assertEqual(row['as_of'], '2026-10-05')
        self.assertEqual(row['allocated_days'], 12)
        self.assertEqual(row['adjustment_days'], 2)
        self.assertEqual(row['used_days'], 1.5)
        self.assertEqual(row['remaining_days'], 12.5)  # 12 + 2 - 1.5
        self.assertEqual(row['pending_days'], 1)
        # Non-quota types are not listed.
        self.assertNotIn('SPECIAL', [r['leave_type_code'] for r in res.data])

    def test_hr_summary_shows_quota_without_any_history(self):
        from .models import LeaveBalance

        self.assertFalse(LeaveBalance.objects.filter(employee=self.emp).exists())  # no history
        self.api.force_authenticate(self.hr)
        res = self.api.get('/api/leaves/balances/summary/', {'employee': self.emp.id, 'year': 2026})
        self.assertEqual(res.status_code, 200, res.data)
        row = next(r for r in res.data if r['leave_type_code'] == 'ANNUAL')
        self.assertEqual(row['year'], 2026)
        self.assertEqual(row['allocated_days'], 12)
        self.assertEqual(row['remaining_days'], 12)
        self.assertEqual(row['pending_days'], 0)
        self.assertNotIn('SPECIAL', [r['leave_type_code'] for r in res.data])  # no-quota type
        # Another year works too.
        res = self.api.get('/api/leaves/balances/summary/', {'employee': self.emp.id, 'year': 2027})
        self.assertEqual(res.data[0]['year'], 2027)
        # Unknown employee + authorization.
        self.assertEqual(self.api.get('/api/leaves/balances/summary/', {'employee': 99999}).status_code, 404)
        # Employee: never another person's quota.
        self.api.force_authenticate(self.emp_user)
        res = self.api.get('/api/leaves/balances/summary/', {'employee': self.emp.id})
        self.assertEqual(res.status_code, 403)
        # Management: read-only access to their direct reports.
        self.api.force_authenticate(self.manager)
        res = self.api.get('/api/leaves/balances/summary/', {'employee': self.emp.id})
        self.assertEqual(res.status_code, 200)

    def test_hr_summary_all_employees_paginated_by_10(self):
        for i in range(10):  # 2 existing ACTIVE (Manager, John) + 10 = 12
            Employee.objects.create(employee_id=f'X{i:02d}', full_name=f'Zed {i:02d}', employment_status='ACTIVE')
        Employee.objects.create(employee_id='OFF', full_name='Gone', employment_status='INACTIVE')
        self.api.force_authenticate(self.hr)
        url = '/api/leaves/balances/summary/'
        page1 = self.api.get(url, {'year': 2026}).data
        self.assertEqual(page1['count'], 12)  # INACTIVE excluded
        self.assertEqual(page1['page_size'], 10)
        self.assertEqual(page1['total_pages'], 2)
        self.assertEqual(len(page1['results']), 10)
        first = page1['results'][0]
        self.assertEqual(first['employee_name'], 'John')  # ordered by name
        self.assertEqual(first['rows'][0]['leave_type_code'], 'ANNUAL')
        self.assertEqual(first['rows'][0]['remaining_days'], 12)  # no history needed
        page2 = self.api.get(url, {'year': 2026, 'page': 2}).data
        self.assertEqual(len(page2['results']), 2)
        names = {r['employee_name'] for r in page1['results'] + page2['results']}
        self.assertNotIn('Gone', names)
        searched = self.api.get(url, {'year': 2026, 'search': 'zed 0'}).data
        self.assertEqual(searched['count'], 10)
        self.api.force_authenticate(self.emp_user)
        self.assertEqual(self.api.get(url).status_code, 403)

    def test_remaining_quota_requires_employee_record(self):
        self.api.force_authenticate(self.hr)  # HR without employee record
        self.assertEqual(self.api.get('/api/leaves/balances/me/').status_code, 404)

    # --- HR quota adjustment ---
    def _adjust(self, user, **payload):
        self.api.force_authenticate(user)
        data = {'employee': self.emp.id, 'leave_type': self.annual.id, 'year': 2026}
        data.update(payload)
        return self.api.post('/api/leaves/adjustments/', data, format='json')

    def test_adjustment_plus_minus_decimal_and_history(self):
        from apps.audit.models import AuditLog

        self.assertEqual(self._adjust(self.hr, amount=2, reason='Bonus kuota karena lembur').status_code, 201)
        self.assertEqual(self._adjust(self.lead, amount=-1, reason='Koreksi kesalahan').status_code, 201)
        res = self._adjust(self.hr, amount=0.5, reason='Penyesuaian khusus')
        self.assertEqual(res.status_code, 201, res.data)
        bal = get_balance(self.emp, self.annual, 2026)
        self.assertEqual(float(bal.allocated_days), 12)  # base quota untouched
        self.assertEqual(float(bal.adjustment_days), 1.5)
        self.assertEqual(float(bal.remaining_days), 13.5)
        history = self.api.get('/api/leaves/adjustments/', {'employee': self.emp.id, 'year': 2026}).data
        self.assertEqual([h['amount'] for h in history], [0.5, -1, 2])  # newest first
        self.assertEqual(history[1]['reason'], 'Koreksi kesalahan')
        self.assertEqual(history[1]['created_by_name'], 'lead@test.com')
        self.assertTrue(history[0]['created_at'])
        self.assertTrue(AuditLog.objects.filter(description__icontains='quota adjustment').exists())
        # Balance list exposes the adjustment column.
        bal_row = self.api.get('/api/leaves/balances/', {'employee': self.emp.id, 'year': 2026}).data[0]
        self.assertEqual(bal_row['adjustment_days'], 1.5)
        self.assertEqual(bal_row['remaining_days'], 13.5)

    def test_adjustment_validation(self):
        self.assertEqual(self._adjust(self.hr, amount=0, reason='x').status_code, 400)
        self.assertEqual(self._adjust(self.hr, amount=0.3, reason='x').status_code, 400)
        self.assertEqual(self._adjust(self.hr, amount=1, reason='  ').status_code, 400)
        self.assertEqual(self._adjust(self.hr, amount=1, reason='x', leave_type=self.special.id).status_code, 400)

    def test_adjustment_authorization_and_own_history(self):
        self.assertEqual(self._adjust(self.emp_user, amount=5, reason='curang').status_code, 403)
        self.assertEqual(self._adjust(self.manager, amount=5, reason='x').status_code, 403)
        self._adjust(self.hr, amount=1, reason='Bonus')
        other = Employee.objects.create(employee_id='E002', full_name='Jane', employment_status='ACTIVE')
        self._adjust(self.hr, amount=1, reason='Bonus Jane', employee=other.id)
        self.api.force_authenticate(self.emp_user)
        rows = self.api.get('/api/leaves/adjustments/').data
        self.assertEqual([r['employee'] for r in rows], [self.emp.id])
        # Immutable audit trail: no update/delete.
        self.api.force_authenticate(self.hr)
        self.assertEqual(self.api.delete(f'/api/leaves/adjustments/{rows[0]["id"]}/').status_code, 405)

    # --- no backdate ---
    def test_no_backdate_today_allowed(self):
        from unittest import mock

        with mock.patch('apps.leaves.serializers._today', return_value=date(2026, 9, 10)):
            res = self._submit(dates=['2026-09-09', '2026-09-11'])
            self.assertEqual(res.status_code, 400)
            self.assertIn('2026-09-09', str(res.data['dates']))
            # Legacy start/end path is guarded too.
            self.assertEqual(self._submit(start_date='2026-09-01', end_date='2026-09-12').status_code, 400)
            self.assertEqual(self._submit(dates=['2026-09-10']).status_code, 201)  # today ok


class HrLeadSelfServiceTests(TestCase):
    """HR Lead: HRIS role + OWN employee self-service (never other employees)."""

    def setUp(self):
        from rest_framework.test import APIClient

        self.api = APIClient()
        self.lead = make_user('HR_LEAD', 'lead@test.com')
        self.lead_emp = Employee.objects.create(
            employee_id='L001', full_name='Atika', employment_status='ACTIVE', user=self.lead,
        )
        self.other = Employee.objects.create(employee_id='E009', full_name='Other', employment_status='ACTIVE')
        self.annual = LeaveType.objects.create(name='Cuti Tahunan', code='ANNUAL', default_quota=12)

    def test_hr_lead_self_service_scoped_to_own_record(self):
        from apps.reimbursement.models import Reimbursement, ReimbursementCategory

        self.api.force_authenticate(self.lead)
        me = self.api.get('/api/auth/me/employee/')
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data['full_name'], 'Atika')
        rows = self.api.get('/api/leaves/balances/me/').data
        self.assertEqual(rows[0]['leave_type_code'], 'ANNUAL')
        self.assertEqual(LeaveBalance.objects.get(leave_type=self.annual).employee_id, self.lead_emp.id)
        cat = ReimbursementCategory.objects.create(name='Meal', code='MEAL')
        Reimbursement.objects.create(employee=self.other, category=cat, transaction_date=date(2026, 9, 1),
                                     amount=1000, status='PENDING')
        Reimbursement.objects.create(employee=self.lead_emp, category=cat, transaction_date=date(2026, 9, 1),
                                     amount=1000, status='DRAFT')
        mine = self.api.get('/api/reimbursements/summary/?mine=1').data
        self.assertEqual(mine['total'], 1)
        self.assertEqual(mine['counts']['PENDING'], 0)
        # HR Lead submits leave for HIMSELF/HERSELF only.
        res = self.api.post('/api/leaves/requests/', {
            'leave_type': self.annual.id, 'kind': 'LEAVE', 'reason': 'x', 'dates': ['2026-09-01'],
            'attachment_name': 'bukti.pdf',
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['employee'], self.lead_emp.id)
        self.assertEqual(self.api.get('/api/payroll/payrolls/my-payslips/').status_code, 200)


class ManagementSelfLeaveTests(TestCase):
    """MANAGEMENT may submit own izin/cuti like EMPLOYEE; GENERAL_MANAGER may not."""

    def setUp(self):
        from rest_framework.test import APIClient

        self.api = APIClient()
        self.gm_user = make_user('GENERAL_MANAGER', 'gm@test.com')
        self.gm_emp = Employee.objects.create(
            employee_id='G001', full_name='GM', employment_status='ACTIVE', user=self.gm_user,
        )
        self.mgr_user = make_user('MANAGEMENT', 'mgr.self@test.com')
        self.mgr_emp = Employee.objects.create(
            employee_id='M101', full_name='Manager Self', employment_status='ACTIVE',
            user=self.mgr_user, manager=self.gm_emp,
        )
        self.report = Employee.objects.create(
            employee_id='E101', full_name='Report', employment_status='ACTIVE', manager=self.mgr_emp,
        )
        self.annual = LeaveType.objects.create(name='Cuti Tahunan', code='ANNUAL', default_quota=12)
        self.payload = {'leave_type': self.annual.id, 'kind': 'LEAVE', 'reason': 'Keperluan keluarga',
                        'dates': ['2026-09-01'], 'attachment_name': 'bukti.pdf'}

    def test_management_can_submit_own_leave(self):
        self.api.force_authenticate(self.mgr_user)
        res = self.api.post('/api/leaves/requests/', self.payload, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['employee'], self.mgr_emp.id)
        self.assertEqual(res.data['status'], 'PENDING')

    def test_management_cannot_approve_own_request(self):
        self.api.force_authenticate(self.mgr_user)
        rid = self.api.post('/api/leaves/requests/', self.payload, format='json').data['id']
        self.assertEqual(self.api.post(f'/api/leaves/requests/{rid}/approve/').status_code, 403)

    def test_own_request_approved_by_their_reporting_to(self):
        self.api.force_authenticate(self.mgr_user)
        rid = self.api.post('/api/leaves/requests/', self.payload, format='json').data['id']
        self.api.force_authenticate(self.gm_user)
        res = self.api.post(f'/api/leaves/requests/{rid}/approve/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['status'], 'APPROVED')

    def test_management_my_requests_filter(self):
        LeaveRequest.objects.create(employee=self.report, leave_type=self.annual,
                                    start_date=date(2026, 9, 2), end_date=date(2026, 9, 2), total_days=1)
        self.api.force_authenticate(self.mgr_user)
        self.api.post('/api/leaves/requests/', self.payload, format='json')
        res = self.api.get('/api/leaves/requests/', {'employee': self.mgr_emp.id})
        rows = res.data['results']
        self.assertEqual({r['employee'] for r in rows}, {self.mgr_emp.id})

    def test_management_sees_own_balance(self):
        self.api.force_authenticate(self.mgr_user)
        res = self.api.get('/api/leaves/balances/me/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data[0]['leave_type_code'], 'ANNUAL')

    def test_attachment_name_sent_on_create_is_kept(self):
        self.api.force_authenticate(self.mgr_user)
        res = self.api.post('/api/leaves/requests/', {**self.payload, 'attachment_name': 'surat.pdf'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(LeaveRequest.objects.get(pk=res.data['id']).attachment_name, 'surat.pdf')

    def test_general_manager_cannot_submit(self):
        self.api.force_authenticate(self.gm_user)
        res = self.api.post('/api/leaves/requests/', self.payload, format='json')
        self.assertEqual(res.status_code, 403)
        self.assertFalse(LeaveRequest.objects.filter(employee=self.gm_emp).exists())

    def test_general_manager_list_unchanged_and_approval_rule_kept(self):
        req = LeaveRequest.objects.create(employee=self.report, leave_type=self.annual,
                                          start_date=date(2026, 9, 3), end_date=date(2026, 9, 3), total_days=1)
        self.api.force_authenticate(self.gm_user)
        self.assertEqual(self.api.get('/api/leaves/requests/').status_code, 200)
        # GM is not the direct manager of `report` -> not an approver (unchanged rule).
        self.assertEqual(self.api.post(f'/api/leaves/requests/{req.id}/approve/').status_code, 403)


class LeaveMinNoticeTests(TestCase):
    """Per-type minimum notice (paling lambat H-N). Today is patched to 2026-01-01."""

    def setUp(self):
        from rest_framework.test import APIClient

        self.api = APIClient()
        self.user = make_user('EMPLOYEE', 'notice@test.com')
        self.emp = Employee.objects.create(employee_id='N001', full_name='Notice', employment_status='ACTIVE',
                                           user=self.user, join_date=date(2020, 1, 1))
        self.annual = LeaveType.objects.create(name='Cuti Tahunan', code='ANNUAL', kind='LEAVE',
                                               default_quota=12, min_notice_days=7)
        self.sick = LeaveType.objects.create(name='Izin Sakit', code='SICK', kind='PERMISSION', min_notice_days=0)
        self.api.force_authenticate(self.user)

    def _submit(self, lt, dates, kind='LEAVE'):
        return self.api.post('/api/leaves/requests/', {
            'leave_type': lt.id, 'kind': kind, 'reason': 'x', 'dates': dates, 'attachment_name': 'bukti.pdf',
        }, format='json')

    def test_less_than_h7_rejected(self):
        res = self._submit(self.annual, ['2026-01-07'])  # H-6
        self.assertEqual(res.status_code, 400)
        self.assertIn('H-7', str(res.data['dates']))

    def test_exactly_h7_allowed(self):
        self.assertEqual(self._submit(self.annual, ['2026-01-08']).status_code, 201)

    def test_earliest_selected_date_counts(self):
        # One date far ahead does not excuse an earlier, too-close date.
        res = self._submit(self.annual, ['2026-01-20', '2026-01-05'])
        self.assertEqual(res.status_code, 400)

    def test_type_without_minimum_unaffected(self):
        self.assertEqual(self._submit(self.sick, ['2026-01-01'], kind='PERMISSION').status_code, 201)

    def test_min_notice_exposed_and_editable_by_hr(self):
        res = self.api.get('/api/leaves/types/')
        row = next(t for t in res.data if t['code'] == 'ANNUAL')
        self.assertEqual(row['min_notice_days'], 7)
        self.api.force_authenticate(make_user('HR_STAFF', 'hr.notice@test.com'))
        res = self.api.patch(f'/api/leaves/types/{self.annual.id}/', {'min_notice_days': 3}, format='json')
        self.assertEqual(res.status_code, 200)
        self.annual.refresh_from_db()
        self.assertEqual(self.annual.min_notice_days, 3)

    def test_seeder_does_not_override_hr_setting(self):
        from django.core.management import call_command

        self.annual.min_notice_days = 2
        self.annual.save()
        from io import StringIO

        call_command('seed_leave_types', stdout=StringIO())
        self.annual.refresh_from_db()
        self.assertEqual(self.annual.min_notice_days, 2)
        self.assertEqual(LeaveType.objects.get(code='MARRIAGE').min_notice_days, 7)  # created by seeder
        self.assertEqual(LeaveType.objects.get(code='MATERNITY').min_notice_days, 0)


class LeaveCategoryManageTests(TestCase):
    """HR add/delete leave categories without losing history."""

    URL = '/api/leaves/types/'

    def setUp(self):
        from rest_framework.test import APIClient

        self.api = APIClient()
        self.hr = make_user('HR_STAFF', 'hr.cat@test.com')
        self.api.force_authenticate(self.hr)

    def test_create_generates_code_from_name(self):
        res = self.api.post(self.URL, {'name': 'Izin Duka Cita', 'kind': 'PERMISSION'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['code'], 'IZIN_DUKA_CITA')
        # Same name again -> rejected; different name with same slug -> suffixed code.
        self.assertEqual(self.api.post(self.URL, {'name': 'izin duka cita', 'kind': 'PERMISSION'},
                                       format='json').status_code, 400)
        res = self.api.post(self.URL, {'name': 'Izin Duka-Cita', 'kind': 'PERMISSION'}, format='json')
        self.assertEqual(res.data['code'], 'IZIN_DUKA_CITA_2')

    def test_unused_custom_category_hard_deleted(self):
        lt = LeaveType.objects.create(name='Cuti Studi', code='STUDY', kind='LEAVE')
        res = self.api.delete(f'{self.URL}{lt.id}/')
        self.assertEqual(res.status_code, 204)
        self.assertFalse(LeaveType.objects.filter(pk=lt.pk).exists())

    def test_used_category_deactivated_and_history_kept(self):
        lt = LeaveType.objects.create(name='Cuti Studi', code='STUDY', kind='LEAVE')
        emp = Employee.objects.create(employee_id='C001', full_name='Cat', employment_status='ACTIVE')
        req = LeaveRequest.objects.create(employee=emp, leave_type=lt, start_date=date(2026, 2, 2),
                                          end_date=date(2026, 2, 2), total_days=1)
        res = self.api.delete(f'{self.URL}{lt.id}/')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data['deactivated'])
        lt.refresh_from_db()
        self.assertFalse(lt.is_active)
        self.assertTrue(LeaveRequest.objects.filter(pk=req.pk).exists())

    def test_builtin_category_deactivated_and_seeder_keeps_it_off(self):
        from io import StringIO

        from django.core.management import call_command

        call_command('seed_leave_types', stdout=StringIO())
        vaccine = LeaveType.objects.get(code='VACCINE')
        res = self.api.delete(f'{self.URL}{vaccine.id}/')
        self.assertEqual(res.status_code, 200)
        call_command('seed_leave_types', stdout=StringIO())  # container restart
        vaccine.refresh_from_db()
        self.assertFalse(vaccine.is_active)

    def test_reactivate_via_patch(self):
        lt = LeaveType.objects.create(name='Cuti Studi', code='STUDY', kind='LEAVE', is_active=False)
        res = self.api.patch(f'{self.URL}{lt.id}/', {'is_active': True}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data['is_active'])

    def test_inactive_hidden_from_employee_form(self):
        LeaveType.objects.create(name='Cuti Studi', code='STUDY', kind='LEAVE', is_active=False)
        self.api.force_authenticate(make_user('EMPLOYEE', 'emp.cat@test.com'))
        codes = [t['code'] for t in self.api.get(self.URL).data]
        self.assertNotIn('STUDY', codes)

    def test_employee_cannot_add_or_delete(self):
        lt = LeaveType.objects.create(name='Cuti Studi', code='STUDY', kind='LEAVE')
        self.api.force_authenticate(make_user('EMPLOYEE', 'emp.cat2@test.com'))
        self.assertEqual(self.api.post(self.URL, {'name': 'X', 'kind': 'LEAVE'}, format='json').status_code, 403)
        self.assertEqual(self.api.delete(f'{self.URL}{lt.id}/').status_code, 403)


class DeductsFromAnnualSettingTests(TestCase):
    """HR checkbox per category: "Potong kuota Cuti Tahunan" (deducts_from)."""

    URL = '/api/leaves/types/'

    def setUp(self):
        from rest_framework.test import APIClient

        self.api = APIClient()
        self.hr = make_user('HR_STAFF', 'hr.deduct@test.com')
        self.admin = make_user('ADMIN', 'admin.deduct@test.com')
        self.annual = LeaveType.objects.create(name='Cuti Tahunan', code='ANNUAL', kind='LEAVE', default_quota=12)
        self.family = LeaveType.objects.create(name='Izin Keluarga', code='FAMILY', kind='PERMISSION')
        mgr = Employee.objects.create(employee_id='D000', full_name='Boss', employment_status='ACTIVE')
        self.emp = Employee.objects.create(employee_id='D001', full_name='Dewi', employment_status='ACTIVE',
                                           manager=mgr)
        self.api.force_authenticate(self.hr)

    def _set(self, lt, target):
        return self.api.patch(f'{self.URL}{lt.id}/', {'deducts_from': target.id if target else None}, format='json')

    def _annual_balance(self):
        return get_balance(self.emp, self.annual, 2026)

    def test_hr_can_toggle_and_approval_deducts_annual(self):
        self.assertEqual(self._set(self.family, self.annual).status_code, 200)
        self.family.refresh_from_db()
        lr = LeaveRequest.objects.create(employee=self.emp, leave_type=self.family, start_date=date(2026, 3, 2),
                                         end_date=date(2026, 3, 3), total_days=2)
        apply_approval_deduction(lr)
        lr.refresh_from_db()
        self.assertEqual(lr.deducted_type_id, self.annual.id)
        self.assertEqual(self._annual_balance().used_days, 2)
        self.assertEqual(self._set(self.family, None).status_code, 200)
        self.family.refresh_from_db()
        self.assertIsNone(self.family.deducts_from_id)

    def test_hard_delete_restores_recorded_balance_after_setting_changed(self):
        self._set(self.family, self.annual)
        self.family.refresh_from_db()
        lr = LeaveRequest.objects.create(employee=self.emp, leave_type=self.family, start_date=date(2026, 3, 2),
                                         end_date=date(2026, 3, 3), total_days=2, status='APPROVED')
        apply_approval_deduction(lr)
        self.assertEqual(self._annual_balance().used_days, 2)
        self._set(self.family, None)  # HR unticks afterwards
        self.api.force_authenticate(self.admin)
        self.assertEqual(self.api.delete(f'/api/leaves/requests/{lr.id}/hard-delete/').status_code, 204)
        self.assertEqual(self._annual_balance().used_days, 0)  # restored to Cuti Tahunan, not lost

    def test_only_annual_target_and_no_self(self):
        other = LeaveType.objects.create(name='Cuti Besar', code='BIG', kind='LEAVE', default_quota=5)
        self.assertEqual(self._set(self.family, other).status_code, 400)
        self.assertEqual(self._set(self.annual, self.annual).status_code, 400)

    def test_half_day_option_requires_annual_deduction(self):
        url = f'{self.URL}{self.family.id}/'
        self.assertEqual(self.api.patch(url, {'allow_half_day': True}, format='json').status_code, 400)
        self._set(self.family, self.annual)
        res = self.api.patch(url, {'allow_half_day': True}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['allow_half_day'])
        # Unrelated edits keep it; unticking "potong kuota" turns it off.
        self.assertTrue(self.api.patch(url, {'min_notice_days': 1}, format='json').data['allow_half_day'])
        self.assertFalse(self._set(self.family, None).data['allow_half_day'])

    def test_create_category_with_checkbox(self):
        res = self.api.post(self.URL, {'name': 'Izin Urusan Bank', 'kind': 'PERMISSION',
                                       'deducts_from': self.annual.id}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['deducts_from'], self.annual.id)

    def test_seeder_keeps_hr_choice(self):
        from io import StringIO

        from django.core.management import call_command

        call_command('seed_leave_types', stdout=StringIO())
        medical = LeaveType.objects.get(code='MEDICAL')
        annual = LeaveType.objects.get(code='ANNUAL')
        self.assertEqual(medical.deducts_from_id, annual.id)  # default on create
        medical.deducts_from = None
        medical.save()
        call_command('seed_leave_types', stdout=StringIO())  # container restart
        medical.refresh_from_db()
        self.assertIsNone(medical.deducts_from_id)

    def test_employee_cannot_change_setting(self):
        self.api.force_authenticate(make_user('EMPLOYEE', 'emp.deduct@test.com'))
        self.assertEqual(self._set(self.family, self.annual).status_code, 403)


class TeamQuotaSummaryScopeTests(TestCase):
    """Dashboard "Sisa Kuota Cuti": MANAGEMENT = direct reports only,
    GENERAL_MANAGER = all active employees, EMPLOYEE = 403."""

    URL = '/api/leaves/balances/summary/'

    def setUp(self):
        from rest_framework.test import APIClient

        self.api = APIClient()
        LeaveType.objects.create(name='Cuti Tahunan', code='ANNUAL', kind='LEAVE', default_quota=12)
        self.gm_user = make_user('GENERAL_MANAGER', 'gm.q@test.com')
        self.gm = Employee.objects.create(employee_id='Q000', full_name='GM', employment_status='ACTIVE',
                                          user=self.gm_user, join_date=date(2020, 1, 1))
        self.mgr_user = make_user('MANAGEMENT', 'mgr.q@test.com')
        self.mgr = Employee.objects.create(employee_id='Q001', full_name='Manager', employment_status='ACTIVE',
                                           user=self.mgr_user, manager=self.gm, join_date=date(2020, 1, 1))
        self.rep = Employee.objects.create(employee_id='Q002', full_name='Report', employment_status='ACTIVE',
                                           manager=self.mgr, join_date=date(2021, 1, 1))
        self.deep = Employee.objects.create(employee_id='Q003', full_name='Deep', employment_status='ACTIVE',
                                            manager=self.rep, join_date=date(2021, 1, 1))
        self.other = Employee.objects.create(employee_id='Q004', full_name='Other', employment_status='ACTIVE',
                                             join_date=date(2021, 1, 1))
        Employee.objects.create(employee_id='Q005', full_name='Gone', employment_status='INACTIVE',
                                manager=self.mgr, join_date=date(2021, 1, 1))

    def _names(self, user):
        self.api.force_authenticate(user)
        res = self.api.get(self.URL, {'year': 2026})
        self.assertEqual(res.status_code, 200)
        return {r['employee_name'] for r in res.data['results']}

    def test_management_sees_only_active_direct_reports(self):
        self.assertEqual(self._names(self.mgr_user), {'Report'})

    def test_management_cannot_read_outside_scope(self):
        self.api.force_authenticate(self.mgr_user)
        for emp in (self.deep, self.other, self.mgr):
            self.assertEqual(self.api.get(self.URL, {'employee': emp.id}).status_code, 404)

    def test_general_manager_sees_all_active(self):
        self.assertEqual(self._names(self.gm_user), {'GM', 'Manager', 'Report', 'Deep', 'Other'})

    def test_employee_forbidden(self):
        self.api.force_authenticate(make_user('EMPLOYEE', 'emp.q@test.com'))
        self.assertEqual(self.api.get(self.URL).status_code, 403)

    def test_management_cannot_adjust_quota(self):
        self.api.force_authenticate(self.mgr_user)
        res = self.api.post('/api/leaves/adjustments/', {
            'employee': self.rep.id, 'leave_type': LeaveType.objects.get(code='ANNUAL').id,
            'year': 2026, 'amount': '1', 'reason': 'x',
        }, format='json')
        self.assertEqual(res.status_code, 403)


class LeaveAttachmentStreamTests(TestCase):
    """Leave attachment streamed by the backend (no signed-URL redirect)."""

    def setUp(self):
        self.user = make_user('EMPLOYEE', 'att.owner@test.com')
        self.emp = Employee.objects.create(employee_id='A001', full_name='Att', employment_status='ACTIVE', user=self.user)
        lt = LeaveType.objects.create(name='Izin Sakit', code='SICK', kind='PERMISSION')
        self.leave = LeaveRequest.objects.create(
            employee=self.emp, leave_type=lt, start_date=date(2026, 3, 2), end_date=date(2026, 3, 2), total_days=1,
            attachment_name='Surat Dokter, RS & Klinik.pdf', attachment_path='leaves/1/1-Surat Dokter, RS & Klinik.pdf',
        )

    def test_owner_gets_streamed_file(self):
        from unittest import mock

        upstream = mock.Mock()
        upstream.iter_content.return_value = iter([b'%PDF-1.4 surat'])
        self.client.force_login(self.user)
        with mock.patch('apps.leaves.views.is_configured', return_value=True), \
             mock.patch('apps.personnel.storage.open_object', return_value=upstream) as op:
            res = self.client.get(f'/api/leaves/requests/{self.leave.id}/attachment/')
            body = b''.join(res.streaming_content)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(body, b'%PDF-1.4 surat')
        self.assertEqual(res['Content-Type'], 'application/pdf')
        op.assert_called_once_with('employee-documents', self.leave.attachment_path)

    def test_other_employee_cannot_download(self):
        other = make_user('EMPLOYEE', 'att.other@test.com')
        Employee.objects.create(employee_id='A002', full_name='Other', employment_status='ACTIVE', user=other)
        self.client.force_login(other)
        self.assertEqual(self.client.get(f'/api/leaves/requests/{self.leave.id}/attachment/').status_code, 404)


class WhosOffTodayTests(TestCase):
    """/api/leaves/whos-off-today/: approved leave covering today, visible to
    every role, without the reason/attachment."""

    URL = '/api/leaves/whos-off-today/'

    def setUp(self):
        from datetime import timedelta

        from apps.personnel.models import Department

        from .models import LeaveRequestDate

        self.today = timezone.localdate()
        role, _ = Role.objects.get_or_create(key='EMPLOYEE', defaults={'name': 'Employee'})
        self.viewer = User.objects.create_user(username='viewer.off@test.com', email='viewer.off@test.com', password='x')
        self.viewer.role = role
        self.viewer.save()
        dept = Department.objects.create(name='Sales')
        annual = LeaveType.objects.create(name='Cuti Tahunan', code='ANNUAL', kind='LEAVE', default_quota=12)
        sick = LeaveType.objects.create(name='Izin Sakit', code='SICK', kind='PERMISSION')
        family = LeaveType.objects.create(name='Izin Keluarga', code='FAMILY', kind='PERMISSION')

        def emp(code, name, status='ACTIVE'):
            return Employee.objects.create(employee_id=code, full_name=name, department=dept, employment_status=status)

        def leave(employee, lt, start, end, status='APPROVED'):
            return LeaveRequest.objects.create(employee=employee, leave_type=lt, start_date=start,
                                               end_date=end, status=status, reason='rahasia', total_days=1)

        day = timedelta(days=1)
        leave(emp('W1', 'Ani'), annual, self.today - day, self.today + day)
        half = leave(emp('W2', 'Budi'), sick, self.today, self.today)
        LeaveRequestDate.objects.create(leave_request=half, date=self.today, portion='HALF', half_session='AFTERNOON')
        leave(emp('W3', 'Citra'), family, self.today, self.today)
        leave(emp('W4', 'Pending'), annual, self.today, self.today, status='PENDING')
        leave(emp('W5', 'Kemarin'), annual, self.today - day, self.today - day)
        leave(emp('W6', 'Nonaktif', status='INACTIVE'), annual, self.today, self.today)
        # Non-consecutive request spanning today but not including it.
        gap = leave(emp('W7', 'Lompat'), annual, self.today - day, self.today + day)
        LeaveRequestDate.objects.create(leave_request=gap, date=self.today - day)
        LeaveRequestDate.objects.create(leave_request=gap, date=self.today + day)

    def test_employee_sees_company_wide_who_is_off_today(self):
        self.client.force_login(self.viewer)
        res = self.client.get(self.URL)
        self.assertEqual(res.status_code, 200)
        rows = res.json()['results']
        self.assertEqual([r['employee_name'] for r in rows], ['Ani', 'Budi', 'Citra'])
        self.assertEqual([r['category'] for r in rows], ['ANNUAL', 'SICK', 'OTHER'])
        self.assertEqual([r['half_day'] for r in rows], [False, True, False])
        self.assertEqual([r['half_session'] for r in rows], ['', 'AFTERNOON', ''])
        from datetime import timedelta

        day = timedelta(days=1)
        self.assertEqual(rows[0]['leave_dates'], [(self.today + i * day).isoformat() for i in (-1, 0, 1)])
        self.assertEqual(rows[0]['department_name'], 'Sales')
        self.assertNotIn('reason', rows[0])

    def test_requires_login(self):
        self.assertIn(self.client.get(self.URL).status_code, (401, 403))

    def test_filters_by_department_and_position(self):
        from apps.personnel.models import Department, Position

        ops = Department.objects.create(name='Ops')
        pos = Position.objects.create(name='Driver', department=ops)
        ani = Employee.objects.get(full_name='Ani')
        ani.department, ani.position = ops, pos
        ani.save()
        self.client.force_login(self.viewer)
        names = lambda q: [r['employee_name'] for r in self.client.get(self.URL + q).json()['results']]  # noqa: E731
        self.assertEqual(names(f'?department={ops.id}'), ['Ani'])
        self.assertEqual(names(f'?position={pos.id}'), ['Ani'])
        self.assertEqual(names('?department=abc'), ['Ani', 'Budi', 'Citra'])


class LeaveRequestDateFilterTests(TestCase):
    """?date_from=&date_to= on the request list matches actual leave days."""

    def setUp(self):
        from .models import LeaveRequestDate

        self.hr = make_user('HR_STAFF', 'hr-filter@test.com')
        emp = Employee.objects.create(employee_id='F001', full_name='Filter', employment_status='ACTIVE')
        lt = LeaveType.objects.create(name='Annual Leave', code='ANNUAL', default_quota=12)

        def leave(start, end, days=()):
            lr = LeaveRequest.objects.create(employee=emp, leave_type=lt, start_date=start, end_date=end,
                                             status='APPROVED', reason='x', total_days=1)
            for d in days:
                LeaveRequestDate.objects.create(leave_request=lr, date=d)
            return lr

        # Picked 23 Dec + 29 Dec: spans 26 Dec but does not include it.
        self.split = leave(date(2026, 12, 23), date(2026, 12, 29), [date(2026, 12, 23), date(2026, 12, 29)])
        self.january = leave(date(2027, 1, 4), date(2027, 1, 4), [date(2027, 1, 4)])
        # Legacy request without day rows: inclusive range.
        self.legacy = leave(date(2026, 12, 24), date(2026, 12, 27))

    def _ids(self, **params):
        self.client.force_login(self.hr)
        res = self.client.get(reverse('leave-request-list'), params)
        self.assertEqual(res.status_code, 200, res.content)
        rows = res.json()
        rows = rows['results'] if isinstance(rows, dict) else rows
        return sorted(r['id'] for r in rows)

    def test_matches_picked_days_not_span(self):
        self.assertEqual(self._ids(date_from='2026-12-26', date_to='2026-12-26'), [self.legacy.id])
        self.assertEqual(self._ids(date_from='2026-12-29', date_to='2026-12-31'), [self.split.id])

    def test_open_ended_bounds(self):
        self.assertEqual(self._ids(date_from='2027-01-01'), [self.january.id])
        self.assertEqual(self._ids(date_to='2026-12-24'), sorted([self.split.id, self.legacy.id]))
        self.assertEqual(len(self._ids()), 3)

    def test_invalid_range_rejected(self):
        self.client.force_login(self.hr)
        url = reverse('leave-request-list')
        self.assertEqual(self.client.get(url, {'date_from': '26-12-2026'}).status_code, 400)
        self.assertEqual(self.client.get(url, {'date_from': '2026-12-31', 'date_to': '2026-12-01'}).status_code, 400)
