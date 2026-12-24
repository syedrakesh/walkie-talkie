"""Tests for Ubuntu LaptopAudioBridge real-time PCM streaming and clip playback."""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from walkie.desktop import LaptopAudioBridge


class FakeStreamProc:
    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.stdin = io.BytesIO()
        self.terminated = False

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.terminated = True


class DesktopBridgeTests(unittest.TestCase):
    def test_realtime_pcm_stream_writes_and_closes(self) -> None:
        created: list[FakeStreamProc] = []

        def fake_popen(cmd, **kwargs):
            proc = FakeStreamProc(cmd, **kwargs)
            created.append(proc)
            return proc

        with patch("walkie.desktop.shutil.which", side_effect=lambda name: f"/usr/bin/{name}" if name == "pw-play" else None):
            bridge = LaptopAudioBridge()
            self.assertTrue(bridge.available)
            with patch("walkie.desktop.subprocess.Popen", side_effect=fake_popen):
                bridge.start_stream(sample_rate=16000)
                self.assertEqual(len(created), 1)
                self.assertIn("--raw", created[0].cmd)
                self.assertIn("16000", created[0].cmd)

                bridge.write_stream_pcm(b"\x01\x02\x03\x04")
                self.assertEqual(created[0].stdin.getvalue(), b"\x01\x02\x03\x04")

                bridge.end_stream()
                self.assertTrue(created[0].stdin.closed)


if __name__ == "__main__":
    unittest.main()
