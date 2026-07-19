"""TLS certificate expiry capture, the daily sweep and the API surface.

Certificate state is denormalized onto ``Monitor``: ``capture_cert_expiry``
reads notAfter off the live transport of an HTTPS uptime check (no extra
network I/O), ``save_monitor_checks`` persists it, and ``sweep_cert_expiry``
alerts once per distinct expiry via the ``cached_cert_warning_sent_for``
latch.
"""

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from unittest import mock

from aioresponses import aioresponses
from asgiref.sync import async_to_sync
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from apps.alerts.constants import RecipientType
from sentinel.test_utils.test_case import SentinelTestCaseMixin

from ..constants import MonitorType
from ..models import Monitor
from ..tasks import perform_checks, sweep_cert_expiry
from ..utils import capture_cert_expiry

TEST_URL = "https://example.com"


def fake_response(peer_cert):
    """A minimal stand-in for an aiohttp response with a live TLS transport."""
    ssl_object = SimpleNamespace(getpeercert=lambda: peer_cert)
    transport = SimpleNamespace(
        get_extra_info=lambda key: ssl_object if key == "ssl_object" else None
    )
    return SimpleNamespace(connection=SimpleNamespace(transport=transport))


class CaptureCertExpiryTestCase(TransactionTestCase):
    def test_capture_cert_expiry_from_response(self):
        monitor = {"id": 1}
        capture_cert_expiry(
            monitor, fake_response({"notAfter": "Jun  1 12:00:00 2027 GMT"})
        )
        self.assertEqual(
            monitor["cert_expires_at"],
            datetime(2027, 6, 1, 12, 0, tzinfo=dt_timezone.utc),
        )

    def test_capture_cert_expiry_never_raises(self):
        def raising_transport():
            def boom(key):
                raise RuntimeError("transport gone")

            return SimpleNamespace(
                connection=SimpleNamespace(
                    transport=SimpleNamespace(get_extra_info=boom)
                )
            )

        responses = [
            SimpleNamespace(connection=None),
            SimpleNamespace(connection=SimpleNamespace(transport=None)),
            SimpleNamespace(
                connection=SimpleNamespace(
                    transport=SimpleNamespace(get_extra_info=lambda key: None)
                )
            ),
            raising_transport(),
            fake_response({}),
            fake_response({"notAfter": "not a date"}),
            fake_response({"notAfter": None}),
        ]
        for response in responses:
            with self.subTest(response=response):
                monitor = {"id": 1}
                capture_cert_expiry(monitor, response)
                self.assertNotIn("cert_expires_at", monitor)


class CertExpiryCheckTestCase(SentinelTestCaseMixin, TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from sentinel.partition_manager import PartitionManager

        manager = PartitionManager()
        start_date = timezone.now().replace(
            hour=0, minute=0, second=0, microsecond=0
        ) - timedelta(days=1)
        manager.create_partitions_for_date_range(
            parent_table="uptime_monitorcheck",
            start_date=start_date,
            end_date=start_date + timedelta(days=7),
            partition_interval="DAY",
            key_type="uuid7",
        )

    def setUp(self):
        self.create_logged_in_user()

    def make_monitor(self, **kwargs):
        kwargs.setdefault("url", TEST_URL)
        kwargs.setdefault("monitor_type", MonitorType.GET)
        kwargs.setdefault("expected_status", 200)
        with mock.patch("apps.uptime.tasks.perform_checks"):
            return baker.make(
                Monitor,
                organization=self.organization,
                project=self.project,
                **kwargs,
            )

    @aioresponses()
    def test_check_stays_up_when_cert_read_fails(self, mocked):
        """A cert introspection failure must never mark a healthy monitor down."""
        monitor = self.make_monitor()
        mocked.get(TEST_URL, status=200)
        with mock.patch(
            "apps.uptime.utils._parse_not_after", side_effect=RuntimeError("boom")
        ):
            async_to_sync(perform_checks.func)([monitor.id])
        monitor.refresh_from_db()
        self.assertIs(monitor.cached_is_up, True)

    @aioresponses()
    def test_cert_expiry_persisted_and_preserved(self, mocked):
        monitor = self.make_monitor()
        expires = timezone.now() + timedelta(days=30)

        def capture(monitor_dict, response):
            monitor_dict["cert_expires_at"] = expires

        mocked.get(TEST_URL, status=200)
        with mock.patch("apps.uptime.utils.capture_cert_expiry", side_effect=capture):
            async_to_sync(perform_checks.func)([monitor.id])
        monitor.refresh_from_db()
        self.assertEqual(monitor.cached_cert_expires_at, expires)

        # A later check that reads no cert must not null the stored value.
        mocked.get(TEST_URL, status=200)
        async_to_sync(perform_checks.func)([monitor.id])
        monitor.refresh_from_db()
        self.assertEqual(monitor.cached_cert_expires_at, expires)


class CertExpirySweepTestCase(SentinelTestCaseMixin, TransactionTestCase):
    def setUp(self):
        self.create_logged_in_user()

    def make_monitor(self, **kwargs):
        kwargs.setdefault("url", TEST_URL)
        kwargs.setdefault("monitor_type", MonitorType.GET)
        kwargs.setdefault("enabled", True)
        kwargs.setdefault("cert_expiry_alert_days", 14)
        with mock.patch("apps.uptime.tasks.perform_checks"):
            return baker.make(
                Monitor,
                organization=self.organization,
                project=self.project,
                **kwargs,
            )

    @mock.patch(
        "apps.uptime.tasks.send_cert_expiry_notification.aenqueue",
        new_callable=mock.AsyncMock,
    )
    def test_sweep_alerts_once(self, mocked):
        expires = timezone.now() + timedelta(days=5)
        monitor = self.make_monitor(cached_cert_expires_at=expires)

        async_to_sync(sweep_cert_expiry.func)()
        self.assertEqual(mocked.await_count, 1)
        monitor.refresh_from_db()
        self.assertEqual(
            monitor.cached_cert_warning_sent_for, monitor.cached_cert_expires_at
        )

        # A second sweep with the same expiry must not re-alert.
        async_to_sync(sweep_cert_expiry.func)()
        self.assertEqual(mocked.await_count, 1)

    @mock.patch(
        "apps.uptime.tasks.send_cert_expiry_notification.aenqueue",
        new_callable=mock.AsyncMock,
    )
    def test_sweep_rearms_after_renewal(self, mocked):
        monitor = self.make_monitor(
            cached_cert_expires_at=timezone.now() + timedelta(days=5)
        )
        async_to_sync(sweep_cert_expiry.func)()
        self.assertEqual(mocked.await_count, 1)

        # A renewal that is still inside the warning window re-arms the alert.
        # Written via update() so Monitor.save()'s on_commit check dispatch
        # does not fire for what is only a cert renewal.
        Monitor.objects.filter(pk=monitor.pk).update(
            cached_cert_expires_at=timezone.now() + timedelta(days=3)
        )
        async_to_sync(sweep_cert_expiry.func)()
        self.assertEqual(mocked.await_count, 2)

        # A renewal well outside the window alerts no further.
        Monitor.objects.filter(pk=monitor.pk).update(
            cached_cert_expires_at=timezone.now() + timedelta(days=90)
        )
        async_to_sync(sweep_cert_expiry.func)()
        self.assertEqual(mocked.await_count, 2)

    @mock.patch(
        "apps.uptime.tasks.send_cert_expiry_notification.aenqueue",
        new_callable=mock.AsyncMock,
    )
    def test_sweep_alerts_expired_cert(self, mocked):
        monitor = self.make_monitor(
            cached_cert_expires_at=timezone.now() - timedelta(days=2)
        )
        async_to_sync(sweep_cert_expiry.func)()
        self.assertEqual(mocked.await_count, 1)
        self.assertEqual(mocked.await_args[0][0], monitor.id)
        self.assertEqual(monitor.cert_status, "expired")

    def test_expired_cert_copy_has_no_negative_day_count(self):
        from ..webhooks import send_cert_expiry_as_webhook

        monitor = self.make_monitor(
            cached_cert_expires_at=timezone.now() - timedelta(days=2)
        )
        recipient = baker.make(
            "alerts.AlertRecipient",
            recipient_type=RecipientType.GENERAL_WEBHOOK,
            url="https://example.com/hook",
        )
        with mock.patch(
            "apps.uptime.webhooks.send_webhook", new_callable=mock.AsyncMock
        ) as send:
            async_to_sync(send_cert_expiry_as_webhook)(
                recipient, monitor.id, monitor.cached_cert_expires_at, -2
            )
        subject = send.await_args[0][1]
        message = send.await_args[0][2][0].text
        self.assertIn("Expired", subject)
        self.assertIn("expired on", message)
        self.assertNotIn("-2", message)

    @mock.patch(
        "apps.uptime.tasks.send_cert_expiry_notification.aenqueue",
        new_callable=mock.AsyncMock,
    )
    def test_sweep_skips_disabled_and_non_https(self, mocked):
        soon = timezone.now() + timedelta(days=1)
        # Alerts disabled for this monitor.
        self.make_monitor(cached_cert_expires_at=soon, cert_expiry_alert_days=0)
        # Monitor turned off entirely.
        self.make_monitor(cached_cert_expires_at=soon, enabled=False)
        # Plain http has no captured certificate at all.
        self.make_monitor(url="http://example.com", cached_cert_expires_at=None)

        async_to_sync(sweep_cert_expiry.func)()
        mocked.assert_not_awaited()


class CertStatusModelTestCase(TransactionTestCase):
    def test_cert_status(self):
        monitor = Monitor(url="http://example.com", cert_expiry_alert_days=14)
        self.assertEqual(monitor.cert_status, "none")
        self.assertIsNone(monitor.cert_days_remaining)

        monitor.url = TEST_URL
        self.assertEqual(monitor.cert_status, "unknown")

        monitor.cached_cert_expires_at = timezone.now() + timedelta(days=90)
        self.assertEqual(monitor.cert_status, "ok")

        monitor.cached_cert_expires_at = timezone.now() + timedelta(days=5)
        self.assertEqual(monitor.cert_status, "warning")
        self.assertEqual(monitor.cert_days_remaining, 4)

        monitor.cached_cert_expires_at = timezone.now() - timedelta(days=1)
        self.assertEqual(monitor.cert_status, "expired")

        # A 0 threshold disables the warning badge but not the expired one.
        monitor.cert_expiry_alert_days = 0
        self.assertEqual(monitor.cert_status, "expired")
        monitor.cached_cert_expires_at = timezone.now() + timedelta(days=1)
        self.assertEqual(monitor.cert_status, "ok")


class CertExpiryAPITestCase(SentinelTestCaseMixin, TransactionTestCase):
    def setUp(self):
        self.create_logged_in_user()
        self.list_url = reverse("api:list_monitors", args=[self.organization.slug])

    def make_monitor(self, **kwargs):
        kwargs.setdefault("monitor_type", MonitorType.GET)
        with mock.patch("apps.uptime.tasks.perform_checks"):
            return baker.make(
                Monitor,
                organization=self.organization,
                project=self.project,
                **kwargs,
            )

    def test_monitor_schema_cert_fields(self):
        http_monitor = self.make_monitor(url="http://example.com")
        detail_url = reverse(
            "api:get_monitor", args=[self.organization.slug, http_monitor.id]
        )
        data = self.client.get(detail_url).json()
        self.assertEqual(data["certStatus"], "none")
        self.assertIsNone(data["certExpiresAt"])
        self.assertIsNone(data["certDaysRemaining"])

        unknown = self.make_monitor(url=TEST_URL)
        detail_url = reverse(
            "api:get_monitor", args=[self.organization.slug, unknown.id]
        )
        self.assertEqual(self.client.get(detail_url).json()["certStatus"], "unknown")

        warning = self.make_monitor(
            url=TEST_URL,
            cert_expiry_alert_days=14,
            cached_cert_expires_at=timezone.now() + timedelta(days=3),
        )
        detail_url = reverse(
            "api:get_monitor", args=[self.organization.slug, warning.id]
        )
        data = self.client.get(detail_url).json()
        self.assertEqual(data["certStatus"], "warning")
        self.assertEqual(data["certDaysRemaining"], 2)
        self.assertIsNotNone(data["certExpiresAt"])

    def test_cert_expiry_alert_days_round_trip(self):
        data = {
            "monitorType": "Ping",
            "name": "Test",
            "url": TEST_URL,
            "expectedStatus": 200,
            "expectedBody": "",
            "interval": 60,
            "project": str(self.project.pk),
            "timeout": 25,
            "certExpiryAlertDays": 30,
        }
        with mock.patch("apps.uptime.tasks.perform_checks"):
            res = self.client.post(self.list_url, data, content_type="application/json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["certExpiryAlertDays"], 30)
        monitor = Monitor.objects.get(id=res.json()["id"])
        self.assertEqual(monitor.cert_expiry_alert_days, 30)

        detail_url = reverse(
            "api:update_monitor", args=[self.organization.slug, monitor.id]
        )
        data["certExpiryAlertDays"] = 0
        with mock.patch("apps.uptime.tasks.perform_checks"):
            res = self.client.put(detail_url, data, content_type="application/json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["certExpiryAlertDays"], 0)
