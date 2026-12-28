"""Leave workflow helpers — balance accounting and in-app notifications."""
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import LeaveBalance, LeaveNotification, LeaveQuotaAdjustment, LeaveRequestDate, LeaveType

HALF_DAY = Decimal('0.5')


ANNUAL_CODE = 'ANNUAL'

# "Cuti Tanpa Gaji" is discontinued: never offered nor accepted for NEW
# requests. Rows are deactivated (migration 0006 + seed), not deleted, so
# historical requests, balances, payroll unpaid-leave and reports stay intact.
DISCONTINUED_LEAVE_CODES = {'UNPAID'}
DISCONTINUED_LEAVE_NAMES = {'cuti tanpa gaji', 'cuti tidak berbayar'}

MONTHS_ID = ['Jan', 'Feb', 'Mar', 'Apr', 'Mei', 'Jun', 'Jul', 'Agu', 'Sep', 'Okt', 'Nov', 'Des']


def is_discontinued_leave_type(leave_type):
    return (
        (leave_type.code or '').upper() in DISCONTINUED_LEAVE_CODES
        or (leave_type.name or '').strip().lower() in DISCONTINUED_LEAVE_NAMES
    )


def supports_half_day(leave_type):
    """Cuti Tahunan always; types deducting its quota when HR enables it."""
    if (leave_type.code or '').upper() == ANNUAL_CODE:
        return True
    return bool(leave_type.allow_half_day and leave_type.deducts_from_id)


def format_days(value):
    """Indonesian decimal label: 2.5 -> '2,5', 3.0 -> '3'."""
    value = Decimal(str(value or 0))
    text = f'{value.normalize():f}' if value != value.to_integral() else str(int(value))
    return text.replace('.', ',')


HALF_SESSION_SHORT = {'MORNING': 'pagi', 'AFTERNOON': 'sore'}


def format_leave_dates(dates, half_days=(), sessions=None):
    """Human label for actual leave dates, e.g. '01 Sep, 02 Sep, 05 Sep 2026'.

    Half days are marked '(½)', or '(½ pagi)' / '(½ sore)' when `sessions`
    ({date: MORNING/AFTERNOON}) names the half. Runs of 3+ consecutive
    FULL days are compressed ('01-05 Sep') so long legacy ranges (maternity)
    stay readable; the year is printed once per year group.
    """
    from datetime import timedelta

    half_days = set(half_days)
    sessions = sessions or {}
    dates = sorted(set(dates))
    if not dates:
        return '-'
    runs = []
    for d in dates:
        if runs and d - runs[-1][-1] == timedelta(days=1) and d not in half_days and runs[-1][-1] not in half_days:
            runs[-1].append(d)
        else:
            runs.append([d])

    def day(d):
        label = f'{d.day:02d} {MONTHS_ID[d.month - 1]}'
        if d not in half_days:
            return label
        session = HALF_SESSION_SHORT.get(sessions.get(d))
        return f'{label} (½ {session})' if session else f'{label} (½)'

    parts = []
    for run in runs:
        if len(run) >= 3:
            first, last = run[0], run[-1]
            if first.month == last.month and first.year == last.year:
                parts.append((last.year, f'{first.day:02d}-{day(last)}'))
            else:
                parts.append((last.year, f'{day(first)}-{day(last)}'))
        else:
            parts.extend((d.year, day(d)) for d in run)
    out = []
    for i, (year, label) in enumerate(parts):
        last_of_year = i == len(parts) - 1 or parts[i + 1][0] != year
        out.append(f'{label} {year}' if last_of_year else label)
    return ', '.join(out)
CARRY_FORWARD_MAX = 1
BASIC_QUOTA = 12


def _eligible_date(join_date):
    """Eligibility date = join_date + exactly 3 calendar months (day-precision).

    Join 15 Des 2025 -> eligible 15 Mar 2026. Uses a safe month-add that
    clamps day overflow (e.g. 31 Aug + 3 months -> 30 Nov).
    """
    month_index = join_date.month - 1 + 3
    year = join_date.year + month_index // 12
    month = month_index % 12 + 1
    # Clamp day to the last day of the target month.
    if month == 12:
        last_day = 31
    else:
        last_day = (date(year, month + 1, 1) - date(year, month, 1)).days
    return date(year, month, min(join_date.day, last_day))


def _add_months(d, n):
    """Add n calendar months to a date, clamping the day to the target month end."""
    month_index = d.month - 1 + n
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    if month == 12:
        last_day = 31
    else:
        last_day = (date(year, month + 1, 1) - date(year, month, 1)).days
    return date(year, month, min(d.day, last_day))


def _inclusive_months(start, end):
    """Whole months covered by [start, end] (1-indexed months of service).

    Counts complete month boundaries from `start` fully contained in `end`:
    1 Aug..31 Dec -> 5; 1 Jan..30 Jun -> 6; 15 Des..5 Mar -> 2 (whole Dec..Feb).
    """
    if end < start:
        return 0
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day >= start.day:
        months += 1
    return max(months, 0)


def _effective_end(employee, year):
    """Effective employment end for `year`: contract end if the (current or
    last) contract ends within the year, else Dec 31 of the year."""
    from apps.personnel.models import EmployeeContract

    end_of_year = date(year, 12, 31)
    contract = (
        EmployeeContract.objects.filter(employee=employee, start_date__lte=end_of_year)
        .order_by('-start_date')
        .first()
    )
    if contract:
        end = contract.end_date or contract.termination_date
        if end is not None and date(year, 1, 1) <= end <= end_of_year:
            return end
    return end_of_year


def _cumulative_service_months(employee, up_to=None):
    """Total months worked across ALL contracts (join_date -> up_to, default today).

    Uses join_date as the authoritative start of employment, so gaps between
    consecutive PKWTs do not reduce the accumulation.
    """
    if up_to is None:
        up_to = timezone.localdate()
    if employee.join_date is None:
        return 0
    return _inclusive_months(employee.join_date, up_to)


def compute_annual_quota(employee, year):
    """Centralized Cuti Tahunan quota computation for `employee` in `year`.

    Policy:
      1. Eligible after exactly 3 months since join_date (day-precision).
      2. First-year quota = months from the eligibility month through December
         (or through the contract end month if the contract ends earlier),
         1 month = 1 day.
      3. Subsequent years = duration of the contract active in that year,
         1 month = 1 day; if cumulative service across all contracts since
         join >= 12 months, the basic quota is 12 days (never less for the
         months reason alone).
      4. Carry-forward (max 3 days) is added by `get_balance`, not here.

    Returns 0 before eligibility. None-cutoff: employees with no join_date
    get the flat basic quota (legacy behavior, e.g. seeded admin records).
    """
    if employee.join_date is None:
        return BASIC_QUOTA

    join = employee.join_date
    eligible = _eligible_date(join)
    if eligible.year > year:
        return 0  # not yet eligible

    effective_end = _effective_end(employee, year)
    start_of_year = max(date(year, 1, 1), eligible)
    if effective_end < start_of_year:
        return 0

    # First eligible year: eligible month..December (or contract end) x 1 day.
    if eligible.year == year:
        months = _inclusive_months(start_of_year, effective_end)
        return min(months, BASIC_QUOTA)

    # Later years: quota = duration of the contract active in this year,
    # clipped to the year (and to the eligibility date for late-year hires
    # whose eligibility falls into this year), 1 month = 1 day.
    from apps.personnel.models import EmployeeContract

    contract = (
        EmployeeContract.objects.filter(employee=employee, start_date__lte=effective_end)
        .order_by('-start_date')
        .first()
    )
    if contract:
        c_start = max(contract.start_date, start_of_year)
        c_end = effective_end
        if contract.end_date or contract.termination_date:
            c_end = min(c_end, contract.end_date or contract.termination_date)
        months = _inclusive_months(c_start, c_end) if c_end >= c_start else 0
    else:
        months = _inclusive_months(start_of_year, effective_end)

    # Cumulative service across all contracts >= 12 months -> basic 12.
    if _cumulative_service_months(employee, effective_end) >= 12:
        return BASIC_QUOTA

    return max(min(months, BASIC_QUOTA), 0)


def compute_total_days(start_date, end_date):
    """Inclusive day count between two dates (min 1)."""
    if end_date < start_date:
        return 0
    return (end_date - start_date).days + 1


def base_quota(employee, leave_type, year):
    """Quota for the year before carry-forward (policy 3.2 / 3.3)."""
    if leave_type.code == ANNUAL_CODE:
        return Decimal(compute_annual_quota(employee, year))
    return Decimal(leave_type.default_quota)


def carry_forward(employee, leave_type, year):
    """Days carried from year-1 (policy 3.4): MIN(unused, carry_forward_max).

    Transition: when the system holds no balance for year-1 (HRIS started in
    2026, so 2025 usage was never recorded), the previous year's quota is
    assumed unused -> MIN(previous quota, cap). Employees with no previous
    quota (e.g. hired Oct-Dec 2025, first eligible in 2026) carry nothing.
    """
    cap = Decimal(leave_type.carry_forward_max or 0)
    if not cap:
        return Decimal('0')
    prev = LeaveBalance.objects.filter(employee=employee, leave_type=leave_type, year=year - 1).first()
    if prev is not None:
        return min(max(prev.remaining_days, Decimal('0')), cap)
    if leave_type.code == ANNUAL_CODE:
        return min(Decimal(compute_annual_quota(employee, year - 1)), cap)
    return Decimal('0')


def computed_allocation(employee, leave_type, year):
    """Allocation the policy gives today: base quota + carry-forward."""
    return base_quota(employee, leave_type, year) + carry_forward(employee, leave_type, year)


def get_balance(employee, leave_type, year):
    """Fetch or lazily create the balance row for an employee/type/year.

    For Cuti Tahunan the allocation follows the centralized quota policy
    (`compute_annual_quota`): eligibility after 3 months, first-year proration
    to December/contract end, contract-duration quota later, basic 12 once
    cumulative service >= 12 months; plus carry-forward (`carry_forward`).

    The allocation is computed on first creation only; an existing row is
    never silently overwritten (see `recompute_allocation` / the
    `recompute_leave_quota` command to re-sync after data changes).
    """
    existing = LeaveBalance.objects.filter(employee=employee, leave_type=leave_type, year=year).first()
    if existing is not None:
        return existing  # allocation only matters on creation (several queries saved)
    allocated = computed_allocation(employee, leave_type, year)
    balance, _ = LeaveBalance.objects.get_or_create(
        employee=employee,
        leave_type=leave_type,
        year=year,
        defaults={'allocated_days': allocated, 'used_days': 0, 'remaining_days': allocated},
    )
    return balance


@transaction.atomic
def recompute_allocation(employee, leave_type, year, dry_run=False):
    """Re-sync a balance's allocation with the current policy/data.

    Only `allocated_days` changes; usage and HR adjustments are kept, so
    remaining = new allocation + adjustment - used. Returns (before, after).
    """
    balance = get_balance(employee, leave_type, year)
    balance = LeaveBalance.objects.select_for_update().get(pk=balance.pk)
    before = balance.allocated_days
    after = computed_allocation(employee, leave_type, year)
    if not dry_run and after != before:
        balance.allocated_days = after
        balance.recompute()
        balance.save(update_fields=['allocated_days', 'remaining_days'])
    return before, after


def tracks_quota(leave_type):
    """Types with a quota balance (Cuti Tahunan or a configured default quota)."""
    return (leave_type.code or '').upper() == ANNUAL_CODE or leave_type.default_quota > 0


@transaction.atomic
def apply_quota_adjustment(employee, leave_type, year, amount, reason, user=None):
    """Record an HR quota adjustment and mirror it on the balance row.

    Base quota (allocated_days) is untouched; adjustment_days carries the
    running sum so Balance = quota + adjustment - usage everywhere.
    """
    balance = get_balance(employee, leave_type, year)
    balance = LeaveBalance.objects.select_for_update().get(pk=balance.pk)
    adjustment = LeaveQuotaAdjustment.objects.create(
        employee=employee, leave_type=leave_type, year=year,
        amount=amount, reason=reason, created_by=user,
    )
    balance.adjustment_days += amount
    balance.recompute()
    balance.save(update_fields=['adjustment_days', 'remaining_days'])
    return adjustment, balance


def balance_summary(employee, today=None, year=None):
    """Remaining quota "per hari ini" for each quota-tracked type.

    Uses the quota engine (get_balance -> compute_annual_quota + carry
    forward), HR adjustments and approved usage; pending requests are
    reported separately (not yet deducted). Works for employees without
    any leave history: the balance row is computed on first access.
    `year` defaults to the current year (HR may look at another year).
    """
    return balance_summaries([employee], today=today, year=year)[employee.id]


def balance_summaries(employees, today=None, year=None):
    """`balance_summary` for many employees with a fixed number of queries.

    Quota types, existing balance rows and pending requests are fetched once
    for the whole batch (HR quota list: 10 employees/page). Only balances that
    do not exist yet go through the quota engine (first visit). Returns
    {employee_id: rows}.
    """
    from .models import LeaveRequest

    today = today or timezone.localdate()
    year = year or today.year
    employees = list(employees)
    emp_ids = [e.id for e in employees]
    quota_types = [t for t in LeaveType.objects.filter(is_active=True).order_by('name') if tracks_quota(t)]
    existing = {
        (b.employee_id, b.leave_type_id): b
        for b in LeaveBalance.objects.filter(
            employee_id__in=emp_ids, year=year, leave_type__in=quota_types,
        )
    }
    pending_by_emp = {}
    for lr in LeaveRequest.objects.filter(
        employee_id__in=emp_ids, status='PENDING', start_date__year=year,
    ).select_related('leave_type'):
        pending_by_emp.setdefault(lr.employee_id, []).append(lr)

    result = {}
    for employee in employees:
        result[employee.id] = _summary_rows(
            employee, year, today, quota_types, existing, pending_by_emp.get(employee.id, []),
        )
    return result


def _summary_rows(employee, year, today, quota_types, existing, pending_requests):
    rows = []
    for leave_type in quota_types:
        balance = existing.get((employee.id, leave_type.id)) or get_balance(employee, leave_type, year)
        pending = sum(
            (lr.total_days for lr in pending_requests
             if (lr.leave_type.deducts_from_id or lr.leave_type_id) == leave_type.id),
            Decimal('0'),
        )
        rows.append({
            'leave_type': leave_type.id,
            'leave_type_name': leave_type.name,
            'leave_type_code': leave_type.code,
            'year': year,
            'as_of': today.isoformat(),
            'allocated_days': balance.allocated_days,
            'adjustment_days': balance.adjustment_days,
            'used_days': balance.used_days,
            'remaining_days': balance.remaining_days,
            'pending_days': pending,
        })
    return rows


@transaction.atomic
def apply_approval_deduction(leave_request):
    """Deduct quota exactly once when a request becomes APPROVED.

    Idempotent via `balance_deducted` flag: re-processing never double-counts.
    Types with `deducts_from` (e.g. Cuti Berobat) deduct from that target
    type's balance (Cuti Tahunan).
    """
    if leave_request.balance_deducted:
        return get_balance(leave_request.employee, leave_request.leave_type, leave_request.start_date.year)
    target_type = leave_request.leave_type.deducts_from or leave_request.leave_type
    balance = get_balance(leave_request.employee, target_type, leave_request.start_date.year)
    balance.refresh_from_db()
    if not balance.is_limited:
        # Unlimited quota types skip deduction entirely.
        leave_request.balance_deducted = True
        leave_request.save(update_fields=['balance_deducted', 'updated_at'])
        return balance
    balance.used_days += leave_request.total_days
    balance.recompute()
    balance.save(update_fields=['used_days', 'remaining_days'])
    leave_request.balance_deducted = True
    leave_request.deducted_type = target_type
    leave_request.save(update_fields=['balance_deducted', 'deducted_type', 'updated_at'])
    return balance


def notify(recipient, leave_request, message):
    """Create an in-app notification record (no external integration)."""
    if recipient is None:
        return None
    return LeaveNotification.objects.create(
        recipient=recipient,
        leave_request=leave_request,
        message=message,
    )
