import socket
from datetime import timedelta
from typing import Annotated, Literal
from urllib.parse import urlparse

from annotated_types import Ge, Le
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.urls import reverse
from ninja import ModelSchema
from ninja.errors import ValidationError
from pydantic import ConfigDict, model_validator

from sentinel.schema import CamelSchema

from .constants import HTTP_MONITOR_TYPES, MonitorType
from .models import Monitor, MonitorCheck, StatusPage
from .utils import is_ip_blocked


class MonitorCheckSchema(CamelSchema, ModelSchema):
    class Meta:
        model = MonitorCheck
        fields = ["is_up", "start_check", "reason"]


class MonitorCheckResponseTimeSchema(MonitorCheckSchema, ModelSchema):
    """Monitor check with response time. Used in Monitors detail api and monitor checks list"""

    class Meta(MonitorCheckSchema.Meta):
        fields = MonitorCheckSchema.Meta.fields + ["response_time"]


class MonitorIn(CamelSchema, ModelSchema):
    expected_body: str
    expected_status: int | None
    interval: Annotated[int, Ge(1), Le(86400)]
    timeout: Annotated[int, Ge(1), Le(60)] | None
    confirmation_threshold: Annotated[int, Ge(1), Le(100)] = 1
    grace_period: Annotated[int, Ge(0), Le(86400)] = 0
    cert_expiry_alert_days: Annotated[int, Ge(0), Le(365)] = 14
    enabled: bool = True
    project: str | None = None

    @model_validator(mode="after")
    def validate(self):
        monitor_type = self.monitor_type
        if monitor_type == MonitorType.HEARTBEAT and not self.project:
            # Alert recipients resolve through the project
            # (AlertRecipient.alert__project__monitor), so a project-less
            # heartbeat monitor could never notify anyone.
            raise ValidationError("Project is required for Heartbeat monitors")

        if self.url == "" and monitor_type in HTTP_MONITOR_TYPES + (MonitorType.SSL,):
            raise ValidationError("URL is required for " + monitor_type)

        if monitor_type in HTTP_MONITOR_TYPES:
            try:
                URLValidator()(self.url)
            except DjangoValidationError as err:
                raise ValidationError("Invalid Url") from err

            if not settings.SENTINEL_UPTIME_ALLOW_PRIVATE_IPS:
                try:
                    parsed = urlparse(self.url)
                    hostname = parsed.hostname
                    if hostname:
                        # Check IP literal
                        try:
                            if is_ip_blocked(hostname):
                                raise ValidationError(
                                    "URLs targeting private/internal IPs are not allowed"
                                )
                        except ValueError:
                            pass
                        # Resolve and check
                        for info in socket.getaddrinfo(hostname, None):
                            if is_ip_blocked(info[4][0]):
                                raise ValidationError(
                                    "URLs targeting private/internal IPs are not allowed"
                                )
                except (socket.gaierror, OSError):
                    pass  # DNS resolution failure is not an SSRF concern

        if self.expected_status is None and monitor_type in [
            MonitorType.GET,
            MonitorType.POST,
        ]:
            raise ValidationError("Expected status is required for " + monitor_type)

        if monitor_type == MonitorType.PORT:
            url = self.url.replace("http://", "//", 1)
            if not url.startswith("//"):
                url = "//" + url
            parsed_url = urlparse(url)
            message = "Invalid Port URL, expected hostname and port"
            try:
                if not all([parsed_url.hostname, parsed_url.port]):
                    raise ValidationError(message)
            except ValueError as err:
                raise ValidationError(message) from err
            self.url = f"{parsed_url.hostname}:{parsed_url.port}"

        if (
            monitor_type == MonitorType.PORT
            and not settings.SENTINEL_UPTIME_ALLOW_PRIVATE_IPS
        ):
            hostname = self.url.split(":")[0]
            try:
                for info in socket.getaddrinfo(hostname, None):
                    if is_ip_blocked(info[4][0]):
                        raise ValidationError(
                            "URLs targeting private/internal IPs are not allowed"
                        )
            except (socket.gaierror, OSError):
                pass

        return self

    class Meta:
        model = Monitor
        fields = [
            "monitor_type",
            "name",
            "url",
            "interval",
            "confirmation_threshold",
            "grace_period",
            "cert_expiry_alert_days",
            "enabled",
        ]


class MonitorSchema(CamelSchema, ModelSchema):
    project_id: str | None
    environment_id: int | None
    is_up: bool | None
    last_change: str | None
    heartbeat_endpoint: str | None
    status: Literal["up", "down", "never"]
    last_check_in: str | None
    expected_next_check_in: str | None
    ping_url: str | None
    cert_expires_at: str | None
    cert_days_remaining: int | None
    cert_status: Literal["none", "unknown", "ok", "warning", "expired"]
    project_name: str | None = None
    env_name: str | None = None
    checks: list[MonitorCheckSchema]
    organization_id: int
    monitor_type: MonitorType

    class Meta:
        model = Monitor
        fields = [
            "id",
            "monitor_type",
            "endpoint_id",
            "created",
            "name",
            "url",
            "expected_status",
            "expected_body",
            "interval",
            "timeout",
            "confirmation_threshold",
            "grace_period",
            "cert_expiry_alert_days",
            "enabled",
            "cached_last_check_in",
        ]

    model_config = ConfigDict(coerce_numbers_to_str=True)

    @staticmethod
    def resolve_is_up(obj):
        return obj.latest_is_up

    @staticmethod
    def resolve_last_change(obj):
        if obj.last_change:
            return obj.last_change.isoformat().replace("+00:00", "Z")

    @staticmethod
    def resolve_heartbeat_endpoint(obj):
        if obj.endpoint_id:
            return settings.SENTINEL_URL.geturl() + reverse(
                "api:heartbeat_check",
                kwargs={
                    "organization_slug": obj.organization.slug,
                    "endpoint_id": obj.endpoint_id,
                },
            )

    @staticmethod
    def resolve_status(obj):
        if obj.latest_is_up is True:
            return "up"
        if obj.latest_is_up is False:
            return "down"
        return "never"

    @staticmethod
    def resolve_last_check_in(obj):
        if obj.cached_last_check_in:
            return obj.cached_last_check_in.isoformat().replace("+00:00", "Z")

    @staticmethod
    def resolve_expected_next_check_in(obj):
        """Grace period is slack, not schedule, so it is excluded here."""
        if obj.cached_last_check_in:
            return (
                (obj.cached_last_check_in + timedelta(seconds=obj.interval))
                .isoformat()
                .replace("+00:00", "Z")
            )

    @staticmethod
    def resolve_ping_url(obj):
        if obj.endpoint_id:
            return settings.SENTINEL_URL.geturl() + reverse(
                "heartbeat_ping", kwargs={"token": obj.endpoint_id}
            )

    @staticmethod
    def resolve_cert_expires_at(obj):
        if obj.cached_cert_expires_at and obj.is_https:
            return obj.cached_cert_expires_at.isoformat().replace("+00:00", "Z")

    @staticmethod
    def resolve_cert_days_remaining(obj):
        if obj.is_https:
            return obj.cert_days_remaining

    @staticmethod
    def resolve_cert_status(obj):
        return obj.cert_status

    @staticmethod
    def resolve_project_name(obj):
        if obj.project:
            return obj.project.name


class MonitorDetailSchema(MonitorSchema):
    checks: list[MonitorCheckResponseTimeSchema]


class StatusPageIn(CamelSchema, ModelSchema):
    is_public: bool = False

    class Meta:
        model = StatusPage
        fields = ["name"]


class StatusPageSchema(StatusPageIn, ModelSchema):
    monitors: list[MonitorSchema]

    class Meta(StatusPageIn.Meta):
        fields = ["name", "slug", "is_public"]
