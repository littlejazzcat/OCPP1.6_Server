# -*- coding: utf-8 -*-
"""自签 TLS 证书管理（实验室用）

策略：固定 CA + 按需重签服务端证书
- certs/ca.crt / ca.key：首次生成后长期复用，桩端只需导入这一次
- certs/server.crt / server.key：每次启动检查 SAN 是否覆盖本机当前地址，缺了就重签
"""

from __future__ import annotations

import ipaddress
import logging
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

logger = logging.getLogger("ocpp_server")

CA_CN = "OCPP Local Test CA"
SERVER_CN = "ocpp-local"


def local_sans() -> list[str]:
    """本机当前应出现在 SAN 里的地址"""
    sans: set[str] = {"DNS:localhost", "IP:127.0.0.1", "IP:::1"}
    try:
        host = socket.gethostname()
        if host:
            sans.add(f"DNS:{host}")
    except Exception:
        pass

    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ip = info[4][0]
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if addr.version == 4:
                ips.add(str(addr))
    except Exception:
        pass
    # UDP connect 不发包，只为拿到默认路由的出口 IP
    for probe in ("8.8.8.8", "223.5.5.5"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((probe, 80))
            ips.add(s.getsockname()[0])
            s.close()
        except Exception:
            pass
    sans |= {f"IP:{ip}" for ip in ips}
    return sorted(sans)


def _parse_san(text: str) -> x509.GeneralName:
    item = text.strip()
    if item.upper().startswith("IP:"):
        return x509.IPAddress(ipaddress.ip_address(item[3:]))
    if item.upper().startswith("DNS:"):
        return x509.DNSName(item[4:])
    try:
        return x509.IPAddress(ipaddress.ip_address(item))
    except ValueError:
        return x509.DNSName(item)


def _san_key(gn: x509.GeneralName) -> str:
    if isinstance(gn, x509.IPAddress):
        return f"IP:{gn.value}"
    return f"DNS:{gn.value}"


def _load_cert(path: Path) -> x509.Certificate | None:
    try:
        return x509.load_pem_x509_certificate(path.read_bytes())
    except Exception:
        return None


def _load_key(path: Path):
    try:
        return serialization.load_pem_private_key(path.read_bytes(), password=None)
    except Exception:
        return None


def _write_key(path: Path, key) -> None:
    path.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ))


def ensure_ca(ca_crt: Path, ca_key: Path):
    """取或创建固定 CA，返回 (cert, key)"""
    cert, key = _load_cert(ca_crt), _load_key(ca_key)
    if cert is not None and key is not None:
        return cert, key

    logger.info("生成自签 CA: %s", ca_crt)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_CN)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True,
            crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
        .sign(key, hashes.SHA256())
    )
    ca_crt.parent.mkdir(parents=True, exist_ok=True)
    ca_crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    _write_key(ca_key, key)
    return cert, key


def _server_cert_ok(cert: x509.Certificate | None, desired: set[str]) -> bool:
    if cert is None:
        return False
    try:
        now = datetime.now(timezone.utc)
        if cert.not_valid_after_utc - now < timedelta(days=7):
            return False
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except Exception:
        return False
    have = {_san_key(g) for g in san}
    return desired.issubset(have)


def ensure_server_cert(cert_path: Path, key_path: Path) -> list[str]:
    """确保服务端证书存在且 SAN 覆盖本机地址；返回最终 SAN 列表"""
    ca_crt_path = cert_path.parent / "ca.crt"
    ca_key_path = cert_path.parent / "ca.key"
    ca_cert, ca_key = ensure_ca(ca_crt_path, ca_key_path)

    desired = set(local_sans())
    cert_path.parent.mkdir(parents=True, exist_ok=True)

    cert = _load_cert(cert_path)
    key = _load_key(key_path)
    if cert is not None and key is not None and _server_cert_ok(cert, desired):
        logger.info("服务端证书 SAN 已覆盖本机地址: %s", ", ".join(sorted(desired)))
        return sorted(desired)

    logger.info("重签服务端证书（SAN: %s）", ", ".join(sorted(desired)))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, SERVER_CN)])
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=825))
        .add_extension(
            x509.SubjectAlternativeName([_parse_san(s) for s in sorted(desired)]),
            critical=False,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                       critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=True,
            data_encipherment=False, key_agreement=False, key_cert_sign=False,
            crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
                       critical=False)
    )
    signed = builder.sign(ca_key, hashes.SHA256())
    cert_path.write_bytes(signed.public_bytes(serialization.Encoding.PEM))
    _write_key(key_path, key)
    return sorted(desired)
