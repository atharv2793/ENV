"""Gateway settings from environment variables, with local defaults."""
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    db_dsn: str = os.getenv("DB_DSN", "postgresql://ocems:ocems@localhost:5432/ocems")
    block_lookback_hours: int = int(os.getenv("BLOCK_LOOKBACK_HOURS", "2"))
    # Disk buffer between the DAS reader and the database (gateway/buffer.py)
    buffer_dir: str = os.getenv("BUFFER_DIR", os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".runtime", "buffer"))
    buffer_max_days: float = float(os.getenv("BUFFER_MAX_DAYS", "7"))

    # Uploader (CPCB / MPCB portal submission)
    upload_url: str = os.getenv("UPLOAD_URL", "")
    upload_api_key: str = os.getenv("UPLOAD_API_KEY", "")
    upload_auth_header: str = os.getenv("UPLOAD_AUTH_HEADER", "Authorization")
    upload_auth_prefix: str = os.getenv("UPLOAD_AUTH_PREFIX", "Bearer ")
    upload_interval_s: float = float(os.getenv("UPLOAD_INTERVAL_S", "900"))
    upload_timeout_s: float = float(os.getenv("UPLOAD_TIMEOUT_S", "20"))
    upload_lag_minutes: float = float(os.getenv("UPLOAD_LAG_MINUTES", "2"))
    upload_batch_size: int = int(os.getenv("UPLOAD_BATCH_SIZE", "200"))
    upload_max_attempts: int = int(os.getenv("UPLOAD_MAX_ATTEMPTS", "5"))
