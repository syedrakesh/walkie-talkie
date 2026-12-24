"""Tests for SQLite message storage, WAV validation, and clip pruning."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from walkie.storage import MessageStore, pcm16_to_wav_bytes


class StorageTests(unittest.TestCase):
    def test_wav_save_list_and_traversal_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MessageStore(root / "walkie.db", root / "audio", max_clips=2)

            # 0.5 sec of silence at 16 kHz mono 16-bit
            pcm = b"\x00\x00" * 8000
            wav = pcm16_to_wav_bytes(pcm, sample_rate=16000)

            fname, duration_ms = store.save_audio_wav(wav)
            self.assertTrue(fname.endswith(".wav"))
            self.assertEqual(duration_ms, 500)
            self.assertIsNotNone(store.get_audio_path(fname))
            self.assertIsNone(store.get_audio_path("../walkie.db"))
            self.assertIsNone(store.get_audio_path("bad!name.wav"))

            with self.assertRaises(ValueError):
                store.save_audio_wav(b"not a wav file")

            m1 = store.add_message(
                sender_id="c1",
                sender_name="iPhone",
                kind="voice_clip",
                text="Clip 1",
                audio_filename=fname,
                duration_ms=duration_ms,
            )
            self.assertEqual(m1.to_dict()["audio_url"], f"/api/audio/{fname}")

            # Add 2 more clips to verify pruning keeps max_clips=2
            f2, d2 = store.save_audio_wav(wav)
            store.add_message(
                sender_id="c2",
                sender_name="Ubuntu",
                kind="voice_clip",
                text="Clip 2",
                audio_filename=f2,
                duration_ms=d2,
            )
            f3, d3 = store.save_audio_wav(wav)
            store.add_message(
                sender_id="c1",
                sender_name="iPhone",
                kind="voice_clip",
                text="Clip 3",
                audio_filename=f3,
                duration_ms=d3,
            )

            msgs = store.list_messages()
            self.assertEqual(len(msgs), 2)
            self.assertIsNone(store.get_audio_path(fname))
            self.assertIsNotNone(store.get_audio_path(f2))
            self.assertIsNotNone(store.get_audio_path(f3))

            store.clear_all()
            self.assertEqual(store.list_messages(), [])
            self.assertIsNone(store.get_audio_path(f3))

    def test_multi_room_isolation_and_separate_pins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MessageStore(root / "walkie.db", root / "audio")
            home = store.ensure_default_room(name="Home", default_pin="1111")
            self.assertTrue(home.pin_required)
            self.assertTrue(home.verify_pin("1111"))
            self.assertFalse(home.verify_pin("9999"))

            office1 = store.create_room(name="Office", pin="2222")
            office2 = store.create_room(name="Office", pin="")
            self.assertEqual(office1.id, "office")
            self.assertEqual(office2.id, "office-2")
            self.assertTrue(office1.verify_pin("2222"))
            self.assertFalse(office1.verify_pin("1111"))
            self.assertFalse(office2.pin_required)

            wav = pcm16_to_wav_bytes(b"\x00\x00" * 4000, sample_rate=16000)
            f_off, d_off = store.save_audio_wav(wav)
            store.add_message(
                room_id="office",
                sender_id="u1",
                sender_name="Ubuntu",
                kind="voice_clip",
                audio_filename=f_off,
                duration_ms=d_off,
            )
            store.add_message(
                room_id="home",
                sender_id="u1",
                sender_name="Ubuntu",
                kind="text",
                text="Home msg",
            )

            self.assertEqual(len(store.list_messages(room_id="home")), 1)
            self.assertEqual(len(store.list_messages(room_id="office")), 1)
            self.assertEqual(store.get_audio_room(f_off), "office")

            # Deleting office deletes its audio clip while preserving home
            self.assertTrue(store.delete_room("office"))
            self.assertIsNone(store.get_room("office"))
            self.assertIsNone(store.get_audio_path(f_off))
            self.assertEqual(len(store.list_messages(room_id="home")), 1)

            with self.assertRaises(ValueError):
                store.delete_room("home")


if __name__ == "__main__":
    unittest.main()
