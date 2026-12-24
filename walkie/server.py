"""Tornado HTTP onboarding + HTTPS Multi-Room Walkie-Talkie & WebSocket server."""

from __future__ import annotations

import array
import asyncio
import base64
import hashlib
import hmac
import html
import io
import json
import math
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tornado.ioloop
import tornado.web
import tornado.websocket

from .certs import (
    build_apple_mobileconfig,
    detect_all_local_ips,
    detect_local_hostnames,
    detect_local_ips,
    detect_tailscale_dns,
    get_ca_der_bytes,
)
from .config import AppConfig
from .desktop import LaptopAudioBridge, send_desktop_notification
from .sms import SmsGateway
from .storage import (
    DEFAULT_ROOM_ID,
    MessageStore,
    RoomRecord,
    SAFE_FILENAME_RE,
    pcm16_to_wav_bytes,
)


MAX_LIVE_PCM_BYTES = 48000 * 2 * 90  # Up to 90s at up to 48 kHz mono 16-bit
LIVE_IDLE_TIMEOUT_SEC = 4.0
LIVE_MAX_DURATION_SEC = 90.0
AUTH_COOKIE_NAME = "walkie_rooms_auth"


@dataclass
class ClientSession:
    """Connected WebSocket client metadata."""

    client_id: str
    name: str
    device: str
    handler: tornado.websocket.WebSocketHandler
    room_id: str = DEFAULT_ROOM_ID
    remote_ip: str = ""
    is_local: bool = False
    audio_unlocked: bool = False
    connected_at: float = field(default_factory=time.time)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "name": self.name,
            "device": self.device,
            "room_id": self.room_id,
            "audio_unlocked": self.audio_unlocked,
            "connected_at": self.connected_at,
        }


@dataclass
class ActiveSpeaker:
    """Tracks the current half-duplex Live PTT speaker in a room."""

    room_id: str
    client_id: str
    sender_name: str
    sample_rate: int = 16000
    started_at: float = field(default_factory=time.time)
    last_chunk_at: float = field(default_factory=time.time)
    pcm_chunks: list[bytes] = field(default_factory=list)
    total_bytes: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "client_id": self.client_id,
            "sender_name": self.sender_name,
            "sample_rate": self.sample_rate,
            "started_at": self.started_at,
        }


class WalkieHub:
    """Shared multi-room state across HTTP onboarding and HTTPS WebSocket/API handlers."""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: MessageStore,
        sms_gateway: SmsGateway,
        audio_bridge: LaptopAudioBridge,
        ca_cert_path: Path,
        static_dir: Path,
        icons_dir: Path,
        force_default_pin: bool = False,
    ) -> None:
        self.config = config
        self.store = store
        self.sms_gateway = sms_gateway
        self.audio_bridge = audio_bridge
        self.ca_cert_path = ca_cert_path
        self.static_dir = static_dir
        self.icons_dir = icons_dir
        self.session_secret = self._load_or_create_session_secret()
        self.boot_token = uuid.uuid4().hex[:8]
        self.clients: dict[str, ClientSession] = {}
        self.active_speakers: dict[str, ActiveSpeaker] = {}
        self._laptop_stream_room_id: str | None = None

        self.store.ensure_default_room(
            name=config.room_name or "Home Walkie-Talkie",
            default_pin=config.pin_code,
            force_pin=force_default_pin,
        )

    # ------------------------------------------------------------------
    # Signed per-room auth cookie + token fallback helpers
    # ------------------------------------------------------------------

    def _load_or_create_session_secret(self) -> bytes:
        key_path = self.config.data_path / "session.key"
        try:
            if key_path.is_file():
                raw = bytes.fromhex(key_path.read_text(encoding="utf-8").strip())
                if len(raw) >= 16:
                    return raw
        except Exception:
            pass
        secret = os.urandom(32)
        try:
            key_path.parent.mkdir(parents=True, exist_ok=True)
            key_path.write_text(secret.hex(), encoding="utf-8")
            os.chmod(key_path, 0o600)
        except Exception:
            pass
        return secret

    def encode_auth_cookie(self, unlocked_map: dict[str, str]) -> str:
        raw = json.dumps(unlocked_map, separators=(",", ":"), sort_keys=True).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii")
        sig = hmac.new(self.session_secret, b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{b64}.{sig}"

    def decode_auth_cookie(self, cookie_val: str) -> dict[str, str]:
        if not cookie_val or "." not in cookie_val:
            return {}
        try:
            b64, sig = cookie_val.split(".", 1)
            expected = hmac.new(
                self.session_secret, b64.encode("ascii"), hashlib.sha256
            ).hexdigest()
            if not hmac.compare_digest(sig, expected):
                return {}
            data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:
            pass
        return {}

    def get_handler_auth_map(self, handler: tornado.web.RequestHandler) -> dict[str, str]:
        merged = self.decode_auth_cookie(handler.get_cookie(AUTH_COOKIE_NAME, ""))
        token = (
            handler.request.headers.get("X-Walkie-Auth", "")
            or handler.get_query_argument("token", "")
        )
        if token:
            merged.update(self.decode_auth_cookie(token))
        return merged

    def is_room_authorized(
        self,
        room: RoomRecord,
        *,
        auth_map: dict[str, str],
        header_pin: str = "",
        query_pin: str = "",
    ) -> bool:
        if not room.pin_required:
            return True
        if header_pin and room.verify_pin(header_pin):
            return True
        if query_pin and room.verify_pin(query_pin):
            return True
        return auth_map.get(room.id) == room.pin_tag

    def verify_request_auth(
        self, handler: tornado.web.RequestHandler, room: RoomRecord
    ) -> bool:
        return self.is_room_authorized(
            room,
            auth_map=self.get_handler_auth_map(handler),
            header_pin=handler.request.headers.get("X-Walkie-Pin", ""),
            query_pin=handler.get_query_argument("pin", ""),
        )

    def grant_room_cookie(
        self, handler: tornado.web.RequestHandler, room: RoomRecord
    ) -> str:
        auth_map = self.get_handler_auth_map(handler)
        if room.pin_required:
            auth_map[room.id] = room.pin_tag
        else:
            auth_map.pop(room.id, None)
        if auth_map:
            token = self.encode_auth_cookie(auth_map)
            is_https = (
                handler.request.protocol == "https"
                or handler.request.headers.get("X-Forwarded-Proto", "").lower() == "https"
            )
            handler.set_cookie(
                AUTH_COOKIE_NAME,
                token,
                httponly=True,
                samesite="Lax",
                secure=is_https,
            )
            return token
        handler.clear_cookie(AUTH_COOKIE_NAME)
        return ""

    # ------------------------------------------------------------------
    # URLs & room listing
    # ------------------------------------------------------------------

    def get_lan_urls(self) -> dict[str, list[str]]:
        ips = [ip for ip in detect_local_ips() if ip != "127.0.0.1"]
        hosts = [h for h in detect_local_hostnames() if h.endswith(".local")]
        ordered_hosts = ips + sorted(set(hosts))
        if not ordered_hosts:
            ordered_hosts = ["localhost"]
        ts_dns = detect_tailscale_dns()
        return {
            "https": [f"https://{h}:{self.config.https_port}" for h in ordered_hosts],
            "http_setup": [f"http://{h}:{self.config.http_port}" for h in ordered_hosts],
            "tailscale": [f"https://{ts_dns}"] if ts_dns else [],
        }

    def room_online_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for c in self.clients.values():
            counts[c.room_id] = counts.get(c.room_id, 0) + 1
        return counts

    def list_public_rooms(self, auth_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
        counts = self.room_online_counts()
        amap = auth_map or {}
        result: list[dict[str, Any]] = []
        for room in self.store.list_rooms():
            unlocked = (not room.pin_required) or (amap.get(room.id) == room.pin_tag)
            result.append(
                room.to_public_dict(
                    online_count=counts.get(room.id, 0),
                    unlocked=unlocked,
                )
            )
        return result

    def list_online_clients(self, room_id: str = DEFAULT_ROOM_ID) -> list[dict[str, Any]]:
        return [
            c.to_public_dict()
            for c in self.clients.values()
            if c.room_id == room_id
        ]

    def has_other_online_peers(self, sender_id: str, room_id: str = DEFAULT_ROOM_ID) -> bool:
        return any(
            c.room_id == room_id and c.client_id != sender_id
            for c in self.clients.values()
        )

    # ------------------------------------------------------------------
    # WebSocket room broadcasts
    # ------------------------------------------------------------------

    def broadcast_json(
        self,
        payload: dict[str, Any],
        *,
        room_id: str | None = None,
        exclude_id: str | None = None,
    ) -> None:
        raw = json.dumps(payload)
        dead: list[tuple[str, Any]] = []
        for cid, session in list(self.clients.items()):
            if room_id is not None and session.room_id != room_id:
                continue
            if exclude_id and cid == exclude_id:
                continue
            try:
                session.handler.write_message(raw)
            except Exception:
                dead.append((cid, session.handler))
        for cid, handler in dead:
            self.unregister_client(cid, expected_handler=handler)

    def broadcast_binary(
        self,
        data: bytes,
        *,
        room_id: str,
        exclude_id: str | None = None,
    ) -> None:
        dead: list[tuple[str, Any]] = []
        for cid, session in list(self.clients.items()):
            if session.room_id != room_id:
                continue
            if exclude_id and cid == exclude_id:
                continue
            try:
                session.handler.write_message(data, binary=True)
            except Exception:
                dead.append((cid, session.handler))
        for cid, handler in dead:
            self.unregister_client(cid, expected_handler=handler)

    def broadcast_rooms_updated(self) -> None:
        counts = self.room_online_counts()
        rooms_basic = [
            {
                "id": r.id,
                "name": r.name,
                "pin_required": r.pin_required,
                "online_count": counts.get(r.id, 0),
            }
            for r in self.store.list_rooms()
        ]
        self.broadcast_json({"type": "rooms_updated", "rooms": rooms_basic})

    def unregister_client(
        self, client_id: str, expected_handler: Any = None
    ) -> None:
        existing = self.clients.get(client_id)
        if not existing:
            return
        if expected_handler is not None and existing.handler is not expected_handler:
            return
        removed = self.clients.pop(client_id, None)
        if not removed:
            return
        room_id = removed.room_id
        speaker = self.active_speakers.get(room_id)
        if speaker and speaker.client_id == client_id:
            self.finish_live_speaker(room_id, reason="disconnect")
        self.broadcast_json(
            {"type": "presence", "online": self.list_online_clients(room_id)},
            room_id=room_id,
        )

    # ------------------------------------------------------------------
    # Live PTT per-room coordination
    # ------------------------------------------------------------------

    def should_use_laptop_speaker(self, sender_id: str, room_id: str = DEFAULT_ROOM_ID) -> bool:
        """Play on Ubuntu OS speakers unless sender is local or a local browser in room plays live."""
        if not self.config.laptop_speaker or not self.audio_bridge.available:
            return False
        sender_session = self.clients.get(sender_id)
        if sender_session and sender_session.is_local:
            return False
        for cid, session in self.clients.items():
            if (
                session.room_id == room_id
                and cid != sender_id
                and session.is_local
                and session.audio_unlocked
            ):
                return False
        return True

    def start_live_speaker(
        self,
        client_id: str,
        sender_name: str,
        *,
        room_id: str = DEFAULT_ROOM_ID,
        sample_rate: int = 16000,
    ) -> tuple[bool, str]:
        existing = self.active_speakers.get(room_id)
        if existing and existing.client_id != client_id:
            return False, f"Channel busy ({existing.sender_name} is speaking)"

        if existing and existing.client_id == client_id:
            return True, ""

        rate = sample_rate if 8000 <= sample_rate <= 48000 else 16000
        speaker = ActiveSpeaker(
            room_id=room_id,
            client_id=client_id,
            sender_name=sender_name,
            sample_rate=rate,
        )
        self.active_speakers[room_id] = speaker
        self.broadcast_json(
            {"type": "live_start", "speaker": speaker.to_public_dict()},
            room_id=room_id,
        )
        if self._laptop_stream_room_id is None and self.should_use_laptop_speaker(
            client_id, room_id
        ):
            self._laptop_stream_room_id = room_id
            self.audio_bridge.start_stream(sample_rate=rate)
        return True, ""

    def append_live_chunk(self, client_id: str, pcm_bytes: bytes) -> None:
        session = self.clients.get(client_id)
        if not session or not pcm_bytes:
            return
        room_id = session.room_id
        speaker = self.active_speakers.get(room_id)
        if not speaker or speaker.client_id != client_id:
            return
        speaker.last_chunk_at = time.time()
        if speaker.total_bytes + len(pcm_bytes) <= MAX_LIVE_PCM_BYTES:
            speaker.pcm_chunks.append(pcm_bytes)
            speaker.total_bytes += len(pcm_bytes)
        self.broadcast_binary(pcm_bytes, room_id=room_id, exclude_id=client_id)
        if self._laptop_stream_room_id == room_id:
            self.audio_bridge.write_stream_pcm(pcm_bytes)

    def finish_live_speaker(self, room_id: str, reason: str = "released") -> None:
        speaker = self.active_speakers.pop(room_id, None)
        if not speaker:
            return
        if self._laptop_stream_room_id == room_id:
            self._laptop_stream_room_id = None
            self.audio_bridge.end_stream()
        self.broadcast_json(
            {
                "type": "live_end",
                "room_id": room_id,
                "client_id": speaker.client_id,
                "sender_name": speaker.sender_name,
                "reason": reason,
            },
            room_id=room_id,
        )

        if self.config.save_live_clips and speaker.total_bytes >= 3200:
            pcm_all = b"".join(speaker.pcm_chunks)
            wav_bytes = pcm16_to_wav_bytes(pcm_all, sample_rate=speaker.sample_rate)
            try:
                fname, duration_ms = self.store.save_audio_wav(wav_bytes)
                msg = self.store.add_message(
                    room_id=room_id,
                    sender_id=speaker.client_id,
                    sender_name=speaker.sender_name,
                    kind="live_voice",
                    text="Live PTT transmission",
                    audio_filename=fname,
                    duration_ms=duration_ms,
                )
                self.broadcast_json(
                    {
                        "type": "chat_message",
                        "message": msg.to_dict(),
                        "auto_play": False,
                    },
                    room_id=room_id,
                )
                if self.config.laptop_notify:
                    room = self.store.get_room(room_id)
                    prefix = f"[{room.name}] " if room and room.id != DEFAULT_ROOM_ID else ""
                    send_desktop_notification(f"{prefix}{msg.sender_name}", "Live voice message")
            except ValueError:
                pass

    def check_live_timeout(self) -> None:
        now = time.time()
        for room_id, speaker in list(self.active_speakers.items()):
            if (now - speaker.last_chunk_at) > LIVE_IDLE_TIMEOUT_SEC:
                self.finish_live_speaker(room_id, reason="idle_timeout")
            elif (now - speaker.started_at) > LIVE_MAX_DURATION_SEC:
                self.finish_live_speaker(room_id, reason="max_duration")

    def _trigger_desktop_alerts(
        self,
        sender_name: str,
        preview_text: str,
        audio_filename: str = "",
        sender_id: str = "",
        room_id: str = DEFAULT_ROOM_ID,
    ) -> None:
        if self.config.laptop_notify:
            room = self.store.get_room(room_id)
            prefix = f"[{room.name}] " if room and room.id != DEFAULT_ROOM_ID else ""
            send_desktop_notification(f"{prefix}{sender_name}", preview_text)
        if audio_filename and self.should_use_laptop_speaker(sender_id, room_id):
            wav_path = self.store.get_audio_path(audio_filename)
            if wav_path:
                asyncio.create_task(self.audio_bridge.play_wav(wav_path))


# ---------------------------------------------------------------------------
# HTTP Onboarding Handlers (Port 8000 — plain HTTP so iPhone can install CA)
# ---------------------------------------------------------------------------


class OnboardingPageHandler(tornado.web.RequestHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub

    def get(self) -> None:
        urls = self.hub.get_lan_urls()
        https_primary = urls["https"][0]
        https_items = "".join(
            f'<li><a href="{html.escape(u)}">{html.escape(u)}</a></li>'
            for u in urls["https"]
        )
        default_room = self.hub.store.get_room(DEFAULT_ROOM_ID)
        room = html.escape(default_room.name if default_room else self.hub.config.room_name)
        body = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{room} — iPhone Setup</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: #0f172a; color: #f8fafc; margin: 0; padding: 20px; line-height: 1.5; }}
  .card {{ max-width: 560px; margin: 0 auto; background: #1e293b; border-radius: 16px;
           padding: 22px; border: 1px solid #334155; }}
  h1 {{ margin-top: 0; font-size: 1.4rem; color: #38bdf8; }}
  .step {{ background: #0f172a; border: 1px solid #334155; border-radius: 12px;
           padding: 14px 16px; margin: 14px 0; }}
  .btn {{ display: inline-block; padding: 12px 18px; border-radius: 10px; font-weight: 600;
          text-decoration: none; margin: 6px 8px 6px 0; }}
  .btn-primary {{ background: #0ea5e9; color: #082f49; }}
  .btn-green {{ background: #22c55e; color: #052e16; }}
  .btn-outline {{ border: 1px solid #64748b; color: #e2e8f0; }}
  a {{ color: #38bdf8; }}
  code {{ background: #334155; padding: 2px 6px; border-radius: 5px; font-size: 0.9em; }}
  .muted {{ color: #94a3b8; font-size: 0.9rem; }}
</style>
</head>
<body>
  <div class="card">
    <h1>{room} — iPhone Setup</h1>
    <p class="muted">
      iOS Safari requires a trusted HTTPS connection before enabling the microphone.
      Do this 60-second setup once on your iPhone:
    </p>

    <div class="step">
      <strong>1. Download Local HTTPS Profile</strong><br />
      Tap below in Safari, then tap <em>Allow</em>:<br />
      <a class="btn btn-primary" href="/ca.mobileconfig">Install iPhone Profile</a>
      <a class="btn btn-outline" href="/ca.cer">Download Raw .cer</a>
    </div>

    <div class="step">
      <strong>2. Install &amp; Trust on iPhone</strong>
      <ol>
        <li>Open <strong>Settings → General → VPN &amp; Device Management</strong> and install <code>Home Walkie-Talkie CA</code>.</li>
        <li>Open <strong>Settings → General → About → Certificate Trust Settings</strong> and switch <strong>ON</strong> full trust for <code>Home Walkie-Talkie CA</code>.</li>
      </ol>
    </div>

    <div class="step">
      <strong>3. Open the Walkie-Talkie App</strong><br />
      <a class="btn btn-green" href="{html.escape(https_primary)}">Open Walkie-Talkie (HTTPS)</a>
      <p class="muted">Available HTTPS addresses on your Wi-Fi:</p>
      <ul>{https_items}</ul>
      <p class="muted">Tip: In Safari, tap <strong>Share → Add to Home Screen</strong> to use it full-screen like a native app.</p>
    </div>
  </div>
</body>
</html>"""
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.write(body)


class CaCerHandler(tornado.web.RequestHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub

    def get(self) -> None:
        der = get_ca_der_bytes(self.hub.ca_cert_path)
        self.set_header("Content-Type", "application/x-x509-ca-cert")
        self.set_header("Content-Disposition", 'attachment; filename="home-walkie-ca.cer"')
        self.write(der)


class CaMobileConfigHandler(tornado.web.RequestHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub

    def get(self) -> None:
        data = build_apple_mobileconfig(
            self.hub.ca_cert_path, display_name="Home Walkie-Talkie CA"
        )
        self.set_header("Content-Type", "application/x-apple-aspen-config")
        self.set_header(
            "Content-Disposition", 'attachment; filename="HomeWalkieTalkieCA.mobileconfig"'
        )
        self.write(data)


class HealthHandler(tornado.web.RequestHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub

    def get(self) -> None:
        self.write({"ok": True, "https_port": self.hub.config.https_port})


# ---------------------------------------------------------------------------
# HTTPS App, REST API & WebSocket Handlers (Port 8443 + Loopback 8989)
# ---------------------------------------------------------------------------


class BaseApiHandler(tornado.web.RequestHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub

    def resolve_room(self, room_id: str | None = None) -> RoomRecord | None:
        rid = (room_id if room_id is not None else self.get_query_argument("room", DEFAULT_ROOM_ID)).strip()
        if not rid:
            rid = DEFAULT_ROOM_ID
        room = self.hub.store.get_room(rid)
        if not room:
            self.set_status(404)
            self.write({"error": f"Room '{rid}' not found", "room_not_found": True})
            return None
        return room

    def require_room_auth(self, room: RoomRecord) -> bool:
        if self.hub.verify_request_auth(self, room):
            return True
        self.set_status(401)
        self.write(
            {
                "error": "PIN required",
                "pin_required": True,
                "room_id": room.id,
                "room_name": room.name,
            }
        )
        return False

    def read_json_body(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.request.body.decode("utf-8") or "{}")
            if isinstance(data, dict):
                return data
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        self.set_status(400)
        self.write({"error": "Invalid JSON body"})
        return None


class IndexHandler(tornado.web.RequestHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub

    def get(self) -> None:
        index_path = self.hub.static_dir / "index.html"
        html_text = index_path.read_text(encoding="utf-8")
        tok = self.hub.boot_token
        html_text = html_text.replace(
            '/static/styles.css"', f'/static/styles.css?v={tok}"'
        ).replace(
            '<script src="/static/app.js"></script>',
            f'<script>window.__ASSET_V="{tok}";</script>\n  <script src="/static/app.js?v={tok}"></script>',
        )
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.set_header("Cache-Control", "no-store, max-age=0")
        self.write(html_text.encode("utf-8"))


class ServiceWorkerHandler(tornado.web.RequestHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub

    def get(self) -> None:
        sw_path = self.hub.static_dir / "sw.js"
        self.set_header("Content-Type", "application/javascript; charset=utf-8")
        self.set_header("Cache-Control", "no-store, max-age=0")
        self.write(sw_path.read_bytes())


class NoCacheStaticFileHandler(tornado.web.StaticFileHandler):
    def set_extra_headers(self, path: str) -> None:
        self.set_header("Cache-Control", "no-store, max-age=0")


class ManifestHandler(tornado.web.RequestHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub

    def get(self) -> None:
        default_room = self.hub.store.get_room(DEFAULT_ROOM_ID)
        app_name = default_room.name if default_room else self.hub.config.room_name
        manifest = {
            "name": app_name,
            "short_name": "Walkie",
            "description": "Personal Home Wi-Fi Walkie-Talkie",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#050811",
            "theme_color": "#0ea5e9",
            "icons": [
                {"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
            ],
        }
        self.set_header("Content-Type", "application/manifest+json; charset=utf-8")
        self.write(json.dumps(manifest))


class StatusHandler(BaseApiHandler):
    def get(self) -> None:
        req_room = self.get_query_argument("room", DEFAULT_ROOM_ID).strip() or DEFAULT_ROOM_ID
        room = self.hub.store.get_room(req_room)
        room_not_found = False
        if not room:
            room_not_found = True
            room = self.hub.store.ensure_default_room(name=self.hub.config.room_name)

        auth_map = self.hub.get_handler_auth_map(self)
        urls = self.hub.get_lan_urls()
        self.write(
            {
                "room_id": room.id,
                "room_name": room.name,
                "room_not_found": room_not_found,
                "pin_required": room.pin_required,
                "authenticated": self.hub.verify_request_auth(self, room),
                "online_count": len(self.hub.list_online_clients(room.id)),
                "rooms": self.hub.list_public_rooms(auth_map),
                "urls": urls,
                "laptop_speaker_available": self.hub.audio_bridge.available,
                "hostname": socket.gethostname(),
            }
        )


class AuthHandler(BaseApiHandler):
    def post(self) -> None:
        data = self.read_json_body()
        if data is None:
            return
        room_id = str(data.get("room_id") or self.get_query_argument("room", DEFAULT_ROOM_ID))
        room = self.resolve_room(room_id)
        if not room:
            return

        pin = str(data.get("pin", ""))
        if not room.verify_pin(pin):
            self.set_status(403)
            self.write({"ok": False, "error": "Incorrect PIN"})
            return

        token = self.hub.grant_room_cookie(self, room)
        self.write({"ok": True, "room_id": room.id, "room_name": room.name, "auth_token": token})


class RoomsHandler(BaseApiHandler):
    def get(self) -> None:
        auth_map = self.hub.get_handler_auth_map(self)
        self.write({"rooms": self.hub.list_public_rooms(auth_map)})

    def post(self) -> None:
        data = self.read_json_body()
        if data is None:
            return
        name = str(data.get("name", "")).strip()
        pin = str(data.get("pin", "")).strip()
        custom_id = str(data.get("room_id", "")).strip()
        try:
            room = self.hub.store.create_room(name=name, pin=pin, room_id=custom_id)
        except ValueError as exc:
            self.set_status(409 if "exists" in str(exc).lower() else 400)
            self.write({"error": str(exc)})
            return

        # Auto-unlock newly created room in creator's session cookie & fallback token
        token = self.hub.grant_room_cookie(self, room)
        self.hub.broadcast_rooms_updated()
        auth_map = self.hub.get_handler_auth_map(self)
        auth_map.update(self.hub.decode_auth_cookie(token))
        self.write(
            {
                "ok": True,
                "room": room.to_public_dict(online_count=0, unlocked=True),
                "rooms": self.hub.list_public_rooms(auth_map),
                "auth_token": token,
            }
        )


class RoomDetailHandler(BaseApiHandler):
    def delete(self, room_id: str) -> None:
        room = self.resolve_room(room_id)
        if not room:
            return
        if not self.require_room_auth(room):
            return
        if room.id == DEFAULT_ROOM_ID:
            self.set_status(400)
            self.write({"error": "Cannot delete the default home room"})
            return

        # Notify and close active WS clients in deleted room
        self.hub.finish_live_speaker(room.id, reason="room_deleted")
        for cid, session in list(self.hub.clients.items()):
            if session.room_id == room.id:
                try:
                    session.handler.write_message(
                        json.dumps({"type": "room_deleted", "room_id": room.id})
                    )
                    session.handler.close(code=4404, reason="Room deleted")
                except Exception:
                    pass
                self.hub.clients.pop(cid, None)

        self.hub.store.delete_room(room.id)
        self.hub.broadcast_rooms_updated()
        self.write({"ok": True, "deleted": room.id})


class MessagesHandler(BaseApiHandler):
    def get(self) -> None:
        room = self.resolve_room()
        if not room or not self.require_room_auth(room):
            return
        limit_str = self.get_query_argument("limit", "80")
        try:
            limit = int(limit_str)
        except ValueError:
            limit = 80
        msgs = [
            m.to_dict()
            for m in self.hub.store.list_messages(limit=limit, room_id=room.id)
        ]
        speaker = self.hub.active_speakers.get(room.id)
        self.write(
            {
                "room_id": room.id,
                "room_name": room.name,
                "messages": msgs,
                "online": self.hub.list_online_clients(room.id),
                "active_speaker": speaker.to_public_dict() if speaker else None,
            }
        )

    def delete(self) -> None:
        room = self.resolve_room()
        if not room or not self.require_room_auth(room):
            return
        self.hub.store.clear_room(room.id)
        self.hub.broadcast_json(
            {"type": "history_cleared", "room_id": room.id},
            room_id=room.id,
        )
        self.write({"ok": True, "room_id": room.id})


class AudioFileHandler(tornado.web.StaticFileHandler):
    def initialize(self, path: str, hub: WalkieHub) -> None:  # type: ignore[override]
        super().initialize(path=path)
        self.hub = hub

    def prepare(self) -> None:
        filename = Path(self.request.path).name
        owner_room_id = self.hub.store.get_audio_room(filename)
        if not owner_room_id:
            return
        room = self.hub.store.get_room(owner_room_id)
        if room and not self.hub.verify_request_auth(self, room):
            self.set_status(401)
            self.finish({"error": "PIN required", "room_id": room.id})

    def validate_absolute_path(self, root: str, absolute_path: str) -> str | None:
        name = Path(absolute_path).name
        if not SAFE_FILENAME_RE.match(name):
            raise tornado.web.HTTPError(404)
        return super().validate_absolute_path(root, absolute_path)

    def get_content_type(self) -> str:
        return "audio/wav"


class SendTextHandler(BaseApiHandler):
    async def post(self) -> None:
        data = self.read_json_body()
        if data is None:
            return
        room_id = str(data.get("room_id") or self.get_query_argument("room", DEFAULT_ROOM_ID))
        room = self.resolve_room(room_id)
        if not room or not self.require_room_auth(room):
            return

        text = str(data.get("text", "")).strip()
        if not text:
            self.set_status(400)
            self.write({"error": "Message text cannot be empty"})
            return

        sender_id = str(data.get("sender_id") or uuid.uuid4().hex)[:64]
        sender_name = str(data.get("sender_name") or "Device")[:40]
        send_sms_mode = data.get("send_sms", "auto")
        to_number = str(data.get("to_number") or "").strip()

        other_online = self.hub.has_other_online_peers(sender_id, room_id=room.id)
        should_sms = False
        if send_sms_mode is True:
            should_sms = True
        elif send_sms_mode == "auto" and self.hub.config.auto_sms_fallback and not other_online:
            should_sms = True

        sms_status = "none"
        sms_detail = ""
        if should_sms:
            res = await self.hub.sms_gateway.send_sms(
                body=text,
                sender_name=sender_name,
                to_number=to_number,
            )
            sms_status = res.status
            sms_detail = res.detail

        msg = self.hub.store.add_message(
            room_id=room.id,
            sender_id=sender_id,
            sender_name=sender_name,
            kind="text",
            text=text,
            sms_status=sms_status,
            sms_detail=sms_detail,
        )
        self.hub.broadcast_json(
            {
                "type": "chat_message",
                "message": msg.to_dict(),
                "auto_play": True,
            },
            room_id=room.id,
        )
        self.hub._trigger_desktop_alerts(sender_name, text, room_id=room.id)
        self.write({"ok": True, "message": msg.to_dict()})


class SendClipHandler(BaseApiHandler):
    @staticmethod
    def _normalize_wav_speech_sync(wav_bytes: bytes) -> bytes:
        """Boost quiet voice clips cleanly toward live PTT loudness without clipping peaks."""
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                ch = wf.getnchannels()
                sw = wf.getsampwidth()
                sr = wf.getframerate()
                nframes = wf.getnframes()
                pcm_raw = wf.readframes(nframes)
        except (wave.Error, EOFError):
            return wav_bytes

        if ch != 1 or sw != 2 or nframes == 0 or sr < 8000:
            return wav_bytes

        samples = array.array("h")
        samples.frombytes(pcm_raw)
        if sys.byteorder != "little":
            samples.byteswap()

        chunk_len = max(1, sr // 20)  # 50 ms windows
        chunk_rmss: list[float] = []
        peak = 0
        for start in range(0, len(samples), chunk_len):
            chunk = samples[start : start + chunk_len]
            if not chunk:
                continue
            sq_sum = 0.0
            for v in chunk:
                av = abs(v)
                if av > peak:
                    peak = av
                sq_sum += v * v
            if len(chunk) >= max(8, chunk_len // 4):
                chunk_rmss.append(math.sqrt(sq_sum / len(chunk)))

        if not chunk_rmss or peak < 200:
            return wav_bytes

        chunk_rmss.sort()
        speech_rms = chunk_rmss[int((len(chunk_rmss) - 1) * 0.9)]
        if speech_rms < 50.0:
            return wav_bytes

        gain = min(14.0, max(1.0, 4200.0 / speech_rms))
        if gain <= 1.05 and peak <= 28000:
            return wav_bytes

        thresh = 0.82 * 32767.0
        head = 0.18 * 32767.0
        out = array.array("h", [0] * len(samples))
        for i, v in enumerate(samples):
            val = v * gain
            if val > thresh:
                val = thresh + head * math.tanh((val - thresh) / head)
            elif val < -thresh:
                val = -thresh - head * math.tanh((-val - thresh) / head)
            if val > 32767.0:
                val = 32767.0
            elif val < -32767.0:
                val = -32767.0
            out[i] = int(round(val))

        if sys.byteorder != "little":
            out.byteswap()
        return pcm16_to_wav_bytes(out.tobytes(), sample_rate=sr)

    @classmethod
    def _transcode_to_wav_sync(cls, raw_bytes: bytes, ext: str = ".webm") -> bytes:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise ValueError("Server ffmpeg is missing; please upload WAV audio")
        with tempfile.TemporaryDirectory() as td:
            in_path = Path(td) / f"upload{ext}"
            out_path = Path(td) / "clip.wav"
            in_path.write_bytes(raw_bytes)
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(in_path),
                    "-af",
                    "highpass=f=130,lowpass=f=7000",
                    "-ac",
                    "1",
                    "-ar",
                    "24000",
                    "-f",
                    "wav",
                    str(out_path),
                ],
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode != 0 or not out_path.is_file():
                err = proc.stderr.decode(errors="ignore").strip()[:120]
                raise ValueError(f"Could not decode audio upload: {err or 'ffmpeg failed'}")
            return cls._normalize_wav_speech_sync(out_path.read_bytes())

    async def post(self) -> None:
        files = self.request.files.get("audio")
        upload_name = "clip.wav"
        content_type = self.request.headers.get("Content-Type", "").lower()
        if files:
            raw_bytes = files[0]["body"]
            upload_name = files[0].get("filename") or "clip.wav"
            content_type = str(files[0].get("content_type") or "").lower()
            room_id = self.get_body_argument("room_id", DEFAULT_ROOM_ID)
            sender_id = self.get_body_argument("sender_id", "")[:64] or uuid.uuid4().hex
            sender_name = self.get_body_argument("sender_name", "Device")[:40]
            caption = self.get_body_argument("text", "").strip()[:200]
        else:
            raw_bytes = self.request.body
            room_id = self.request.headers.get(
                "X-Room-Id", self.get_query_argument("room", DEFAULT_ROOM_ID)
            )
            sender_id = (
                self.request.headers.get("X-Sender-Id", "")[:64] or uuid.uuid4().hex
            )
            sender_name = self.request.headers.get("X-Sender-Name", "Device")[:40]
            caption = self.request.headers.get("X-Caption", "").strip()[:200]

        room = self.resolve_room(room_id)
        if not room or not self.require_room_auth(room):
            return

        if not raw_bytes or len(raw_bytes) < 44:
            self.set_status(400)
            self.write({"error": "Empty or invalid audio upload"})
            return

        if len(raw_bytes) > 10 * 1024 * 1024:
            self.set_status(413)
            self.write({"error": "Voice clip too large (max 10 MB)"})
            return

        is_riff_wav = raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE"
        if is_riff_wav:
            wav_bytes = await asyncio.to_thread(self._normalize_wav_speech_sync, raw_bytes)
        else:
            ext = Path(upload_name).suffix.lower()
            if not ext or ext == ".wav":
                if "mp4" in content_type or "m4a" in content_type:
                    ext = ".mp4"
                elif "ogg" in content_type:
                    ext = ".ogg"
                else:
                    ext = ".webm"
            try:
                wav_bytes = await asyncio.to_thread(
                    self._transcode_to_wav_sync, raw_bytes, ext
                )
            except ValueError as exc:
                self.set_status(400)
                self.write({"error": str(exc)})
                return

        msg_id = uuid.uuid4().hex
        try:
            filename, duration_ms = self.hub.store.save_audio_wav(wav_bytes, msg_id=msg_id)
        except ValueError as exc:
            self.set_status(400)
            self.write({"error": str(exc)})
            return

        msg = self.hub.store.add_message(
            msg_id=msg_id,
            room_id=room.id,
            sender_id=sender_id,
            sender_name=sender_name,
            kind="voice_clip",
            text=caption or f"Voice clip ({max(1, round(duration_ms / 1000))}s)",
            audio_filename=filename,
            duration_ms=duration_ms,
        )
        self.hub.broadcast_json(
            {
                "type": "chat_message",
                "message": msg.to_dict(),
                "auto_play": True,
            },
            room_id=room.id,
        )
        self.hub._trigger_desktop_alerts(
            sender_name, msg.text, filename, sender_id=sender_id, room_id=room.id
        )
        self.write({"ok": True, "message": msg.to_dict()})


class SettingsHandler(BaseApiHandler):
    def _build_public_settings(self, room: RoomRecord) -> dict[str, Any]:
        public = self.hub.config.to_public_dict()
        public["room_id"] = room.id
        public["room_name"] = room.name
        public["pin_enabled"] = room.pin_required
        return public

    def get(self) -> None:
        room = self.resolve_room()
        if not room or not self.require_room_auth(room):
            return
        self.write({"settings": self._build_public_settings(room)})

    def post(self) -> None:
        data = self.read_json_body()
        if data is None:
            return
        room_id = str(data.get("room_id") or self.get_query_argument("room", DEFAULT_ROOM_ID))
        room = self.resolve_room(room_id)
        if not room or not self.require_room_auth(room):
            return

        # Update per-room name & PIN in SQLite
        new_name = data.get("room_name") if isinstance(data.get("room_name"), str) else None
        new_pin = data.get("pin_code") if isinstance(data.get("pin_code"), str) else None
        clear_pin = bool(data.get("clear_pin", False))
        updated_room = self.hub.store.update_room(
            room.id, name=new_name, pin=new_pin, clear_pin=clear_pin
        )
        assert updated_room is not None

        # Keep legacy AppConfig fields clean (avoid overwriting room_id != 'home' into default config)
        global_payload = dict(data)
        global_payload.pop("pin_code", None)
        global_payload.pop("clear_pin", None)
        if updated_room.id != DEFAULT_ROOM_ID:
            global_payload.pop("room_name", None)
        self.hub.config.update_from_client(global_payload)

        # Refresh requester's cookie/token for this room's updated pin_tag
        token = self.hub.grant_room_cookie(self, updated_room)

        public = self._build_public_settings(updated_room)
        self.hub.broadcast_json(
            {"type": "settings_updated", "settings": public},
            room_id=updated_room.id,
        )
        self.hub.broadcast_rooms_updated()
        self.write({"ok": True, "settings": public, "auth_token": token})


class SmsTestHandler(BaseApiHandler):
    async def post(self) -> None:
        room = self.resolve_room()
        if not room or not self.require_room_auth(room):
            return
        data = self.read_json_body()
        if data is None:
            return
        to_number = str(data.get("to_number") or "").strip()
        res = await self.hub.sms_gateway.send_sms(
            body="Test alert from Home Walkie-Talkie",
            sender_name="System Test",
            to_number=to_number,
        )
        self.write({"status": res.status, "detail": res.detail})


class WalkieWebSocketHandler(tornado.websocket.WebSocketHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub
        self.client_id: str = ""
        self.sender_name: str = "Device"
        self.device: str = "browser"
        self.room_id: str = DEFAULT_ROOM_ID

    def check_origin(self, origin: str) -> bool:
        return True

    def open(self) -> None:
        req_room = self.get_query_argument("room", DEFAULT_ROOM_ID).strip() or DEFAULT_ROOM_ID
        room = self.hub.store.get_room(req_room)
        if not room:
            self.write_message(json.dumps({"type": "error", "error": f"Room '{req_room}' not found"}))
            self.close(code=4404, reason="Room not found")
            return

        pin = self.get_query_argument("pin", "")
        auth_map = self.hub.get_handler_auth_map(self)
        if not self.hub.is_room_authorized(room, auth_map=auth_map, query_pin=pin):
            self.write_message(
                json.dumps(
                    {
                        "type": "error",
                        "error": "PIN required",
                        "room_id": room.id,
                    }
                )
            )
            self.close(code=4401, reason="Unauthorized")
            return

        self.room_id = room.id
        self.client_id = (
            self.get_query_argument("client_id", "")[:64] or uuid.uuid4().hex
        )
        self.sender_name = self.get_query_argument("name", "Device")[:40] or "Device"
        self.device = self.get_query_argument("device", "browser")[:32] or "browser"

        xff = self.request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        raw_remote = (self.request.remote_ip or "").split("%")[0]
        local_ips = detect_all_local_ips()
        effective_ip = (xff if raw_remote in {"127.0.0.1", "::1"} and xff else raw_remote).split("%")[0]
        is_local = effective_ip in local_ips

        prev = self.hub.clients.get(self.client_id)
        session = ClientSession(
            client_id=self.client_id,
            name=self.sender_name,
            device=self.device,
            handler=self,
            room_id=self.room_id,
            remote_ip=effective_ip,
            is_local=is_local,
        )
        self.hub.clients[self.client_id] = session
        if prev and prev.handler is not self:
            try:
                prev.handler.close(code=4409, reason="Replaced by newer connection")
            except Exception:
                pass

        speaker = self.hub.active_speakers.get(self.room_id)
        self.write_message(
            json.dumps(
                {
                    "type": "welcome",
                    "client_id": self.client_id,
                    "room_id": self.room_id,
                    "room_name": room.name,
                    "online": self.hub.list_online_clients(self.room_id),
                    "active_speaker": speaker.to_public_dict() if speaker else None,
                }
            )
        )
        self.hub.broadcast_json(
            {"type": "presence", "online": self.hub.list_online_clients(self.room_id)},
            room_id=self.room_id,
            exclude_id=self.client_id,
        )

    def on_message(self, message: str | bytes) -> None:
        if isinstance(message, bytes):
            self.hub.append_live_chunk(self.client_id, message)
            return

        try:
            payload = json.loads(message)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return

        msg_type = payload.get("type")
        if msg_type == "rename":
            new_name = str(payload.get("name", "")).strip()[:40]
            if new_name and self.client_id in self.hub.clients:
                self.sender_name = new_name
                self.hub.clients[self.client_id].name = new_name
                self.hub.broadcast_json(
                    {"type": "presence", "online": self.hub.list_online_clients(self.room_id)},
                    room_id=self.room_id,
                )
        elif msg_type == "live_start":
            sample_rate = int(payload.get("sample_rate", 16000) or 16000)
            granted, err = self.hub.start_live_speaker(
                self.client_id,
                self.sender_name,
                room_id=self.room_id,
                sample_rate=sample_rate,
            )
            if not granted:
                self.write_message(
                    json.dumps({"type": "live_denied", "reason": err})
                )
        elif msg_type == "live_end":
            speaker = self.hub.active_speakers.get(self.room_id)
            if speaker and speaker.client_id == self.client_id:
                self.hub.finish_live_speaker(self.room_id, reason="released")
        elif msg_type == "audio_state":
            if self.client_id in self.hub.clients:
                self.hub.clients[self.client_id].audio_unlocked = bool(
                    payload.get("unlocked", False)
                )
        elif msg_type == "ping":
            self.write_message(json.dumps({"type": "pong", "ts": time.time()}))

    def on_close(self) -> None:
        if self.client_id:
            self.hub.unregister_client(self.client_id, expected_handler=self)


def create_applications(hub: WalkieHub) -> tuple[tornado.web.Application, tornado.web.Application]:
    """Create (http_onboarding_app, https_main_app)."""
    http_app = tornado.web.Application(
        [
            (r"/", OnboardingPageHandler, {"hub": hub}),
            (r"/setup", OnboardingPageHandler, {"hub": hub}),
            (r"/ca\.cer", CaCerHandler, {"hub": hub}),
            (r"/ca\.mobileconfig", CaMobileConfigHandler, {"hub": hub}),
            (r"/health", HealthHandler, {"hub": hub}),
        ]
    )

    https_app = tornado.web.Application(
        [
            (r"/", IndexHandler, {"hub": hub}),
            (r"/sw\.js", ServiceWorkerHandler, {"hub": hub}),
            (r"/manifest\.webmanifest", ManifestHandler, {"hub": hub}),
            (r"/icons/(.*)", tornado.web.StaticFileHandler, {"path": str(hub.icons_dir)}),
            (r"/static/(.*)", NoCacheStaticFileHandler, {"path": str(hub.static_dir)}),
            (r"/api/status", StatusHandler, {"hub": hub}),
            (r"/api/auth", AuthHandler, {"hub": hub}),
            (r"/api/rooms", RoomsHandler, {"hub": hub}),
            (r"/api/rooms/([^/]+)", RoomDetailHandler, {"hub": hub}),
            (r"/api/messages", MessagesHandler, {"hub": hub}),
            (
                r"/api/audio/(.*)",
                AudioFileHandler,
                {"path": str(hub.store.audio_dir), "hub": hub},
            ),
            (r"/api/send-text", SendTextHandler, {"hub": hub}),
            (r"/api/send-clip", SendClipHandler, {"hub": hub}),
            (r"/api/settings", SettingsHandler, {"hub": hub}),
            (r"/api/sms/test", SmsTestHandler, {"hub": hub}),
            (r"/ws", WalkieWebSocketHandler, {"hub": hub}),
        ],
        websocket_ping_interval=25,
        websocket_ping_timeout=25,
    )
    return http_app, https_app


def build_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx
