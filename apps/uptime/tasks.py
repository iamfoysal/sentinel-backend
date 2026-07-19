import asyncio
import logging
import time
from collections import Counter
from datetime import datetime, timedelta
from uuid import UUID

import aiohttp
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError
from django.db.models import (
    DateTimeField,
    DurationField,
    ExpressionWrapper,
    FloatField,
    F,
    Q,
    Value,
)
from django.tasks import task
from django.db.models.functions import Extract
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_vtasks import task as vtask

from apps.alerts.constants import RecipientType
from apps.alerts.models import AlertRecipient
from apps.shared.raw_sql import execute_unnest

from .email import MonitorCertExpiryEmail, MonitorEmail
from .models import Monitor, MonitorCheck, MonitorType
from .utils import fetch
from .webhooks import send_cert_expiry_as_webhook, send_uptime_as_webhook

logger = logging.getLogger(__name__)

UPTIME_COUNTER_KEY = "uptime_counter"
UPTIME_TICK_EXPIRE = 2147483647


@task
async def dispatch_checks():
    """
    Dispatch monitor checks tasks in batches.
    """
    try:
        tick = await cache.aincr(UPTIME_COUNTER_KEY)
    except ValueError:
        await cache.aset(UPTIME_COUNTER_KEY, 0, UPTIME_TICK_EXPIRE)
        tick = await cache.aincr(UPTIME_COUNTER_KEY)

    # Reset tick if it gets too large, but keep it monotonic
    if tick >= UPTIME_TICK_EXPIRE:
        await cache.aset(UPTIME_COUNTER_KEY, 0, UPTIME_TICK_EXPIRE)

    # Dispatch checks for monitors that are scheduled to run at this tick
    # We use the monitor ID to spread the load across the interval window
    monitors = (
        Monitor.objects.filter(organization__event_throttle_rate__lt=100, enabled=True)
        .annotate(mod=(tick + F("id")) % F("interval"))
        .filter(mod=0)
        .exclude(Q(url="") & ~Q(monitor_type=MonitorType.HEARTBEAT))
        .only("id", "interval", "timeout", "grace_period", "cached_last_check_in")
    )

    monitor_ids = [mid async for mid in monitors.values_list("id", flat=True)]
    if monitor_ids:
        await perform_checks.aenqueue(monitor_ids)


async def update_uptime_statistics(org_counts: dict[int, int], check_time):
    """
    Bulk upsert UptimeCheckHourlyStatistic for a batch of monitor checks.
    Silently skips if no partition exists for the date (e.g. old test data).
    """
    hour = check_time.replace(minute=0, second=0, microsecond=0)
    data = sorted(
        ((org_id, hour, count) for org_id, count in org_counts.items()),
        key=lambda row: row[0],
    )
    if not data:
        return

    try:
        # A single INSERT ... ON CONFLICT is atomic by itself and needs no
        # surrounding transaction, so we issue it directly without an
        # async_atomic() wrapper.
        await execute_unnest(
            "INSERT INTO uptime_uptimecheckhourlystatistic "
            "(organization_id, date, count) "
            "SELECT * FROM unnest(%s::int[], %s::timestamptz[], %s::int[]) "
            "ON CONFLICT (organization_id, date) "
            "DO UPDATE SET count = "
            "uptime_uptimecheckhourlystatistic.count + EXCLUDED.count",
            list(data),
        )
    except IntegrityError:
        logger.warning(
            "Failed to update uptime statistics for hour %s (missing partition)",
            hour,
        )


def _next_state(result):
    """
    Compute a monitor's next official up/down state from a single check result.

    The official state (``cached_is_up``) only flips to down after
    ``confirmation_threshold`` consecutive failing checks (flap damping);
    recovery to up is immediate on the first successful check. ``prev_state``
    is None until the monitor has a confirmed state.

    Returns (new_state, consecutive_down, is_change, state_changed):
    ``state_changed`` is True only when the official state actually flipped and
    drives notifications. ``is_change`` additionally covers re-establishing a
    baseline when no prior change is recorded (e.g. after partition pruning);
    it is stored on the check and updates cached_last_change but, like the
    original logic, does not by itself trigger a notification.
    """
    prev_state = result["latest_is_up"]  # None until first confirmed state
    threshold = result.get("confirmation_threshold") or 1
    if result["is_up"]:
        consecutive_down, new_state = 0, True
    else:
        # Cap at threshold: the count is only ever compared >= threshold, so
        # growing past it is meaningless and would eventually overflow the
        # smallint column on a long-running outage.
        consecutive_down = min(
            (result.get("cached_consecutive_down") or 0) + 1, threshold
        )
        new_state = False if consecutive_down >= threshold else prev_state
    state_changed = new_state is not None and new_state != prev_state
    is_change = new_state is not None and (
        state_changed or result["last_change"] is None
    )
    return new_state, consecutive_down, is_change, state_changed


async def save_monitor_checks(results, now):
    """
    Bulk save monitor checks and trigger notifications.

    The raw probe result is always recorded on ``MonitorCheck.is_up`` so the
    check history shows every blip, but the monitor's official state and the
    resulting notification are debounced via ``confirmation_threshold`` (see
    ``_next_state``).
    """
    states = [_next_state(result) for result in results]

    monitor_checks = await MonitorCheck.objects.abulk_create(
        [
            MonitorCheck(
                monitor_id=result["id"],
                organization_id=result["organization_id"],
                is_up=result["is_up"],
                is_change=is_change,
                start_check=now,
                reason=result.get("reason", None),
                response_time=result.get("response_time", None),
                data=result.get("data", None),
            )
            for result, (_, _, is_change, _) in zip(results, states)
        ]
    )

    # Bulk update cached fields on Monitor
    monitors_to_update = [
        Monitor(
            pk=result["id"],
            cached_is_up=new_state,
            cached_last_change=now if is_change else result["last_change"],
            cached_consecutive_down=consecutive_down,
            # A check that read no cert must not null out a previously
            # captured expiry, so fall back to the existing column value.
            cached_cert_expires_at=result.get("cert_expires_at")
            or result["cached_cert_expires_at"],
        )
        for result, (new_state, consecutive_down, is_change, _) in zip(results, states)
    ]
    if monitors_to_update:
        await Monitor.objects.abulk_update(
            monitors_to_update,
            [
                "cached_is_up",
                "cached_last_change",
                "cached_consecutive_down",
                "cached_cert_expires_at",
            ],
        )

    # Update hourly statistics
    org_counts = Counter(r["organization_id"] for r in results)
    await update_uptime_statistics(org_counts, now)

    for i, (result, (new_state, _, _, state_changed)) in enumerate(
        zip(results, states)
    ):
        if state_changed:
            last_change = result["last_change"]
            if last_change:
                last_change = last_change.isoformat()
            # Pass monitor_id and composite PK as a list of strings for JSON serializability
            monitor_check_pk = [str(monitor_checks[i].id), result["organization_id"]]
            await send_monitor_notification.aenqueue(
                result["id"], monitor_check_pk, not new_state, last_change
            )


async def run_checks(monitors, now):
    async with aiohttp.ClientSession(**settings.AIOHTTP_CONFIG) as session:
        tasks = [asyncio.create_task(fetch(session, m)) for m in monitors]
        pending = tasks
        buffer = []
        BATCH_SIZE = 100
        FLUSH_INTERVAL = 1.0
        last_flush = time.monotonic()

        while pending:
            # Wait for tasks to finish, but flush buffer if needed
            time_since_flush = time.monotonic() - last_flush
            timeout = max(0.1, FLUSH_INTERVAL - time_since_flush)

            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED, timeout=timeout
            )

            for task in done:
                try:
                    result = task.result()
                    # Filter out "up" heartbeats
                    if (
                        result["monitor_type"] != MonitorType.HEARTBEAT
                        or result["is_up"] is False
                    ):
                        buffer.append(result)
                except Exception as e:
                    logger.error("Critical monitor check failure", exc_info=e)

            # Flush if batch full or timeout reached
            if len(buffer) >= BATCH_SIZE or (
                buffer and time.monotonic() - last_flush >= FLUSH_INTERVAL
            ):
                await save_monitor_checks(buffer, now)
                buffer = []
                last_flush = time.monotonic()

        # Final flush
        if buffer:
            await save_monitor_checks(buffer, now)


@task
async def perform_checks(monitor_ids: list[int], now: str | None = None):
    """
    Performant check monitors and save results
    """
    if now is None:
        now = timezone.now()
    else:
        now = parse_datetime(now)

    # Fetch monitors asynchronously
    # Django's values() returns a QuerySet, which is async iterable in Django 4.1+
    monitors = [
        m
        async for m in Monitor.objects.with_check_annotations()
        .filter(pk__in=monitor_ids)
        .values()
    ]

    # Run async checks with smart batching
    await run_checks(monitors, now)


@task
async def send_monitor_notification(
    monitor_id: int, monitor_check_pk: list, went_down: bool, last_change: str | None
):
    if last_change:
        last_change = parse_datetime(last_change)

    # Convert list back to tuple for Django lookup
    monitor_check_id = (UUID(monitor_check_pk[0]), monitor_check_pk[1])

    recipients = AlertRecipient.objects.filter(
        alert__project__monitor__id=monitor_id, alert__uptime=True
    )
    async for recipient in recipients:
        if recipient.recipient_type == RecipientType.EMAIL:
            await sync_to_async(
                MonitorEmail(
                    pk=monitor_check_id,
                    went_down=went_down,
                    last_change=last_change if last_change else None,
                ).send_users_email
            )()
        else:
            await send_uptime_as_webhook(
                recipient, monitor_check_id, went_down, last_change
            )


CERT_SWEEP_BATCH = 500


@task
async def sweep_cert_expiry():
    """
    Daily sweep: alert on monitors whose TLS certificate is expiring within
    their per-monitor cert_expiry_alert_days threshold (or already expired).

    Idempotent: a monitor is skipped once cached_cert_warning_sent_for equals
    its current cached_cert_expires_at. Renewing the cert changes
    cached_cert_expires_at, which breaks the equality and re-arms the alert.
    """
    current_time = timezone.now()
    # Compare in integer seconds, not intervals. The Rust DB driver binds a
    # timedelta as an untyped parameter, so `smallint_col * $param` lets
    # Postgres resolve $param as smallint -- the whole expression collapses to
    # smallint and the comparison dies with
    # "operator does not exist: timestamp with time zone <= smallint".
    # Epoch seconds keep both sides numeric and bind no interval at all.
    # Convert the remaining time to float days and compare that against the
    # smallint threshold column directly. Two driver constraints shape this:
    #   * binding a timedelta lets Postgres resolve the param as smallint via
    #     `smallint_col * $param`, collapsing the expression to smallint
    #     ("operator does not exist: timestamp with time zone <= smallint");
    #   * pairing the param with the smallint column the other way round makes
    #     the driver serialize it as int2 ("86400 out of range for smallint").
    # Dividing an epoch (float8) by a float literal keeps the param float8 and
    # leaves the threshold column untouched on the other side of the compare.
    days_remaining = ExpressionWrapper(
        Extract(F("cached_cert_expires_at") - Value(current_time), "epoch")
        / Value(86400.0),
        output_field=FloatField(),
    )
    monitors = (
        Monitor.objects.filter(
            enabled=True,
            cert_expiry_alert_days__gt=0,
            cached_cert_expires_at__isnull=False,
            organization__event_throttle_rate__lt=100,
        )
        .annotate(days_left=days_remaining)
        .filter(days_left__lte=F("cert_expiry_alert_days"))
        # Written as an explicit OR rather than exclude(): a NULL latch (never
        # warned) is the case that must alert, and NOT (NULL = x) is NULL.
        .filter(
            Q(cached_cert_warning_sent_for__isnull=True)
            | ~Q(cached_cert_warning_sent_for=F("cached_cert_expires_at"))
        )
        .only("id", "cached_cert_expires_at")
        .order_by("id")[:CERT_SWEEP_BATCH]
    )

    alerted = []
    async for monitor in monitors:
        await send_cert_expiry_notification.aenqueue(
            monitor.id, monitor.cached_cert_expires_at.isoformat()
        )
        alerted.append(
            Monitor(
                pk=monitor.id,
                cached_cert_warning_sent_for=monitor.cached_cert_expires_at,
            )
        )

    # The batch slice bounds one run; the latch is written after enqueue so
    # the next daily run picks up any remainder.
    if alerted:
        await Monitor.objects.abulk_update(alerted, ["cached_cert_warning_sent_for"])


@task
async def send_cert_expiry_notification(monitor_id: int, expires_at: str):
    expires = parse_datetime(expires_at)
    days_remaining = (expires - timezone.now()).days
    recipients = AlertRecipient.objects.filter(
        alert__project__monitor__id=monitor_id, alert__uptime=True
    )
    async for recipient in recipients:
        if recipient.recipient_type == RecipientType.EMAIL:
            await sync_to_async(
                MonitorCertExpiryEmail(
                    pk=monitor_id,
                    expires_at=expires,
                    days_remaining=days_remaining,
                ).send_users_email
            )()
        else:
            await send_cert_expiry_as_webhook(
                recipient, monitor_id, expires, days_remaining
            )


@vtask(queue_name="ingest")
async def record_heartbeat_check_ins(tasks: list) -> None:
    """
    Batched heartbeat check-in consumer.

    The ``ingest`` queue batches (count 100 / timeout 2.0s), so one call
    handles many pings. Per batch: one bulk UPDATE of cached fields, one
    MonitorCheck insert per recovering monitor only, one hourly-stats upsert,
    and notifications only for monitors that actually flipped up.
    """
    # Collapse to the latest check-in per monitor: a job pinging twice within
    # one batch window is still a single check-in.
    latest: dict[int, datetime] = {}
    for t in tasks:
        # A single malformed message must not fail the other messages
        # batched with it.
        try:
            args = t["args"][0]
            monitor_id = int(args["monitor_id"])
            received = datetime.fromisoformat(args["received"])
        except (KeyError, IndexError, TypeError, ValueError) as e:
            logger.warning("Dropped invalid heartbeat check-in message", exc_info=e)
            continue
        existing = latest.get(monitor_id)
        if existing is None or received > existing:
            latest[monitor_id] = received

    if not latest:
        return

    monitors = [
        m
        async for m in Monitor.objects.filter(
            id__in=list(latest), monitor_type=MonitorType.HEARTBEAT
        ).values("id", "organization_id", "cached_is_up", "cached_last_change")
    ]
    if not monitors:
        return

    # cached_is_up True -> steady (no MonitorCheck row, preserving the
    # "only misses and changes are recorded" invariant).
    # False (recovering) or None (first ever check-in) -> record a change.
    steady = [m for m in monitors if m["cached_is_up"] is True]
    changed = [m for m in monitors if m["cached_is_up"] is not True]

    if steady:
        await Monitor.objects.abulk_update(
            [
                Monitor(
                    pk=m["id"],
                    cached_last_check_in=latest[m["id"]],
                    cached_consecutive_down=0,
                )
                for m in steady
            ],
            ["cached_last_check_in", "cached_consecutive_down"],
        )

    monitor_checks = []
    if changed:
        monitor_checks = await MonitorCheck.objects.abulk_create(
            [
                MonitorCheck(
                    monitor_id=m["id"],
                    organization_id=m["organization_id"],
                    is_up=True,
                    is_change=True,
                    reason=None,
                    start_check=latest[m["id"]],
                )
                for m in changed
            ]
        )
        await Monitor.objects.abulk_update(
            [
                Monitor(
                    pk=m["id"],
                    cached_is_up=True,
                    cached_last_change=latest[m["id"]],
                    cached_last_check_in=latest[m["id"]],
                    cached_consecutive_down=0,
                )
                for m in changed
            ],
            [
                "cached_is_up",
                "cached_last_change",
                "cached_last_check_in",
                "cached_consecutive_down",
            ],
        )

    org_counts = Counter(m["organization_id"] for m in monitors)
    await update_uptime_statistics(org_counts, max(latest.values()))

    for monitor, monitor_check in zip(changed, monitor_checks):
        # Only a monitor that was confirmed down has recovered; a first-ever
        # check-in (cached_is_up None) is not a recovery and must not alert.
        if monitor["cached_is_up"] is not False:
            continue
        last_change = monitor["cached_last_change"]
        if last_change:
            last_change = last_change.isoformat()
        monitor_check_pk = [str(monitor_check.id), monitor["organization_id"]]
        await send_monitor_notification.aenqueue(
            monitor["id"], monitor_check_pk, False, last_change
        )
