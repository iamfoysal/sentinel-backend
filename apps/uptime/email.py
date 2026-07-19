from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _

from sentinel.email import DetailEmail

from .constants import MonitorType
from .models import Monitor, MonitorCheck

User = get_user_model()


class MonitorEmail(DetailEmail):
    html_template_name = "uptime/uptime-drip.html"
    text_template_name = "uptime/alert.txt"
    subject_template_name = "uptime/alert-subject.txt"
    model = MonitorCheck
    went_down = True
    last_change = None

    def get_object(self, queryset=None):
        pk = self.kwargs.get("pk")
        if isinstance(pk, (list, tuple)):
            return self.model.objects.get(id=pk[0], organization_id=pk[1])
        return super().get_object(queryset)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        monitor = self.object.monitor
        project = getattr(monitor, "project", None)
        org = getattr(project, "organization", None) or getattr(
            monitor, "organization", None
        )
        base_url = settings.SENTINEL_URL.geturl()

        context["sentinel_hostname"] = settings.SENTINEL_URL.hostname
        context["monitor_name"] = monitor.name
        context["monitor_url"] = monitor.url
        context["org_name"] = org.name
        context["org_slug"] = org.slug
        # Heartbeat monitors may have no project (Monitor.project is nullable).
        if project is not None:
            context["project_id"] = project.id
            context["project_name"] = project.name
            context["project_slug"] = project.slug
            context["project_notification_settings_link"] = (
                f"{base_url}/{org.slug}/settings/projects/{project.slug}"
            )

        context["monitor_link"] = monitor.get_detail_url()
        context["is_heartbeat"] = monitor.monitor_type == MonitorType.HEARTBEAT

        if self.object.reason:
            context["reason"] = self.object.get_reason_display

        context["start_check"] = self.object.start_check

        if context["is_heartbeat"]:
            if self.went_down:
                context["status_msg"] = _("missed its expected check-in")
            else:
                context["status_msg"] = _("has resumed checking in")
        elif self.went_down:
            context["status_msg"] = _("is down")
        else:
            context["status_msg"] = _("is back up")

        return context

    def get_users(self):
        return User.objects.uptime_monitor_recipients(self.object.monitor)


class MonitorCertExpiryEmail(DetailEmail):
    """TLS certificate expiry warning. Keyed on Monitor, not MonitorCheck."""

    html_template_name = "uptime/cert-expiry-drip.html"
    text_template_name = "uptime/cert-expiry.txt"
    subject_template_name = "uptime/cert-expiry-subject.txt"
    model = Monitor
    expires_at = None
    days_remaining = 0

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        monitor = self.object
        org = getattr(monitor.project, "organization", None) or monitor.organization
        context["sentinel_hostname"] = settings.SENTINEL_URL.hostname
        context["monitor_name"] = monitor.name
        context["monitor_url"] = monitor.url
        context["monitor_link"] = monitor.get_detail_url()
        context["org_name"] = org.name
        context["org_slug"] = org.slug
        context["expires_at"] = self.expires_at
        context["days_remaining"] = self.days_remaining
        context["is_expired"] = self.days_remaining < 0
        return context

    def get_users(self):
        return User.objects.uptime_monitor_recipients(self.object)
