from collections import defaultdict
from datetime import datetime, timedelta, timezone

from asgiref.sync import sync_to_async
from django.db import connection
from django.db.models import Sum
from django.db.models.functions import TruncDay, TruncHour
from django.http import Http404
from django.shortcuts import aget_object_or_404
from ninja import Query, Router

from apps.event_ingest.rejection_stats import RejectionCategory, RejectionReason
from apps.organizations_ext.queryset_utils import get_organization_for_user
from apps.projects.models import (
    IssueEventProjectHourlyStatistic,
    LogProjectHourlyStatistic,
    Project,
    ProjectEventRejectionHourlyStatistic,
    TransactionEventProjectHourlyStatistic,
)
from sentinel.api.authentication import AuthHttpRequest
from sentinel.api.permissions import has_permission

from .schema import StatsUsageFilters, StatsUsageResponse, StatsV2Schema

router = Router()

PERIOD_DAYS = {"7d": 7, "30d": 30, "90d": 90}

ACCEPTED_STATS_MODELS = {
    "error": IssueEventProjectHourlyStatistic,
    "transaction": TransactionEventProjectHourlyStatistic,
    "log": LogProjectHourlyStatistic,
}

REJECTION_CATEGORY_VALUES = {
    "error": RejectionCategory.ERROR,
    "transaction": RejectionCategory.TRANSACTION,
    "log": RejectionCategory.LOG,
}

# Fixed reason order: rate_limited, invalid, filtered
REJECTION_REASON_NAMES = {
    int(RejectionReason.RATE_LIMITED): "rate_limited",
    int(RejectionReason.INVALID): "invalid",
    int(RejectionReason.FILTERED): "filtered",
}

EVENT_TIME_SERIES_SQL = """
SELECT gs.ts, sum(event_stat.count)
FROM generate_series(%s, %s, %s::interval) gs (ts)
LEFT JOIN projects_issueeventprojecthourlystatistic event_stat
ON event_stat.date >= gs.ts AND event_stat.date < gs.ts +  interval '1 hour'
WHERE event_stat.project_id = ANY(%s) or event_stat is null
GROUP BY gs.ts ORDER BY gs.ts;
"""
TRANSACTION_TIME_SERIES_SQL = """
SELECT gs.ts, sum(transaction_stat.count)
FROM generate_series(%s, %s, %s::interval) gs (ts)
LEFT JOIN projects_transactioneventprojecthourlystatistic transaction_stat
ON transaction_stat.date >= gs.ts AND transaction_stat.date < gs.ts +  interval '1 hour'
WHERE transaction_stat.project_id = ANY(%s) or transaction_stat is null
GROUP BY gs.ts ORDER BY gs.ts;
"""


@sync_to_async
def get_timeseries(category, start, end, interval, project_ids):
    if category == "error":
        with connection.cursor() as cursor:
            cursor.execute(
                EVENT_TIME_SERIES_SQL,
                [start, end, interval, project_ids],
            )
            return cursor.fetchall()
    else:
        with connection.cursor() as cursor:
            cursor.execute(
                TRANSACTION_TIME_SERIES_SQL,
                [start, end, interval, project_ids],
            )
            return cursor.fetchall()


@router.get("organizations/{slug:organization_slug}/stats_v2/")
@has_permission(["org:read", "org:write", "org:admin"])
async def stats_v2(
    request: AuthHttpRequest, organization_slug: str, filters: Query[StatsV2Schema]
):
    """
    Reverse engineered stats v2 endpoint. Endpoint in sentry not documented.
    Appears similar to documented sessions endpoint.
    Used by the Sentry Grafana integration.

    Used to return time series statistics.
    Submit query params start, end, and interval (defaults to 1h)
    Limits results to 1000 intervals. For example if using hours, max days would be 41
    """
    start = filters.start.replace(microsecond=0, second=0, minute=0)
    end = (filters.end + timedelta(hours=1)).replace(microsecond=0, second=0, minute=0)
    field = filters.field
    interval = filters.interval
    category = filters.category
    # Get projects that are authorized, filtered by organization, and selected by user
    # Intentionally separate SQL call to simplify raw SQL
    projects = Project.objects.filter(
        organization__slug=organization_slug,
        organization__users=request.auth.user_id,
    )
    if filters.project:
        projects = projects.filter(pk__in=filters.project)
    project_ids = [id async for id in projects.values_list("id", flat=True)]
    if not project_ids:
        raise Http404()

    series = await get_timeseries(category, start, end, interval, project_ids)

    return {
        "intervals": [
            row[0].astimezone().replace(microsecond=0).isoformat() for row in series
        ],
        "groups": [
            {
                "series": {field: [row[1] for row in series]},
            }
        ],
    }


@router.get(
    "organizations/{slug:organization_slug}/stats-usage/",
    response=StatsUsageResponse,
    by_alias=True,
)
@has_permission(["org:read", "org:write", "org:admin"])
async def stats_usage(
    request: AuthHttpRequest,
    organization_slug: str,
    filters: Query[StatsUsageFilters],
):
    """
    Accepted vs rejected event counts for an organization, bucketed over a
    fixed period: hourly for 7d, daily for 30d/90d. Accepted counts come from
    the per-category hourly statistic tables; rejected counts (rate_limited /
    invalid / filtered) from ProjectEventRejectionHourlyStatistic.
    """
    organization = await aget_object_or_404(
        get_organization_for_user(request.auth.user_id, organization_slug)
    )

    now = datetime.now(timezone.utc)
    end = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    days = PERIOD_DAYS[filters.period]
    if filters.period == "7d":
        interval = "1h"
        step = timedelta(hours=1)
        trunc = TruncHour("date")
    else:
        interval = "1d"
        step = timedelta(days=1)
        trunc = TruncDay("date")
        # Align daily buckets to day boundaries so the response has exactly
        # `days` intervals with no partial first/last day.
        if end.hour != 0:
            end = end.replace(hour=0) + timedelta(days=1)
    start = end - timedelta(days=days)

    intervals = []
    current = start
    while current < end:
        intervals.append(current)
        current += step

    # Restrict to the requested projects after validating org membership
    project_ids: list[int] | None = None
    if filters.project:
        project_ids = [
            pk
            async for pk in Project.objects.filter(
                organization=organization, pk__in=filters.project
            ).values_list("id", flat=True)
        ]

    accepted_qs = ACCEPTED_STATS_MODELS[filters.category].objects.filter(
        organization_id=organization.id, date__gte=start, date__lt=end
    )
    rejected_qs = ProjectEventRejectionHourlyStatistic.objects.filter(
        organization_id=organization.id,
        date__gte=start,
        date__lt=end,
        category=REJECTION_CATEGORY_VALUES[filters.category],
    )
    if project_ids is not None:
        accepted_qs = accepted_qs.filter(project_id__in=project_ids)
        rejected_qs = rejected_qs.filter(project_id__in=project_ids)

    # Run querysets sequentially — same-alias async queries share one
    # connection, so a gather would not parallelize them anyway.
    accepted_by_bucket: dict[datetime, int] = {}
    async for row in (
        accepted_qs.annotate(bucket=trunc)
        .values("bucket")
        .annotate(total=Sum("count"))
        .aiterator()
    ):
        accepted_by_bucket[row["bucket"]] = row["total"]

    rejected_by_bucket: dict[int, dict[datetime, int]] = {
        reason: {} for reason in REJECTION_REASON_NAMES
    }
    async for row in (
        rejected_qs.annotate(bucket=trunc)
        .values("bucket", "reason")
        .annotate(total=Sum("count"))
        .aiterator()
    ):
        if row["reason"] in rejected_by_bucket:
            rejected_by_bucket[row["reason"]][row["bucket"]] = row["total"]

    accepted_by_project: dict[int, int] = {}
    async for row in (
        accepted_qs.values("project_id").annotate(total=Sum("count")).aiterator()
    ):
        accepted_by_project[row["project_id"]] = row["total"]

    rejected_by_project: defaultdict[int, dict[int, int]] = defaultdict(dict)
    async for row in (
        rejected_qs.values("project_id", "reason")
        .annotate(total=Sum("count"))
        .aiterator()
    ):
        rejected_by_project[row["project_id"]][row["reason"]] = row["total"]

    # Zero-fill all intervals for all four series, in fixed order
    accepted_data = [accepted_by_bucket.get(bucket, 0) for bucket in intervals]
    series = [{"name": "accepted", "data": accepted_data}]
    reason_totals: dict[str, int] = {}
    for reason, name in REJECTION_REASON_NAMES.items():
        data = [rejected_by_bucket[reason].get(bucket, 0) for bucket in intervals]
        reason_totals[name] = sum(data)
        series.append({"name": name, "data": data})

    accepted_total = sum(accepted_data)
    totals = {
        "total": accepted_total + sum(reason_totals.values()),
        "accepted": accepted_total,
        **reason_totals,
    }

    # All org (or selected) projects, zeros included
    projects_qs = Project.objects.filter(organization=organization)
    if project_ids is not None:
        projects_qs = projects_qs.filter(pk__in=project_ids)
    project_rows = []
    async for p in projects_qs.values("id", "name", "slug").aiterator():
        accepted = accepted_by_project.get(p["id"], 0)
        reasons = rejected_by_project.get(p["id"], {})
        rate_limited = reasons.get(int(RejectionReason.RATE_LIMITED), 0)
        invalid = reasons.get(int(RejectionReason.INVALID), 0)
        filtered = reasons.get(int(RejectionReason.FILTERED), 0)
        project_rows.append(
            {
                "project_id": p["id"],
                "project_name": p["name"],
                "project_slug": p["slug"],
                "total": accepted + rate_limited + invalid + filtered,
                "accepted": accepted,
                "rate_limited": rate_limited,
                "invalid": invalid,
                "filtered": filtered,
            }
        )
    project_rows.sort(key=lambda row: (-row["total"], row["project_name"]))

    return {
        "start": start,
        "end": end,
        "interval": interval,
        "intervals": intervals,
        "series": series,
        "totals": totals,
        "projects": project_rows,
    }
