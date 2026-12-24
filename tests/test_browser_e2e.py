"""Real browser end-to-end verification using Playwright Chromium with fake mic."""

from __future__ import annotations

import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class BrowserE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.http_port = _free_port()
        self.https_port = _free_port()
        repo_root = Path(__file__).resolve().parent.parent

        self.proc = subprocess.Popen(
            [
                sys.executable,
                "run.py",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.https_port),
                "--http-port",
                str(self.http_port),
                "--no-tailscale-port",
                "--data-dir",
                str(self.data_dir),
                "--no-notify",
            ],
            cwd=str(repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        # Wait for HTTPS port to accept connections
        deadline = time.time() + 15.0
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.https_port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.15)
        else:
            out = self.proc.stdout.read() if self.proc.stdout else ""
            raise RuntimeError(f"Server did not start in time. Output:\n{out}")

    def tearDown(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.proc.stdout:
            self.proc.stdout.close()
        self.tmp.cleanup()

    def test_ubuntu_and_iphone_ptt_voice_live_and_sms_flow(self) -> None:
        base_https = f"https://127.0.0.1:{self.https_port}"
        base_http = f"http://127.0.0.1:{self.http_port}"

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--use-fake-ui-for-media-stream",
                    "--use-fake-device-for-media-stream",
                    "--ignore-certificate-errors",
                ],
            )
            try:
                ctx_ubuntu = browser.new_context(
                    ignore_https_errors=True,
                    viewport={"width": 1280, "height": 800},
                    user_agent="Mozilla/5.0 (X11; Ubuntu; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
                )
                ctx_iphone = browser.new_context(
                    ignore_https_errors=True,
                    viewport={"width": 390, "height": 844},
                    user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1",
                )

                page_ubuntu = ctx_ubuntu.new_page()
                page_iphone = ctx_iphone.new_page()

                errors: list[str] = []
                for label, pg in (("ubuntu", page_ubuntu), ("iphone", page_iphone)):
                    pg.on("pageerror", lambda exc, l=label: errors.append(f"{l} pageerror: {exc}"))
                    pg.on(
                        "console",
                        lambda msg, l=label: errors.append(f"{l} console.error: {msg.text}")
                        if msg.type == "error"
                        else None,
                    )

                # Verify HTTP onboarding page loads cleanly
                page_iphone.goto(base_http, wait_until="domcontentloaded")
                page_iphone.wait_for_selector("text=Install iPhone Profile")

                # Open app on both Ubuntu and iPhone
                page_ubuntu.goto(base_https, wait_until="domcontentloaded")
                page_iphone.goto(base_https, wait_until="domcontentloaded")

                page_ubuntu.wait_for_function(
                    "() => document.getElementById('connStatus').textContent === 'Connected'"
                )
                page_iphone.wait_for_function(
                    "() => document.getElementById('connStatus').textContent === 'Connected'"
                )

                # Unlock audio gate on both pages when prompted
                for pg in (page_ubuntu, page_iphone):
                    if pg.locator("#audioGateModal").is_visible():
                        pg.click("#btnGateEnableAudio")
                    elif pg.locator("#audioUnlockBar").is_visible():
                        pg.click("#audioUnlockBar")
                    pg.wait_for_selector("#btnAudioEnable >> text=Audio Ready")

                # Verify both peers see each other online
                page_ubuntu.wait_for_selector("#onlineList >> text=iPhone")
                page_iphone.wait_for_selector("#onlineList >> text=Ubuntu Laptop")

                # Verify Transmission Log is closed by default on open (pure radio view)
                self.assertFalse(page_ubuntu.locator("#feedPanel").is_visible())
                self.assertFalse(page_iphone.locator("#feedPanel").is_visible())

                # Verify Mobile Number / Cellular SMS controls are removed from UI
                self.assertEqual(page_ubuntu.locator("#sendSmsBtn").count(), 0)
                self.assertEqual(page_ubuntu.locator("#setSmsProvider").count(), 0)
                self.assertEqual(page_ubuntu.locator("#setSmsTo").count(), 0)

                # Open Transmission Log via toggle button and test Wi-Fi text chat
                page_ubuntu.click("#btnToggleLog")
                page_iphone.click("#btnToggleLog")
                page_ubuntu.wait_for_selector("#feedPanel", state="visible")
                page_iphone.wait_for_selector("#feedPanel", state="visible")

                # 1. Send Wi-Fi text from Ubuntu -> received on iPhone
                page_ubuntu.fill("#textInput", "Coffee is ready!")
                page_ubuntu.click("#sendWifiBtn")
                page_iphone.wait_for_selector(".msg-text >> text=Coffee is ready!")

                # 2. Send Wi-Fi text from iPhone -> received on Ubuntu
                page_iphone.fill("#textInput", "On my way down")
                page_iphone.click("#sendWifiBtn")
                page_ubuntu.wait_for_selector(".msg-text >> text=On my way down")

                # Close log on Ubuntu and verify pure radio mode returns
                page_ubuntu.click("#btnCloseLog")
                self.assertFalse(page_ubuntu.locator("#feedPanel").is_visible())

                # Verify Live Stream PTT is active by default on load
                self.assertIn("active", page_ubuntu.locator("#modeLiveBtn").get_attribute("class") or "")

                # 3. Default Live Stream PTT mode on Ubuntu -> real-time Web Audio playback on iPhone BEFORE release
                ptt_box = page_ubuntu.locator("#pttBtn").bounding_box()
                assert ptt_box is not None
                cx = ptt_box["x"] + ptt_box["width"] / 2
                cy = ptt_box["y"] + ptt_box["height"] / 2
                before_starts = page_iphone.evaluate(
                    "() => (window.__walkieStats && window.__walkieStats.liveFramesPlayed) || 0"
                )
                page_ubuntu.mouse.move(cx, cy)
                page_ubuntu.mouse.down()
                page_ubuntu.wait_for_selector("#pttLabel >> text=LIVE ON AIR")
                page_iphone.wait_for_selector("#channelStateText >> text=PLAYING LIVE: Ubuntu Laptop")
                # Wait until iPhone has actually fed live PCM frames into the player worklet while Ubuntu holds PTT
                page_iphone.wait_for_function(
                    "(prev) => ((window.__walkieStats && window.__walkieStats.liveFramesPlayed) || 0) > prev + 1",
                    arg=before_starts,
                )
                page_ubuntu.mouse.up()

                page_iphone.wait_for_selector("#channelStateText >> text=Channel Clear")
                page_iphone.wait_for_selector(".msg >> text=Live PTT transmission")

                # 3b. Bidirectional Live Stream PTT from iPhone -> real-time playback on Ubuntu
                #     Verifies iOS capture path (ScriptProcessor + dedupe + single AudioContext) works cleanly after receiving audio
                iphone_ptt_box = page_iphone.locator("#pttBtn").bounding_box()
                assert iphone_ptt_box is not None
                ix = iphone_ptt_box["x"] + iphone_ptt_box["width"] / 2
                iy = iphone_ptt_box["y"] + iphone_ptt_box["height"] / 2
                before_ubuntu_frames = page_ubuntu.evaluate(
                    "() => (window.__walkieStats && window.__walkieStats.liveFramesPlayed) || 0"
                )
                page_iphone.mouse.move(ix, iy)
                page_iphone.mouse.down()
                page_iphone.wait_for_selector("#pttLabel >> text=LIVE ON AIR")
                page_ubuntu.wait_for_selector("#channelStateText >> text=PLAYING LIVE: iPhone")
                page_ubuntu.wait_for_function(
                    "(prev) => ((window.__walkieStats && window.__walkieStats.liveFramesPlayed) || 0) > prev + 1",
                    arg=before_ubuntu_frames,
                )
                page_iphone.mouse.up()
                page_ubuntu.wait_for_selector("#channelStateText >> text=Channel Clear")

                # 4. Switch to Voice Clip mode on Ubuntu -> record -> auto-play & custom replay player on iPhone
                page_ubuntu.click("#modeClipBtn")
                page_ubuntu.mouse.move(cx, cy)
                page_ubuntu.mouse.down()
                page_ubuntu.wait_for_selector("#pttLabel >> text=RECORDING CLIP")
                page_ubuntu.wait_for_timeout(650)
                page_ubuntu.mouse.up()

                page_iphone.wait_for_selector(".msg .clip-player")
                clip_player = page_iphone.locator(".msg .clip-player").last
                audio_src = clip_player.get_attribute("data-audio-url")
                assert audio_src and audio_src.startswith("/api/audio/")
                audio_status = page_iphone.evaluate(
                    "async (u) => (await fetch(u)).status", audio_src
                )
                self.assertEqual(audio_status, 200)
                # Tap custom replay button -> verify it decodes and enters playing state cleanly
                clip_player.locator(".clip-play-btn").click()
                page_iphone.wait_for_selector(".msg .clip-play-btn.playing")

                # 5. Settings update propagates live across peers
                page_ubuntu.click("#btnSettings")
                page_ubuntu.fill("#setRoomName", "Rakesh Family Radio")
                page_ubuntu.click("#settingsForm button[type='submit']")
                page_iphone.wait_for_function(
                    "() => document.getElementById('roomTitle').textContent === 'Rakesh Family Radio'"
                )

                # 6. Multi-room creation with separate PIN + room isolation
                page_ubuntu.click("#btnRooms")
                page_ubuntu.wait_for_selector("#roomsModal", state="visible")
                page_ubuntu.fill("#newRoomName", "Office")
                page_ubuntu.fill("#newRoomPin", "7777")
                page_ubuntu.click("#btnCreateRoom")
                page_ubuntu.wait_for_function(
                    "() => document.getElementById('roomTitle').textContent === 'Office'"
                )
                self.assertTrue(page_ubuntu.locator("#roomLockBadge").is_visible())

                # Verify no unexpected errors up through room creation
                self.assertEqual(errors, [], f"Unexpected browser console/page errors: {errors}")

                # iPhone opens ?room=office -> gets PIN prompt -> wrong PIN fails (expected 403) -> 7777 unlocks
                page_iphone.goto(f"{base_https}/?room=office", wait_until="domcontentloaded")
                page_iphone.wait_for_selector("#pinModal", state="visible")
                page_iphone.fill("#pinInput", "0000")
                page_iphone.click("#pinForm button[type='submit']")
                page_iphone.wait_for_selector("#pinError >> text=Incorrect PIN")
                errors = [e for e in errors if "status of 403" not in e]

                page_iphone.fill("#pinInput", "7777")
                page_iphone.click("#pinForm button[type='submit']")
                page_iphone.wait_for_function(
                    "() => document.getElementById('connStatus').textContent === 'Connected' && document.getElementById('roomTitle').textContent === 'Office'"
                )

                # Verify 3rd concurrent user can join the PIN-protected room at the same time
                ctx_guest = browser.new_context(
                    ignore_https_errors=True,
                    viewport={"width": 390, "height": 844},
                    user_agent="Mozilla/5.0 (Android 14; Mobile) AppleWebKit/537.36 Chrome/121.0.0.0 Mobile Safari/537.36",
                )
                page_guest = ctx_guest.new_page()
                page_guest.on("pageerror", lambda exc: errors.append(f"guest pageerror: {exc}"))
                page_guest.goto(f"{base_https}/?room=office", wait_until="domcontentloaded")
                page_guest.wait_for_selector("#pinModal", state="visible")
                page_guest.fill("#pinInput", "7777")
                page_guest.click("#pinForm button[type='submit']")
                page_guest.wait_for_function(
                    "() => document.getElementById('connStatus').textContent === 'Connected' && document.getElementById('roomTitle').textContent === 'Office'"
                )
                if page_guest.locator("#audioGateModal").is_visible():
                    page_guest.click("#btnGateEnableAudio")
                page_guest.wait_for_selector("#onlineList >> text=Ubuntu Laptop")
                page_guest.wait_for_selector("#onlineList >> text=iPhone")

                # Send message in Office -> visible on all 3 peers, NOT leaked to Home
                if page_iphone.locator("#audioGateModal").is_visible():
                    page_iphone.click("#btnGateEnableAudio")
                page_ubuntu.click("#btnToggleLog")
                page_ubuntu.fill("#textInput", "Secret Office Note")
                page_ubuntu.click("#sendWifiBtn")
                page_iphone.click("#btnToggleLog")
                page_guest.click("#btnToggleLog")
                page_iphone.wait_for_selector(".msg-text >> text=Secret Office Note")
                page_guest.wait_for_selector(".msg-text >> text=Secret Office Note")
                ctx_guest.close()

                # Switch Ubuntu back to Home -> Office note is not in Home timeline
                page_ubuntu.click("#btnRooms")
                page_ubuntu.locator(".room-item", has_text="Rakesh Family Radio").locator("button", has_text="Join").click()
                page_ubuntu.wait_for_function(
                    "() => document.getElementById('roomTitle').textContent === 'Rakesh Family Radio'"
                )
                self.assertEqual(
                    page_ubuntu.locator(".msg-text", has_text="Secret Office Note").count(), 0
                )

                self.assertEqual(errors, [], f"Unexpected browser console/page errors: {errors}")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
