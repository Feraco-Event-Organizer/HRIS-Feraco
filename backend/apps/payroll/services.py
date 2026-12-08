import calendar
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from apps.personnel.models import Employee
from apps.reimbursement.models import Reimbursement

from . import tax as tax_mod
from .models import (
    EmployeeTaxProfile,
    Payroll,
    PayrollComponent,
    PayrollItem,
    PayrollPeriod,
    SalaryStructure,
)

ZERO = Decimal('0')


def _effective_structure(employee, on_date):
    """SalaryStructure covering `on_date` (None end = open-ended)."""
    return SalaryStructure.objects.filter(
        employee=employee,
        is_active=True,
        effective_from__lte=on_date,
    ).filter(
        Q(effective_to__isnull=True) | Q(effective_to__gte=on_date),
    ).order_by('-effective_from').first()


def _approved_reimbursements(employee, period_start, period_end):
    """APPROVED reimbursements whose transaction date falls in the period."""
    qs = Reimbursement.objects.filter(
        employee=employee,
        status='APPROVED',
        transaction_date__gte=period_start,
        transaction_date__lte=period_end,
    ).select_related('category')
    out = []
    for r in qs:
        out.append({
            'code': f'REIMBURSEMENT_{r.category.code}',
            'name': f'Reimbursement {r.category.name}',
            'category': PayrollComponent.Category.EARNING_VARIABLE,
            'amount': r.approved_amount if r.approved_amount is not None else r.amount,
            'source': PayrollItem.Source.SYSTEM,
            'description': f'Reimbursement disetujui #{r.id}',
        })
    return out


def _component_available(code):
    return PayrollComponent.objects.filter(code=code, is_active=True).first()


def _employment_window(employee, period_start, period_end):
    """Clamp (start, end) of paid employment within the period.

    Join date prorates the first month. End of employment comes from
    EmployeeContract.termination_date (latest TERMINATED contract) when the
    employee is INACTIVE; INACTIVE without a termination date is not payable.
    Returns None when the employee has no payable window in the period.
    """
    start = period_start
    if employee.join_date and employee.join_date > period_start:
        start = employee.join_date

    end = period_end
    if employee.employment_status != 'ACTIVE':
        term_dates = [
            c.termination_date for c in employee.contracts.filter(
                status='TERMINATED', termination_date__isnull=False,
            )
        ]
        if not term_dates:
            return None
        term_date = max(term_dates)
        if term_date < period_start:
            return None  # employment already ended before this period
        end = min(term_date, period_end)
    if start > end:
        return None
    return start, end


def _pro_rata_factor(window, period_start, period_end):
    """Paid calendar days / days in month, capped at 1 (PRD Section 5 example)."""
    start, end = window
    if start == period_start and end == period_end:
        return Decimal('1')
    paid_days = Decimal((end - start).days + 1)
    if paid_days <= 0:
        return ZERO
    days_in_month = Decimal(calendar.monthrange(period_end.year, period_end.month)[1])
    return min(paid_days / days_in_month, Decimal('1'))


def _reduces_tax_base(item):
    """Company rule (HR, Dec 2026): manual deductions (kasbon etc.) are taken
    off the month's total before PPh 21. A manual PPh21 line is the tax itself."""
    return (
        item.source == PayrollItem.Source.MANUAL
        and item.category == PayrollComponent.Category.DEDUCTION
        and item.component_code != 'PPh21'
    )


def _annual_taxable_earnings(employee, year, current_period, current_gross,
                             current_pro_rata):
    """PPh 21 taxable gross for the full tax year + months worked (3b).

    Per calculated period of `year` (excluding the December period currently
    being recalculated): basic salary (stored on the Payroll row, not as an
    item) plus every SYSTEM/MANUAL taxable earning item (fixed/variable), so
    commissions and event fees count just like in the monthly TER base, less
    the manual deductions (see _reduces_tax_base), never below 0 per month.
    Reimbursements stay excluded (code prefix / is_taxable=False).

    months_worked counts paid employment fractions of a month (pro-rata
    factor) per calculated period, for the biaya jabatan per-month cap.

    Ordering note: months must be calculated in order (December last) —
    uncalculated months are simply missing from the annual base.
    """
    payrolls = Payroll.objects.filter(
        period__period_year=year,
        employee=employee,
    ).exclude(
        period=current_period,
    ).select_related('period').prefetch_related('items')
    gross_year = ZERO
    months_worked = ZERO
    for payroll in payrolls:
        month_total = payroll.basic_salary
        for it in payroll.items.all():
            if _reduces_tax_base(it):
                month_total -= it.amount
                continue
            if it.source not in (PayrollItem.Source.SYSTEM, PayrollItem.Source.MANUAL):
                continue
            if it.component_code == 'BASIC':
                continue  # basic_salary already added from the Payroll row
            if it.category not in (
                PayrollComponent.Category.EARNING_FIXED,
                PayrollComponent.Category.EARNING_VARIABLE,
            ):
                continue
            comp = it.payroll_component
            if comp is not None and not comp.is_taxable:
                continue
            if comp is None and not tax_mod.is_taxable_code(it.component_code):
                continue
            month_total += it.amount
        gross_year += max(month_total, ZERO)
        months_worked += payroll.pro_rata_factor
    # The current (December) month contributes its own taxable earnings and
    # its pro-rata factor to the annual figures.
    gross_year += current_gross
    months_worked += current_pro_rata
    return gross_year, months_worked


def _month_pph_items_sum(employee, year, months):
    """Sum of SYSTEM PPh21 item amounts for the given months (December true-up)."""
    total = ZERO
    qs = PayrollItem.objects.filter(
        payroll__period__period_year=year,
        payroll__period__period_month__in=months,
        payroll__employee=employee,
        component_code='PPh21',
        source=PayrollItem.Source.SYSTEM,
    )
    for it in qs:
        total += it.amount
    return total


def _summarize(employee, period, structure, config, tax_profile):
    """Build items dict + totals for one employee (no DB writes)."""
    period_start, period_end = period.period_start, period.period_end
    window = _employment_window(employee, period_start, period_end)
    if window is None:
        return None
    pro_rata = _pro_rata_factor(window, period_start, period_end)

    basic_full = structure.basic_salary if structure else ZERO
    basic = (basic_full * pro_rata).quantize(Decimal('1'))

    # Gaji Pokok as a SYSTEM line item so review/payslip show it. The amount
    # mirrors the pro-rated basic_salary; excluded from the annual true-up sum
    # (basic_salary is added from the Payroll row there).
    earning_items = []
    if basic > 0:
        earning_items.append({
            'code': 'BASIC', 'name': 'Gaji Pokok',
            'category': PayrollComponent.Category.EARNING_FIXED,
            'amount': basic,
            'source': PayrollItem.Source.SYSTEM,
            'description': f'Gaji Pokok (pro-rata {pro_rata})' if pro_rata < 1 else 'Gaji Pokok',
        })

    fixed_total = ZERO
    fixed_items = []
    if structure:
        for comp in structure.components or []:
            comp_obj = PayrollComponent.objects.filter(
                code=comp.get('code'),
                category=PayrollComponent.Category.EARNING_FIXED,
            ).first()
            if not comp_obj:
                continue
            amount = Decimal(str(comp.get('amount') or 0))
            fixed_total += amount
            fixed_items.append({
                'code': comp_obj.code, 'name': comp_obj.name,
                'category': comp_obj.category, 'amount': amount,
                'source': PayrollItem.Source.SYSTEM,
                'description': 'Dari salary structure',
                'is_taxable': comp_obj.is_taxable,
            })

    # Re-read manual items from DB (persisted across recalcs).
    manual_items = []
    variable_total = ZERO
    deduction_total = ZERO
    pre_tax_deduction = ZERO
    for it in PayrollItem.objects.filter(
        payroll__period=period, payroll__employee=employee,
        source=PayrollItem.Source.MANUAL,
    ):
        if it.category == PayrollComponent.Category.DEDUCTION:
            deduction_total += it.amount
            if _reduces_tax_base(it):
                pre_tax_deduction += it.amount
        else:
            variable_total += it.amount
        manual_items.append({
            'code': it.component_code, 'name': it.component_name,
            'category': it.category, 'amount': it.amount,
            'source': PayrollItem.Source.MANUAL,
            'description': it.description,
        })

    reimb_items = []
    reimb_total = ZERO
    for item in _approved_reimbursements(employee, period_start, period_end):
        amount = Decimal(str(item['amount']))
        reimb_total += amount
        reimb_items.append(item)

    gross = basic + fixed_total + variable_total + reimb_total
    net = gross - deduction_total

    # --- PPh 21: TER monthly (Jan-Nov), annual true-up in December (3b) ---
    pph = ZERO
    ter_category = ''
    ptkp_status = tax_profile.ptkp_status if tax_profile else 'TK/0'
    pph_prior = ZERO
    pph_annual = ZERO
    # Final period = December, or the last month the employee is paid in the
    # year (mid-year termination → PMK 168/2023 "masa pajak terakhir").
    is_final_period = (
        period.period_month == 12 or window[1] < period.period_end
    )
    if gross > 0 and pro_rata > 0:
        # Taxable base excludes is_taxable=False components (PRD 4.2 "Kena Pajak?").
        taxable_fixed = sum(
            (it['amount'] for it in fixed_items if it.get('is_taxable', True)), ZERO,
        )
        taxable_earnings = max(basic + taxable_fixed + variable_total - pre_tax_deduction, ZERO)
        if is_final_period:
            # Tahap 3b: final month = annual progressive true-up (Pasal 17)
            # minus the PPh 21 actually withheld in prior months of the year.
            # Reimbursements are excluded from gross_year (not PPh 21 taxable
            # income) via is_taxable=False.
            prior = _month_pph_items_sum(
                employee, period.period_year, range(1, period.period_month),
            )
            pph_prior = prior
            gross_year, months_worked = _annual_taxable_earnings(
                employee, period.period_year, period, taxable_earnings, pro_rata,
            )
            pph, pph_annual, _pkp, _bj = tax_mod.compute_december_trueup(
                config, ptkp_status, gross_year, prior,
                months_worked=months_worked,
            )
            ter_category = tax_mod.ter_category_for(ptkp_status)
        else:
            pph, ter_category, _rate = tax_mod.compute_monthly_pph21(
                config, ptkp_status, taxable_earnings,
            )

    pph_item = None
    if pph > 0:
        if is_final_period:
            description = (
                f'PPh 21 true-up: setahun {pph_annual} - dipotong sebelumnya '
                f'{pph_prior} (TER {ter_category}, {ptkp_status})'
            )
        else:
            description = f'PPh 21 TER {ter_category} ({ptkp_status})'
        pph_item = {
            'code': 'PPh21',
            'name': 'Potongan Pajak (PPh 21)',
            'category': PayrollComponent.Category.DEDUCTION,
            'amount': pph,
            'source': PayrollItem.Source.SYSTEM,
            'description': description,
        }
        deduction_total += pph
        net = net - pph

    # DTP (PRD 6.2): THP <= threshold -> PPh printed but NOT taken from transfer.
    transfer_amount = net
    is_dtp = False
    if pph > 0 and net <= config.dtp_threshold:
        is_dtp = True
        transfer_amount = net + pph

    return {
        'basic_salary': basic,
        'total_fixed_earning': fixed_total,
        'total_variable_earning': variable_total,
        'total_deduction': deduction_total,
        'reimbursement_total': reimb_total,
        'gross_salary': gross,
        'net_salary': net,
        'pro_rata_factor': pro_rata,
        'unpaid_leave_days': 0,  # Reset the legacy payroll field on recalculation.
        'ptkp_status_snapshot': ptkp_status,
        'ter_category_snapshot': ter_category,
        'pph_prior_months': pph_prior,
        'pph_annual': pph_annual,
        'is_dtp': is_dtp,
        'transfer_amount': transfer_amount,
        'items': earning_items + fixed_items + manual_items + reimb_items
        + ([pph_item] if pph_item else []),
    }


def refresh_payroll_totals(payroll):
    """Recalc totals after HR edits manual items.

    Stored deductions are included in total_deduction. The DTP transfer split
    uses the stored is_dtp flag. A full calculation rebuilds SYSTEM deductions.
    """
    variable_total = ZERO
    manual_deduction = ZERO
    system_deduction = ZERO
    pph_system = ZERO
    for it in payroll.items.all():
        if it.category != PayrollComponent.Category.DEDUCTION:
            # Imported variable earnings (komisi, tunjangan) count like manual
            # ones; imported Gaji Pokok lives in basic_salary already.
            if it.source == PayrollItem.Source.MANUAL or (
                it.source == PayrollItem.Source.IMPORT
                and it.category == PayrollComponent.Category.EARNING_VARIABLE
            ):
                variable_total += it.amount
            continue
        if it.source == PayrollItem.Source.MANUAL:
            manual_deduction += it.amount
        else:
            system_deduction += it.amount
            if it.component_code == 'PPh21':
                pph_system += it.amount
    payroll.total_variable_earning = variable_total
    payroll.total_deduction = manual_deduction + system_deduction
    payroll.gross_salary = (
        payroll.basic_salary
        + payroll.total_fixed_earning
        + variable_total
        + payroll.reimbursement_total
    )
    payroll.net_salary = payroll.gross_salary - payroll.total_deduction
    if payroll.is_dtp:
        payroll.transfer_amount = payroll.net_salary + pph_system
    else:
        payroll.transfer_amount = payroll.net_salary
    payroll.save()
    return payroll


def _eligible_employees(period):
    """Employees eligible for payroll in this period.

    Eligible = payable window in the period (ACTIVE, or INACTIVE with a
    TERMINATED contract ending inside/after the period) AND a salary
    structure whose effective window covers the period start. Employees
    without a valid structure are excluded (no Rp0 rows) — see
    payroll_eligibility() for the not-ready list.
    """
    return [
        emp for emp in _payable_employees(period)
        if _effective_structure(emp, period.period_start) is not None
    ]


def _payable_employees(period):
    """Employees with a payable employment window in the period."""
    return [
        emp for emp in Employee.objects.filter(
            Q(employment_status='ACTIVE')
            | Q(
                contracts__status='TERMINATED',
                contracts__termination_date__gte=period.period_start,
            )
        ).distinct()
        if _employment_window(emp, period.period_start, period.period_end) is not None
    ]


def payroll_eligibility(period):
    """Split employees into ready / not-ready for this period.

    Returns dict with `ready` (payable + has effective structure) and
    `not_ready` (payable but missing structure) employee lists.
    """
    ready, not_ready = [], []
    for emp in _payable_employees(period):
        if _effective_structure(emp, period.period_start) is not None:
            ready.append(emp)
        else:
            not_ready.append(emp)
    return {'ready': ready, 'not_ready': not_ready}


def calculate_period(period):
    """(Re)calculate all payrolls for a period from DRAFT.

    Preserves MANUAL items across recalculation.
    """
    if period.status != PayrollPeriod.Status.DRAFT:
        raise ValidationError('Hanya periode status DRAFT yang dapat dihitung ulang.')
    if period.source == PayrollPeriod.Source.IMPORT:
        raise ValidationError('Periode ini berasal dari impor Excel; gunakan impor ulang, bukan Hitung.')
    return _run_calculation(period)


RECALC_ALLOWED_STATUSES = (
    PayrollPeriod.Status.CALCULATED,
    PayrollPeriod.Status.REVIEW,
)


def recalculate_period(period):
    """Sync recalculation for CALCULATED/REVIEW periods.

    Same engine as calculate_period (eligibility, no duplicates, MANUAL items
    preserved, SYSTEM items rebuilt) but allowed after first calculation so
    late-joining employees and updated contracts/structures are picked up.
    Status is unchanged; idempotent — repeated runs converge to the same data.
    """
    if period.status not in RECALC_ALLOWED_STATUSES:
        raise ValidationError(
            'Recalculate hanya untuk periode CALCULATED atau REVIEW.'
        )
    if period.source == PayrollPeriod.Source.IMPORT:
        raise ValidationError('Periode ini berasal dari impor Excel; gunakan impor ulang, bukan Sync.')
    return _run_calculation(period)


def _calculate_employee(period, employee, config):
    """Run the engine for one employee: MANUAL items kept, SYSTEM items rebuilt."""
    structure = _effective_structure(employee, period.period_start)
    tax_profile = EmployeeTaxProfile.objects.filter(employee=employee).first()
    data = _summarize(employee, period, structure, config, tax_profile)
    if data is None:
        return None  # not payable in this window (e.g. ended before period)

    existing = period.payrolls.filter(employee=employee)
    if existing.exists():
        payroll = existing.first()
        for fld in ('basic_salary', 'total_fixed_earning', 'total_variable_earning',
                    'total_deduction', 'reimbursement_total', 'gross_salary', 'net_salary',
                    'pro_rata_factor', 'unpaid_leave_days', 'ptkp_status_snapshot',
                    'ter_category_snapshot', 'pph_prior_months', 'pph_annual',
                    'is_dtp', 'transfer_amount'):
            setattr(payroll, fld, data[fld])
        payroll.save()
    else:
        payroll = Payroll.objects.create(period=period, employee=employee, **{
            k: v for k, v in data.items() if k != 'items'
        })

    # Replace only SYSTEM items.
    payroll.items.filter(source=PayrollItem.Source.SYSTEM).delete()
    for item in data['items']:
        if item['source'] == PayrollItem.Source.MANUAL:
            continue  # already persisted
        PayrollItem.objects.create(
            payroll=payroll,
            payroll_component=_component_available(item['code']),
            component_name=item['name'], component_code=item['code'],
            category=item['category'], amount=item['amount'],
            source=item['source'], description=item.get('description', ''),
        )
    return payroll


def apply_manual_change(payroll):
    """Update a payroll after HR adds/removes a manual item.

    While the period is still being worked on (CALCULATED/REVIEW) PPh 21 is
    recomputed from the accumulated total. Imported periods keep HR's own
    PPh, and APPROVED/PAID periods keep the PPh that was already approved.
    """
    period = payroll.period
    if period.source == PayrollPeriod.Source.IMPORT or period.status not in RECALC_ALLOWED_STATUSES:
        return refresh_payroll_totals(payroll)
    if _effective_structure(payroll.employee, period.period_start) is None:
        raise ValidationError('Struktur gaji karyawan ini tidak aktif di periode ini. Perbaiki struktur gaji dulu.')
    try:
        config = tax_mod.get_active_config(period.period_year)
    except tax_mod.TaxConfigError as exc:
        raise ValidationError(str(exc))
    with transaction.atomic():
        updated = _calculate_employee(period, payroll.employee, config)
    if updated is None:
        raise ValidationError('Karyawan ini tidak memiliki masa kerja di periode ini.')
    return updated


def _run_calculation(period):
    """Shared calculation body (no status guard). See calculate_period."""
    try:
        config = tax_mod.get_active_config(period.period_year)
    except tax_mod.TaxConfigError as exc:
        raise ValidationError(str(exc))

    with transaction.atomic():
        # Eligible only: payable window + salary structure effective at period
        # start. Employees without a structure are skipped (no Rp0 rows).
        for employee in _eligible_employees(period):
            _calculate_employee(period, employee, config)
        # Drop stale rows for employees who lost eligibility (structure
        # removed/expired) between recalculations.
        period.payrolls.exclude(employee_id__in=[
            emp.id for emp in _eligible_employees(period)
        ]).delete()
    return period.payrolls.select_related('employee').all()
