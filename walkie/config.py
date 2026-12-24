"""Configuration loading and persistence for the Walkie-Talkie server."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


SECRET_FIELDS = {"pin_code", "twilio_auth_token", "sms_webhook_token"}


@dataclass
class AppConfig:
    """Runtime and persisted configuration for the Walkie-Talkie app."""

    host: str = "0.0.0.0"
    https_port: int = 8443
    http_port: int = 8000
    tailscale_port: int = 8989
    data_dir: str = "data"
    room_name: str = "Home Walkie-Talkie"
    pin_code: str = ""

    # Audio & desktop behavior
    save_live_clips: bool = True
    laptop_speaker: bool = False
    laptop_notify: bool = True
    max_saved_clips: int = 200

    # Cellular SMS fallback settings
    sms_provider: str = "disabled"  # disabled | twilio | webhook | gsm
    auto_sms_fallback: bool = False
    sms_default_to: str = ""

    # Twilio settings
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""

    # Generic HTTP webhook SMS gateway settings
    sms_webhook_url: str = ""
    sms_webhook_token: str = ""

    # USB GSM modem (AT commands) settings
    sms_serial_port: str = "/dev/ttyUSB0"
    sms_serial_baud: int = 115200

    # Quick-tap home phrases shown in UI
    quick_phrases: list[str] = field(
        default_factory=lambda: [
            "Come here please",
            "Dinner is ready!",
            "Call me",
            "On my way",
        ]
    )

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).resolve()

    @property
    def certs_path(self) -> Path:
        return self.data_path / "certs"

    @property
    def audio_path(self) -> Path:
        return self.data_path / "audio"

    @property
    def db_path(self) -> Path:
        return self.data_path / "walkie.db"

    @property
    def settings_file(self) -> Path:
        return self.data_path / "settings.json"

    def ensure_dirs(self) -> None:
        self.data_path.mkdir(parents=True, exist_ok=True)
        self.certs_path.mkdir(parents=True, exist_ok=True)
        self.audio_path.mkdir(parents=True, exist_ok=True)

    def to_public_dict(self) -> dict[str, Any]:
        """Return settings safe to send to web clients (secrets redacted)."""
        return {
            "room_name": self.room_name,
            "pin_enabled": bool(self.pin_code),
            "save_live_clips": self.save_live_clips,
            "laptop_speaker": self.laptop_speaker,
            "laptop_notify": self.laptop_notify,
            "sms_provider": self.sms_provider,
            "auto_sms_fallback": self.auto_sms_fallback,
            "sms_default_to": self.sms_default_to,
            "twilio_account_sid": self.twilio_account_sid,
            "twilio_auth_token_set": bool(self.twilio_auth_token),
            "twilio_from_number": self.twilio_from_number,
            "sms_webhook_url": self.sms_webhook_url,
            "sms_webhook_token_set": bool(self.sms_webhook_token),
            "sms_serial_port": self.sms_serial_port,
            "sms_serial_baud": self.sms_serial_baud,
            "quick_phrases": list(self.quick_phrases),
        }

    def save_persisted(self) -> None:
        """Persist editable settings to data/settings.json with restricted permissions."""
        self.ensure_dirs()
        payload = {
            "room_name": self.room_name,
            "pin_code": self.pin_code,
            "save_live_clips": self.save_live_clips,
            "laptop_speaker": self.laptop_speaker,
            "laptop_notify": self.laptop_notify,
            "sms_provider": self.sms_provider,
            "auto_sms_fallback": self.auto_sms_fallback,
            "sms_default_to": self.sms_default_to,
            "twilio_account_sid": self.twilio_account_sid,
            "twilio_auth_token": self.twilio_auth_token,
            "twilio_from_number": self.twilio_from_number,
            "sms_webhook_url": self.sms_webhook_url,
            "sms_webhook_token": self.sms_webhook_token,
            "sms_serial_port": self.sms_serial_port,
            "sms_serial_baud": self.sms_serial_baud,
            "quick_phrases": list(self.quick_phrases),
        }
        self.settings_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        try:
            os.chmod(self.settings_file, 0o600)
        except OSError:
            pass

    def update_from_client(self, data: dict[str, Any]) -> None:
        """Update editable settings from a validated UI JSON payload."""
        bool_fields = ("save_live_clips", "laptop_speaker", "laptop_notify", "auto_sms_fallback")
        for key in bool_fields:
            if key in data:
                setattr(self, key, bool(data[key]))

        str_fields = (
            "room_name",
            "sms_default_to",
            "twilio_account_sid",
            "twilio_from_number",
            "sms_webhook_url",
            "sms_serial_port",
        )
        for key in str_fields:
            if key in data and isinstance(data[key], str):
                setattr(self, key, data[key].strip())

        if "sms_provider" in data and data["sms_provider"] in {
            "disabled",
            "twilio",
            "webhook",
            "gsm",
        }:
            self.sms_provider = data["sms_provider"]

        if "sms_serial_baud" in data:
            try:
                baud = int(data["sms_serial_baud"])
                if baud > 0:
                    self.sms_serial_baud = baud
            except (TypeError, ValueError):
                pass

        if "pin_code" in data and isinstance(data["pin_code"], str):
            # Only overwrite PIN when explicitly changed or cleared via clear_pin flag
            new_pin = data["pin_code"].strip()
            if new_pin or data.get("clear_pin"):
                self.pin_code = new_pin

        if "twilio_auth_token" in data and isinstance(data["twilio_auth_token"], str):
            token = data["twilio_auth_token"].strip()
            if token or data.get("clear_twilio_auth_token"):
                self.twilio_auth_token = token

        if "sms_webhook_token" in data and isinstance(data["sms_webhook_token"], str):
            token = data["sms_webhook_token"].strip()
            if token or data.get("clear_sms_webhook_token"):
                self.sms_webhook_token = token

        if "quick_phrases" in data and isinstance(data["quick_phrases"], list):
            cleaned = [str(p).strip() for p in data["quick_phrases"] if str(p).strip()]
            if cleaned:
                self.quick_phrases = cleaned[:8]

        self.save_persisted()


def load_config(data_dir: str | Path = "data") -> AppConfig:
    """Load configuration from defaults, persisted settings.json, and environment overrides."""
    cfg = AppConfig(data_dir=str(data_dir))
    cfg.ensure_dirs()

    if cfg.settings_file.exists():
        try:
            saved = json.loads(cfg.settings_file.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for key, value in saved.items():
                    if hasattr(cfg, key):
                        setattr(cfg, key, value)
        except (OSError, json.JSONDecodeError):
            pass

    env_str_map = {
        "WALKIE_HOST": "host",
        "WALKIE_ROOM_NAME": "room_name",
        "WALKIE_PIN": "pin_code",
        "WALKIE_SMS_PROVIDER": "sms_provider",
        "WALKIE_SMS_TO": "sms_default_to",
        "TWILIO_ACCOUNT_SID": "twilio_account_sid",
        "TWILIO_AUTH_TOKEN": "twilio_auth_token",
        "TWILIO_FROM_NUMBER": "twilio_from_number",
        "SMS_WEBHOOK_URL": "sms_webhook_url",
        "SMS_WEBHOOK_TOKEN": "sms_webhook_token",
        "SMS_SERIAL_PORT": "sms_serial_port",
    }
    for env_key, attr in env_str_map.items():
        val = os.environ.get(env_key)
        if val is not None and val != "":
            setattr(cfg, attr, val.strip())

    if os.environ.get("WALKIE_HTTPS_PORT"):
        cfg.https_port = int(os.environ["WALKIE_HTTPS_PORT"])
    if os.environ.get("WALKIE_HTTP_PORT"):
        cfg.http_port = int(os.environ["WALKIE_HTTP_PORT"])
    if os.environ.get("WALKIE_TAILSCALE_PORT"):
        cfg.tailscale_port = int(os.environ["WALKIE_TAILSCALE_PORT"])
    if os.environ.get("WALKIE_AUTO_SMS"):
        cfg.auto_sms_fallback = os.environ["WALKIE_AUTO_SMS"].lower() in {"1", "true", "yes"}
    if os.environ.get("WALKIE_LAPTOP_SPEAKER"):
        cfg.laptop_speaker = os.environ["WALKIE_LAPTOP_SPEAKER"].lower() in {"1", "true", "yes"}

    return cfg
