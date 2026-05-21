"""Config loader: config.yml + keyring credentials."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import keyring
import yaml

from csk.constants import (
    KEYRING_SERVICE_AUTH,
    KEYRING_SERVICE_EMAIL,
    RESOURCE_113,
    RESOURCE_114,
    RESOURCE_115,
    RESOURCE_119,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.yml"


@dataclass(frozen=True)
class Config:
    raw: dict[str, Any]
    primary_id: str
    fallback_ids: tuple[str, ...]
    tracked_extra_ids: tuple[str, ...]
    start_hour: int
    end_hour: int
    advance_days: int
    booking_titles: dict[str, str]
    weekly_quota: int
    a_username: str
    b_username: str
    ntp: dict[str, Any]
    book: dict[str, Any]
    cancel_refill: dict[str, Any]
    cancel_offset_s: int
    remind_hours_before: int
    headless: bool
    state_path: Path
    logs_dir: Path

    def fallback_resources(self) -> tuple[str, ...]:
        return self.fallback_ids

    def all_tracked_resources(self) -> tuple[str, ...]:
        """All carrels CSK should scan (primary + BOOK fallbacks + manually-tracked).

        Used by CANCEL/REMIND/RECONCILE to discover holdings across every
        carrel the user might have a booking on (including ones CSK never
        auto-books, like Carrel - 111 if added to tracked_extra).
        """
        return (self.primary_id, *self.fallback_ids, *self.tracked_extra_ids)


def load_config(path: Path = CONFIG_PATH) -> Config:
    """Load config.yml and return a Config dataclass."""
    if not path.exists():
        raise RuntimeError(
            f"config.yml not found at {path}. Copy config.example.yml to config.yml."
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))

    resources = raw.get("resources", {})
    fallback_map = resources.get("fallback_ids", {})
    tracked_extra_map = resources.get("tracked_extra", {}) or {}
    return Config(
        raw=raw,
        primary_id=resources.get("primary_id", RESOURCE_119),
        fallback_ids=tuple(fallback_map.values()) or (RESOURCE_113, RESOURCE_114, RESOURCE_115),
        tracked_extra_ids=tuple(tracked_extra_map.values()),
        start_hour=raw.get("window", {}).get("start_hour", 14),
        end_hour=raw.get("window", {}).get("end_hour", 23),
        advance_days=raw.get("window", {}).get("advance_days", 4),
        booking_titles=raw.get("booking_titles", {"A": "1", "B": "2"}),
        weekly_quota=raw.get("quota", {}).get("weekly", 20),
        a_username=raw.get("owners", {}).get("A_username", ""),
        b_username=raw.get("owners", {}).get("B_username", ""),
        ntp=raw.get("ntp", {}),
        book=raw.get("book", {}),
        cancel_refill=raw.get("cancel_refill", {}),
        cancel_offset_s=raw.get("cancel", {}).get("fire_offset_before_hour_s", 5),
        remind_hours_before=raw.get("remind", {}).get("hours_before", 2),
        headless=raw.get("playwright", {}).get("headless", True),
        state_path=ROOT / raw.get("paths", {}).get("state_file", "state.json"),
        logs_dir=ROOT / raw.get("paths", {}).get("logs_dir", "logs"),
    )


def get_account_credential(account: str) -> tuple[str, str]:
    """Read EID/password from keyring service `csk`. account ∈ {'A', 'B'}."""
    suffix = account.lower()
    eid = keyring.get_password(KEYRING_SERVICE_AUTH, f"eid_{suffix}")
    pwd = keyring.get_password(KEYRING_SERVICE_AUTH, f"password_{suffix}")
    if not eid or not pwd:
        raise RuntimeError(
            f"Keyring missing eid_{suffix}/password_{suffix} in service "
            f"{KEYRING_SERVICE_AUTH!r}. Run `python -m csk.cli login --account {account}` "
            "to save credentials."
        )
    return eid, pwd


def set_account_credential(account: str, eid: str, password: str) -> None:
    suffix = account.lower()
    keyring.set_password(KEYRING_SERVICE_AUTH, f"eid_{suffix}", eid)
    keyring.set_password(KEYRING_SERVICE_AUTH, f"password_{suffix}", password)


def get_email_config() -> dict[str, Any] | None:
    """Read SMTP creds from keyring service `csk-email`. None if not configured."""
    fields = ("smtp_host", "smtp_port", "sender", "password", "recipient")
    values = {f: keyring.get_password(KEYRING_SERVICE_EMAIL, f) for f in fields}
    if any(v is None for v in values.values()):
        return None
    values["smtp_port"] = int(values["smtp_port"])
    return values


def set_email_config(host: str, port: int, sender: str,
                     password: str, recipient: str) -> None:
    keyring.set_password(KEYRING_SERVICE_EMAIL, "smtp_host", host)
    keyring.set_password(KEYRING_SERVICE_EMAIL, "smtp_port", str(port))
    keyring.set_password(KEYRING_SERVICE_EMAIL, "sender", sender)
    keyring.set_password(KEYRING_SERVICE_EMAIL, "password", password)
    keyring.set_password(KEYRING_SERVICE_EMAIL, "recipient", recipient)
