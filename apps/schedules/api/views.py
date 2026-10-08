from hashlib import sha256

from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from rest_framework import decorators, response, status, viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.common.choices import DepartmentChoices, UserRoleChoices
from apps.common.pagination import OptionalPageNumberPagination
from apps.common.permissions import IsAdminOrLeader
from apps.common.utils import normalize_text
from apps.monitors.models import AcademicSemester
from apps.monitors.selectors import visible_monitors_for_user
from apps.schedules.selectors import visible_schedule_exceptions_for_user
from apps.schedules.api.serializers import ScheduleExceptionSerializer, ScheduleSerializer
from apps.schedules.models import Schedule, ScheduleException
from apps.schedules.services import (
    delete_schedule_exception,
    import_schedule_rows_from_workbook,
    save_schedule_exception,
)


class ScheduleViewSet(viewsets.ModelViewSet):
    serializer_class = ScheduleSerializer
    queryset = Schedule.objects.select_related("monitor")
    permission_classes = [IsAdminOrLeader]
    pagination_class = OptionalPageNumberPagination
    cache_timeout = 300
    cache_version_key = "schedules:list:version"

    def _cache_key(self):
        version = cache.get_or_set(self.cache_version_key, 1)
        query = self.request.query_params.urlencode()
        fingerprint = sha256(query.encode("utf-8")).hexdigest()
        return f"schedules:list:{version}:{self.request.user.pk}:{fingerprint}"

    @classmethod
    def _invalidate_list_cache(cls):
        try:
            cache.incr(cls.cache_version_key)
        except ValueError:
            cache.set(cls.cache_version_key, 1)

    def list(self, request, *args, **kwargs):
        key = self._cache_key()
        cached = cache.get(key)
        if cached is not None:
            return response.Response(cached)

        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            data = self.get_serializer(page, many=True).data
            result = self.get_paginated_response(data)
        else:
            result = response.Response(self.get_serializer(queryset, many=True).data)
        cache.set(key, result.data, self.cache_timeout)
        return result

    def get_queryset(self):
        monitors = visible_monitors_for_user(self.request.user)
        queryset = self.queryset.filter(monitor__in=monitors)

        search = next(
            (
                self.request.query_params.get(parameter, "").strip()
                for parameter in ("search", "query", "q")
                if self.request.query_params.get(parameter, "").strip()
            ),
            "",
        )
        if search:
            for term in normalize_text(search).split():
                queryset = queryset.filter(
                    Q(monitor__normalized_full_name__contains=term)
                    | Q(monitor__codigo_estudiante__icontains=term)
                    | Q(monitor__numero_documento__icontains=term)
                    | Q(monitor__user__email__icontains=term)
                )

        department = self.request.query_params.get(
            "department",
            self.request.query_params.get("dependencia", ""),
        ).strip()
        if department and department not in {"all", "todos", "todas"}:
            if department not in DepartmentChoices.values:
                return queryset.none()
            queryset = queryset.filter(monitor__department=department)

        monitor_status = self.request.query_params.get(
            "monitor_status",
            self.request.query_params.get(
                "monitor_is_active",
                self.request.query_params.get("status", self.request.query_params.get("estado", "")),
            ),
        ).strip().lower()
        if monitor_status in {"active", "activo", "activos", "true", "1"}:
            queryset = queryset.filter(monitor__is_active=True)
        elif monitor_status in {"inactive", "inactivo", "inactivos", "false", "0"}:
            queryset = queryset.filter(monitor__is_active=False)
        elif monitor_status and monitor_status not in {"all", "todos"}:
            return queryset.none()

        return queryset.order_by(
            "monitor__full_name", "weekday", "start_time", "id"
        )

    def perform_create(self, serializer):
        monitor = serializer.validated_data["monitor"]
        if self.request.user.role != UserRoleChoices.ADMIN and monitor.department != self.request.user.department:
            raise PermissionDenied("No puedes crear horarios para otra dependencia.")
        serializer.save(is_active=True)
        self._invalidate_list_cache()

    def perform_update(self, serializer):
        monitor = serializer.instance.monitor
        if self.request.user.role != UserRoleChoices.ADMIN and monitor.department != self.request.user.department:
            raise PermissionDenied("No puedes editar horarios de otra dependencia.")
        serializer.save()
        self._invalidate_list_cache()

    def perform_destroy(self, instance):
        instance.delete()
        self._invalidate_list_cache()

    @decorators.action(detail=False, methods=["post"], url_path="import")
    def import_workbook(self, request):
        uploaded_file = request.FILES.get("file")
        if uploaded_file is None:
            raise ValidationError({"file": "Selecciona un archivo Excel para importar."})
        try:
            result = import_schedule_rows_from_workbook(
                uploaded_file=uploaded_file,
                actor=request.user,
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages) from exc
        self._invalidate_list_cache()
        return response.Response(
            {
                "total_rows": result.total_rows,
                "created": result.created,
                "skipped": [issue.__dict__ for issue in result.skipped],
                "errors": [issue.__dict__ for issue in result.errors],
            },
            status=status.HTTP_200_OK,
        )


class ScheduleExceptionViewSet(viewsets.ModelViewSet):
    serializer_class = ScheduleExceptionSerializer
    queryset = ScheduleException.objects.all()
    permission_classes = [IsAdminOrLeader]

    def get_queryset(self):
        return visible_schedule_exceptions_for_user(self.request.user)

    @decorators.action(detail=False, methods=["get"], url_path="active-semester")
    def active_semester(self, request):
        semester = AcademicSemester.objects.filter(is_active=True).first()
        if semester is None:
            return response.Response(
                {"detail": "No hay un semestre académico activo."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return response.Response(
            {
                "name": semester.name,
                "starts_on": semester.starts_on,
                "ends_on": semester.ends_on,
            }
        )

    @staticmethod
    def _service_data(serializer):
        data = dict(serializer.validated_data)
        instance = serializer.instance
        for field in (
            "name", "description", "start_date", "end_date", "department",
            "ignore_lateness", "approve_overtime", "is_active", "all_semester", "semester",
        ):
            if field not in data and instance is not None:
                data[field] = getattr(instance, field)
        if "monitors" not in data and instance is not None:
            data["monitors"] = instance.monitors.all()
        if "schedules" not in data and instance is not None:
            data["schedules"] = instance.schedules.all()
        if instance is None:
            # Los campos opcionales del modelo pueden no aparecer en
            # validated_data. El servicio requiere valores explícitos para
            # aplicar sus validaciones de alcance en vez de producir TypeError.
            data.setdefault("description", "")
            data.setdefault("monitors", [])
            data.setdefault("schedules", [])
            data.setdefault("all_semester", False)
            data.setdefault("department", None)
            data.setdefault("ignore_lateness", True)
            data.setdefault("approve_overtime", False)
            data["is_active"] = True
        return data

    def perform_create(self, serializer):
        try:
            serializer.instance, _ = save_schedule_exception(
                actor=self.request.user,
                **self._service_data(serializer),
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages)

    def perform_update(self, serializer):
        try:
            serializer.instance, _ = save_schedule_exception(
                actor=self.request.user,
                instance=serializer.instance,
                **self._service_data(serializer),
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages)

    def perform_destroy(self, instance):
        try:
            delete_schedule_exception(actor=self.request.user, exception=instance)
        except DjangoValidationError as exc:
            raise ValidationError(exc.messages)
