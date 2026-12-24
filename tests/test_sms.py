"""Tests for Cellular SMS fallback providers (disabled, Twilio, Webhook, GSM)."""

from __future__ import annotations

import json
import sys
import types
import unittest
from unittest.mock import patch

import httpx

from walkie.config import AppConfig
from walkie.sms import SmsGateway


class SmsTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_provider_returns_simulated(self) -> None:
        cfg = AppConfig(sms_provider="disabled")
        gw = SmsGateway(cfg)
        res = await gw.send_sms(body="Dinner ready", sender_name="Ubuntu")
        self.assertEqual(res.status, "simulated")
        self.assertIn("disabled", res.detail.lower())

    async def test_twilio_dispatch_success_and_error(self) -> None:
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["auth"] = request.headers.get("authorization")
            captured["body"] = request.content.decode()
            return httpx.Response(201, json={"sid": "SM123"})

        cfg = AppConfig(
            sms_provider="twilio",
            twilio_account_sid="AC_TEST",
            twilio_auth_token="SECRET_TOKEN",
            twilio_from_number="+15550001111",
            sms_default_to="+15552223333",
        )
        gw = SmsGateway(cfg)
        orig_client = httpx.AsyncClient

        def mock_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return orig_client(*args, **kwargs)

        with patch("walkie.sms.httpx.AsyncClient", side_effect=mock_client):
            res = await gw.send_sms(body="Hello house", sender_name="Laptop")

        self.assertEqual(res.status, "sent")
        self.assertIn("AC_TEST", str(captured["url"]))
        self.assertIn("***3333", res.detail)
        self.assertIn("Hello+house", str(captured["body"]))

    async def test_webhook_dispatch(self) -> None:
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["auth"] = request.headers.get("authorization")
            captured["json"] = json.loads(request.content.decode())
            return httpx.Response(200, json={"ok": True})

        cfg = AppConfig(
            sms_provider="webhook",
            sms_webhook_url="https://sms.local.test/send",
            sms_webhook_token="tok123",
            sms_default_to="+15559998888",
        )
        gw = SmsGateway(cfg)
        orig_client = httpx.AsyncClient

        def mock_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return orig_client(*args, **kwargs)

        with patch("walkie.sms.httpx.AsyncClient", side_effect=mock_client):
            res = await gw.send_sms(body="Come upstairs", sender_name="iPhone")

        self.assertEqual(res.status, "sent")
        self.assertEqual(captured["auth"], "Bearer tok123")
        self.assertEqual(captured["json"], {
            "to": "+15559998888",
            "sender": "iPhone",
            "message": "[iPhone] Come upstairs",
        })

    async def test_gsm_serial_at_commands(self) -> None:
        writes: list[bytes] = []

        class FakeSerial:
            def __init__(self, port, baudrate=115200, timeout=5):
                self.port = port
                self.baudrate = baudrate

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def write(self, data: bytes):
                writes.append(data)

            def readline(self) -> bytes:
                return b"OK\r\n"

            def read(self, n: int) -> bytes:
                return b"+CMGS: 42\r\nOK\r\n"

        fake_mod = types.SimpleNamespace(Serial=FakeSerial)
        cfg = AppConfig(
            sms_provider="gsm",
            sms_serial_port="/dev/ttyUSB0",
            sms_default_to="+15551234567",
        )
        gw = SmsGateway(cfg)
        with patch.dict(sys.modules, {"serial": fake_mod}):
            res = await gw.send_sms(body="Test GSM", sender_name="Ubuntu")

        self.assertEqual(res.status, "sent")
        self.assertEqual(writes[0], b"AT\r")
        self.assertEqual(writes[1], b"AT+CMGF=1\r")
        self.assertEqual(writes[2], b'AT+CMGS="+15551234567"\r')
        self.assertTrue(writes[3].endswith(b"\x1a"))


if __name__ == "__main__":
    unittest.main()
