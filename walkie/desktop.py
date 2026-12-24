"""Optional Ubuntu desktop notifications and local speaker audio playback."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path


def send_desktop_notification(title: str, body: str) -> None:
    """Display an Ubuntu desktop notification via notify-send if available."""
    if not shutil.which("notify-send"):
        return
    try:
        subprocess.Popen(
            ["notify-send", "-a", "Home Walkie-Talkie", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


class LaptopAudioBridge:
    """Plays incoming voice clips and real-time PCM streams on Ubuntu speakers."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pw_play = shutil.which("pw-play")
        self._aplay = shutil.which("aplay")
        self._player = self._pw_play or self._aplay
        self._stream_proc: subprocess.Popen[bytes] | None = None

    @property
    def available(self) -> bool:
        return bool(self._player)

    async def play_wav(self, wav_path: Path) -> None:
        if not self._player or not wav_path.is_file():
            return
        async with self._lock:
            await asyncio.to_thread(self._play_sync, wav_path)

    def _play_sync(self, wav_path: Path) -> None:
        if not self._player:
            return
        try:
            subprocess.run(
                [self._player, str(wav_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def start_stream(self, sample_rate: int = 16000) -> None:
        """Open a low-latency raw Int16 mono PCM stream to Ubuntu speakers."""
        self.end_stream()
        if not self._player:
            return
        if self._pw_play:
            cmd = [
                self._pw_play,
                "--raw",
                "--rate",
                str(sample_rate),
                "--channels",
                "1",
                "--format",
                "s16",
                "--latency",
                "50ms",
                "-",
            ]
        else:
            cmd = [
                str(self._aplay),
                "-q",
                "-t",
                "raw",
                "-f",
                "S16_LE",
                "-r",
                str(sample_rate),
                "-c",
                "1",
                "-",
            ]
        try:
            self._stream_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            self._stream_proc = None

    def write_stream_pcm(self, pcm_bytes: bytes) -> None:
        proc = self._stream_proc
        if not proc or not proc.stdin or proc.poll() is not None:
            return
        try:
            proc.stdin.write(pcm_bytes)
            proc.stdin.flush()
        except OSError:
            self.end_stream()

    def end_stream(self) -> None:
        proc = self._stream_proc
        self._stream_proc = None
        if not proc:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            proc.kill()
