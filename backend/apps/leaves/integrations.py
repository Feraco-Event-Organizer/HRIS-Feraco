"""Server-to-server endpoint for the Sales CRM: who is off, on which days.

The CRM sends the emails of its own users and gets an answer for those only, so
emails of other employees never leave the HRIS. The answer says "leave" or
"permission" (Cuti / Izin) per day and nothing else: no leave type (a sick day
is health data), no reason, no attachment, no quota.

Auth is a shared key in `CRM_INTEGRATION_KEY` (Authorization: Bearer <key>), not
a user session. Without a key in the environment the endpoint does not exist (404).
"""
from collections import defaultdict
from datetime import timedelta
from hmac import compare_digest

from django.conf import settings
from django.db.models import Q
from django.db.models.functions import Lower
from django.http import Http404
from rest_framework import serializers
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.personnel.models import Employee

from .models import LeaveRequest

MIN_KEY_LENGTH = 32
MAX_RANGE_DAYS = 60
MAX_EMAILS = 500


class HasCrmKey(BasePermission):
    def has_permission(self, request, view):
        key = settings.CRM_INTEGRATION_KEY
        if len(key) < MIN_KEY_LENGTH:  # not configured
            raise Http404
        scheme, _, given = request.headers.get('Authorization', '').partition(' ')
        return scheme == 'Bearer' and compare_digest(given.strip().encode(), key.encode())


class TimeOffQuerySerializer(serializers.Serializer):
    date_from = serializers.DateField()
    date_to = serializers.DateField()
    emails = serializers.ListField(child=serializers.EmailField(), max_length=MAX_EMAILS)

    def validate(self, attrs):
        if attrs['date_to'] < attrs['date_from']:
            raise serializers.ValidationError('date_to must not be before date_from.')
        if attrs['date_to'] - attrs['date_from'] > timedelta(days=MAX_RANGE_DAYS):
            raise serializers.ValidationError(f'The range may span at most {MAX_RANGE_DAYS} days.')
        return attrs


def _match_employees(emails):
    """{email: employee id} for active employees, by personal, company or login email.

    An email that fits two employees is left out: a wrong match is worse than none.
    """
    found = defaultdict(set)
    rows = (
        Employee.objects.filter(employment_status='ACTIVE')
        .annotate(e1=Lower('personal_email'), e2=Lower('company_email'), e3=Lower('user__email'))
        .filter(Q(e1__in=emails) | Q(e2__in=emails) | Q(e3__in=emails))
        .values_list('pk', 'e1', 'e2', 'e3')
    )
    for pk, *own in rows:
        for email in emails.intersection(e for e in own if e):
            found[email].add(pk)
    return {email: next(iter(pks)) for email, pks in found.items() if len(pks) == 1}


def _days_off(employee_ids, date_from, date_to):
    """{employee id: {date: {'kind', 'session'}}}; session is FULL, MORNING, AFTERNOON or HALF."""
    off = defaultdict(dict)
    qs = (
        LeaveRequest.objects.filter(
            status='APPROVED', employee_id__in=employee_ids,
            start_date__lte=date_to, end_date__gte=date_from,
        )
        .select_related('leave_type')
        .prefetch_related('dates')
        .order_by('id')
    )
    for lr in qs:
        kind = 'PERMISSION' if lr.leave_type.kind == 'PERMISSION' else 'LEAVE'
        halves = lr.half_sessions()
        for day, portion in lr.selected_days():
            if not date_from <= day <= date_to:
                continue
            session = 'FULL' if portion == 'FULL' else halves.get(day, 'HALF')
            other = off[lr.employee_id].get(day)
            if other is None:
                off[lr.employee_id][day] = {'kind': kind, 'session': session}
                continue
            # Two requests on one day: morning + afternoon make a full day off.
            if other['session'] != session:
                other['session'] = 'FULL'
            if kind == 'LEAVE':
                other['kind'] = kind
    return off


class CrmTimeOffView(APIView):
    """POST {date_from, date_to, emails} -> approved days off per email.

    POST, because the emails belong in the body and not in access logs.
    """

    authentication_classes = []  # the key decides, never a browser session
    permission_classes = [HasCrmKey]

    def post(self, request):
        query = TimeOffQuerySerializer(data=request.data)
        query.is_valid(raise_exception=True)
        date_from, date_to = query.validated_data['date_from'], query.validated_data['date_to']
        emails = {e.strip().lower() for e in query.validated_data['emails']}
        matches = _match_employees(emails)
        off = _days_off(set(matches.values()), date_from, date_to)
        return Response({
            'date_from': date_from,
            'date_to': date_to,
            'results': [
                {
                    'email': email,
                    'matched': email in matches,
                    'days': [
                        {'date': day, **info}
                        for day, info in sorted(off.get(matches.get(email), {}).items())
                    ],
                }
                for email in sorted(emails)
            ],
        })
