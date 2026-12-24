"""Tests for Local CA, iOS-compliant SAN leaf cert, and .mobileconfig generation."""

from __future__ import annotations

import base64
import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID

from walkie.certs import (
    build_apple_mobileconfig,
    detect_all_local_ips,
    detect_tailscale_dns,
    ensure_tls_certificates,
    get_ca_der_bytes,
)


class CertsTests(unittest.TestCase):
    def test_generates_ios_compliant_ca_and_leaf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            certs_dir = Path(tmp) / "certs"
            server_crt, server_key, ca_crt = ensure_tls_certificates(
                certs_dir, extra_ips=["192.168.50.10"], extra_dns=["walkie.local"]
            )
            self.assertTrue(server_crt.is_file())
            self.assertTrue(server_key.is_file())
            self.assertTrue(ca_crt.is_file())

            ca_obj = x509.load_pem_x509_certificate(ca_crt.read_bytes())
            bc = ca_obj.extensions.get_extension_for_class(x509.BasicConstraints).value
            self.assertTrue(bc.ca)

            leaf_obj = x509.load_pem_x509_certificate(server_crt.read_bytes())
            leaf_bc = leaf_obj.extensions.get_extension_for_class(x509.BasicConstraints).value
            self.assertFalse(leaf_bc.ca)

            eku = leaf_obj.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
            self.assertIn(ExtendedKeyUsageOID.SERVER_AUTH, list(eku))

            # Apple requirement: leaf validity <= 825 days
            validity_days = (leaf_obj.not_valid_after_utc - leaf_obj.not_valid_before_utc).days
            self.assertLessEqual(validity_days, 825)

            san = leaf_obj.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
            dns = set(san.get_values_for_type(x509.DNSName))
            self.assertIn("127.0.0.1", ips)
            self.assertIn("192.168.50.10", ips)
            self.assertIn("localhost", dns)
            self.assertIn("walkie.local", dns)

            # Adding a new IP regenerates leaf cert while keeping the exact same CA cert
            ca_serial = ca_obj.serial_number
            leaf_serial = leaf_obj.serial_number
            ensure_tls_certificates(certs_dir, extra_ips=["192.168.50.10", "10.0.0.42"])
            ca_obj2 = x509.load_pem_x509_certificate(ca_crt.read_bytes())
            leaf_obj2 = x509.load_pem_x509_certificate(server_crt.read_bytes())
            self.assertEqual(ca_obj2.serial_number, ca_serial)
            self.assertNotEqual(leaf_obj2.serial_number, leaf_serial)

    def test_mobileconfig_wraps_ca_der(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            certs_dir = Path(tmp) / "certs"
            _, _, ca_crt = ensure_tls_certificates(certs_dir)
            der = get_ca_der_bytes(ca_crt)
            mc_bytes = build_apple_mobileconfig(ca_crt, display_name="Test Home CA")
            plist = plistlib.loads(mc_bytes)
            self.assertEqual(plist["PayloadType"], "Configuration")
            self.assertEqual(plist["PayloadDisplayName"], "Test Home CA")
            payload = plist["PayloadContent"][0]
            self.assertEqual(payload["PayloadType"], "com.apple.security.root")
            self.assertEqual(payload["PayloadContent"], der)
            self.assertEqual(base64.b64encode(payload["PayloadContent"]), base64.b64encode(der))

    def test_detect_all_local_ips_includes_ipv4_and_ipv6_loopback(self) -> None:
        ips = detect_all_local_ips()
        self.assertIn("127.0.0.1", ips)
        self.assertIn("::1", ips)

    def test_detect_tailscale_dns_parses_running_status_and_handles_missing(self) -> None:
        with patch("walkie.certs.shutil.which", return_value=None):
            self.assertIsNone(detect_tailscale_dns())

        fake_status = json.dumps(
            {
                "BackendState": "Running",
                "Self": {"DNSName": "ubuntu-walkie.tail1234.ts.net."},
            }
        )
        with (
            patch("walkie.certs.shutil.which", return_value="/usr/bin/tailscale"),
            patch("walkie.certs.subprocess.check_output", return_value=fake_status),
        ):
            self.assertEqual(detect_tailscale_dns(), "ubuntu-walkie.tail1234.ts.net")

        stopped_status = json.dumps({"BackendState": "Stopped", "Self": {"DNSName": "x.ts.net."}})
        with (
            patch("walkie.certs.shutil.which", return_value="/usr/bin/tailscale"),
            patch("walkie.certs.subprocess.check_output", return_value=stopped_status),
        ):
            self.assertIsNone(detect_tailscale_dns())


if __name__ == "__main__":
    unittest.main()
