from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from apps.accounts.models import User
from apps.kms.serializers import user_target_option
from apps.personnel.permissions import WRITE_ROLES, _role

from .models import (
    AUDIENCE_ALL,
    AUDIENCE_SELECTED,
    Announcement,
    AnnouncementAttachment,
    AnnouncementRead,
    STATUS_ACTIVE,
    STATUS_INACTIVE,
)


def default_end_date():
    return timezone.localdate() + timedelta(days=7)


class AnnouncementAttachmentSerializer(serializers.ModelSerializer):
    # API path (relative): the frontend prefixes its API base URL.
    url = serializers.SerializerMethodField()

    class Meta:
        model = AnnouncementAttachment
        fields = ('id', 'file_name', 'content_type', 'size', 'created_at', 'url')

    def get_url(self, obj):
        return f'/api/announcements/{obj.announcement_id}/attachments/{obj.id}/'


class AnnouncementSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source='created_by.username', read_only=True)
    # Default ON on create (model default is False; explicit false still wins).
    use_end_date = serializers.BooleanField(default=True)
    is_read = serializers.SerializerMethodField()
    attachments = AnnouncementAttachmentSerializer(many=True, read_only=True)
    recipients = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(is_active=True), many=True, required=False,
    )
    # "Nama Karyawan - Posisi" for the selected recipients (HR/admin only).
    recipient_details = serializers.SerializerMethodField()

    class Meta:
        model = Announcement
        fields = (
            'id', 'title', 'body', 'created_by', 'created_by_name', 'created_at', 'updated_at',
            'status', 'use_end_date', 'end_date', 'category', 'is_pinned', 'is_read', 'attachments',
            'audience', 'recipients', 'recipient_details',
        )
        read_only_fields = ('id', 'created_by', 'created_by_name', 'created_at', 'updated_at')

    def get_recipient_details(self, obj):
        return [user_target_option(u) for u in obj.recipients.all()]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        # Who else received a targeted announcement is HR-only information.
        if not request or _role(request.user) not in WRITE_ROLES:
            data.pop('recipients', None)
            data.pop('recipient_details', None)
        return data

    def get_is_read(self, obj):
        # Annotated by AnnouncementViewSet.get_queryset; query only as a fallback (create/update).
        annotated = getattr(obj, 'is_read', None)
        if annotated is not None:
            return annotated
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        return AnnouncementRead.objects.filter(announcement=obj, user=request.user).exists()

    def validate(self, attrs):
        creating = self.instance is None
        if creating and 'use_end_date' not in attrs:
            attrs['use_end_date'] = True  # default ON
        use_end_date = attrs.get('use_end_date', getattr(self.instance, 'use_end_date', False))
        if creating and use_end_date and 'end_date' not in attrs:
            attrs['end_date'] = default_end_date()  # default +7 days
        end_date = attrs.get('end_date', getattr(self.instance, 'end_date', None))
        if not use_end_date:
            attrs['end_date'] = None
        if use_end_date and not end_date:
            raise serializers.ValidationError({'end_date': 'End date wajib diisi saat menggunakan end date.'})
        audience = attrs.get('audience', getattr(self.instance, 'audience', AUDIENCE_ALL))
        if audience == AUDIENCE_ALL:
            if 'audience' in attrs:
                attrs['recipients'] = []
            else:
                attrs.pop('recipients', None)
        elif audience == AUDIENCE_SELECTED:
            recipients = attrs.get('recipients')
            if recipients is None and self.instance is not None:
                recipients = list(self.instance.recipients.all())
            if not recipients:
                raise serializers.ValidationError({'recipients': 'Pilih minimal satu karyawan penerima.'})
        return attrs

    def save(self, **kwargs):
        # Auto-inactive when end date has passed; manual status still honored otherwise.
        if self.validated_data.get('use_end_date') and self.validated_data.get('end_date'):
            from django.utils import timezone
            if self.validated_data['end_date'] < timezone.localdate():
                self.validated_data['status'] = STATUS_INACTIVE
        return super().save(**kwargs)
