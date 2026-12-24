#!/usr/bin/env python3
"""Entry point to start the Home Walkie-Talkie server."""

from __future__ import annotations

import argparse
import os
import signal
from pathlib import Path

import tornado.ioloop

from walkie.certs import ensure_tls_certificates
from walkie.config import load_config
from walkie.desktop import LaptopAudioBridge
from walkie.icons import ensure_pwa_icons
from walkie.server import WalkieHub, build_ssl_context, create_applications
from walkie.sms import SmsGateway
from walkie.storage import MessageStore


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Personal Home Wi-Fi Walkie-Talkie (Ubuntu + iPhone)"
    )
    parser.add_argument("--host", default=None, help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="HTTPS app port (default: 8443)")
    parser.add_argument(
        "--http-port",
        type=int,
        default=None,
        help="HTTP iPhone cert setup port (default: 8000)",
    )
    parser.add_argument(
        "--tailscale-port",
        type=int,
        default=None,
        help="Loopback HTTP app port for `tailscale serve` (default: 8989, 0 to disable)",
    )
    parser.add_argument(
        "--no-tailscale-port",
        action="store_true",
        help="Disable the 127.0.0.1 loopback listener for Tailscale Serve",
    )
    parser.add_argument("--data-dir", default="data", help="Data & certs directory")
    parser.add_argument("--pin", default=None, help="Optional room PIN code")
    parser.add_argument(
        "--laptop-speaker",
        action="store_true",
        default=None,
        help="Play incoming voice directly on Ubuntu speakers when no local browser tab has audio unlocked",
    )
    parser.add_argument(
        "--no-laptop-speaker",
        action="store_true",
        help="Disable direct Ubuntu speaker playback (only play inside browser tabs)",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Disable Ubuntu desktop notifications (notify-send)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    base_dir = Path(__file__).resolve().parent
    config = load_config(data_dir=Path(args.data_dir))

    if args.host is not None:
        config.host = args.host
    if args.port is not None:
        config.https_port = args.port
    if args.http_port is not None:
        config.http_port = args.http_port
    if args.tailscale_port is not None:
        config.tailscale_port = args.tailscale_port
    if args.no_tailscale_port:
        config.tailscale_port = 0
    if args.pin is not None:
        config.pin_code = args.pin
    if args.laptop_speaker:
        config.laptop_speaker = True
    if args.no_laptop_speaker:
        config.laptop_speaker = False
    if args.no_notify:
        config.laptop_notify = False

    config.ensure_dirs()

    static_dir = base_dir / "walkie" / "static"
    icons_dir = config.data_path / "icons"
    ensure_pwa_icons(icons_dir)

    server_crt, server_key, ca_crt = ensure_tls_certificates(config.certs_path)
    store = MessageStore(
        db_path=config.db_path,
        audio_dir=config.audio_path,
        max_clips=config.max_saved_clips,
    )
    force_default_pin = bool(args.pin is not None or os.environ.get("WALKIE_PIN"))
    hub = WalkieHub(
        config=config,
        store=store,
        sms_gateway=SmsGateway(config),
        audio_bridge=LaptopAudioBridge(),
        ca_cert_path=ca_crt,
        static_dir=static_dir,
        icons_dir=icons_dir,
        force_default_pin=force_default_pin,
    )

    http_app, https_app = create_applications(hub)
    ssl_ctx = build_ssl_context(server_crt, server_key)

    http_app.listen(config.http_port, address=config.host)
    https_app.listen(config.https_port, address=config.host, ssl_options=ssl_ctx)
    if config.tailscale_port > 0:
        https_app.listen(config.tailscale_port, address="127.0.0.1")

    io_loop = tornado.ioloop.IOLoop.current()
    watchdog = tornado.ioloop.PeriodicCallback(hub.check_live_timeout, 1500)
    watchdog.start()

    def _graceful_stop(*_args: object) -> None:
        hub.audio_bridge.end_stream()
        io_loop.add_callback_from_signal(io_loop.stop)

    signal.signal(signal.SIGTERM, _graceful_stop)

    urls = hub.get_lan_urls()
    print("=" * 64)
    print(f"  {config.room_name} is running!")
    print("=" * 64)
    print("  Ubuntu (Local Browser):")
    print(f"    https://localhost:{config.https_port}")
    print("\n  iPhone First-Time Setup (Home Wi-Fi HTTPS cert):")
    for u in urls["http_setup"]:
        print(f"    {u}")
    print("\n  iPhone App on Home Wi-Fi:")
    for u in urls["https"]:
        print(f"    {u}")
    if config.tailscale_port > 0:
        print(f"\n  Tailscale Loopback Proxy: http://127.0.0.1:{config.tailscale_port}")
        if urls["tailscale"]:
            for u in urls["tailscale"]:
                print(f"  Tailscale HTTPS (works anywhere, no CA install needed):\n    {u}")
        else:
            print("    Run once: sudo tailscale serve --bg http://127.0.0.1:" + str(config.tailscale_port))
    print("=" * 64)
    if config.pin_code:
        print("  Room PIN protection: ENABLED")
    else:
        print("  Room PIN protection: OFF (enable anytime in Settings or --pin)")
    print("  Press Ctrl+C to stop.\n")

    try:
        io_loop.start()
    except KeyboardInterrupt:
        hub.audio_bridge.end_stream()
        print("\nShutting down Walkie-Talkie server...")


if __name__ == "__main__":
    main()
