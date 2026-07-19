"""Hourly rejection statistics for event ingest.

Counting sites are HTTP-request-scoped, so nothing here writes to Postgres
in-request. ``count_rejected`` enqueues a tiny message on the batched
``ingest`` queue — one Valkey op, the same cost as the existing
``check_organization_throttle.aenqueue`` — and ``record_rejected_events``
aggregates each batch into a single upsert.

Category attribution rule: request-level rejections that happen before the
body is parsed cannot know the item type; they are attributed to the category
of the endpoint — envelope/store/security/minidump -> ``ERROR``, ``/v1/logs``
-> ``LOG``. Item-level rejections use the actual item type.
"""

import logging
from collections import defaultdict
from datetime import datetime
from enum import IntEnum

from django.utils import timezone
from django_vtasks import task

from apps.shared.raw_sql import execute_unnest

logger = logging.getLogger(__name__)


class RejectionCategory(IntEnum):
    ERROR = 1
    TRANSACTION = 2
    LOG = 3


class RejectionReason(IntEnum):
    RATE_LIMITED = 1
    INVALID = 2
    FILTERED = 3


async def count_rejected(
    project_id: int | None,
    organization_id: int | None,
    category: RejectionCategory,
    reason: RejectionReason,
    count: int = 1,
) -> None:
    """Fire-and-forget rejection counter. No-op when either id is unknown.

    Callers may pass ids straight from an unvalidated task message, so
    anything that is not an int (None included) is treated as unknown.
    """
    if not isinstance(project_id, int) or not isinstance(organization_id, int):
        return
    await record_rejected_events.aenqueue(
        {
            "project_id": project_id,
            "organization_id": organization_id,
            "category": int(category),
            "reason": int(reason),
            "count": count,
            "received": timezone.now().isoformat(),
        }
    )


@task(queue_name="ingest")
async def record_rejected_events(tasks: list) -> None:
    """Aggregate batched rejection counters and bulk upsert hourly rows."""
    counts: defaultdict[tuple[datetime, int, int, int, int], int] = defaultdict(int)
    for t in tasks:
        # A single malformed message must not fail the other messages
        # batched with it.
        try:
            args = t["args"][0]
            hour_received = datetime.fromisoformat(args["received"]).replace(
                minute=0, second=0, microsecond=0
            )
            key = (
                hour_received,
                args["project_id"],
                args["organization_id"],
                args["category"],
                args["reason"],
            )
            counts[key] += args["count"]
        except (KeyError, IndexError, TypeError, ValueError) as e:
            logger.warning("Dropped invalid rejection stats message", exc_info=e)

    if not counts:
        return

    data = [[*key, count] for key, count in sorted(counts.items())]

    await execute_unnest(
        sql=(
            "INSERT INTO projects_projecteventrejectionhourlystatistic "
            "(date, project_id, organization_id, category, reason, count) "
            "SELECT * FROM unnest("
            "%s::timestamptz[], %s::bigint[], %s::bigint[], "
            "%s::smallint[], %s::smallint[], %s::int[]"
            ") "
            "ON CONFLICT (project_id, organization_id, date, category, reason) "
            "DO UPDATE SET count = "
            "projects_projecteventrejectionhourlystatistic.count + EXCLUDED.count"
        ),
        value_params=data,
    )
