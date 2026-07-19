from datetime import datetime
from typing import Annotated, Literal

from ninja import Schema
from ninja.errors import ValidationError
from pydantic import Field, model_validator

from sentinel.schema import CamelSchema


class StatsV2Schema(Schema):
    category: Literal["error", "transaction"]
    interval: Literal["1d", "1h", "1m"] | None = "1h"
    project: list[Annotated[int, Field(ge=-1)]] | None = None
    field: Literal["sum(quantity)", "sum(times_seen)"]
    start: datetime
    end: datetime

    @model_validator(mode="after")
    def validate(self):
        series_quantity = (self.end - self.start).days
        if self.interval == "1h":
            series_quantity *= 24
        elif self.interval == "1m":
            series_quantity *= 1440

        if series_quantity > 1000:
            raise ValidationError([{"end": "Too many intervals"}])
        return self


class StatsUsageFilters(Schema):
    category: Literal["error", "transaction", "log"] = "error"
    period: Literal["7d", "30d", "90d"] = "30d"
    project: list[Annotated[int, Field(ge=1)]] | None = None


class StatsUsageSeries(CamelSchema):
    # Series names are data values, not schema keys — stable snake_case ids
    name: Literal["accepted", "rate_limited", "invalid", "filtered"]
    data: list[int]


class StatsUsageTotals(CamelSchema):
    total: int
    accepted: int
    rate_limited: int  # serialized as rateLimited
    invalid: int
    filtered: int


class StatsUsageProjectRow(CamelSchema):
    project_id: int
    project_name: str
    project_slug: str
    total: int
    accepted: int
    rate_limited: int
    invalid: int
    filtered: int


class StatsUsageResponse(CamelSchema):
    start: datetime
    end: datetime
    interval: Literal["1h", "1d"]
    intervals: list[datetime]
    series: list[
        StatsUsageSeries
    ]  # fixed order: accepted, rate_limited, invalid, filtered
    totals: StatsUsageTotals
    projects: list[StatsUsageProjectRow]  # sorted total desc
