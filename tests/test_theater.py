import asyncio
import unittest

import numpy as np

from server.theater import Job, Timeline, choose, sentences, spread, video_id
from tests.fakes import Bench, FakeEngine, tone

ID = "dQw4w9WgXcQ"


class FakeMedia:
    """A video as an array of loudness. Remembers where reading began."""
    root = folder = "/nonexistent"

    def __init__(self, sound, id=ID, *_):
        self.pcm, self.id, self.duration = sound, id, len(sound) / 16000
        self.title, self.language, self.file = "Test", "en", None
        self.direct = self.sound = {"url": "x"}
        self.opened = []

    playable = True
    async def resolve(self): pass
    async def fetch(self): pass

    async def open(self, start):
        self.opened.append(start)
        media, at = self, int(start * 16000)

        class D:
            async def read(self, seconds):
                nonlocal at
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

    async def test_live_voice_takes_the_model_and_the_theater_waits(self):
        j = self.job(talk(3))
        await self.b.until(lambda: j.timeline.cues and j.timeline.cues[0].seconds)
        from tests.fakes import Client
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="meijia")
        self.assertEqual(j.voice_note, "live_session")
        self.assertEqual(self.b.engine.voice, "meijia")

    async def test_failure_of_one_video_is_reported(self):
        j = self.job(talk(1))
        j.media.duration = 100.0
        j.sync(50, True)
        await self.b.until(lambda: j.state == "error")
        self.assertEqual(j.error, "audio_unavailable")
