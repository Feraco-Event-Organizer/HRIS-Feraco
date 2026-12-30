from django.contrib import admin
from django.urls import include, path

from apps.leaves.integrations import CrmTimeOffView

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/auth/', include('apps.accounts.urls')),
    path('api/', include('apps.personnel.urls')),
    path('api/leaves/', include('apps.leaves.urls')),
    path('api/reimbursements/', include('apps.reimbursement.urls')),
    path('api/recruitment/', include('apps.recruitment.urls')),
    path('api/freelance/', include('apps.freelance.urls')),
    path('api/', include('apps.onboarding.urls')),
    path('api/payroll/', include('apps.payroll.urls')),
    path('api/announcements/', include('apps.announcements.urls')),
    path('api/audit/', include('apps.audit.urls')),
    path('api/notifications/', include('apps.notifications.urls')),
    path('api/kms/', include('apps.kms.urls')),
    path('api/integrations/crm/time-off/', CrmTimeOffView.as_view(), name='crm-time-off'),
]
