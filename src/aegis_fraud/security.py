"""Secrets never enter the ledger or client responses."""

import hmac
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .schema import Transfer

type Role = Literal["service", "admin", "verifier", "demo"]


def secret(name: str) -> str:
    value = os.getenv(name, "")
    path = os.getenv(name + "_FILE")
    if path:
        if value:
            raise ValueError(f"Set only one source for {name}")
        value = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    return value


@dataclass(frozen=True, repr=False)
class Tokens:
    key: bytes

    def __post_init__(self) -> None:
        if len(self.key) < 32:
            raise ValueError("AEGIS_HASH_SALT must contain at least 32 bytes")

    def digest(self, namespace: str, value: str) -> str:
        return hmac.digest(self.key, (namespace + "\x00" + value).encode(), "sha256").hex()

    def transfer(self, tx: Transfer) -> Transfer:
        return tx.model_copy(
            update={
                "transaction_id": self.digest("transaction", tx.transaction_id),
                "sender": self.digest("account", tx.sender),
                "recipient": self.digest("account", tx.recipient),
                "device": self.digest("device", tx.device),
            }
        )


@dataclass(frozen=True, repr=False)
class Access:
    tokens: Tokens
    keys: dict[Role, bytes]
    demo: bool
    operator: str

    @classmethod
    def load(cls) -> "Access":
        demo = os.getenv("AEGIS_LOCAL_DEMO") == "1"
        tokens = Tokens(secret("AEGIS_HASH_SALT").encode())
        keys: dict[Role, bytes] = {}
        for role, name in KEY_NAMES.items():
            value = secret(name)
            if not value:
                if role == "service" and not demo:
                    raise ValueError("Set AEGIS_API_KEY or explicitly enable local demo")
                continue
            if len(value) < 32 or any(not 33 <= ord(c) <= 126 for c in value):
                raise ValueError(f"{name} must have at least 32 visible ASCII characters")
            key = value.encode()
            if key in keys.values() or key == tokens.key:
                raise ValueError("Use independent credentials for every purpose")
            keys[role] = key
        if keys and demo:
            raise ValueError("Do not combine demo mode and production credentials")
        return cls(tokens, keys, demo, os.environ.get("AEGIS_ADMIN_USER", "risk_admin"))

    def identify(self, key: bytes) -> Role | None:
        return next(
            (role for role, expected in self.keys.items() if hmac.compare_digest(key, expected)),
            None,
        )


KEY_NAMES: dict[Role, str] = {
    "service": "AEGIS_API_KEY",
    "admin": "AEGIS_ADMIN_KEY",
    "verifier": "AEGIS_STEP_UP_KEY",
}


class Guard:
    """Reject unauthorized requests before body parsing, including duplicate headers."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == "/healthz":
            await self.app(scope, receive, send)
            return
        config: Access = scope["app"].state.access
        headers = Headers(scope=scope)
        role: Role | None = None
        if config.demo:
            client = scope.get("client")
            host = headers.get("host", "").lower().split(":", 1)[0]
            if (
                client
                and client[0] in ("127.0.0.1", "::1")
                and (
                    host in {"127.0.0.1", "localhost"}
                    or headers.get("host", "").startswith("[::1]")
                )
                and "forwarded" not in headers
                and "x-forwarded-for" not in headers
            ):
                role = "demo"
        else:
            keys = headers.getlist("x-api-key")
            if len(keys) == 1:
                role = config.identify(keys[0].encode("latin1"))
        if role is None:
            await JSONResponse(
                {"detail": "Authentication required"}, 401, headers={"WWW-Authenticate": "ApiKey"}
            )(scope, receive, send)
            return
        if (role == "verifier" and scope["path"] != "/v1/settle") or (
            role == "admin" and scope["path"] != "/v1/policy"
        ):
            await JSONResponse({"detail": "Forbidden"}, 403)(scope, receive, send)
            return
        scope.setdefault("state", {})["role"] = role
        await self.app(scope, receive, send)
