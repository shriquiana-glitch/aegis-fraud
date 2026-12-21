"""Model artifact and stateful decision policy."""

from hashlib import sha256
from pathlib import Path

import lightgbm as lgb
import numpy as np
from pydantic import BaseModel, Field

from .features import Features
from .schema import Factor, Score, Transfer

DEFAULT_MODEL = Path("artifacts/model.json")


class Artifact(BaseModel):
    threshold: float = Field(gt=0, le=1)
    model: str

    @property
    def version(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()[:16]

    @classmethod
    def load(cls, path: Path) -> "Artifact":
        if not path.is_file():
            raise FileNotFoundError(f"Missing {path}. Run uv run aegis-train first.")
        return cls.model_validate_json(path.read_bytes())


class Engine:
    def __init__(self, artifact: Artifact) -> None:
        self.model = lgb.Booster(model_str=artifact.model)
        if self.model.feature_name() != list(Features._fields):
            raise ValueError("Incompatible feature schema")
        self.threshold = artifact.threshold
        self.version = artifact.version
        self.artifact = artifact

    def decide(self, tx: Transfer, features: Features) -> Score:
        return self.batch([(tx, features)])[0]

    def batch(self, items: list[tuple[Transfer, Features]]) -> list[Score]:
        if not items:
            return []
        matrix = np.asarray([row for _, row in items], dtype=np.float64)
        probabilities = np.asarray(self.model.predict(matrix, num_threads=1))
        decisions = []
        for (tx, features), raw in zip(items, probabilities, strict=True):
            probability = float(raw)
            rules = features.rules()
            block = bool(rules) or probability >= self.threshold
            decisions.append(
                Score(
                    transaction_id=tx.transaction_id,
                    decision="block" if block else "allow",
                    model_score=probability,
                    threshold=self.threshold,
                    model_version=self.version,
                    triggered_rules=rules,
                    top_model_factors=self.explain(features) if block else [],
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
