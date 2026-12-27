import asyncio
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from server import theater, wire
from server.theater import Decoder, Job, Timeline, choose, sentences, spread, video_id
from tests.fakes import Bench, FakeEngine, tone

ID = "dQw4w9WgXcQ"


class FakeMedia:
    """A video as an array of loudness. Remembers where reading began."""
    root = "/nonexistent"

    def __init__(self, sound, id=ID, *_):
        self.pcm, self.id, self.duration = sound, id, len(sound) / 16000
        self.title, self.language, self.file = "Test", "en", None
        self.direct = self.sound = {"url": "x"}
        self.opened = []
        self.breaks = []                         # the connection is lost at these seconds, once each
        self.folder = Path(tempfile.mkdtemp())

    playable = True
    async def resolve(self): pass
    async def fetch(self): pass

    async def open(self, start):
        self.opened.append(start)
        media, at = self, int(start * 16000)

        class D:
            failed = False

            async def read(self, seconds):
                nonlocal at
                if media.breaks and at <= media.breaks[0] * 16000 < at + int(seconds * 16000):
                    self.failed = True
                    return media.pcm[at:int(media.breaks.pop(0) * 16000)]
                out = media.pcm[at:at + int(seconds * 16000)]
                at += len(out)
                return out

            async def close(self): pass
        return D()


def talk(n, seconds=2.0, pause=1.0):
    """n sentences, one every seconds + pause."""
    return np.concatenate([np.concatenate([tone(pause, 0), tone(seconds)]) for _ in range(n)] + [tone(1, 0)])


class TimelineTests(unittest.TestCase):
    def test_coverage_and_gaps(self):
        t = Timeline()
        t.cover(0, 10); t.cover(20, 30)
        self.assertEqual((t.gap(5), t.gap(15), t.gap(20), t.limit(10)), (10, 15, 30, 20))
        t.cover(10, 20)
        self.assertEqual(t.covered, [(0, 30)])

    def test_voice_is_fitted_to_the_room_before_the_next_cue(self):
        t = Timeline()
        a, b = t.add(0, 3, "a", "甲"), t.add(3, 6, "b", "乙")
        t.voiced(a, 3.3); t.voiced(b, 20)
        self.assertEqual(t.rate(a), 1.1)
        self.assertEqual(t.rate(b), 1.0)         # nothing after it
        t.voiced(a, 9)
        self.assertEqual(t.rate(a), 1.22)        # never faster than that

    def test_changes_are_sent_once_and_again_when_the_voice_is_there(self):
        t = Timeline()
        a = t.add(5, 6, "a", "甲"); t.add(1, 2, "b", "乙")
        self.assertEqual([c.start for c in t.cues], [1, 5])
        first, rev = t.since(0)
        self.assertEqual((len(first), t.since(rev)[0]), (2, []))
        t.voiced(a, 1)
        self.assertEqual([(c["id"], c["voice"]) for c in t.since(rev)[0]], [(a.id, True)])

    def test_vtt(self):
        t = Timeline()
        t.add(3661.5, 3663, "a <b> & c", "甲-->乙")
        self.assertIn("01:01:01.500 --> 01:01:03.000\n甲--&gt;乙\na &lt;b&gt; &amp; c\n", t.vtt())

    def test_sentences_and_their_share_of_time(self):
        self.assertEqual(sentences("Yes. This is the first sentence. And here is the second one. Ok.", "en"),
                         ["Yes. This is the first sentence.", "And here is the second one. Ok."])
        self.assertEqual(spread(["aa", "bbbbbb"], 10, 18), [(10, 12), (12, 18)])


class LinkTests(unittest.TestCase):
    def test_video_ids(self):
        for text in (f"https://www.youtube.com/watch?v={ID}&t=1", f"看看這部 https://youtu.be/{ID}?si=abc 很棒", f"https://youtube.com/shorts/{ID}",
                     f"https://m.youtube.com/live/{ID}?x=1", f"youtu.be/{ID}"):
            self.assertEqual(video_id(text), ID, text)
        for text in ("https://example.com/watch?v=" + ID, f"https://youtube.com.evil.com/watch?v={ID}", "https://youtu.be/--exec", "file:///etc/passwd",
                     f"https://www.youtube.com/@{ID}", ""):
            self.assertIsNone(video_id(text), text)

    def test_original_sound_is_chosen_over_dubbed_tracks(self):
        def f(**k): return {"protocol": "https", "url": "https://r1.googlevideo.com/x", **k}
        formats = [f(vcodec="none", acodec="mp4a.40.2", abr=130, language_preference=-1, language="de"),
                   f(vcodec="none", acodec="mp4a.40.2", abr=48, language_preference=10, language="en"),
                   f(vcodec="none", acodec="opus", abr=160, language_preference=10),
                   f(vcodec="avc1.42001E", acodec="mp4a.40.2", height=360),
                   {**f(vcodec="avc1", acodec="mp4a", height=720), "url": "http://169.254.169.254/"}]
        both, sound = choose({"formats": formats}, 720)
        self.assertEqual((both["height"], sound["abr"]), (360, 48))


class JobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b = Bench(FakeEngine(chunk_s=0.2))
        self.jobs = []
        p = mock.patch.object(theater, "RETRY", 0.01)
        p.start()
        self.addCleanup(p.stop)

    async def asyncTearDown(self):
        for j in self.jobs:
            await j.close()
        self.b.worker.scheduler.stop()
        self.b.worker.thread.join(2)

    def job(self, sound, **kw):
        j = Job(self.b.worker, FakeMedia(sound), "j", "owner", "i", kw.pop("guest", False), **{"voice": "kokoro", **kw})
        self.jobs.append(j)
        j.start()
        return j

    async def translated(self, *outputs):
        j = Job(self.b.worker, FakeMedia(talk(1)), "j", "owner", "", False)
        run = theater.Run(0, None, None)
        run.context.append(("Before.", "之前。"))
        self.b.engine.translate = mock.Mock(side_effect=outputs)
        await j._translate(run, "100,000 chips", "en", 0, 3)
        self.assertEqual(len(j.timeline.cues), 1)
        self.assertEqual(j.timeline.cues[0].src, "100,000 chips")
        return j, run

    async def test_number_retry_normalizes_only_the_prompt(self):
        j, run = await self.translated("1萬顆", "十萬顆")
        self.assertEqual(self.b.engine.translate.call_args_list, [
            mock.call("100,000 chips", "en", (("Before.", "之前。"),), "j", hint=""),
            mock.call("10萬 chips", "en", (), "j", hint="")])
        self.assertEqual(self.b.worker.counters["theater_num_mismatch"], 1)
        self.assertEqual(j.timeline.cues[0].zh, "十萬顆")
        self.assertEqual(run.context[-1], ("100,000 chips", "十萬顆"))

    async def test_persistent_mismatch_shows_first_translation_without_remembering_it(self):
        j, run = await self.translated("1萬顆", "5萬顆")
        self.assertEqual(self.b.worker.counters["theater_num_mismatch_after_retry"], 1)
        self.assertEqual(j.timeline.cues[0].zh, "1萬顆")
        self.assertEqual(run.context, [("Before.", "之前。")])

    async def test_rejected_retry_can_recover(self):
        j, run = await self.translated(theater.RejectedText("empty"), "10萬顆")
        self.b.engine.translate.assert_called_with("100,000 chips", "en", (), "j", hint="")
        self.assertEqual(self.b.worker.counters["theater_rejected_empty"], 1)
        self.assertEqual(run.context[-1], ("100,000 chips", "10萬顆"))

    async def test_rejected_twice_shows_source_without_waiting_for_voice(self):
        j, run = await self.translated(theater.RejectedText("truncated"), theater.RejectedText("untranslated"))
        self.assertEqual(self.b.worker.counters["theater_rejected_truncated"], 1)
        self.assertEqual(self.b.worker.counters["theater_rejected_untranslated"], 1)
        self.assertEqual(j.timeline.cues[0].zh, "100,000 chips")
        self.assertEqual(run.context, [("Before.", "之前。")])
        j.timeline.cover(0, j.media.duration)
        self.assertTrue(j._enough())
        self.assertIsNone(j._next_silent())

    async def test_rejection_and_mismatch_share_one_retry(self):
        j, run = await self.translated(theater.RejectedText("empty"), "1萬顆")
        self.assertEqual(self.b.engine.translate.call_count, 2)
        self.assertEqual(j.timeline.cues[0].zh, "1萬顆")
        self.assertEqual(run.context, [("Before.", "之前。")])

    async def test_hallucination_is_counted(self):
        self.b.engine.script[0.5] = ["no no no no no"]
        j = self.job(talk(1))
        await self.b.until(lambda: j.ready_until >= j.media.duration)
        self.assertEqual(self.b.worker.counters["theater_hallucination"], 1)
        self.assertFalse(j.timeline.cues)

    async def test_context_grows_to_three_then_keeps_last_two(self):
        self.b.engine.script[0.5] = [f"Sentence {i}." for i in range(6)]
        j = self.job(talk(6))
        await self.b.until(lambda: len(j.timeline.cues) == 6)
        pairs = [(c.src, c.zh) for c in j.timeline.cues]
        self.assertEqual(self.b.engine.contexts, [(), tuple(pairs[:1]), tuple(pairs[:2]), tuple(pairs[:3]),
                                                  tuple(pairs[2:4]), tuple(pairs[2:5])])

    async def test_cues_are_where_the_speech_is(self):
        j = self.job(talk(4))
        await self.b.until(lambda: len(j.timeline.cues) == 4 and all(c.seconds for c in j.timeline.cues))
        for n, c in enumerate(j.timeline.cues):
            self.assertAlmostEqual(c.start, 3 * n + 1, delta=0.25)     # the segmenter keeps 0.2 s before the first word
            self.assertAlmostEqual(c.end, 3 * n + 3, delta=0.1)
        self.assertEqual(j.status()["state"], "ready")
        self.assertAlmostEqual(j.ready_until, j.media.duration, delta=0.01)
        self.assertAlmostEqual(j.timeline.cues[0].seconds, 0.6, delta=0.01)

    async def test_playback_may_begin_before_the_whole_video_is_read(self):
        j = self.job(talk(100))
        await self.b.until(lambda: j.status()["state"] == "ready")
        await asyncio.sleep(0.4)
        self.assertLess(j.ready_until, 40)       # 30 s ahead and no further
        self.assertGreater(j.ready_until, 6)

    async def test_summary_fills_past_and_future_holes_without_moving_the_player(self):
        for creator in (False, True):
            with self.subTest(creator=creator):
                lines = [theater.subtitles.Line(t + 1, t + 3, f"Line {t}.") for t in range(0, 120, 3)]
                with mock.patch.object(theater.subtitles, "load", return_value=lines if creator else []):
                    j = self.job(talk(40), voice="off")
                    await self.b.until(lambda: j.ready_until >= 30)
                    j.sync(64, False, seek=True)
                    await self.b.until(lambda: j.ready_until >= 94)
                    self.assertEqual(len(j.timeline.covered), 2)
                    j.request_transcript()
                    await self.b.until(lambda: j.timeline.gap(0) >= j.media.duration)
                    self.assertEqual(j.position, 64)
                    self.assertFalse(j.playing)
                    self.assertEqual([round(c.start) for c in j.timeline.cues], list(range(1, 120, 3)))
                    self.assertEqual(j.timeline.covered, [(0, j.media.duration)])

    async def test_a_jump_is_followed_and_nothing_is_read_twice(self):
        j = self.job(talk(100))
        await self.b.until(lambda: j.ready_until >= 30)
        j.sync(200, True)
        await self.b.until(lambda: j.ready_until > 210)
        self.assertEqual(j.media.opened, [0, 200])
        self.assertFalse([c for c in j.timeline.cues if 40 < c.start < 199])
        j.sync(25, True)
        await self.b.until(lambda: j.ready_until > 50)
        self.assertEqual(len(j.media.opened), 3)
        starts = [round(c.start) for c in j.timeline.cues]
        self.assertEqual(len(starts), len(set(starts)))

    async def test_seek_preroll_asr_and_creator_track_keep_earlier_audio(self):
        for creator in (False, True):
            with self.subTest(creator=creator):
                lines = [theater.subtitles.Line(t, t + 3, f"Line {t}.") for t in range(0, 360, 3)]
                with mock.patch.object(theater.subtitles, "load", return_value=lines if creator else []):
                    j = self.job(talk(120), voice="taiwan_f")
                    j.timeline.cover(0, 150)
                    early = j.timeline.add(120, 123, "Earlier.", "之前。")
                    j.sync(120, False)
                    await self.b.until(lambda: early.seconds and j.status()["state"] == "ready")
                    wav = await j.sound(early.id, 1)
                    j.sync(300, False, seek=True)
                    self.assertFalse(j.status()["seek_ready"])
                    await self.b.until(lambda: j.status()["seek_ready"])
                    self.assertEqual(j.media.opened, [] if creator else [296])
                    self.assertFalse(any(150 <= c.start < 294 for c in j.timeline.cues))
                    if creator:
                        self.assertEqual(j.timeline.cues[1].src, "Line 294.")
                    self.assertTrue(await j.sound(j.status()["seek_voice"], 1))
                    data = json.loads((j.media.folder / "cues.json").read_text())
                    self.assertEqual(data["covered"][0], [0, 150])
                    self.assertIn(data["covered"][1][0], (294, 296))
                    self.assertEqual(data["cues"][0]["id"], early.id)
                    j.sync(120, False, seek=True)
                    self.assertTrue(j.status()["seek_ready"])
                    self.assertEqual(await j.sound(early.id, 1), wav)
                    self.assertEqual(j.media.opened, [] if creator else [296])

    async def test_taiwan_voices_never_substitute_under_pressure_or_on_seek(self):
        for voice in ("taiwan_f", "taiwan_m"):
            now = 0
            j = Job(self.b.worker, FakeMedia(talk(1)), "j", "owner", "i", False, voice=voice, clock=lambda: now)
            self.jobs.append(j)
            j.state, j.media.duration = "ready", 500
            j.timeline.cover(0, 500)
            j.timeline.add(0, 500, "line", "字")
            for target in (0, 300, 120):
                if target:
                    j.pin_voice(voice)
                    j.sync(target, False, seek=True)
                    self.assertTrue(j.voice_pinned)
                j.voice_samples.extend([1] * 5)
                for t in range(30):
                    now += 1
                    j.sync(target + t, True)
                    self.assertEqual(j.synthesis_voice, voice)

    async def test_live_voice_takes_the_model_and_the_theater_waits(self):
        j = self.job(talk(3))
        await self.b.until(lambda: j.timeline.cues and j.timeline.cues[0].seconds)
        from tests.fakes import Client
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="meijia")
        self.assertEqual(j.voice_note, "live_session")
        self.assertEqual(self.b.engine.voice, "meijia")
        j.pin_voice("taiwan_m")
        self.assertEqual((j.synthesis_voice, j.voice_note), ("taiwan_m", "live_session"))
        self.b.worker.receive(c.conn, wire.CLOSE, b"")
        await self.b.until(lambda: j.timeline.cues[0].seconds)
        self.assertEqual((self.b.engine.voice, j.voice_note), ("taiwan_m", ""))

    async def test_failure_of_one_video_is_reported(self):
        j = self.job(talk(1))
        j.media.duration = 100.0
        j.sync(50, True)
        await self.b.until(lambda: j.state == "error")
        self.assertEqual(j.error, "audio_unavailable")

    async def test_lost_connection_is_read_again_from_where_it_broke(self):
        j = self.job(talk(8))
        j.media.breaks = [7.5, 13.2]
        await self.b.until(lambda: len(j.timeline.cues) == 8)
        await self.b.until(lambda: j.ready_until > j.media.duration - 0.1)
        self.assertEqual([round(c.start) for c in j.timeline.cues], [3 * n + 1 for n in range(8)])
        self.assertEqual((len(j.media.opened), j.error), (3, ""))
        self.assertLessEqual(j.media.opened[1], 7.5)

    async def test_nothing_after_a_break_counts_as_read(self):
        with mock.patch.object(theater, "RETRY", 60):
            j = self.job(talk(8))
            j.media.breaks = [7.5]
            await self.b.until(lambda: j.breaks)
            self.assertLessEqual(j.ready_until, 7.5)

    async def test_connection_that_always_breaks_is_reported(self):
        j = self.job(talk(8))
        j.media.breaks = [7.5] * 50
        await self.b.until(lambda: j.state == "error")
        self.assertEqual((j.error, len(j.media.opened)), ("audio_interrupted", theater.BREAKS + 1))

    async def test_sound_that_is_shorter_than_the_picture_is_no_error(self):
        j = self.job(talk(3))
        j.media.duration = 30.0
        await self.b.until(lambda: j.ready_until >= 29.9)
        self.assertEqual((len(j.timeline.cues), j.error), (3, ""))

    async def test_voices_are_on_disk_and_go_with_the_video(self):
        j = self.job(talk(3))
        await self.b.until(lambda: j.timeline.cues and all(c.seconds for c in j.timeline.cues) and len(j.timeline.cues) == 3)
        files = [j.media.folder / f"cue-{c.id}.pcm" for c in j.timeline.cues]
        self.assertEqual([f.stat().st_size for f in files], [int(0.6 * 24000) * 2] * 3)
        self.assertFalse([k for k, v in vars(j).items() if isinstance(v, dict) and v])       # none in memory
        self.assertEqual((await j.sound(j.timeline.cues[0].id, 1))[44:], files[0].read_bytes())
        files[1].unlink()
        self.assertIsNone(await j.sound(j.timeline.cues[1].id, 1))
        await j.close()
        self.assertFalse(j.media.folder.exists())

    async def test_missing_seek_wav_is_rebuilt_and_old_revision_rejected(self):
        j = self.job(talk(3), voice="taiwan_m")
        await self.b.until(lambda: j.ready_until > 6 and j.timeline.cues[0].seconds)
        first = j.timeline.cues[0]
        j.sync(first.start, False, seek=True)
        self.assertTrue(j.status()["seek_ready"])
        old = first.rev
        j._voice_file(first.id).unlink()
        self.assertIsNone(await j.sound(first.id, 1, old))
        self.assertFalse(j.status()["seek_ready"])
        await self.b.until(lambda: j.status()["seek_ready"])
        self.assertEqual(first.audio_voice, "taiwan_m")
        self.assertIsNone(await j.sound(first.id, 1, old))
        self.assertTrue(await j.sound(first.id, 1, first.rev))

    async def test_owner_interrupts_the_sentence_of_a_guest(self):
        w, order = self.b.worker, []

        def sentence(name, steps):
            for _ in range(steps):
                order.append(name)
                time.sleep(0.002)
                yield
            return name
        guest = asyncio.create_task(w.background(sentence("guest", 5000), True, "kokoro"))
        await self.b.until(lambda: order)
        self.assertEqual(await asyncio.wait_for(w.background(sentence("owner", 3), False, "kokoro"), 1), "owner")
        self.assertIsNone(await asyncio.wait_for(guest, 1))      # told to ask again
        self.assertEqual(order[-1], "owner")

    async def test_captions_that_are_running_out_do_not_wait_for_the_end_of_a_sentence(self):
        w, order = self.b.worker, []

        def sentence():
            for _ in range(60):
                order.append("voice")
                time.sleep(0.002)
                yield
            return "spoken"

        def caption():
            order.append("caption")
            return "text"
            yield
        for urgent in (True, False):
            order.clear()
            voice = asyncio.create_task(w.background(sentence(), False, "kokoro"))
            await self.b.until(lambda: order)
            self.assertEqual(await asyncio.wait_for(w.background(caption(), False, urgent=urgent), 2), "text")
            self.assertEqual(await asyncio.wait_for(voice, 2), "spoken")       # and the sentence is not lost
            self.assertEqual(order.index("caption") < 60, urgent)

    async def test_cold_start_and_low_lead_alone_never_change_the_voice(self):
        for voice in ("taiwan_f", "taiwan_m"):
            now = 0
            w = self.b.worker
            j = Job(w, FakeMedia(talk(30)), "j", "owner", "i", False, voice=voice, clock=lambda: now)
            self.jobs.append(j)
            for _ in range(5):  # expensive live speech or a previous video
                w.theater_rtf(voice, 1.2)
            j.timeline.cover(0, 90)
            j.timeline.add(0, 90, "line", "字")
            for now in range(30):
                j.sync(0, True)
                self.assertEqual(j.synthesis_voice, voice)
            j.state = "ready"
            for now in range(30, 60):  # stalled despite a playing report
                j.sync(0, True)
                self.assertEqual(j.synthesis_voice, voice)
            for now in range(60, 90):  # still no samples from this video
                j.sync(now - 60, True)
                self.assertEqual(j.synthesis_voice, voice)
            j.voice_samples.extend([0.50, 0.51, 0.59])
            for now in range(90, 110):
                j.sync(now - 60, True)
                self.assertEqual(j.synthesis_voice, voice)

    async def test_buffered_fallback_stays_visible_until_reopened_or_replaced(self):
        j = Job(self.b.worker, FakeMedia(talk(5)), "j", "owner", "i", False, voice="qwen")
        self.jobs.append(j)
        j.light = True
        j.timeline.cover(0, 15)
        cue = j.timeline.add(1, 4, "line", "字")
        j.tasks.append(asyncio.create_task(j._speak()))
        await self.b.until(lambda: cue.seconds)
        j.light = False  # normal synthesis has resumed, the next sentence is still Meijia
        self.assertEqual(j.status()["voice_note"], "catching_up")
        j.reopen()
        self.assertEqual((j.synthesis_voice, j.status()["voice_note"], cue.seconds), ("qwen", "", 0))
        await self.b.until(lambda: cue.seconds)
        self.assertEqual(self.b.engine.voice, "qwen")

    async def test_manual_pin_rejects_in_flight_fallback_audio(self):
        j = Job(self.b.worker, FakeMedia(talk(5)), "j", "owner", "i", False, voice="qwen")
        self.jobs.append(j)
        j.light = True
        j.timeline.cover(0, 15)
        cue = j.timeline.add(1, 4, "line", "字")
        voices = []

        async def background(steps, guest, voice, **kw):
            voices.append(voice)
            if voice == "meijia":
                j.pin_voice("taiwan_m")
                return bytes(48000)
            return bytes(96000)

        with mock.patch.object(self.b.worker, "background", background):
            j.tasks.append(asyncio.create_task(j._speak()))
            await self.b.until(lambda: cue.seconds or cue.tries)
            self.assertEqual(voices, ["meijia", "taiwan_m"])
            self.assertEqual(cue.seconds, 2)

    async def test_sustained_pressure_changes_only_future_speech_and_recovers_slowly(self):
        now = 0
        w = self.b.worker
        j = Job(w, FakeMedia(talk(30)), "j", "owner", "i", False, voice="qwen", clock=lambda: now)
        self.jobs.append(j)
        old = j.timeline.add(0, 2, "old", "舊")
        j.timeline.voiced(old, 1)
        j.state = "ready"
        pending = j.timeline.add(46, 49, "next", "新")
        j.timeline.cover(0, 90)
        j.voice_samples.extend([0.55] * 3)
        for now in range(21):
            j.sync(now * 2, True, 2)
            self.assertFalse(j.light)
        now = 21
        j.sync(42, True, 2)
        self.assertEqual(j.status()["voice_note"], "catching_up")
        self.assertEqual(j.voice, "qwen")
        j.tasks.append(asyncio.create_task(j._speak()))
        await self.b.until(lambda: pending.seconds)
        self.assertEqual(self.b.engine.voice, "meijia")
        self.assertEqual(old.seconds, 1)
        self.assertEqual(len(w.scheduler.rtf["meijia"]), 1)
        self.assertEqual(w.stats()["latency"]["theater_rtf_meijia"]["n"], 1)
        for now in range(22, 38):
            j.sync(21 + now, True)
            self.assertTrue(j.light)
        now = 38
        j.sync(59, True)
        self.assertEqual(j.synthesis_voice, "qwen")
        self.assertFalse(j.voice_samples)

    async def test_sustained_overload_at_double_speed_switches_only_once(self):
        now = 0
        w = self.b.worker
        media = FakeMedia(talk(1))
        media.duration = 1260
        j = Job(w, media, "j", "owner", "i", False, voice="qwen", clock=lambda: now)
        self.jobs.append(j)
        for start in range(0, media.duration, 3):
            j.timeline.add(start, start + 3, "line", "字")
        j.timeline.cover(0, media.duration)
        j.state = "ready"
        switches, budget = [], 0
        for now in range(600):
            before = j.synthesis_voice
            j.sync(now * 2, True, 2)
            if j.synthesis_voice != before:
                switches.append((now, j.synthesis_voice))
            # Dense three-second cues, with 80% of each wall second available for synthesis.
            rtf = 0.04 if j.light else 0.55
            budget = min(budget, 3 * rtf) + 0.8
            while budget >= 3 * rtf and (cue := j._next_silent()):
                budget -= 3 * rtf
                j.timeline.voiced(cue, 3)
                w.scheduler.record_rtf(j.synthesis_voice, rtf)
                if not j.light:
                    j.voice_samples.append(rtf)
        self.assertEqual(switches, [(21, "meijia")])

    async def test_repeated_recovery_backs_off_until_seek_or_speed_change(self):
        now = 0
        j = Job(self.b.worker, FakeMedia(talk(30)), "j", "owner", "i", False, voice="qwen", clock=lambda: now)
        self.jobs.append(j)
        j.state = "ready"
        j.media.duration = 1200
        j.timeline.cover(0, 1200)
        position = 0
        for delay, jump, speed in [(15, 0, 1), (30, 0, 1), (60, 0, 1), (120, 0, 1),
                                   (120, 0, 1), (15, 20, 1), (15, 0, 1.5)]:
            position += jump
            j.voice_samples.extend([0.9] * 5)
            for _ in range(17):
                now += 1
                position += speed
                j.sync(position, True, speed)
            cue = j.timeline.add(position + 6, position + 10, "line", "字")
            for _ in range(6):
                now += 1
                position += speed
                j.sync(position, True, speed)
            self.assertTrue(j.light)
            j.timeline.voiced(cue, 3)
            j.voice_samples.extend([0.4] * 5)
            for _ in range(delay):
                now += 1
                position += speed
                j.sync(position, True, speed)
                self.assertTrue(j.light)
            now += 1
            position += speed
            j.sync(position, True, speed)
            self.assertFalse(j.light)

    async def test_manual_pin_during_fallback_sticks_under_continuing_overload(self):
        for voice in ("taiwan_f", "taiwan_m"):
            now = 0
            j = Job(self.b.worker, FakeMedia(talk(30)), "j", "owner", "i", False, voice="qwen", clock=lambda: now)
            self.jobs.append(j)
            j.state = "ready"
            j.timeline.cover(0, 90)
            j.timeline.add(0, 90, "line", "字")
            j.voice_samples.extend([0.9] * 5)
            for now in range(25):
                j.sync(now, True)
            self.assertEqual(j.synthesis_voice, "meijia")
            cue = j.timeline.add(25, 28, "next", "新")
            cue.fallback = True
            j.timeline.voiced(cue, 2)
            j.pin_voice(voice)
            self.assertEqual(cue.seconds, 0)
            j.voice_samples.extend([0.9] * 5)
            for now in range(25, 75):
                j.sync(now, True)
                self.assertEqual((j.synthesis_voice, j.status()["voice_note"]), (voice, ""))

    async def test_no_voice_is_made_for_what_is_over(self):
        j = Job(self.b.worker, FakeMedia(talk(1)), "j", "owner", "i", False, voice="kokoro")
        add = lambda a, b: j.timeline.add(a, b, "x", "字")                       # noqa: E731
        add(0, 5)
        ending, now = add(5, 8.6), add(8.6, 12)
        add(12, 15)
        j.timeline.cover(0, 40)
        j.position, j.playing = 8.0, True
        self.assertFalse(j._in_time(ending))     # it would be ready when the sentence is over
        self.assertIs(j._next_silent(), now)
        j.position = 14.0
        self.assertIsNone(j._next_silent())
        j.position, j.playing = 8.0, False       # paused: there is time for all of it
        self.assertIs(j._next_silent(), ending)

    async def test_a_voice_the_viewer_has_passed_is_dropped_halfway(self):
        self.b.engine.chunks, self.b.engine.delay = 200, 0.005
        j = self.job(talk(3))
        await self.b.until(lambda: j.timeline.cues and self.b.worker._aloud and any(c[0] == "speak" for c in self.b.engine.calls))
        first = j.timeline.cues[0]
        j.sync(first.end + 0.5, True)
        await self.b.until(lambda: sum(c[0] == "speak" for c in self.b.engine.calls) > 1, 0.8)       # all of it takes a second
        self.assertEqual((first.seconds, first.tries), (0, 0))   # and can be made when the viewer goes back

    async def test_cancelled_work_leaves_nothing_behind(self):
        w, ended = self.b.worker, []

        def sentence():
            try:
                while True:
                    time.sleep(0.001)
                    yield
            finally:
                ended.append(True)
        task = asyncio.create_task(w.background(sentence(), False, "kokoro"))
        await self.b.until(lambda: w._aloud)
        w.engine.voice, w.voice_used = "kokoro", -1e9
        w.slow_tick()                            # idle for ages, but it is being used
        await asyncio.sleep(0.05)
        self.assertNotIn(("unload_voice",), w.engine.calls)
        task.cancel()
        await self.b.until(lambda: ended)
        self.assertIsNone(w._aloud)
        self.assertFalse(w.scheduler.background)


class YouTubeTests(unittest.IsolatedAsyncioTestCase):
    async def test_clients_that_need_no_account_are_asked_too(self):
        calls = []

        async def run(*args, **_):
            calls.append(args)
            return 0, b'{"title": "t", "duration": 5, "formats": []}', b""
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(theater, "run", run), \
                mock.patch.object(theater, "missing_tools", lambda _: []), mock.patch.object(theater, "find_tool", lambda n, _: n):
            media = theater.YouTube(ID, Path(folder), Path(folder))
            await media.resolve()
            await media.fetch()                  # may have to ask YouTube again, when an address has expired
        for args in calls:
            clients = args[args.index("--extractor-args") + 1].split("=")[1].split(",")
            self.assertTrue({"default", "web_embedded", "mweb"} <= set(clients), clients)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][-2:], ("--", f"https://www.youtube.com/watch?v={ID}"))     # options stay before "--"


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class ProcessTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    async def test_decoder_knows_an_error_from_the_end(self):
        with tempfile.TemporaryDirectory() as folder:
            good = Path(folder) / "a.wav"
            await theater.run("ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=1", str(good), timeout=20)
            for source, failed, length in ((good, False, 16000), (Path(folder) / "missing.wav", True, 0)):
                d = await Decoder.start(shutil.which("ffmpeg"), str(source), 0)
                self.assertAlmostEqual(len(await d.read(2)), length, delta=200)
                self.assertEqual(d.failed, failed)
                await d.close()
        self.assertFalse(theater._children)

    async def test_decoder_killed_in_the_middle_has_failed(self):
        d = Decoder(await theater.spawn("/bin/sh", "-c", "head -c 6400 /dev/zero; kill -9 $$", stdout=asyncio.subprocess.PIPE))
        self.assertEqual((len(await d.read(1)), d.failed), (3200, True))
        await d.close()

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    async def test_cancelling_ends_the_whole_process_group(self):
        with tempfile.TemporaryDirectory() as folder:
            note = Path(folder) / "pid"
            task = asyncio.create_task(theater.run("/bin/sh", "-c", f"sleep 60 & echo $! > {note}; wait", timeout=60))
            while not (note.exists() and note.read_text().strip()):
                await asyncio.sleep(0.01)
            grandchild = int(note.read_text())
            self.assertTrue(alive(grandchild))
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0.05)
            self.assertFalse(alive(grandchild))
            self.assertFalse(theater._children)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    async def test_cancelled_while_the_program_is_still_being_started(self):
        create, notes = asyncio.create_subprocess_exec, []

        async def slow(*args, **options):        # it is running, but we have not been told yet
            p = await create(*args, **options)
            notes.append((await p.stdout.readline()).decode())
            await asyncio.sleep(0.05)
            return p
        with mock.patch("asyncio.create_subprocess_exec", slow):
            task = asyncio.create_task(theater.run("/bin/sh", "-c", "sleep 60 & echo $!; wait", timeout=60))
            while not notes:
                await asyncio.sleep(0.005)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        await asyncio.sleep(0.05)
        self.assertFalse(alive(int(notes[0])))
        self.assertFalse(theater._children)
