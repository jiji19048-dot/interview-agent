import os
from pathlib import Path

from dotenv import dotenv_values


LOCAL_ENV_PATH = Path(__file__).resolve().parents[2] / ".env"


def setting(name: str, default: str = "", *, config_path: Path | None = None) -> str:
    if name in os.environ:
        return os.environ[name]
    values = dotenv_values(config_path or os.environ.get('INTERVIEW_BANK_ENV_FILE') or LOCAL_ENV_PATH)
    return values.get(name) or default
