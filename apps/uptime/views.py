import logging
from uuid import UUID

from django.core.cache import cache
from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotFound
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import cache_control
from django.views.decorators.csrf import csrf_exempt

from .constants import MonitorType
from .models import Monitor, StatusPage
from .tasks import record_heartbeat_check_ins

logger = logging.getLogger(__name__)

HEARTBEAT_TOKEN_CACHE_KEY = "heartbeat_token:{}"
HEARTBEAT_TOKEN_TTL = 600
HEARTBEAT_MISS_TTL = 60  # negative cache, blunts token-guessing scans


@csrf_exempt
async def heartbeat_ping_view(request: HttpRequest, token: UUID) -> HttpResponse:
    """
    Unauthenticated heartbeat check-in. The UUID token is the only credential.

    Deliberately cheap: one cached lookup, one enqueue, no DB writes inline.
    Follows apps/event_ingest/rejection_stats.py::count_rejected.
    """
    if request.method not in ("GET", "POST", "HEAD"):
        return HttpResponse(status=405)

    key = HEARTBEAT_TOKEN_CACHE_KEY.format(token)
    cached = await cache.aget(key)
    if cached is None:
        row = await (
            Monitor.objects.filter(
                endpoint_id=token,
                monitor_type=MonitorType.HEARTBEAT,
                enabled=True,
            )
            .values("id", "organization_id")
            .afirst()
        )
        cached = (row["id"], row["organization_id"]) if row else False
        await cache.aset(
            key, cached, HEARTBEAT_TOKEN_TTL if cached else HEARTBEAT_MISS_TTL
        )
    if cached is False:
        return HttpResponseNotFound()

    monitor_id, organization_id = cached
    await record_heartbeat_check_ins.aenqueue(
        {
            "monitor_id": monitor_id,
            "organization_id": organization_id,
            "received": timezone.now().isoformat(),
        }
    )
    return HttpResponse(status=202)


@cache_control(public=True, max_age=60)
async def status_page_detail(request, organization, slug):
    qs = StatusPage.objects.filter(
        organization__slug=organization,
        slug=slug,
    )
    user = await request.auser()
    if user.is_authenticated:
        qs = qs.filter(Q(is_public=True) | Q(organization__users=user))
    else:
        qs = qs.filter(is_public=True)

    status_page = await qs.distinct().afirst()
    if status_page is None:
        raise Http404

    cache_key = f"status_page_monitors:{status_page.pk}"
    monitors = await cache.aget(cache_key)
    if monitors is None:
        monitors = [
            m
            async for m in Monitor.objects.with_check_annotations()
            .filter(statuspage=status_page)
            .values("name", "latest_is_up", "last_change")
        ]
        await cache.aset(cache_key, monitors, 60)

    return render(
        request,
        "uptime/statuspage_detail.html",
        {"object": status_page, "statuspage": status_page, "monitors": monitors},
    )
