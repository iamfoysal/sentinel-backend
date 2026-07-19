"""Rejection statistics counters.

Covers the worker-side upsert into the partitioned
``projects_projecteventrejectionhourlystatistic`` table and the two
highest-value request paths: a throttled envelope POST (rate_limited) and a
malformed supported item payload (invalid).
"""

import json
import uuid
from datetime import timedelta

from django.core.cache import cache
from django.tasks import task_backends
from django.urls import reverse
from django.utils import timezone

from apps.projects.models import ProjectEventRejectionHourlyStatistic

from ..rejection_stats import (
    RejectionCategory,
    RejectionReason,
    record_rejected_events,
)
from .utils import EventIngestTestCase, run_async_closing


def rejection_message(
    project,
    reason: RejectionReason,
    category: RejectionCategory = RejectionCategory.ERROR,
    received=None,
    count: int = 1,
) -> dict:
    """A batched vtasks message as count_rejected enqueues it."""
    return {
        "args": [
            {
                "project_id": project.id,
                "organization_id": project.organization_id,
                "category": int(category),
                "reason": int(reason),
                "count": count,
                "received": (received or timezone.now()).isoformat(),
            }
        ]
    }


class RecordRejectedEventsTestCase(EventIngestTestCase):
    def test_upsert_two_hours_two_reasons(self):
        hour = timezone.now().replace(minute=0, second=0, microsecond=0)
        # Use the next hour (not the previous) so both rows stay inside the
        # partition window the migration created from the start of this week.
        next_hour = hour + timedelta(hours=1)
        batch = [
            rejection_message(
                self.project, RejectionReason.RATE_LIMITED, received=hour
            ),
            rejection_message(
                self.project, RejectionReason.RATE_LIMITED, received=hour, count=2
            ),
            rejection_message(self.project, RejectionReason.INVALID, received=hour),
            rejection_message(
                self.project, RejectionReason.RATE_LIMITED, received=next_hour
            ),
        ]

        run_async_closing(record_rejected_events.func, batch)

        rate_limited = ProjectEventRejectionHourlyStatistic.objects.get(
            project_id=self.project.id,
            date=hour,
            category=int(RejectionCategory.ERROR),
            reason=int(RejectionReason.RATE_LIMITED),
        )
        self.assertEqual(rate_limited.count, 3)
        self.assertEqual(rate_limited.organization_id, self.project.organization_id)
        invalid = ProjectEventRejectionHourlyStatistic.objects.get(
            project_id=self.project.id,
            date=hour,
            category=int(RejectionCategory.ERROR),
            reason=int(RejectionReason.INVALID),
        )
        self.assertEqual(invalid.count, 1)
        self.assertEqual(
            ProjectEventRejectionHourlyStatistic.objects.get(
                project_id=self.project.id,
                date=next_hour,
                category=int(RejectionCategory.ERROR),
                reason=int(RejectionReason.RATE_LIMITED),
            ).count,
            1,
        )

        # A second batch must increment via the ON CONFLICT upsert
        run_async_closing(record_rejected_events.func, batch)
        rate_limited.refresh_from_db()
        self.assertEqual(rate_limited.count, 6)

    def test_malformed_message_dropped(self):
        hour = timezone.now().replace(minute=0, second=0, microsecond=0)
        valid = rejection_message(
            self.project, RejectionReason.FILTERED, RejectionCategory.LOG, hour
        )
        poison = {"args": [{"nope": True}]}

        run_async_closing(record_rejected_events.func, [poison, valid])

        self.assertEqual(
            ProjectEventRejectionHourlyStatistic.objects.get(
                project_id=self.project.id,
                date=hour,
                category=int(RejectionCategory.LOG),
                reason=int(RejectionReason.FILTERED),
            ).count,
            1,
        )


class EnvelopeRejectionCountersTestCase(EventIngestTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.url = reverse("event_envelope", args=[self.project.id]) + self.params

    def rejection_rows(self):
        return list(
            ProjectEventRejectionHourlyStatistic.objects.filter(
                project_id=self.project.id
            )
        )

    def test_org_throttle_counts_rate_limited(self):
        self.organization.event_throttle_rate = 100
        self.organization.save()

        res = self.client.post(self.url, "{}", content_type="application/json")
        self.assertEqual(res.status_code, 429)
        task_backends["default"].flush_batches()

        rows = self.rejection_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].category, int(RejectionCategory.ERROR))
        self.assertEqual(rows[0].reason, int(RejectionReason.RATE_LIMITED))
        self.assertEqual(rows[0].count, 1)
        self.assertEqual(rows[0].organization_id, self.organization.id)

        # Second request is rejected from the throttle cache and must still
        # be counted (ids are carried in the cached value).
        res = self.client.post(self.url, "{}", content_type="application/json")
        self.assertEqual(res.status_code, 429)
        task_backends["default"].flush_batches()
        rows = self.rejection_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].count, 2)

    def test_malformed_event_item_counts_invalid(self):
        envelope = "\n".join(
            [
                json.dumps(
                    {
                        "event_id": uuid.uuid4().hex,
                        "sent_at": timezone.now().isoformat(),
                    }
                ),
                json.dumps({"type": "event"}),
                json.dumps({"timestamp": ["not", "a", "timestamp"]}),
            ]
        )

        res = self.client.post(
            self.url, envelope, content_type="application/x-sentry-envelope"
        )
        self.assertEqual(res.status_code, 200)
        task_backends["default"].flush_batches()

        rows = self.rejection_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].category, int(RejectionCategory.ERROR))
        self.assertEqual(rows[0].reason, int(RejectionReason.INVALID))
        self.assertEqual(rows[0].count, 1)
