"""The door for friends and phones: HTTP and WebSocket on 127.0.0.1, meant to stand behind Cloudflare Tunnel or
Tailscale. Everything that arrives here may come from the internet, also when the peer is 127.0.0.1; so nothing
is trusted because of its address, and what only the owner may do is on a Unix socket instead."""
from __future__ import annotations

import asyncio
import base64
import binascii
import errno
import json
import math
import os
import re
import secrets
import shutil
import time
from collections import deque
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp import web

from . import asr_audio, summary, wire
from .asr_audio import MAX_ASR_GUEST_REQUESTS, MAX_ASR_REQUESTS, AsrRefused
from .invites import GUEST, OWNER, Invite, InviteStore, Refused
from .scheduler import MAX_VOICE
from .theater import LANGUAGES, VIDEO_ID, Job, TheaterError, YouTube, missing_tools, video_id
from .webpush import Push

# What a page may report about its player. Only these, only in these forms: no room for an address, a title or a name.
def _one_of(*words):
    return lambda v: v if v in words else None


def _like(pattern: str):
    return lambda v: v if isinstance(v, str) and re.fullmatch(pattern, v) else None


def _number(v):
    return round(float(v), 2) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and abs(v) < 1e8 else None


def _flag(v):
    return v if isinstance(v, bool) else None


TELEMETRY = {
    "build": _like(r"[0-9]{8}[a-z]{0,2}"), "job": _like(r"[0-9a-f]{16}"),
    "event": _one_of("hold_enter", "hold_exit", "play_refused", "reload", "recovery_cap", "audio_interrupted", "js_error", "page_visible"),
    "vis": _one_of("visible", "hidden", "prerender"), "t": _number, "paused": _flag, "readyState": _number,
    "audioState": _one_of("none", "running", "suspended", "interrupted", "closed"), "readyUntil": _number, "lead": _number,
    "keeper": _one_of("idle", "hold", "resume", "tap"), "heldMs": _number, "wantedPlaying": _flag, "reloadCount": _number,
    "err": _like(r"(play|speak|show|hold|window|promise):[A-Za-z]{1,32}"),
}
TELEMETRY_BODY, TELEMETRY_RATE, TELEMETRY_LOG = 2048, 30, 1_000_000      # bytes, lines a minute for each device, bytes
BASE = 1 << 31                       # connection numbers of the relay stay below this
SUBPROTOCOL = "yt-translate.v1"
COOKIE, YEAR = "ld_session", 365 * 86400
MAX_BODY, MAX_PENDING = 16 * 1024, 1 << 20
MAX_AUDIO_BODY, UPLOAD_SECONDS = 25 * 1024 * 1024, 120.0       # for transcriptions only, which read their own body
MAX_AUDIO_PARTS = 16
AUDIO_TYPES = ("audio/wav", "audio/x-wav", "audio/wave", "audio/pcm", "application/octet-stream")
MAX_CONNECTIONS, OWNER_JOBS = 16, 3
SPEEDS = (0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0)
WEB = Path(__file__).parent.parent / "web/theater"
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; media-src 'self' blob:; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
}
REVOKED = {"revoked": (4003, "INVITE_REVOKED"), "expired": (4003, "INVITE_EXPIRED"), "replaced": (4003, "REPLACED")}


def refuse(status: int, code: str, **more) -> web.Response:
    return web.json_response({"error": code, **more}, status=status)


class TooLarge(Exception):
    pass


class Upload:
    """The body of a transcription request, counted as it arrives: aiohttp's own limit is for everything else."""

    def __init__(self):
        self.size = 0

    def add(self, into: bytearray, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > MAX_AUDIO_BODY:
            raise TooLarge
        into += chunk

    async def body(self, request: web.Request) -> bytes:
        data = bytearray()
        async for chunk in request.content.iter_chunked(1 << 16):
            self.add(data, chunk)
        return bytes(data)

    async def read(self, request: web.Request) -> tuple[bytes, dict]:
        """(audio, what was said about it) from any of the three forms."""
        if (request.content_length or 0) > MAX_AUDIO_BODY:
            raise TooLarge
        if request.content_type == "multipart/form-data":
            return await self._form(request)
        if request.content_type == "application/json":
            options = json.loads(await self.body(request))
            if not isinstance(options, dict):
                raise ValueError("not an object")
            if "audio_base64" not in options:
                raise asr_audio.AudioError("missing_file")
            try:
                text = options.pop("audio_base64")
                return base64.b64decode("".join(text.split()), validate=True), options
            except (AttributeError, binascii.Error, ValueError):
                raise asr_audio.AudioError("bad_base64") from None
        options = dict(request.query)
        if request.content_type == "audio/pcm":
            options["format"] = "pcm_s16le"
        else:
            options.pop("format", None)
        return await self.body(request), options

    async def _form(self, request: web.Request) -> tuple[bytes, dict]:
        audio, options, parts = None, {}, await request.multipart()
        for _ in range(MAX_AUDIO_PARTS):
            part = await parts.next()
            if part is None:
                if audio is None:
                    raise asr_audio.AudioError("missing_file")
                return audio, options
            if not isinstance(part, aiohttp.BodyPartReader):
                raise ValueError("nested")
            data = bytearray()
            while chunk := await part.read_chunk(1 << 16):
                self.add(data, chunk)
            if part.name == "file":
                audio = bytes(data)
            elif part.name in ("language", "response_format", "sample_rate", "channels"):
                options[part.name] = data.decode()
        raise ValueError("too many parts")


class Remote:
    """A LiveDub app that came through the tunnel."""

    def __init__(self, ws: web.WebSocketResponse, invite: Invite):
        self.ws, self.invite, self.pending = ws, invite, 0
        self.queue: asyncio.Queue = asyncio.Queue()

    def put(self, kind: int, body: bytes) -> None:
        self.pending += len(body)
        if self.pending > MAX_PENDING:           # reads too slowly
            kind, body = wire.CLOSE, b"1013 slow"
        self.queue.put_nowait((kind, body))

    async def write(self) -> None:
        while True:
            kind, body = await self.queue.get()
            if kind == wire.CLOSE:
                code, _, why = body.decode().partition(" ")
                await self.ws.close(code=int(code or 1000), message=why.encode())
                return
            self.pending -= len(body)
            await (self.ws.send_str(body.decode()) if kind == wire.JSON else self.ws.send_bytes(body))


class Gateway:
    def __init__(self, worker, root: Path, config: dict, media=YouTube):
        self.worker, self.root, self.media = worker, Path(root), media
        self.port = int(config["gateway_port"])
        self.public_url = str(config.get("public_url") or "").rstrip("/")
        self.height = int(config.get("theater_max_height", 1080))
        worker.max_guests = int(config.get("max_guest_streams", worker.max_guests))
        self.store = InviteStore(self.root / "run/invites.json", on_revoked=self._revoked)
        self.cache = self.root / "run/theater"
        self.remotes: dict[int, Remote] = {}
        self.jobs: dict[str, Job] = {}
        self.asr_uploads = 0                     # transcription requests being read, decoded or heard
        self._decoding = asyncio.Lock()          # converting may need much memory for a moment: one at a time
        self.cast: dict[str, str] = {}           # device -> the video it was sent last
        self.push = Push(self.root / "run")
        self._sending: set[asyncio.Task] = set()
        self._told: dict[str, deque] = {}        # device -> when it reported something about its player
        self._next = BASE
        self._closing: set[asyncio.Task] = set()
        self.http: aiohttp.ClientSession | None = None
        self.runners: list[web.AppRunner] = []
        worker.gateway = self

    async def start(self) -> None:
        sock = self.root / "run/gateway.sock"
        sock.unlink(missing_ok=True)
        self._adopt()
        for app, site in ((self.app(), lambda r: web.TCPSite(r, "127.0.0.1", self.port)),
                          (self.admin_app(), lambda r: web.UnixSite(r, str(sock)))):
            # No access log: addresses hold video ids. A paused player takes no more of its video, and aiohttp waits for
            # it twice this long; the relay gives us 3 seconds for everything.
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.3)
            await runner.setup()
            self.runners.append(runner)
            await self._listen(lambda: site(runner))
        sock.chmod(0o600)                        # and run/ itself is 0700

    def _adopt(self) -> None:
        """Restore recent jobs using current invite permissions. Ignore incomplete downloads."""
        self.store.sweep()
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        for folder in self.cache.iterdir():
            if folder.is_symlink() or not folder.is_dir():
                continue
            try:
                path = folder / "cues.json"
                age = max(0, time.time() - path.stat().st_mtime)
                if age > 1800 or not re.fullmatch(r"[0-9a-f]{16}", folder.name) or path.is_symlink():
                    raise ValueError("stale")
                data = json.loads(path.read_bytes())
                invite = self.store.by_id(data["invite"])
                if (not invite or data["version"] != 1 or not VIDEO_ID.fullmatch(data["video"])
                        or data["source"] not in ("auto", *LANGUAGES) or data["voice"] not in ("off", *MAX_VOICE)):
                    raise ValueError("settings")
                media = self.media(data["video"], folder, self.root, self.height)
                job = Job(self.worker, media, folder.name, self._key(invite), invite.id, invite.tier == GUEST,
                          data["source"], data["voice"], charge=lambda seconds, key=invite.id: self.charge(key, seconds))
                job.restore(data, age)
            except (ValueError, TypeError, AttributeError, KeyError, OSError, OverflowError, RecursionError, TheaterError):
                shutil.rmtree(folder, ignore_errors=True)
                continue
            self.jobs[job.id] = job
            self.worker.count("theater_adopted")

    @staticmethod
    async def _listen(site) -> None:
        """After a restart the worker before us may need a moment to let go of the port."""
        for left in range(9, -1, -1):
            try:
                return await site().start()
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE or not left:
                    raise
                await asyncio.sleep(0.5)

    async def stop(self) -> None:
        for r in self.runners:                   # the port first: the next worker wants it
            for s in list(r.sites):
                await s.stop()
        for id in list(self.jobs):
            self.remove(id, preserve=True)
        await asyncio.gather(*self._closing, return_exceptions=True)
        await asyncio.gather(*(r.cleanup() for r in self.runners))

    async def _http(self, app):
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30))
        yield
        for t in self._sending:
            t.cancel()
        for id in list(self.jobs):
            self.remove(id, preserve=True)
        await asyncio.gather(*self._closing, return_exceptions=True)
        await self.http.close()

    async def _hang_up(self, app) -> None:
        closing = [asyncio.ensure_future(r.ws.close(code=1001, message=b"restarting")) for r in list(self.remotes.values())]
        if closing:                              # one that has gone to sleep would not answer for ten seconds
            _, late = await asyncio.wait(closing, timeout=0.5)
            for t in late:
                t.cancel()

    def app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY, middlewares=[self._guard])
        app.cleanup_ctx.append(self._http)
        app.on_shutdown.append(self._hang_up)
        job = "/api/v1/theater/jobs/{job}"
        app.add_routes([
            web.get("/", self._home), web.get("/theater", self._page), web.get("/theater/", self._page),
            web.get("/theater/{file}", self._static),
            web.post("/api/v1/pair", self.pair), web.post("/api/v1/login", self.login),
            web.get("/api/v1/me", self.me), web.post("/api/v1/logout", self.logout),
            web.post("/api/v1/shortcut", self.shortcut),
            web.get("/api/v1/push/key", self.push_key),
            web.post("/api/v1/push/subscribe", self.push_subscribe), web.delete("/api/v1/push/subscribe", self.push_unsubscribe),
            web.post("/api/v1/cast", self.submit_cast), web.get("/api/v1/cast", self.latest_cast),
            web.post("/api/v1/theater/telemetry", self.telemetry), web.get("/api/v1/theater/version", self.version),
            web.post("/api/v1/theater/jobs", self.submit), web.get(job, self.status), web.delete(job, self.delete),
            web.post(job + "/summary", self.summary), web.post(job + "/export-obsidian", self.export_obsidian),
            web.post(job + "/sync", self.sync), web.get(job + "/cues.json", self.cues), web.get(job + "/captions.vtt", self.vtt),
            web.get(job + "/video", self.video), web.get(job + "/audio/{cue:[0-9]+}.wav", self.audio),
            web.get("/ws/translate", self.translate),
            web.post("/v1/audio/transcriptions", self.transcribe),
        ])
        return app

    def admin_app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BODY)
        app.add_routes([web.get("/invites", self.admin_list), web.post("/invites", self.admin_create),
                        web.delete("/invites/{which}", self.admin_revoke), web.get("/check", self.admin_check)])
        return app

    # -- who is asking --------------------------------------------------------
    @web.middleware
    async def _guard(self, request: web.Request, handler):
        origin = request.headers.get("Origin")
        if request.method not in ("GET", "HEAD") and origin and urlsplit(origin).netloc != request.host:
            return refuse(403, "wrong_origin")
        try:
            response = await handler(request)
        except summary.SummaryError as exc:
            response = refuse(exc.status, str(exc))
        except Refused as exc:
            wait = {"Retry-After": str(int(exc.retry_after) + 1)} if exc.retry_after else {}
            response = refuse(429 if exc.retry_after else 403, str(exc), retry_after_ms=int(exc.retry_after * 1000))
            response.headers.update(wait)
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError, ValueError):
            response = refuse(400, "bad_request")
        if not response.prepared:
            response.headers.update(HEADERS)
            if request.path.startswith(("/api/", "/v1/")):
                response.headers.setdefault("Cache-Control", "no-store")
        return response

    @staticmethod
    def _peer(request: web.Request) -> str:
        """Only for counting wrong codes. Behind a proxy that does not set these, everybody shares one count."""
        forwarded = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For", "").split(",")[-1]
        return forwarded.strip()[:64] or str(request.remote)

    def _invite(self, request: web.Request, cast: bool = False) -> Invite:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        token = token.strip() if scheme.lower() == "bearer" else request.cookies.get(COOKIE, "")
        invite = self.store.authenticate(token, cast)
        if invite is None:
            raise web.HTTPUnauthorized(text='{"error": "unauthorized"}', content_type="application/json")
        return invite

    @staticmethod
    async def _body(request: web.Request) -> dict:
        if request.content_type != "application/json":
            raise ValueError("JSON only")        # a form on another site cannot send this
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("not an object")
        return body

    def _account(self, i: Invite) -> dict:
        left = self.store.left(i)
        return {"tier": i.tier, "device": i.device, "expires": round(i.expires) if i.tier == GUEST else None,
                "minutes_left": None if left is None else round(left / 60, 1), "daily_minutes": i.daily_minutes or None}

    def _signed_in(self, request: web.Request, i: Invite, token: str, show: bool) -> web.Response:
        r = web.json_response({**self._account(i), **({"device_token": token} if show else {})})
        secure = request.secure or request.headers.get("X-Forwarded-Proto") == "https"
        r.set_cookie(COOKIE, token, max_age=YEAR, httponly=True, secure=secure, samesite="Strict", path="/")
        return r

    async def pair(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        i, token = self.store.exchange(str(body.get("invite_code") or ""), body.get("device_label") or "", self._peer(request))
        # A browser gets the cookie only; a script on the page never sees the token.
        return self._signed_in(request, i, token, show="Origin" not in request.headers)

    async def login(self, request: web.Request) -> web.Response:
        body = await self._body(request)
        i, token = self.store.redeem(str(body.get("ticket") or ""), self._peer(request))
        return self._signed_in(request, i, token, show=False)

    async def logout(self, request: web.Request) -> web.Response:
        r = web.json_response({})
        r.del_cookie(COOKIE, path="/")
        return r

    async def me(self, request: web.Request) -> web.Response:
        return web.json_response(self._account(self._invite(request)))

    async def shortcut(self, request: web.Request) -> web.Response:
        """A key for the iOS Shortcut. It can submit a video and nothing else."""
        return web.json_response({"token": self.store.cast_token(self._invite(request))})

    async def push_key(self, request: web.Request) -> web.Response:
        try:
            return web.json_response({"key": self.push.public_key()})       # public by its nature
        except ImportError:
            return refuse(503, "push_unavailable")

    async def push_subscribe(self, request: web.Request) -> web.Response:
        i = self._invite(request)
        body = await self._body(request)
        settings = {k: body[k] for k, known in (("source", ("auto", *LANGUAGES)), ("voice", ("off", *MAX_VOICE)))
                    if body.get(k) in tuple(known)}
        self.push.subscribe(i.id, body, settings)
        return web.json_response({}, status=201)

    async def push_unsubscribe(self, request: web.Request) -> web.Response:
        i = self._invite(request)
        self.push.unsubscribe(i.id, str((await self._body(request)).get("endpoint") or "") or None)
        return web.json_response({})

    async def _notify(self, device: str, url: str) -> None:
        try:
            for status in await self.push.send(self.http, device, {"url": url}):
                if 200 <= status < 300:
                    self.worker.count("push_sent")
                else:
                    self.worker.report("push_failed", status=status, expired=status in (404, 410))
        except Exception:                        # noqa: BLE001 - the video is being prepared all the same
            self.worker.report("push_failed", status=0, reason="setup")

    # -- pages ----------------------------------------------------------------
    async def _home(self, request: web.Request) -> web.Response:
        raise web.HTTPFound("/theater")

    async def _page(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    async def _static(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["file"]
        if name == "livedub.shortcut":           # made and signed for this server's address: see scripts/make-ios-shortcut.py
            made = self.root / "run/livedub.shortcut"
            if not made.is_file():
                return refuse(404, "not_found")
            r = web.FileResponse(made, headers={"Cache-Control": "no-cache", "Content-Disposition":      # its name on the phone
                                                f'attachment; filename="LiveDub.shortcut"; filename*=UTF-8\'\'{quote("用 LiveDub 看.shortcut")}'})
            r.content_type = "application/octet-stream"
            return r
        if name not in {p.name for p in WEB.iterdir()}:      # a name from the folder, never a path
            return refuse(404, "not_found")
        r = web.FileResponse(WEB / name, headers={"Cache-Control": "no-cache"})
        if name == "sw.js":                      # the page is /theater, which /theater/ does not cover
            r.headers["Service-Worker-Allowed"] = "/theater"
        if name == "manifest.json":
            r.content_type = "application/manifest+json"
        return r

    # -- theater --------------------------------------------------------------
    @staticmethod
    def _key(i: Invite) -> str:
        return OWNER if i.tier == OWNER else i.id            # the owner's devices share their videos

    def _submit(self, i: Invite, body: dict) -> Job:
        job = self._job_for(i, body)
        if i.tier == OWNER:                      # from now on, not only once it plays: reading ahead needs the models
            self.worker.preempt_guests()
        return job

    def _job_for(self, i: Invite, body: dict) -> Job:
        id = video_id(str(body.get("url") or ""))
        if id is None:
            raise Refused("not_youtube")
        source, voice = body.get("source") or "auto", body.get("voice") or "taiwan_f"
        if source not in ("auto", *LANGUAGES) or voice not in ("off", *MAX_VOICE):
            raise ValueError("bad settings")
        if gone := missing_tools(self.root):
            raise Refused("missing_" + gone[0].replace("-", "_"))
        self._admit(i)
        mine = [j for j in self.jobs.values() if j.owner == self._key(i)]
        for j in mine:
            if j.media.id == id and j.state != "error" and (j.source, j.voice) == (source, voice):
                j.reopen()
                j.created = j.played = j.clock()
                if j.dormant:
                    j.start()
                return j
        for j in sorted(mine, key=lambda j: j.synced)[:max(0, len(mine) + 1 - (OWNER_JOBS if i.tier == OWNER else 1))]:
            self.remove(j.id)
        name = secrets.token_hex(8)
        job = Job(self.worker, self.media(id, self.cache / name, self.root, self.height), name, self._key(i), i.id,
                  i.tier == GUEST, source, voice, charge=lambda seconds: self.charge(i.id, seconds))
        self.jobs[name] = job
        job.start()
        self.worker.count("theater_jobs")
        return job

    def _admit(self, i: Invite) -> None:
        if i.tier != GUEST:
            return
        if self.exhausted(i.id):
            raise Refused("quota")
        if self.worker.guests(but=i.id) >= self.worker.max_guests:
            raise Refused("guest_capacity", 15)

    def _job(self, request: web.Request) -> Job:
        job = self.jobs.get(request.match_info["job"])
        if job is None or job.owner != self._key(self._invite(request)):
            raise web.HTTPNotFound(text='{"error": "no_such_job"}', content_type="application/json")
        return job

    def remove(self, id: str, preserve=False) -> None:
        if job := self.jobs.pop(id, None):
            task = asyncio.ensure_future(job.close(preserve))
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

    async def submit(self, request: web.Request) -> web.Response:
        i = self._invite(request)
        return web.json_response(self._submit(i, await self._body(request)).status(), status=201)

    async def submit_cast(self, request: web.Request) -> web.Response:
        """From the share sheet. The page on the same device finds it when it comes to the front."""
        i = self._invite(request, cast=True)
        job = self._submit(i, {**self.push.settings(i.id), **await self._body(request)})   # the Shortcut sends the address
        self.cast[i.id] = job.id
        # Tapping the notification opens this: the job if it is still there, otherwise the video anew.
        url = f"/theater?url={quote('https://youtu.be/' + job.media.id, safe='')}&job={job.id}"
        task = asyncio.create_task(self._notify(i.id, url))
        self._sending.add(task)
        task.add_done_callback(self._sending.discard)
        return web.json_response({"job": job.id, "video_id": job.media.id, "open": f"/theater#job={job.id}"}, status=201)

    async def latest_cast(self, request: web.Request) -> web.Response:
        id = self.cast.pop(self._invite(request).id, None)   # once: coming back later must not restart it
        return web.json_response({"job": id if id in self.jobs else None})

    async def status(self, request: web.Request) -> web.Response:
        return web.json_response(self._job(request).status(int(request.query.get("since", 0))))

    async def sync(self, request: web.Request) -> web.Response:
        job, body = self._job(request), await self._body(request)
        if job.guest and not job.open and job.state != "error":      # gave its place back while paused
            self._admit(self._invite(request))
            job.played = job.clock()
        seek = "seek_to" in body
        position = body["seek_to"] if seek else float(body.get("position") or 0)
        if type(position) not in (int, float) or not 0 <= position < 1e6:
            raise ValueError("bad position")
        speed = body.get("speed", 1)
        if isinstance(speed, bool) or speed not in SPEEDS:
            raise ValueError("bad speed")
        if "voice" in body:
            if body["voice"] not in ("off", *MAX_VOICE):
                raise ValueError("bad voice")
            job.pin_voice(body["voice"])
        was = job.watched
        job.sync(position, bool(body.get("playing")), speed, seek=seek)
        if not job.guest and job.watched and not was:
            self.worker.preempt_guests()
        return web.json_response(job.status(int(body.get("since") or 0)))

    async def summary(self, request: web.Request) -> web.Response:
        job, body = self._job(request), await self._body(request)
        if job.guest and not job.open and job.state != "error":
            self._admit(self._invite(request))
        result = summary.summarize(self.root, job, body)
        return web.json_response(result, status=200 if result["state"] == "ready" else 202)

    async def export_obsidian(self, request: web.Request) -> web.Response:
        job, body = self._job(request), await self._body(request)
        result = await asyncio.to_thread(summary.export, self.root, job, body)
        return web.json_response(result)

    async def version(self, request: web.Request) -> web.Response:
        """Of the page this server gives out; the page itself shows the one it is running."""
        found = re.search(r"app\.js\?v=(\w+)", (WEB / "index.html").read_text())
        return web.json_response({"build": found[1] if found else ""})

    async def telemetry(self, request: web.Request) -> web.Response:
        """One line in logs/gateway.log about a player in trouble: which state, never which video or whose."""
        i = self._invite(request)
        if (request.content_length or TELEMETRY_BODY + 1) > TELEMETRY_BODY:
            return refuse(413, "too_large")
        body, now = await self._body(request), time.monotonic()
        told = self._told.setdefault(i.id, deque())
        while told and now - told[0] > 60:
            told.popleft()
        if len(told) >= TELEMETRY_RATE:
            return refuse(429, "rate_limited")
        fields = {k: v for k, form in TELEMETRY.items() if (v := form(body.get(k))) is not None}
        if "event" not in fields:
            raise ValueError("unknown event")
        told.append(now)
        self._write_down({"ts": round(time.time(), 3), **fields})
        return web.Response(status=204)

    def _write_down(self, line: dict) -> None:
        path = self.root / "logs/gateway.log"
        try:
            path.parent.mkdir(exist_ok=True)
            if path.exists() and path.stat().st_size > TELEMETRY_LOG:
                path.replace(path.with_suffix(".log.1"))
            with open(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "w") as f:
                f.write(json.dumps(line) + "\n")
        except OSError:
            self.worker.count("telemetry_lost")

    async def delete(self, request: web.Request) -> web.Response:
        self.remove(self._job(request).id)
        return web.json_response({})

    async def cues(self, request: web.Request) -> web.Response:
        t = self._job(request).timeline
        return web.json_response({"cues": [t.payload(c) for c in t.cues], "covered": t.covered})

    async def vtt(self, request: web.Request) -> web.Response:
        return web.Response(text=self._job(request).timeline.vtt(), content_type="text/vtt", charset="utf-8")

    async def audio(self, request: web.Request) -> web.Response:
        speed = min(SPEEDS, key=lambda s: abs(s - float(request.query.get("speed", 1))))
        revision = int(request.query["rev"]) if "rev" in request.query else None
        sound = await self._job(request).sound(int(request.match_info["cue"]), speed, revision)
        return web.Response(body=sound, content_type="audio/wav") if sound else refuse(404, "no_voice")

    async def video(self, request: web.Request) -> web.StreamResponse:
        media = self._job(request).media
        if media.file and request.query.get("q") != "sd":
            return web.FileResponse(media.file, headers={"Content-Type": "video/mp4", "Cache-Control": "private"})
        if not media.direct:
            return refuse(404, "no_video")
        # Through here because YouTube ties the address to the one who asked for it, and because the page may
        # only lower the volume of sound from its own origin.
        headers = {"Range": request.headers.get("Range", "bytes=0-"), "Accept-Encoding": "identity",
                   "User-Agent": (media.direct.get("http_headers") or {}).get("User-Agent", "Mozilla/5.0")}
        async with self.http.get(media.direct["url"], headers=headers, max_redirects=3) as r:
            if r.status not in (200, 206):
                return refuse(502, "video_unavailable")
            out = web.StreamResponse(status=r.status if "Range" in request.headers else 200, headers={
                "Content-Type": "video/mp4", "Accept-Ranges": "bytes", "Cache-Control": "private",
                **{h: r.headers[h] for h in ("Content-Length", "Content-Range") if h in r.headers}})
            await out.prepare(request)
            try:
                async for part in r.content.iter_chunked(1 << 16):
                    await out.write(part)
            except (ConnectionError, aiohttp.ClientError, asyncio.TimeoutError):
                pass                             # the player jumped elsewhere and will ask again
            return out

    # -- speech to text, as OpenAI's API does it ---------------------------------
    async def transcribe(self, request: web.Request) -> web.Response:
        i = self._invite(request)                # before a byte of the body is read
        guest = i.tier == GUEST
        if guest and self.exhausted(i.id):
            raise Refused("quota")
        # Counted from here: each one may hold 25 MiB and more while it waits.
        if self.asr_uploads >= (MAX_ASR_GUEST_REQUESTS if guest else MAX_ASR_REQUESTS):
            self.worker.count("asr_api_busy")
            return self._asr_refused(429, "asr_busy")
        self.asr_uploads += 1
        try:
            return await self._transcribe(request, i, guest)
        except TooLarge:
            return refuse(413, "too_large")
        except asr_audio.AudioError as exc:
            return refuse(400, str(exc))
        except AsrRefused as exc:
            return self._asr_refused(exc.status, str(exc))
        except (web.HTTPException, ValueError, KeyError, TypeError, AssertionError, RecursionError, OverflowError):
            return refuse(400, "bad_request")
        except Exception as exc:                 # noqa: BLE001 - its message may hold what was said: name only
            self.worker.report("asr_api_failed", error=type(exc).__name__)
            return refuse(500, "transcription_failed")
        finally:
            self.asr_uploads -= 1

    @staticmethod
    def _asr_refused(status: int, code: str) -> web.Response:
        response = refuse(status, code)
        response.headers["Retry-After"] = "2"
        return response

    async def _transcribe(self, request: web.Request, i: Invite, guest: bool) -> web.Response:
        if request.content_type not in ("multipart/form-data", "application/json", *AUDIO_TYPES):
            return refuse(415, "unsupported_media_type")
        try:
            data, options = await asyncio.wait_for(Upload().read(request), UPLOAD_SECONDS)
        except asyncio.TimeoutError:
            return refuse(408, "upload_timeout")
        language = options.get("language")
        asr_audio.language_of(language)          # refused before any work is done for it
        form = options.get("response_format") or "json"
        if form not in ("json", "text"):
            raise asr_audio.AudioError("unsupported_response_format")
        kind, rate = options.get("format") or None, options.get("sample_rate")
        if kind not in (None, "wav", "pcm_s16le", "pcm_f32le"):
            raise ValueError("unknown format")
        channels = options.get("channels")
        rate = None if rate in (None, "") else int(rate)
        channels = 1 if channels in (None, "") else int(channels)
        async with self._decoding:
            pcm = await asr_audio.decode(data, self.root, kind, rate, channels)
        text, heard, latency = await self.worker.transcribe_audio(pcm, language, guest=guest)
        if guest:
            self.charge(i.id, len(pcm) / asr_audio.RATE)
        if form == "text":
            return web.Response(text=text, content_type="text/plain", charset="utf-8")
        return web.json_response({"text": text, "language": heard, "latency_ms": round(latency, 1)})

    # -- LiveDub.app from outside ---------------------------------------------
    async def translate(self, request: web.Request) -> web.StreamResponse:
        i = self._invite(request)                # 401 before the upgrade
        if "Origin" in request.headers or SUBPROTOCOL not in request.headers.get("Sec-WebSocket-Protocol", ""):
            return refuse(400, "not_for_browsers")
        if len(self.remotes) >= MAX_CONNECTIONS:
            return refuse(503, "busy")
        ws = web.WebSocketResponse(protocols=(SUBPROTOCOL,), heartbeat=20, max_msg_size=wire.MAX_PIPE)
        await ws.prepare(request)
        conn, remote = self._next, Remote(ws, i)
        self._next += 1
        self.remotes[conn] = remote
        writer = asyncio.create_task(remote.write())
        remote.put(wire.JSON, json.dumps({"type": "auth.ok", "device_id": i.id, "route": "remote", **self._account(i)}).encode())
        self.worker.receive(conn, wire.OPEN, json.dumps(
            {"route": "remote", "tier": i.tier, "invite": i.id, "device": i.id, "name": i.device, "host": request.host}).encode())
        try:
            async for m in ws:
                if m.type == aiohttp.WSMsgType.TEXT:
                    self.worker.receive(conn, wire.JSON, m.data.encode())
                elif m.type == aiohttp.WSMsgType.BINARY:
                    self.worker.receive(conn, wire.BINARY, m.data)
        finally:
            if self.remotes.pop(conn, None):
                self.worker.receive(conn, wire.CLOSE, b"")
            writer.cancel()
        return ws

    def owns(self, conn: int) -> bool:
        return conn >= BASE

    def deliver(self, conn: int, kind: int, body: bytes) -> None:
        if remote := self.remotes.get(conn):
            remote.put(kind, body)

    def _revoked(self, i: Invite, reason: str) -> None:
        self.push.unsubscribe(i.id)
        self._told.pop(i.id, None)
        code, why = REVOKED[reason]
        for conn, r in list(self.remotes.items()):
            if r.invite is i:
                r.put(wire.JSON, json.dumps({"type": "error", "code": reason, "retryable": False}).encode())
                r.put(wire.CLOSE, f"{code} {why}".encode())
                del self.remotes[conn]
                self.worker.receive(conn, wire.CLOSE, b"")
        for j in list(self.jobs.values()):
            if j.invite == i.id:
                self.remove(j.id)

    # -- what the worker asks ---------------------------------------------------
    def charge(self, invite: str | None, seconds: float) -> bool:
        i = self.store.by_id(invite or "")
        return i is not None and (i.tier == OWNER or self.store.charge(i, seconds))

    def exhausted(self, invite: str | None) -> bool:
        i = self.store.by_id(invite or "")
        return i is None or self.store.left(i) == 0.0

    def watching(self, guest: bool, but: object = None) -> int:
        """The owner counts while a video is being prepared or played, a guest as long as the place is taken."""
        def counts(j: Job) -> bool:
            return j.open if guest else j.watched or (j.open and j.state in ("resolving", "preparing"))
        return len({j.invite for j in self.jobs.values() if j.guest == guest and j.invite != but and counts(j)})

    def link(self, info: dict, url: str) -> dict:
        """An address that opens the theater signed in, for a device that is connected already."""
        route, tier = info.get("route"), info.get("tier", OWNER)
        base = (f"http://127.0.0.1:{self.port}" if route == "loopback" else
                self.public_url or (f"https://{info['host']}" if info.get("host") else ""))
        if not base:
            return {"code": "theater_no_url"}
        ticket = self.store.ticket(tier, str(info.get("device") or route), str(info.get("name") or "") + " 瀏覽器")
        id = video_id(url)
        return {"url": f"{base}/theater#ticket={ticket}" + (f"&v={id}" if id else "")}

    def tick(self) -> None:
        self.store.sweep()
        for j in list(self.jobs.values()):
            if j.clock() - max(j.synced, j.created) > 1800:
                self.remove(j.id)

    def health(self) -> dict:
        return {"remote": len(self.remotes), "jobs": len(self.jobs), "active": sum(j.open for j in self.jobs.values()),
                "missing": missing_tools(self.root),
                "push": {k: self.worker.counters["push_" + k] for k in ("sent", "failed")}}

    # -- the owner, over the Unix socket ----------------------------------------
    async def admin_list(self, request: web.Request) -> web.Response:
        return web.json_response({"invites": self.store.listing()})

    async def admin_create(self, request: web.Request) -> web.Response:
        try:
            b = await request.json() if request.can_read_body else {}
            i, code = self.store.create(str(b.get("note") or ""), float(b.get("days", 7)), int(b.get("daily_minutes", 120)),
                                        str(b.get("tier") or GUEST))
        except (ValueError, TypeError, AttributeError):
            return refuse(400, "bad_request")
        host = urlsplit(self.public_url).netloc
        return web.json_response({"id": i.id, "code": code, "share": f"{code}@{host}" if host else code,
                                  "theater": self.public_url and self.public_url + "/theater", "expires": round(i.expires),
                                  "note": i.note, "tier": i.tier, "daily_minutes": i.daily_minutes})

    async def admin_revoke(self, request: web.Request) -> web.Response:
        i = self.store.revoke(request.match_info["which"])
        return web.json_response({"revoked": i.id, "note": i.note}) if i else refuse(404, "unknown_invite")

    async def admin_check(self, request: web.Request) -> web.Response:
        return web.json_response({"public_url": self.public_url, "port": self.port, **self.health()})
