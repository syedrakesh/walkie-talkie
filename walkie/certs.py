"""Self-contained Local CA and SAN TLS certificate generation for Ubuntu + iOS Safari."""

from __future__ import annotations

import base64
import datetime
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import uuid
import xml.sax.saxutils as xml_escape
from pathlib import Path
from typing import Iterable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


# Apple iOS rejects leaf certificates valid for more than 825 days.
LEAF_CERT_DAYS = 730
CA_CERT_DAYS = 3650


def detect_local_ips() -> list[str]:
    """Return unique non-loopback IPv4 addresses on this machine plus 127.0.0.1."""
    ips: set[str] = {"127.0.0.1"}

    # Primary outbound interface IP (does not send packets over UDP connect)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass

    # Query hostname -I on Linux for any additional LAN/Wi-Fi interfaces
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=2).strip()
        for token in out.split():
            try:
                addr = ipaddress.ip_address(token)
                if addr.version == 4 and not addr.is_loopback:
                    ips.add(str(addr))
            except ValueError:
                continue
    except (OSError, subprocess.SubprocessError):
        pass

    return sorted(ips)


def detect_all_local_ips() -> set[str]:
    """Return all local IPv4 and IPv6 addresses on this machine (including loopbacks)."""
    ips: set[str] = set(detect_local_ips()) | {"::1"}
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=2).strip()
        for token in out.split():
            try:
                addr = ipaddress.ip_address(token.split("%")[0])
                ips.add(str(addr))
            except ValueError:
                continue
    except (OSError, subprocess.SubprocessError):
        pass
    return ips


def detect_tailscale_dns() -> str | None:
    """Return this machine's MagicDNS hostname (e.g. host.tailnet.ts.net) if Tailscale is running."""
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        return None
    try:
        raw = subprocess.check_output(
            [ts_bin, "status", "--json"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        data = json.loads(raw)
        if data.get("BackendState") != "Running":
            return None
        dns_name = str(data.get("Self", {}).get("DNSName") or "").rstrip(".")
        return dns_name or None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def detect_local_hostnames() -> list[str]:
    """Return localhost plus system hostname and mDNS .local domain."""
    names: set[str] = {"localhost"}
    hostname = socket.gethostname().strip()
    if hostname:
        short = hostname.split(".")[0]
        names.add(short)
        names.add(f"{short}.local")
        names.add(short.lower())
        names.add(f"{short.lower()}.local")
        names.add(hostname)
    return sorted(names)


def _generate_rsa_key(bits: int = 2048) -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=bits)


def _write_key(path: Path, key: rsa.RSAPrivateKey) -> None:
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path.write_bytes(pem)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _write_cert(path: Path, cert: x509.Certificate) -> None:
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def _ensure_root_ca(certs_dir: Path) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
    ca_key_path = certs_dir / "ca.key"
    ca_crt_path = certs_dir / "ca.crt"

    if ca_key_path.exists() and ca_crt_path.exists():
        key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
        cert = x509.load_pem_x509_certificate(ca_crt_path.read_bytes())
        if isinstance(key, rsa.RSAPrivateKey):
            return key, cert

    key = _generate_rsa_key(2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Home Walkie-Talkie"),
            x509.NameAttribute(NameOID.COMMON_NAME, "Home Walkie-Talkie Local CA"),
        ]
    )

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=CA_CERT_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )

    _write_key(ca_key_path, key)
    _write_cert(ca_crt_path, cert)
    return key, cert


def _leaf_matches_sans(
    cert: x509.Certificate,
    expected_ips: Iterable[str],
    expected_dns: Iterable[str],
) -> bool:
    now = datetime.datetime.now(datetime.timezone.utc)
    if cert.not_valid_after_utc - now < datetime.timedelta(days=30):
        return False

    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return False

    cert_ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    cert_dns = set(san.get_values_for_type(x509.DNSName))

    return set(expected_ips).issubset(cert_ips) and set(expected_dns).issubset(cert_dns)


def ensure_tls_certificates(
    certs_dir: Path,
    extra_ips: Iterable[str] = (),
    extra_dns: Iterable[str] = (),
) -> tuple[Path, Path, Path]:
    """Ensure Root CA and SAN server certificate exist and include current local IPs/hostnames.

    Returns (server_cert_path, server_key_path, ca_cert_path).
    """
    certs_dir.mkdir(parents=True, exist_ok=True)
    ca_key, ca_cert = _ensure_root_ca(certs_dir)

    ips = sorted(set(detect_local_ips()) | {ip for ip in extra_ips if ip})
    dns_names = sorted(set(detect_local_hostnames()) | {d for d in extra_dns if d})

    server_key_path = certs_dir / "server.key"
    server_crt_path = certs_dir / "server.crt"
    ca_crt_path = certs_dir / "ca.crt"

    if server_key_path.exists() and server_crt_path.exists():
        try:
            existing_cert = x509.load_pem_x509_certificate(server_crt_path.read_bytes())
            if _leaf_matches_sans(existing_cert, ips, dns_names):
                return server_crt_path, server_key_path, ca_crt_path
        except ValueError:
            pass

    server_key = _generate_rsa_key(2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    primary_cn = dns_names[0] if dns_names else "localhost"

    san_entries: list[x509.GeneralName] = [x509.DNSName(name) for name in dns_names]
    for ip_str in ips:
        san_entries.append(x509.IPAddress(ipaddress.ip_address(ip_str)))

    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Home Walkie-Talkie"),
            x509.NameAttribute(NameOID.COMMON_NAME, primary_cn),
        ]
    )

    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=LEAF_CERT_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
    )

    server_cert = builder.sign(ca_key, hashes.SHA256())
    _write_key(server_key_path, server_key)
    _write_cert(server_crt_path, server_cert)
    return server_crt_path, server_key_path, ca_crt_path


def get_ca_der_bytes(ca_cert_path: Path) -> bytes:
    """Return DER-encoded bytes for the Root CA (for .cer download on iOS)."""
    cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
    return cert.public_bytes(serialization.Encoding.DER)


def build_apple_mobileconfig(ca_cert_path: Path, display_name: str = "Home Walkie-Talkie CA") -> bytes:
    """Build an Apple iOS .mobileconfig profile wrapping the Local Root CA."""
    der_b64 = base64.b64encode(get_ca_der_bytes(ca_cert_path)).decode("ascii")
    # Deterministic UUIDs derived from CA fingerprint so reinstalling updates cleanly
    ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
    fp = ca_cert.fingerprint(hashes.SHA256())
    root_uuid = str(uuid.UUID(bytes=fp[:16])).upper()
    cert_uuid = str(uuid.UUID(bytes=fp[16:32])).upper()
    safe_name = xml_escape.escape(display_name)

    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>PayloadContent</key>
    <array>
        <dict>
            <key>PayloadCertificateFileName</key>
            <string>home-walkie-ca.cer</string>
            <key>PayloadContent</key>
            <data>
            {der_b64}
            </data>
            <key>PayloadDescription</key>
            <string>Allows Safari on iPhone to use the microphone over local HTTPS.</string>
            <key>PayloadDisplayName</key>
            <string>{safe_name}</string>
            <key>PayloadIdentifier</key>
            <string>local.walkietalkie.ca.{cert_uuid}</string>
            <key>PayloadType</key>
            <string>com.apple.security.root</string>
            <key>PayloadUUID</key>
            <string>{cert_uuid}</string>
            <key>PayloadVersion</key>
            <integer>1</integer>
        </dict>
    </array>
    <key>PayloadDescription</key>
    <string>Local HTTPS Root Certificate for Home Walkie-Talkie on Wi-Fi.</string>
    <key>PayloadDisplayName</key>
    <string>{safe_name}</string>
    <key>PayloadIdentifier</key>
    <string>local.walkietalkie.profile.{root_uuid}</string>
    <key>PayloadOrganization</key>
    <string>Home Walkie-Talkie</string>
    <key>PayloadRemovalDisallowed</key>
    <false/>
    <key>PayloadType</key>
    <string>Configuration</string>
    <key>PayloadUUID</key>
    <string>{root_uuid}</string>
    <key>PayloadVersion</key>
    <integer>1</integer>
</dict>
</plist>
"""
    return plist.encode("utf-8")
