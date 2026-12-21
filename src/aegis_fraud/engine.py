"""Model artifact and stateful decision policy."""

import math
from collections import OrderedDict
from hashlib import sha256
from pathlib import Path
from threading import Lock

import lightgbm as lgb
import numpy as np
from pydantic import BaseModel, Field

from .features import Features, History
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


class Conflict(ValueError):
    pass


class Engine:
    def __init__(self, artifact: Artifact) -> None:
        self.model = lgb.Booster(model_str=artifact.model)
        if self.model.feature_name() != list(Features._fields):
            raise ValueError("Incompatible feature schema")
        self.threshold = artifact.threshold
        self.version = artifact.version
        self.history = History()
        self.cache: OrderedDict[str, tuple[Transfer, Score]] = OrderedDict()
        self.lock = Lock()

    def score(self, tx: Transfer) -> Score:
        with self.lock:
            existing = self.cache.get(tx.transaction_id)
            if existing:
                if existing[0] != tx:
                    raise Conflict("Transaction ID already used for a different attempt")
                return existing[1]
            result = self._decide(tx, self.history.read(tx))
            self.history.record(tx)
            self.cache[tx.transaction_id] = tx, result
            if len(self.cache) > 10_000:
                self.cache.popitem(last=False)
            return result

    def _decide(self, tx: Transfer, features: Features) -> Score:
        # LightGBM returns additive log-odds contributions plus the intercept.
        values = np.asarray(
            self.model.predict(
                np.asarray([features], dtype=np.float64), pred_contrib=True, num_threads=1
            )
        )[0]
        probability = 1 / (1 + math.exp(-float(values.sum())))
        descriptions = features.describe()
        factors = [
            Factor(
                code=Features._fields[i],
                explanation=descriptions[i],
                log_odds_contribution=float(values[i]),
            )
            for i in np.argsort(-values[:-1])[:3]
            if values[i] > 0
        ]
        rules = features.rules()
        return Score(
            transaction_id=tx.transaction_id,
            decision="block" if rules or probability >= self.threshold else "allow",
            model_score=probability,
            threshold=self.threshold,
            model_version=self.version,
            triggered_rules=rules,
            top_model_factors=factors,
        )
