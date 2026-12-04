# -*- coding: utf-8 -*-
"""生成/更新自签 TLS 证书（固定 CA + 服务端证书）

用法:
  python tools/make_tls_cert.py                      # 默认输出 certs/server.crt|key + ca.crt|key
  python tools/make_tls_cert.py --out-dir certs_alt  # 换目录
  python tools/make_tls_cert.py --force              # 强制重签服务端证书

桩端只需导入一次 ca.crt；之后 IP 变化时启动或本脚本会自动重签服务端证书。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ocpp_server.tls_cert import ensure_server_cert  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="生成/更新自签 TLS 证书")
    ap.add_argument("--out-dir", default="certs", help="输出目录（默认 certs）")
    ap.add_argument("--force", action="store_true", help="强制重签服务端证书")
    args = ap.parse_args()

    out = Path(args.out_dir)
    if not out.is_absolute():
        out = ROOT / out
    cert = out / "server.crt"
    key = out / "server.key"
    if args.force:
        cert.unlink(missing_ok=True)
        key.unlink(missing_ok=True)

    sans = ensure_server_cert(cert, key)
    print(f"服务端证书: {cert}")
    print(f"服务端私钥: {key}")
    print(f"CA 证书:   {out / 'ca.crt'}（桩端导入这个）")
    print(f"SAN: {', '.join(sans)}")


if __name__ == "__main__":
    main()
