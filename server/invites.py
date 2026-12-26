"""Invite codes for friends and the device tokens they are exchanged for. No network code here.

A code (LD-XXXX-XXXX, Crockford Base32, 40 bits) works once, for one device. What the device gets is a
256-bit token. Only SHA-256 hashes of both are stored."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .install import write_private

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"           # Crockford: no I, L, O, U
CODE = re.compile(r"LD-?([0-9A-Z]{4})-?([0-9A-Z]{4})", re.I)
DAY = 86400.0
OWNER_CODE_LIFE = 30 * 60.0
TICKET_LIFE = 60.0
PER_PEER, PEER_WINDOW, BAN_AFTER, BAN = 5, 60.0, 10, 3600.0
GLOBAL_PER_MINUTE = 30       # the peer address comes from a proxy header, so it cannot be the only limit
SAVE_USAGE_EVERY = 30.0
GUEST, OWNER = "guest", "owner"


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def normalize(code: str) -> str | None:
    """What people type: lower case, no dashes, O for 0, I or L for 1."""
    m = CODE.fullmatch(code.strip())
    if not m:
        return None
    body = "".join(m.groups()).upper().translate(str.maketrans("OIL", "011"))
    return f"LD-{body[:4]}-{body[4:]}" if all(c in ALPHABET for c in body) else None


def label_of(text: object, fallback: str = "") -> str:
    return "".join(c for c in str(text or "") if c.isprintable())[:64].strip() or fallback


class Refused(Exception):
    """str(exc) is the reason code sent to the client."""

    def __init__(self, code: str, retry_after: float = 0.0):
        super().__init__(code)
        self.retry_after = retry_after


@dataclass
class Invite:
    id: str
    code_hash: str
    hint: str                    # last four characters, enough for the owner to tell codes apart
    note: str
    tier: str
    created: float
    expires: float               # of the code; for a guest also of the access it gave
    daily_minutes: int = 0       # 0: unlimited
    revoked: bool = False
    parent: str = ""             # the relay's paired device this browser session belongs to
    token_hash: str = ""
    web_hash: str = ""           # the same device's browser, signed in with a ticket
    cast_hash: str = ""          # a second token that may only submit a video (for the iOS Shortcut)
    device: str = ""
    used_day: str = ""
    used_seconds: float = 0.0
    last_used: float = 0.0


@dataclass
class Limiter:
    clock: object
    failures: dict = field(default_factory=dict)
    every: deque = field(default_factory=deque)

    def check(self, peer: str) -> None:
        now = self.clock()
        while self.every and now - self.every[0] >= 60:
            self.every.popleft()
        for p in [p for p, v in self.failures.items() if now - v[-1] >= BAN]:
            del self.failures[p]
        mine = self.failures.get(peer, [])
        if len(mine) >= BAN_AFTER:
            raise Refused("rate_limited", BAN - (now - mine[-1]))
        recent = [t for t in mine if now - t < PEER_WINDOW]
        if len(recent) >= PER_PEER:
            raise Refused("rate_limited", PEER_WINDOW - (now - recent[0]))
        if len(self.every) >= GLOBAL_PER_MINUTE:
            raise Refused("rate_limited", 60 - (now - self.every[0]))

    def failed(self, peer: str) -> None:
        self.failures.setdefault(peer, []).append(self.clock())
        self.every.append(self.clock())


class InviteStore:
    """Used from the event loop only."""

    def __init__(self, path: Path, clock=time.time, on_revoked=lambda invite, reason: None):
        self.path, self.clock, self.on_revoked = path, clock, on_revoked
        self.limiter = Limiter(clock)
        self.tickets: dict[str, tuple[float, str, str, str]] = {}      # hash -> until, tier, parent, label
        self._usage_saved = 0.0
        self.invites: list[Invite] = [Invite(**i) for i in json.loads(path.read_text())] if path.exists() else []

    def _save(self) -> None:
        write_private(self.path, json.dumps([asdict(i) for i in self.invites], ensure_ascii=False, indent=1).encode())

    # -- owner --------------------------------------------------------------
    def create(self, note: str = "", days: float = 7, daily_minutes: int = 120, tier: str = GUEST) -> tuple[Invite, str]:
        if tier not in (GUEST, OWNER) or not 0 < days <= 365 or not 0 <= daily_minutes <= 1440:
            raise ValueError("bad invite")
        body = "".join(secrets.choice(ALPHABET) for _ in range(8))
        code, now = f"LD-{body[:4]}-{body[4:]}", self.clock()
        guest = tier == GUEST
        i = Invite(secrets.token_hex(4), digest(code), body[4:], label_of(note), tier, now,
                   now + (days * DAY if guest else OWNER_CODE_LIFE), daily_minutes if guest else 0)
        self.invites.append(i)
        self._save()
        return i, code

    def revoke(self, which: str) -> Invite | None:
        """By id or by the code itself. Ends live connections at once."""
        code = normalize(which)
        for i in self.invites:
            if not i.revoked and (i.id == which or (code and hmac.compare_digest(i.code_hash, digest(code)))):
                self._end(i, "revoked")
                return i
        return None

    def _end(self, i: Invite, reason: str) -> None:
        i.revoked, i.token_hash, i.web_hash, i.cast_hash = True, "", "", ""
        self._save()
        self.on_revoked(i, reason)

    def keep_parents(self, ids: set[str]) -> None:
        """The relay's paired devices. Browser sessions of a removed one end with it."""
        for i in self.invites:
            if i.parent and not i.revoked and i.parent not in ids:
                self._end(i, "revoked")

    def sweep(self) -> None:
        """Ends guests whose time is up and forgets what ended a month ago."""
        now = self.clock()
        for i in self.invites:
            if not i.revoked and now >= i.expires and (i.tier == GUEST or not i.token_hash):
                self._end(i, "expired")
        old = [i for i in self.invites if i.revoked and now - max(i.expires, i.created) > 30 * DAY]
        if old:
            self.invites = [i for i in self.invites if i not in old]
            self._save()

    def listing(self) -> list[dict]:
        def state(i: Invite) -> str:
            return "revoked" if i.revoked else "paired" if i.token_hash else "waiting"
        return [{"id": i.id, "code": f"LD-••••-{i.hint}" if i.hint else "", "note": i.note, "tier": i.tier, "state": state(i),
                 "device": i.device, "expires": round(i.expires), "daily_minutes": i.daily_minutes,
                 "used_today_minutes": round(self.used_today(i) / 60, 1), "last_used": round(i.last_used)}
                for i in self.invites]

    # -- devices ------------------------------------------------------------
    def exchange(self, code: str, device: str, peer: str) -> tuple[Invite, str]:
        """The code for a token. Every refusal looks the same, so nothing can be learnt by trying."""
        self.limiter.check(peer)
        wanted, now, found = digest(normalize(code) or ""), self.clock(), None
        for i in self.invites:
            if hmac.compare_digest(i.code_hash or "-", wanted) and not i.revoked and not i.token_hash and now < i.expires:
                found = i
        if found is None:
            self.limiter.failed(peer)
            raise Refused("invalid_invite")
        return found, self._bind(found, label_of(device, "未命名裝置"))

    def _bind(self, i: Invite, device: str) -> str:
        token = secrets.token_urlsafe(32)
        i.token_hash, i.device, i.last_used = digest(token), device, self.clock()
        self._save()
        return token

    def ticket(self, tier: str, parent: str, label: str) -> str:
        """Signs a browser in once, on behalf of a device that is already connected."""
        now = self.clock()
        self.tickets = {k: v for k, v in self.tickets.items() if v[0] > now}
        t = secrets.token_urlsafe(24)
        self.tickets[digest(t)] = (now + TICKET_LIFE, tier, parent, label)
        return t

    def redeem(self, ticket: str, peer: str) -> tuple[Invite, str]:
        self.limiter.check(peer)
        until, tier, parent, label = self.tickets.pop(digest(ticket), (0, "", "", ""))
        now = self.clock()
        if now >= until:
            self.limiter.failed(peer)
            raise Refused("invalid_ticket")
        if tier == GUEST or any(i.id == parent for i in self.invites):
            i = self.by_id(parent)               # came with an invitation: same quota, same end
            if i is None:                        # which has ended since
                raise Refused("invalid_ticket")
            token = secrets.token_urlsafe(32)
            i.web_hash = digest(token)
            self._save()
            return i, token
        for i in self.invites:                   # one browser session per device, not one per click
            if i.parent == parent and not i.revoked:
                self._end(i, "replaced")
        i = Invite(secrets.token_hex(4), "", "", "", OWNER, now, now, parent=parent)
        self.invites.append(i)
        return i, self._bind(i, label_of(label, "瀏覽器"))

    def by_id(self, id: str) -> Invite | None:
        return next((i for i in self.invites if i.id == id and not i.revoked and i.token_hash), None)

    def authenticate(self, token: str, cast: bool = False) -> Invite | None:
        """`cast`: the restricted token will do as well."""
        if not token:
            return None
        h, now, found = digest(token), self.clock(), None
        for i in self.invites:
            allowed = [i.token_hash, i.web_hash] + [i.cast_hash] * cast
            ok = any([hmac.compare_digest(a or "-", h) for a in allowed])
            if ok and not i.revoked and (i.tier == OWNER or now < i.expires):
                found = i
        if found:
            found.last_used = now
        return found

    def cast_token(self, i: Invite) -> str:
        token = secrets.token_urlsafe(24)
        i.cast_hash = digest(token)
        self._save()
        return token

    # -- quota: seconds of speech actually processed -------------------------
    def _today(self) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(self.clock()))

    def used_today(self, i: Invite) -> float:
        return i.used_seconds if i.used_day == self._today() else 0.0

    def left(self, i: Invite) -> float | None:
        """Seconds left today; None without a limit."""
        return max(0.0, i.daily_minutes * 60 - self.used_today(i)) if i.daily_minutes else None

    def charge(self, i: Invite, seconds: float) -> bool:
        """False once the quota is used up."""
        i.used_seconds, i.used_day = self.used_today(i) + seconds, self._today()
        if self.clock() - self._usage_saved > SAVE_USAGE_EVERY:
            self._usage_saved = self.clock()
            self._save()
        return self.left(i) != 0.0
