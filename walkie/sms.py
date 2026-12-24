"""Cellular SMS fallback providers (Twilio, HTTP Webhook, USB GSM AT Modem)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx

from .config import AppConfig


@dataclass
class SmsResult:
    """Result of attempting a cellular SMS dispatch."""

    status: str  # "sent" | "simulated" | "failed" | "none"
    detail: str = ""


def _mask_phone(phone: str) -> str:
    clean = phone.strip()
    if len(clean) <= 4:
        return clean
    return f"***{clean[-4:]}"


class SmsGateway:
    """Dispatches real cellular SMS messages using the configured backend."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    async def send_sms(
        self,
        *,
        body: str,
        sender_name: str,
        to_number: str = "",
    ) -> SmsResult:
        target = (to_number or self.config.sms_default_to).strip()
        provider = self.config.sms_provider

        if provider == "disabled":
            return SmsResult(
                status="simulated",
                detail="SMS provider disabled (configure Twilio, Webhook, or GSM in Settings)",
            )

        if not target and provider in {"twilio", "gsm"}:
            return SmsResult(status="failed", detail="No destination phone number configured")

        full_body = f"[{sender_name}] {body}".strip()

        if provider == "twilio":
            return await self._send_twilio(full_body, target)
        if provider == "webhook":
            return await self._send_webhook(full_body, sender_name, target)
        if provider == "gsm":
            return await asyncio.to_thread(self._send_gsm_sync, full_body, target)

        return SmsResult(status="failed", detail=f"Unknown SMS provider: {provider}")

    async def _send_twilio(self, body: str, to_number: str) -> SmsResult:
        sid = self.config.twilio_account_sid
        token = self.config.twilio_auth_token
        from_num = self.config.twilio_from_number
        if not (sid and token and from_num):
            return SmsResult(
                status="failed",
                detail="Twilio credentials incomplete (SID, Token, and From number required)",
            )

        url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    url,
                    data={"To": to_number, "From": from_num, "Body": body},
                    auth=(sid, token),
                )
            if 200 <= resp.status_code < 300:
                return SmsResult(status="sent", detail=f"Twilio SMS to {_mask_phone(to_number)}")
            msg = resp.text[:160]
            try:
                data: Any = resp.json()
                if isinstance(data, dict) and data.get("message"):
                    msg = str(data["message"])[:160]
            except ValueError:
                pass
            return SmsResult(status="failed", detail=f"Twilio HTTP {resp.status_code}: {msg}")
        except httpx.HTTPError as exc:
            return SmsResult(status="failed", detail=f"Twilio network error: {exc}")

    async def _send_webhook(self, body: str, sender_name: str, to_number: str) -> SmsResult:
        url = self.config.sms_webhook_url
        if not url:
            return SmsResult(status="failed", detail="SMS Webhook URL is not configured")

        headers = {"Content-Type": "application/json"}
        if self.config.sms_webhook_token:
            headers["Authorization"] = f"Bearer {self.config.sms_webhook_token}"

        payload = {
            "to": to_number,
            "sender": sender_name,
            "message": body,
        }
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(url, json=payload, headers=headers)
            if 200 <= resp.status_code < 300:
                dest = _mask_phone(to_number) if to_number else "webhook"
                return SmsResult(status="sent", detail=f"Webhook SMS dispatched ({dest})")
            return SmsResult(
                status="failed",
                detail=f"Webhook HTTP {resp.status_code}: {resp.text[:140]}",
            )
        except httpx.HTTPError as exc:
            return SmsResult(status="failed", detail=f"Webhook error: {exc}")

    def _send_gsm_sync(self, body: str, to_number: str) -> SmsResult:
        try:
            import serial  # type: ignore
        except ImportError:
            return SmsResult(status="failed", detail="pyserial is not installed")

        port = self.config.sms_serial_port
        baud = self.config.sms_serial_baud
        if not port:
            return SmsResult(status="failed", detail="No serial port configured for GSM modem")

        try:
            with serial.Serial(port, baudrate=baud, timeout=5) as ser:
                ser.write(b"AT\r")
                ser.readline()
                ser.write(b"AT+CMGF=1\r")
                resp = ser.read(64).decode(errors="ignore")
                if "ERROR" in resp:
                    return SmsResult(status="failed", detail=f"GSM modem rejected CMGF=1: {resp}")

                safe_num = to_number.replace('"', "")
                ser.write(f'AT+CMGS="{safe_num}"\r'.encode("ascii"))
                ser.read(32)
                # Strip Ctrl+Z from body just in case
                clean_body = body.replace("\x1a", " ")
                ser.write(clean_body.encode("ascii", errors="replace") + b"\x1a")
                result = ser.read(128).decode(errors="ignore")
                if "OK" in result or "+CMGS:" in result:
                    return SmsResult(
                        status="sent",
                        detail=f"GSM modem SMS sent to {_mask_phone(to_number)}",
                    )
                return SmsResult(status="failed", detail=f"GSM send error: {result[:120]}")
        except Exception as exc:
            return SmsResult(status="failed", detail=f"GSM serial error ({port}): {exc}")
