from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register('roles', views.RoleViewSet, basename='role')
router.register('users', views.UserAdminViewSet, basename='user')

urlpatterns = [
    path('', include(router.urls)),
    path('login/', views.LoginView.as_view(), name='login'),
    path('logout/', views.LogoutView.as_view(), name='logout'),
    path('password-reset/', views.PasswordResetRequestView.as_view(), name='password-reset'),
    path('password-reset/validate/', views.PasswordResetValidateView.as_view(), name='password-reset-validate'),
    path('password-reset/confirm/', views.PasswordResetConfirmView.as_view(), name='password-reset-confirm'),
    path('heartbeat/', views.HeartbeatView.as_view(), name='heartbeat'),
    path('me/', views.CurrentUserView.as_view(), name='me'),
    path('me/account/', views.SelfAccountView.as_view(), name='me-account'),
    path('me/employee/', views.CurrentEmployeeView.as_view(), name='me-employee'),
    path('me/employee/contracts/', views.CurrentEmployeeContractsView.as_view(), name='me-employee-contracts'),
    path('me/employee/contracts/<int:pk>/document/', views.CurrentEmployeeContractDocumentView.as_view(),
         name='me-employee-contract-document'),
    path('me/employee/photo/', views.CurrentEmployeePhotoView.as_view(), name='me-employee-photo'),
    path('me/employee/change-requests/', views.MyChangeRequestListView.as_view(), name='me-change-requests'),
    path('me/employee/change-requests/<int:pk>/<str:action>/', views.MyChangeRequestDetailView.as_view(),
         name='me-change-request-action'),
]
