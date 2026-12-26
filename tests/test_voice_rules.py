"""Findings of the independent review: lag, load at every admission, ending a voice, waking up,
and which thread closes a generator."""
import asyncio
import json
import os
import threading
import unittest
from pathlib import Path

import numpy as np

from server import wire
from server.scheduler import MAX_LOAD
from server.session import SpeechJob
from tests.fakes import Bench, Client, FakeEngine, tone

SENTENCE = np.concatenate([tone(1), tone(0.8, 0)])
TRACE = Path(__file__).parent.parent / "protocol/v1/voice-ending.json"


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self): self.b = Bench()
    async def asyncTearDown(self): self.b.worker.scheduler.stop()

    async def voice(self, conn=1, engine="kokoro"):
        c = Client(self.b, conn)
        await self.b.ready(c, mode="voice", voice=engine)
        return c


class LagTests(Base):
    async def test_sentence_being_played_is_not_part_of_the_lag(self):
        """Lag 2.0 s with 2.9 s still to be played was cancelled as 'stale'."""
        c = await self.voice()
        s = self.b.worker.sessions[1]
        s.lane.generated = 2.9
        c.feed(tone(3, 0))
        s.speak(7, "還來得及。", 1_000_000)
        self.assertAlmostEqual(s.lag(1_000_000), 2.0, places=1)
        await self.b.until(lambda: any(e["segment"] == 7 for e in c.of("tts.begin")))
        self.b.worker.scheduler.add_played(s.lane, 2.9)
        await self.b.until(lambda: c.of("tts.end"))
        self.assertFalse(c.of("tts.cancel"))

    async def test_waiting_sentences_go_by_age_never_by_number(self):
        c = await self.voice()
        s = self.b.worker.sessions[1]
        s.lane.generated = 3.5                                # the client has enough: production waits
        c.feed(tone(3, 0))
        for n in range(1, 9):                                 # eight waiting, 2.8 s to 1.4 s late
            s.speak(n, "句子。", 200_000 * n)
        self.b.worker.tick()
        await asyncio.sleep(0.05)
        self.assertFalse(c.of("tts.cancel", "tts.begin"))
        c.feed(tone(0.5, 0)); self.b.worker.tick()            # now 3.3, 3.1, 2.9 ... s
        self.assertEqual([(e["segment"], e["code"]) for e in c.of("tts.cancel")], [(1, "stale"), (2, "stale")])
        self.assertEqual([j.segment for j in s.lane.speech], [3, 4, 5, 6, 7, 8])
        self.b.worker.scheduler.add_played(s.lane, 3.5)
        await self.b.until(lambda: any(e["segment"] == 3 for e in c.of("tts.begin")))


class LoadTests(Base):
    async def test_every_admission_counts_everyone_in_any_order(self):
        a = await self.voice(1, "qwen")
        b = Client(self.b, 2)
        await self.b.ready(b)                                 # captions after voice: 0.81 in total
        await self.b.until(lambda: a.of("voice.unavailable"))
        self.assertEqual(a.of("voice.unavailable")[0]["reason"], "shared_load")
        self.assertLessEqual(self.b.worker.scheduler.load(), MAX_LOAD)
        self.assertFalse(b.of("voice.unavailable"))

        other = Bench()                                       # and the other way round
        try:
            x, y = Client(other, 1), Client(other, 2)
            await other.ready(x); await other.ready(y, mode="voice", voice="qwen")
            self.assertEqual(y.of("voice.unavailable")[0]["reason"], "voice_capacity")
            self.assertAlmostEqual(other.worker.scheduler.load(), self.b.worker.scheduler.load())
        finally:
            other.worker.scheduler.stop()

    async def test_newcomer_lets_the_sentence_finish(self):
        self.b.engine.delay, self.b.engine.chunks = 0.03, 6
        a = await self.voice(1, "qwen")
        a.feed(SENTENCE)
        await self.b.until(lambda: a.of("tts.begin"))
        b = Client(self.b, 2)
        await self.b.ready(b)
        await self.b.until(lambda: a.of("voice.unavailable"))
        kinds = [e["type"] for e in a.events if e["type"] in ("tts.end", "tts.cancel", "voice.unavailable")]
        self.assertEqual(kinds, ["tts.end", "voice.unavailable"])
        self.assertEqual(sum(len(f.pcm) for f in a.audio) // 2, 6 * int(24000 * 0.32))
        self.assertEqual(a.epoch, a.of("voice.unavailable")[0]["epoch"])
        a.feed(SENTENCE)
        await self.b.until(lambda: len(a.of("caption.final")) == 2)       # captions go on in the same epoch

    async def test_a_few_samples_are_not_a_p95(self):
        """With a handful of samples the 95th percentile is the largest one: one long sentence."""
        a = await self.voice(1, "qwen")
        scheduler, lane = self.b.worker.scheduler, next(iter(self.b.worker.active)).lane
        before = scheduler.load()
        lane.cost.extend([0.6] * 7 + [2.4]); lane.length.extend([4.0] * 8)
        scheduler.rtf["qwen"].extend([(self.b.worker.clock(), 0.9)] * 3)
        self.assertEqual(scheduler.load(), before)
        lane.cost.extend([2.4] * 20); lane.length.extend([4.0] * 20)
        self.assertGreater(scheduler.load(), MAX_LOAD)        # now it is a measurement

    async def test_light_voice_with_two_caption_viewers_stays(self):
        a = await self.voice(1, "kokoro")
        for n in (2, 3):
            await self.b.ready(Client(self.b, n))
        await asyncio.sleep(0.05); self.b.worker.tick()
        self.assertFalse(a.of("voice.unavailable"))

    async def test_overload_acts_after_30_s_and_freezes_new_voices(self):
        t = [1000.0]
        w = self.b.worker
        c = await self.voice(1, "kokoro")
        w.clock = w.scheduler.clock = lambda: t[0]
        for n in range(28):
            t[0] += 1; w.scheduler.note_busy(0.95); w._watch_load()
            if n == 12:
                self.assertTrue(w.scheduler.frozen)
                self.assertEqual(w.scheduler.admit_voice("kokoro", object()), "voice_capacity")
            if n < 25:
                self.assertFalse(w.counters["voice_overload"], n)
        self.assertEqual(w.counters["voice_overload"], 1)
        await self.b.until(lambda: c.of("voice.unavailable"))
        self.assertEqual(c.of("voice.unavailable")[0]["reason"], "overload")

    async def test_old_speed_samples_do_not_count(self):
        s = self.b.worker.scheduler
        t = [0.0]; s.clock = lambda: t[0]
        for _ in range(20): s.rtf["qwen"].append((0.0, 2.0))
        self.assertGreater(s.engine_rtf("qwen"), 1)
        t[0] = 601.0
        self.assertLess(s.engine_rtf("qwen"), 0.5)


class EndingTests(Base):
    async def test_trace_shared_with_the_player(self):
        """Overload in the middle of a sentence. native/Tests replays this very trace into the
        session controller and the player and checks that the sentence is heard to its end."""
        self.b.engine.delay, self.b.engine.chunks = 0.03, 5
        self.b.engine.script[0.5] = ["one is here.", "two is here.", "three is here."]
        c = await self.voice()
        c.feed(SENTENCE)
        await self.b.until(lambda: c.of("tts.begin"))
        s = self.b.worker.sessions[1]
        s.speak(9, "還沒開始。", 1_500_000)                       # waiting behind it
        s.end_voice("overload")
        await self.b.until(lambda: c.of("voice.unavailable"))
        c.feed(SENTENCE)
        await self.b.until(lambda: len(c.of("caption.final")) == 2)
        trace = []
        for x in c.order:
            if isinstance(x, wire.Frame):
                trace.append({"voice": x.segment, "seq": x.seq, "samples": len(x.pcm) // 2})
            elif x["type"] not in ("flow.ack", "caption.partial"):
                trace.append({k: v for k, v in x.items() if k != "sid" and not k.endswith("_ms")})
        kinds = [x.get("type", "voice") for x in trace]
        self.assertEqual(kinds.index("tts.cancel"), len(kinds) - 1 - kinds[::-1].index("tts.cancel"))
        self.assertLess(kinds.index("tts.end"), kinds.index("voice.unavailable"))
        self.assertEqual(sum(x["samples"] for x in trace if "voice" in x and "seq" in x), 5 * int(24000 * 0.32))
        cancel = trace.pop(kinds.index("tts.cancel"))         # its place among the frames depends on timing
        self.assertEqual((cancel["segment"], cancel["code"]), (9, "voice_ended"))
        if os.environ.get("UPDATE_TRACE"):
            TRACE.write_text("[\n" + ",\n".join(" " + json.dumps(x, ensure_ascii=False) for x in trace) + "\n]\n")
        self.assertEqual(trace, json.loads(TRACE.read_text()))

    async def test_nothing_spoken_ends_at_once_and_pause_cancels_the_ending(self):
        c = await self.voice()
        self.b.worker.sessions[1].end_voice("overload")
        await self.b.until(lambda: c.of("voice.unavailable"))
        d = await self.voice(2)
        s = self.b.worker.sessions[2]
        s.end_voice("overload"); d.send(type="session.pause", sid=d.sid, epoch=1)
        await asyncio.sleep(0.05)
        self.assertFalse(d.of("voice.unavailable"))


class StrictEngine(FakeEngine):
    """Like the real one: unusable until loaded again."""
    ready = False
    def load(self): super().load(); self.ready = True; self.calls.append(("load",))
    def unload(self): super().unload(); self.ready = False; self.calls.append(("unload",))
    def recognize(self, pcm, source):
        if not self.ready: raise AttributeError("'NoneType' object has no attribute 'stream_generate'")
        return super().recognize(pcm, source)


class WakeTests(unittest.IsolatedAsyncioTestCase):
    async def asleep(self, voice):
        self.b = Bench(StrictEngine())
        self.addCleanup(self.b.worker.scheduler.stop)
        c = Client(self.b, 1)
        await self.b.ready(c, **({"mode": "voice", "voice": voice} if voice else {}))
        w, s = self.b.worker, self.b.worker.sessions[1]
        s.heard -= 301; w.tick()                              # five minutes of silence
        self.assertTrue(c.of("session.idle"))
        w.used -= 901; w.slow_tick()                          # and another fifteen
        await self.b.until(lambda: ("unload",) in self.b.engine.calls)
        self.assertFalse(w.loaded)
        return c

    async def test_speech_after_model_unload_is_captioned(self):
        c = await self.asleep(None)
        self.b.engine.script[0.5] = ["first words.", "second words."]
        c.feed(np.concatenate([SENTENCE, SENTENCE]))          # all of it before anything is loaded again
        await self.b.until(lambda: len(c.of("caption.final")) == 2)
        self.assertEqual([e["text"] for e in c.of("caption.final")], ["譯：first words.", "譯：second words."])
        self.assertFalse(c.of("segment.rejected"))
        kinds = [e["type"] for e in c.events]
        self.assertLess(kinds.index("session.active"), kinds.index("caption.final"))
        self.assertEqual(self.b.engine.calls.count(("load",)), 2)

    async def test_voice_comes_back_too(self):
        c = await self.asleep("kokoro")
        c.feed(SENTENCE)
        await self.b.until(lambda: c.of("tts.end"))
        self.assertEqual(c.of("session.active")[0]["voice"], "kokoro")

    async def test_voice_taken_meanwhile_is_reported(self):
        c = await self.asleep("qwen")
        other = Client(self.b, 2)
        await self.b.ready(other, mode="voice", voice="qwen")
        c.feed(SENTENCE)
        await self.b.until(lambda: c.of("caption.final"))
        self.assertEqual(c.of("voice.unavailable")[0]["reason"], "voice_capacity")
        active = c.of("session.active")[0]
        self.assertEqual((active["mode"], active["voice"]), ("captions", "off"))


class ClosingEngine(FakeEngine):
    closed_on = None
    def speak(self, text):
        try:
            for _ in range(20):
                yield b"\1\0" * 24000
        finally:
            type(self).closed_on = threading.current_thread().name


class ClosingTests(unittest.IsolatedAsyncioTestCase):
    async def between_chunks(self, how):
        ClosingEngine.closed_on = None
        b = Bench(ClosingEngine())
        self.addCleanup(b.worker.scheduler.stop)
        c = Client(b, 1)
        await b.ready(c, mode="voice", voice="kokoro")
        c.feed(SENTENCE)
        await b.until(lambda: sum(len(f.pcm) for f in c.audio) >= 3 * 48000)    # 3 s ahead: suspended
        done = threading.Event()
        b.worker.scheduler.put_control(done.set)                               # the thread turns to other work
        await b.until(done.is_set)
        how(c)
        await b.until(lambda: ClosingEngine.closed_on)
        self.assertEqual(ClosingEngine.closed_on, "mlx")

    async def test_pause(self): await self.between_chunks(lambda c: c.send(type="session.pause", sid=c.sid, epoch=1))
    async def test_disconnect(self): await self.between_chunks(lambda c: c.b.worker.receive(1, wire.CLOSE, b""))
    async def test_dropped_by_the_client(self): await self.between_chunks(lambda c: c.send(type="playback.dropped", epoch=1, segment=1))


if __name__ == "__main__":
    unittest.main()
