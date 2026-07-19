from ninja import Field, ModelSchema

from sentinel.schema import CamelSchema

from .constants import AIProvider
from .models import IssueAIExplanation, OrganizationAIConfig


class AIConfigSchema(CamelSchema, ModelSchema):
    """GET/PUT response. Deliberately omits api_key."""

    has_api_key: bool
    api_key_hint: str
    model_name: str  # effective model (override or per-provider default)

    class Meta:
        model = OrganizationAIConfig
        fields = ["provider", "model_override", "updated"]

    @staticmethod
    def resolve_has_api_key(obj) -> bool:
        return bool(obj.api_key)


class AIConfigInSchema(CamelSchema):
    provider: AIProvider
    api_key: str | None = None  # write-only; None/"" means "leave unchanged"
    model_override: str = Field(default="", max_length=100)


class AIExplanationSchema(CamelSchema, ModelSchema):
    class Meta:
        model = IssueAIExplanation
        fields = ["explanation", "model_name", "provider", "generated_at"]
