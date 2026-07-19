import asyncio
import logging
from datetime import timedelta

from django.http import Http404
from django.shortcuts import aget_object_or_404
from ninja import Router
from ninja.errors import HttpError

from apps.issue_events.models import Issue, IssueEvent
from apps.organizations_ext.constants import OrganizationUserRole
from apps.organizations_ext.queryset_utils import get_organizations_queryset
from sentinel.api.permissions import AuthHttpRequest, has_permission

from .constants import MAX_RESPONSE_TOKENS
from .models import IssueAIExplanation, OrganizationAIConfig
from .prompt import build_prompt
from .providers import AICall, AIProviderError, generate
from .schema import AIConfigInSchema, AIConfigSchema, AIExplanationSchema

logger = logging.getLogger(__name__)

router = Router(tags=["AI"])


"""
GET /api/0/organizations/{organization_slug}/ai-config/
PUT /api/0/organizations/{organization_slug}/ai-config/
DELETE /api/0/organizations/{organization_slug}/ai-config/
GET /api/0/issues/{issue_id}/ai-explanation/
POST /api/0/issues/{issue_id}/ai-explanation/
"""

NOT_CONFIGURED_MESSAGE = "Sentinel has no AI provider configured for this organization."


async def get_organization_for_manager(request: AuthHttpRequest, slug: str):
    """Resolve an organization the user manages, or raise 404/403."""
    organization = await aget_object_or_404(
        get_organizations_queryset(
            request.auth.user_id, role_required=True, organization_slug=slug
        ),
    )
    if organization.actor_role < OrganizationUserRole.MANAGER:
        raise HttpError(403, "forbidden")
    return organization


async def get_issue(request: AuthHttpRequest, issue_id: int) -> Issue:
    """Resolve an issue the user is a member of (any role)."""
    issue = (
        await Issue.objects.filter(
            id=issue_id, project__organization__users=request.auth.user_id
        )
        .select_related("project__organization")
        .afirst()
    )
    if not issue:
        raise Http404()
    return issue


async def get_latest_event_data(issue: Issue) -> dict | None:
    """Latest event payload for an issue, falling back to cold storage.

    Filters by ``organization_id`` for hash sub-partition pruning and orders by
    ``-id`` (UUIDv7) for range pruning, matching
    ``apps/issue_events/api/events.py``.
    """
    organization_id = issue.project.organization_id
    event = (
        await IssueEvent.objects.filter(
            issue_id=issue.id, organization_id=organization_id
        )
        .order_by("-id")
        .afirst()
    )
    if event:
        return event.data

    from apps.issue_events.api.events import _get_cold_events_for_issue
    from apps.issue_events.cold_storage import is_duckdb_available

    if not is_duckdb_available():
        return None

    # Narrow the date range using issue.last_seen to avoid scanning all cold
    # storage files. Buffer by 1 day to account for clock skew.
    cold_events = await asyncio.to_thread(
        _get_cold_events_for_issue,
        issue_id=issue.id,
        organization_id=organization_id,
        start_dt=issue.last_seen - timedelta(days=1),
        end_dt=issue.last_seen + timedelta(days=1),
        limit=1,
    )
    if not cold_events:
        return None
    return cold_events[0].data


@router.get(
    "organizations/{slug:organization_slug}/ai-config/",
    response=AIConfigSchema | None,
    by_alias=True,
)
@has_permission(["org:read", "org:write", "org:admin"])
async def get_ai_config(request: AuthHttpRequest, organization_slug: str):
    """Get the organization's AI provider configuration. Null when unconfigured."""
    organization = await get_organization_for_manager(request, organization_slug)
    return await OrganizationAIConfig.objects.filter(organization=organization).afirst()


@router.put(
    "organizations/{slug:organization_slug}/ai-config/",
    response=AIConfigSchema,
    by_alias=True,
)
@has_permission(["org:write", "org:admin"])
async def update_ai_config(
    request: AuthHttpRequest, organization_slug: str, payload: AIConfigInSchema
):
    """Create or update the organization's AI provider configuration.

    An absent or empty ``apiKey`` leaves any stored key intact, so the UI can
    save a model change without re-pasting the secret.
    """
    organization = await get_organization_for_manager(request, organization_slug)
    data = payload.dict(exclude_unset=True)

    config, _ = await OrganizationAIConfig.objects.aget_or_create(
        organization=organization,
        defaults={"provider": payload.provider, "api_key": ""},
    )
    config.provider = payload.provider
    config.model_override = data.get("model_override", config.model_override) or ""
    api_key = data.get("api_key")
    if isinstance(api_key, str) and api_key:
        config.api_key = api_key
    await config.asave()
    return config


@router.delete(
    "organizations/{slug:organization_slug}/ai-config/",
    response={204: None},
)
@has_permission(["org:write", "org:admin"])
async def delete_ai_config(request: AuthHttpRequest, organization_slug: str):
    """Remove the organization's AI provider configuration, clearing the key."""
    organization = await get_organization_for_manager(request, organization_slug)
    await OrganizationAIConfig.objects.filter(organization=organization).adelete()
    return 204, None


@router.get(
    "issues/{int:issue_id}/ai-explanation/",
    response=AIExplanationSchema | None,
    by_alias=True,
)
@has_permission(["event:read", "event:write", "event:admin"])
async def get_issue_explanation(request: AuthHttpRequest, issue_id: int):
    """Get the cached AI explanation for an issue. Null if never generated."""
    await get_issue(request, issue_id)
    return await IssueAIExplanation.objects.filter(issue_id=issue_id).afirst()


@router.post(
    "issues/{int:issue_id}/ai-explanation/",
    response=AIExplanationSchema,
    by_alias=True,
)
@has_permission(["event:write", "event:admin"])
async def generate_issue_explanation(request: AuthHttpRequest, issue_id: int):
    """Generate (or regenerate) the AI explanation for an issue."""
    issue = await get_issue(request, issue_id)
    organization_id = issue.project.organization_id

    config = await OrganizationAIConfig.objects.filter(
        organization_id=organization_id
    ).afirst()
    if not config or not config.api_key:
        raise HttpError(400, NOT_CONFIGURED_MESSAGE)

    event_data = await get_latest_event_data(issue)
    prompt = build_prompt(issue, event_data)

    try:
        text = await generate(
            config.provider,
            AICall(
                api_key=config.api_key,
                model=config.model_name,
                prompt=prompt,
                max_tokens=MAX_RESPONSE_TOKENS,
            ),
        )
    except AIProviderError as e:
        # Message is already scrubbed of the API key by the provider layer.
        raise HttpError(502, str(e)) from e

    explanation, _ = await IssueAIExplanation.objects.aupdate_or_create(
        issue=issue,
        defaults={
            "explanation": text,
            "model_name": config.model_name,
            "provider": config.provider,
        },
    )
    return explanation
