"""生成自签证书（测试用）：python tools/make_cert.py [--out data/tls] [--host 127.0.0.1]

产出：
    server.crt / server.key   服务端证书（充电桩连 wss 时校验它）
    client.crt / client.key   客户端证书（只有启用双向 TLS 时才需要）

自签证书只适合内网测试；对外部署请用正式 CA 签发。
"""

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def _key(path: str):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with open(path, "wb") as f:
        f.write(key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption()))
    return key


def _cert(path: str, key, common_name: str, hosts: list[str], server: bool):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    san = [x509.DNSName(h) for h in hosts if not _is_ip(h)]
    san += [x509.IPAddress(__import__("ipaddress").ip_address(h)) for h in hosts if _is_ip(h)]
    now = datetime.now(timezone.utc)
    builder = (x509.CertificateBuilder()
               .subject_name(subject).issuer_name(subject)
               .public_key(key.public_key())
               .serial_number(x509.random_serial_number())
               .not_valid_before(now - timedelta(days=1))
               .not_valid_after(now + timedelta(days=825))
               .add_extension(x509.SubjectAlternativeName(san), critical=False)
               .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True))
    eku = ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH
    builder = builder.add_extension(x509.ExtendedKeyUsage([eku]), critical=False)
    cert = builder.sign(key, hashes.SHA256())
    with open(path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))


def _is_ip(host: str) -> bool:
    import ipaddress
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def make(out_dir: str, hosts: list[str], cn: str = "ocpp-test") -> dict:
    os.makedirs(out_dir, exist_ok=True)
    paths = {name: os.path.join(out_dir, name)
             for name in ("server.crt", "server.key", "client.crt", "client.key")}
    _cert(paths["server.crt"], _key(paths["server.key"]), cn, hosts, server=True)
    _cert(paths["client.crt"], _key(paths["client.key"]), cn + "-client", hosts, server=False)
    return paths


def main() -> int:
    ap = argparse.ArgumentParser(description="生成测试用自签证书")
    ap.add_argument("--out", default=os.path.join("data", "tls"))
    ap.add_argument("--host", action="append", default=None,
                    help="证书里要包含的主机名/IP，可重复；默认 127.0.0.1 + localhost")
    ap.add_argument("--cn", default="ocpp-test")
    args = ap.parse_args()
    hosts = args.host or ["127.0.0.1", "localhost"]
    paths = make(args.out, hosts, args.cn)
    for name, path in paths.items():
        print(f"{name:12s} {path}")
    print("\n启用 wss：设置环境变量后重启服务端")
    print(f'  OCPP_TLS_CERT={paths["server.crt"]}')
    print(f'  OCPP_TLS_KEY={paths["server.key"]}')
    print(f'  # 需要充电桩也出示证书时再加 OCPP_TLS_CLIENT_CA={paths["client.crt"]}')
    print("\n充电桩侧（CP Studio）：平台地址填 wss://<主机>:9000，"
          "并把 CPCLIENT_TLS_CA 指向 server.crt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
