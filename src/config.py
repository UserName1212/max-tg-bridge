import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    telegram_owner_id: int | None
    telegram_api_url: str | None
    telegram_local_files: bool
    max_phone: str | None
    data_dir: Path


def load_config() -> Config:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is required")

    owner_raw = os.environ.get("TELEGRAM_OWNER_ID", "").strip()
    owner_id = int(owner_raw) if owner_raw else None

    api_url = os.environ.get("TELEGRAM_API_URL", "").strip() or None
    local_files = os.environ.get("TELEGRAM_LOCAL_FILES", "1").strip().lower() in ("1", "true", "yes")

    max_phone = os.environ.get("MAX_PHONE", "").strip() or None
    data_dir = Path(os.environ.get("DATA_DIR", "/app/data"))
    data_dir.mkdir(parents=True, exist_ok=True)

    return Config(
        telegram_bot_token=token,
        telegram_owner_id=owner_id,
        telegram_api_url=api_url,
        telegram_local_files=local_files,
        max_phone=max_phone,
        data_dir=data_dir,
    )
