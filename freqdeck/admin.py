import hashlib
import hmac
import secrets
from pathlib import Path

from .storage import read_json


def derive_password(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 1024**2)


def password_record(password: str) -> dict[str, str]:
    salt = secrets.token_bytes(16)
    return {"salt": salt.hex(), "hash": derive_password(password, salt).hex()}


class Admin:
    def __init__(self, path: Path, env_password: str | None):
        self.path = path
        self.env_password = env_password

    def configured(self) -> bool:
        return bool(self.env_password) or self.path.exists()

    def verify(self, password: str) -> bool:
        if self.env_password:
            return hmac.compare_digest(password.encode(), self.env_password.encode())
        saved = read_json(self.path)
        return bool(saved) and hmac.compare_digest(
            derive_password(password, bytes.fromhex(saved["salt"])), bytes.fromhex(saved["hash"])
        )
