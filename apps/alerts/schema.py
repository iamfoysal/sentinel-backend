from typing import Annotated, Literal

from django.conf import settings
from ninja import Field, ModelSchema
from pydantic import HttpUrl, field_validator

from sentinel.schema import CamelSchema
from sentinel.url_validation import validate_public_url

from .constants import RecipientType
from .models import AlertRecipient, ProjectAlert


def _validate_recipient_url(url: HttpUrl) -> HttpUrl:
    try:
        validate_public_url(
            str(url), allow_private=settings.SENTINEL_ALLOW_PRIVATE_IPS
        )
    except ValueError as err:
        raise ValueError(str(err)) from err
    return url


class EmailAlertRecipientIn(CamelSchema):
    recipient_type: Literal[RecipientType.EMAIL]
    url: HttpUrl | Literal[""] | None = Field(default="")
    tags_to_add: list[str] | None = Field(default_factory=list)


class WebhookAlertRecipientIn(CamelSchema):
    recipient_type: Literal[
        RecipientType.DISCORD,
        RecipientType.FEISHU,
        RecipientType.GENERAL_WEBHOOK,
        RecipientType.GOOGLE_CHAT,
        RecipientType.MICROSOFT_TEAMS,
        RecipientType.NTFY,
    ]
    url: HttpUrl
    tags_to_add: list[str] | None = Field(default_factory=list)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: HttpUrl) -> HttpUrl:
        return _validate_recipient_url(v)


class ZulipAlertRecipientIn(CamelSchema):
    recipient_type: Literal[RecipientType.ZULIP]
    url: HttpUrl
    bot_email: str
    api_key: str
    channel: str
    topic: str = "Sentinel Alerts"
    tags_to_add: list[str] | None = Field(default_factory=list)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: HttpUrl) -> HttpUrl:
        return _validate_recipient_url(v)


class TelegramAlertRecipientIn(CamelSchema):
    recipient_type: Literal[RecipientType.TELEGRAM]
    bot_token: str = Field(min_length=10, pattern=r"^\d+:[A-Za-z0-9_-]{20,}$")
    # Telegram calls this value ``chat_id``, but its public JSON spelling is
    # conventionally ``chatId``. CamelSchema otherwise special-cases an ``id``
    # suffix as ``ID`` and would reject the frontend's ``chatId`` with a 422.
    chat_id: str = Field(
        alias="chatId",
        min_length=1,
        pattern=r"^(@[A-Za-z0-9_]{4,32}|-?\d{1,20})$",
    )
    tags_to_add: list[str] | None = Field(default_factory=list)


AlertRecipientIn = Annotated[
    EmailAlertRecipientIn
    | WebhookAlertRecipientIn
    | ZulipAlertRecipientIn
    | TelegramAlertRecipientIn,
    Field(discriminator="recipient_type"),
]


class AlertRecipientSchema(CamelSchema, ModelSchema):
    class Meta:
        model = AlertRecipient
        fields = ["id", "recipient_type", "url", "config", "tags_to_add"]


class TestAlertResultSchema(CamelSchema):
    recipient_type: str
    status: str  # "sent", "error", "skipped"
    message: str | None = None


class ProjectAlertIn(CamelSchema, ModelSchema):
    name: str | None = None
    alert_recipients: list[AlertRecipientIn] | None = Field(default_factory=list)

    class Meta:
        model = ProjectAlert
        fields = ["name", "timespan_minutes", "quantity", "uptime"]


class ProjectAlertSchema(CamelSchema, ModelSchema):
    alert_recipients: list[AlertRecipientSchema]

    class Meta(ProjectAlertIn.Meta):
        fields = ["id"] + ProjectAlertIn.Meta.fields

    @staticmethod
    def resolve_alert_recipients(obj):
        return obj.alertrecipient_set
