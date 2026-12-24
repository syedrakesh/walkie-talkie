"""Tornado HTTP onboarding + HTTPS Walkie-Talkie & WebSocket server."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import os
import socket
import ssl
import time
import uuid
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
from .storage import MessageStore, SAFE_FILENAME_RE, pcm16_to_wav_bytes


MAX_LIVE_PCM_BYTES = 16000 * 2 * 90  # 90 seconds at 16 kHz mono 16-bit
LIVE_IDLE_TIMEOUT_SEC = 4.0
LIVE_MAX_DURATION_SEC = 90.0


@dataclass
class ClientSession:
    """Connected WebSocket client metadata."""

    client_id: str
    name: str
    device: str
    handler: tornado.websocket.WebSocketHandler
    remote_ip: str = ""
    is_local: bool = False
    audio_unlocked: bool = False
    connected_at: float = field(default_factory=time.time)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "name": self.name,
            "device": self.device,
            "audio_unlocked": self.audio_unlocked,
            "connected_at": self.connected_at,
        }


@dataclass
class ActiveSpeaker:
    """Tracks the current half-duplex Live PTT speaker."""

    client_id: str
    sender_name: str
    sample_rate: int = 16000
    started_at: float = field(default_factory=time.time)
    last_chunk_at: float = field(default_factory=time.time)
    pcm_chunks: list[bytes] = field(default_factory=list)
    total_bytes: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "sender_name": self.sender_name,
            "sample_rate": self.sample_rate,
            "started_at": self.started_at,
        }


class WalkieHub:
    """Shared state across HTTP onboarding and HTTPS WebSocket/API handlers."""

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
    ) -> None:
        self.config = config
        self.store = store
        self.sms_gateway = sms_gateway
        self.audio_bridge = audio_bridge
        self.ca_cert_path = ca_cert_path
        self.static_dir = static_dir
        self.icons_dir = icons_dir
        self.session_secret = os.urandom(32)
        self.clients: dict[str, ClientSession] = {}
        self.active_speaker: ActiveSpeaker | None = None

    def make_auth_cookie(self, pin_code: str) -> str:
        return hmac.new(
            self.session_secret, pin_code.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def verify_pin_value(self, candidate: str) -> bool:
        if not self.config.pin_code:
            return True
        return hmac.compare_digest(candidate, self.config.pin_code)

    def verify_request_auth(self, handler: tornado.web.RequestHandler) -> bool:
        if not self.config.pin_code:
            return True
        header_pin = handler.request.headers.get("X-Walkie-Pin", "")
        if header_pin and self.verify_pin_value(header_pin):
            return True
        query_pin = handler.get_query_argument("pin", "")
        if query_pin and self.verify_pin_value(query_pin):
            return True
        cookie_val = handler.get_cookie("walkie_session", "")
        expected_cookie = self.make_auth_cookie(self.config.pin_code)
        return bool(cookie_val and hmac.compare_digest(cookie_val, expected_cookie))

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

    def list_online_clients(self) -> list[dict[str, Any]]:
        return [c.to_public_dict() for c in self.clients.values()]

    def has_other_online_peers(self, sender_id: str) -> bool:
        return any(cid != sender_id for cid in self.clients)

    def broadcast_json(self, payload: dict[str, Any], exclude_id: str | None = None) -> None:
        raw = json.dumps(payload)
        dead: list[str] = []
        for cid, session in list(self.clients.items()):
            if exclude_id and cid == exclude_id:
                continue
            try:
                session.handler.write_message(raw)
            except Exception:
                dead.append(cid)
        for cid in dead:
            self.unregister_client(cid)

    def broadcast_binary(self, data: bytes, exclude_id: str | None = None) -> None:
        dead: list[str] = []
        for cid, session in list(self.clients.items()):
            if exclude_id and cid == exclude_id:
                continue
            try:
                session.handler.write_message(data, binary=True)
            except Exception:
                dead.append(cid)
        for cid in dead:
            self.unregister_client(cid)

    def register_client(self, session: ClientSession) -> None:
        self.clients[session.client_id] = session
        self.broadcast_json(
            {"type": "presence", "online": self.list_online_clients()},
            exclude_id=session.client_id,
        )

    def unregister_client(self, client_id: str) -> None:
        removed = self.clients.pop(client_id, None)
        if self.active_speaker and self.active_speaker.client_id == client_id:
            self.finish_live_speaker(reason="disconnect")
        if removed:
            self.broadcast_json(
                {"type": "presence", "online": self.list_online_clients()}
            )

    def should_use_laptop_speaker(self, sender_id: str) -> bool:
        """Play on Ubuntu OS speakers unless the sender is local or a local browser already plays live."""
        if not self.config.laptop_speaker or not self.audio_bridge.available:
            return False
        sender_session = self.clients.get(sender_id)
        if sender_session and sender_session.is_local:
            return False
        for cid, session in self.clients.items():
            if cid != sender_id and session.is_local and session.audio_unlocked:
                return False
        return True

    def start_live_speaker(
        self, client_id: str, sender_name: str, sample_rate: int = 16000
    ) -> tuple[bool, str]:
        if self.active_speaker and self.active_speaker.client_id != client_id:
            return False, f"Channel busy ({self.active_speaker.sender_name} is speaking)"

        if self.active_speaker and self.active_speaker.client_id == client_id:
            return True, ""

        rate = sample_rate if 8000 <= sample_rate <= 48000 else 16000
        self.active_speaker = ActiveSpeaker(
            client_id=client_id,
            sender_name=sender_name,
            sample_rate=rate,
        )
        self.broadcast_json(
            {
                "type": "live_start",
                "speaker": self.active_speaker.to_public_dict(),
            }
        )
        if self.should_use_laptop_speaker(client_id):
            self.audio_bridge.start_stream(sample_rate=rate)
        return True, ""

    def append_live_chunk(self, client_id: str, pcm_bytes: bytes) -> None:
        speaker = self.active_speaker
        if not speaker or speaker.client_id != client_id or not pcm_bytes:
            return
        speaker.last_chunk_at = time.time()
        if speaker.total_bytes + len(pcm_bytes) <= MAX_LIVE_PCM_BYTES:
            speaker.pcm_chunks.append(pcm_bytes)
            speaker.total_bytes += len(pcm_bytes)
        self.broadcast_binary(pcm_bytes, exclude_id=client_id)
        if self.should_use_laptop_speaker(client_id):
            self.audio_bridge.write_stream_pcm(pcm_bytes)

    def finish_live_speaker(self, reason: str = "released") -> None:
        speaker = self.active_speaker
        if not speaker:
            return
        self.active_speaker = None
        self.audio_bridge.end_stream()
        self.broadcast_json(
            {
                "type": "live_end",
                "client_id": speaker.client_id,
                "sender_name": speaker.sender_name,
                "reason": reason,
            }
        )

        # Optionally persist live PTT transmission as a replayable clip in history
        if self.config.save_live_clips and speaker.total_bytes >= 3200:
            pcm_all = b"".join(speaker.pcm_chunks)
            wav_bytes = pcm16_to_wav_bytes(pcm_all, sample_rate=speaker.sample_rate)
            try:
                fname, duration_ms = self.store.save_audio_wav(wav_bytes)
                msg = self.store.add_message(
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
                    }
                )
                if self.config.laptop_notify:
                    send_desktop_notification(msg.sender_name, "Live voice message")
            except ValueError:
                pass

    def check_live_timeout(self) -> None:
        speaker = self.active_speaker
        if not speaker:
            return
        now = time.time()
        if (now - speaker.last_chunk_at) > LIVE_IDLE_TIMEOUT_SEC:
            self.finish_live_speaker(reason="idle_timeout")
        elif (now - speaker.started_at) > LIVE_MAX_DURATION_SEC:
            self.finish_live_speaker(reason="max_duration")

    def _trigger_desktop_alerts(
        self,
        sender_name: str,
        preview_text: str,
        audio_filename: str = "",
        sender_id: str = "",
    ) -> None:
        if self.config.laptop_notify:
            send_desktop_notification(f"{sender_name}", preview_text)
        if audio_filename and self.should_use_laptop_speaker(sender_id):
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
        room = html.escape(self.hub.config.room_name)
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
            self.hub.ca_cert_path, display_name=f"{self.hub.config.room_name} CA"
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
# HTTPS App, REST API & WebSocket Handlers (Port 8443)
# ---------------------------------------------------------------------------


class BaseApiHandler(tornado.web.RequestHandler):
    def initialize(self, hub: WalkieHub) -> None:
        self.hub = hub

    def require_auth(self) -> bool:
        if self.hub.verify_request_auth(self):
            return True
        self.set_status(401)
        self.write({"error": "PIN required", "pin_required": True})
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
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.set_header("Cache-Control", "no-store, max-age=0")
        self.write(index_path.read_bytes())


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
        manifest = {
            "name": self.hub.config.room_name,
            "short_name": "Walkie",
            "description": "Personal Home Wi-Fi Walkie-Talkie and SMS Bridge",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#0b1220",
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
        urls = self.hub.get_lan_urls()
        self.write(
            {
                "room_name": self.hub.config.room_name,
                "pin_required": bool(self.hub.config.pin_code),
                "authenticated": self.hub.verify_request_auth(self),
                "online_count": len(self.hub.clients),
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
        pin = str(data.get("pin", ""))
        if not self.hub.verify_pin_value(pin):
            self.set_status(403)
            self.write({"ok": False, "error": "Incorrect PIN"})
            return
        if self.hub.config.pin_code:
            token = self.hub.make_auth_cookie(self.hub.config.pin_code)
            self.set_cookie(
                "walkie_session",
                token,
                httponly=True,
                samesite="Lax",
                secure=True,
            )
        self.write({"ok": True})


class MessagesHandler(BaseApiHandler):
    def get(self) -> None:
        if not self.require_auth():
            return
        limit_str = self.get_query_argument("limit", "80")
        try:
            limit = int(limit_str)
        except ValueError:
            limit = 80
        msgs = [m.to_dict() for m in self.hub.store.list_messages(limit=limit)]
        self.write(
            {
                "messages": msgs,
                "online": self.hub.list_online_clients(),
                "active_speaker": (
                    self.hub.active_speaker.to_public_dict()
                    if self.hub.active_speaker
                    else None
                ),
            }
        )

    def delete(self) -> None:
        if not self.require_auth():
            return
        self.hub.store.clear_all()
        self.hub.broadcast_json({"type": "history_cleared"})
        self.write({"ok": True})


class AudioFileHandler(tornado.web.StaticFileHandler):
    def initialize(self, path: str, hub: WalkieHub) -> None:  # type: ignore[override]
        super().initialize(path=path)
        self.hub = hub

    def prepare(self) -> None:
        if not self.hub.verify_request_auth(self):
            self.set_status(401)
            self.finish({"error": "PIN required"})

    def validate_absolute_path(self, root: str, absolute_path: str) -> str | None:
        name = Path(absolute_path).name
        if not SAFE_FILENAME_RE.match(name):
            raise tornado.web.HTTPError(404)
        return super().validate_absolute_path(root, absolute_path)

    def get_content_type(self) -> str:
        return "audio/wav"


class SendTextHandler(BaseApiHandler):
    async def post(self) -> None:
        if not self.require_auth():
            return
        data = self.read_json_body()
        if data is None:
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

        other_online = self.hub.has_other_online_peers(sender_id)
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
            }
        )
        self.hub._trigger_desktop_alerts(sender_name, text)
        self.write({"ok": True, "message": msg.to_dict()})


class SendClipHandler(BaseApiHandler):
    def post(self) -> None:
        if not self.require_auth():
            return

        files = self.request.files.get("audio")
        if files:
            wav_bytes = files[0]["body"]
            sender_id = self.get_body_argument("sender_id", "")[:64] or uuid.uuid4().hex
            sender_name = self.get_body_argument("sender_name", "Device")[:40]
            caption = self.get_body_argument("text", "").strip()[:200]
        else:
            wav_bytes = self.request.body
            sender_id = (
                self.request.headers.get("X-Sender-Id", "")[:64] or uuid.uuid4().hex
            )
            sender_name = self.request.headers.get("X-Sender-Name", "Device")[:40]
            caption = self.request.headers.get("X-Caption", "").strip()[:200]

        if not wav_bytes or len(wav_bytes) < 44:
            self.set_status(400)
            self.write({"error": "Empty or invalid WAV audio upload"})
            return

        if len(wav_bytes) > 10 * 1024 * 1024:
            self.set_status(413)
            self.write({"error": "Voice clip too large (max 10 MB)"})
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
            }
        )
        self.hub._trigger_desktop_alerts(sender_name, msg.text, filename, sender_id=sender_id)
        self.write({"ok": True, "message": msg.to_dict()})


class SettingsHandler(BaseApiHandler):
    def get(self) -> None:
        if not self.require_auth():
            return
        self.write({"settings": self.hub.config.to_public_dict()})

    def post(self) -> None:
        if not self.require_auth():
            return
        data = self.read_json_body()
        if data is None:
            return
        self.hub.config.update_from_client(data)
        if self.hub.config.pin_code:
            token = self.hub.make_auth_cookie(self.hub.config.pin_code)
            self.set_cookie(
                "walkie_session",
                token,
                httponly=True,
                samesite="Lax",
                secure=True,
            )
        else:
            self.clear_cookie("walkie_session")
        public = self.hub.config.to_public_dict()
        self.hub.broadcast_json({"type": "settings_updated", "settings": public})
        self.write({"ok": True, "settings": public})


class SmsTestHandler(BaseApiHandler):
    async def post(self) -> None:
        if not self.require_auth():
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

    def check_origin(self, origin: str) -> bool:
        return True

    def open(self) -> None:
        pin = self.get_query_argument("pin", "")
        cookie_val = self.get_cookie("walkie_session", "")
        authed = self.hub.verify_pin_value(pin) or (
            bool(self.hub.config.pin_code)
            and bool(cookie_val)
            and hmac.compare_digest(
                cookie_val, self.hub.make_auth_cookie(self.hub.config.pin_code)
            )
        )
        if not authed:
            self.write_message(json.dumps({"type": "error", "error": "PIN required"}))
            self.close(code=4401, reason="Unauthorized")
            return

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

        session = ClientSession(
            client_id=self.client_id,
            name=self.sender_name,
            device=self.device,
            handler=self,
            remote_ip=effective_ip,
            is_local=is_local,
        )
        # Send welcome snapshot first, then notify other connected peers
        self.hub.clients[self.client_id] = session
        self.write_message(
            json.dumps(
                {
                    "type": "welcome",
                    "client_id": self.client_id,
                    "online": self.hub.list_online_clients(),
                    "active_speaker": (
                        self.hub.active_speaker.to_public_dict()
                        if self.hub.active_speaker
                        else None
                    ),
                }
            )
        )
        self.hub.broadcast_json(
            {"type": "presence", "online": self.hub.list_online_clients()},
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
                    {"type": "presence", "online": self.hub.list_online_clients()}
                )
        elif msg_type == "live_start":
            sample_rate = int(payload.get("sample_rate", 16000) or 16000)
            granted, err = self.hub.start_live_speaker(
                self.client_id, self.sender_name, sample_rate=sample_rate
            )
            if not granted:
                self.write_message(
                    json.dumps({"type": "live_denied", "reason": err})
                )
        elif msg_type == "live_end":
            if (
                self.hub.active_speaker
                and self.hub.active_speaker.client_id == self.client_id
            ):
                self.hub.finish_live_speaker(reason="released")
        elif msg_type == "audio_state":
            if self.client_id in self.hub.clients:
                self.hub.clients[self.client_id].audio_unlocked = bool(
                    payload.get("unlocked", False)
                )
        elif msg_type == "ping":
            self.write_message(json.dumps({"type": "pong", "ts": time.time()}))

    def on_close(self) -> None:
        if self.client_id:
            self.hub.unregister_client(self.client_id)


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
        ]
    )
    return http_app, https_app


def build_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx
