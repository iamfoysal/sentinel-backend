"""Heartbeat monitor check-ins, grace period and the overdue sweep.

Heartbeat monitors are an extension of ``apps/uptime``: the short
``/api/heartbeat/<token>/`` ping enqueues a batched check-in instead of
writing inline, and ``dispatch_checks``/``fetch`` treat a monitor as down
once ``interval + grace_period`` elapses without one.
"""

import uuid
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest import mock

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from sentinel.test_utils.test_case import SentinelTestCaseMixin

from ..constants import MonitorType
from ..models import Monitor
from ..tasks import dispatch_checks, perform_checks, record_heartbeat_check_ins


def check_in_batch(monitor, received=None) -> list:
    """A batched vtasks payload as heartbeat_ping_view enqueues it."""
    return [
        {
            "args": [
                {
                    "monitor_id": monitor.id,
                    "organization_id": monitor.organization_id,
                    "received": (received or timezone.now()).isoformat(),
                }
            ]
        }
    ]


class HeartbeatTestCase(SentinelTestCaseMixin, TransactionTestCase):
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
        # The ping view caches token -> monitor lookups process-wide.
        cache.clear()

    def make_monitor(self, **kwargs):
        kwargs.setdefault("interval", 60)
        kwargs.setdefault("url", "")
        return baker.make(
            Monitor,
            monitor_type=MonitorType.HEARTBEAT,
            organization=self.organization,
            project=self.project,
            **kwargs,
        )

    def ping_url(self, monitor):
        return reverse("heartbeat_ping", kwargs={"token": monitor.endpoint_id})

    def ping(self, monitor, method="get"):
        """Ping the short endpoint and return the enqueued task payload."""
        with mock.patch(
            "apps.uptime.views.record_heartbeat_check_ins.aenqueue",
            new=mock.AsyncMock(),
        ) as enqueue:
            response = getattr(self.client, method)(self.ping_url(monitor))
        return response, enqueue

    def test_ping_records_check_in(self):
        for method in ("get", "post"):
            with self.subTest(method=method):
                monitor = self.make_monitor()
                response, enqueue = self.ping(monitor, method)
                self.assertEqual(response.status_code, 202)
                enqueue.assert_awaited_once()

                message = enqueue.await_args[0][0]
                self.assertEqual(message["monitor_id"], monitor.id)
                async_to_sync(record_heartbeat_check_ins.func)([{"args": [message]}])

                monitor.refresh_from_db()
                self.assertIsNotNone(monitor.cached_last_check_in)
                self.assertIs(monitor.cached_is_up, True)
                self.assertEqual(monitor.cached_consecutive_down, 0)
                # First check-in establishes a baseline; a steady heartbeat
                # writes no rows at all.
                self.assertEqual(monitor.checks.filter(is_up=False).count(), 0)

    def test_ping_steady_monitor_writes_no_check(self):
        monitor = self.make_monitor(cached_is_up=True)
        async_to_sync(record_heartbeat_check_ins.func)(check_in_batch(monitor))
        monitor.refresh_from_db()
        self.assertIsNotNone(monitor.cached_last_check_in)
        self.assertEqual(monitor.checks.count(), 0)

    def test_ping_unknown_token_404(self):
        with mock.patch(
            "apps.uptime.views.record_heartbeat_check_ins.aenqueue",
            new=mock.AsyncMock(),
        ) as enqueue:
            response = self.client.get(
                reverse("heartbeat_ping", kwargs={"token": uuid.uuid4()})
            )
        self.assertEqual(response.status_code, 404)
        enqueue.assert_not_awaited()

    def test_ping_disabled_monitor_404(self):
        monitor = self.make_monitor(enabled=False)
        response, enqueue = self.ping(monitor)
        self.assertEqual(response.status_code, 404)
        enqueue.assert_not_awaited()

    @mock.patch(
        "apps.uptime.tasks.send_monitor_notification.aenqueue",
        new_callable=mock.AsyncMock,
    )
    def test_ping_recovers_down_monitor(self, mocked):
        monitor = self.make_monitor(
            cached_is_up=False, cached_last_change=timezone.now() - timedelta(hours=1)
        )
        async_to_sync(record_heartbeat_check_ins.func)(check_in_batch(monitor))

        monitor.refresh_from_db()
        self.assertIs(monitor.cached_is_up, True)
        self.assertEqual(monitor.cached_consecutive_down, 0)
        checks = list(monitor.checks.all())
        self.assertEqual(len(checks), 1)
        self.assertTrue(checks[0].is_up)
        self.assertTrue(checks[0].is_change)
        mocked.assert_awaited_once()
        # (monitor_id, monitor_check_pk, went_down, last_change)
        self.assertIs(mocked.await_args[0][2], False)

    @mock.patch(
        "apps.uptime.tasks.send_monitor_notification.aenqueue",
        new_callable=mock.AsyncMock,
    )
    def test_sweep_marks_overdue_monitor_down(self, mocked):
        monitor = self.make_monitor(
            interval=60,
            grace_period=30,
            confirmation_threshold=1,
            cached_is_up=True,
            cached_last_check_in=timezone.now() - timedelta(seconds=100),
        )
        async_to_sync(perform_checks.func)([monitor.id])

        monitor.refresh_from_db()
        self.assertIs(monitor.cached_is_up, False)
        mocked.assert_awaited_once()
        self.assertIs(mocked.await_args[0][2], True)

    @mock.patch(
        "apps.uptime.tasks.send_monitor_notification.aenqueue",
        new_callable=mock.AsyncMock,
    )
    def test_grace_period_suppresses_alert(self, mocked):
        monitor = self.make_monitor(
            interval=60,
            grace_period=30,
            confirmation_threshold=1,
            cached_is_up=True,
            cached_last_change=timezone.now() - timedelta(hours=1),
            cached_last_check_in=timezone.now() - timedelta(seconds=70),
        )
        async_to_sync(perform_checks.func)([monitor.id])

        monitor.refresh_from_db()
        self.assertIs(monitor.cached_is_up, True)
        mocked.assert_not_awaited()

    @mock.patch(
        "apps.uptime.tasks.send_monitor_notification.aenqueue",
        new_callable=mock.AsyncMock,
    )
    def test_never_checked_in_alerts_once(self, mocked):
        monitor = self.make_monitor(
            interval=60,
            grace_period=30,
            confirmation_threshold=1,
            cached_is_up=None,
            cached_last_check_in=None,
        )
        async_to_sync(perform_checks.func)([monitor.id])
        monitor.refresh_from_db()
        self.assertIs(monitor.cached_is_up, False)
        self.assertEqual(mocked.await_count, 1)

        # A monitor that stays silent must not alert again.
        async_to_sync(perform_checks.func)([monitor.id])
        self.assertEqual(mocked.await_count, 1)

    @mock.patch("apps.uptime.tasks.perform_checks")
    def test_disabled_monitor_not_dispatched(self, mocked):
        mocked.aenqueue = mock.AsyncMock()
        # interval=1 makes the (tick + id) % interval spread always match.
        self.make_monitor(
            interval=1,
            enabled=False,
            cached_last_check_in=timezone.now() - timedelta(hours=1),
        )
        async_to_sync(dispatch_checks.func)()
        mocked.aenqueue.assert_not_awaited()


class HeartbeatAPITestCase(SentinelTestCaseMixin, TransactionTestCase):
    def setUp(self):
        self.create_logged_in_user()

    def test_monitor_schema_ping_url_and_status(self):
        monitor = baker.make(
            Monitor,
            monitor_type=MonitorType.HEARTBEAT,
            organization=self.organization,
            project=self.project,
            url="",
            interval=300,
            grace_period=60,
            cached_is_up=True,
            cached_last_check_in=datetime(2020, 1, 1, tzinfo=dt_timezone.utc),
        )
        url = reverse("api:get_monitor", args=[self.organization.slug, monitor.id])
        data = self.client.get(url).json()

        self.assertEqual(data["status"], "up")
        self.assertEqual(data["gracePeriod"], 60)
        self.assertIs(data["enabled"], True)
        self.assertEqual(data["lastCheckIn"], "2020-01-01T00:00:00Z")
        self.assertEqual(data["expectedNextCheckIn"], "2020-01-01T00:05:00Z")
        self.assertIn(f"/api/heartbeat/{monitor.endpoint_id}/", data["pingUrl"])

    def test_never_status(self):
        monitor = baker.make(
            Monitor,
            monitor_type=MonitorType.HEARTBEAT,
            organization=self.organization,
            project=self.project,
            url="",
            cached_is_up=None,
        )
        url = reverse("api:get_monitor", args=[self.organization.slug, monitor.id])
        data = self.client.get(url).json()
        self.assertEqual(data["status"], "never")
        self.assertIsNone(data["lastCheckIn"])

    def test_heartbeat_requires_project(self):
        url = reverse("api:list_monitors", args=[self.organization.slug])
        response = self.client.post(
            url,
            {
                "monitorType": "Heartbeat",
                "name": "No project",
                "url": "",
                "interval": 60,
                "expectedStatus": None,
                "expectedBody": "",
                "timeout": None,
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 422)

    def test_list_filtered_by_monitor_type(self):
        heartbeat = baker.make(
            Monitor,
            monitor_type=MonitorType.HEARTBEAT,
            organization=self.organization,
            project=self.project,
            url="",
        )
        with mock.patch("apps.uptime.tasks.perform_checks"):
            baker.make(
                Monitor,
                monitor_type=MonitorType.GET,
                organization=self.organization,
                project=self.project,
                url="http://example.com",
            )
        url = reverse("api:list_monitors", args=[self.organization.slug])
        data = self.client.get(url, {"monitor_type": "Heartbeat"}).json()
        self.assertEqual([str(m["id"]) for m in data], [str(heartbeat.id)])


class HeartbeatCheckModelTestCase(TransactionTestCase):
    def test_heartbeat_deadline(self):
        monitor = Monitor(interval=60, grace_period=30)
        self.assertIsNone(monitor.heartbeat_deadline)
        monitor.cached_last_check_in = datetime(2020, 1, 1, tzinfo=dt_timezone.utc)
        self.assertEqual(
            monitor.heartbeat_deadline,
            datetime(2020, 1, 1, 0, 1, 30, tzinfo=dt_timezone.utc),
        )
