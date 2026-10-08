from django.urls import path

from apps.common.api import AulasSchedulePreviewAPIView, PlatformAdminHandoffAPIView, PlatformAdminIdentityAPIView, PlatformMeAPIView
from apps.common.platform_sync import PlatformUserSyncAPIView

urlpatterns = [
    path("aulas-schedule-preview/", AulasSchedulePreviewAPIView.as_view(), name="aulas-schedule-preview"),
    path("users/sync/", PlatformUserSyncAPIView.as_view(), name="platform-user-sync"),
    path("handoff-admin/", PlatformAdminHandoffAPIView.as_view(), name="platform-admin-handoff"),
    path("sync-admin-identity/", PlatformAdminIdentityAPIView.as_view(), name="platform-sync-admin-identity"),
    path("me/", PlatformMeAPIView.as_view(), name="platform-me"),
]
