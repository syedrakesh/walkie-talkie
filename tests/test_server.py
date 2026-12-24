"""End-to-end Tornado HTTP + HTTPS + WebSocket integration tests."""

from __future__ import annotations

import asyncio
import json
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import tornado.testing
import tornado.websocket

from walkie.certs import ensure_tls_certificates
from walkie.config import AppConfig
from walkie.desktop import LaptopAudioBridge
from walkie.icons import ensure_pwa_icons
from walkie.server import WalkieHub, build_ssl_context, create_applications
from walkie.sms import SmsGateway, SmsResult
from walkie.storage import MessageStore, pcm16_to_wav_bytes


class WalkieServerIntegrationTests(tornado.testing.AsyncTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

        self.config = AppConfig(
            data_dir=str(self.root / "data"),
            room_name="Test Home Radio",
            pin_code="2468",
            laptop_notify=False,
            laptop_speaker=False,
            auto_sms_fallback=True,
            sms_provider="webhook",
            sms_webhook_url="https://sms.invalid/hook",
            sms_default_to="+15550199",
        )
        self.config.ensure_dirs()
        self.icons_dir = self.config.data_path / "icons"
        ensure_pwa_icons(self.icons_dir)

        server_crt, server_key, ca_crt = ensure_tls_certificates(self.config.certs_path)
        self.ca_crt = ca_crt
        self.store = MessageStore(self.config.db_path, self.config.audio_path)
        self.sms_gw = SmsGateway(self.config)
        self.hub = WalkieHub(
            config=self.config,
            store=self.store,
            sms_gateway=self.sms_gw,
            audio_bridge=LaptopAudioBridge(),
            ca_cert_path=ca_crt,
            static_dir=Path(__file__).resolve().parent.parent / "walkie" / "static",
            icons_dir=self.icons_dir,
        )

        http_app, https_app = create_applications(self.hub)
        http_sock, self.http_port = tornado.testing.bind_unused_port()
        https_sock, self.https_port = tornado.testing.bind_unused_port()

        self.config.http_port = self.http_port
        self.config.https_port = self.https_port

        self.http_server = tornado.httpserver.HTTPServer(http_app)
        self.http_server.add_sockets([http_sock])

        ssl_ctx = build_ssl_context(server_crt, server_key)
        self.https_server = tornado.httpserver.HTTPServer(https_app, ssl_options=ssl_ctx)
        self.https_server.add_sockets([https_sock])

        self.client_ssl = ssl.create_default_context(cafile=str(self.ca_crt))

    def tearDown(self) -> None:
        self.http_server.stop()
        self.https_server.stop()
        self.tmp.cleanup()
        super().tearDown()

    async def _connect_ws(self, client_id: str, name: str, pin: str = "2468"):
        url = f"wss://localhost:{self.https_port}/ws?client_id={client_id}&name={name}&device=test&pin={pin}"
        req = tornado.httpclient.HTTPRequest(url, ssl_options=self.client_ssl)
        conn = await tornado.websocket.websocket_connect(req)
        welcome_raw = await conn.read_message()
        welcome = json.loads(welcome_raw)
        return conn, welcome

    @tornado.testing.gen_test
    async def test_http_onboarding_and_https_static_assets(self) -> None:
        async with httpx.AsyncClient() as client:
            r_setup = await client.get(f"http://127.0.0.1:{self.http_port}/")
            self.assertEqual(r_setup.status_code, 200)
            self.assertIn("Install iPhone Profile", r_setup.text)

            r_cer = await client.get(f"http://127.0.0.1:{self.http_port}/ca.cer")
            self.assertEqual(r_cer.status_code, 200)
            self.assertGreater(len(r_cer.content), 200)

            r_mc = await client.get(f"http://127.0.0.1:{self.http_port}/ca.mobileconfig")
            self.assertEqual(r_mc.status_code, 200)
            self.assertIn(b"com.apple.security.root", r_mc.content)

        async with httpx.AsyncClient(verify=self.client_ssl) as client:
            r_idx = await client.get(f"https://localhost:{self.https_port}/")
            self.assertEqual(r_idx.status_code, 200)
            self.assertIn("HOLD LIVE PTT", r_idx.text)

            r_man = await client.get(f"https://localhost:{self.https_port}/manifest.webmanifest")
            self.assertEqual(r_man.status_code, 200)
            self.assertEqual(r_man.json()["name"], "Test Home Radio")

            r_icon = await client.get(f"https://localhost:{self.https_port}/icons/icon-192.png")
            self.assertEqual(r_icon.status_code, 200)
            self.assertTrue(r_icon.content.startswith(b"\x89PNG"))

    @tornado.testing.gen_test
    async def test_pin_auth_text_sms_fallback_and_wav_clip(self) -> None:
        async with httpx.AsyncClient(verify=self.client_ssl) as client:
            # Unauthenticated request rejected
            r_unauth = await client.get(f"https://localhost:{self.https_port}/api/messages")
            self.assertEqual(r_unauth.status_code, 401)

            # Wrong PIN rejected
            r_bad = await client.post(
                f"https://localhost:{self.https_port}/api/auth",
                json={"pin": "0000"},
            )
            self.assertEqual(r_bad.status_code, 403)

            # Correct PIN sets session cookie
            r_ok = await client.post(
                f"https://localhost:{self.https_port}/api/auth",
                json={"pin": "2468"},
            )
            self.assertEqual(r_ok.status_code, 200)

            # Send text while NO peer is online -> Auto-SMS fallback fires!
            with patch.object(
                self.sms_gw,
                "send_sms",
                return_value=SmsResult(status="sent", detail="Mock SMS sent"),
            ) as mock_sms:
                r_txt = await client.post(
                    f"https://localhost:{self.https_port}/api/send-text",
                    json={
                        "sender_id": "ubuntu-1",
                        "sender_name": "Ubuntu",
                        "text": "Are you home?",
                        "send_sms": "auto",
                    },
                )
            self.assertEqual(r_txt.status_code, 200)
            self.assertEqual(mock_sms.call_count, 1)
            self.assertEqual(r_txt.json()["message"]["sms_status"], "sent")

            # Connect iPhone peer on WS -> Auto-SMS should NOT fire on Wi-Fi text
            ws_iphone, welcome = await self._connect_ws("iphone-1", "iPhone")
            self.assertEqual(welcome["type"], "welcome")

            with patch.object(
                self.sms_gw,
                "send_sms",
                return_value=SmsResult(status="sent", detail="Should not run"),
            ) as mock_sms_online:
                r_wifi = await client.post(
                    f"https://localhost:{self.https_port}/api/send-text",
                    json={
                        "sender_id": "ubuntu-1",
                        "sender_name": "Ubuntu",
                        "text": "Lunch ready",
                        "send_sms": "auto",
                    },
                )
            self.assertEqual(r_wifi.status_code, 200)
            self.assertEqual(mock_sms_online.call_count, 0)
            self.assertEqual(r_wifi.json()["message"]["sms_status"], "none")

            # iPhone WS receives the broadcast
            ev = json.loads(await ws_iphone.read_message())
            self.assertEqual(ev["type"], "chat_message")
            self.assertEqual(ev["message"]["text"], "Lunch ready")

            # Upload WAV voice clip
            wav_bytes = pcm16_to_wav_bytes(b"\x01\x00" * 4000, sample_rate=16000)
            r_clip = await client.post(
                f"https://localhost:{self.https_port}/api/send-clip",
                files={"audio": ("clip.wav", wav_bytes, "audio/wav")},
                data={"sender_id": "ubuntu-1", "sender_name": "Ubuntu"},
            )
            self.assertEqual(r_clip.status_code, 200)
            audio_url = r_clip.json()["message"]["audio_url"]

            ev_clip = json.loads(await ws_iphone.read_message())
            self.assertEqual(ev_clip["type"], "chat_message")
            self.assertTrue(ev_clip["auto_play"])

            # Download stored WAV with Range header (iOS Safari requirement)
            r_audio = await client.get(
                f"https://localhost:{self.https_port}{audio_url}",
                headers={"Range": "bytes=0-43"},
            )
            self.assertIn(r_audio.status_code, (200, 206))
            self.assertTrue(r_audio.content.startswith(b"RIFF"))

            ws_iphone.close()

    @tornado.testing.gen_test
    async def test_live_ptt_channel_lock_streaming_and_saved_clip(self) -> None:
        ws_ubuntu, _ = await self._connect_ws("ubuntu-1", "Ubuntu")
        ws_iphone, _ = await self._connect_ws("iphone-1", "iPhone")

        # Drain presence update from ubuntu-1 when iphone-1 joined
        pres = json.loads(await ws_ubuntu.read_message())
        self.assertEqual(pres["type"], "presence")

        # Ubuntu starts Live PTT
        await ws_ubuntu.write_message(json.dumps({"type": "live_start", "sample_rate": 16000}))

        u_start = json.loads(await ws_ubuntu.read_message())
        i_start = json.loads(await ws_iphone.read_message())
        self.assertEqual(u_start["type"], "live_start")
        self.assertEqual(i_start["type"], "live_start")
        self.assertEqual(i_start["speaker"]["sender_name"], "Ubuntu")

        # iPhone tries to barge in -> denied
        await ws_iphone.write_message(json.dumps({"type": "live_start", "sample_rate": 16000}))
        denied = json.loads(await ws_iphone.read_message())
        self.assertEqual(denied["type"], "live_denied")

        # Ubuntu streams 3200 bytes (100ms) of PCM audio
        pcm_chunk = b"\x10\x00" * 1600
        await ws_ubuntu.write_message(pcm_chunk, binary=True)
        received_pcm = await ws_iphone.read_message()
        self.assertEqual(received_pcm, pcm_chunk)

        # Ubuntu releases PTT -> both get live_end + saved live_voice clip in history
        await ws_ubuntu.write_message(json.dumps({"type": "live_end"}))
        u_end = json.loads(await ws_ubuntu.read_message())
        i_end = json.loads(await ws_iphone.read_message())
        self.assertEqual(u_end["type"], "live_end")
        self.assertEqual(i_end["type"], "live_end")

        u_saved = json.loads(await ws_ubuntu.read_message())
        self.assertEqual(u_saved["type"], "chat_message")
        self.assertEqual(u_saved["message"]["kind"], "live_voice")
        self.assertTrue(u_saved["message"]["audio_url"].startswith("/api/audio/"))

        ws_ubuntu.close()
        ws_iphone.close()

    @tornado.testing.gen_test
    async def test_smart_laptop_speaker_handoff(self) -> None:
        self.config.laptop_speaker = True
        with patch.object(self.hub.audio_bridge, "_player", "/usr/bin/pw-play"):
            ws_local, _ = await self._connect_ws("local-1", "Ubuntu")
            ws_iphone, _ = await self._connect_ws("iphone-1", "iPhone")
            # Drain presence message on ws_local
            await ws_local.read_message()

            # Simulate iphone-1 arriving from LAN Wi-Fi rather than localhost
            self.hub.clients["iphone-1"].is_local = False

            # Local browser has NOT unlocked audio yet -> laptop speaker bridge handles iPhone audio
            self.assertTrue(self.hub.should_use_laptop_speaker("iphone-1"))
            # Local sender never echoes back to laptop speaker
            self.assertFalse(self.hub.should_use_laptop_speaker("local-1"))

            # Once local browser reports audio unlocked, laptop speaker yields to browser
            await ws_local.write_message(json.dumps({"type": "audio_state", "unlocked": True}))
            await tornado.gen.sleep(0.05)
            self.assertFalse(self.hub.should_use_laptop_speaker("iphone-1"))

            ws_local.close()
            ws_iphone.close()

    @tornado.testing.gen_test
    async def test_tailscale_urls_and_forwarded_for_remote_detection(self) -> None:
        with patch("walkie.server.detect_tailscale_dns", return_value="laptop.tailnet.ts.net"):
            urls = self.hub.get_lan_urls()
            self.assertEqual(urls["tailscale"], ["https://laptop.tailnet.ts.net"])

        # Simulate a client proxied via Tailscale Serve from a remote Tailscale IP (100.64.0.9)
        req = tornado.httpclient.HTTPRequest(
            f"wss://localhost:{self.https_port}/ws?client_id=ts-iphone&name=iPhone&device=ios&pin=2468",
            headers={"X-Forwarded-For": "100.64.0.9"},
            ssl_options=self.client_ssl,
        )
        ws_ts = await tornado.websocket.websocket_connect(req)
        welcome = json.loads(await ws_ts.read_message())
        self.assertEqual(welcome["type"], "welcome")
        self.assertIn("ts-iphone", self.hub.clients)
        self.assertFalse(self.hub.clients["ts-iphone"].is_local)
        self.assertEqual(self.hub.clients["ts-iphone"].remote_ip, "100.64.0.9")
        ws_ts.close()

    @tornado.testing.gen_test
    async def test_multi_room_separate_pins_and_channel_isolation(self) -> None:
        async with httpx.AsyncClient(verify=self.client_ssl) as client:
            # Unlock default 'home' room (PIN 2468)
            r_home_ok = await client.post(
                f"https://localhost:{self.https_port}/api/auth",
                json={"room_id": "home", "pin": "2468"},
            )
            self.assertEqual(r_home_ok.status_code, 200)

            # Create 'office' with separate PIN '9999' and 'kitchen' with no PIN
            r_off = await client.post(
                f"https://localhost:{self.https_port}/api/rooms",
                json={"name": "Office", "pin": "9999"},
            )
            self.assertEqual(r_off.status_code, 200)
            self.assertEqual(r_off.json()["room"]["id"], "office")

            r_kit = await client.post(
                f"https://localhost:{self.https_port}/api/rooms",
                json={"name": "Kitchen", "pin": ""},
            )
            self.assertEqual(r_kit.status_code, 200)

            # Upload a private clip inside 'office' as creator
            wav_bytes = pcm16_to_wav_bytes(b"\x02\x00" * 4000, sample_rate=16000)
            r_clip = await client.post(
                f"https://localhost:{self.https_port}/api/send-clip",
                files={"audio": ("clip.wav", wav_bytes, "audio/wav")},
                data={"room_id": "office", "sender_id": "u1", "sender_name": "Ubuntu"},
            )
            self.assertEqual(r_clip.status_code, 200)
            office_audio_url = r_clip.json()["message"]["audio_url"]

        # Second client: authorized ONLY for 'home' (2468), NOT 'office' (9999)
        async with httpx.AsyncClient(verify=self.client_ssl) as peer:
            await peer.post(
                f"https://localhost:{self.https_port}/api/auth",
                json={"room_id": "home", "pin": "2468"},
            )
            # Home works, Kitchen (open) works, Office is blocked (401)!
            self.assertEqual(
                (await peer.get(f"https://localhost:{self.https_port}/api/messages?room=home")).status_code,
                200,
            )
            self.assertEqual(
                (await peer.get(f"https://localhost:{self.https_port}/api/messages?room=kitchen")).status_code,
                200,
            )
            self.assertEqual(
                (await peer.get(f"https://localhost:{self.https_port}/api/messages?room=office")).status_code,
                401,
            )
            self.assertEqual(
                (await peer.get(f"https://localhost:{self.https_port}{office_audio_url}")).status_code,
                401,
            )

            # Wrong PIN on office fails, right PIN unlocks office while keeping home unlocked
            r_bad_off = await peer.post(
                f"https://localhost:{self.https_port}/api/auth",
                json={"room_id": "office", "pin": "2468"},
            )
            self.assertEqual(r_bad_off.status_code, 403)
            r_ok_off = await peer.post(
                f"https://localhost:{self.https_port}/api/auth",
                json={"room_id": "office", "pin": "9999"},
            )
            self.assertEqual(r_ok_off.status_code, 200)
            self.assertEqual(
                (await peer.get(f"https://localhost:{self.https_port}{office_audio_url}")).status_code,
                200,
            )
            self.assertEqual(
                (await peer.get(f"https://localhost:{self.https_port}/api/messages?room=home")).status_code,
                200,
            )

        # Verify independent live PTT rooms (speaking in 'office' does not block 'kitchen')
        req_off = tornado.httpclient.HTTPRequest(
            f"wss://localhost:{self.https_port}/ws?client_id=off-1&name=U1&room=office&pin=9999",
            ssl_options=self.client_ssl,
        )
        req_kit = tornado.httpclient.HTTPRequest(
            f"wss://localhost:{self.https_port}/ws?client_id=kit-1&name=U2&room=kitchen",
            ssl_options=self.client_ssl,
        )
        ws_off = await tornado.websocket.websocket_connect(req_off)
        ws_kit = await tornado.websocket.websocket_connect(req_kit)
        await ws_off.read_message()  # welcome
        await ws_kit.read_message()  # welcome

        await ws_off.write_message(json.dumps({"type": "live_start", "sample_rate": 16000}))
        await ws_kit.write_message(json.dumps({"type": "live_start", "sample_rate": 16000}))

        # Drain potential rooms_updated before live_start
        for _ in range(4):
            msg = json.loads(await ws_off.read_message())
            if msg["type"] == "live_start":
                self.assertEqual(msg["speaker"]["room_id"], "office")
                break
        for _ in range(4):
            msg = json.loads(await ws_kit.read_message())
            if msg["type"] == "live_start":
                self.assertEqual(msg["speaker"]["room_id"], "kitchen")
                break

        ws_off.close()
        ws_kit.close()

    @tornado.testing.gen_test
    async def test_transcode_non_wav_clip_upload_via_ffmpeg(self) -> None:
        import subprocess
        import wave

        wav_in = self.root / "in.wav"
        mp4_in = self.root / "clip.mp4"
        with wave.open(str(wav_in), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(b"\x10\x00" * 24000)
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav_in), "-c:a", "aac", str(mp4_in)],
            check=True,
        )

        async with httpx.AsyncClient(verify=self.client_ssl) as client:
            await client.post(
                f"https://localhost:{self.https_port}/api/auth",
                json={"room_id": "home", "pin": "2468"},
            )
            r_clip = await client.post(
                f"https://localhost:{self.https_port}/api/send-clip",
                files={"audio": ("clip.mp4", mp4_in.read_bytes(), "audio/mp4")},
                data={"room_id": "home", "sender_id": "iphone-1", "sender_name": "iPhone"},
            )
            self.assertEqual(r_clip.status_code, 200)
            audio_url = r_clip.json()["message"]["audio_url"]
            r_wav = await client.get(f"https://localhost:{self.https_port}{audio_url}")
            self.assertEqual(r_wav.status_code, 200)
            self.assertTrue(r_wav.content.startswith(b"RIFF"))

    @tornado.testing.gen_test
    async def test_quiet_clip_upload_is_normalized_for_playback(self) -> None:
        import io
        import math
        import struct
        import subprocess
        import wave

        # Generate quiet 440Hz sine (peak ~1200, similar to iPhone MediaRecorder at arm's length)
        pcm = struct.pack(
            "<" + "h" * 24000,
            *[int(1200 * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(24000)],
        )
        wav_quiet = pcm16_to_wav_bytes(pcm, sample_rate=24000)
        mp4_quiet = self.root / "quiet.mp4"
        wav_src = self.root / "quiet.wav"
        wav_src.write_bytes(wav_quiet)
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav_src), "-c:a", "aac", str(mp4_quiet)],
            check=True,
        )

        async with httpx.AsyncClient(verify=self.client_ssl) as client:
            await client.post(
                f"https://localhost:{self.https_port}/api/auth",
                json={"room_id": "home", "pin": "2468"},
            )
            for fname, payload, mime in (
                ("quiet.wav", wav_quiet, "audio/wav"),
                ("quiet.mp4", mp4_quiet.read_bytes(), "audio/mp4"),
            ):
                r_clip = await client.post(
                    f"https://localhost:{self.https_port}/api/send-clip",
                    files={"audio": (fname, payload, mime)},
                    data={"room_id": "home", "sender_id": "iphone-1", "sender_name": "iPhone"},
                )
                self.assertEqual(r_clip.status_code, 200)
                audio_url = r_clip.json()["message"]["audio_url"]
                r_wav = await client.get(f"https://localhost:{self.https_port}{audio_url}")
                self.assertEqual(r_wav.status_code, 200)
                with wave.open(io.BytesIO(r_wav.content), "rb") as wf:
                    n = wf.getnframes()
                    out_samples = struct.unpack(f"<{n}h", wf.readframes(n))
                peak = max(abs(x) for x in out_samples)
                self.assertGreaterEqual(peak, 4000, f"{fname} should be boosted loudly (peak={peak})")
                self.assertLessEqual(peak, 32767)

    @tornado.testing.gen_test
    async def test_four_concurrent_users_token_auth_and_stale_reconnect_guard(self) -> None:
        # Obtain fallback auth_token (cookie-less clients / in-app WebViews)
        async with httpx.AsyncClient(verify=self.client_ssl) as client:
            r_auth = await client.post(
                f"https://localhost:{self.https_port}/api/auth",
                json={"room_id": "home", "pin": "2468"},
            )
            self.assertEqual(r_auth.status_code, 200)
            auth_token = r_auth.json().get("auth_token", "")
            self.assertTrue(auth_token)

        # Verify cookie-less HTTP requests succeed via X-Walkie-Auth
        async with httpx.AsyncClient(verify=self.client_ssl) as cookieless:
            r_msgs = await cookieless.get(
                f"https://localhost:{self.https_port}/api/messages?room=home",
                headers={"X-Walkie-Auth": auth_token},
            )
            self.assertEqual(r_msgs.status_code, 200)

        # Connect 4 simultaneous WS peers (mixing pin and fallback ?token= auth)
        urls = [
            f"wss://localhost:{self.https_port}/ws?client_id=u1&name=User1&device=web&room=home&token={auth_token}",
            f"wss://localhost:{self.https_port}/ws?client_id=u2&name=User2&device=ios&room=home&token={auth_token}",
            f"wss://localhost:{self.https_port}/ws?client_id=u3&name=User3&device=ios&room=home&pin=2468",
            f"wss://localhost:{self.https_port}/ws?client_id=u4&name=User4&device=web&room=home&token={auth_token}",
        ]
        conns = []
        for u in urls:
            c = await tornado.websocket.websocket_connect(
                tornado.httpclient.HTTPRequest(u, ssl_options=self.client_ssl)
            )
            conns.append(c)
            w = json.loads(await c.read_message())
            self.assertEqual(w["type"], "welcome")

        self.assertEqual(len(self.hub.list_online_clients("home")), 4)

        # Broadcast live audio from u1 -> all 3 other peers receive live_start + binary PCM
        await conns[0].write_message(json.dumps({"type": "live_start", "sample_rate": 24000}))
        pcm = b"\x00\x01" * 512
        await conns[0].write_message(pcm, binary=True)
        for peer in conns[1:]:
            got_start = False
            got_pcm = False
            for _ in range(10):
                item = await peer.read_message()
                if isinstance(item, bytes):
                    self.assertEqual(item, pcm)
                    got_pcm = True
                    break
                parsed = json.loads(item)
                if parsed.get("type") == "live_start":
                    got_start = True
            self.assertTrue(got_start and got_pcm)

        # Stale reconnect with same client_id=u4 closes old socket without removing new u4 session
        c4_new = await tornado.websocket.websocket_connect(
            tornado.httpclient.HTTPRequest(urls[3], ssl_options=self.client_ssl)
        )
        _ = json.loads(await c4_new.read_message())
        await asyncio.sleep(0.05)
        self.assertIn("u4", self.hub.clients)
        self.assertEqual(len(self.hub.list_online_clients("home")), 4)

        for c in conns[:3] + [c4_new]:
            c.close()


if __name__ == "__main__":
    unittest.main()
