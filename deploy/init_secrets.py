"""Generate local pilot secrets once. Use an institution-managed vault for deployment."""

from pathlib import Path
from secrets import token_hex


def main() -> None:
    directory = Path("secrets")
    # The private parent protects the host files. A bind-mounted secret must be
    # readable inside its assigned containers by two different non-root UIDs.
    directory.mkdir(mode=0o700, exist_ok=False)
    for name in (
        "hash_salt",
        "api_key",
        "admin_key",
        "step_up_key",
        "pg_bootstrap",
        "pg_app",
        "analyst_key",
        "webhook_secret",
    ):
        path = directory / name
        with path.open("x", encoding="ascii", newline="\n") as stream:
            stream.write(token_hex(32) + "\n")
        path.chmod(0o444)


if __name__ == "__main__":
    main()
