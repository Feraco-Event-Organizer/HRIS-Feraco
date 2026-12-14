import uuid

from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from django.shortcuts import get_object_or_404
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.audit.services import log_event
from apps.notifications.services import notify_announcement
from apps.personnel.permissions import WRITE_ROLES, _role
from apps.personnel.storage import delete_object, is_configured, stream_file_response, upload_bytes

from .models import AUDIENCE_ALL, Announcement, AnnouncementAttachment, AnnouncementRead
from .permissions import IsAnnouncementAdmin
from .serializers import AnnouncementAttachmentSerializer, AnnouncementSerializer

MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MB, keeps uploads under the gunicorn timeout

_PDF = lambda b: b[:5] == b'%PDF-'  # noqa: E731
_ZIP = lambda b: b[:4] == b'PK\x03\x04'  # noqa: E731  (docx/xlsx/pptx)
_OLE = lambda b: b[:8] == b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'  # noqa: E731  (doc/xls/ppt)
# Extension -> real-content check. Only PDF and images ever render inline
# (stream_file_response); everything else downloads.
ATTACHMENT_SIGNATURES = {
    '.pdf': _PDF,
    '.jpg': lambda b: b[:3] == b'\xff\xd8\xff',
    '.jpeg': lambda b: b[:3] == b'\xff\xd8\xff',
    '.png': lambda b: b[:8] == b'\x89PNG\r\n\x1a\n',
    '.webp': lambda b: b[:4] == b'RIFF' and b[8:12] == b'WEBP',
    '.docx': _ZIP, '.xlsx': _ZIP, '.pptx': _ZIP,
    '.doc': _OLE, '.xls': _OLE, '.ppt': _OLE,
}
ATTACHMENT_FORMATS_LABEL = 'PDF, gambar (JPG, PNG, WEBP), Word, Excel, atau PowerPoint'


def _attachment_ok(name, data):
    lowered = (name or '').lower()
    return any(lowered.endswith(ext) and check(data) for ext, check in ATTACHMENT_SIGNATURES.items())


def _bucket():
    return settings.ANNOUNCEMENT_STORAGE_BUCKET


def _readable_by(user, obj):
    """HR/admin read everything; others only live announcements targeted to them."""
    return _role(user) in WRITE_ROLES or (obj.is_visible and obj.is_targeted_to(user))


def _targeted(qs, user):
    return qs.filter(Q(audience=AUDIENCE_ALL) | Q(recipients=user)).distinct()


class AnnouncementViewSet(viewsets.ModelViewSet):
    queryset = Announcement.objects.all()
    serializer_class = AnnouncementSerializer
    permission_classes = [IsAnnouncementAdmin]
    search_fields = ['title', 'body']

    def get_queryset(self):
        # Expired announcements must not linger as ACTIVE on any read path.
        Announcement.deactivate_expired()
        qs = Announcement.objects.annotate(
            is_read=Exists(AnnouncementRead.objects.filter(announcement=OuterRef('pk'), user=self.request.user))
        ).prefetch_related('attachments', 'recipients')
        # Employees (non-admin) only see visible announcements targeted to them.
        if _role(self.request.user) not in WRITE_ROLES:
            qs = [a for a in _targeted(qs, self.request.user) if a.is_visible]
        return qs

    @action(detail=False, methods=['get'], url_path='recipient-options')
    def recipient_options(self, request):
        """HR/admin picker: active employees with an account ('Nama - Posisi').
        ?search= filters by name/position/employee ID (max 50 rows)."""
        from apps.kms.serializers import user_target_option
        from apps.personnel.models import Employee

        if _role(request.user) not in WRITE_ROLES:
            return Response(status=status.HTTP_403_FORBIDDEN)
        qs = Employee.objects.filter(
            user__isnull=False, user__is_active=True, employment_status='ACTIVE',
        ).select_related('user', 'position').order_by('full_name')
        search = (request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(
                Q(full_name__icontains=search) | Q(position__name__icontains=search) | Q(employee_id__icontains=search)
            )
        return Response([user_target_option(e.user) for e in qs[:50]])

    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticated])
    def read(self, request, pk=None):
        """Mark one announcement as read by the caller (any role)."""
        obj = get_object_or_404(Announcement, pk=pk)
        if not _readable_by(request.user, obj):
            return Response(status=404)
        AnnouncementRead.objects.get_or_create(announcement=obj, user=request.user)
        return Response(status=204)

    @action(detail=False, methods=['post'], url_path='mark-all-read', permission_classes=[IsAuthenticated])
    def mark_all_read(self, request):
        """Mark every currently visible announcement as read by the caller."""
        Announcement.deactivate_expired()
        done = set(AnnouncementRead.objects.filter(user=request.user).values_list('announcement_id', flat=True))
        new = [
            AnnouncementRead(announcement=a, user=request.user)
            for a in _targeted(Announcement.objects.all(), request.user)
            if a.is_visible and a.id not in done
        ]
        AnnouncementRead.objects.bulk_create(new, ignore_conflicts=True)
        return Response({'marked': len(new)})

    def perform_create(self, serializer):
        obj = serializer.save(created_by=self.request.user)
        log_event(self.request, 'create', obj=obj, description=f'Announcement {obj.title} created')
        notify_announcement(obj)

    def perform_update(self, serializer):
        obj = serializer.save()
        log_event(self.request, 'update', obj=obj, description=f'Announcement {obj.title} updated')
        notify_announcement(obj)  # idempotent: only newly live / newly added recipients

    @action(detail=True, methods=['post'], parser_classes=[MultiPartParser, FormParser], url_path='attachments')
    def upload_attachment(self, request, pk=None):
        """HR/Admin: attach one file (`file`) to an announcement."""
        obj = get_object_or_404(Announcement, pk=pk)
        if not is_configured():
            return Response({'file': 'Storage tidak dikonfigurasi.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        upload = request.FILES.get('file')
        if upload is None:
            return Response({'file': 'Pilih file yang akan dilampirkan.'}, status=status.HTTP_400_BAD_REQUEST)
        if obj.attachments.count() >= MAX_ATTACHMENTS:
            return Response(
                {'file': f'Maksimal {MAX_ATTACHMENTS} lampiran per pengumuman.'}, status=status.HTTP_400_BAD_REQUEST,
            )
        if upload.size > MAX_ATTACHMENT_BYTES:
            return Response(
                {'file': f'{upload.name} melebihi batas {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = upload.read()
        if not _attachment_ok(upload.name, data):
            return Response(
                {'file': f'{upload.name}: format harus {ATTACHMENT_FORMATS_LABEL}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Unique prefix: storage never overwrites, and two files may share a name.
        path = f'announcements/{obj.id}/{uuid.uuid4().hex[:8]}_{upload.name}'
        content_type = upload.content_type or 'application/octet-stream'
        try:
            upload_bytes(_bucket(), path, data, content_type=content_type)
        except Exception as exc:
            return Response({'file': f'Upload gagal: {str(exc)[:120]}'}, status=status.HTTP_502_BAD_GATEWAY)
        att = AnnouncementAttachment.objects.create(
            announcement=obj, file_name=upload.name, file_path=path, content_type=content_type,
            size=upload.size, uploaded_by=request.user,
        )
        log_event(request, 'upload', obj=obj, description=f'Announcement {obj.title} attachment {att.file_name} added')
        return Response(AnnouncementAttachmentSerializer(att).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get', 'delete'], url_path=r'attachments/(?P<attachment_id>\d+)')
    def attachment(self, request, pk=None, attachment_id=None):
        """GET: stream the file (employees only for visible announcements).
        DELETE (HR/Admin): remove the attachment and its stored file."""
        obj = get_object_or_404(Announcement, pk=pk)
        att = get_object_or_404(AnnouncementAttachment, pk=attachment_id, announcement=obj)
        if request.method == 'DELETE':
            if is_configured():
                try:
                    delete_object(_bucket(), att.file_path)
                except Exception:
                    pass  # best-effort: the record is removed either way
            log_event(request, 'delete', obj=obj, description=f'Announcement {obj.title} attachment {att.file_name} removed')
            att.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        if not _readable_by(request.user, obj):
            return Response(status=status.HTTP_404_NOT_FOUND)
        if not is_configured():
            return Response({'detail': 'Storage tidak dikonfigurasi.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        try:
            return stream_file_response(_bucket(), att.file_path, att.file_name)
        except Exception as exc:
            return Response(
                {'detail': f'Gagal mengambil file dari storage: {str(exc)[:150]}'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

    def perform_destroy(self, instance):
        log_event(self.request, 'delete', obj=instance, description=f'Announcement {instance.title} deleted')
        paths = list(instance.attachments.values_list('file_path', flat=True))
        instance.delete()
        if paths and is_configured():
            for path in paths:  # best-effort: the record is gone either way
                try:
                    delete_object(_bucket(), path)
                except Exception:
                    pass
