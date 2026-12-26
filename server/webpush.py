"""Web Push for the theater: tells a phone that the video it has shared is being prepared.

The keys and subscriptions are in run/. A subscription names an address that this server will send to, and whoever
is invited may register one, so only the push services of the browser makers are accepted."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from urllib.parse import urlsplit

from .install import write_private

SERVICES = ("fcm.googleapis.com", "updates.push.services.mozilla.com")
SERVICE_SUFFIXES = (".push.apple.com", ".notify.windows.com")
PER_DEVICE, KEEP = 3, 600            # seconds a push service holds a message for a phone that is away
CONTACT = "mailto:livedub@example.com"       # sent with every push: it must not say whose server this is


def _bytes(text: object) -> bytes:
    text = str(text)
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def subscription(body: dict) -> dict:
    """What a browser's PushSubscription.toJSON() gives, checked. ValueError otherwise."""
    endpoint, keys = str(body.get("endpoint") or ""), body.get("keys")
    if not isinstance(keys, dict):
        raise ValueError("bad keys")
    u = urlsplit(endpoint)
    host = u.hostname or ""
    if (u.scheme != "https" or u.netloc not in (host, host + ":443") or len(endpoint) > 1024
            or not (host in SERVICES or host.endswith(SERVICE_SUFFIXES))):
        raise ValueError("not a push service")
    point, auth = _bytes(keys.get("p256dh")), _bytes(keys.get("auth"))
    if len(point) != 65 or point[0] != 4 or len(auth) != 16:
        raise ValueError("bad keys")
    return {"endpoint": endpoint, "keys": {"p256dh": str(keys["p256dh"]), "auth": str(keys["auth"])}}


class Push:
    """Used from the event loop only. Without the pywebpush package everything else still works."""

    def __init__(self, run: Path):
        self.keys, self.path = run / "vapid.json", run / "push.json"
        self.devices: dict[str, list[dict]] = json.loads(self.path.read_text()) if self.path.exists() else {}

    def _vapid(self):
        from cryptography.hazmat.primitives import serialization as s
        from py_vapid import Vapid

        if not self.keys.exists():
            v = Vapid()
            v.generate_keys()
            public = v.public_key.public_bytes(s.Encoding.X962, s.PublicFormat.UncompressedPoint)
            write_private(self.keys, json.dumps({"private_key": v.private_pem().decode(),
                                                 "public_key": base64.urlsafe_b64encode(public).rstrip(b"=").decode()}).encode())
        saved = json.loads(self.keys.read_text())
        return Vapid.from_pem(saved["private_key"].encode()), saved["public_key"]

    def public_key(self) -> str:
        return self._vapid()[1]

    def _save(self) -> None:
        self.devices = {d: s for d, s in self.devices.items() if s}
        write_private(self.path, json.dumps(self.devices, indent=1).encode())

    def subscribe(self, device: str, body: dict, settings: dict | None = None) -> None:
        new = {**subscription(body), **(settings or {})}
        for d, subs in self.devices.items():       # one browser belongs to one device, the latest
            self.devices[d] = [s for s in subs if s["endpoint"] != new["endpoint"]]
        self.devices[device] = [*self.devices.get(device, []), new][-PER_DEVICE:]
        self._save()

    def settings(self, device: str) -> dict:
        """The language and voice that device last chose, for a video that arrives without them."""
        last = (self.devices.get(device) or [{}])[-1]
        return {k: last[k] for k in ("source", "voice") if k in last}

    def unsubscribe(self, device: str, endpoint: str | None = None) -> None:
        """Without an endpoint: all of them."""
        if device in self.devices:
            self.devices[device] = [s for s in self.devices[device] if endpoint and s["endpoint"] != endpoint]
            self._save()

    async def send(self, http, device: str, data: dict) -> list[int]:
        """The answers of the push services. 0: no answer."""
        subs = list(self.devices.get(device, []))
        if not subs:
            return []
        from pywebpush import WebPusher

        vapid = self._vapid()[0]
        answers = []
        for sub in subs:
            try:
                u = urlsplit(sub["endpoint"])
                headers = {**vapid.sign({"aud": f"{u.scheme}://{u.hostname}", "sub": CONTACT}), "TTL": str(KEEP),
                           "Urgency": "high", "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream"}
                body = WebPusher(sub).encode(json.dumps(data).encode())["body"]
                status = await self._post(http, sub["endpoint"], headers, body)
            except Exception:                    # noqa: BLE001 - aiohttp's own errors; the video is prepared anyway
                status = 0
            # A refresh can replace the subscription while the request is in flight.
            if status in (404, 410) and any(s is sub for s in self.devices.get(device, [])):
                self.unsubscribe(device, sub["endpoint"])
            answers.append(status)
        return answers

    @staticmethod
    async def _post(http, endpoint: str, headers: dict, body: bytes) -> int:
        async with http.post(endpoint, data=body, headers=headers, allow_redirects=False, timeout=20) as r:
            return r.status
