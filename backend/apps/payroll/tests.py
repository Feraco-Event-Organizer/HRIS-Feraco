import json
from datetime import date

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.accounts.models import Role
from apps.leaves.models import LeaveRequest, LeaveType
from apps.personnel.models import Employee
from apps.reimbursement.models import Reimbursement, ReimbursementCategory

from .models import (
    EmployeeTaxProfile,
    Payroll,
    PayrollComponent,
    PayrollItem,
    PayrollPeriod,
    SalaryStructure,
    TaxConfig,
    TerBracket,
)
from decimal import Decimal

from .services import _annual_taxable_earnings, calculate_period, recalculate_period

User = get_user_model()


def make_tax_config(year=2026, rate='0', threshold='10000000', is_active=True):
    """Minimal active TER table: one bracket 0..inf per category at `rate` %."""
    config = TaxConfig.objects.create(
        year=year, is_active=is_active, dtp_threshold=threshold,
    )
    for category in ('A', 'B', 'C'):
        TerBracket.objects.create(
            tax_config=config, ter_category=category,
            bruto_lower=0, bruto_upper=None, rate_pct=rate,
        )
    return config


def make_user(key, username='admin@test.com'):
    role, _ = Role.objects.get_or_create(key=key, defaults={'name': key})
    user = User.objects.create_user(username=username, email=username, password='password')
    user.role = role
    user.save()
    return user


class PayrollComponentTests(TestCase):
    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)

    def test_list_components(self):
        PayrollComponent.objects.create(code='BASIC', name='Gaji Pokok', category='EARNING_FIXED')
        res = self.client.get(reverse('payroll-component-list'))
        self.assertEqual(res.status_code, 200)
        codes = [c['code'] for c in res.json()]
        self.assertIn('BASIC', codes)

    def test_create_component(self):
        payload = {
            'code': 'TEST',
            'name': 'Test Component',
            'category': 'EARNING_FIXED',
            'calculation_type': 'FIXED_AMOUNT',
            'default_amount': '100000',
            'description': 'test',
        }
        res = self.client.post(reverse('payroll-component-list'), payload, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(PayrollComponent.objects.count(), 1)

    def test_create_component_non_admin_forbidden(self):
        emp = make_user('EMPLOYEE', 'emp@test.com')
        self.client.force_login(emp)
        payload = {'code': 'TEST', 'name': 'Test', 'category': 'EARNING_FIXED'}
        res = self.client.post(reverse('payroll-component-list'), payload, format='json')
        self.assertEqual(res.status_code, 403)

    def test_management_cannot_read_components(self):
        """MANAGEMENT has no access to payment types configuration."""
        PayrollComponent.objects.create(code='BASIC', name='Gaji Pokok', category='EARNING_FIXED')
        mgmt = make_user('MANAGEMENT', 'mgmt@test.com')
        self.client.force_login(mgmt)
        res = self.client.get(reverse('payroll-component-list'))
        self.assertEqual(res.status_code, 403)

    def test_seed_idempotent(self):
        from django.core.management import call_command
        call_command('seed_payroll_components')
        count = PayrollComponent.objects.count()
        self.assertGreater(count, 0)
        call_command('seed_payroll_components')
        self.assertEqual(PayrollComponent.objects.count(), count)


class SalaryStructureTests(TestCase):
    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )

    def test_create_salary_structure(self):
        payload = {
            'employee': self.emp.id,
            'effective_from': '2026-01-01',
            'basic_salary': '5000000',
            'components': [],
        }
        res = self.client.post(reverse('salary-structure-list'), payload, format='json')
        self.assertEqual(res.status_code, 201)
        ss = SalaryStructure.objects.first()
        self.assertEqual(ss.basic_salary, 5000000)

    def test_overlap_rejected(self):
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=4000000,
        )
        payload = {
            'employee': self.emp.id,
            'effective_from': '2026-06-01',
            'basic_salary': '5000000',
            'components': [],
        }
        res = self.client.post(reverse('salary-structure-list'), payload, format='json')
        # New structure auto-closes the open-ended previous one (H-1).
        self.assertEqual(res.status_code, 201)
        first = SalaryStructure.objects.get(effective_from=date(2026, 1, 1))
        self.assertEqual(first.effective_to, date(2026, 5, 31))

    def test_non_overlap_allowed(self):
        ss = SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2025, 1, 1),
            effective_to=date(2025, 12, 31), basic_salary=4000000,
        )
        payload = {
            'employee': self.emp.id,
            'effective_from': '2026-01-01',
            'basic_salary': '5000000',
            'components': [],
        }
        res = self.client.post(reverse('salary-structure-list'), payload, format='json')
        self.assertEqual(res.status_code, 201)

    def test_employee_self_service(self):
        emp_user = make_user('EMPLOYEE', 'emp@test.com')
        self.emp.user = emp_user
        self.emp.save()
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )
        self.client.force_login(emp_user)
        res = self.client.get(reverse('salary-structure-list'))
        self.assertEqual(res.status_code, 200)
        data = res.json() if isinstance(res.json(), list) else res.json().get('results', [])
        self.assertEqual(len(data), 1)

    def test_employee_cannot_see_others(self):
        other = Employee.objects.create(
            employee_id='E002', full_name='Jane', employment_status='ACTIVE',
        )
        SalaryStructure.objects.create(
            employee=other, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )
        emp_user = make_user('EMPLOYEE', 'emp@test.com')
        self.emp.user = emp_user
        self.emp.save()
        self.client.force_login(emp_user)
        res = self.client.get(reverse('salary-structure-list'))
        data = res.json() if isinstance(res.json(), list) else res.json().get('results', [])
        self.assertEqual(len(data), 0)

    def test_history_endpoint(self):
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2025, 1, 1), basic_salary=4000000,
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )
        res = self.client.get(
            reverse('salary-structure-history', args=[self.emp.id])
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 2)

    def test_history_forbidden_non_hr(self):
        emp_user = make_user('EMPLOYEE', 'emp@test.com')
        self.client.force_login(emp_user)
        res = self.client.get(
            reverse('salary-structure-history', args=[self.emp.id])
        )
        self.assertEqual(res.status_code, 403)


class PayrollPeriodTests(TestCase):
    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)
        make_tax_config()

    def payload(self, month=6, year=2026):
        return {
            'period_month': month,
            'period_year': year,
            'period_start': f'{year}-{month:02d}-01',
            'period_end': f'{year}-{month:02d}-30',
        }

    def test_create_period(self):
        res = self.client.post(reverse('payroll-period-list'), self.payload(), format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(PayrollPeriod.objects.count(), 1)
        self.assertEqual(PayrollPeriod.objects.first().status, 'DRAFT')

    def test_duplicate_month_year_rejected(self):
        self.client.post(reverse('payroll-period-list'), self.payload(), format='json')
        res = self.client.post(reverse('payroll-period-list'), self.payload(), format='json')
        self.assertEqual(res.status_code, 400)

    def test_transition_flow(self):
        period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        self.client.post(reverse('payroll-period-calculate', args=[period.id]))
        period.refresh_from_db()
        self.assertEqual(period.status, 'CALCULATED')
        self.client.post(reverse('payroll-period-review', args=[period.id]))
        period.refresh_from_db()
        self.assertEqual(period.status, 'REVIEW')
        self.client.post(reverse('payroll-period-approve', args=[period.id]))
        period.refresh_from_db()
        self.assertEqual(period.status, 'APPROVED')
        self.client.post(reverse('payroll-period-mark-paid', args=[period.id]))
        period.refresh_from_db()
        self.assertEqual(period.status, 'PAID')
        self.client.post(reverse('payroll-period-lock', args=[period.id]))
        period.refresh_from_db()
        self.assertEqual(period.status, 'LOCKED')

    def test_invalid_transition_rejected(self):
        period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        res = self.client.post(reverse('payroll-period-approve', args=[period.id]))
        self.assertEqual(res.status_code, 400)
        period.refresh_from_db()
        self.assertEqual(period.status, 'DRAFT')

    def test_destroy_not_locked(self):
        period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        res = self.client.delete(reverse('payroll-period-detail', args=[period.id]))
        self.assertEqual(res.status_code, 204)
        self.assertEqual(PayrollPeriod.objects.count(), 0)

    def test_hr_can_delete_unlocked_period(self):
        self.client.force_login(make_user('HR_LEAD', 'lead@test.com'))
        period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        res = self.client.delete(reverse('payroll-period-detail', args=[period.id]))
        self.assertEqual(res.status_code, 204)

    def test_hr_cannot_delete_locked_period(self):
        self.client.force_login(make_user('HR_LEAD', 'lead@test.com'))
        period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
            status='LOCKED',
        )
        res = self.client.delete(reverse('payroll-period-detail', args=[period.id]))
        self.assertEqual(res.status_code, 403)
        self.assertTrue(PayrollPeriod.objects.filter(pk=period.pk).exists())

    def test_admin_can_delete_locked_period(self):
        period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
            status='LOCKED',
        )
        res = self.client.delete(reverse('payroll-period-detail', args=[period.id]))
        self.assertEqual(res.status_code, 204)
        self.assertEqual(PayrollPeriod.objects.count(), 0)

    def test_non_hr_cannot_create(self):
        self.client.force_login(make_user('EMPLOYEE', 'emp@test.com'))
        res = self.client.post(reverse('payroll-period-list'), self.payload(), format='json')
        self.assertEqual(res.status_code, 403)

    def test_management_denied_periods(self):
        """MANAGEMENT has no access to payroll processing periods."""
        PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        self.client.force_login(make_user('MANAGEMENT', 'mgmt@test.com'))
        res = self.client.get(reverse('payroll-period-list'))
        self.assertEqual(res.status_code, 403)


class PayrollCalculateTests(TestCase):
    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)
        make_tax_config()
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        self.comp_basic = PayrollComponent.objects.create(
            code='BASIC', name='Gaji Pokok', category='EARNING_FIXED',
            calculation_type='FIXED_AMOUNT', default_amount=5000000,
        )
        self.comp_fixed = PayrollComponent.objects.create(
            code='TUNJANGAN', name='Tunjangan', category='EARNING_FIXED',
            calculation_type='FIXED_AMOUNT', default_amount=1000000,
        )
        self.comp_var = PayrollComponent.objects.create(
            code='LEMBUR', name='Lembur', category='EARNING_VARIABLE',
            calculation_type='VARIABLE',
        )
        self.comp_deduct = PayrollComponent.objects.create(
            code='KASBON', name='Kasbon', category='DEDUCTION',
            calculation_type='VARIABLE',
        )
        self.period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )

    def _structure(self, basic=5000000, comps=None):
        return SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1),
            basic_salary=basic, components=comps or [],
        )

    def test_calculate_basic_and_fixed(self):
        self._structure(comps=[{'code': 'TUNJANGAN', 'name': 'Tunjangan', 'amount': '1000000'}])
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertEqual(payroll.basic_salary, 5000000)
        self.assertEqual(payroll.total_fixed_earning, 1000000)
        self.assertEqual(payroll.gross_salary, 6000000)
        self.assertEqual(payroll.net_salary, 6000000)

    def test_manual_variable_item(self):
        self._structure()
        # Add a manual variable item then calculate.
        payroll = Payroll.objects.create(
            period=self.period, employee=self.emp, basic_salary=5000000,
        )
        PayrollItem.objects.create(
            payroll=payroll, payroll_component=self.comp_var,
            component_name='Lembur', component_code='LEMBUR',
            category='EARNING_VARIABLE', amount=200000, source='MANUAL',
        )
        calculate_period(self.period)
        payroll.refresh_from_db()
        self.assertEqual(payroll.total_variable_earning, 200000)
        self.assertEqual(payroll.gross_salary, 5200000)

    def test_manual_deduction(self):
        self._structure()
        payroll = Payroll.objects.create(
            period=self.period, employee=self.emp, basic_salary=5000000,
        )
        PayrollItem.objects.create(
            payroll=payroll, payroll_component=self.comp_deduct,
            component_name='Kasbon', component_code='KASBON',
            category='DEDUCTION', amount=300000, source='MANUAL',
        )
        calculate_period(self.period)
        payroll.refresh_from_db()
        self.assertEqual(payroll.total_deduction, 300000)
        self.assertEqual(payroll.net_salary, 4700000)

    def test_reimbursement_approved_only(self):
        self._structure()
        cat = ReimbursementCategory.objects.create(code='MED', name='Medical')
        Reimbursement.objects.create(
            employee=self.emp, category=cat, transaction_date=date(2026, 6, 10),
            amount=500000, status='APPROVED',
        )
        Reimbursement.objects.create(
            employee=self.emp, category=cat, transaction_date=date(2026, 6, 11),
            amount=700000, status='PENDING',
        )
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertEqual(payroll.reimbursement_total, 500000)
        self.assertEqual(payroll.gross_salary, 5500000)

    def test_calculate_does_not_deduct_approved_unpaid_leave(self):
        self._structure()
        leave_type = LeaveType.objects.create(name='Cuti Tidak Dibayar', code='UNPAID', is_paid=False)
        leave = LeaveRequest.objects.create(
            employee=self.emp, leave_type=leave_type,
            start_date=date(2026, 6, 1), end_date=date(2026, 6, 3),
            total_days=3, status='APPROVED',
        )
        response = self.client.post(reverse('payroll-period-calculate', args=[self.period.id]))
        self.assertEqual(response.status_code, 200, response.content)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertFalse(payroll.items.filter(component_code='UNPAID_LEAVE').exists())
        self.assertEqual(payroll.unpaid_leave_days, 0)
        self.assertEqual(payroll.total_deduction, 0)
        self.assertEqual(payroll.net_salary, 5000000)
        self.assertEqual(payroll.transfer_amount, 5000000)
        leave.refresh_from_db()
        self.assertEqual(leave.status, 'APPROVED')

    def test_snapshot_frozen(self):
        self._structure(comps=[{'code': 'TUNJANGAN', 'name': 'Tunjangan', 'amount': '1000000'}])
        calculate_period(self.period)
        item = PayrollItem.objects.get(
            payroll__period=self.period, component_code='TUNJANGAN'
        )
        self.assertEqual(item.component_name, 'Tunjangan')
        # Rename component after calc; snapshot unchanged.
        self.comp_fixed.name = 'Tunjangan Baru'
        self.comp_fixed.save()
        item.refresh_from_db()
        self.assertEqual(item.component_name, 'Tunjangan')

    def test_recalculate_replaces_system_items_keeps_manual(self):
        self._structure(comps=[{'code': 'TUNJANGAN', 'name': 'Tunjangan', 'amount': '1000000'}])
        payroll = Payroll.objects.create(
            period=self.period, employee=self.emp, basic_salary=5000000,
        )
        PayrollItem.objects.create(
            payroll=payroll, payroll_component=self.comp_var,
            component_name='Lembur', component_code='LEMBUR',
            category='EARNING_VARIABLE', amount=200000, source='MANUAL',
        )
        calculate_period(self.period)
        self.assertEqual(
            PayrollItem.objects.filter(payroll__period=self.period, source='MANUAL').count(), 1
        )
        self.assertEqual(
            PayrollItem.objects.filter(payroll__period=self.period, source='SYSTEM').count(), 2
        )  # BASIC + TUNJANGAN
        # Recalculate again → still 1 manual + system items replaced.
        calculate_period(self.period)
        self.assertEqual(
            PayrollItem.objects.filter(payroll__period=self.period, source='MANUAL').count(), 1
        )

    def test_no_salary_structure_zero_basic(self):
        # No structure -> employee excluded entirely (no Rp0 row).
        calculate_period(self.period)
        self.assertFalse(Payroll.objects.filter(period=self.period).exists())

    def test_employee_payroll_uniqueness(self):
        self._structure()
        calculate_period(self.period)
        self.assertEqual(Payroll.objects.filter(period=self.period).count(), 1)
        # Direct duplicate insert should be rejected by DB constraint.
        with self.assertRaises(Exception):
            Payroll.objects.create(
                period=self.period, employee=self.emp, basic_salary=0,
            )


class PayrollRecalculateTests(TestCase):
    """Recalculate on CALCULATED/REVIEW: sync eligible employees, keep MANUAL."""

    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)
        make_tax_config()
        self.emp1 = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        self.comp_basic = PayrollComponent.objects.create(
            code='BASIC', name='Gaji Pokok', category='EARNING_FIXED',
            calculation_type='FIXED_AMOUNT', default_amount=5000000,
        )
        self.comp_var = PayrollComponent.objects.create(
            code='LEMBUR', name='Lembur', category='EARNING_VARIABLE',
            calculation_type='VARIABLE',
        )
        SalaryStructure.objects.create(
            employee=self.emp1, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )
        self.period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        calculate_period(self.period)
        # Bypass one-way transition: mark as CALCULATED directly.
        PayrollPeriod.objects.filter(pk=self.period.pk).update(status='CALCULATED')
        self.period.refresh_from_db()

    def _add_emp2(self):
        emp2 = Employee.objects.create(
            employee_id='E002', full_name='Jane', employment_status='ACTIVE',
        )
        SalaryStructure.objects.create(
            employee=emp2, effective_from=date(2026, 1, 1), basic_salary=4000000,
        )
        return emp2

    def test_new_employee_added_after_first_calc(self):
        self._add_emp2()
        recalculate_period(self.period)
        self.assertEqual(Payroll.objects.filter(period=self.period).count(), 2)
        self.assertTrue(
            Payroll.objects.filter(period=self.period, employee__employee_id='E002').exists()
        )

    def test_no_duplicate_existing_payroll(self):
        p1 = Payroll.objects.get(period=self.period, employee=self.emp1)
        recalculate_period(self.period)
        self.assertEqual(Payroll.objects.filter(period=self.period).count(), 1)
        p1.refresh_from_db()
        self.assertEqual(Payroll.objects.get(period=self.period, employee=self.emp1).pk, p1.pk)

    def test_manual_item_preserved(self):
        payroll = Payroll.objects.get(period=self.period, employee=self.emp1)
        PayrollItem.objects.create(
            payroll=payroll, payroll_component=self.comp_var,
            component_name='Lembur', component_code='LEMBUR',
            category='EARNING_VARIABLE', amount=200000, source='MANUAL',
        )
        recalculate_period(self.period)
        self.assertEqual(
            PayrollItem.objects.filter(payroll=payroll, source='MANUAL').count(), 1
        )
        payroll.refresh_from_db()
        self.assertEqual(payroll.total_variable_earning, 200000)

    def test_status_unchanged_and_idempotent(self):
        self._add_emp2()
        recalculate_period(self.period)
        recalculate_period(self.period)  # second run converges
        self.period.refresh_from_db()
        self.assertEqual(self.period.status, 'CALCULATED')
        self.assertEqual(Payroll.objects.filter(period=self.period).count(), 2)
        self.assertEqual(
            PayrollItem.objects.filter(payroll__period=self.period, source='SYSTEM').count(), 2
        )  # 2 employees x BASIC (no fixed components in setUp)

    def test_rejected_on_approved(self):
        PayrollPeriod.objects.filter(pk=self.period.pk).update(status='APPROVED')
        self.period.refresh_from_db()
        with self.assertRaises(ValidationError):
            recalculate_period(self.period)

    def test_api_recalculate_endpoint(self):
        self._add_emp2()
        res = self.client.post(reverse('payroll-period-recalculate', args=[self.period.id]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Payroll.objects.filter(period=self.period).count(), 2)

    def test_sync_removes_legacy_unpaid_leave_deduction(self):
        payroll = Payroll.objects.get(period=self.period, employee=self.emp1)
        Payroll.objects.filter(pk=payroll.pk).update(
            unpaid_leave_days=3, total_deduction=600000,
            net_salary=4400000, transfer_amount=4400000,
        )
        PayrollItem.objects.create(
            payroll=payroll, component_name='Cuti Tidak Dibayar', component_code='UNPAID_LEAVE',
            category='DEDUCTION', amount=500000, source='SYSTEM',
        )
        advance = PayrollItem.objects.create(
            payroll=payroll, component_name='Kasbon', component_code='KASBON',
            category='DEDUCTION', amount=100000, source='MANUAL',
        )

        response = self.client.post(reverse('payroll-period-recalculate', args=[self.period.id]))
        self.assertEqual(response.status_code, 200, response.content)

        payroll.refresh_from_db()
        self.assertFalse(payroll.items.filter(component_code='UNPAID_LEAVE').exists())
        self.assertTrue(payroll.items.filter(pk=advance.pk).exists())
        self.assertEqual(payroll.unpaid_leave_days, 0)
        self.assertEqual(payroll.total_deduction, 100000)
        self.assertEqual(payroll.net_salary, 4900000)
        self.assertEqual(payroll.transfer_amount, 4900000)


class PayrollManualItemApiTests(TestCase):
    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)
        make_tax_config()
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        self.comp_var = PayrollComponent.objects.create(
            code='BONUS', name='Bonus', category='EARNING_VARIABLE',
            calculation_type='VARIABLE',
        )
        self.period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )
        calculate_period(self.period)
        self.payroll = Payroll.objects.get(period=self.period, employee=self.emp)

    def test_add_manual_item_via_api(self):
        res = self.client.post(
            reverse('payroll-manual-item', args=[self.payroll.id]),
            {'component_code': 'BONUS', 'amount': '250000'}, format='json',
        )
        self.assertEqual(res.status_code, 200)
        self.payroll.refresh_from_db()
        self.assertEqual(self.payroll.total_variable_earning, 250000)
        self.assertEqual(self.payroll.gross_salary, 5250000)

    def test_remove_manual_item(self):
        self.client.post(
            reverse('payroll-manual-item', args=[self.payroll.id]),
            {'component_code': 'BONUS', 'amount': '250000'}, format='json',
        )
        res = self.client.post(
            reverse('payroll-remove-manual-item', args=[self.payroll.id]),
            {'component_code': 'BONUS'}, format='json',
        )
        self.assertEqual(res.status_code, 200)
        self.payroll.refresh_from_db()
        self.assertEqual(self.payroll.total_variable_earning, 0)

    def test_manual_item_locked_forbidden(self):
        for action in ('calculate', 'review', 'approve', 'mark-paid', 'lock'):
            self.client.post(reverse(f'payroll-period-{action}', args=[self.period.id]))
        self.period.refresh_from_db()
        self.assertEqual(self.period.status, 'LOCKED')
        res = self.client.post(
            reverse('payroll-manual-item', args=[self.payroll.id]),
            {'component_code': 'BONUS', 'amount': '100000'}, format='json',
        )
        self.assertEqual(res.status_code, 400)

    def test_non_hr_cannot_add_manual(self):
        self.client.force_login(make_user('EMPLOYEE', 'emp@test.com'))
        res = self.client.post(
            reverse('payroll-manual-item', args=[self.payroll.id]),
            {'component_code': 'BONUS', 'amount': '100000'}, format='json',
        )
        self.assertEqual(res.status_code, 403)

    def test_review_summary_syncs_after_manual_add_remove(self):
        """Review summary/detail must reflect manual items immediately."""
        review_url = reverse('payroll-period-review', args=[self.period.id])
        self.period.status = 'CALCULATED'
        self.period.save()

        # Baseline: gross 5.000.000, no deduction.
        res = self.client.get(review_url)
        summary = res.json()['summary']
        self.assertEqual(summary['total_gross'], 5000000)
        self.assertEqual(summary['total_deduction'], 0)
        self.assertEqual(summary['total_thp'], 5000000)

        # Add manual earning + deduction.
        self.client.post(
            reverse('payroll-manual-item', args=[self.payroll.id]),
            {'component_code': 'BONUS', 'amount': '20000'}, format='json',
        )
        comp_ded = PayrollComponent.objects.create(
            code='POTONGAN', name='Potongan', category='DEDUCTION',
            calculation_type='VARIABLE',
        )
        self.client.post(
            reverse('payroll-manual-item', args=[self.payroll.id]),
            {'component_code': comp_ded.code, 'amount': '100000'}, format='json',
        )
        res = self.client.get(review_url)
        data = res.json()
        summary = data['summary']
        self.assertEqual(summary['total_gross'], 5020000)
        self.assertEqual(summary['total_deduction'], 100000)
        self.assertEqual(summary['total_thp'], 4920000)
        self.assertEqual(summary['total_transfer'], 4920000)
        row = data['employees'][0]
        self.assertEqual(row['gross_salary'], 5020000)
        self.assertEqual(row['total_deduction'], 100000)
        self.assertEqual(row['net_salary'], 4920000)
        codes = {it['component_code'] for it in row['items']}
        self.assertIn('BASIC', codes)
        self.assertIn('BONUS', codes)
        self.assertIn('POTONGAN', codes)

        # Remove manual earning → summary drops it.
        self.client.post(
            reverse('payroll-remove-manual-item', args=[self.payroll.id]),
            {'component_code': 'BONUS'}, format='json',
        )
        res = self.client.get(review_url)
        summary = res.json()['summary']
        self.assertEqual(summary['total_gross'], 5000000)
        self.assertEqual(summary['total_deduction'], 100000)
        self.assertEqual(summary['total_thp'], 4900000)


class ManualItemTaxTests(TestCase):
    """PPh 21 follows the accumulated earnings as HR adds/removes fees."""

    def setUp(self):
        self.client.force_login(make_user('ADMIN', 'admin@test.com'))
        make_tax_config(rate='1')
        self.emp = Employee.objects.create(employee_id='E001', full_name='John', employment_status='ACTIVE')
        SalaryStructure.objects.create(employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000)
        PayrollComponent.objects.create(
            code='FEE', name='Fee Event', category='EARNING_VARIABLE', calculation_type='VARIABLE')
        self.period = make_month_period(6)
        calculate_period(self.period)
        self._status('CALCULATED')
        self.payroll = Payroll.objects.get(period=self.period)

    def _status(self, value):
        PayrollPeriod.objects.filter(pk=self.period.pk).update(status=value)

    def _post(self, action, **data):
        return self.client.post(reverse(f'payroll-{action}', args=[self.payroll.id]), data, content_type='application/json')

    def _pph(self):
        return self.payroll.items.get(component_code='PPh21').amount

    def test_fee_is_taxed_without_sync(self):
        self.assertEqual(self._pph(), 50000)
        res = self._post('manual-item', component_code='FEE', amount=2000000)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(self._pph(), 70000)
        self.payroll.refresh_from_db()
        self.assertEqual(self.payroll.gross_salary, 7000000)
        self.assertEqual(self.payroll.net_salary, 6930000)
        self.assertEqual(self._post('remove-manual-item', component_code='FEE').status_code, 200)
        self.assertEqual(self._pph(), 50000)

    def test_kasbon_reduces_total_before_tax(self):
        PayrollComponent.objects.create(
            code='LOAN', name='Kasbon', category='DEDUCTION', calculation_type='FIXED_AMOUNT')
        self._post('manual-item', component_code='FEE', amount=2000000)
        self._post('manual-item', component_code='LOAN', amount=1000000)
        self.assertEqual(self._pph(), 60000)  # 1% x (5jt + 2jt - 1jt)
        self.payroll.refresh_from_db()
        self.assertEqual(self.payroll.gross_salary, 7000000)
        self.assertEqual(self.payroll.net_salary, 5940000)  # kasbon deducted once
        gross, _ = _annual_taxable_earnings(self.emp, 2026, make_month_period(12), Decimal('5000000'), Decimal('1'))
        self.assertEqual(gross, 11000000)
        self._post('manual-item', component_code='LOAN', amount=9000000)
        self.assertFalse(self.payroll.items.filter(component_code='PPh21').exists())

    def test_approved_period_keeps_pph(self):
        self._status('APPROVED')
        self._post('manual-item', component_code='FEE', amount=2000000)
        self.assertEqual(self._pph(), 50000)

    def test_failed_recalculation_saves_nothing(self):
        SalaryStructure.objects.all().delete()
        res = self._post('manual-item', component_code='FEE', amount=2000000)
        self.assertEqual(res.status_code, 400)
        self.assertFalse(self.payroll.items.filter(component_code='FEE').exists())

    def test_annual_base_includes_fees_of_prior_months(self):
        self._post('manual-item', component_code='FEE', amount=2000000)
        gross, _ = _annual_taxable_earnings(self.emp, 2026, make_month_period(12), Decimal('5000000'), Decimal('1'))
        self.assertEqual(gross, 12000000)


class ManagementPayrollScopeTests(TestCase):
    """MANAGEMENT sees ONLY their own payroll slips (never reports/others)."""

    def setUp(self):
        self.mgr_user = make_user('MANAGEMENT', 'mgr@test.com')
        self.mgr = Employee.objects.create(employee_id='M001', full_name='Manager', employment_status='ACTIVE')
        self.mgr.user = self.mgr_user
        self.mgr.save()
        self.rep = Employee.objects.create(
            employee_id='E001', full_name='Direct Report', employment_status='ACTIVE', manager=self.mgr
        )
        self.outsider = Employee.objects.create(employee_id='E002', full_name='Outsider', employment_status='ACTIVE')
        self.period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        self.payroll_mgr = Payroll.objects.create(
            period=self.period, employee=self.mgr,
            basic_salary=10000000, gross_salary=10000000, net_salary=10000000,
        )
        self.payroll_rep = Payroll.objects.create(
            period=self.period, employee=self.rep,
            basic_salary=5000000, gross_salary=5000000, net_salary=5000000,
        )
        self.payroll_out = Payroll.objects.create(
            period=self.period, employee=self.outsider,
            basic_salary=4000000, gross_salary=4000000, net_salary=4000000,
        )

    def test_management_sees_only_own_payroll(self):
        self.client.force_login(self.mgr_user)
        res = self.client.get(reverse('payroll-list'))
        self.assertEqual(res.status_code, 200)
        ids = {p['id'] for p in res.json()}
        self.assertIn(self.payroll_mgr.id, ids)
        self.assertNotIn(self.payroll_rep.id, ids)
        self.assertNotIn(self.payroll_out.id, ids)

    def test_management_own_payroll_detail_ok(self):
        self.client.force_login(self.mgr_user)
        res = self.client.get(reverse('payroll-detail', args=[self.payroll_mgr.id]))
        self.assertEqual(res.status_code, 200)

    def test_management_other_payroll_detail_404(self):
        self.client.force_login(self.mgr_user)
        for p in (self.payroll_rep, self.payroll_out):
            res = self.client.get(reverse('payroll-detail', args=[p.id]))
            self.assertEqual(res.status_code, 404)

    def test_management_filtered_by_report_employee_still_excluded(self):
        """?employee=<report id> must not leak the report's payroll."""
        self.client.force_login(self.mgr_user)
        res = self.client.get(reverse('payroll-list'), {'employee': self.rep.id})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), [])

    def test_hr_lead_still_sees_all_payrolls(self):
        hr = make_user('HR_LEAD', 'lead@test.com')
        self.client.force_login(hr)
        res = self.client.get(reverse('payroll-list'))
        self.assertEqual(res.status_code, 200)
        ids = {p['id'] for p in res.json()}
        self.assertEqual(ids, {self.payroll_mgr.id, self.payroll_rep.id, self.payroll_out.id})

    def test_management_denied_admin_endpoints(self):
        """MANAGEMENT cannot reach payroll admin/configuration endpoints."""
        self.client.force_login(self.mgr_user)
        cases = [
            'payroll-period-list',
            'payroll-component-list',
            'payroll-tax-config-list',
            'payroll-tax-profile-list',
        ]
        for view in cases:
            res = self.client.get(reverse(view))
            self.assertEqual(res.status_code, 403, f'{view} should be 403 for MANAGEMENT')
        # Salary structure list is self-scoped (only own structure, empty here).
        res = self.client.get(reverse('salary-structure-list'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['results'], [])

    def _walk_to_paid(self):
        # Walk the state machine (DRAFT→CALCULATED→REVIEW→APPROVED→PAID).
        self.period.status = PayrollPeriod.Status.CALCULATED
        self.period.save(update_fields=['status'])
        for target in (PayrollPeriod.Status.REVIEW, PayrollPeriod.Status.APPROVED,
                       PayrollPeriod.Status.PAID):
            self.period.status = target
            self.period.save(update_fields=['status'])

    def test_management_my_payslips_self_service(self):
        """MANAGEMENT may use the self-service flow for their own slips only."""
        self._walk_to_paid()
        self.client.force_login(self.mgr_user)
        res = self.client.get(reverse('payroll-my-payslips'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual([r['id'] for r in res.json()], [self.payroll_mgr.id])

    def test_management_payslip_download_own_only(self):
        self._walk_to_paid()
        self.client.force_login(self.mgr_user)
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll_mgr.id]))
        self.assertEqual(res.status_code, 200)
        # Other employees' slips are outside the MANAGEMENT queryset -> 404.
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll_rep.id]))
        self.assertEqual(res.status_code, 404)


class PayrollRoleAccessTests(TestCase):
    """Role matrix: HR_LEAD full, GM read-only, HR_STAFF denied, ADMIN full."""

    def setUp(self):
        make_tax_config()
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )
        self.period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )

    def test_hr_lead_full_access(self):
        """HR_LEAD can view AND mutate everything in payroll."""
        self.client.force_login(make_user('HR_LEAD', 'lead@test.com'))
        self.assertEqual(self.client.get(reverse('payroll-component-list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('salary-structure-list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('payroll-period-list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('payroll-list')).status_code, 200)
        res = self.client.post(reverse('payroll-period-calculate', args=[self.period.id]))
        self.assertEqual(res.status_code, 200)
        self.period.refresh_from_db()
        self.assertEqual(self.period.status, 'CALCULATED')
        for target in ('REVIEW', 'APPROVED', 'PAID', 'LOCKED'):
            url = {
                'REVIEW': 'payroll-period-review',
                'APPROVED': 'payroll-period-approve',
                'PAID': 'payroll-period-mark-paid',
                'LOCKED': 'payroll-period-lock',
            }[target]
            res = self.client.post(reverse(url, args=[self.period.id]))
            self.assertEqual(res.status_code, 200)
            self.period.refresh_from_db()
            self.assertEqual(self.period.status, target)

    def test_gm_read_only(self):
        """GENERAL_MANAGER: view all payroll data, every mutation 403."""
        gm = make_user('GENERAL_MANAGER', 'gm@test.com')
        self.client.force_login(gm)
        self.assertEqual(self.client.get(reverse('payroll-period-list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('payroll-list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('payroll-component-list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('payroll-tax-config-list')).status_code, 200)
        # Mutations: 403 (nothing changed).
        res = self.client.post(reverse('payroll-period-calculate', args=[self.period.id]))
        self.assertEqual(res.status_code, 403)
        res = self.client.post(reverse('payroll-period-review', args=[self.period.id]))
        self.assertEqual(res.status_code, 403)
        res = self.client.post(
            reverse('salary-structure-list'),
            {'employee': self.emp.id, 'effective_from': '2026-07-01',
             'basic_salary': '6000000', 'components': []},
            format='json',
        )
        self.assertEqual(res.status_code, 403)
        res = self.client.post(
            reverse('payroll-component-list'),
            {'code': 'X', 'name': 'X', 'category': 'EARNING_FIXED'},
            format='json',
        )
        self.assertEqual(res.status_code, 403)
        self.period.refresh_from_db()
        self.assertEqual(self.period.status, 'DRAFT')
        self.assertEqual(PayrollComponent.objects.count(), 0)

    def test_hr_staff_self_service_only(self):
        """HR_STAFF: admin/configuration endpoints 403, but own payslips work."""
        hr_user = make_user('HR_STAFF', 'hr@test.com')
        emp = Employee.objects.create(
            employee_id='EHR1', full_name='HR Person', employment_status='ACTIVE',
        )
        emp.user = hr_user
        emp.save()
        self.period.status = PayrollPeriod.Status.PAID
        PayrollPeriod.objects.filter(pk=self.period.pk).update(status=PayrollPeriod.Status.PAID)
        payroll = Payroll.objects.create(
            period=self.period, employee=emp,
            basic_salary=5000000, gross_salary=5000000, net_salary=5000000,
        )
        self.client.force_login(hr_user)
        for view in (
            'payroll-period-list', 'payroll-component-list',
            'payroll-tax-config-list', 'payroll-tax-profile-list',
        ):
            res = self.client.get(reverse(view))
            self.assertEqual(res.status_code, 403, f'{view} should be 403 for HR_STAFF')
        # payroll-list is self-scoped: only their own payroll row.
        res = self.client.get(reverse('payroll-list'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual([r['id'] for r in res.json()], [payroll.id])
        res = self.client.post(reverse('payroll-period-calculate', args=[self.period.id]))
        self.assertEqual(res.status_code, 403)
        res = self.client.post(
            reverse('payroll-component-list'),
            {'code': 'HRS', 'name': 'HRS', 'category': 'EARNING_FIXED'},
            format='json',
        )
        self.assertEqual(res.status_code, 403)
        # Self-service: own payslips + own slip PDF.
        res = self.client.get(reverse('payroll-my-payslips'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual([r['id'] for r in res.json()], [payroll.id])
        res = self.client.get(reverse('payroll-payslip', args=[payroll.id]))
        self.assertEqual(res.status_code, 200)


class EngineTahap3aTests(TestCase):
    """Tahap 3a engine: TER PPh 21, DTP split, pro-rata, ACTIVE-only, config guard."""

    def setUp(self):
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        self.period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )

    def test_inactive_config_blocks_calculate(self):
        make_tax_config(is_active=False)
        with self.assertRaises(ValidationError):
            calculate_period(self.period)
        self.assertEqual(Payroll.objects.count(), 0)

    def test_missing_config_blocks_calculate(self):
        # No TaxConfig at all for 2026.
        with self.assertRaises(ValidationError):
            calculate_period(self.period)

    def test_monthly_pph21_with_rate(self):
        # 1% flat over taxable 5.000.000 -> 50.000. Threshold 0 disables DTP
        # so this test isolates the TER computation.
        make_tax_config(rate='1', threshold='0')
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertEqual(payroll.gross_salary, 5000000)
        self.assertEqual(payroll.total_deduction, 50000)
        self.assertEqual(payroll.net_salary, 4950000)
        self.assertFalse(payroll.is_dtp)
        self.assertEqual(payroll.transfer_amount, 4950000)
        self.assertEqual(payroll.ptkp_status_snapshot, 'TK/0')
        self.assertEqual(payroll.ter_category_snapshot, 'A')
        pph_item = payroll.items.get(component_code='PPh21')
        self.assertEqual(pph_item.source, 'SYSTEM')
        self.assertEqual(pph_item.amount, 50000)

    def test_zero_rate_no_pph(self):
        make_tax_config(rate='0')
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertFalse(payroll.items.filter(component_code='PPh21').exists())
        self.assertEqual(payroll.net_salary, 5000000)

    def test_dtp_under_threshold(self):
        # 1% -> PPh 50.000, THP 4.950.000 <= 10 jt -> DTP: transfer = full THP + PPh.
        make_tax_config(rate='1', threshold='10000000')
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertTrue(payroll.is_dtp)
        self.assertEqual(payroll.net_salary, 4950000)          # printed THP (slip)
        self.assertEqual(payroll.transfer_amount, 5000000)     # actually transferred

    def test_no_dtp_over_threshold(self):
        # THP 19.800.000 > 10 jt threshold -> DTP inactive, PPh really deducted.
        SalaryStructure.objects.filter(employee=self.emp).update(basic_salary=20000000)
        make_tax_config(rate='1', threshold='10000000')
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertFalse(payroll.is_dtp)
        self.assertEqual(payroll.gross_salary, 20000000)
        self.assertEqual(payroll.total_deduction, 200000)
        self.assertEqual(payroll.net_salary, 19800000)
        self.assertEqual(payroll.transfer_amount, 19800000)

    def test_pro_rata_join_mid_month(self):
        # Join 10 Juni (21 of 30 days) -> basic = 5jt x 21/30 = 3.500.000.
        self.emp.join_date = date(2026, 6, 10)
        self.emp.save()
        make_tax_config(rate='1')
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertEqual(payroll.basic_salary, 3500000)
        self.assertEqual(payroll.gross_salary, 3500000)

    def test_inactive_employee_excluded(self):
        Employee.objects.create(
            employee_id='E002', full_name='Old', employment_status='INACTIVE',
        )
        make_tax_config()
        calculate_period(self.period)
        self.assertEqual(
            Payroll.objects.filter(period=self.period).count(), 1,
            'Only the ACTIVE employee gets a payroll row',
        )

    def test_inactive_with_recent_termination_included(self):
        # INACTIVE employee whose contract terminated 20 Juni is paid 1-20 Juni.
        ex = Employee.objects.create(
            employee_id='E003', full_name='Ex', employment_status='INACTIVE',
        )
        from apps.personnel.models import EmployeeContract
        EmployeeContract.objects.create(
            employee=ex, contract_type='PKWT', contract_number='CTR-1',
            start_date=date(2025, 1, 1), status='TERMINATED',
            termination_date=date(2026, 6, 20),
        )
        SalaryStructure.objects.create(
            employee=ex, effective_from=date(2026, 1, 1), basic_salary=6000000,
        )
        make_tax_config()
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=ex)
        # 20/30 x 6.000.000 = 4.000.000
        self.assertEqual(payroll.basic_salary, 4000000)

    def test_is_taxable_false_excluded_from_base(self):
        comp = PayrollComponent.objects.create(
            code='ALLOW_TAX', name='Tunjangan Non-Kena Pajak',
            category='EARNING_FIXED', calculation_type='FIXED_AMOUNT',
            is_taxable=False,
        )
        SalaryStructure.objects.filter(employee=self.emp).update(
            basic_salary=5000000,
            components=[{'code': 'ALLOW_TAX', 'name': comp.name, 'amount': '2000000'}],
        )
        make_tax_config(rate='1')
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertEqual(payroll.gross_salary, 7000000)
        # Taxable base excludes the non-taxable allowance: 1% x 5.000.000.
        self.assertEqual(payroll.items.get(component_code='PPh21').amount, 50000)

    def test_tax_profile_snapshot_and_category(self):
        EmployeeTaxProfile.objects.create(
            employee=self.emp, ptkp_status='K/2',
        )
        make_tax_config(rate='1')
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertEqual(payroll.ptkp_status_snapshot, 'K/2')
        self.assertEqual(payroll.ter_category_snapshot, 'B')


def make_month_period(month, year=2026):
    import calendar as _cal
    last_day = _cal.monthrange(year, month)[1]
    return PayrollPeriod.objects.create(
        period_month=month, period_year=year,
        period_start=date(year, month, 1), period_end=date(year, month, last_day),
    )


class EngineTahap3bTests(TestCase):
    """Tahap 3b: December annual true-up (Pasal 17 + biaya jabatan + PTKP)."""

    def setUp(self):
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )

    def _calc_through(self, last_month, year=2026):
        for m in range(1, last_month + 1):
            period = PayrollPeriod.objects.filter(
                period_month=m, period_year=year,
            ).first()
            if period is None:
                period = make_month_period(m, year)
            calculate_period(period)

    def test_annual_pph21_progressive_layers(self):
        from .tax import annual_pph21
        from decimal import Decimal
        # 100 jt PKP: 5% x 60jt + 15% x 40jt = 3jt + 6jt = 9jt.
        self.assertEqual(annual_pph21(Decimal('100000000')), Decimal('9000000'))
        # PKP 0 → 0; PKP 50jt stays fully in layer 1 → 5% = 2.5jt.
        self.assertEqual(annual_pph21(Decimal('0')), Decimal('0'))
        self.assertEqual(annual_pph21(Decimal('50000000')), Decimal('2500000'))
        # First-layer boundary: exactly 60 jt → 3jt.
        self.assertEqual(annual_pph21(Decimal('60000000')), Decimal('3000000'))
        # 60jt + 1 → 3jt + 15% × 1 = 3.000.000,15.
        self.assertEqual(annual_pph21(Decimal('60000001')), Decimal('3000000.15'))

    def test_compute_december_trueup_full_year(self):
        """5jt/month, full year: gross 60jt − BJ 3jt (5%) − PTKP 54jt = 3jt PKP."""
        from .tax import compute_december_trueup
        config = make_tax_config()
        dec, annual, pkp, _bj = compute_december_trueup(
            config, 'TK/0', 60000000, 0,
        )
        self.assertEqual(pkp, 3000000)
        self.assertEqual(annual, 150000)
        self.assertEqual(dec, 150000)

    def test_compute_december_trueup_with_surplus(self):
        """6jt/month → PKP 14,4jt → annual 720.000; Jan-Nov TER 0 → Dec = annual."""
        from .tax import compute_december_trueup
        config = make_tax_config()
        dec, annual, pkp, _bj = compute_december_trueup(
            config, 'TK/0', 72000000, 0,
        )
        # PKP = 72jt − BJ 3,6jt (5%, cap 6jt not reached) − 54jt = 14,4jt → 5%.
        self.assertEqual(pkp, 14400000)
        self.assertEqual(annual, 720000)
        self.assertEqual(dec, 720000)

    def test_december_deducts_prior_withholding(self):
        """Jan-Nov PPh (TER 1%) is subtracted from the annual amount."""
        from .tax import compute_december_trueup
        config = make_tax_config()
        # Annual 720.000; Jan-Nov TER 1% × 6jt × 11 = 660.000 → Dec = 60.000.
        dec, annual, pkp, _bj = compute_december_trueup(
            config, 'TK/0', 72000000, 660000,
        )
        self.assertEqual(dec, 60000)

    def test_december_negative_trueup_floored_at_zero(self):
        """Overpayment via TER months → December withholds 0 (refund elsewhere)."""
        from .tax import compute_december_trueup
        config = make_tax_config()
        dec, _a, _p, _bj = compute_december_trueup(
            config, 'TK/0', 72000000, 2000000,
        )
        self.assertEqual(dec, 0)

    def test_december_engine_with_prior_months(self):
        """Full engine: Jun calc (TER 1% = 50rb), then December true-up.

        Annual: gross 60jt (12×5jt) − BJ 6jt − PTKP 54jt = PKP 0 → annual 0;
        Dec true-up = max(0 − 50rb, 0) = 0. Only the June month has PPh 21.
        """
        make_tax_config(rate='1', threshold='0')
        self._calc_through(6)
        dec_period = make_month_period(12)
        calculate_period(dec_period)
        dec_payroll = Payroll.objects.get(period=dec_period, employee=self.emp)
        # Jan-Jun TER 1% x 5jt = 50rb x 6 = 300rb already withheld.
        self.assertEqual(dec_payroll.pph_prior_months, 300000)
        self.assertEqual(dec_payroll.pph_annual, 0)
        self.assertFalse(dec_payroll.items.filter(component_code='PPh21').exists())

    def test_december_engine_trueup_extra_withholding(self):
        """Employee whose annual progressive exceeds TER months pays extra in Dec.

        Salary structure changes in July (Jan-Jun 8jt, Jul-Des 25jt):
        gross year = 6×8jt + 6×25jt = 198jt; BJ capped 6jt; PTKP 54jt →
        PKP 138jt → annual = 3jt + 15%×78jt = 14.700.000. TER months (rate 1%):
        Jan-Jun 80rb×6 = 480rb; Jul-Nov 250rb×5 = 1.250.000 → prior 1.730.000
        → December PPh = 12.970.000.
        """
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 7, 1), basic_salary=25000000,
        )
        SalaryStructure.objects.filter(effective_from=date(2026, 1, 1)).update(
            effective_to=date(2026, 6, 30), basic_salary=8000000,
        )
        make_tax_config(rate='1', threshold='0')
        self._calc_through(11)
        dec_period = make_month_period(12)
        calculate_period(dec_period)
        dec_payroll = Payroll.objects.get(period=dec_period, employee=self.emp)
        self.assertEqual(dec_payroll.pph_prior_months, 1730000)
        self.assertEqual(dec_payroll.pph_annual, 14700000)
        dec_item = dec_payroll.items.get(component_code='PPh21')
        self.assertEqual(dec_item.amount, 12970000)
        self.assertIn('true-up', dec_item.description)

    def test_december_recap_pays_missing_months(self):
        """June-Dec calculated only: annual covers Jan-May missing months.

        gross year = 7×5jt = 35jt; months worked 7 → BJ = min(5%×35jt,
        500rb×7) = 1.750.000; PTKP 54jt → PKP negative → 0 → Dec = 0.
        """
        make_tax_config(rate='1', threshold='0')
        self._calc_through(6)
        dec_period = make_month_period(12)
        calculate_period(dec_period)
        dec_payroll = Payroll.objects.get(period=dec_period, employee=self.emp)
        self.assertEqual(dec_payroll.pph_annual, 0)
        self.assertFalse(dec_payroll.items.filter(component_code='PPh21').exists())

    def test_midyear_termination_trueup_in_final_month(self):
        """PMK "masa pajak terakhir": termination June → true-up runs in June.

        10jt/month Jan-Jun, terminated 20 Jun (pro-rata 20/30):
        gross year = 5×10jt + 10jt×20/30 = 56.666.667; months worked
        5 + 20/30 → BJ = min(2.833.333, 500rb×5.667=2.833.333) → PKP ≈ 0
        → no true-up item; June PPh is TER-only.
        """
        from apps.personnel.models import EmployeeContract
        from decimal import Decimal
        self.emp.employment_status = 'INACTIVE'
        self.emp.save()
        EmployeeContract.objects.create(
            employee=self.emp, contract_type='PKWT', contract_number='CTR-1',
            start_date=date(2025, 1, 1), status='TERMINATED',
            termination_date=date(2026, 6, 20),
        )
        SalaryStructure.objects.filter(employee=self.emp).update(basic_salary=10000000)
        make_tax_config(rate='1', threshold='0')
        for m in range(1, 6):
            calculate_period(make_month_period(m))
        june = make_month_period(6)
        calculate_period(june)
        june_payroll = Payroll.objects.get(period=june, employee=self.emp)
        # Annual: gross 56.666.667 − BJ 2.833.333 − PTKP 54jt < 0 → PKP 0 →
        # annual 0; Jan-May already withheld 5 × 100rb = 500rb → June withholds
        # max(0 − 500rb, 0) = 0 (overpayment refunded via SPT, not in payroll).
        self.assertFalse(june_payroll.items.filter(component_code='PPh21').exists())
        self.assertEqual(june_payroll.pph_prior_months, 500000)
        self.assertEqual(june_payroll.pph_annual, 0)

    def test_biaya_jabatan_monthly_cap(self):
        from .tax import biaya_jabatan_with_months
        from decimal import Decimal
        # 50jt in 6 months: 5% = 2.5jt but 500rb×6 = 3jt → 2.5jt.
        self.assertEqual(
            biaya_jabatan_with_months(Decimal('50000000'), Decimal('6')),
            Decimal('2500000'),
        )
        # 50jt in 2 months: 500rb×2 = 1jt < 2.5jt → 1jt.
        self.assertEqual(
            biaya_jabatan_with_months(Decimal('50000000'), Decimal('2')),
            Decimal('1000000'),
        )

    def test_annual_layer_override(self):
        """AnnualTaxBracket rows replace the statutory layer for that order."""
        from .tax import annual_pph21
        from decimal import Decimal
        config = make_tax_config()
        from .models import AnnualTaxBracket
        AnnualTaxBracket.objects.create(
            tax_config=config, layer_order=1,
            pkp_lower=0, pkp_upper=50000000, rate_pct=Decimal('0'),
        )
        # 100jt: layer 1 (0-50jt) 0% + layer 2 (50-250jt) 15% × 50jt = 7.5jt.
        self.assertEqual(annual_pph21(Decimal('100000000'), config), Decimal('7500000'))


class TaxConfigApiTests(TestCase):
    """Tax config + bracket + tax profile CRUD API (ADMIN/HR only)."""

    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)

    def test_create_tax_config(self):
        res = self.client.post(
            reverse('payroll-tax-config-list'),
            {'year': 2027, 'dtp_threshold': '10000000'}, format='json',
        )
        self.assertEqual(res.status_code, 201)
        self.assertFalse(TaxConfig.objects.get(year=2027).is_active)

    def test_duplicate_year_rejected(self):
        TaxConfig.objects.create(year=2026)
        res = self.client.post(
            reverse('payroll-tax-config-list'), {'year': 2026}, format='json',
        )
        self.assertEqual(res.status_code, 400)

    def test_employee_cannot_access_tax_config(self):
        self.client.force_login(make_user('EMPLOYEE', 'emp@test.com'))
        res = self.client.get(reverse('payroll-tax-config-list'))
        self.assertEqual(res.status_code, 403)

    def test_brackets_bulk_replace(self):
        config = make_tax_config(rate='1')
        res = self.client.post(
            reverse('payroll-tax-config-brackets', args=[config.id]),
            data=json.dumps({'brackets': [
                {'ter_category': 'A', 'bruto_lower': '0', 'bruto_upper': '5000000', 'rate_pct': '0.5'},
                {'ter_category': 'A', 'bruto_lower': '5000000', 'bruto_upper': None, 'rate_pct': '2'},
                {'ter_category': 'B', 'bruto_lower': '0', 'bruto_upper': None, 'rate_pct': '1'},
                {'ter_category': 'C', 'bruto_lower': '0', 'bruto_upper': None, 'rate_pct': '1.5'},
            ]}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200, getattr(res, 'data', None))
        self.assertEqual(config.ter_brackets.count(), 4)

    def test_brackets_invalid_payload(self):
        config = make_tax_config()
        res = self.client.post(
            reverse('payroll-tax-config-brackets', args=[config.id]),
            data=json.dumps({'brackets': [
                {'ter_category': 'A', 'bruto_lower': '5000000',
                 'bruto_upper': '1000000', 'rate_pct': '1'},
            ]}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 400)

    def test_annual_brackets_bulk_replace(self):
        config = make_tax_config()
        res = self.client.post(
            reverse('payroll-tax-config-annual-brackets', args=[config.id]),
            data=json.dumps({'brackets': [
                {'layer_order': 1, 'pkp_lower': '0',
                 'pkp_upper': '50000000', 'rate_pct': '0'},
                {'layer_order': 5, 'pkp_lower': '5000000000',
                 'pkp_upper': None, 'rate_pct': '36'},
            ]}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200, getattr(res, 'data', None))
        self.assertEqual(config.annual_brackets.count(), 2)
        # Replace with empty list resets to statutory defaults.
        res = self.client.post(
            reverse('payroll-tax-config-annual-brackets', args=[config.id]),
            data=json.dumps({'brackets': []}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(config.annual_brackets.count(), 0)

    def test_annual_brackets_invalid_payload(self):
        config = make_tax_config()
        res = self.client.post(
            reverse('payroll-tax-config-annual-brackets', args=[config.id]),
            data=json.dumps({'brackets': [
                {'layer_order': 9, 'pkp_lower': '0',
                 'pkp_upper': '50000000', 'rate_pct': '0'},
            ]}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 400)

    def test_annual_brackets_employee_forbidden(self):
        config = make_tax_config()
        self.client.force_login(make_user('EMPLOYEE', 'emp@test.com'))
        res = self.client.post(
            reverse('payroll-tax-config-annual-brackets', args=[config.id]),
            data=json.dumps({'brackets': []}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 403)

    def test_tax_profile_crud(self):
        emp = Employee.objects.create(employee_id='E010', full_name='Taxed', employment_status='ACTIVE')
        res = self.client.post(
            reverse('payroll-tax-profile-list'),
            {'employee': emp.id, 'ptkp_status': 'K/1', 'tax_scheme': 'NORMAL'}, format='json',
        )
        self.assertEqual(res.status_code, 201)
        profile_id = res.json()['id']
        # Invalid PTKP rejected.
        res = self.client.patch(
            reverse('payroll-tax-profile-detail', args=[profile_id]),
            data=json.dumps({'ptkp_status': 'ZZ/9'}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 400)
        # Valid update.
        res = self.client.patch(
            reverse('payroll-tax-profile-detail', args=[profile_id]),
            data=json.dumps({'ptkp_status': 'K/3'}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(EmployeeTaxProfile.objects.get(pk=profile_id).ptkp_status, 'K/3')

    def test_tax_profile_upsert_via_post(self):
        emp = Employee.objects.create(employee_id='E012', full_name='Upsert', employment_status='ACTIVE')
        url = reverse('payroll-tax-profile-list')
        # 1. create
        res = self.client.post(url, {'employee': emp.id, 'ptkp_status': 'TK/0'}, format='json')
        self.assertEqual(res.status_code, 201)
        profile_id = res.json()['id']
        # 2. update same profile via POST (no duplicate)
        res = self.client.post(url, {'employee': emp.id, 'ptkp_status': 'K/1'}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['id'], profile_id)
        self.assertEqual(EmployeeTaxProfile.objects.filter(employee=emp).count(), 1)
        # 3. update several times
        for status in ('K/2', 'K/3', 'TK/2'):
            res = self.client.post(url, {'employee': emp.id, 'ptkp_status': status}, format='json')
            self.assertEqual(res.status_code, 200)
        self.assertEqual(EmployeeTaxProfile.objects.get(pk=profile_id).ptkp_status, 'TK/2')
        self.assertEqual(EmployeeTaxProfile.objects.filter(employee=emp).count(), 1)
        # 4. reset (delete) -> back to default
        res = self.client.delete(reverse('payroll-tax-profile-reset', args=[profile_id]))
        self.assertEqual(res.status_code, 204)
        self.assertFalse(EmployeeTaxProfile.objects.filter(employee=emp).exists())
        # 5. create again after reset
        res = self.client.post(url, {'employee': emp.id, 'ptkp_status': 'K/0'}, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(EmployeeTaxProfile.objects.get(employee=emp).ptkp_status, 'K/0')

    def test_tax_profile_upsert_invalid_ptkp_rejected(self):
        emp = Employee.objects.create(employee_id='E013', full_name='Invalid', employment_status='ACTIVE')
        url = reverse('payroll-tax-profile-list')
        res = self.client.post(url, {'employee': emp.id, 'ptkp_status': 'ZZ/9'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertFalse(EmployeeTaxProfile.objects.filter(employee=emp).exists())
        # Existing profile + invalid payload -> rejected, profile untouched.
        profile = EmployeeTaxProfile.objects.create(employee=emp, ptkp_status='K/1')
        res = self.client.post(url, {'employee': emp.id, 'ptkp_status': 'ZZ/9'}, format='json')
        self.assertEqual(res.status_code, 400)
        profile.refresh_from_db()
        self.assertEqual(profile.ptkp_status, 'K/1')

    def test_tax_profile_employee_forbidden(self):
        emp = Employee.objects.create(employee_id='E011', full_name='Taxed2', employment_status='ACTIVE')
        self.client.force_login(make_user('EMPLOYEE', 'emp2@test.com'))
        res = self.client.post(
            reverse('payroll-tax-profile-list'),
            {'employee': emp.id, 'ptkp_status': 'K/1'}, format='json',
        )
        self.assertEqual(res.status_code, 403)


class TaxHelperUnitTests(TestCase):
    def test_ter_category_mapping(self):
        from .tax import TaxConfigError, ter_category_for
        self.assertEqual(ter_category_for('TK/0'), 'A')
        self.assertEqual(ter_category_for('K/0'), 'A')
        self.assertEqual(ter_category_for('TK/2'), 'B')
        self.assertEqual(ter_category_for('K/2'), 'B')
        self.assertEqual(ter_category_for('K/3'), 'C')
        with self.assertRaises(TaxConfigError):
            ter_category_for('ZZ/9')

    def test_rounding_pph_to_rupiah_and_pkp_to_thousand(self):
        from .tax import round_pkp, round_pph
        from decimal import Decimal
        # kalkulator.pajak.go.id: 1% x 6.676.762 = 66.767
        self.assertEqual(round_pph(Decimal('6676762') * Decimal('0.01')), Decimal('66767'))
        self.assertEqual(round_pph(Decimal('1999.9')), Decimal('1999'))
        self.assertEqual(round_pkp(Decimal('999')), Decimal('0'))
        self.assertEqual(round_pkp(Decimal('50000999.99')), Decimal('50000000'))


class Tahap3cTests(TestCase):
    """Tahap 3c: terbilang, slip numbering, payslip PDF, recap XLSX."""

    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)
        make_tax_config(rate='1', threshold='0')
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
            bank_account_name='BCA', bank_account_number='1234567890',
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )
        self.period = make_month_period(6)
        calculate_period(self.period)
        self.payroll = Payroll.objects.get(period=self.period, employee=self.emp)

    def _to_paid(self):
        # Walk the state machine (DRAFT→CALCULATED→REVIEW→APPROVED→PAID).
        self.period.status = PayrollPeriod.Status.CALCULATED
        self.period.save(update_fields=['status'])
        for target in (PayrollPeriod.Status.REVIEW, PayrollPeriod.Status.APPROVED,
                       PayrollPeriod.Status.PAID):
            self.period.status = target
            self.period.save(update_fields=['status'])

    def test_terbilang(self):
        from .terbilang import terbilang
        self.assertEqual(terbilang(0), 'Nol Rupiah')
        self.assertEqual(terbilang(1), 'Satu Rupiah')
        self.assertEqual(terbilang(11), 'Sebelas Rupiah')
        self.assertEqual(terbilang(150000), 'Seratus Lima Puluh Ribu Rupiah')
        self.assertEqual(terbilang(250000), 'Dua Ratus Lima Puluh Ribu Rupiah')
        self.assertEqual(terbilang(9039000), 'Sembilan Juta Tiga Puluh Sembilan Ribu Rupiah')
        self.assertEqual(terbilang(1000000), 'Satu Juta Rupiah')
        self.assertEqual(terbilang(1100000), 'Satu Juta Seratus Ribu Rupiah')
        self.assertEqual(terbilang(175000), 'Seratus Tujuh Puluh Lima Ribu Rupiah')

    def test_slip_number_sequential_and_monthly_reset(self):
        from .exports import assign_slip_number
        self.assertEqual(assign_slip_number(self.payroll), '001/HRGA/06/2026')
        # Idempotent.
        self.assertEqual(assign_slip_number(self.payroll), '001/HRGA/06/2026')
        # Second employee in same period -> 002.
        emp2 = Employee.objects.create(employee_id='E002', full_name='Jane', employment_status='ACTIVE')
        SalaryStructure.objects.create(
            employee=emp2, effective_from=date(2026, 1, 1), basic_salary=4000000,
        )
        payroll2 = Payroll.objects.create(period=self.period, employee=emp2, basic_salary=4000000)
        self.assertEqual(assign_slip_number(payroll2), '002/HRGA/06/2026')
        # New month resets to 001.
        july = make_month_period(7)
        calculate_period(july)
        p2 = Payroll.objects.get(period=july, employee=self.emp)
        self.assertEqual(assign_slip_number(p2), '001/HRGA/07/2026')

    def test_payslip_requires_paid_period(self):
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        self.assertEqual(res.status_code, 400)

    def test_payslip_pdf_ok(self):
        self._to_paid()
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'application/pdf')
        self.assertTrue(res.content.startswith(b'%PDF'))
        self.payroll.refresh_from_db()
        self.assertEqual(self.payroll.slip_number, '001/HRGA/06/2026')

    def test_payslip_employee_forbidden(self):
        self._to_paid()
        self.client.force_login(make_user('EMPLOYEE', 'emp@test.com'))
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        self.assertEqual(res.status_code, 403)

    def test_recap_xlsx_ok(self):
        self._to_paid()
        res = self.client.get(reverse('payroll-period-recap', args=[self.period.id]))
        self.assertEqual(res.status_code, 200)
        self.assertIn('spreadsheetml', res['Content-Type'])
        self.assertTrue(res.content.startswith(b'PK'))  # xlsx zip magic
        import io
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(res.content))
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        self.assertEqual(rows[0], ('No', 'Nama Karyawan', 'Bank', 'No Rekening', 'Nominal Transfer'))
        self.assertEqual(rows[1][1], 'John')
        self.assertEqual(rows[1][3], '1234567890')
        self.assertEqual(rows[1][4], int(self.payroll.transfer_amount))

    def test_recap_employee_forbidden(self):
        self.client.force_login(make_user('EMPLOYEE', 'emp@test.com'))
        res = self.client.get(reverse('payroll-period-recap', args=[self.period.id]))
        self.assertEqual(res.status_code, 403)

    # -- Payslip template layout (FERACO official design) -----------------

    def _pdf_text(self, content: bytes) -> str:
        """Extract text from the single-page PDF for layout assertions."""
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(content))
        self.assertEqual(len(reader.pages), 1, 'Payslip must be a single page')
        # Collapse whitespace so phrases wrapped across lines still match.
        return ' '.join((reader.pages[0].extract_text() or '').split())

    def test_payslip_template_header_and_sections(self):
        """Normal payslip: header, title bar, sections, terbilang, signature."""
        self._to_paid()
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        self.assertEqual(res.status_code, 200)
        self.payroll.refresh_from_db()
        text = self._pdf_text(res.content)
        # Header company + address.
        self.assertIn('PT FERY AGUNG CORINDOTAMA', text)
        self.assertIn('PURI SENTRA NIAGA', text)
        # Title with period + year.
        self.assertIn('SLIP GAJI JUNI 2026', text)
        # Slip number boxed on the right (still rendered).
        self.assertIn('001/HRGA/06/2026', text)
        self.assertIn('Nomor', text)
        # Sections.
        self.assertIn('PENGHASILAN', text)
        self.assertIn('JUMLAH PENGHASILAN', text)
        self.assertIn('POTONGAN', text)
        self.assertIn('JUMLAH POTONGAN', text)
        self.assertIn('TAKE HOME PAY', text)
        # Employee data.
        self.assertIn('Nama Pegawai', text)
        self.assertIn('John', text)
        self.assertIn('Periode', text)
        self.assertIn('Juni 2026', text)
        # Terbilang present.
        self.assertIn('Terbilang', text)
        self.assertIn('Empat Juta Sembilan Ratus Lima Puluh Ribu Rupiah', text)
        # Notes + signature.
        self.assertIn('Natura/Kenikmatan', text)
        self.assertIn('PPh ditampilkan sebagai pajak terutang', text)
        self.assertIn('DTP (Ditanggung Pemerintah)', text)  # same note on every slip
        self.assertIn('HRGA DEPARTMENT', text)

    def test_payslip_template_with_pph_dtp_manual_and_deduction(self):
        """PPh + DTP + manual bonus + deduction all render; DTP note appears."""
        from .models import PayrollComponent
        bonus = PayrollComponent.objects.create(
            code='BONUS', name='Bonus', category='EARNING_VARIABLE',
            calculation_type='VARIABLE',
        )
        loan = PayrollComponent.objects.create(
            code='KASBON', name='Kasbon', category='DEDUCTION',
            calculation_type='VARIABLE',
        )
        from .models import PayrollItem
        PayrollItem.objects.create(
            payroll=self.payroll, payroll_component=bonus,
            component_name='Bonus', component_code='BONUS',
            category='EARNING_VARIABLE', amount=1000000, source='MANUAL',
        )
        PayrollItem.objects.create(
            payroll=self.payroll, payroll_component=loan,
            component_name='Kasbon', component_code='KASBON',
            category='DEDUCTION', amount=500000, source='MANUAL',
        )
        from .services import refresh_payroll_totals
        refresh_payroll_totals(self.payroll)
        self._to_paid()
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        self.assertEqual(res.status_code, 200)
        text = self._pdf_text(res.content)
        self.assertIn('Bonus', text)
        self.assertIn('Kasbon', text)
        self.assertIn('Potongan Pajak (PPh 21)', text)  # tax item rendered
        self.assertIn('pajak terutang', text)

    def test_payslip_dtp_note(self):
        """DTP period renders the DTP explanation note (THP <= threshold)."""
        from .models import TaxConfig, TerBracket
        cfg = TaxConfig.objects.get(year=self.period.period_year)
        cfg.dtp_threshold = '10000000'
        cfg.save(update_fields=['dtp_threshold'])
        self.period.status = PayrollPeriod.Status.DRAFT
        self.period.save(update_fields=['status'])
        calculate_period(self.period)
        self.payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertTrue(self.payroll.is_dtp)
        self._to_paid()
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        self.assertEqual(res.status_code, 200)
        text = self._pdf_text(res.content)
        self.assertIn('DTP (Ditanggung Pemerintah)', text)

    def test_payslip_lists_all_active_components_including_zero(self):
        from io import StringIO
        from django.core.management import call_command
        from .models import PayrollComponent
        call_command('seed_payroll_components', stdout=StringIO())
        for n in range(4):  # extra HR components (e.g. Komisi) still fit one page
            PayrollComponent.objects.create(code=f'EXTRA{n}', name=f'Komisi {n}', category='EARNING_VARIABLE',
                                            calculation_type='VARIABLE', sort_order=25)
        PayrollComponent.objects.create(code='OLD', name='Komponen Lama', category='EARNING_VARIABLE',
                                        is_active=False)
        self._to_paid()
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        text = self._pdf_text(res.content)  # asserts single page
        for name in ('Tunjangan Transport', 'Lembur', 'Bonus', 'Komisi 3', 'Reimbursement',
                     'BPJS Kesehatan', 'Pinjaman / Kasbon', 'Denda Keterlambatan', 'HRGA DEPARTMENT'):
            self.assertIn(name, text)
        self.assertNotIn('Komponen Lama', text)
        # Gaji Pokok first even when its component is ordered last / inactive.
        PayrollComponent.objects.filter(code='BASIC').update(sort_order=99, is_active=False)
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        text = self._pdf_text(res.content)
        self.assertLess(text.index('Gaji Pokok'), text.index('Tunjangan Transport'))
        self.assertIn('Lembur 0', text)

    def test_payslip_single_page(self):
        """Layout never overflows to a second page."""
        self._to_paid()
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(res.content))
        self.assertEqual(len(reader.pages), 1)


class SalaryStructureComponentsTests(APITestCase):
    """PRD Job 1: multi Payment Type salary structure."""

    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        self.comp_transport = PayrollComponent.objects.create(
            code='TRANSPORT', name='Tunjangan Transport', category='EARNING_FIXED',
            calculation_type='FIXED_AMOUNT', default_amount=500000,
        )
        self.comp_makan = PayrollComponent.objects.create(
            code='MAKAN', name='Tunjangan Makan', category='EARNING_FIXED',
            calculation_type='FIXED_AMOUNT', default_amount=300000,
        )
        self.comp_bonus = PayrollComponent.objects.create(
            code='BONUS', name='Bonus', category='EARNING_VARIABLE',
            calculation_type='VARIABLE',
        )
        self.comp_jabatan = PayrollComponent.objects.create(
            code='JABATAN', name='Tunjangan Jabatan', category='EARNING_FIXED',
            calculation_type='FIXED_AMOUNT', default_amount=750000,
        )

    def _payload(self, **over):
        payload = {
            'employee': self.emp.id,
            'effective_from': '2026-01-01',
            'basic_salary': '5000000',
            'components': [],
        }
        payload.update(over)
        return payload

    def test_create_with_basic_and_components(self):
        res = self.client.post(reverse('salary-structure-list'), self._payload(
            components=[
                {'code': 'TRANSPORT', 'amount': '500000'},
                {'code': 'MAKAN', 'amount': '300000'},
            ],
        ), format='json')
        self.assertEqual(res.status_code, 201)
        ss = SalaryStructure.objects.get(pk=res.data['id'])
        self.assertEqual(ss.basic_salary, 5000000)
        self.assertEqual(len(ss.components), 2)

    def test_multiple_payment_types(self):
        res = self.client.post(reverse('salary-structure-list'), self._payload(
            components=[
                {'code': 'TRANSPORT', 'amount': '500000'},
                {'code': 'MAKAN', 'amount': '300000'},
                {'code': 'JABATAN', 'amount': '750000'},
            ],
        ), format='json')
        self.assertEqual(res.status_code, 201, res.data)
        ss = SalaryStructure.objects.get(pk=res.data['id'])
        self.assertEqual(len(ss.components), 3)

    def test_duplicate_component_rejected(self):
        res = self.client.post(reverse('salary-structure-list'), self._payload(
            components=[
                {'code': 'TRANSPORT', 'amount': '500000'},
                {'code': 'TRANSPORT', 'amount': '100000'},
            ],
        ), format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('duplikat', str(res.data))

    def test_negative_amount_rejected(self):
        res = self.client.post(reverse('salary-structure-list'), self._payload(
            components=[{'code': 'TRANSPORT', 'amount': '-1000'}],
        ), format='json')
        self.assertEqual(res.status_code, 400)

    def test_variable_component_rejected(self):
        res = self.client.post(reverse('salary-structure-list'), self._payload(
            components=[{'code': 'BONUS', 'amount': '1000000'}],
        ), format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('bukan tunjangan tetap', str(res.data))

    def test_calculate_produces_items_from_components(self):
        make_tax_config(year=2026)
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1),
            basic_salary=5000000,
            components=[
                {'code': 'TRANSPORT', 'name': 'Tunjangan Transport', 'amount': '500000'},
                {'code': 'MAKAN', 'name': 'Tunjangan Makan', 'amount': '300000'},
            ],
        )
        period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        calculate_period(period)
        payroll = Payroll.objects.get(period=period, employee=self.emp)
        self.assertEqual(payroll.total_fixed_earning, 800000)
        self.assertEqual(payroll.gross_salary, 5800000)
        self.assertTrue(
            payroll.items.filter(component_code='TRANSPORT', amount=500000).exists()
        )
        self.assertTrue(
            payroll.items.filter(component_code='MAKAN', amount=300000).exists()
        )



class SalaryStructureLifecycleTests(APITestCase):
    """Deactivate / auto-close / overlap / delete rules for salary structures."""

    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        self.structure = SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )

    def test_deactivate_structure(self):
        res = self.client.post(reverse('salary-structure-deactivate', args=[self.structure.id]), {})
        self.assertEqual(res.status_code, 200, res.data)
        self.structure.refresh_from_db()
        self.assertIsNotNone(self.structure.effective_to)

    def test_deactivate_effective_to_saved(self):
        res = self.client.post(
            reverse('salary-structure-deactivate', args=[self.structure.id]),
            {'effective_to': '2026-06-30'},
        )
        self.assertEqual(res.status_code, 200)
        self.structure.refresh_from_db()
        self.assertEqual(self.structure.effective_to, date(2026, 6, 30))

    def test_new_structure_auto_closes_previous(self):
        res = self.client.post(reverse('salary-structure-list'), {
            'employee': self.emp.id,
            'effective_from': '2026-07-01',
            'basic_salary': '6000000',
            'components': [],
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.structure.refresh_from_db()
        self.assertEqual(self.structure.effective_to, date(2026, 6, 30))
        new_ss = SalaryStructure.objects.get(pk=res.data['id'])
        self.assertIsNone(new_ss.effective_to)
        self.assertTrue(new_ss.is_active)

    def test_overlap_rejected(self):
        self.client.post(
            reverse('salary-structure-deactivate', args=[self.structure.id]),
            {'effective_to': '2026-06-30'},
        )
        res = self.client.post(reverse('salary-structure-list'), {
            'employee': self.emp.id,
            'effective_from': '2026-03-01',
            'basic_salary': '6000000',
            'components': [],
        }, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('tumpang tindih', str(res.data))

    def test_history_preserved_after_deactivate(self):
        self.client.post(reverse('salary-structure-deactivate', args=[self.structure.id]), {})
        res = self.client.get(reverse('salary-structure-history', args=[self.emp.id]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 1)
        self.assertEqual(res.json()[0]['id'], self.structure.id)

    def test_payroll_uses_structure_by_effective_date(self):
        make_tax_config(year=2026)
        self.client.post(
            reverse('salary-structure-deactivate', args=[self.structure.id]),
            {'effective_to': '2026-06-30'},
        )
        self.client.post(reverse('salary-structure-list'), {
            'employee': self.emp.id,
            'effective_from': '2026-07-01',
            'basic_salary': '6000000',
            'components': [],
        }, format='json')
        period = make_month_period(6)
        calculate_period(period)
        payroll = Payroll.objects.get(period=period, employee=self.emp)
        self.assertEqual(payroll.basic_salary, 5000000)  # old structure covers June
        july = make_month_period(7)
        calculate_period(july)
        payroll_july = Payroll.objects.get(period=july, employee=self.emp)
        self.assertEqual(payroll_july.basic_salary, 6000000)  # new structure covers July

    def test_admin_can_delete_unused_structure(self):
        res = self.client.delete(reverse('salary-structure-detail', args=[self.structure.id]))
        self.assertEqual(res.status_code, 204)
        self.assertFalse(SalaryStructure.objects.filter(pk=self.structure.id).exists())

    def test_non_admin_delete_forbidden(self):
        for key, email in (('HR_STAFF', 'hr@test.com'), ('MANAGEMENT', 'mgr@test.com'), ('EMPLOYEE', 'emp@test.com')):
            self.client.force_login(make_user(key, email))
            res = self.client.delete(reverse('salary-structure-detail', args=[self.structure.id]))
            self.assertEqual(res.status_code, 403)
        self.assertTrue(SalaryStructure.objects.filter(pk=self.structure.id).exists())

    def test_delete_blocked_when_used_in_payroll(self):
        make_tax_config(year=2026)
        period = make_month_period(6)
        calculate_period(period)
        self.assertTrue(Payroll.objects.filter(employee=self.emp).exists())
        res = self.client.delete(reverse('salary-structure-detail', args=[self.structure.id]))
        self.assertEqual(res.status_code, 400)
        self.assertTrue(SalaryStructure.objects.filter(pk=self.structure.id).exists())

class BasicItemAndJoinDateTests(TestCase):
    """Gaji Pokok PayrollItem + join_date pro-rata scenarios."""

    def setUp(self):
        make_tax_config(year=2026)
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='Andi', employment_status='ACTIVE',
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 9, 1), basic_salary=4000000,
        )

    def _calc_september(self):
        period = make_month_period(9)
        calculate_period(period)
        return Payroll.objects.get(period=period, employee=self.emp)

    def test_basic_item_created(self):
        payroll = self._calc_september()
        item = PayrollItem.objects.get(
            payroll=payroll, component_code='BASIC', source='SYSTEM',
        )
        self.assertEqual(item.amount, payroll.basic_salary)
        self.assertEqual(item.category, 'EARNING_FIXED')
        self.assertEqual(item.source, 'SYSTEM')

    def test_join_date_mid_month_prorates(self):
        self.emp.join_date = date(2026, 9, 7)
        self.emp.save()
        payroll = self._calc_september()
        self.assertEqual(payroll.pro_rata_factor, Decimal('0.8'))
        self.assertEqual(payroll.basic_salary, 3200000)
        self.assertEqual(payroll.gross_salary, 3200000)
        item = PayrollItem.objects.get(payroll=payroll, component_code='BASIC')
        self.assertEqual(item.amount, 3200000)

    def test_join_date_first_day_full_month(self):
        self.emp.join_date = date(2026, 9, 1)
        self.emp.save()
        payroll = self._calc_september()
        self.assertEqual(payroll.pro_rata_factor, Decimal('1'))
        self.assertEqual(payroll.basic_salary, 4000000)
        self.assertEqual(payroll.gross_salary, 4000000)

    def test_no_join_date_full_month(self):
        payroll = self._calc_september()
        self.assertEqual(payroll.pro_rata_factor, Decimal('1'))
        self.assertEqual(payroll.basic_salary, 4000000)

    def test_basic_item_not_double_counted_annual(self):
        payroll = self._calc_september()
        gross_year, months = _annual_taxable_earnings(
            self.emp, 2026, payroll.period, 4000000, Decimal('1')
        )
        self.assertEqual(gross_year, 4000000)  # BASIC item skipped, basic from Payroll row
        self.assertEqual(months, 1)


class PayrollReviewTests(APITestCase):
    """PRD Job 2: review summary + per-employee detail (read-only)."""

    def setUp(self):
        self.admin = make_user('ADMIN', 'admin@test.com')
        self.client.force_login(self.admin)
        make_tax_config()
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        PayrollComponent.objects.create(
            code='BASIC', name='Gaji Pokok', category='EARNING_FIXED',
            calculation_type='FIXED_AMOUNT', default_amount=5000000,
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )
        self.period = PayrollPeriod.objects.create(
            period_month=6, period_year=2026,
            period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
        )
        calculate_period(self.period)
        # calculate_period only computes; the API calculate action sets status.
        self.period.status = 'CALCULATED'
        self.period.save()

    def test_review_returns_summary(self):
        res = self.client.get(reverse('payroll-period-review', args=[self.period.id]))
        self.assertEqual(res.status_code, 200)
        summary = res.json()['summary']
        self.assertEqual(summary['employee_count'], 1)
        self.assertEqual(summary['total_gross'], 5000000)
        self.assertEqual(summary['total_thp'], 5000000)
        self.assertEqual(summary['total_transfer'], 5000000)

    def test_review_returns_employee_detail(self):
        res = self.client.get(reverse('payroll-period-review', args=[self.period.id]))
        rows = res.json()['employees']
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['employee_name'], 'John')
        self.assertEqual(row['gross_salary'], 5000000)
        self.assertEqual(row['transfer_amount'], 5000000)
        self.assertEqual(row['basic_salary'], 5000000)
        self.assertIsInstance(row['items'], list)

    def test_review_management_denied(self):
        """MANAGEMENT has no access to payroll processing review (403).
        They use the self-service my-payslips flow instead."""
        mgr_user = make_user('MANAGEMENT', 'mgr@test.com')
        self.client.force_login(mgr_user)
        res = self.client.get(reverse('payroll-period-review', args=[self.period.id]))
        self.assertEqual(res.status_code, 403)

    def test_review_read_only_no_mutation(self):
        before = Payroll.objects.get(period=self.period, employee=self.emp)
        items_before = list(before.items.values_list('id', 'amount'))
        res = self.client.get(reverse('payroll-period-review', args=[self.period.id]))
        self.assertEqual(res.status_code, 200)
        after = Payroll.objects.get(period=self.period, employee=self.emp)
        items_after = list(after.items.values_list('id', 'amount'))
        self.assertEqual(before.gross_salary, after.gross_salary)
        self.assertEqual(before.net_salary, after.net_salary)
        self.assertEqual(items_before, items_after)

    def test_lifecycle_calculated_review_approved(self):
        self.assertEqual(self.period.status, 'CALCULATED')
        res = self.client.post(reverse('payroll-period-review', args=[self.period.id]))
        self.assertEqual(res.status_code, 200)
        self.period.refresh_from_db()
        self.assertEqual(self.period.status, 'REVIEW')
        res = self.client.post(reverse('payroll-period-approve', args=[self.period.id]))
        self.assertEqual(res.status_code, 200)
        self.period.refresh_from_db()
        self.assertEqual(self.period.status, 'APPROVED')

class PayrollEligibilityTests(TestCase):
    """Eligibility: only employees with an effective salary structure get payroll."""

    def setUp(self):
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
        )
        self.period = make_month_period(6)
        make_tax_config()

    def test_employee_with_structure_included(self):
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=4000000,
        )
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertEqual(payroll.basic_salary, 4000000)

    def test_employee_without_structure_excluded(self):
        calculate_period(self.period)
        self.assertFalse(Payroll.objects.filter(period=self.period).exists())

    def test_expired_structure_excluded(self):
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1),
            effective_to=date(2026, 5, 31), basic_salary=4000000,
        )
        calculate_period(self.period)
        self.assertFalse(Payroll.objects.filter(period=self.period).exists())

    def test_future_structure_excluded(self):
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 7, 1), basic_salary=4000000,
        )
        calculate_period(self.period)
        self.assertFalse(Payroll.objects.filter(period=self.period).exists())

    def test_inactive_employee_excluded(self):
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=4000000,
        )
        self.emp.employment_status = 'INACTIVE'
        self.emp.save()
        calculate_period(self.period)
        self.assertFalse(Payroll.objects.filter(period=self.period).exists())

    def test_effective_date_picks_correct_salary(self):
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1),
            effective_to=date(2026, 6, 30), basic_salary=4000000,
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 7, 1), basic_salary=6000000,
        )
        calculate_period(self.period)
        payroll = Payroll.objects.get(period=self.period, employee=self.emp)
        self.assertEqual(payroll.basic_salary, 4000000)  # June covered by old structure

    def test_eligibility_endpoint_counts_not_ready(self):
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=4000000,
        )
        Employee.objects.create(
            employee_id='E002', full_name='Jane', employment_status='ACTIVE',
        )
        Employee.objects.create(
            employee_id='E003', full_name='Bob', employment_status='INACTIVE',
        )
        self.client.force_login(make_user('HR_LEAD', 'lead@test.com'))
        res = self.client.get(reverse('payroll-period-eligibility', args=[self.period.id]))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['ready_count'], 1)
        self.assertEqual(data['not_ready_count'], 1)
        self.assertEqual(data['not_ready'][0]['full_name'], 'Jane')


class EmployeeSelfServicePayslipTests(TestCase):
    """Employee self-service: /payrolls/my-payslips/ + own-slip payslip access."""

    def setUp(self):
        make_tax_config(rate='1', threshold='0')
        self.emp = Employee.objects.create(
            employee_id='E001', full_name='John', employment_status='ACTIVE',
            bank_account_name='BCA', bank_account_number='1234567890',
        )
        SalaryStructure.objects.create(
            employee=self.emp, effective_from=date(2026, 1, 1), basic_salary=5000000,
        )
        self.other = Employee.objects.create(
            employee_id='E002', full_name='Jane', employment_status='ACTIVE',
            bank_account_name='BCA', bank_account_number='9876543210',
        )
        SalaryStructure.objects.create(
            employee=self.other, effective_from=date(2026, 1, 1), basic_salary=4000000,
        )
        self.paid_period = make_month_period(6)
        calculate_period(self.paid_period)
        self.draft_period = make_month_period(7)
        calculate_period(self.draft_period)
        self.paid_period.status = PayrollPeriod.Status.CALCULATED
        self.paid_period.save(update_fields=['status'])
        for target in (PayrollPeriod.Status.REVIEW, PayrollPeriod.Status.APPROVED,
                       PayrollPeriod.Status.PAID):
            self.paid_period.status = target
            self.paid_period.save(update_fields=['status'])
        self.payroll = Payroll.objects.get(period=self.paid_period, employee=self.emp)
        self.other_payroll = Payroll.objects.get(period=self.paid_period, employee=self.other)

    def _login_employee(self, employee):
        user = make_user('EMPLOYEE', f'{employee.employee_id.lower()}@test.com')
        employee.user = user
        employee.save(update_fields=['user'])
        self.client.force_login(user)
        return user

    def test_my_payslips_lists_own_paid_only(self):
        self._login_employee(self.emp)
        res = self.client.get(reverse('payroll-my-payslips'))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['id'], self.payroll.id)
        self.assertEqual(data[0]['period_status'], 'PAID')
        self.assertIn('period_label', data[0])

    def test_my_payslips_excludes_other_employees(self):
        self._login_employee(self.other)
        res = self.client.get(reverse('payroll-my-payslips'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual([r['id'] for r in res.json()], [self.other_payroll.id])

    def test_my_payslips_unauthenticated_denied(self):
        res = self.client.get(reverse('payroll-my-payslips'))
        self.assertEqual(res.status_code, 403)

    def test_my_payslips_user_without_employee_record(self):
        self.client.force_login(make_user('EMPLOYEE', 'noemp@test.com'))
        res = self.client.get(reverse('payroll-my-payslips'))
        self.assertEqual(res.status_code, 404)

    def test_employee_downloads_own_payslip(self):
        self._login_employee(self.emp)
        res = self.client.get(reverse('payroll-payslip', args=[self.payroll.id]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'application/pdf')

    def test_employee_cannot_download_other_payslip(self):
        self._login_employee(self.emp)
        res = self.client.get(reverse('payroll-payslip', args=[self.other_payroll.id]))
        # Rejected: 404 (outside self-scoped queryset) — never leaks the slip.
        self.assertIn(res.status_code, (403, 404))

    def test_employee_payslip_blocked_on_draft_period(self):
        self._login_employee(self.emp)
        draft_payroll = Payroll.objects.get(period=self.draft_period, employee=self.emp)
        res = self.client.get(reverse('payroll-payslip', args=[draft_payroll.id]))
        # Own employee but period not PAID/LOCKED -> rejected by the PDF guard.
        self.assertEqual(res.status_code, 400)

    def test_hr_lead_payslip_access(self):
        """HR_LEAD (payroll admin) can download any payslip; other roles without
        ownership (HR_STAFF, GM) are denied."""
        self.client.force_login(make_user('HR_LEAD', 'lead@test.com'))
        res = self.client.get(reverse('payroll-payslip', args=[self.other_payroll.id]))
        self.assertEqual(res.status_code, 200)
        self.client.force_login(make_user('HR_STAFF', 'hr@test.com'))
        res = self.client.get(reverse('payroll-payslip', args=[self.other_payroll.id]))
        self.assertEqual(res.status_code, 403)
        self.client.force_login(make_user('GENERAL_MANAGER', 'gm@test.com'))
        res = self.client.get(reverse('payroll-payslip', args=[self.other_payroll.id]))
        self.assertEqual(res.status_code, 403)
