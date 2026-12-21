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
    recipient_created_at: AwareDatetime | None = None
    available_balance_minor: int | None = Field(default=None, strict=True, gt=0, le=10**14)

    @field_validator("timestamp", "recipient_created_at", mode="before")
    @classmethod
    def check_format(cls, value: object) -> object:
        if (
            value is None
            or isinstance(value, datetime)
            or (isinstance(value, str) and "T" in value)
        ):
            return value
        raise ValueError("Use an ISO 8601 timestamp with an offset")

    @model_validator(mode="after")
    def check_transfer(self) -> Self:
        if self.recipient_created_at and self.recipient_created_at > self.timestamp:
            raise ValueError("Payee cannot be created in the future")
        if self.sender == self.recipient:
            raise ValueError("Sender and recipient must differ")
        if not 2000 <= self.timestamp.year <= 2100:
            raise ValueError("Timestamp outside supported range")
        return self


class Settlement(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    transaction_id: Identifier
    settled_at: AwareDatetime

    @field_validator("settled_at", mode="before")
    @classmethod
    def check_format(cls, value: object) -> object:
        return Transfer.check_format(value)

    @field_validator("settled_at")
    @classmethod
    def check_year(cls, value: datetime) -> datetime:
        if not 2000 <= value.year <= 2100:
            raise ValueError("Timestamp outside supported range")
        return value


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


class CaseEdge(BaseModel):
    transaction_id: Identifier
    sender: Identifier
    recipient: Identifier
    amount_minor: int
    settled_at: AwareDatetime


class CaseGraph(BaseModel):
    start_exclusive: AwareDatetime
    end_inclusive: AwareDatetime
    accounts: list[str]
    settlements: list[CaseEdge]


class CaseReport(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    transaction: Transfer
    score: Score
    score_sequence: int
    graph: CaseGraph
