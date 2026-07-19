from django.db import models

from .constants import DEFAULT_MODELS, AIProvider


class OrganizationAIConfig(models.Model):
    """Per-organization AI provider credentials.

    ``api_key`` is write-only at the API layer: it must never appear in any
    schema used as a ``response=``, must never be logged, and must never be
    included in ``__str__``.
    """

    # Column order is alignment-optimal: 8, 8, 8, 8, then variable-length, then 2.
    id = models.BigAutoField(primary_key=True)
    organization = models.OneToOneField(
        "organizations_ext.Organization",
        on_delete=models.CASCADE,
        related_name="ai_config",
    )
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    api_key = models.TextField(blank=True, default="")
    model_override = models.CharField(max_length=100, blank=True, default="")
    provider = models.PositiveSmallIntegerField(choices=AIProvider.choices)

    class Meta:
        db_table = "ai_organizationaiconfig"

    def __str__(self):
        return f"{self.organization_id}:{self.get_provider_display()}"

    @property
    def model_name(self) -> str:
        return self.model_override or DEFAULT_MODELS[self.provider]

    @property
    def api_key_hint(self) -> str:
        """Last 4 chars only. Never return the key itself."""
        return f"…{self.api_key[-4:]}" if len(self.api_key) >= 8 else ""


class IssueAIExplanation(models.Model):
    """Cached on-demand root-cause explanation for one Issue. One row per issue."""

    id = models.BigAutoField(primary_key=True)
    issue = models.OneToOneField(
        "issue_events.Issue", on_delete=models.CASCADE, related_name="ai_explanation"
    )
    generated_at = models.DateTimeField(auto_now=True)
    explanation = models.TextField()
    model_name = models.CharField(max_length=100)
    provider = models.PositiveSmallIntegerField(choices=AIProvider.choices)

    class Meta:
        db_table = "ai_issueaiexplanation"

    def __str__(self):
        return f"{self.issue_id}:{self.model_name}"
