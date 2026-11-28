from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

RawTopic = Literal["raw.social", "raw.policy", "raw.sec", "raw.media"]
Priority = Literal["P0", "P1", "P2"]
Horizon = Literal["1h", "1d", "5d"]
Ticker = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9.-]{0,11}$")]
Probability = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]


class RawEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default="", max_length=300)
    source: str = Field(min_length=1, max_length=120)
    topic: RawTopic
    title: str = Field(min_length=1, max_length=1500)
    text: str = ""
    url: str = Field(max_length=4096)
    published_at: AwareDatetime
    received_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict = Field(default_factory=dict)
    priority: Priority | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = TypeAdapter(HttpUrl).validate_python(value)
        if url.username is not None or url.password is not None:
            raise ValueError("Source URL cannot contain credentials")
        return value

    @model_validator(mode="after")
    def set_id(self) -> RawEvent:
        if not self.id:
            identity = f"{self.source}|{self.url}|{self.published_at.astimezone(UTC).isoformat()}"
            self.id = hashlib.sha256(identity.encode()).hexdigest()
        return self


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Trade(Output):
    ticker: Ticker
    direction: Literal["long", "short"]
    exposure: Literal["direct", "second_order", "etf"]
    horizon: Horizon
    stop_loss_pct: float = Field(gt=0, le=50, allow_inf_nan=False)
    rationale: Text
    invalidation: Text


class Strategy(Output):
    summary: Text
    rhetoric_probability: Probability
    implementation_probability: Probability
    implementation_reason: Text
    bull_case: Text
    bear_case: Text
    falsifiers: list[Text] = Field(min_length=1, max_length=8)
    trades: list[Trade] = Field(max_length=6)

    @model_validator(mode="after")
    def unique_instruments(self) -> Strategy:
        if len({trade.ticker for trade in self.trades}) != len(self.trades):
            raise ValueError("Only one trade expression per instrument is allowed")
        return self


class Verification(Output):
    summary: Text
    status: Literal["confirmed", "contradicted", "unverified"]
    citations: list[Annotated[str, StringConstraints(max_length=512)]] = Field(max_length=8)


class Review(Output):
    summary: Text
    corrections: list[Text] = Field(max_length=8)
    unresolved: list[Text] = Field(max_length=8)
