import secrets
from collections.abc import Mapping
from pathlib import Path

from cryptography.fernet import Fernet

from .storage import read_json, write_json


RUNTIME_KEYS = ("DECK_ENCRYPTION_KEY", "FT_API_PASSWORD", "FT_API_JWT", "FT_WS_TOKEN")
BACKTEST_KEYS = {
    "DECK_ENCRYPTION_KEY": "BT_ENCRYPTION_KEY",
    "FT_API_PASSWORD": "FT_API_PASSWORD",
    "FT_API_JWT": "BT_API_JWT",
    "FT_WS_TOKEN": "BT_WS_TOKEN",
}
MANAGER_KEYS = (*RUNTIME_KEYS, "DECK_SESSION_KEY", "BT_ENCRYPTION_KEY", "BT_API_JWT", "BT_WS_TOKEN")
FILENAME = "secrets.json"


def mask_secret(value: str) -> str:
    if len(value) <= 3:
        return "*" * len(value)
    return f"{value[:2]}{'*' * min(max(len(value) - 3, 4), 12)}{value[-1]}"


def initialize_secrets(
    data_dir: Path, backtest_dir: Path, env: Mapping[str, str]
) -> dict[str, str]:
    path = data_dir / FILENAME
    saved = read_json(path, {})
    effective = {
        key: env.get(key)
        or saved.get(key)
        or (
            Fernet.generate_key().decode()
            if key.endswith("ENCRYPTION_KEY")
            else secrets.token_urlsafe(32)
        )
        for key in MANAGER_KEYS
    }
    backtest = {target: effective[source] for target, source in BACKTEST_KEYS.items()}
    write_json(path, effective)
    write_json(backtest_dir / FILENAME, backtest)
    return effective


def runtime_secrets(data_dir: Path, env: Mapping[str, str]) -> dict[str, str] | None:
    overrides = {key: env[key] for key in RUNTIME_KEYS if env.get(key)}
    if len(overrides) == len(RUNTIME_KEYS):
        return overrides
    saved = read_json(data_dir / FILENAME, {}) | overrides
    return (
        {key: saved[key] for key in RUNTIME_KEYS}
        if all(saved.get(k) for k in RUNTIME_KEYS)
        else None
    )
