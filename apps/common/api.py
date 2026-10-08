"""Rutas de contexto para el frontend de la plataforma central."""

import hmac

from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.db import transaction
from rest_framework import permissions
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.authentication import PlatformJWTAuthentication
from apps.users.api.serializers import UserSerializer


class AulasSchedulePreviewAPIView(APIView):
    """Vista de solo lectura consumida por Aulas sin crear una cuenta local."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = []

    def get(self, request):
        expected = settings.MONITORES_SERVICE_TOKEN
        supplied = request.headers.get("X-Monitores-Service-Token", "")
        if not expected or not hmac.compare_digest(supplied, expected):
            raise AuthenticationFailed("Token de integración inválido.")

        from apps.monitors.models import Monitor
        from apps.reports.selectors import build_dashboard_context
        from apps.schedules.api.serializers import ScheduleSerializer
        from apps.schedules.models import Schedule

        department = "informatics_labs"
        admin = get_user_model().objects.filter(role="admin", is_active=True).first()
        if admin is None:
            raise AuthenticationFailed("No existe un administrador activo para generar la previsualización.")
        context = build_dashboard_context(admin, department=department)
        schedules = Schedule.objects.filter(
            monitor__department=department,
            monitor__is_active=True,
            is_active=True,
        ).select_related("monitor")
        monitors = Monitor.objects.filter(department=department, is_active=True)
        return Response({
            "dashboard": {
                "monitor_rows": [{
                    "monitor_id": str(row["monitor"].id),
                    "monitor_name": row["monitor"].full_name,
                    "codigo_estudiante": row["monitor"].codigo_estudiante,
                    "normal_minutes": row["normal_minutes"],
                    "approved_overtime_minutes": row["approved_overtime_minutes"],
                    "pending_overtime_minutes": row["pending_overtime_minutes"],
                    "annotation_delta_minutes": row["annotation_delta_minutes"],
                    "penalty_minutes": row["penalty_minutes"],
                    "remaining_minutes": row["remaining_minutes"],
                    "late_count": row["late_count"],
                    "memorandums_count": row["memorandums_count"],
                    "has_memorandum": row["has_memorandum"],
                } for row in context["monitor_rows"]],
                "pending_overtime": [{
                    "session_id": str(item.id), "monitor_name": item.monitor.full_name,
                    "work_day": item.work_day, "overtime_minutes": item.overtime_minutes,
                } for item in context["pending_overtime"]],
                "recent_annotations": [{
                    "id": str(item.id), "monitor_name": item.monitor.full_name,
                    "annotation_type": item.annotation_type, "action": item.action,
                    "delta_minutes": item.delta_minutes, "occurred_on": item.occurred_on,
                    "description": item.description,
                } for item in context["recent_annotations"]],
                "notifications": [],
            },
            "schedules": ScheduleSerializer(schedules, many=True).data,
            "monitors": [{"id": str(item.id), "department": item.department, "is_active": item.is_active} for item in monitors],
        })


class PlatformMeAPIView(APIView):
    """Devuelve el perfil local asociado al JWT central que hizo la petición."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        claims = request.auth if isinstance(request.auth, dict) else {}
        return Response(
            {
                "usuario": UserSerializer(request.user).data,
                "plataforma": {
                    "usuarioExternoId": claims.get("sub"),
                    "nombreUsuario": claims.get("nombreUsuario"),
                    "roles": claims.get("roles", []),
                    "permisos": claims.get("permisos", []),
                },
            }
        )


class PlatformAdminIdentityAPIView(APIView):
    """Sincroniza la identidad local del administrador con un JWT central válido.

    Es una reparación explícita para instalaciones donde el UUID central cambió
    después de haber creado el usuario local ``admin``. No crea usuarios ni
    aplica la regla a otros nombres de usuario.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    # Este puente valida explícitamente el JWT central; no debe competir con
    # el límite destinado a consultas públicas por IP.
    throttle_classes = []

    def post(self, request):
        header = request.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise AuthenticationFailed("Se requiere un JWT central válido.")

        claims = PlatformJWTAuthentication()._decode_and_verify(token.strip())
        if claims.get("nombreUsuario") != "admin":
            raise AuthenticationFailed("Esta reparación está disponible únicamente para admin.")
        try:
            external_user_id = UUID(str(claims["sub"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthenticationFailed("El token no contiene un sub UUID válido.") from exc

        User = get_user_model()
        with transaction.atomic():
            admin = User.objects.select_for_update().filter(
                username="admin", is_active=True, role="admin"
            ).first()
            if admin is None:
                raise AuthenticationFailed("No existe un administrador local activo llamado admin.")
            admin.usuario_externo_id = external_user_id
            admin.save(update_fields=["usuario_externo_id", "updated_at"])
        return Response({"vinculado": True})


class PlatformAdminHandoffAPIView(APIView):
    """Abre la sesión local de Monitores para una identidad central vinculada."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    # El JWT central se comprueba dentro de ``post``. Al no usar una clase de
    # autenticación DRF, el límite anónimo lo clasificaba erróneamente como
    # tráfico público y terminaba bloqueando el cambio entre aplicaciones.
    throttle_classes = []

    def post(self, request):
        header = request.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise AuthenticationFailed("Se requiere un JWT central válido.")
        claims = PlatformJWTAuthentication()._decode_and_verify(token.strip())

        try:
            external_user_id = UUID(str(claims["sub"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthenticationFailed("El token no contiene un sub UUID válido.") from exc
        admin = get_user_model().objects.filter(
            usuario_externo_id=external_user_id, is_active=True
        ).first()
        if admin is None:
            raise AuthenticationFailed("La identidad de Aulas no está vinculada ni habilitada en Monitores.")
        login(request, admin)
        return Response({"iniciado": True})
