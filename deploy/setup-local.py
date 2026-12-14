"""Generate the file-backed credentials for the local Compose project."""

import errno
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

directory = Path(__file__).resolve().parents[1] / ".local-secrets"


def database_url(role: str, database: str) -> str:
    return f"postgresql://{role}:{secrets.token_urlsafe(32)}@postgres:5432/{database}"


def create_credentials() -> None:
    values = {
        "postgres-password": secrets.token_urlsafe(32),
        "migration-database-url": database_url("memoramum_migrate", "memoramum"),
        "app-database-url": database_url("memoramum_app", "memoramum"),
        "test-database-url": database_url("memoramum_test", "memoramum_test"),
        "attestation-key": secrets.token_urlsafe(48),
        "api-tokens": f"system:local-admin={secrets.token_urlsafe(32)}",
        "mcp-tokens": f"agent:local={secrets.token_urlsafe(32)}",
    }
    if not directory.exists():
        # Publish the full credential set together, keeping it private until
        # then and letting parallel setup invocations reuse the winning set.
        with TemporaryDirectory(prefix=".local-secrets-", dir=directory.parent) as temp:
            parent = Path(temp)
            parent.chmod(0o700)
            staging = parent / "secrets"
            staging.mkdir(mode=0o700)
            staging.chmod(0o700)
            for name, value in values.items():
                with (staging / name).open("x", encoding="utf-8") as file:
                    file.write(value + "\n")
                    # File-backed Compose secrets retain their host mode. The
                    # parent protects them while the runtime UID can read them.
                    os.fchmod(file.fileno(), 0o444)
            try:
                staging.rename(directory)
            except OSError as error:
                if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise

    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise SystemExit(f"{directory} must be a private directory (chmod 700)")
    for name in values:
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise SystemExit(f"Restore the missing or invalid local credential: {path}")
    print("Local credentials are ready.")


if __name__ == "__main__":
    create_credentials()
