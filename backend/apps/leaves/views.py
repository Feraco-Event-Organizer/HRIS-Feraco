from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.views import APIView

from apps.audit.services import log_event
from apps.personnel.permissions import _role
from apps.personnel.storage import is_configured, upload_bytes

from .models import LeaveBalance, LeaveNotification, LeaveQuotaAdjustment, LeaveRequest, LeaveRequestDate, LeaveType
from .permissions import (
    LEAVE_ADMIN_ROLES,
    IsLeaveAdmin,
    LeaveRequestPermission,
    _employee_for,
    leave_decision_error,
)
from .serializers import (
    LeaveBalanceSerializer,
    LeaveQuotaAdjustmentSerializer,
    LeaveRequestSerializer,
    LeaveTypeSerializer,
)
from .services import (
    apply_approval_deduction,
    apply_quota_adjustment,
    balance_summaries,
    balance_summary,
    get_balance,
    notify,
)


class LeaveTypeViewSet(viewsets.ModelViewSet):
    queryset = LeaveType.objects.all()
    serializer_class = LeaveTypeSerializer
    permission_classes = [IsLeaveAdmin]
    search_fields = ['name', 'code']
    filterset_fields = ['is_active', 'kind']
    pagination_class = None

    def get_queryset(self):
        qs = super().get_queryset()
        # Non-HR (submission form) only sees active types; HR manages all.
        if self.request.method in SAFE_METHODS and _role(self.request.user) not in LEAVE_ADMIN_ROLES:
            return qs.filter(is_active=True)
        return qs

    def perform_create(self, serializer):
        obj = serializer.save()
        log_event(self.request, 'create', obj=obj, description=f'Leave type {obj.code} created')

    def perform_update(self, serializer):
        obj = serializer.save()
        log_event(self.request, 'update', obj=obj, description=f'Leave type {obj.code} updated')

    def destroy(self, request, *args, **kwargs):
        """Delete a category without losing history.

        Hard delete only when the category was never used (no requests, quota
        adjustments or types deducting from it) and is not a built-in seeded
        category (the seeder would recreate it). Otherwise it is deactivated:
        hidden from the submission form, history kept, re-activatable.
        """
        from .management.commands.seed_leave_types import SEEDED_CODES

        obj = self.get_object()
        in_use = (
            obj.requests.exists()
            or obj.quota_adjustments.exists()
            or LeaveType.objects.filter(deducts_from=obj).exists()
        )
        if in_use or obj.code in SEEDED_CODES:
            if obj.is_active:
                obj.is_active = False
                obj.save(update_fields=['is_active'])
                log_event(request, 'update', obj=obj, description=f'Leave type {obj.code} deactivated (in use/built-in)')
            return Response(
                {
                    'detail': f'Kategori "{obj.name}" sudah dipakai atau bawaan sistem, jadi dinonaktifkan '
                              '(riwayat tetap tersimpan, bisa diaktifkan kembali).',
                    'deactivated': True,
                    'leave_type': LeaveTypeSerializer(obj).data,
                },
                status=status.HTTP_200_OK,
            )
        code = obj.code
        obj.delete()  # unused: balances rows (cascade) are empty/derived
        log_event(request, 'delete', obj=None, description=f'Leave type {code} deleted')
        return Response(status=status.HTTP_204_NO_CONTENT)


class LeaveBalanceViewSet(viewsets.ModelViewSet):
    queryset = LeaveBalance.objects.select_related('employee', 'leave_type').all()
    serializer_class = LeaveBalanceSerializer
    permission_classes = [IsLeaveAdmin]
    filterset_fields = ['employee', 'leave_type', 'year']
    pagination_class = None

    def get_queryset(self):
        qs = super().get_queryset()
        # Non-HR sees only their own balances (self-service).
        if _role(self.request.user) not in LEAVE_ADMIN_ROLES:
            employee = _employee_for(self.request.user)
            if employee is None:
                return qs.none()
            return qs.filter(employee_id=employee.id)
        return qs

    def perform_create(self, serializer):
        obj = serializer.save()
        log_event(self.request, 'create', obj=obj, description=f'Balance {obj.leave_type.code} for {obj.employee_id} created')

    def perform_update(self, serializer):
        obj = serializer.save()
        log_event(self.request, 'update', obj=obj, description=f'Balance {obj.leave_type.code} for {obj.employee_id} corrected')

    @action(detail=False, methods=['get'])
    def me(self, request):
        """Own remaining quota "per hari ini" (quota engine + carry forward +
        HR adjustments - approved usage; pending shown separately)."""
        employee = _employee_for(request.user)
        if employee is None:
            return Response({'detail': 'Akun tidak terhubung ke data karyawan.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(self._as_numbers(balance_summary(employee)))

    SUMMARY_PAGE_SIZE = 10

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Quota per employee/year from the quota engine — shown even when
        the employee has no leave history yet (no stored balance rows).

        Scope (read-only for non-HR):
          HR (ADMIN/HR_STAFF/HR_LEAD) and GENERAL_MANAGER -> all ACTIVE employees.
          MANAGEMENT -> only their direct reports (Reporting To = them).
          Other roles -> 403 (own quota lives at /balances/me/).

        ?employee=<id> -> that employee's rows (list), must be in scope.
        No employee   -> ACTIVE employees in scope, 10 per page (?page=, ?search=):
                         {count, page, page_size, total_pages, results:[
                          {employee, employee_name, rows:[...]}]}.
        """
        from django.core.paginator import Paginator

        from apps.personnel.models import Employee
        from apps.personnel.permissions import direct_report_ids

        role = _role(request.user)
        if role in LEAVE_ADMIN_ROLES or role == 'GENERAL_MANAGER':
            scope = Employee.objects.all()
        elif role == 'MANAGEMENT':
            scope = Employee.objects.filter(id__in=direct_report_ids(request.user))
        else:
            return Response({'detail': 'Hanya HR yang dapat melihat kuota karyawan lain.'}, status=status.HTTP_403_FORBIDDEN)

        year_param = request.query_params.get('year', '')
        year = int(year_param) if year_param.isdigit() and 2000 <= int(year_param) <= 2100 else None
        employee_id = request.query_params.get('employee', '')
        if employee_id:
            employee = scope.filter(pk=employee_id).first() if employee_id.isdigit() else None
            if employee is None:
                return Response({'employee': 'Karyawan tidak ditemukan.'}, status=status.HTTP_404_NOT_FOUND)
            return Response(self._as_numbers(balance_summary(employee, year=year)))

        employees = scope.filter(employment_status='ACTIVE').order_by('full_name', 'id')
        search = (request.query_params.get('search') or '').strip()
        if search:
            employees = employees.filter(full_name__icontains=search)
        paginator = Paginator(employees, self.SUMMARY_PAGE_SIZE)
        page_param = request.query_params.get('page', '1')
        page = paginator.get_page(int(page_param) if page_param.isdigit() else 1)
        page_employees = list(page.object_list)
        # One batch for the whole page (fixed query count, not employees x types).
        summaries = balance_summaries(page_employees, year=year)
        results = [
            {
                'employee': emp.id,
                'employee_name': emp.full_name,
                'rows': self._as_numbers(summaries[emp.id]),
            }
            for emp in page_employees
        ]
        return Response({
            'count': paginator.count,
            'page': page.number,
            'page_size': self.SUMMARY_PAGE_SIZE,
            'total_pages': paginator.num_pages,
            'results': results,
        })

    @staticmethod
    def _as_numbers(rows):
        for row in rows:
            for key in ('allocated_days', 'adjustment_days', 'used_days', 'remaining_days', 'pending_days'):
                row[key] = float(row[key])
        return rows


class LeaveQuotaAdjustmentViewSet(viewsets.ModelViewSet):
    """HR manual quota adjustments (audit trail). Create + read only:
    adjustments are immutable — corrections are new adjustments."""

    # Newest first; id breaks ties when adjustments share a timestamp.
    queryset = LeaveQuotaAdjustment.objects.select_related(
        'employee', 'leave_type', 'created_by',
    ).order_by('-created_at', '-id')
    serializer_class = LeaveQuotaAdjustmentSerializer
    permission_classes = [IsLeaveAdmin]
    http_method_names = ['get', 'post', 'head', 'options']
    filterset_fields = ['employee', 'leave_type', 'year']
    pagination_class = None

    def get_queryset(self):
        qs = super().get_queryset()
        # Non-HR may only read their own adjustment history.
        if _role(self.request.user) not in LEAVE_ADMIN_ROLES:
            employee = _employee_for(self.request.user)
            return qs.filter(employee_id=employee.id) if employee is not None else qs.none()
        return qs

    def perform_create(self, serializer):
        data = serializer.validated_data
        adjustment, balance = apply_quota_adjustment(
            data['employee'], data['leave_type'], data['year'], data['amount'], data['reason'],
            user=self.request.user,
        )
        serializer.instance = adjustment
        log_event(
            self.request, 'update', obj=adjustment,
            description=(
                f'Leave quota adjustment {adjustment.amount:+} {adjustment.leave_type.code} '
                f'{adjustment.year} for {adjustment.employee.full_name}: {adjustment.reason}'
            ),
            changes_after={'adjustment': str(adjustment.amount), 'remaining_days': str(balance.remaining_days)},
        )


class LeaveRequestViewSet(viewsets.ModelViewSet):
    queryset = LeaveRequest.objects.select_related('employee', 'leave_type', 'approver').prefetch_related('dates').all()
    serializer_class = LeaveRequestSerializer
    permission_classes = [LeaveRequestPermission]
    filterset_fields = ['status', 'employee', 'leave_type', 'leave_type__kind']
    search_fields = ['employee__full_name', 'reason']

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action == 'list':
            qs = self._filter_leave_dates(qs)
        role = _role(self.request.user)
        employee = _employee_for(self.request.user)
        if role in LEAVE_ADMIN_ROLES:
            return qs
        if employee is None:
            return qs.none()
        if role in ('MANAGEMENT', 'GENERAL_MANAGER'):
            from apps.personnel.permissions import team_scope_ids

            scope = team_scope_ids(self.request.user) | {employee.id}
            return qs.filter(employee_id__in=scope)
        return qs.filter(employee_id=employee.id)

    def _filter_leave_dates(self, qs):
        """?date_from=&date_to= (inclusive, either optional): requests with at
        least one leave day in the range. Picked days count, not the
        start..end span; legacy requests without day rows use the span."""
        from datetime import date

        from django.db.models import Exists, OuterRef
        from rest_framework.exceptions import ValidationError

        bounds = {}
        for param in ('date_from', 'date_to'):
            raw = (self.request.query_params.get(param) or '').strip()
            if raw:
                try:
                    bounds[param] = date.fromisoformat(raw)
                except ValueError:
                    raise ValidationError({param: 'Format tanggal harus YYYY-MM-DD.'})
        if not bounds:
            return qs
        lo, hi = bounds.get('date_from'), bounds.get('date_to')
        if lo and hi and hi < lo:
            raise ValidationError({'date_to': 'Tanggal akhir tidak boleh sebelum tanggal awal.'})
        day_filter, span = {}, Q()
        if lo:
            day_filter['date__gte'] = lo
            span &= Q(end_date__gte=lo)
        if hi:
            day_filter['date__lte'] = hi
            span &= Q(start_date__lte=hi)
        days = LeaveRequestDate.objects.filter(leave_request=OuterRef('pk'))
        qs = qs.annotate(_has_days=Exists(days), _day_in_range=Exists(days.filter(**day_filter)))
        return qs.filter(Q(_day_in_range=True) | (Q(_has_days=False) & span))

    def perform_create(self, serializer):
        # General Manager only approves/monitors; every other role with a
        # linked employee (incl. MANAGEMENT) may submit their own request.
        if _role(self.request.user) == 'GENERAL_MANAGER':
            from rest_framework.exceptions import PermissionDenied

            raise PermissionDenied('General Manager tidak dapat mengajukan izin/cuti.')
        employee = _employee_for(self.request.user)
        if employee is None:
            from rest_framework.exceptions import ValidationError

            raise ValidationError({'detail': 'Akun tidak terhubung ke data karyawan.'})
        data = serializer.validated_data
        leave_type = data.get('leave_type')
        # Idempotency: reject duplicate overlapping submission for same employee/type.
        dup = LeaveRequest.objects.filter(
            employee=employee,
            leave_type=leave_type,
            status__in=('PENDING', 'APPROVED'),
            start_date=data.get('start_date'),
            end_date=data.get('end_date'),
        ).first()
        if dup:
            from rest_framework.exceptions import ValidationError

            raise ValidationError(
                {'detail': 'Pengajuan yang sama sudah ada. Periksa status pengajuan Anda.'}
            )
        # No day may be requested twice across active (PENDING/APPROVED) requests.
        start, end = data.get('start_date'), data.get('end_date')
        wanted = set(data.get('_dates') or [])
        if not wanted and start and end:
            from datetime import timedelta

            wanted = {start + timedelta(days=i) for i in range((end - start).days + 1)}
        if wanted:
            taken = set()
            for other in LeaveRequest.objects.filter(
                employee=employee, status__in=('PENDING', 'APPROVED'),
                start_date__lte=max(wanted), end_date__gte=min(wanted),
            ).prefetch_related('dates'):
                taken |= wanted & set(other.selected_dates())
            if taken:
                from rest_framework.exceptions import ValidationError

                raise ValidationError({'dates': (
                    'Tanggal sudah ada di pengajuan lain yang aktif: '
                    + ', '.join(d.isoformat() for d in sorted(taken)) + '.'
                )})
        request_obj = serializer.save(employee=employee)
        # Notify the employee's manager (in-app).
        manager_employee = employee.manager
        manager_user = getattr(manager_employee, 'user', None)
        notify(
            manager_user,
            request_obj,
            f'Pengajuan {request_obj.leave_type.name} dari {employee.full_name} menunggu persetujuan.',
        )
        # Notification system: in-app + email ke Reporting To + HR Staff/HR Lead (best-effort).
        from apps.notifications.services import notify_leave_submitted

        notify_leave_submitted(request_obj)
        log_event(self.request, 'create', obj=request_obj, description=f'Leave request {request_obj.id} submitted')

    def _load_request(self, request, pk):
        obj = self.get_queryset().filter(pk=pk).first()
        if obj is None:
            return None, Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
        return obj, None

    @staticmethod
    def _is_admin(request):
        return request.user.is_superuser or _role(request.user) == 'ADMIN'

    def destroy(self, request, *args, **kwargs):
        """Hard delete only for admin/superadmin (real DB delete)."""
        leave = self.get_object()
        if not self._is_admin(request):
            return Response({'detail': 'Hanya admin yang dapat menghapus permanen.'}, status=status.HTTP_403_FORBIDDEN)
        self._hard_delete(leave, request)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['delete'], url_path='hard-delete')
    def hard_delete(self, request, pk=None):
        leave, err = self._load_request(request, pk)
        if err:
            return err
        if not self._is_admin(request):
            return Response({'detail': 'Hanya admin yang dapat menghapus permanen.'}, status=status.HTTP_403_FORBIDDEN)
        self._hard_delete(leave, request)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _hard_delete(self, leave, request):
        """Delete the request; restore quota if its days were deducted."""
        with transaction.atomic():
            if leave.balance_deducted and leave.status == 'APPROVED':
                # Restore exactly the balance deducted at approval; legacy
                # rows (before deducted_type existed) use the category setting.
                target_type = leave.deducted_type or leave.leave_type.deducts_from or leave.leave_type
                balance = get_balance(leave.employee, target_type, leave.start_date.year)
                balance.used_days = max(0, balance.used_days - leave.total_days)
                balance.recompute()
                balance.save(update_fields=['used_days', 'remaining_days'])
            leave_id = leave.id
            leave.delete()  # notifications cascade
        log_event(request, 'delete', obj=None, description=f'Leave request {leave_id} hard-deleted')

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        leave, err = self._load_request(request, pk)
        if err:
            return err
        denied = self._decision_denied(request, leave, 'menyetujui')
        if denied:
            return denied
        with transaction.atomic():
            # Row lock + re-check: the first valid approver wins; a concurrent
            # approve/reject by the other approver gets 400 (no double decision).
            leave = LeaveRequest.objects.select_for_update().select_related(
                'employee', 'leave_type',
            ).get(pk=leave.pk)
            if leave.status != 'PENDING':
                return Response({'detail': 'Hanya pengajuan PENDING yang dapat disetujui.'}, status=status.HTTP_400_BAD_REQUEST)
            leave.status = 'APPROVED'
            leave.approved_at = timezone.now()
            leave.approver = request.user
            leave.save(update_fields=['status', 'approved_at', 'approver', 'updated_at'])
            apply_approval_deduction(leave)
        hr_users = self._hr_users()
        for recipient in hr_users:
            notify(recipient, leave, f'Pengajuan {leave.leave_type.name} {leave.employee.full_name} disetujui.')
        notify(getattr(leave.employee, 'user', None), leave, f'Pengajuan {leave.leave_type.name} Anda disetujui.')
        # Notification system: in-app + email ke employee (best-effort).
        from apps.notifications.services import notify_leave_status

        notify_leave_status(leave, 'APPROVED')
        log_event(request, 'approve', obj=leave, description=f'Leave request {leave.id} approved')
        return Response(LeaveRequestSerializer(leave, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        leave, err = self._load_request(request, pk)
        if err:
            return err
        denied = self._decision_denied(request, leave, 'menolak')
        if denied:
            return denied
        reason = (request.data.get('rejection_reason') or '').strip()
        if leave.status == 'PENDING' and not reason:
            return Response({'rejection_reason': 'Alasan penolakan wajib diisi.'}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            leave = LeaveRequest.objects.select_for_update().select_related(
                'employee', 'leave_type',
            ).get(pk=leave.pk)
            if leave.status != 'PENDING':
                return Response({'detail': 'Hanya pengajuan PENDING yang dapat ditolak.'}, status=status.HTTP_400_BAD_REQUEST)
            leave.status = 'REJECTED'
            leave.rejected_at = timezone.now()
            leave.approver = request.user
            leave.rejection_reason = reason
            leave.save(update_fields=['status', 'rejected_at', 'approver', 'rejection_reason', 'updated_at'])
        for recipient in self._hr_users():
            notify(recipient, leave, f'Pengajuan {leave.leave_type.name} {leave.employee.full_name} ditolak.')
        notify(getattr(leave.employee, 'user', None), leave, f'Pengajuan {leave.leave_type.name} Anda ditolak.')
        # Notification system: in-app + email ke employee + alasan penolakan (best-effort).
        from apps.notifications.services import notify_leave_status

        notify_leave_status(leave, 'REJECTED')
        log_event(request, 'reject', obj=leave, description=f'Leave request {leave.id} rejected')
        return Response(LeaveRequestSerializer(leave, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        leave, err = self._load_request(request, pk)
        if err:
            return err
        employee = _employee_for(request.user)
        if leave.status not in ('PENDING', 'APPROVED'):
            return Response({'detail': 'Pengajuan ini tidak dapat dibatalkan.'}, status=status.HTTP_400_BAD_REQUEST)
        if leave.status == 'PENDING' and employee is not None and leave.employee_id != employee.id and _role(request.user) not in LEAVE_ADMIN_ROLES:
            return Response({'detail': 'Hanya pemilik yang dapat membatalkan.'}, status=status.HTTP_403_FORBIDDEN)
        leave.status = 'CANCELLED'
        leave.save(update_fields=['status', 'updated_at'])
        log_event(request, 'update', obj=leave, description=f'Leave request {leave.id} cancelled')
        return Response(LeaveRequestSerializer(leave, context={'request': request}).data)

    @action(detail=True, methods=['get', 'post'], parser_classes=[MultiPartParser, FormParser], url_path='attachment')
    def attachment(self, request, pk=None):
        leave, err = self._load_request(request, pk)
        if err:
            return err
        if request.method == 'POST':
            return self._upload_attachment(request, leave)
        return self._download_attachment(request, leave)

    def _upload_attachment(self, request, leave):
        employee = _employee_for(request.user)
        if employee is not None and leave.employee_id != employee.id and _role(request.user) not in LEAVE_ADMIN_ROLES:
            return Response({'detail': 'Tidak berwenang.'}, status=status.HTTP_403_FORBIDDEN)
        upload = request.FILES.get('file')
        if upload is None:
            return Response({'file': 'Required.'}, status=status.HTTP_400_BAD_REQUEST)
        if not is_configured():
            return Response({'file': 'Storage tidak dikonfigurasi.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        path = f'leaves/{leave.employee_id}/{leave.id}-{upload.name}'
        upload_bytes('employee-documents', path, upload.read(), content_type=upload.content_type or 'application/octet-stream')
        leave.attachment_name = upload.name
        leave.attachment_path = path
        leave.attachment_content_type = upload.content_type or ''
        leave.save(update_fields=['attachment_name', 'attachment_path', 'attachment_content_type', 'updated_at'])
        log_event(request, 'upload', obj=leave, description=f'Leave request {leave.id} attachment uploaded')
        return Response(LeaveRequestSerializer(leave, context={'request': request}).data)

    def _download_attachment(self, request, leave):
        if not leave.attachment_path:
            return Response({'detail': 'Tidak ada lampiran.'}, status=status.HTTP_404_NOT_FOUND)
        if not is_configured():
            return Response({'detail': 'Storage tidak dikonfigurasi.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        from apps.personnel.storage import stream_file_response

        # Streamed by the backend: Supabase signed URLs fail (InvalidSignature)
        # for file names with ',' or '&'.
        try:
            response = stream_file_response('employee-documents', leave.attachment_path, leave.attachment_name)
        except Exception as exc:
            return Response(
                {'detail': f'Gagal mengambil lampiran dari storage: {str(exc)[:150]}'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        log_event(request, 'download', obj=leave, description=f'Leave request {leave.id} attachment downloaded')
        return response

    @action(detail=False, methods=['get'])
    def notifications(self, request):
        qs = LeaveNotification.objects.filter(recipient=request.user)
        data = [
            {
                'id': n.id,
                'leave_request': n.leave_request_id,
                'message': n.message,
                'is_read': n.is_read,
                'created_at': n.created_at,
            }
            for n in qs[:50]
        ]
        return Response(data)

    @staticmethod
    def _hr_users():
        from apps.accounts.models import User

        return list(User.objects.filter(role__key__in=LEAVE_ADMIN_ROLES))

    @staticmethod
    def _decision_denied(request, leave, verb):
        """Approve/reject authorization (backend source of truth) — see
        permissions.leave_decision_error."""
        error = leave_decision_error(request.user, leave, verb)
        if error:
            return Response({'detail': error}, status=status.HTTP_403_FORBIDDEN)
        return None


# "Who's Off Today" widget categories (by leave type code).
_OFF_TODAY_CATEGORY = {'ANNUAL': 'ANNUAL', 'SICK': 'SICK'}


class WhosOffTodayView(APIView):
    """Employees on APPROVED izin/cuti today, company-wide, for every
    dashboard (HR, GM, Management, Employee).

    Only who / which category / dates are exposed — never the reason,
    attachment or quota. Non-consecutive requests count only on their
    actually selected days.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from apps.personnel.storage import employee_photo_url

        today = timezone.localdate()
        qs = (
            LeaveRequest.objects.filter(
                status='APPROVED', start_date__lte=today, end_date__gte=today,
                employee__employment_status='ACTIVE',
            )
            .select_related('employee__department', 'leave_type')
            .prefetch_related('dates')
            .order_by('employee__full_name')
        )
        # Optional dashboard filters (?department=<id>&position=<id>).
        for param in ('department', 'position'):
            value = request.query_params.get(param, '')
            if value.isdigit():
                qs = qs.filter(**{f'employee__{param}_id': int(value)})
        rows = []
        for lr in qs:
            days = lr.selected_days()
            day = next((portion for d, portion in days if d == today), None)
            if day is None:  # non-consecutive request that skips today
                continue
            emp = lr.employee
            rows.append({
                'id': lr.id,
                'employee_id': emp.id,
                'employee_name': emp.full_name,
                'department_name': emp.department.name if emp.department else None,
                'photo_url': employee_photo_url(emp, request),
                'leave_type_name': lr.leave_type.name,
                'category': _OFF_TODAY_CATEGORY.get(lr.leave_type.code, 'OTHER'),
                'start_date': lr.start_date,
                'end_date': lr.end_date,
                # Actual picked days: start..end may skip days (17, 22, 29 Des).
                'leave_dates': [d.isoformat() for d, _ in days],
                'half_day': day != 'FULL',
                'half_session': lr.half_sessions().get(today, '') if day != 'FULL' else '',
            })
        return Response({'date': today, 'results': rows})
