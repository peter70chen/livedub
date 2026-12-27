import asyncio
import base64
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
import http_ece
import numpy as np
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from server.gateway import SUBPROTOCOL, Gateway
from server.webpush import Push
from tests.fakes import Bench, Client, FakeEngine, tone
from tests.test_theater import ID, FakeMedia, talk

URL = f"https://youtu.be/{ID}"


def browser():
    """A subscription as a browser makes it, and what it keeps to itself."""
    private = ec.generate_private_key(ec.SECP256R1())
    point = private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = os.urandom(16)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()        # noqa: E731
    return {"endpoint": "https://web.push.apple.com/abc", "keys": {"p256dh": b64(point), "auth": b64(auth)}}, (private, auth)


def decrypt(body, keys):
    return http_ece.decrypt(body, private_key=keys[0], auth_secret=keys[1], version="aes128gcm")


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / "run").mkdir()
        self.b = Bench(FakeEngine(chunk_s=0.2))
        self.g = Gateway(self.b.worker, root, {"gateway_port": 1, "public_url": "https://dub.example.com"},
                         media=lambda id, *_: FakeMedia(talk(5), id))
        relay = self.b.worker._send
        self.b.worker._send = lambda c, k, d: self.g.deliver(c, k, d) if self.g.owns(c) else relay(c, k, d)
        p = mock.patch("server.gateway.missing_tools", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        jar = lambda: aiohttp.CookieJar(unsafe=True)                            # noqa: E731
        self.http = TestClient(TestServer(self.g.app()), cookie_jar=jar())
        self.other = TestClient(self.http.server, cookie_jar=jar())
        self.admin = TestClient(TestServer(self.g.admin_app()))
        await self.http.start_server()
        await self.admin.start_server()

    async def asyncTearDown(self):
        for c in (self.other, self.http, self.admin):
            await c.close()
        self.b.worker.scheduler.stop()
        self.b.worker.thread.join(2)

    async def invite(self, **kw):
        return await (await self.admin.post("/invites", json=kw)).json()

    async def token(self, **kw):
        """A paired device without cookies, like the Mac app."""
        code = (await self.invite(**kw))["code"]
        async with aiohttp.ClientSession() as s, s.post(self.http.make_url("/api/v1/pair"), json={"invite_code": code}) as r:
            self.assertEqual(r.status, 200)
            return (await r.json())["device_token"]

    async def connect(self, token, voice="off"):
        ws = await self.http.ws_connect("/ws/translate", protocols=(SUBPROTOCOL,), headers={"Authorization": f"Bearer {token}"})
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "auth.ok")
        await ws.send_json({"type": "session.start", "v": 1, "epoch": 1, "source": "en", "target": "zh-TW",
                            "mode": "voice" if voice != "off" else "captions", "voice": voice})
        return ws

    async def until(self, ws, *types):
        while (m := await ws.receive_json(timeout=3))["type"] not in types:
            pass
        return m

    # -- invitations ----------------------------------------------------------
    async def test_exchange_then_revoke_closes_the_connection_with_4003(self):
        made = await self.invite(note="小明")
        self.assertEqual(made["share"], made["code"] + "@dub.example.com")
        r = await self.http.post("/api/v1/pair", json={"invite_code": made["code"], "device_label": "MacBook"})
        token = (await r.json())["device_token"]
        self.assertEqual((await self.http.post("/api/v1/pair", json={"invite_code": made["code"]})).status, 403)
        ws = await self.connect(token)
        await self.until(ws, "session.ready")
        self.assertEqual((await self.admin.delete("/invites/" + made["code"])).status, 200)
        self.assertEqual((await self.until(ws, "error"))["code"], "revoked")
        end = await ws.receive(timeout=2)
        self.assertEqual((end.type, end.data, end.extra), (aiohttp.WSMsgType.CLOSE, 4003, "INVITE_REVOKED"))
        self.assertEqual((await self.http.get("/api/v1/me")).status, 401)
        self.assertFalse(self.b.worker.sessions)

    async def test_no_token_no_connection_and_no_management(self):
        with self.assertRaises(aiohttp.WSServerHandshakeError) as e:
            await self.http.ws_connect("/ws/translate", protocols=(SUBPROTOCOL,))
        self.assertEqual(e.exception.status, 401)
        for path in ("/invites", "/check", "/api/v1/me", "/api/v1/theater/jobs/x"):
            self.assertIn((await self.http.get(path)).status, (401, 404), path)
        self.assertEqual((await self.http.get("/theater/..%2f..%2fserver%2fgateway.py")).status, 404)

    async def test_browser_gets_a_cookie_and_not_the_token(self):
        code = (await self.invite())["code"]
        origin = str(self.http.make_url("")).rstrip("/")
        wrong = await self.http.post("/api/v1/pair", json={"invite_code": code}, headers={"Origin": "https://evil.example"})
        self.assertEqual(wrong.status, 403)
        r = await self.http.post("/api/v1/pair", json={"invite_code": code}, headers={"Origin": origin})
        self.assertNotIn("device_token", await r.json())
        self.assertIn("HttpOnly", r.headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", r.headers["Set-Cookie"])
        self.assertEqual((await (await self.http.get("/api/v1/me")).json())["tier"], "guest")

    # -- guests and the owner -----------------------------------------------------
    async def test_second_guest_is_told_to_wait(self):
        a = await self.connect(await self.token())
        await self.until(a, "session.ready")
        b = await self.connect(await self.token())
        busy = await self.until(b, "error")
        self.assertEqual((busy["code"], busy["reason"], busy["limit"]), ("busy", "guest_capacity", 1))

    async def test_owner_takes_the_voice_and_the_guest_keeps_captions(self):
        g = await self.connect(await self.token(), "kokoro")
        self.assertEqual((await self.until(g, "session.ready"))["mode"], "voice")
        owner = Client(self.b, 1)
        await self.b.ready(owner, mode="voice", voice="meijia")
        self.assertEqual((await self.until(g, "voice.unavailable"))["reason"], "owner_active")
        self.assertEqual(owner.of("session.ready")[0]["voice"], "meijia")
        self.assertEqual(sum(s.guest for s in self.b.worker.active), 1)       # still connected
        lanes = sorted(self.b.worker.scheduler.lanes, key=lambda l: l.priority)
        for l in lanes:
            l.captions.append(l.priority)
        with self.b.worker.scheduler.cond:
            self.assertEqual([self.b.worker.scheduler._pick()[2] for _ in lanes], [0, 1])

    async def test_guest_who_comes_later_gets_captions_only(self):
        await self.b.ready(Client(self.b, 1))
        g = await self.connect(await self.token(), "kokoro")
        self.assertEqual((await self.until(g, "voice.unavailable"))["reason"], "owner_active")

    async def test_owner_gets_a_place_when_all_are_taken(self):
        g = await self.connect(await self.token())
        await self.until(g, "session.ready")
        for n in (1, 2, 3):
            await self.b.ready(Client(self.b, n))
        self.assertEqual((await self.until(g, "session.closed"))["reason"], "owner_active")

    async def test_silent_guest_gives_the_place_back_after_180_seconds(self):
        g = await self.connect(await self.token())
        await self.until(g, "session.ready")
        s = next(iter(self.b.worker.active))
        s.heard -= 181
        self.b.worker.tick()
        self.assertEqual((s.state, self.b.worker.guests()), ("idle", 0))

    async def test_quota_ends_the_session(self):
        token = await self.token(daily_minutes=1)
        self.g.store.invites[0].used_seconds, self.g.store.invites[0].used_day = 59.5, self.g.store._today()
        g = await self.connect(token)
        await self.until(g, "session.ready")
        s = next(iter(self.b.worker.active))
        for span in s.segmenter.push(np.concatenate([tone(2), tone(1, 0)])):
            s._span(span)
        self.assertEqual((await self.until(g, "session.closed"))["reason"], "quota")
        self.assertEqual((await self.until(await self.connect(token), "error"))["reason"], "quota")

    # -- theater --------------------------------------------------------------------
    async def sign_in(self, client, **kw):
        await client.post("/api/v1/pair", json={"invite_code": (await self.invite(**kw))["code"]})

    async def ready(self, client, job):
        for _ in range(300):
            s = await (await client.post(f"/api/v1/theater/jobs/{job}/sync", json={"position": 0, "playing": False})).json()
            if s["state"] == "ready":
                return s
            await asyncio.sleep(0.01)
        self.fail(s)

    async def test_cast_from_the_shortcut_is_found_by_the_page(self):
        await self.sign_in(self.http, tier="owner")
        key = (await (await self.http.post("/api/v1/shortcut", json={})).json())["token"]
        bearer = {"Authorization": f"Bearer {key}"}
        r = await self.other.post("/api/v1/cast", json={"url": f"看這個 {URL}"}, headers=bearer)
        job = (await r.json())["job"]
        self.assertEqual(r.status, 201)
        self.assertEqual((await self.other.get(f"/api/v1/theater/jobs/{job}", headers=bearer)).status, 401)
        self.assertEqual((await (await self.http.get("/api/v1/cast")).json())["job"], job)
        self.assertIsNone((await (await self.http.get("/api/v1/cast")).json())["job"])

        s = await self.ready(self.http, job)
        self.assertEqual((s["title"], s["video"]), ("Test", ["sd"]))
        cue = s["cues"][0]
        self.assertAlmostEqual(cue["start"], 1, delta=0.25)
        self.assertTrue(cue["zh"].startswith("譯："))
        wav = await (await self.http.get(f"/api/v1/theater/jobs/{job}/audio/{cue['id']}.wav")).read()
        self.assertEqual(wav[:4], b"RIFF")
        self.assertIn("WEBVTT", await (await self.http.get(f"/api/v1/theater/jobs/{job}/captions.vtt")).text())
        self.assertTrue((await (await self.http.get(f"/api/v1/theater/jobs/{job}/cues.json")).json())["cues"])

    async def test_videos_are_private_to_their_viewer(self):
        await self.sign_in(self.http, tier="owner")
        await self.sign_in(self.other)
        job = (await (await self.http.post("/api/v1/theater/jobs", json={"url": URL})).json())["id"]
        for path in ("", "/cues.json", "/video"):
            self.assertEqual((await self.other.get(f"/api/v1/theater/jobs/{job}{path}")).status, 404)
        self.assertEqual((await self.http.post("/api/v1/theater/jobs", json={"url": "https://example.com/a"})).status, 403)

    async def test_summary_and_export_require_the_viewers_job(self):
        await self.sign_in(self.http, tier="owner")
        job = (await (await self.http.post("/api/v1/theater/jobs", json={"url": URL})).json())["id"]
        path = f"/api/v1/theater/jobs/{job}/"
        with mock.patch("server.summary.summarize") as summarize, mock.patch("server.summary.export") as export:
            for status in (401, 404):
                for action in ("summary", "export-obsidian"):
                    self.assertEqual((await self.other.post(path + action, json={})).status, status)
                if status == 401:
                    await self.sign_in(self.other)
            summarize.assert_not_called()
            export.assert_not_called()

    async def test_watching_owner_leaves_guests_without_voice(self):
        await self.sign_in(self.http, tier="owner")
        await self.sign_in(self.other)
        mine = (await (await self.http.post("/api/v1/theater/jobs", json={"url": URL})).json())["id"]
        theirs = (await (await self.other.post("/api/v1/theater/jobs", json={"url": URL})).json())["id"]
        self.assertEqual(self.b.worker.guests(), 1)
        await self.http.post(f"/api/v1/theater/jobs/{mine}/sync", json={"position": 1, "playing": True})
        s = await (await self.other.get(f"/api/v1/theater/jobs/{theirs}")).json()
        self.assertEqual(s["voice_note"], "owner_active")

    async def test_owner_comes_first_from_the_moment_a_video_is_sent(self):
        g = await self.connect(await self.token(), "kokoro")
        self.assertEqual((await self.until(g, "session.ready"))["mode"], "voice")
        await self.sign_in(self.http, tier="owner")
        job = (await (await self.http.post("/api/v1/theater/jobs", json={"url": URL})).json())["id"]
        self.assertEqual((await self.until(g, "voice.unavailable"))["reason"], "owner_active")
        for state, active in (("resolving", True), ("preparing", True), ("ready", False), ("error", False)):
            self.g.jobs[job].state = state       # nobody is playing it
            self.assertEqual(self.b.worker.owner_active(), active, state)

    async def test_owners_reading_ahead_comes_before_a_guests_guess(self):
        s = self.b.worker.scheduler
        await self.b.ready(Client(self.b, 1))
        g = await self.connect(await self.token())
        await self.until(g, "session.ready")
        with s.cond:                             # the models' thread waits while we look
            for l in s.lanes:
                l.partial, l.preparation = f"guess {l.priority}", None       # what the new session may still have waiting
            s.background += [mock.Mock(priority=1, urgent=0, voice=None), mock.Mock(priority=0, urgent=0, voice=None)]
            picked = [s._pick() for _ in range(4)]
        self.assertEqual([(kind, job if kind == "partial" else job.priority) for kind, _, job in picked],
                         [("partial", "guess 0"), ("background", 0), ("partial", "guess 1"), ("background", 1)])

    async def test_sync_pins_either_neural_voice_and_replaces_buffered_meijia(self):
        await self.sign_in(self.http, tier="owner")
        job = (await (await self.http.post("/api/v1/theater/jobs", json={"url": URL})).json())["id"]
        path = f"/api/v1/theater/jobs/{job}/sync"
        j = self.g.jobs[job]
        for bad in ("missing", True, [], None):
            self.assertEqual((await self.http.post(path, json={"voice": bad})).status, 400)
        await self.b.until(lambda: any(c.seconds for c in j.timeline.cues))
        for voice in ("taiwan_f", "taiwan_m"):
            await self.http.post(path, json={"voice": "meijia"})
            await self.b.until(lambda: any(c.seconds for c in j.timeline.cues))
            rev = j.timeline.rev
            result = await (await self.http.post(path, json={"voice": voice, "since": rev})).json()
            self.assertEqual((result["voice"], result["synthesis_voice"], result["voice_note"]), (voice, voice, ""))
            self.assertTrue(result["cues"])
            self.assertFalse(any(c["voice"] for c in result["cues"]))
            await self.b.until(lambda: any(c.seconds for c in j.timeline.cues))
            self.assertEqual(self.b.engine.voice, voice)

    async def test_seek_overrides_stale_position_and_reports_disjoint_coverage(self):
        await self.sign_in(self.http, tier="owner")
        self.g.media = lambda id, *_: FakeMedia(talk(120), id)
        job = (await (await self.http.post("/api/v1/theater/jobs", json={"url": URL})).json())["id"]
        path = f"/api/v1/theater/jobs/{job}/sync"
        j = self.g.jobs[job]
        await self.b.until(lambda: j.ready_until >= 30)
        for bad in (None, -1, True, "300", 1e6):
            self.assertEqual((await self.http.post(path, json={"seek_to": bad})).status, 400)
        response = await self.http.post(path, json={"voice": "taiwan_m", "position": 120, "seek_to": 300})
        self.assertFalse((await response.json())["seek_ready"])
        self.assertEqual(j.position, 300)
        await self.b.until(lambda: j.status()["seek_ready"])
        result = await (await self.http.post(path, json={"position": 300})).json()
        self.assertEqual([a for a, b in result["covered"]], [0, 296])
        self.assertEqual(result["synthesis_voice"], "taiwan_m")
        self.assertTrue(j.voice_pinned)

    async def test_sync_validates_speed_and_defaults_to_normal(self):
        await self.sign_in(self.http, tier="owner")
        job = (await (await self.http.post("/api/v1/theater/jobs", json={"url": URL})).json())["id"]
        path = f"/api/v1/theater/jobs/{job}/sync"
        for invalid in (True, 0, 3, "fast"):
            self.assertEqual((await self.http.post(path, json={"speed": invalid})).status, 400)
        self.assertEqual((await (await self.http.post(path, json={"speed": 1.5})).json())["speed"], 1.5)
        self.assertEqual((await (await self.http.post(path, json={})).json())["speed"], 1)

    async def test_health_counts_open_videos(self):
        await self.sign_in(self.http, tier="owner")
        job = (await (await self.http.post("/api/v1/theater/jobs", json={"url": URL})).json())["id"]
        self.assertEqual((self.g.health()["jobs"], self.g.health()["active"]), (1, 1))
        self.g.jobs[job].synced -= 1e4
        self.g.jobs[job].created -= 1e4
        self.assertEqual((self.g.health()["jobs"], self.g.health()["active"]), (1, 0))

    # -- what a page reports about its player ---------------------------------------
    async def test_a_report_becomes_one_line_without_anything_personal(self):
        report = {"build": "20261226n", "job": "0123456789abcdef", "event": "hold_exit", "vis": "visible", "t": 280.123, "paused": True,
                  "readyState": 4, "audioState": "interrupted", "readyUntil": 310, "lead": 29.877, "keeper": "hold", "heldMs": 5300,
                  "wantedPlaying": True, "reloadCount": 1, "err": "play:NotAllowedError"}
        path = "/api/v1/theater/telemetry"
        self.assertEqual((await self.http.post(path, json=report)).status, 401)
        await self.sign_in(self.http)
        secret = {"url": URL, "title": "secret", "token": "secret", "vis": "secret", "err": f"play:{URL}", "job": URL, "t": "secret",
                  "keeper": ["secret"], "build": "secret", "paused": "secret", "lead": float("inf")}
        self.assertEqual((await self.http.post(path, json=report)).status, 204)
        self.assertEqual((await self.http.post(path, json={**report, **secret})).status, 204)
        self.assertEqual((await self.http.post(path, json={**report, "event": "secret"})).status, 400)
        self.assertEqual((await self.http.post(path, json={**report, "x": "y" * 3000})).status, 413)
        log = self.g.root / "logs/gateway.log"
        first, second = map(json.loads, log.read_text().splitlines())
        self.assertAlmostEqual(first.pop("ts"), time.time(), delta=10)
        self.assertEqual(first, {**report, "t": 280.12, "lead": 29.88})
        self.assertEqual(set(second), set(report) - set(secret) | {"ts"})
        self.assertNotRegex(log.read_text(), "secret|youtu|http")
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    async def test_reports_are_few_and_the_log_stays_small(self):
        await self.sign_in(self.http)
        with mock.patch("server.gateway.TELEMETRY_LOG", 500):
            got = [(await self.http.post("/api/v1/theater/telemetry", json={"event": "reload"})).status for _ in range(40)]
        self.assertEqual(got, [204] * 30 + [429] * 10)
        logs = sorted((self.g.root / "logs").iterdir())
        self.assertEqual([p.name for p in logs], ["gateway.log", "gateway.log.1"])
        self.assertTrue(all(p.stat().st_size < 600 for p in logs))

    async def test_the_version_is_the_one_of_the_page(self):
        build = (await (await self.http.get("/api/v1/theater/version")).json())["build"]
        page = await (await self.http.get("/theater")).text()
        versions = []
        for name in ("index.html", "app.js", "sw.js", "manifest.json"):
            text = page if name == "index.html" else await (await self.http.get("/theater/" + name)).text()
            versions.extend(re.findall(r"\?v=(\w+)", text))
        self.assertEqual(versions, [build] * 12)
        self.assertIn('id="open-submit"', page)

    async def test_missing_programs_are_named(self):
        await self.sign_in(self.http, tier="owner")
        with mock.patch("server.gateway.missing_tools", return_value=["yt-dlp"]):
            r = await self.http.post("/api/v1/theater/jobs", json={"url": URL})
        self.assertEqual((await r.json())["error"], "missing_yt_dlp")

    async def test_paired_mac_opens_the_theater_signed_in(self):
        mac = Client(self.b, 1)
        mac.b.worker.sessions[1].info.update(route="lan", device="mac-1", name="Mac")
        mac.send(type="theater.link", url=URL)
        url = mac.of("theater.link")[0]["url"]
        self.assertRegex(url, rf"^https://dub\.example\.com/theater#ticket=[\w-]+&v={ID}$")
        ticket = url.split("ticket=")[1].split("&")[0]
        r = await self.http.post("/api/v1/login", json={"ticket": ticket})
        self.assertEqual((await r.json())["tier"], "owner")
        self.b.worker.receive(0, 1, json.dumps({"type": "devices", "ids": []}).encode())        # the Mac was removed
        self.assertEqual((await self.http.get("/api/v1/me")).status, 401)

    async def test_shortcut_is_offered_only_where_one_has_been_made(self):
        self.assertEqual((await self.http.head("/theater/livedub.shortcut")).status, 404)
        (self.g.root / "run/livedub.shortcut").write_bytes(b"AEA1signed")
        r = await self.http.get("/theater/livedub.shortcut")
        self.assertEqual((r.status, await r.read(), r.content_type), (200, b"AEA1signed", "application/octet-stream"))
        self.assertIn('attachment; filename="LiveDub.shortcut"', r.headers["Content-Disposition"])
        self.assertEqual((await self.http.head("/theater/livedub.shortcut")).status, 200)
        self.assertEqual((await self.http.get("/theater/service.json")).status, 404)

    async def test_a_shared_video_is_announced_to_the_device_that_shared_it(self):
        await self.sign_in(self.http, tier="owner")
        await self.sign_in(self.other, tier="owner")
        sent = []

        async def post(http, endpoint, headers, body):
            sent.append((endpoint, headers, body))
            return 410 if endpoint.endswith("gone") else 201

        sub, keys = browser()
        gone = {**sub, "endpoint": sub["endpoint"] + "gone"}
        for s in (gone, sub):
            self.assertEqual((await self.http.post("/api/v1/push/subscribe", json=s)).status, 201)
        other = {**sub, "endpoint": "https://fcm.googleapis.com/fcm/send/other"}
        self.assertEqual((await self.other.post("/api/v1/push/subscribe", json=other)).status, 201)
        self.assertEqual((self.g.root / "run/push.json").stat().st_mode & 0o777, 0o600)

        key = (await (await self.http.post("/api/v1/shortcut", json={})).json())["token"]
        async with aiohttp.ClientSession() as s:             # as the Shortcut: no cookie, no Origin
            with mock.patch.object(Push, "_post", staticmethod(post)):
                r = await s.post(self.http.make_url("/api/v1/cast"), json={"url": f"看這個 {URL}"},
                                 headers={"Authorization": f"Bearer {key}"})
                job = (await r.json())["job"]
                await asyncio.gather(*self.g._sending)
        self.assertEqual([e for e, *_ in sent], [gone["endpoint"], sub["endpoint"]])
        self.assertEqual(json.loads(decrypt(sent[1][2], keys)), {"url": f"/theater?url=https%3A%2F%2Fyoutu.be%2F{ID}&job={job}"})
        self.assertEqual((sent[1][1]["Content-Encoding"], sent[1][1]["TTL"]), ("aes128gcm", "600"))
        self.assertTrue(sent[1][1]["Authorization"].startswith("vapid t="))
        claims = sent[1][1]["Authorization"].split("t=")[1].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(claims + "=="))
        self.assertEqual((claims["aud"], claims["sub"]), ("https://web.push.apple.com", "mailto:livedub@example.com"))
        saved = json.loads((self.g.root / "run/push.json").read_text())
        self.assertEqual(sorted(s["endpoint"] for subs in saved.values() for s in subs), sorted([sub["endpoint"], other["endpoint"]]))

        r = await self.http.delete("/api/v1/push/subscribe", json={"endpoint": sub["endpoint"]})
        self.assertEqual(r.status, 200)
        self.assertEqual([s["endpoint"] for subs in self.g.push.devices.values() for s in subs], [other["endpoint"]])

    async def test_push_failures_are_private_and_only_expired_subscriptions_are_pruned(self):
        with mock.patch("server.worker.log") as log:
            for result in (201, 404, 410, 429, TimeoutError("private")):
                sub = browser()[0]
                self.g.push.subscribe("device", sub)
                with mock.patch.object(Push, "_post", side_effect=[result]):
                    await self.g._notify("device", "private")
                self.assertEqual(bool(Push(self.g.root / "run").devices), result not in (404, 410))
        self.assertEqual(self.g.health()["push"], {"sent": 1, "failed": 4})
        self.assertEqual(self.b.worker.stats()["counters"]["push_failed"], 4)
        self.assertEqual(log.call_args_list, [mock.call("push_failed", status=s, expired=s in (404, 410))
                                             for s in (404, 410, 429, 0)])

    async def test_a_shared_video_uses_what_the_device_last_chose(self):
        await self.sign_in(self.http, tier="owner")
        await self.http.post("/api/v1/push/subscribe", json={**browser()[0], "source": "ja", "voice": "off"})
        key = (await (await self.http.post("/api/v1/shortcut", json={})).json())["token"]
        with mock.patch.object(Push, "send", mock.AsyncMock(return_value=[])):
            r = await self.other.post("/api/v1/cast", json={"url": URL}, headers={"Authorization": f"Bearer {key}"})
            job = self.g.jobs[(await r.json())["job"]]
        self.assertEqual((job.source, job.voice), ("ja", "off"))
        await self.http.post("/api/v1/push/subscribe", json={**browser()[0], "source": "xx", "voice": ["x"]})
        self.assertEqual(self.g.push.settings(next(iter(self.g.push.devices))), {})

    async def test_push_needs_a_viewer_and_a_real_push_service(self):
        sub, _ = browser()
        r = await self.http.get("/api/v1/push/key")
        key = (await r.json())["key"]
        self.assertEqual((r.status, len(key)), (200, 87))
        self.assertEqual((await (await self.http.get("/api/v1/push/key")).json())["key"], key)      # kept
        self.assertEqual((self.g.root / "run/vapid.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual((await self.http.post("/api/v1/push/subscribe", json=sub)).status, 401)
        await self.sign_in(self.http)
        for bad in ("http://web.push.apple.com/x", "https://127.0.0.1/x", "https://web.push.apple.com.evil.example/x",
                    "https://web.push.apple.com@127.0.0.1/x", "https://web.push.apple.com:8445/x", "https://evilpush.apple.com/x"):
            self.assertEqual((await self.http.post("/api/v1/push/subscribe", json={**sub, "endpoint": bad})).status, 400, bad)
        for keys in (None, "x", {"p256dh": "AAAA", "auth": "AAAA"}):
            self.assertEqual((await self.http.post("/api/v1/push/subscribe", json={**sub, "keys": keys})).status, 400)
        r = await self.http.post("/api/v1/push/subscribe", json=sub, headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status, 403)
        self.assertEqual(self.g.push.devices, {})

    async def test_a_revoked_invitation_is_no_longer_notified(self):
        code = (await self.invite())["code"]
        await self.http.post("/api/v1/pair", json={"invite_code": code})
        await self.http.post("/api/v1/push/subscribe", json=browser()[0])
        self.assertTrue(self.g.push.devices)
        await self.admin.delete("/invites/" + code)
        self.assertEqual(self.g.push.devices, {})

    async def test_service_worker_may_cover_the_page(self):
        r = await self.http.get("/theater/sw.js?v=1")
        self.assertEqual((r.status, r.headers["Service-Worker-Allowed"], r.content_type.split("/")[1]), (200, "/theater", "javascript"))

    async def test_page_is_an_installable_app(self):
        page = await (await self.http.get("/theater")).text()
        versions = set()                         # a new address for each release, and always asked about again
        script = await self.http.get("/theater/app.js")
        for path in (*re.findall(r'"(/theater/[\w.-]+\?v=\w+)"', page), "/theater/sync.js?" + re.search(r'sync\.js\?(v=\w+)', await script.text())[1]):
            r = await self.http.get(path)
            self.assertEqual((r.status, r.headers["Cache-Control"]), (200, "no-cache"), path)
            versions.add(path.split("?")[1])
        self.assertEqual((len(versions), (await self.http.get("/theater")).headers["Cache-Control"]), (1, "no-cache"))
        for part in ("viewport-fit=cover", "apple-mobile-web-app-capable", "/theater/manifest.json", "playsinline"):
            self.assertIn(part, page)
        m = json.loads(await (await self.http.get("/theater/manifest.json")).text())
        self.assertEqual(m["display"], "standalone")
        for icon in m["icons"]:
            self.assertEqual(icon["src"].split("?")[-1], next(iter(versions)))
            self.assertEqual((await self.http.get(icon["src"])).status, 200)
