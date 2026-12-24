"""SQLite multi-room, message history, and WAV audio clip storage."""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import hmac
import io
import os
import re
import sqlite3
import threading
import time
import uuid
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator


SAFE_FILENAME_RE = re.compile(r"^[a-f0-9\-]{8,64}\.wav$")
SAFE_ROOM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9\-_]{0,39}$")
DEFAULT_ROOM_ID = "home"


def slugify_room_name(name: str) -> str:
    """Turn a display room name into a clean URL-safe room ID."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not slug:
        return f"room-{uuid.uuid4().hex[:6]}"
    return slug[:36].strip("-") or f"room-{uuid.uuid4().hex[:6]}"


def hash_pin(pin: str) -> str:
    """Return salted PBKDF2-SHA256 hash for a room PIN, or '' if empty."""
    clean = pin.strip()
    if not clean:
        return ""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", clean.encode("utf-8"), salt, 50_000)
    return f"{salt.hex()}${digest.hex()}"


def verify_pin_hash(candidate: str, stored_hash: str) -> bool:
    """Constant-time verification of a PIN against stored salt$digest."""
    if not stored_hash:
        return True
    try:
        salt_hex, digest_hex = stored_hash.split("$", 1)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256", candidate.strip().encode("utf-8"), salt, 50_000
    )
    return hmac.compare_digest(actual, expected)


@dataclass
class RoomRecord:
    """Represents a walkie-talkie room with optional independent PIN protection."""

    id: str
    name: str
    pin_hash: str = ""
    created_at: float = 0.0

    @property
    def pin_required(self) -> bool:
        return bool(self.pin_hash)

    @property
    def pin_tag(self) -> str:
        """Compact version token used in cookies so PIN changes invalidate old cookies."""
        if not self.pin_hash:
            return "open"
        return hashlib.sha256(self.pin_hash.encode("utf-8")).hexdigest()[:16]

    def verify_pin(self, candidate: str) -> bool:
        return verify_pin_hash(candidate, self.pin_hash)

    def to_public_dict(self, online_count: int = 0, unlocked: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "pin_required": self.pin_required,
            "unlocked": unlocked or not self.pin_required,
            "online_count": online_count,
            "created_at": self.created_at,
        }


@dataclass
class ChatMessage:
    """Represents a stored text message or voice clip."""

    id: str
    ts: float
    created_at: str
    sender_id: str
    sender_name: str
    kind: str  # "text" | "voice_clip" | "live_voice"
    room_id: str = DEFAULT_ROOM_ID
    text: str = ""
    audio_filename: str = ""
    duration_ms: int = 0
    sms_status: str = "none"  # "none" | "sent" | "simulated" | "failed"
    sms_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["audio_url"] = (
            f"/api/audio/{self.audio_filename}" if self.audio_filename else ""
        )
        return payload


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap raw 16-bit signed little-endian PCM bytes in a standard WAV header."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class MessageStore:
    """Thread-safe SQLite + WAV storage manager with per-room isolation."""

    def __init__(self, db_path: Path, audio_dir: Path, max_clips: int = 200) -> None:
        self.db_path = db_path
        self.audio_dir = audio_dir
        self.max_clips = max_clips
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rooms (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    pin_hash TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL DEFAULT 'home',
                    ts REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL DEFAULT '',
                    audio_filename TEXT NOT NULL DEFAULT '',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    sms_status TEXT NOT NULL DEFAULT 'none',
                    sms_detail TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(messages)").fetchall()
            }
            if "room_id" not in cols:
                conn.execute(
                    "ALTER TABLE messages ADD COLUMN room_id TEXT NOT NULL DEFAULT 'home'"
                )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts DESC)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_room_ts ON messages(room_id, ts DESC)"
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Room management
    # ------------------------------------------------------------------

    def ensure_default_room(
        self,
        *,
        name: str = "Home Walkie-Talkie",
        default_pin: str = "",
        force_pin: bool = False,
    ) -> RoomRecord:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM rooms WHERE id = ?", (DEFAULT_ROOM_ID,)
            ).fetchone()
            if row is None:
                now = time.time()
                pin_h = hash_pin(default_pin)
                conn.execute(
                    "INSERT INTO rooms (id, name, pin_hash, created_at) VALUES (?, ?, ?, ?)",
                    (DEFAULT_ROOM_ID, name or "Home Walkie-Talkie", pin_h, now),
                )
                conn.commit()
                return RoomRecord(
                    id=DEFAULT_ROOM_ID,
                    name=name or "Home Walkie-Talkie",
                    pin_hash=pin_h,
                    created_at=now,
                )
            if force_pin:
                pin_h = hash_pin(default_pin)
                conn.execute(
                    "UPDATE rooms SET pin_hash = ? WHERE id = ?",
                    (pin_h, DEFAULT_ROOM_ID),
                )
                conn.commit()
                return RoomRecord(
                    id=row["id"],
                    name=row["name"],
                    pin_hash=pin_h,
                    created_at=row["created_at"],
                )
            return RoomRecord(
                id=row["id"],
                name=row["name"],
                pin_hash=row["pin_hash"],
                created_at=row["created_at"],
            )

    def list_rooms(self) -> list[RoomRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM rooms ORDER BY CASE WHEN id = 'home' THEN 0 ELSE 1 END, created_at ASC"
            ).fetchall()
        return [
            RoomRecord(
                id=r["id"],
                name=r["name"],
                pin_hash=r["pin_hash"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def get_room(self, room_id: str) -> RoomRecord | None:
        if not room_id:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if not row:
            return None
        return RoomRecord(
            id=row["id"],
            name=row["name"],
            pin_hash=row["pin_hash"],
            created_at=row["created_at"],
        )

    def create_room(self, name: str, pin: str = "", room_id: str = "") -> RoomRecord:
        clean_name = name.strip()[:50]
        if not clean_name:
            raise ValueError("Room name cannot be empty")

        with self._lock, self._connect() as conn:
            if room_id:
                cand_id = room_id.strip().lower()
                if not SAFE_ROOM_ID_RE.match(cand_id):
                    raise ValueError("Invalid room ID")
                exists = conn.execute(
                    "SELECT 1 FROM rooms WHERE id = ?", (cand_id,)
                ).fetchone()
                if exists:
                    raise ValueError("Room already exists")
            else:
                base = slugify_room_name(clean_name)
                cand_id = base
                idx = 2
                while conn.execute("SELECT 1 FROM rooms WHERE id = ?", (cand_id,)).fetchone():
                    cand_id = f"{base[:30]}-{idx}"
                    idx += 1

            now = time.time()
            pin_h = hash_pin(pin)
            conn.execute(
                "INSERT INTO rooms (id, name, pin_hash, created_at) VALUES (?, ?, ?, ?)",
                (cand_id, clean_name, pin_h, now),
            )
            conn.commit()
        return RoomRecord(id=cand_id, name=clean_name, pin_hash=pin_h, created_at=now)

    def update_room(
        self,
        room_id: str,
        *,
        name: str | None = None,
        pin: str | None = None,
        clear_pin: bool = False,
    ) -> RoomRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if not row:
                return None
            new_name = row["name"]
            if name is not None and name.strip():
                new_name = name.strip()[:50]

            new_pin_hash = row["pin_hash"]
            if clear_pin:
                new_pin_hash = ""
            elif pin is not None and pin.strip():
                new_pin_hash = hash_pin(pin.strip())

            conn.execute(
                "UPDATE rooms SET name = ?, pin_hash = ? WHERE id = ?",
                (new_name, new_pin_hash, room_id),
            )
            conn.commit()
            return RoomRecord(
                id=room_id,
                name=new_name,
                pin_hash=new_pin_hash,
                created_at=row["created_at"],
            )

    def delete_room(self, room_id: str) -> bool:
        if room_id == DEFAULT_ROOM_ID:
            raise ValueError("Cannot delete the default home room")
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT id FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if not row:
                return False
            audio_rows = conn.execute(
                "SELECT audio_filename FROM messages WHERE room_id = ? AND audio_filename != ''",
                (room_id,),
            ).fetchall()
            conn.execute("DELETE FROM messages WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
            conn.commit()

        for arow in audio_rows:
            self._delete_audio_file(arow["audio_filename"])
        return True

    # ------------------------------------------------------------------
    # Message & WAV audio management
    # ------------------------------------------------------------------

    def save_audio_wav(self, wav_bytes: bytes, msg_id: str | None = None) -> tuple[str, int]:
        """Validate/store WAV bytes on disk and return (filename, duration_ms)."""
        clip_id = msg_id or uuid.uuid4().hex
        filename = f"{clip_id}.wav"
        duration_ms = 0
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                frames = wf.getnframes()
                rate = wf.getframerate() or 16000
                duration_ms = int((frames / rate) * 1000)
        except wave.Error as exc:
            raise ValueError(f"Invalid WAV audio payload: {exc}") from exc

        target = self.audio_dir / filename
        target.write_bytes(wav_bytes)
        return filename, duration_ms

    def add_message(
        self,
        *,
        sender_id: str,
        sender_name: str,
        kind: str,
        room_id: str = DEFAULT_ROOM_ID,
        text: str = "",
        audio_filename: str = "",
        duration_ms: int = 0,
        sms_status: str = "none",
        sms_detail: str = "",
        msg_id: str | None = None,
    ) -> ChatMessage:
        now_ts = time.time()
        created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        record = ChatMessage(
            id=msg_id or uuid.uuid4().hex,
            room_id=room_id or DEFAULT_ROOM_ID,
            ts=now_ts,
            created_at=created_at,
            sender_id=sender_id,
            sender_name=sender_name,
            kind=kind,
            text=text,
            audio_filename=audio_filename,
            duration_ms=duration_ms,
            sms_status=sms_status,
            sms_detail=sms_detail,
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO messages (
                    id, room_id, ts, created_at, sender_id, sender_name, kind, text,
                    audio_filename, duration_ms, sms_status, sms_detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.room_id,
                    record.ts,
                    record.created_at,
                    record.sender_id,
                    record.sender_name,
                    record.kind,
                    record.text,
                    record.audio_filename,
                    record.duration_ms,
                    record.sms_status,
                    record.sms_detail,
                ),
            )
            conn.commit()
        if audio_filename:
            self._prune_old_clips()
        return record

    def update_sms_status(self, msg_id: str, sms_status: str, sms_detail: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE messages SET sms_status = ?, sms_detail = ? WHERE id = ?",
                (sms_status, sms_detail, msg_id),
            )
            conn.commit()

    def list_messages(
        self, limit: int = 80, room_id: str = DEFAULT_ROOM_ID
    ) -> list[ChatMessage]:
        capped = max(1, min(limit, 500))
        rid = room_id or DEFAULT_ROOM_ID
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE room_id = ? ORDER BY ts DESC LIMIT ?",
                (rid, capped),
            ).fetchall()
        items = [
            ChatMessage(
                id=row["id"],
                room_id=row["room_id"],
                ts=row["ts"],
                created_at=row["created_at"],
                sender_id=row["sender_id"],
                sender_name=row["sender_name"],
                kind=row["kind"],
                text=row["text"],
                audio_filename=row["audio_filename"],
                duration_ms=row["duration_ms"],
                sms_status=row["sms_status"],
                sms_detail=row["sms_detail"],
            )
            for row in rows
        ]
        items.reverse()
        return items

    def get_audio_room(self, filename: str) -> str | None:
        if not SAFE_FILENAME_RE.match(filename):
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT room_id FROM messages WHERE audio_filename = ? LIMIT 1",
                (filename,),
            ).fetchone()
        return row["room_id"] if row else None

    def get_audio_path(self, filename: str) -> Path | None:
        if not SAFE_FILENAME_RE.match(filename):
            return None
        candidate = (self.audio_dir / filename).resolve()
        if candidate.parent != self.audio_dir.resolve() or not candidate.is_file():
            return None
        return candidate

    def clear_room(self, room_id: str = DEFAULT_ROOM_ID) -> None:
        rid = room_id or DEFAULT_ROOM_ID
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT audio_filename FROM messages WHERE room_id = ? AND audio_filename != ''",
                (rid,),
            ).fetchall()
            conn.execute("DELETE FROM messages WHERE room_id = ?", (rid,))
            conn.commit()
        for row in rows:
            self._delete_audio_file(row["audio_filename"])

    def clear_all(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM messages")
            conn.commit()
        for wav in self.audio_dir.glob("*.wav"):
            try:
                wav.unlink()
            except OSError:
                pass

    def _delete_audio_file(self, filename: str) -> None:
        if filename and SAFE_FILENAME_RE.match(filename):
            path = self.audio_dir / filename
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass

    def _prune_old_clips(self) -> None:
        if self.max_clips <= 0:
            return
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, audio_filename FROM messages
                WHERE audio_filename != ''
                ORDER BY ts DESC
                LIMIT -1 OFFSET ?
                """,
                (self.max_clips,),
            ).fetchall()
            if not rows:
                return
            for row in rows:
                self._delete_audio_file(row["audio_filename"])
                conn.execute("DELETE FROM messages WHERE id = ?", (row["id"],))
            conn.commit()
