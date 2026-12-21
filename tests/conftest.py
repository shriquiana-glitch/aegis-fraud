from pathlib import Path

import pytest

from aegis_fraud.train import train


@pytest.fixture(scope="session")
def model_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("model")
    train(folder, days=10, daily=300)
    return folder / "model.json"
