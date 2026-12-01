"""Create a local .env with random credentials; never overwrite an existing file."""
import secrets
from pathlib import Path


def main():
    path = Path(__file__).resolve().parents[1] / ".env"
    values = {
        "APP_DATA_DIR": "data",
        "APP_SECRET_KEY": secrets.token_urlsafe(48),
        "APP_DRAFT_ENCRYPTION_KEY": secrets.token_urlsafe(48),
        "APP_INITIAL_ADMIN_PASSWORD": "Aa1!" + secrets.token_urlsafe(24),
        "APP_COOKIE_SECURE": "false",
        "APP_BIND_ADDRESS": "127.0.0.1",
        "APP_RUN_TTL_SECONDS": "1800",
        "APP_MAX_UPLOAD_BYTES": "20971520",
        "APP_RAW_DRAFT_TTL_SECONDS": "1209600",
    }
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write("# Private local configuration. Never commit this file.\n")
            handle.writelines(f"{key}={value}\n" for key, value in values.items())
        path.chmod(0o600)
    except FileExistsError:
        raise SystemExit(".env already exists; kept unchanged.")
    print("Created .env for local HTTP use. Read the temporary admin password there.")
    print("For deployment, configure HTTPS and set APP_COOKIE_SECURE=true.")


if __name__ == "__main__":
    main()
