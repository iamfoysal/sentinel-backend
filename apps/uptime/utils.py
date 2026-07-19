import asyncio
import logging
import time
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from ssl import SSLError

import aiohttp
from aiohttp import ClientTimeout
from aiohttp.client_exceptions import (
    ClientConnectorError,
    ClientResponseError,
    ServerConnectionError,
)
from django.conf import settings
from django.utils import timezone

from sentinel.partition_manager import UUID7Helper
from sentinel.url_validation import check_url_safe as _check_url_safe
from sentinel.url_validation import is_ip_blocked  # re-exported for uptime.schema

from .constants import MonitorCheckReason, MonitorType
from .models import MonitorCheck

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_TIMEOUT",
    "PAYLOAD_LIMIT",
    "PAYLOAD_SAVE_LIMIT",
    "capture_cert_expiry",
    "check_url_safe",
    "fetch",
    "fetch_all",
    "is_ip_blocked",
    "process_response",
]

DEFAULT_TIMEOUT = 20  # Seconds
PAYLOAD_LIMIT = 2_000_000  # 2mb
PAYLOAD_SAVE_LIMIT = 500_000  # pseudo 500kb


async def check_url_safe(url: str) -> bool:
    """Uptime-scoped wrapper: honors SENTINEL_UPTIME_ALLOW_PRIVATE_IPS."""
    return await _check_url_safe(
        url, allow_private=settings.SENTINEL_UPTIME_ALLOW_PRIVATE_IPS
    )


async def process_response(monitor, response):
    if response.status == monitor["expected_status"]:
        if monitor["expected_body"]:
            # Limit size to 2MB
            body = await response.content.read(PAYLOAD_LIMIT)
            try:
                encoding = response.get_encoding()
                payload = body.decode(encoding, errors="ignore")
            except RuntimeError:
                payload = body.decode(errors="ignore")
            if monitor["expected_body"] in payload:
                monitor["is_up"] = True
            else:
                monitor["reason"] = MonitorCheckReason.BODY
                if monitor["latest_is_up"] != monitor["is_up"]:
                    # Save only first 500k chars, to roughly reduce disk usage
                    # Note that a unicode char is not always one byte
                    # Only save on changes
                    monitor["data"] = {"payload": payload[:PAYLOAD_SAVE_LIMIT]}
        else:
            monitor["is_up"] = True
    else:
        monitor["reason"] = MonitorCheckReason.STATUS


CERT_NOT_AFTER_FORMAT = "%b %d %H:%M:%S %Y %Z"


def _parse_not_after(value: str) -> datetime | None:
    """Parse OpenSSL notAfter ('Jun  1 12:00:00 2027 GMT') to aware UTC."""
    try:
        return datetime.strptime(value, CERT_NOT_AFTER_FORMAT).replace(
            tzinfo=dt_timezone.utc
        )
    except (TypeError, ValueError):
        return None


def capture_cert_expiry(monitor, response) -> None:
    """
    Best-effort TLS notAfter capture from an in-flight aiohttp response.

    Adds zero network I/O: the handshake already happened, this only reads
    the peer certificate off the live transport. Any failure is swallowed —
    a cert-read problem must never mark an otherwise-healthy monitor down.
    """
    try:
        connection = response.connection
        if connection is None or connection.transport is None:
            return
        ssl_object = connection.transport.get_extra_info("ssl_object")
        if ssl_object is None:
            return
        cert = ssl_object.getpeercert()
        if not cert:
            return
        expires_at = _parse_not_after(cert.get("notAfter"))
        if expires_at:
            monitor["cert_expires_at"] = expires_at
    except Exception:  # noqa: BLE001 - never fail a check on cert introspection
        logger.debug("Cert introspection failed for monitor %s", monitor.get("id"))


async def fetch(session, monitor):
    monitor["is_up"] = False
    if monitor["monitor_type"] == MonitorType.HEARTBEAT:
        # grace_period widens the window; confirmation_threshold still
        # debounces repeated misses on top of it.
        window = timedelta(
            seconds=monitor["interval"] + (monitor.get("grace_period") or 0)
        )
        since = timezone.now() - window
        last_check_in = monitor.get("cached_last_check_in")
        if last_check_in is not None:
            monitor["is_up"] = last_check_in >= since
            return monitor
        # No denormalized value (pre-backfill / legacy ninja pings).
        # Partition-aware: organization_id prunes hash sub-partitions,
        # id__gte prunes RANGE (UUIDv7) partitions to the window.
        # Without both, Postgres locks every partition and exhausts
        # max_locks_per_transaction.
        if await MonitorCheck.objects.filter(
            organization_id=monitor["organization_id"],
            monitor_id=monitor["id"],
            id__gte=UUID7Helper._uuid7_for_timestamp(since, min_random=True),
            start_check__gte=since,
        ).aexists():
            monitor["is_up"] = True
        return monitor

    url = monitor["url"]
    timeout = monitor["timeout"] or DEFAULT_TIMEOUT

    if not await check_url_safe(url):
        logger.warning(
            "Monitor %s blocked: URL targets a private/reserved IP", monitor["id"]
        )
        monitor["reason"] = MonitorCheckReason.NETWORK
        return monitor

    try:
        start = time.monotonic()
        if monitor["monitor_type"] == MonitorType.PORT:
            fut = asyncio.open_connection(*url.split(":"))
            await asyncio.wait_for(fut, timeout=timeout)
            monitor["is_up"] = True
        else:
            client_timeout = ClientTimeout(total=monitor["timeout"] or DEFAULT_TIMEOUT)
            if monitor["monitor_type"] == MonitorType.PING:
                async with session.head(url, timeout=client_timeout) as response:
                    monitor["is_up"] = True
                    capture_cert_expiry(monitor, response)
            elif monitor["monitor_type"] == MonitorType.GET:
                async with session.get(url, timeout=client_timeout) as response:
                    await process_response(monitor, response)
                    capture_cert_expiry(monitor, response)
            elif monitor["monitor_type"] == MonitorType.POST:
                async with session.post(url, timeout=client_timeout) as response:
                    await process_response(monitor, response)
                    capture_cert_expiry(monitor, response)
        monitor["response_time"] = (
            timedelta(seconds=time.monotonic() - start).total_seconds() * 1000
        )
    except SSLError:
        monitor["reason"] = MonitorCheckReason.SSL
    except asyncio.TimeoutError:
        monitor["reason"] = MonitorCheckReason.TIMEOUT
    except (ClientConnectorError, ServerConnectionError):
        monitor["reason"] = MonitorCheckReason.NETWORK
    except (OSError, ClientResponseError) as e:
        logger.warning(f"Monitor {monitor['id']} check failed", exc_info=e)
        monitor["reason"] = MonitorCheckReason.UNKNOWN
    except Exception as e:
        logger.error(f"Monitor {monitor['id']} check failed", exc_info=e)
        monitor["reason"] = MonitorCheckReason.UNKNOWN
    return monitor


async def fetch_all(monitors):
    async with aiohttp.ClientSession(**settings.AIOHTTP_CONFIG) as session:
        results = await asyncio.gather(
            *[fetch(session, monitor) for monitor in monitors], return_exceptions=True
        )
        return results
