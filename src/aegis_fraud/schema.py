"""Contracts for an ordered stream of transfer attempts."""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

type Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
type Channel = Literal["bank", "qr"]


class Transfer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    transaction_id: Identifier
    sender: Identifier
    recipient: Identifier
    device: Identifier
    amount_minor: int = Field(strict=True, gt=0, le=10**11, description="BOB centavos")
    channel: Channel
    timestamp: AwareDatetime

    @field_validator("timestamp", mode="before")
    @classmethod
    def check_format(cls, value: object) -> object:
        if isinstance(value, datetime) or (isinstance(value, str) and "T" in value):
            return value
        raise ValueError("Use an ISO 8601 timestamp with an offset")

    @model_validator(mode="after")
    def check_transfer(self) -> Self:
        if self.sender == self.recipient:
            raise ValueError("Sender and recipient must differ")
        if not 2000 <= self.timestamp.year <= 2100:
            raise ValueError("Timestamp outside supported range")
        return self


class Factor(BaseModel):
    code: str
    explanation: str
    log_odds_contribution: float | None = None


class Score(BaseModel):
    transaction_id: str
    decision: Literal["allow", "block"]
    model_score: float = Field(ge=0, le=1)
    threshold: float
    model_version: str
    triggered_rules: list[Factor]
    top_model_factors: list[Factor]
