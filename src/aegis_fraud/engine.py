"""Model artifact and stateful decision policy."""

from hashlib import sha256
from pathlib import Path

import lightgbm as lgb
import numpy as np
from pydantic import BaseModel, Field

from .bolivia import assess
from .drift import Baseline
from .features import Features
from .schema import Action, Factor, LocalRisk, Mode, Policy, PolicyVersion, Score, Transfer

DEFAULT_MODEL = Path("artifacts/model.json")


def mobile_blocks(tx: Transfer) -> list[Factor]:
    """Use upstream integrity verdicts, never infer compromise from accessibility use."""
    matches = []
    if tx.accessibility_overlay_active:
        matches.append(
            Factor(
                code="accessibility_overlay_active",
                explanation="The bank detected a suspicious overlay on the payment screen",
            )
        )
    if tx.qr_payload_mismatch:
        matches.append(
            Factor(
                code="qr_payload_mismatch",
                explanation="QR payment data differs from the verified payment instructions",
            )
        )
    return matches


class Artifact(BaseModel):
    threshold: float = Field(gt=0, le=1)
    model: str
    baseline: Baseline | None = None

    @property
    def version(self) -> str:
        return sha256(self.model_dump_json(exclude_none=True).encode()).hexdigest()[:16]

    @classmethod
    def load(cls, path: Path) -> "Artifact":
        if not path.is_file():
            raise FileNotFoundError(f"Missing {path}. Run uv run aegis-train first.")
        return cls.model_validate_json(path.read_bytes())


class Engine:
    def __init__(self, artifact: Artifact, mode: Mode = "enforce") -> None:
        self.mode = mode
        self.model = lgb.Booster(model_str=artifact.model)
        if self.model.feature_name() != list(Features._fields):
            raise ValueError("Incompatible feature schema")
        self.threshold = artifact.threshold
        self.version = artifact.version
        self.artifact = artifact
        self.policy = PolicyVersion(**Policy.initial(artifact.threshold).model_dump(), version=1)

    def decide(self, tx: Transfer, features: Features) -> Score:
        return self.batch([(tx, features)])[0]

    def batch(
        self,
        items: list[tuple[Transfer, Features]],
        matches: list[list[Factor]] | None = None,
        local: list[LocalRisk] | None = None,
    ) -> list[Score]:
        if not items:
            return []
        matrix = np.asarray([row for _, row in items], dtype=np.float64)
        probabilities = np.asarray(self.model.predict(matrix, num_threads=1))
        decisions: list[Score] = []
        for (tx, features), raw in zip(items, probabilities, strict=True):
            probability = float(raw)
            rules = features.rules(self.policy) if matches is None else matches[len(decisions)]
            rules = [*rules, *mobile_blocks(tx)]
            block = bool(rules) or probability >= self.policy.block_threshold
            context = (
                local[len(decisions)] if local is not None else assess(tx, features, self.policy)
            )
            reasons = [] if block else features.challenges(probability, self.policy)
            if not block:
                reasons.extend(context.signals)
                if tx.is_new_ip_country:
                    reasons.append(
                        Factor(
                            code="is_new_ip_country",
                            explanation="The bank reports a new IP country for this session",
                        )
                    )
            action: Action = "block" if block else ("challenge" if reasons else "allow")
            decisions.append(
                Score(
                    transaction_id=tx.transaction_id,
                    mode=self.mode,
                    bolivia=context,
                    recommendation=action,
                    decision="allow" if self.mode == "shadow" else action,
                    challenge_reasons=reasons,
                    challenge_threshold=self.policy.challenge_threshold,
                    policy_version=self.policy.version,
                    model_score=probability,
                    threshold=self.policy.block_threshold,
                    model_version=self.version,
                    triggered_rules=rules,
                    top_model_factors=self.explain(features) if block or reasons else [],
                )
            )
        return decisions

    def explain(self, features: Features) -> list[Factor]:
        # LightGBM returns additive log-odds contributions plus the intercept.
        values = np.asarray(
            self.model.predict(
                np.asarray([features], dtype=np.float64), pred_contrib=True, num_threads=1
            )
        )[0]
        descriptions = features.describe()
        return [
            Factor(
                code=Features._fields[i],
                explanation=descriptions[i],
                log_odds_contribution=float(values[i]),
            )
            for i in np.argsort(-values[:-1])[:3]
            if values[i] > 0
        ]
