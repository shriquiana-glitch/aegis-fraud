"""Contracts for an ordered stream of transfer attempts."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

type Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
type Channel = Literal["bank", "qr"]
type Action = Literal["allow", "challenge", "block"]
type Mode = Literal["enforce", "shadow"]
type Department = Literal[
    "Beni", "Chuquisaca", "Cochabamba", "La Paz", "Oruro", "Pando", "Potosí", "Santa Cruz", "Tarija"
]


class Transfer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    transaction_id: Identifier
    sender: Identifier
    recipient: Identifier
    device: Identifier
    amount_minor: int = Field(strict=True, gt=0, le=10**11, description="BOB centavos")
    currency: Literal["BOB"] = "BOB"
    is_new_ip_country: bool | None = Field(default=None, strict=True)
    accessibility_overlay_active: bool | None = Field(default=None, strict=True)
    qr_payload_mismatch: bool | None = Field(default=None, strict=True)
    department: Department | None = None
    daily_limit_minor: int | None = Field(default=None, strict=True, gt=0, le=10**14)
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
    step_up_reference: Identifier | None = None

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


class Policy(BaseModel):
    qr_daily_limit_bob: Decimal | None = Field(default=None, gt=0, le=10**12, decimal_places=2)
    probing_window_seconds: int = Field(default=600, strict=True, ge=1, le=3600)
    bonus_dates: tuple[date, ...] = Field(default=(), max_length=366)
    aguinaldo_days: tuple[int, ...] = Field(default=(15, 16, 17, 18, 19, 20), max_length=31)

    @field_validator("aguinaldo_days")
    @classmethod
    def december_days(cls, days: tuple[int, ...]) -> tuple[int, ...]:
        if any(day < 1 or day > 31 for day in days):
            raise ValueError("Invalid December day")
        return days

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    block_threshold: float = Field(strict=True, gt=0, le=1)
    challenge_threshold: float = Field(default=0.35, strict=True, ge=0, lt=1)
    velocity_window_seconds: int = Field(default=120, strict=True, ge=1, le=3600)
    velocity_limit: int = Field(default=4, strict=True, ge=2, le=31)
    smurfing_max_bob: Decimal = Field(default=Decimal("250"), gt=0, le=10**9, decimal_places=2)
    smurfing_total_bob: Decimal = Field(default=Decimal("500"), gt=0, le=10**10, decimal_places=2)
    smurfing_min_senders: int = Field(default=5, strict=True, ge=2, le=1000)
    drain_threshold: float = Field(default=0.80, strict=True, gt=0, le=1)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.challenge_threshold >= self.block_threshold:
            raise ValueError("Challenge threshold must be below block threshold")
        return self

    @classmethod
    def initial(cls, threshold: float) -> Self:
        return cls(block_threshold=threshold, challenge_threshold=min(0.35, threshold * 0.8))


class PolicyVersion(Policy):
    version: int = Field(ge=1, strict=True)


class PolicyUpdate(Policy):
    expected_version: int = Field(ge=1, strict=True)
    user: Identifier
    reason: Literal["calibration", "incident", "pilot", "review", "rollback"]


class LocalRisk(BaseModel):
    signals: list[Factor] = Field(default_factory=list)
    calendar: list[str] = Field(default_factory=list)


class Score(BaseModel):
    transaction_id: str
    decision: Action
    mode: Mode = "enforce"
    recommendation: Action
    bolivia: LocalRisk = Field(default_factory=LocalRisk)

    @model_validator(mode="before")
    @classmethod
    def legacy_recommendation(cls, data: object) -> object:
        if isinstance(data, dict) and "recommendation" not in data:
            return {**data, "recommendation": data.get("decision")}
        return data

    challenge_reasons: list[Factor] = Field(default_factory=list)
    challenge_threshold: float | None = None
    policy_version: int = 1
    model_score: float = Field(ge=0, le=1)
    threshold: float
    model_version: str
    triggered_rules: list[Factor]
    top_model_factors: list[Factor]


class ShadowAlert(BaseModel):
    sequence: int
    transaction_token: Identifier
    timestamp: AwareDatetime
    recommendation: Action
    model_score: float
    policy_version: int
    signals: list[str]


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
    chain_verified: bool
    prev_hash: str
    record_hash: str
    feature_values: dict[str, float] = Field(default_factory=dict)
    policy: PolicyVersion | None = None
    schema_version: Literal["1.0"] = "1.0"
    transaction: Transfer
    score: Score
    score_sequence: int
    graph: CaseGraph
