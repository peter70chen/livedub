"""A video never stops half way without a word, and no program outlives its use. The decoders here are real processes:
what went wrong was between asyncio and the pipe of an ffmpeg that is far enough ahead."""
import asyncio
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import aiohttp

from server import theater
from server.gateway import SUBPROTOCOL, Gateway
from server.theater import Decoder, Job
from server.worker import Pipe
from tests.fakes import Bench, FakeEngine
from tests.test_theater import ID, FakeMedia, talk

ENDLESS = "exec cat /dev/zero"


async def program(script):
    return Decoder(await theater.spawn("/bin/sh", "-c", script, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                       stderr=asyncio.subprocess.DEVNULL, limit=1 << 18))


async def parked(script=ENDLESS):
    """As ffmpeg is when it has been far enough ahead for a while: the buffer is full and the pipe is not read any more."""
    d = await program(script)
    await d.read(2)
    while not d.process.stdout._paused:
        await asyncio.sleep(0.005)
    return d


def exists(pid):
    """Also true for a zombie."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class Playing(FakeMedia):
    """The sound comes from a program, as with ffmpeg. `faults`: what the next programs do after so many seconds."""

    def __init__(self, sound, *a):
        super().__init__(sound, *a)
        self.pids, self.faults = [], []
        self.raw = self.folder / "sound"
        self.raw.write_bytes((sound * 32767).astype("<i2").tobytes())

    async def open(self, start):
        self.opened.append(start)
        read = f"tail -c +{int(start * 16000) * 2 + 1} {self.raw}"
        if self.faults:
            seconds, then = self.faults.pop(0)
            d = await program(f"{read} | head -c {int(seconds * 16000) * 2}; {then}")
        else:
            d = await program("exec " + read)
        self.pids.append(d.process.pid)
        return d


class Stalls(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b, self.jobs = Bench(FakeEngine(chunk_s=0.2)), []
        self.set(RETRY=0.01, WATCH=0.02)
        logged = mock.patch("server.worker.log", lambda code, **f: self.log.append((code, f)))
        self.log = []
        logged.start()
        self.addCleanup(logged.stop)

    def set(self, **values):
        for name, value in values.items():
            p = mock.patch.object(theater, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def asyncTearDown(self):
        for j in self.jobs:
            await asyncio.wait_for(j.close(), 5)
        self.assertFalse(theater._children)
        self.b.worker.scheduler.stop()
        self.b.worker.thread.join(2)

    def job(self, media, **kw):
        j = Job(self.b.worker, media, "j", "owner", "i", False, voice="off", **kw)
        self.jobs.append(j)
        j.start()
        return j

    def assertWhole(self, j, n):
        self.assertEqual([round(c.start) for c in j.timeline.cues], [3 * i + 1 for i in range(n)])


class RecoveryTests(Stalls):
    async def test_a_jump_away_from_a_full_decoder_is_followed(self):
        """The bug: ffmpeg was killed, and then waited for without end."""
        j = self.job(Playing(talk(100)))
        await self.b.until(lambda: j.ready_until >= 30)
        await asyncio.sleep(0.1)
        j.sync(200, True)
        await self.b.until(lambda: j.ready_until > 215)
        self.assertEqual(j.media.opened, [0, 200])
        self.assertFalse(exists(j.media.pids[0]))

    async def test_a_picture_that_waits_gets_what_it_waits_for(self):
        """Whatever the page says about playing. And a decoder that was closed meanwhile is opened again."""
        self.set(PARK=0.2)
        for playing in (True, False):
            j = self.job(Playing(talk(100)))
            j.sync(0, playing)
            await self.b.until(lambda: j.ready_until >= 30)
            await self.b.until(lambda: not exists(j.media.pids[0]), 5)       # stood still for long: ffmpeg is given back
            at = j.ready_until
            j.sync(at - 0.3, playing)            # the picture has come to the end of what is there, and waits
            await self.b.until(lambda: j.ready_until > at + 25, 5)
            self.assertEqual(j.media.opened, [0, at])

    async def test_captions_are_urgent_only_when_the_viewer_is_about_to_run_out(self):
        asked, background = [], self.b.worker.background

        async def note(steps, guest, voice=None, urgent=0, **more):
            asked.append((urgent, j.ready_until - j.position))
            return await background(steps, guest, voice, urgent, **more)
        self.b.worker.background = note
        j = self.job(Playing(talk(20)))
        await self.b.until(lambda: j.ready_until >= 30)
        self.assertTrue(all(u == 2 * (lead < theater.READY) for u, lead in asked[1:]))       # the first one loads the voice
        self.assertEqual({u for u, _ in asked}, {2, 0})
        j.state = "ready"                        # it plays: what is left must outlast a sentence that is not over yet
        asked.clear()
        j.sync(25, True)
        await self.b.until(lambda: j.ready_until >= 55)
        self.assertTrue(all(u == (lead < theater.READY) + (lead < theater.READY + theater.LONGEST) for u, lead in asked))
        self.assertLessEqual({1, 0}, {u for u, _ in asked})

    async def test_a_silent_connection_is_given_up_and_read_again(self):
        self.set(SILENT=0.3)
        m = Playing(talk(8))
        m.faults = [(7.5, "sleep 60"), (4, "sleep 60")]
        j = self.job(m)
        await self.b.until(lambda: j.ready_until > m.duration - 0.1, 5)
        self.assertWhole(j, 8)
        self.assertEqual((len(m.opened), j.error), (3, ""))
        self.assertFalse([p for p in m.pids if exists(p)])
        self.assertEqual([c for c, _ in self.log], ["theater_interrupted"] * 2)

    async def test_an_early_end_reported_as_success_is_read_again(self):
        m = Playing(talk(8))
        m.sounding = m.duration                  # YouTube has said how long the sound is
        open_ = m.open

        async def cut(at):                       # at the same place more often than a sound of unknown length is believed
            m.faults = [(max(0.0, 7.5 - at), "exit 0")] if len(m.opened) < 4 else []
            return await open_(at)
        m.open = cut
        j = self.job(m)
        await self.b.until(lambda: j.ready_until > m.duration - 0.1, 5)
        self.assertWhole(j, 8)
        self.assertEqual(len(m.opened), 5)

    async def test_a_sound_that_never_goes_on_is_an_error_and_not_the_end(self):
        m = Playing(talk(8))
        m.sounding, open_ = m.duration, m.open

        async def cut(at):                       # always ends at 7.5 s
            m.faults = [(max(0.0, 7.5 - at), "exit 0")]
            return await open_(at)
        m.open = cut
        j = self.job(m)
        await self.b.until(lambda: j.state == "error", 5)
        self.assertEqual((j.error, len(m.opened)), ("audio_interrupted", theater.BREAKS + 1))
        self.assertLessEqual(j.ready_until, 7.5)
        self.assertIn(("theater_failed", {"error": "audio_interrupted", "at": 0}), self.log)

    async def test_sound_shorter_than_the_picture_ends_at_the_first_attempt(self):
        m = Playing(talk(3))
        m.sounding, m.duration = m.duration, 30.0
        j = self.job(m)
        await self.b.until(lambda: j.ready_until >= 29.9)
        self.assertEqual((len(m.opened), j.error), (1, ""))

    async def test_watchdog_replaces_a_reader_that_stands_still(self):
        self.set(STALL=0.3, SLOW_STALL=0.3)
        m = Playing(talk(8))
        open_, hung = m.open, []

        async def once(at):
            d = await open_(at)
            if not hung:                         # no limit of its own: only the watchdog can end this
                read = d.read

                async def stuck(seconds):
                    if len(hung) < 2:
                        hung.append(1)
                        return await read(seconds)
                    await asyncio.Event().wait()
                d.read = stuck
            return d
        m.open = once
        j = self.job(m)
        await self.b.until(lambda: j.ready_until > m.duration - 0.1, 5)
        self.assertWhole(j, 8)
        self.assertEqual((len(m.opened), j.error), (2, ""))
        self.assertFalse(exists(m.pids[0]))
        self.assertEqual(self.log[0][0], "theater_stalled")

    async def test_watchdog_gives_up_with_an_error(self):
        self.set(STALL=0.05, SLOW_STALL=0.05)
        m = Playing(talk(8))

        async def never(at):
            m.opened.append(at)
            await asyncio.Event().wait()
        m.open = never
        j = self.job(m)
        await self.b.until(lambda: j.state == "error", 5)
        self.assertEqual((j.error, len(m.opened)), ("stalled", theater.BREAKS + 1))

    async def test_no_memory_is_said_in_the_end(self):
        self.set(NO_MEMORY=0.0)
        j = self.job(Playing(talk(3)))
        with mock.patch.object(self.b.worker, "_fits", lambda *_: False):
            await self.b.until(lambda: j.state == "error")
        self.assertEqual(j.error, "server_busy")

    async def test_new_addresses_are_asked_for_when_it_breaks_again(self):
        m, asked = Playing(talk(8)), []

        async def resolve(): asked.append(len(m.opened))
        m.resolve, m.sounding, m.faults = resolve, m.duration, [(7.5, "exit 1"), (0, "exit 1"), (0, "exit 1")]
        j = self.job(m)
        await self.b.until(lambda: j.ready_until > m.duration - 0.1, 5)
        self.assertEqual(asked[0], 0)
        self.assertEqual(asked[1:], [2])


class LookaheadTests(Stalls):
    async def test_the_reader_waits_and_goes_on_with_every_report(self):
        j = self.job(Playing(talk(40)))
        for at in (0, 20, 45, 70):
            j.sync(at, True)
            began = time.monotonic()
            await self.b.until(lambda: j.ready_until >= at + 30)
            self.assertLess(time.monotonic() - began, 1)
            await asyncio.sleep(0.05)
            self.assertLess(j.ready_until, at + 45)
        self.assertEqual(j.media.opened, [0])

    async def test_a_phone_that_comes_back_after_minutes_is_read_for_at_once(self):
        now = [1000.0]
        j = self.job(Playing(talk(60)), clock=lambda: now[0] + time.monotonic())
        j.sync(10, True)
        await self.b.until(lambda: j.ready_until >= 40)
        now[0] += 300                            # locked: no report
        self.assertFalse(j.open)
        await self.b.until(lambda: not theater._children)       # and nothing keeps running for it
        before = j.ready_until
        j.sync(before - 0.3, True)               # exactly where the picture waits for the translation
        await self.b.until(lambda: j.ready_until >= before + 28)
        starts = [round(c.start) for c in j.timeline.cues]
        self.assertEqual(starts, [10 + 3 * i for i in range(len(starts))])      # nothing twice, nothing missing
        self.assertEqual(j.error, "")

    async def test_a_paused_video_gives_its_ffmpeg_back(self):
        self.set(PARK=0.1)
        j = self.job(Playing(talk(40)))
        await self.b.until(lambda: j.ready_until >= 30 and not theater._children)
        self.assertTrue(j.open)
        self.assertFalse(exists(j.media.pids[0]))
        j.sync(25, True)
        await self.b.until(lambda: j.ready_until >= 55)

    async def test_a_viewer_inside_a_long_sentence_has_not_jumped(self):
        """Without a translation the picture goes on by itself; the reader must not begin anew at every report."""
        run = theater.Run(0.0, mock.Mock(position=6 * 16000), None)
        for at, reached in ((0, True), (3, True), (6, True), (9.9, True), (30, False)):
            self.assertEqual(run.reaches(at), reached, at)
        run.done = 5.0
        self.assertFalse(run.reaches(2))


class CleanupTests(Stalls):
    async def test_a_full_decoder_is_ended_and_reaped(self):
        d = await parked()
        began = time.monotonic()
        await asyncio.wait_for(d.close(), 3)
        self.assertLess(time.monotonic() - began, 1)
        self.assertFalse(exists(d.process.pid))  # not even a zombie
        await d.close()                          # again does no harm

    async def test_a_program_that_ignores_the_signal_is_killed_with_all_it_has_started(self):
        with tempfile.TemporaryDirectory() as folder:
            note = Path(folder) / "pid"
            d = await parked(f"trap '' TERM; (trap '' TERM; cat /dev/zero) & echo $! > {note}; while :; do sleep 60; done")
            grandchild = int(note.read_text())
            await asyncio.wait_for(d.close(), 3)
            self.assertFalse(exists(d.process.pid))
            await self.b.until(lambda: not exists(grandchild))

    async def test_closing_goes_on_when_whoever_asked_is_cancelled(self):
        d = await parked("trap '' TERM; cat /dev/zero")
        task = asyncio.create_task(d.close())
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self.b.until(lambda: not theater._children)
        self.assertFalse(exists(d.process.pid))

    async def test_closing_a_video_at_any_moment_leaves_nothing(self):
        media = []
        for wait in (0, 0.01, 0.03, 0.08, 0.3):
            m = Playing(talk(100))
            media.append(m)
            j = Job(self.b.worker, m, "j", "owner", "i", False, voice="off")
            j.start()
            await asyncio.sleep(wait)
            await asyncio.wait_for(j.close(), 3)
        self.assertTrue(any(m.pids for m in media))
        self.assertFalse([p for m in media for p in m.pids if exists(p)])
        self.assertFalse(theater._children)

    async def test_ffmpeg_gives_up_on_a_dead_connection_before_we_do(self):
        calls = []

        async def spawn(*args, **_): calls.append(args)
        with mock.patch.object(theater, "spawn", spawn):
            await Decoder.start("ffmpeg", "https://r1.googlevideo.com/x", 5)
            await Decoder.start("ffmpeg", "/tmp/video.mp4", 5)
        net, local = calls
        self.assertLess(int(net[net.index("-rw_timeout") + 1]) / 1e6, theater.SILENT)
        self.assertLess(net.index("-reconnect"), net.index("-i"))
        self.assertNotIn("-reconnect", local)
        self.assertLess(theater.SILENT, theater.STALL)

    async def test_an_expired_address_is_replaced_before_it_is_used(self):
        with tempfile.TemporaryDirectory() as folder:
            y, used = theater.YouTube(ID, Path(folder), Path(folder)), []
            y.sound = {"url": f"https://r1.googlevideo.com/x?dur=483.2&expire={int(time.time()) - 5}"}
            self.assertEqual(y.sounding, 483.2)

            async def resolve(): y.sound = {"url": f"https://r1.googlevideo.com/y?expire={int(time.time()) + 9999}"}

            async def start(_, source, at): used.append(source)
            y.resolve = resolve
            with mock.patch.object(Decoder, "start", start):
                await y.open(0)
                await y.open(0)
            self.assertEqual([u.split("?")[0][-1] for u in used], ["y", "y"])
            self.assertEqual(y.sounding, 0.0)


class StopTests(Stalls):
    async def test_gateway_stops_at_once_with_a_full_decoder_and_a_paused_player(self):
        with tempfile.TemporaryDirectory() as folder, socket.socket() as s, \
                mock.patch("server.gateway.missing_tools", return_value=[]):
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            s.close()
            root, media = Path(folder), Playing(talk(100))
            (root / "run").mkdir()
            media.file = root / "video.mp4"
            with media.file.open("wb") as f:
                f.truncate(1 << 28)              # more than any socket buffer takes
            g = Gateway(self.b.worker, root, {"gateway_port": port}, media=lambda *_: media)
            await g.start()
            _, code = g.store.create("", 7, 0, "owner")
            base = f"http://127.0.0.1:{port}/api/v1/"
            async with aiohttp.ClientSession() as http:
                token = (await (await http.post(base + "pair", json={"invite_code": code})).json())["device_token"]
                me = {"Authorization": "Bearer " + token}
                made = await http.post(base + "theater/jobs", json={"url": "https://youtu.be/" + ID, "voice": "off"}, headers=me)
                j = g.jobs[(await made.json())["id"]]
                players = [await http.get(base + f"theater/jobs/{j.id}/video", headers=me) for _ in range(3)]
                await self.b.until(lambda: j.ready_until >= 30)
                await asyncio.sleep(0.1)
                app = await http.ws_connect(f"http://127.0.0.1:{port}/ws/translate", protocols=(SUBPROTOCOL,), headers=me)
                began = time.monotonic()         # the app never reads, so it does not answer the goodbye either
                await asyncio.wait_for(g.stop(), 3)
                self.assertLess(time.monotonic() - began, 1.5)
                await app.close()
                for p in players:
                    p.close()
            self.assertFalse(theater._children)
            self.assertFalse([p for p in media.pids if exists(p)])

    async def test_a_relay_that_has_gone_is_no_exception(self):
        failed = []
        with mock.patch.object(threading, "excepthook", failed.append):
            r, w = os.pipe()
            os.close(r)
            p = Pipe(w)
            p.send(0, 1, json.dumps({}).encode())
            await self.b.until(lambda: p.broken)
            for _ in range(100):
                p.send(0, 1, b"x" * 65536)       # more than Pipe.LIMIT: must not end us as "relay_not_reading"
            os.close(w)
        self.assertFalse(failed)
        self.assertIn(("relay_pipe_closed", {"error": "BrokenPipeError"}), self.log)


if __name__ == "__main__":
    unittest.main()
