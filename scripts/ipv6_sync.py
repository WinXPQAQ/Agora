#!/usr/bin/env python3
"""Keep Agora's Caddy public IPv6 TLS certificate and endpoint metadata in sync with ISP IPv6 prefix changes."""
from __future__ import annotations

import ipaddress
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PKI_DIR = Path("/etc/caddy/pki")
CA_CRT = PKI_DIR / "agora-root-ca.crt"
CA_KEY = PKI_DIR / "agora-root-ca.key"
SRV_CRT = PKI_DIR / "agora-ipv6.crt"
SRV_KEY = PKI_DIR / "agora-ipv6.key"
PUBLIC_CA_COPY = Path("/home/xp/ai-corp/hq/data/agora-root-ca.crt")
ENDPOINT_JSON = Path("/home/xp/ai-corp/hq/data/ipv6_endpoint.json")

AGORA_IPV6_PORT = int(os.environ.get("AGORA_IPV6_PORT", "8444"))
NTFY_IPV6_PORT = int(os.environ.get("NTFY_IPV6_PORT", "10001"))


def detect_public_ipv6() -> str:
    out = subprocess.check_output(["ip", "-6", "-j", "addr", "show", "scope", "global"], text=True)
    ifaces = json.loads(out)
    candidates: list[tuple[int, str]] = []
    for iface in ifaces:
        ifname = iface.get("ifname", "")
        if ifname.startswith(("tailscale", "docker", "br-", "veth", "lo")):
            continue
        for info in iface.get("addr_info", []):
            if info.get("family") != "inet6":
                continue
            local = info.get("local", "")
            if not local or info.get("deprecated"):
                continue
            addr = ipaddress.IPv6Address(local)
            if not addr.is_global or addr.is_private:
                continue
            # Prefer non-temporary, mngtmpaddr / stable EUI-64 address
            score = 0
            if not info.get("temporary"):
                score += 10
            if info.get("mngtmpaddr"):
                score += 5
            if info.get("preferred_life_time", 0) > 0:
                score += 2
            candidates.append((score, str(addr)))
    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def current_cert_ipv6() -> str:
    if not SRV_CRT.is_file():
        return ""
    try:
        out = subprocess.check_output(
            ["openssl", "x509", "-in", str(SRV_CRT), "-noout", "-ext", "subjectAltName"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        for part in out.replace("\n", ",").split(","):
            part = part.strip()
            if part.startswith("IP Address:"):
                raw = part.split("IP Address:", 1)[1].strip()
                try:
                    ip = ipaddress.ip_address(raw)
                    if ip.version == 6 and ip.is_global and not ip.is_private:
                        return str(ip)
                except ValueError:
                    pass
    except Exception:
        return ""
    return ""


def cert_expiring_soon(path: Path, days: int = 30) -> bool:
    if not path.is_file():
        return True
    r = subprocess.run(
        ["openssl", "x509", "-in", str(path), "-checkend", str(days * 86400)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return r.returncode != 0


def ensure_root_ca() -> None:
    PKI_DIR.mkdir(parents=True, exist_ok=True)
    if CA_CRT.is_file() and CA_KEY.is_file():
        return
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-keyout", str(CA_KEY),
            "-out", str(CA_CRT),
            "-days", "3650",
            "-subj", "/CN=Agora AI Corp Root CA/O=AI Corp",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        ],
        check=True,
    )
    os.chmod(CA_KEY, 0o600)
    os.chmod(CA_CRT, 0o644)


def sign_server_cert(ipv6: str) -> None:
    with tempfile.TemporaryDirectory() as td:
        csr = Path(td) / "srv.csr"
        ext = Path(td) / "ext.cnf"
        ext.write_text(
            "\n".join(
                [
                    "basicConstraints=CA:FALSE",
                    "keyUsage=critical,digitalSignature,keyEncipherment",
                    "extendedKeyUsage=serverAuth",
                    f"subjectAltName=IP:{ipv6},IP:::1,IP:127.0.0.1,DNS:localhost",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        subprocess.run(
            [
                "openssl", "req", "-new", "-newkey", "ec",
                "-pkeyopt", "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-keyout", str(SRV_KEY),
                "-out", str(csr),
                "-subj", f"/CN={ipv6}/O=Agora AI Corp",
            ],
            check=True,
        )
        subprocess.run(
            [
                "openssl", "x509", "-req",
                "-in", str(csr),
                "-CA", str(CA_CRT),
                "-CAkey", str(CA_KEY),
                "-CAcreateserial",
                "-out", str(SRV_CRT),
                "-days", "365",
                "-extfile", str(ext),
            ],
            check=True,
        )
    # Readable by caddy group
    subprocess.run(["chown", "root:caddy", str(SRV_CRT), str(SRV_KEY), str(CA_CRT)], check=False)
    os.chmod(SRV_KEY, 0o640)
    os.chmod(SRV_CRT, 0o644)


def write_metadata(ipv6: str) -> None:
    PUBLIC_CA_COPY.parent.mkdir(parents=True, exist_ok=True)
    if CA_CRT.is_file():
        PUBLIC_CA_COPY.write_bytes(CA_CRT.read_bytes())
        os.chmod(PUBLIC_CA_COPY, 0o644)
        subprocess.run(["chown", "xp:xp", str(PUBLIC_CA_COPY)], check=False)

    payload = {
        "ipv6": ipv6,
        "agora_url": f"https://[{ipv6}]:{AGORA_IPV6_PORT}" if ipv6 else "",
        "ntfy_url": f"https://[{ipv6}]:{NTFY_IPV6_PORT}" if ipv6 else "",
        "updated_at": time.time(),
    }
    tmp = ENDPOINT_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(ENDPOINT_JSON)
    subprocess.run(["chown", "xp:xp", str(ENDPOINT_JSON)], check=False)


def main() -> int:
    ipv6 = detect_public_ipv6()
    if not ipv6:
        print("[agora-ipv6-sync] No global public IPv6 detected.", file=sys.stderr)
        return 0

    ensure_root_ca()
    existing = current_cert_ipv6()
    need_sign = (existing != ipv6) or cert_expiring_soon(SRV_CRT) or (not SRV_KEY.is_file())
    if need_sign:
        print(f"[agora-ipv6-sync] Signing IPv6 cert for [{ipv6}] (previous: {existing or 'none'})")
        sign_server_cert(ipv6)
        # Reload caddy if active
        r = subprocess.run(["systemctl", "is-active", "caddy"], capture_output=True, text=True)
        if r.returncode == 0:
            subprocess.run(["systemctl", "reload", "caddy"], check=False)
    else:
        print(f"[agora-ipv6-sync] Cert already matches [{ipv6}].")

    write_metadata(ipv6)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
