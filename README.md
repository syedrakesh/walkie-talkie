# Home Walkie-Talkie (Ubuntu + iPhone)

A self-hosted, local Wi-Fi **Walkie-Talkie** and instant messaging app designed for an **Ubuntu laptop** and an **iPhone**—no Mac, Xcode, or Apple Developer account required.

## Features
- **Two Voice Modes:**
  - **Live Stream PTT (`Hold Live PTT`, Default):** Real-time WebSocket PCM streaming (~32 ms chunks) with Roger Beeps and optional saving into replayable history.
  - **Voice Clip PTT (`Hold to Talk`):** Records universal 16 kHz WAV audio, auto-plays incoming clips on connected devices, and stores replayable history in SQLite.
- **In-House Wi-Fi Messaging:** Instant messaging over local WebSockets with quick-tap home phrases (`Come here please`, `Dinner is ready!`, etc.) inside the toggleable **💬 Log** drawer.
- **Zero-Hassle iPhone HTTPS Onboarding:**
  - **Home Wi-Fi:** Automatically generates a local Root CA + SAN TLS certificate (with your laptop's LAN IP and `.local` hostname, <= 825-day leaf validity for iOS) and serves an Apple `.mobileconfig` installer over HTTP `:8000` so Safari allows microphone access on `:8443`.
  - **Anywhere via Tailscale (Optional):** Built-in `127.0.0.1:8989` loopback listener for `tailscale serve`, giving you a real trusted `https://<laptop>.ts.net` URL with zero CA certificate installation on iPhone.
- **Ubuntu Extras:** Hold **Spacebar** in the desktop browser for Push-to-Talk, `notify-send` desktop alerts, optional `--laptop-speaker` playback, and `systemd --user` auto-start support.

## Quick Start (Ubuntu)

1. Start the server manually:
   ```bash
   python3 run.py
   ```
   Optional flags:
   - `--port 8443` (HTTPS app port)
   - `--http-port 8000` (HTTP iPhone certificate setup port)
   - `--tailscale-port 8989` (loopback HTTP port for `tailscale serve`, `0` or `--no-tailscale-port` to disable)
   - `--pin 1234` (protect the room with a PIN)
   - `--laptop-speaker` (also play incoming voice directly on Ubuntu speakers via `pw-play`/`aplay` when no local Ubuntu browser tab has audio unlocked)
   - `--no-notify` (disable `notify-send` desktop alerts)

2. If Ubuntu's firewall (`ufw`) is enabled, allow both LAN ports:
   ```bash
   sudo ufw allow 8000/tcp
   sudo ufw allow 8443/tcp
   ```

## Auto-Start on Ubuntu (`systemd --user`)

1. Install and enable the background service:
   ```bash
   bash scripts/setup-autostart.sh
   ```
2. Stop any manually running `python3 run.py` (`Ctrl+C`), then start the service:
   ```bash
   systemctl --user start walkie-talkie
   systemctl --user status walkie-talkie
   ```
3. *(Optional)* Keep it running at boot even before logging into Ubuntu desktop:
   ```bash
   sudo loginctl enable-linger "$USER"
   ```

## Use Anywhere with Tailscale (Free + Automatic Trusted HTTPS)

1. Install and sign in to Tailscale on Ubuntu:
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```
2. Enable HTTPS proxy to the Walkie-Talkie loopback port (`127.0.0.1:8989`):
   ```bash
   sudo tailscale serve --bg http://127.0.0.1:8989
   ```
   *(If Tailscale prompts to enable HTTPS/MagicDNS for your tailnet, follow the one-click link it prints.)*
3. Install the **Tailscale** app on your iPhone, sign in with the same account, and open the `https://<your-laptop>.<tailnet>.ts.net` URL shown by `tailscale serve status` (or in the app's 📱 setup modal).
4. **Recommended:** Set a Room PIN (`--pin` or inside ⚙️ Settings) whenever your tailnet URL is active.

## One-Time Home Wi-Fi iPhone Setup (without Tailscale)

On your iPhone (connected to the same home Wi-Fi):
1. Open Safari and visit the **iPhone First-Time Setup** URL printed by `run.py` (e.g., `http://<your-laptop-ip>:8000`).
2. Tap **Install iPhone Profile** and tap **Allow**.
3. Open **Settings → General → VPN & Device Management** and install **Home Walkie-Talkie CA**.
4. Open **Settings → General → About → Certificate Trust Settings** and switch **ON** full trust for **Home Walkie-Talkie CA**.
5. Open `https://<your-laptop-ip>:8443` (or `https://<hostname>.local:8443`) and tap **Share → Add to Home Screen**.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
