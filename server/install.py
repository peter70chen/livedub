"""Idempotent installer for the server Mac. Keeps existing ports, keys and paired devices.
Touches only its own root directory and its own LaunchAgent."""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import plistlib
import random
import re
import secrets
import socket
import shutil
import subprocess
import sys
from pathlib import Path

APP = "app/YTTranslateServer.app/Contents/MacOS/YTTranslateServer"
RESERVED = {8000, 8766, 18767, 8790, 5037, 5554, 5555, 51230, 51225, 51226, 5000, 7000, 3283, 49164, 48220,
            443, 8443, 8444, 8445, 8787, 8080}
DEFAULTS = {
    "name": "LiveDub",
    "label": "org.livedub.server",                   # LaunchAgent; the bundle ids are used by build_apps.sh
    "server_bundle_id": "org.livedub.server",
    "client_bundle_id": "org.livedub.LiveDub",
    "tailnet_peers": [],                             # Tailscale addresses that may connect: ytt allow <ip>
    "mt": "mt_8bit",
}


def write_private(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    tmp.replace(path)


def listening_ports() -> set[int]:
    out = subprocess.run(["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:LISTEN"], capture_output=True, text=True).stdout
    return {int(p) for p in re.findall(r":(\d+) \(LISTEN\)", out)}


def pick_port(taken: set[int]) -> int:
    """20000-39999: below the ephemeral range, so nothing grabs it after a reboot."""
    for port in random.SystemRandom().sample(range(20000, 40000), 200):
        if port in taken | RESERVED:
            continue
        with socket.socket() as s:
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    raise SystemExit("no free port")


def home_networks() -> list[str]:
    """The private networks this Mac is on now. Only devices in them may connect without Tailscale."""
    out = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True).stdout
    found = []
    for name, body in re.findall(r"^(\w+): (.*?)(?=^\w|\Z)", out, re.M | re.S):
        for ip, mask in re.findall(r"inet (\S+) netmask 0x([0-9a-f]{8})", body) if re.match(r"en\d", name) else []:
            net = ipaddress.ip_network(f"{ip}/{int(mask, 16).bit_count()}", strict=False)
            if net.is_private and not net.is_link_local and str(net) not in found:
                found.append(str(net))
    return found


def tailscale_address() -> str:
    tool = shutil.which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    try:
        out = subprocess.run([tool, "ip", "-4"], capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out[0] if out else ""


def openssl(*args: str, **kw) -> bytes:
    return subprocess.run(["/usr/bin/openssl", *args], check=True, capture_output=True, **kw).stdout


def make_identity(run: Path) -> str:
    """P-256 key + self-signed certificate. Clients pin the public key, not the certificate."""
    key, cert, p12, password = run / "server.key.pem", run / "server.cert.pem", run / "server.p12", run / "server.pass"
    if not p12.exists():
        if not key.exists():
            write_private(key, openssl("ecparam", "-genkey", "-name", "prime256v1", "-noout"))
        write_private(password, secrets.token_hex(24).encode())
        write_private(cert, openssl("req", "-new", "-x509", "-key", str(key), "-days", "3650", "-subj", "/CN=yt-translate.local"))
        write_private(p12, openssl("pkcs12", "-export", "-inkey", str(key), "-in", str(cert), "-name", "yt-translate",
                                   "-passout", f"file:{password}"))
    der = openssl("ec", "-in", str(key), "-pubout", "-outform", "DER")
    return hashlib.sha256(der[-65:]).hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser(prog="server.install")
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--lan", action="append", help="home network, e.g. 192.168.1.0/24 (default: the current ones)")
    ap.add_argument("--tailscale-host", help="this Mac's Tailscale address (default: asked from Tailscale)")
    ap.add_argument("--gateway", action="store_true", help="open the local port for invited friends and the theater")
    a = ap.parse_args()
    root = a.root.resolve()
    run = root / "run"
    for d in (run, root / "logs"):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)

    path = run / "service.json"
    config = DEFAULTS | (json.loads(path.read_text()) if path.exists() else {})
    if a.lan or "lan_cidrs" not in config:
        config["lan_cidrs"] = a.lan or home_networks()
    if a.tailscale_host is not None or "tailscale_host" not in config:
        config["tailscale_host"] = tailscale_address() if a.tailscale_host is None else a.tailscale_host
    if "ws_port" not in config:
        taken = listening_ports()
        config["ws_port"] = pick_port(taken)
        config["admin_port"] = pick_port(taken | {config["ws_port"]})
    if a.gateway and "gateway_port" not in config:
        config["gateway_port"] = pick_port(listening_ports() | {config["ws_port"], config["admin_port"]})
    write_private(path, json.dumps(config, indent=1).encode())
    if not (run / "admin.token").exists():
        write_private(run / "admin.token", secrets.token_hex(32).encode())
    key_hash = make_identity(run)
    # Public values compiled into the client's Info.plist.
    (run / "client.json").write_text(json.dumps(
        {"key_hash": key_hash, "ws_port": config["ws_port"], "tailscale_host": config["tailscale_host"]}, indent=1))

    agent = Path.home() / "Library/LaunchAgents" / f"{config['label']}.plist"
    template = (Path(__file__).parent.parent / "deploy/livedub-server.plist.in").read_text()
    plist = plistlib.loads(template.replace("__ROOT__", str(root)).replace("__LABEL__", config["label"])
                          .replace("__SERVER_BUNDLE_ID__", config["server_bundle_id"]).encode())
    agent.write_bytes(plistlib.dumps(plist))
    print(json.dumps({"ws_port": config["ws_port"], "admin_port": config["admin_port"], "key_hash": key_hash,
                      "launch_agent": str(agent), "server_app_present": (root / APP).exists()}, indent=1))


if __name__ == "__main__":
    sys.exit(main())
