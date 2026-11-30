import json
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet


def atomic_write(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(data)
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return default


def write_json(path: Path, value) -> None:
    atomic_write(path, json.dumps(value, allow_nan=False).encode())


def read_config(path: Path, key: str):
    try:
        return json.loads(Fernet(key).decrypt(path.read_bytes()))
    except FileNotFoundError:
        return None


def write_config(path: Path, key: str, value: dict) -> None:
    atomic_write(path, Fernet(key).encrypt(json.dumps(value, allow_nan=False).encode()))
