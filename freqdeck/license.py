import base64
import json
import re
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .secrets import mask_secret
from .storage import read_json, write_json


DEFAULT_PUBLIC_KEY = "SYT8_MFESoKR0xs1Y3xr2JsGMv4M5mDvAdoDnxUcvQg"
POLAR_VALIDATE = "https://api.polar.sh/v1/customer-portal/license-keys/validate"
PREFIX = "FDPRO."
MAX_KEY_LENGTH = 4096
MAX_TIMESTAMP = 253402300799


class LicenseUnavailable(Exception):
    pass


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def decode(data: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", data):
        raise ValueError("Invalid license encoding.")
    decoded = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    if encode(decoded) != data:
        raise ValueError("Invalid license encoding.")
    return decoded


def sign_license(payload: dict, private_key: Ed25519PrivateKey) -> str:
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return f"{PREFIX}{encode(data)}.{encode(private_key.sign(data))}"


@dataclass(frozen=True)
class License:
    email: str
    issued_at: int
    expires_at: int | None
    key_preview: str = ""

    @property
    def expiry(self) -> str:
        if self.expires_at is None:
            return "Does not expire"
        return datetime.fromtimestamp(self.expires_at, UTC).strftime("%Y-%m-%d %H:%M UTC")


def parse_license(payload: dict, *, require_email: bool = True) -> License:
    email, issued, expiry = payload["email"], payload["issued_at"], payload["expires_at"]
    if (
        payload["tier"] != "pro"
        or not isinstance(email, str)
        or not email.strip()
        or (require_email and not re.fullmatch(r"[^\s@]+@[^\s@]+", email))
        or len(email) > 254
        or not valid_timestamp(issued)
        or (expiry is not None and (not valid_timestamp(expiry) or expiry <= issued))
    ):
        raise ValueError("Invalid FreqDeck Pro license.")
    if expiry is not None and expiry <= time.time():
        raise ValueError("This license has expired.")
    return License(email, issued, expiry)


def valid_timestamp(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_TIMESTAMP


def verify_license(key: str, public_key: str = DEFAULT_PUBLIC_KEY) -> License:
    if not key.startswith(PREFIX) or len(key) > MAX_KEY_LENGTH:
        raise ValueError("Invalid FreqDeck Pro license.")
    try:
        payload, signature = key.removeprefix(PREFIX).split(".")
        data = decode(payload)
        Ed25519PublicKey.from_public_bytes(decode(public_key)).verify(decode(signature), data)
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError
    except (InvalidSignature, ValueError):
        raise ValueError("Invalid FreqDeck Pro license.")
    try:
        return parse_license(value)
    except KeyError:
        raise ValueError("Invalid FreqDeck Pro license.")


def polar_timestamp(value: str) -> int:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError
    return int(timestamp.timestamp())


class LicenseStore:
    def __init__(self, path: Path, public_key: str, organization_id: str, benefit_id: str = ""):
        self.path = path
        self.public_key = public_key
        self.organization_id = organization_id
        self.benefit_id = benefit_id

    def active(self) -> License | None:
        try:
            saved = read_json(self.path, {})
            if saved.get("source") == "offline":
                return replace(
                    verify_license(saved["key"], self.public_key),
                    key_preview=mask_secret(saved["key"]),
                )
            if (
                self.organization_id
                and saved.get("source") == "polar"
                and saved.get("organization_id") == self.organization_id
                and (not self.benefit_id or saved.get("benefit_id") == self.benefit_id)
            ):
                return replace(
                    parse_license(saved["payload"], require_email=False),
                    key_preview=saved.get("key_preview", ""),
                )
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        return None

    async def validate(self, key: str, client: httpx.AsyncClient) -> dict:
        if not key or len(key) > MAX_KEY_LENGTH:
            raise ValueError("Enter a valid license key.")
        if key.startswith(PREFIX):
            verify_license(key, self.public_key)
            return {"source": "offline", "key": key, "key_preview": mask_secret(key)}
        if not self.organization_id:
            raise ValueError("Enter an offline FreqDeck Pro license starting with FDPRO.")
        try:
            response = await client.post(
                POLAR_VALIDATE, json={"key": key, "organization_id": self.organization_id}
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {400, 401, 403, 404, 422}:
                raise ValueError("Polar rejected this license.")
            raise LicenseUnavailable("Polar is unavailable. Try again later.")
        except httpx.RequestError:
            raise LicenseUnavailable("Polar is unavailable. Try again later.")
        try:
            data = response.json()
            if data["status"] != "granted" or data["organization_id"] != self.organization_id:
                raise ValueError
            benefit_id = data.get("benefit_id")
            if self.benefit_id and benefit_id != self.benefit_id:
                raise ValueError
            member = data.get("member") or {}
            customer = data.get("customer") or {}
            expiry = data["expires_at"]
            payload = {
                "tier": "pro",
                "email": (
                    (member.get("email") or "").strip()
                    or (customer.get("email") or "").strip()
                    or (customer.get("name") or "").strip()
                    or "Polar license"
                ),
                "issued_at": polar_timestamp(data["created_at"]),
                "expires_at": polar_timestamp(expiry) if expiry is not None else None,
            }
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
            raise ValueError("Polar did not return a valid license.")
        parse_license(payload, require_email=False)
        return {
            "source": "polar",
            "organization_id": self.organization_id,
            "benefit_id": benefit_id,
            "key_preview": mask_secret(key),
            "payload": payload,
        }

    def save(self, record: dict) -> None:
        write_json(self.path, record)

    def deactivate(self) -> None:
        self.path.unlink(missing_ok=True)
