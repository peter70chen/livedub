"""Whole worker with a scripted engine: protocol, isolation, merging, voice rules."""
import asyncio
import unittest

import numpy as np

from server.guard import GIB, Reading
from tests.fakes import Bench, Client, FakeEngine, tone


def reading(reason=None, unload=False, refuse=False):
    return Reading(reason, unload, refuse, False, 8 * GIB, 0, 0, 1)


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b = Bench()

    async def asyncTearDown(self):
        self.b.worker.scheduler.stop()
        self.b.worker.thread.join(2)

    async def test_live_number_mismatch_only_counts(self):
        self.b.engine.script[0.5] = ["100,000 chips."]
        self.b.engine.written["100,000 chips."] = ["一萬顆。"]
        c = Client(self.b, 1)
        await self.b.ready(c)
        c.feed(np.concatenate([tone(2), tone(0.8, 0)]))
        await self.b.until(lambda: c.of("caption.final"))
        self.assertEqual(self.b.worker.counters["num_mismatch"], 1)
        self.assertEqual(len(self.b.engine.contexts), 1)

    async def test_caption_only_session_never_calls_tts(self):
        c = Client(self.b, 1)
        await self.b.ready(c)
        c.feed(np.concatenate([tone(2), tone(0.8, 0)]))
        await self.b.until(lambda: c.of("caption.final"))
        f = c.of("caption.final")[0]
        self.assertEqual((f["text"], f["segment"], f["replaces"], f["incomplete"]), ("譯：hello there.", 1, [], False))
        self.assertAlmostEqual(f["end_us"] / 1e6, 2.0, delta=0.05)
        self.assertTrue(c.of("flow.ack"))
        self.assertFalse([x for x in self.b.engine.calls if x[0] in ("speak", "load_voice")])

    async def test_split_sentence_replaces_and_is_spoken_once(self):
        e = self.b.engine
        e.script[0.5] = ["彼が行くとは思い", "ません。"]
        c = Client(self.b, 1)
        await self.b.ready(c, source="ja", mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(2), tone(0.66, 0)]))
        await self.b.until(lambda: c.of("caption.final"))
        self.assertTrue(c.of("caption.final")[0]["incomplete"])
        self.assertFalse(c.of("tts.begin"))
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: c.of("tts.end"))
        f = c.of("caption.final")[1]
        self.assertEqual((f["text"], f["replaces"], f["segment"]), ("譯：彼が行くとは思いません。", [1], 2))
        self.assertEqual([x[1] for x in e.calls if x[0] == "speak"], ["譯：彼が行くとは思いません。"])

    async def test_unfinished_sentence_is_spoken_after_timeout(self):
        self.b.engine.script[0.5] = ["because"]
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(2), tone(0.8, 0)]))
        await self.b.until(lambda: c.of("tts.end"), timeout=4)
        self.assertEqual(c.of("tts.begin")[0]["segment"], 1)

    async def test_unfinished_sentence_is_spoken_when_the_next_one_is_separate(self):
        self.b.engine.script[0.5] = ["because", "Something else."]
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(2), tone(1.2, 0), tone(1), tone(0.5, 0)]))      # nothing ticks in between
        await self.b.until(lambda: len(c.of("tts.end")) == 2)
        self.assertEqual([x[1] for x in self.b.engine.calls if x[0] == "speak"], ["譯：because", "譯：Something else."])
        self.assertEqual(c.of("caption.final")[1]["replaces"], [])

    async def test_partial_budget_with_one_natural_voice(self):
        w = self.b.worker
        w.scheduler.note_busy(6.2)
        self.assertTrue(w.partials_allowed())
        w.scheduler.note_busy(1.0)
        self.assertFalse(w.partials_allowed())

    async def test_partial_needs_two_agreeing_recognitions(self):
        self.b.engine.script[0.5] = ["I do not", "I do not think he", "I do not think he will come."]
        c = Client(self.b, 1)
        await self.b.ready(c)
        c.feed(tone(1.2))
        await self.b.until(lambda: len([x for x in self.b.engine.calls if x[0] == "asr"]) == 1)
        self.assertFalse(c.of("caption.partial"))
        c.feed(tone(1.0))
        await self.b.until(lambda: c.of("caption.partial"))
        self.assertEqual(c.of("caption.partial")[0]["text"], "譯：I do not")
        c.feed(tone(0.8, 0))
        await self.b.until(lambda: c.of("caption.final"))
        self.assertEqual(c.of("caption.final")[0]["segment"], c.of("caption.partial")[0]["segment"])

    async def test_recognition_starts_in_the_pause_and_is_used_once(self):
        c = Client(self.b, 1)
        await self.b.ready(c)
        heard = lambda: [x for x in self.b.engine.calls if x[0] == "asr"]
        c.feed(np.concatenate([tone(0.7), tone(0.13, 0)]))
        await self.b.until(heard)
        self.assertFalse(c.of("caption.final"))                # not shown before the sentence has ended
        c.feed(tone(0.3, 0))
        await self.b.until(lambda: c.of("caption.final"))
        self.assertEqual(len(heard()), 1)
        self.assertEqual(self.b.worker.counters["recognized_early"], 1)

    async def test_early_recognition_is_thrown_away_when_the_speaker_goes_on(self):
        self.b.engine.script[0.5] = ["The first half", "The first half and the rest."]
        c = Client(self.b, 1)
        await self.b.ready(c)
        c.feed(np.concatenate([tone(0.4), tone(0.13, 0)]))
        await self.b.until(lambda: any(x[0] == "asr" for x in self.b.engine.calls))
        c.feed(np.concatenate([tone(0.2), tone(0.5, 0)]))
        await self.b.until(lambda: c.of("caption.final"))
        self.assertEqual(c.of("caption.final")[0]["text"], "譯：The first half and the rest.")

    async def test_three_sessions_isolated_and_fourth_busy(self):
        cs = [Client(self.b, i) for i in (1, 2, 3)]
        for i, c in enumerate(cs):
            self.b.engine.script[round(0.3 + i / 5, 1)] = [f"speaker number {i}."]
            await self.b.ready(c)
        d = Client(self.b, 4)
        d.start()
        self.assertEqual({k: d.events[0][k] for k in ("code", "reason", "active", "limit")},
                         {"code": "busy", "reason": "capacity", "active": 3, "limit": 3})
        self.assertTrue(d.closed)
        for i, c in enumerate(cs):
            c.feed(np.concatenate([tone(1, 0.3 + i / 5), tone(0.8, 0)]))
        await self.b.until(lambda: all(c.of("caption.final") for c in cs))
        for i, c in enumerate(cs):
            self.assertEqual([e["text"] for e in c.of("caption.final")], [f"譯：speaker number {i}."])
            self.assertEqual({e["sid"] for e in c.events}, {c.sid})
        cs[0].send(type="session.pause", sid=cs[0].sid, epoch=1)       # pausing frees the slot
        e = Client(self.b, 5)
        await self.b.ready(e)
        cs[0].send(type="session.resume", sid=cs[0].sid, epoch=2, source="ja", mode="captions", voice="off")
        self.assertEqual((cs[0].events[-1]["code"], cs[0].events[-1]["epoch"], cs[0].closed), ("busy", 1, False))

    async def test_wrong_sid_and_bad_messages_close_only_that_connection(self):
        a, b, c = (Client(self.b, i) for i in (1, 2, 3))
        await self.b.ready(a); await self.b.ready(b)
        b.send(type="session.pause", sid=a.sid, epoch=1)
        self.assertTrue(b.closed)
        self.b.worker.receive(3, 2, b"junk")
        self.assertTrue(c.closed)
        a.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: a.of("caption.final"))

    async def test_pause_discards_old_epoch(self):
        self.b.engine.delay = 0.15
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        c.send(type="session.pause", sid=c.sid, epoch=1)
        c.send(type="session.resume", sid=c.sid, epoch=2, source="en", mode="captions", voice="off")
        c.epoch, c.seq = 2, 0
        await self.b.until(lambda: len(c.of("session.ready")) == 2)
        self.b.engine.script[0.5] = ["second epoch."]
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: c.of("caption.final"))
        self.assertEqual([(e["epoch"], e["text"]) for e in c.of("caption.final")], [(2, "譯：second epoch.")])
        self.assertFalse(c.audio)

    async def test_guard_finishes_current_sentence_then_captions_only(self):
        self.b.engine.delay = 0.05
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: c.of("tts.begin"))
        self.b.worker.apply(reading("qwen_busy"))
        self.assertEqual(c.of("voice.suspended")[0]["reason"], "qwen_busy")
        await self.b.until(lambda: c.of("tts.end"))                    # not cut off
        self.assertEqual(c.of("tts.end")[0]["samples"], 3 * int(24000 * 0.32))
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: len(c.of("caption.final")) == 2)
        self.assertEqual(c.of("tts.cancel")[0]["code"], "suspended")
        self.b.worker.apply(reading())
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: len(c.of("tts.end")) == 2)
        self.b.worker.apply(reading("memory", unload=True))
        await self.b.until(lambda: self.b.engine.voice is None)

    async def test_memory_hold_applies_to_the_heavy_voice_only(self):
        self.b.worker.apply(Reading(None, False, False, False, 6 * GIB, 0, 0, 1, heavy="memory"))
        a, c = Client(self.b, 1), Client(self.b, 2)
        await self.b.ready(a, mode="voice", voice="qwen")
        self.assertEqual(a.of("voice.suspended")[0]["reason"], "memory")
        a.send(type="session.stop", sid=a.of("session.ready")[0]["sid"], epoch=1)
        await self.b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: c.of("tts.end"))
        self.assertFalse(c.of("voice.suspended"))

    async def test_memory_refuses_new_sessions(self):
        self.b.worker.apply(reading("memory", refuse=True))
        c = Client(self.b, 1); c.start()
        self.assertEqual(c.events[0]["reason"], "memory")

    async def test_second_qwen_voice_gets_captions(self):
        a, b = Client(self.b, 1), Client(self.b, 2)
        await self.b.ready(a, mode="voice", voice="qwen")
        await self.b.ready(b, mode="voice", voice="qwen")
        self.assertEqual(a.of("session.ready")[0]["voice"], "qwen")
        self.assertEqual(b.of("voice.unavailable")[0]["reason"], "voice_capacity")
        self.assertEqual(b.of("session.ready")[0]["mode"], "captions")

    async def test_generation_waits_for_playback(self):
        self.b.engine.chunks, self.b.engine.chunk_s = 10, 1.0
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: sum(len(f.pcm) for f in c.audio) >= 3 * 48000)
        await asyncio.sleep(0.1)
        got = sum(len(f.pcm) for f in c.audio) // 48000
        self.assertLessEqual(got, 4)
        c.send(type="playback.progress", epoch=1, segment=1, played_samples=48000)
        await self.b.until(lambda: sum(len(f.pcm) for f in c.audio) // 48000 > got)

    async def test_dropped_sentence_does_not_hold_up_the_next(self):
        self.b.engine.chunks, self.b.engine.chunk_s = 10, 1.0
        self.b.engine.script[0.5] = ["one is here.", "two is here."]
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(1), tone(0.8, 0), tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: sum(len(f.pcm) for f in c.audio) >= 3 * 48000)
        c.send(type="playback.dropped", epoch=1, segment=1)
        await self.b.until(lambda: any(e["segment"] == 2 for e in c.of("tts.begin")), timeout=1.0)
        self.assertLess(sum(len(f.pcm) for f in c.audio if f.segment == 1), 6 * 48000)

    async def test_sentence_that_would_start_too_late_is_never_generated(self):
        self.b.engine.chunks, self.b.engine.chunk_s = 10, 1.0
        self.b.engine.script[0.5] = ["one is here.", "two is here."]
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(1), tone(0.8, 0), tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: len(c.of("caption.final")) == 2 and sum(len(f.pcm) for f in c.audio) >= 3 * 48000)
        c.feed(tone(8, 0))                       # the original has moved on by 8 s
        for n in range(1, 11):
            c.send(type="playback.progress", epoch=1, segment=1, played_samples=n * 24000)
            await asyncio.sleep(0.02)
        await self.b.until(lambda: c.of("tts.cancel"))
        self.assertEqual((c.of("tts.cancel")[0]["segment"], c.of("tts.cancel")[0]["code"]), (2, "stale"))
        self.assertEqual([x[1] for x in self.b.engine.calls if x[0] == "speak"], ["譯：one is here."])

    async def test_silence_releases_slot_and_speech_takes_it_back(self):
        c = Client(self.b, 1)
        await self.b.ready(c)
        s = self.b.worker.sessions[1]
        s.heard -= 301
        self.b.worker.tick()
        self.assertTrue(c.of("session.idle"))
        self.assertEqual(len(self.b.worker.active), 0)
        c.feed(tone(0.5))
        await self.b.until(lambda: c.of("session.active"))
        c.feed(np.concatenate([tone(1), tone(0.8, 0)]))
        await self.b.until(lambda: c.of("caption.final"))


if __name__ == "__main__":
    unittest.main()
