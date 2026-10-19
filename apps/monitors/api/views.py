from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models.deletion import ProtectedError
from django.db.models import Q
from rest_framework import decorators, exceptions, permissions, response, status, viewsets

from apps.common.choices import DepartmentChoices, UserRoleChoices
from apps.common.utils import normalize_text
from apps.common.pagination import OptionalPageNumberPagination
from apps.common.permissions import IsAdminOrLeader
from apps.monitors.api.serializers import MonitorSerializer, PlatformMonitorProvisionSerializer, SemesterResetSerializer
from apps.monitors.models import AcademicSemester, Monitor
from apps.monitors.platform_client import verify_platform_admin_password
from apps.monitors.selectors import visible_monitors_for_user
from apps.monitors.services import (
    create_monitor_with_user,
    import_monitors_from_workbook,
    reset_semester_data,
    resend_monitor_activation,
    semester_reset_preview_counts,
    update_monitor_with_user,
)


class MonitorPagination(OptionalPageNumberPagination):
    # The monitor administration view loads a complete semester at once.
    # Keep explicit pagination metadata, but do not silently omit monitors
    # after the first 20 records when the consumer requests only page 1.
    page_size = 100


class MonitorViewSet(viewsets.ModelViewSet):
    serializer_class = MonitorSerializer
    queryset = Monitor.objects.all()
    permission_classes = [IsAdminOrLeader]
    pagination_class = MonitorPagination

    def get_queryset(self):
        queryset = visible_monitors_for_user(self.request.user)

        search = self.request.query_params.get("search", "").strip()
        if search:
            for term in normalize_text(search).split():
                queryset = queryset.filter(
                    Q(normalized_full_name__contains=term)
                    | Q(full_name__icontains=term)
                    | Q(codigo_estudiante__icontains=term)
                    | Q(numero_documento__icontains=term)
                    | Q(user__email__icontains=term)
                )

        department = self.request.query_params.get("department", "").strip()
        if department:
            if department not in DepartmentChoices.values:
                return queryset.none()
            queryset = queryset.filter(department=department)

        semester = self.request.query_params.get("semester", "").strip()
        if semester == "ACTUAL":
            queryset = queryset.filter(semester__is_active=True)
        elif semester:
            queryset = queryset.filter(semester__name=semester)

        return queryset.order_by("full_name", "id")

    @decorators.action(detail=False, methods=["get"], url_path="semesters")
    def semesters(self, request):
        visible = visible_monitors_for_user(request.user)
        semesters = AcademicSemester.objects.filter(monitors__in=visible).distinct().order_by("-is_active", "-starts_on", "-created_at")
        return response.Response([
            {"name": semester.name, "is_active": semester.is_active}
            for semester in semesters
        ])

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def perform_create(self, serializer):
        if self.request.user.role != UserRoleChoices.ADMIN:
            raise permissions.PermissionDenied("Solo el administrador puede crear monitores.")
        serializer.save()

    def perform_update(self, serializer):
        if self.request.user.role != UserRoleChoices.ADMIN:
            raise permissions.PermissionDenied("Solo el administrador puede editar monitores.")
        serializer.save()

    def perform_destroy(self, instance):
        if self.request.user.role != UserRoleChoices.ADMIN:
            raise permissions.PermissionDenied("Solo el administrador puede eliminar monitores.")
        try:
            instance.delete()
        except ProtectedError as exc:
            raise exceptions.ValidationError(
                {
                    "detail": (
                        "No se puede eliminar este monitor porque tiene historial de "
                        "asistencia o registros asociados. Desactívalo para conservar "
                        "la trazabilidad."
                    )
                }
            ) from exc

    @decorators.action(detail=False, methods=["post"], url_path="provision")
    def provision(self, request):
        # El servicio aplica el límite de dependencia para los líderes.
        serializer = PlatformMonitorProvisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            monitor = create_monitor_with_user(
                full_name=data["full_name"],
                codigo_estudiante=data["codigo_estudiante"],
                email=data["email"],
                department=data["department"],
                numero_documento=data.get("numero_documento", ""),
                proyecto_curricular=data.get("proyecto_curricular", ""),
                telefono=data.get("telefono", ""),
                actor=request.user,
                confirm_repeating_monitor=data["confirm_repeating_monitor"],
            )
        except DjangoValidationError as exc:
            raise exceptions.ValidationError(exc.messages)
        return response.Response(MonitorSerializer(monitor).data, status=status.HTTP_201_CREATED)

    @decorators.action(detail=False, methods=["post"], url_path="import")
    def import_workbook(self, request):
        if request.user.role != UserRoleChoices.ADMIN:
            raise permissions.PermissionDenied("Solo el administrador puede importar monitores.")
        uploaded_file = request.FILES.get("file")
        if uploaded_file is None:
            raise exceptions.ValidationError({"file": "Selecciona un archivo Excel para importar."})
        confirm_repeating = str(request.data.get("confirm_repeating_monitors", "false")).lower() in {
            "1", "true", "on", "yes",
        }
        try:
            result = import_monitors_from_workbook(
                uploaded_file=uploaded_file,
                request=request,
                actor=request.user,
                confirm_repeating_monitors=confirm_repeating,
            )
        except DjangoValidationError as exc:
            raise exceptions.ValidationError(exc.messages) from exc
        return response.Response(
            {
                "total_rows": result.total_rows,
                "created": result.created,
                "skipped": [issue.__dict__ for issue in result.skipped],
                "errors": [issue.__dict__ for issue in result.errors],
            },
            status=status.HTTP_200_OK,
        )

    @decorators.action(detail=False, methods=["get", "post"], url_path="new-semester")
    def new_semester(self, request):
        if request.user.role != UserRoleChoices.ADMIN:
            raise exceptions.PermissionDenied("Solo el administrador puede iniciar un semestre nuevo.")
        if request.method == "GET":
            return response.Response({"preview": semester_reset_preview_counts()})

        serializer = SemesterResetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            password_valid = (
                verify_platform_admin_password(
                    authorization=request.headers.get("Authorization", ""),
                    password=data["password"],
                )
                if request.user.usuario_externo_id
                else request.user.check_password(data["password"])
            )
        except DjangoValidationError as exc:
            raise exceptions.ValidationError(exc.messages) from exc
        if not password_valid:
            raise exceptions.ValidationError({"password": ["La contraseña no coincide."]})
        try:
            result = reset_semester_data(
                new_semester_name=data["new_semester_name"].strip(),
                starts_on=data["starts_on"],
                ends_on=data["ends_on"],
            )
        except DjangoValidationError as exc:
            raise exceptions.ValidationError(exc.messages) from exc
        return response.Response({
            "archived_semester": result.archived_semester.name,
            "new_semester": result.new_semester.name,
            "starts_on": result.new_semester.starts_on,
            "ends_on": result.new_semester.ends_on,
            "affected": result.deleted_counts,
        })

    @decorators.action(detail=True, methods=["patch"], url_path="account")
    def update_account(self, request, pk=None):
        if request.user.role != UserRoleChoices.ADMIN:
            raise permissions.PermissionDenied("Solo el administrador puede editar monitores.")
        serializer = PlatformMonitorProvisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            monitor = update_monitor_with_user(
                monitor=self.get_object(),
                full_name=data["full_name"],
                codigo_estudiante=data["codigo_estudiante"],
                email=data["email"],
                department=data["department"],
                numero_documento=data["numero_documento"],
                proyecto_curricular=data["proyecto_curricular"],
                telefono=data["telefono"],
                request=request,
                actor=request.user,
                confirm_repeating_monitor=data["confirm_repeating_monitor"],
            )
        except DjangoValidationError as exc:
            raise exceptions.ValidationError(exc.messages) from exc
        return response.Response(MonitorSerializer(monitor).data)

    @decorators.action(detail=True, methods=["post"], url_path="resend-activation")
    def resend_activation(self, request, pk=None):
        if request.user.role != UserRoleChoices.ADMIN:
            raise permissions.PermissionDenied("Solo el administrador puede reenviar correos de activación.")
        try:
            sent = resend_monitor_activation(monitor=self.get_object(), request=request)
        except DjangoValidationError as exc:
            raise exceptions.ValidationError(exc.messages) from exc
        if not sent:
            raise exceptions.ValidationError({"detail": "No fue posible preparar el correo de activación para este monitor."})
        return response.Response({"detail": "Correo de activación enviado correctamente."})
