"""Runtime settings read from the environment, with an optional `.env` file."""

import os
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BACKEND_DIR.parent
IST = ZoneInfo("Asia/Kolkata")


def _load_dotenv() -> None:
    """Load KEY=VALUE pairs from backend/.env or the project .env without overriding real env vars."""
    for path in (BACKEND_DIR / ".env", PROJECT_DIR / ".env"):
        if not path.is_file():
            continue
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _resolve_sqlite_url(url: str) -> str:
    """Make relative SQLite paths relative to the backend folder, not the working directory."""
    prefix = "sqlite:///"
    if not url.startswith(prefix) or url.startswith(prefix + "/"):
        return url
    target = Path(url[len(prefix):])
    if target.is_absolute() or str(target) == ":memory:":
        return url
    return prefix + (BACKEND_DIR / target).resolve().as_posix()


def _resolve_dir(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (BACKEND_DIR / path).resolve()


_load_dotenv()

# Values that have appeared in this repository, so they must never sign anything.
_PUBLISHED_KEYS = {"fdr-portal-local-development-key-change-me", "change-me-to-a-long-random-string"}


def _secret_key() -> str:
    """SECRET_KEY from the environment, else a random key generated once and kept in backend/data."""
    value = os.environ.get("SECRET_KEY", "").strip()
    if value and value not in _PUBLISHED_KEYS:
        return value
    path = BACKEND_DIR / "data" / "secret_key"
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
        path.chmod(0o600)
    return path.read_text(encoding="utf-8").strip()


@dataclass(frozen=True)
class Settings:
    secret_key: str = _secret_key()
    database_url: str = _resolve_sqlite_url(os.environ.get("DATABASE_URL", "sqlite:///./data/fdr.db"))
    upload_dir: Path = _resolve_dir(os.environ.get("UPLOAD_DIR", "./uploads"))
    frontend_dist: Path = _resolve_dir(os.environ.get("FRONTEND_DIST", "../frontend/dist"))
    cors_origins: list[str] = field(
        default_factory=lambda: [
            origin.strip()
            for origin in os.environ.get(
                "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
            ).split(",")
            if origin.strip()
        ]
    )
    jwt_algorithm: str = "HS256"
    jwt_expire_hours: int = 12
    max_upload_bytes: int = 10 * 1024 * 1024
    alert_interval_seconds: int = int(os.environ.get("ALERT_INTERVAL_SECONDS", "600"))
    run_scheduler: bool = os.environ.get("RUN_SCHEDULER", "1") != "0"
    auto_seed: bool = os.environ.get("AUTO_SEED", "1") != "0"
    # Demo mode creates accounts with published passwords. Off unless asked for.
    demo_mode: bool = os.environ.get("DEMO_MODE", "0") == "1"
    admin_email: str = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    admin_password: str = os.environ.get("ADMIN_PASSWORD", "")
    # PayPal (sandbox only). Credentials come from the environment and are never sent to the browser.
    paypal_client_id: str = os.environ.get("PAYPAL_CLIENT_ID", "")
    paypal_client_secret: str = os.environ.get("PAYPAL_CLIENT_SECRET", "")
    # ID of the webhook registered for this app. Without it, incoming webhooks are refused.
    paypal_webhook_id: str = os.environ.get("PAYPAL_WEBHOOK_ID", "").strip()
    paypal_currency: str = os.environ.get("PAYPAL_CURRENCY", "USD").strip().upper() or "USD"
    paypal_inr_per_unit: float = float(os.environ.get("PAYPAL_INR_PER_UNIT", "83") or "83")
    # AI drafting assistant (Anthropic Messages API). Optional: without a key the Copilot buttons are disabled.
    anthropic_api_key: str = os.environ.get("ANTHROPIC_API_KEY", "")
    anthropic_model: str = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5").strip() or "claude-sonnet-5-5"
    app_base_url: str = os.environ.get("APP_BASE_URL", "http://localhost:5173").rstrip("/")


settings = Settings()


def today() -> date:
    """Today's date in India, used for every maturity calculation."""
    return datetime.now(IST).date()


def utcnow() -> datetime:
    """Timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)
