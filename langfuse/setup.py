"""Makes langfuse/.env, with a new password for everything, and langfuse/keys/.env, with
only the two keys the buddy needs. Safe to run again: it never changes an existing login.

    uv run python langfuse/setup.py
"""
import secrets
import sys
from pathlib import Path

ENV_FILE = Path(__file__).with_name(".env")
KEYS_FILE = Path(__file__).parent / "keys" / ".env"
KEY_NAMES = ("LANGFUSE_INIT_PROJECT_PUBLIC_KEY=", "LANGFUSE_INIT_PROJECT_SECRET_KEY=")


def main() -> int:
    if ENV_FILE.exists():
        print(f"{ENV_FILE} is already there, so your login hasn't changed.")
    else:
        make_settings()
        print(f"Made {ENV_FILE}. Your login is in its first few lines.")

    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    keys = [line for line in lines if line.startswith(KEY_NAMES)]
    KEYS_FILE.parent.mkdir(exist_ok=True)
    KEYS_FILE.write_text("\n".join(keys) + "\n", encoding="utf-8")
    print(f"Made {KEYS_FILE}, which the buddy uses to record.")
    return 0


def make_settings() -> None:
    def new() -> str:
        return secrets.token_hex(24)

    settings = {
        "LANGFUSE_INIT_USER_EMAIL": "admin@example.com",
        "LANGFUSE_INIT_USER_PASSWORD": f"Buddy-{secrets.token_hex(6)}",
        "LANGFUSE_INIT_USER_NAME": "Admin",
        "LANGFUSE_INIT_ORG_ID": "oncall-buddy",
        "LANGFUSE_INIT_ORG_NAME": "On-call buddy",
        "LANGFUSE_INIT_PROJECT_ID": "oncall-buddy",
        "LANGFUSE_INIT_PROJECT_NAME": "On-call buddy",
        "LANGFUSE_INIT_PROJECT_PUBLIC_KEY": f"pk-lf-{new()}",
        "LANGFUSE_INIT_PROJECT_SECRET_KEY": f"sk-lf-{new()}",
        "LANGFUSE_IMAGE_TAG": "4.108.0",
        "TELEMETRY_ENABLED": "false",
        "NEXTAUTH_SECRET": new(),
        "SALT": new(),
        "ENCRYPTION_KEY": secrets.token_hex(32),
        "CLICKHOUSE_PASSWORD": new(),
        "REDIS_AUTH": new(),
    }
    postgres, minio = new(), new()
    settings |= {
        "POSTGRES_PASSWORD": postgres,
        "DATABASE_URL": f"postgresql://postgres:{postgres}@postgres:5432/postgres",
        "MINIO_ROOT_PASSWORD": minio,
        "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY": minio,
        "LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY": minio,
        "LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY": minio,
    }
    lines = ["# Never commit this file. The first two lines are your login for http://localhost:3000"]
    lines += [f"{name}={value}" for name, value in settings.items()]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
