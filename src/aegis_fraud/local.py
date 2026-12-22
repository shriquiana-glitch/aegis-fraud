"""Disposable, loopback-only demonstration with no external database connection."""

from pathlib import Path
from secrets import token_bytes
from tempfile import TemporaryDirectory

import uvicorn

from .api import create_app
from .security import Access, Tokens


def main() -> None:
    with TemporaryDirectory(prefix="aegis-local-") as directory:
        app = create_app(
            db_path=Path(directory) / "pilot.sqlite3",
            access=Access(Tokens(token_bytes(32)), {}, True, "risk_admin"),
        )
        uvicorn.run(app, host="127.0.0.1", port=8000, proxy_headers=False, access_log=False)
