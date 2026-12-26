"""wire, segmentation, sentence assembly, guard and scheduler rules. No models."""
import json
import unittest
from pathlib import Path

import numpy as np

from server import wire
from server.captions import Assembler, Tail, split_tail, unfinished
from server.engine import digits, drop_glosses, looks_hallucinated
from server.guard import GIB, Guard
from server.scheduler import URGENT_ROW, Lane, Scheduler
from server.worker import Background
from server.vad import RATE, Segmenter
from tests.fakes import LevelVad, tone


class WireTests(unittest.TestCase):
    def test_shared_vectors(self):
        for v in json.loads((Path(__file__).parent.parent / "protocol/v1/vectors.json").read_text()):
            data = bytes.fromhex(v["header"].replace(" ", "")) + bytes(v["payload_len"])
            with self.subTest(v["name"]):
                if v["valid"]:
                    f = wire.decode(data, v["direction"])
                    self.assertEqual([f.epoch, f.segment, f.seq, f.pts_us], v["fields"])
                    self.assertEqual(wire.encode(f), data)
                else:
                    with self.assertRaises(ValueError):
                        wire.decode(data, v["direction"])


class SegmenterTests(unittest.TestCase):
    def run_audio(self, *parts):
        s = Segmenter(LevelVad().stream())
        spans, audio = [], np.concatenate(parts)
        for i in range(0, len(audio), 320):
            spans += s.push(audio[i:i + 320])
        return spans, s

    def test_silence_and_short_noise_produce_nothing(self):
        self.assertEqual(self.run_audio(tone(5, 0))[0], [])
        self.assertEqual(self.run_audio(tone(0.1), tone(2, 0))[0], [])

    def test_224ms_silence_closes(self):
        self.assertEqual(self.run_audio(tone(2), tone(0.1, 0), tone(0.5), tone(0.15, 0))[0], [])
        spans, _ = self.run_audio(tone(0.5, 0), tone(1), tone(0.28, 0))
        self.assertEqual(len(spans), 1)
        self.assertFalse(spans[0].forced)
        self.assertAlmostEqual(spans[0].end / RATE, 1.5, delta=0.05)
        self.assertAlmostEqual(spans[0].start / RATE, 0.3, delta=0.05)   # 200 ms pre-roll

    def test_soft_cap_uses_a_short_pause(self):
        spans, _ = self.run_audio(tone(1), tone(0.2, 0), tone(1.3), tone(0.2, 0), tone(1), tone(1, 0))
        self.assertFalse(spans[0].forced)
        self.assertAlmostEqual(spans[0].end / RATE, 2.5, delta=0.05)     # not at 1.0: below the soft cap
        self.assertFalse(spans[1].forced)

    def test_hard_cap_cuts_at_quietest_and_loses_nothing(self):
        spans, _ = self.run_audio(tone(3), tone(0.05, 0.1), tone(16), tone(1, 0))
        self.assertTrue(spans[0].forced and all(len(s.pcm) <= 3.2 * RATE for s in spans))
        self.assertAlmostEqual(spans[0].end / RATE, 3.04, delta=0.07)
        self.assertAlmostEqual(sum(s.voiced for s in spans), 19.05, delta=0.15)
        for a, b in zip(spans, spans[1:]):
            self.assertLessEqual(b.start - a.end, 0.1 * RATE)


class AssemblerTests(unittest.TestCase):
    def test_japanese_final_negation_is_translated_whole(self):
        a = Assembler()
        pieces, old = a.feed("彼が行くとは思い。", "ja", 0, forced=True)
        self.assertEqual([(p.text, p.incomplete) for p in pieces], [("彼が行くとは思い", True)])
        a.tail = Tail(7, pieces[0].text, 0, 9 * RATE)
        pieces, old = a.feed("ません。", "ja", 9 * RATE + 100, forced=False)
        self.assertEqual(([p.text for p in pieces], old.segment, pieces[0].incomplete), (["彼が行くとは思いません。"], 7, False))

    def test_natural_pause_inside_a_sentence(self):
        self.assertTrue(unfinished("彼が会議に来るとは", "ja"))
        self.assertTrue(unfinished("I don't think that.", "en"))
        self.assertFalse(unfinished("設定を開いてください。", "ja"))
        self.assertFalse(unfinished("美味しかったですが。", "ja"))

    def test_gap_too_long_does_not_merge(self):
        a = Assembler(tail=Tail(1, "because", 0, RATE))
        pieces, old = a.feed("It rained.", "en", RATE + int(0.71 * RATE), forced=False)
        self.assertIsNone(old)
        self.assertEqual(pieces[0].text, "It rained.")

    def test_forced_cut_keeps_whole_sentences_and_carries_the_tail(self):
        self.assertEqual(split_tail("It works. But the price is not.", "en", True), ("It works.", "But the price is not"))
        self.assertEqual(split_tail("It costs 3.5 dollars. Fine.", "en", False), ("It costs 3.5 dollars. Fine.", ""))

    def test_at_most_two_pieces_without_a_sentence_end(self):
        a = Assembler(tail=Tail(3, "a b", 0, 10))
        pieces, _ = a.feed("c d", "en", 20, forced=True)
        self.assertEqual([(p.text, p.incomplete) for p in pieces], [("a b c d", False)])


class TextTests(unittest.TestCase):
    def test_digits(self):
        for s, w in {"costs one thousand two hundred dollars": "costs 1,200 dollars",
                     "three hundred people": "300 people", "two hundred and five": "205",
                     "seven forty five": "seven forty five", "twenty twelve": "twenty twelve",
                     "one two hundred": "one two hundred", "five million three hundred thousand": "5,300,000",
                     "twenty-one thousand": "21,000", "one day": "one day"}.items():
            self.assertEqual(digits(s), w)

    def test_glosses(self):
        self.assertEqual(drop_glosses("這部手機比… (Zh3 bu1 shi4...)", "This phone has a"), "這部手機比…")
        self.assertEqual(drop_glosses("他說（笑）好", "He said"), "他說好")
        self.assertEqual(drop_glosses("世界衛生組織（WHO）", "the WHO (World Health Organization)"), "世界衛生組織（WHO）")

    def test_hallucination(self):
        self.assertTrue(looks_hallucinated("Thank you. Thank you. Thank you. Thank you.", 5))
        self.assertTrue(looks_hallucinated("ははははははは", 5))
        self.assertTrue(looks_hallucinated("x y z " * 40, 1))
        self.assertFalse(looks_hallucinated("No, no, no, I did not say that at all.", 3))


class FakeMac:
    def __init__(self): self.cpu, self.pages, self.level, self.fp, self.top, self.vms = 0.0, 0, 1, 8 * GIB, 0, 1
    def qwen_cpu(self): return self.cpu
    def pageins(self): return self.pages
    def pressure(self): return self.level
    def footprint(self, _): return self.fp
    def peak(self, _): self.top = max(self.top, self.fp); return self.top
    def tart_vms(self): return self.vms


class TrimTests(unittest.TestCase):
    def test_silence_around_and_inside_speech_is_cut_in_any_chunking(self):
        from server.engine import trim_silence
        quiet, loud = (lambda s: np.zeros(int(24000 * s), np.float32)), (lambda s: np.full(int(24000 * s), 0.3, np.float32))
        x = np.concatenate([quiet(0.4), loud(1), quiet(0.2), loud(1), quiet(1.5), loud(1), quiet(1.1)])
        for size in (len(x), 7680, 1000, 100):
            out = np.concatenate(list(trim_silence(x[i:i + size] for i in range(0, len(x), size))))
            self.assertAlmostEqual(len(out) / 24000, 0.05 + 1 + 0.2 + 1 + 0.35 + 1 + 0.12, delta=0.03)
            self.assertGreaterEqual(int((out > 0.1).sum()), 3 * 24000 - 1)      # no speech is lost
            fast = np.concatenate(list(trim_silence(
                (x[i:i + size] for i in range(0, len(x), size)), max_pause=0.16)))
            self.assertAlmostEqual(len(fast) / 24000, 0.05 + 3 + 2 * 0.16 + 0.12, delta=0.03)
            self.assertEqual(int((fast > 0.1).sum()), 3 * 24000)
        self.assertEqual(list(trim_silence([quiet(1)])), [])


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.now, self.mac = 0.0, FakeMac()
        self.g = Guard(self.mac, pids=lambda: [1], clock=lambda: self.now)

    def step(self, cpu=0.0, pages=0):
        self.now += 1; self.mac.cpu += cpu; self.mac.pages += pages
        return self.g.poll()

    def test_qwen_generation_suspends_then_recovers_with_hysteresis(self):
        self.step()
        self.assertIsNone(self.step(cpu=0.5).reason)          # one busy second is not enough
        self.assertEqual(self.step(cpu=0.5).reason, "qwen_busy")
        for _ in range(10):
            self.assertEqual(self.step().reason, "qwen_busy")
        self.assertIsNone(self.step().reason)

    def test_repeated_memory_suspensions_wait_longer(self):
        def seconds_until_clear():
            self.mac.level = 2
            self.assertEqual(self.step().reason, "memory")
            self.mac.level = 1
            n = 1
            while (r := self.step()).heavy:
                self.assertEqual(r.reason, "memory" if n <= 10 else None)     # the light voice is back after 10 s
                n += 1
            return n
        self.step()
        waits = [seconds_until_clear() for _ in range(4)]
        self.assertEqual([w // 60 for w in waits], [1, 3, 10, 10])
        self.now += Guard.QUIET + 1
        self.assertEqual(seconds_until_clear() // 60, 1)

    def test_pageins_and_pressure_and_footprint(self):
        self.step()
        self.assertEqual([self.step(pages=9000).reason for _ in range(3)], [None, None, "paging"])
        self.mac.level = 2
        r = self.step()
        self.assertEqual((r.reason, r.unload, r.refuse), ("memory", True, False))
        self.mac.level, self.mac.fp = 1, int(15.5 * GIB)
        r = self.step()
        self.assertEqual((r.refuse, r.unload, r.fatal), (True, True, False))


class TheaterTurnTests(unittest.TestCase):
    """Captions a viewer is about to run out of go first, but not for ever."""

    def setUp(self):
        self.now = 1000.0
        self.s = Scheduler(clock=lambda: self.now)

    def put(self, urgent=0, voice=None, within=1e9, priority=0):
        job = Background(iter(()), priority, voice, None, urgent, self.now, self.now + within)
        self.s.put_background(job)
        return job

    def run_with(self, urgent, steps, seconds=0.0, **voice):
        """Another urgent caption is there at every turn; the voice always has more steps. True where the voice had its turn."""
        self.put(voice="taiwan_f", **voice)
        order = []
        for _ in range(steps):
            self.put(urgent)
            job = self.s._pick()[2]
            order.append(bool(job.voice))
            if job.voice:
                self.s.put_background(job, again=True)
            self.now += seconds
        return order

    def test_a_voice_is_not_starved_by_a_thousand_urgent_captions(self):
        order = self.run_with(2, 1000)
        self.assertEqual(sum(order), 1000 // (URGENT_ROW + 1))
        self.assertEqual(order[:URGENT_ROW + 1], [False] * URGENT_ROW + [True])      # captions first, all the same

    def test_a_voice_that_is_due_goes_first_while_captions_can_wait(self):
        self.assertTrue(all(self.run_with(1, 50, within=5)))

    def test_captions_about_to_be_gone_go_before_a_voice_that_is_due(self):
        self.assertEqual(sum(self.run_with(2, 40, within=1)), 10)

    def test_a_voice_that_has_waited_long_goes_before_captions_that_can_wait(self):
        order = self.run_with(1, 40, seconds=0.5)
        self.assertEqual(sum(order[:16]), 4)
        self.assertTrue(all(order[17:]))

    def test_the_owners_captions_do_not_wait_for_the_voice_of_a_guest(self):
        self.assertFalse(any(self.run_with(2, 100, priority=1, within=0)))


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.s = Scheduler()
        self.a, self.b, self.c = (Lane(k) for k in "abc")
        for l in (self.a, self.b, self.c):
            self.s.add(l)

    def test_captions_round_robin_and_before_voice(self):
        self.a.voice = "kokoro"
        self.s.put_speech(self.a, "say")
        for j in ("a1", "a2"): self.s.put_caption(self.a, j)
        self.s.put_caption(self.b, "b1")
        self.s.put_partial(self.c, "p")
        got = [self.s.next(0)[2] for _ in range(4)]
        self.assertEqual(got, ["a1", "b1", "a2", "say"])

    def test_backlog_drops_oldest_of_own_lane_only(self):
        self.s.put_caption(self.b, "b1")
        self.assertEqual([self.s.put_caption(self.a, f"a{i}") for i in range(3)], [None, None, "a0"])
        self.assertEqual(list(self.b.captions), ["b1"])

    def test_voice_paused_while_three_seconds_ahead(self):
        self.s.put_speech(self.a, "say")
        self.a.generated = 3.1
        self.assertIsNone(self.s.next(0))
        self.s.add_played(self.a, 0.2)
        self.assertEqual(self.s.next(0)[2], "say")

    def test_admission(self):
        self.assertIsNone(self.s.admit_voice("kokoro", self.a))
        self.a.voice = "qwen"
        self.assertEqual(self.s.admit_voice("qwen", self.b), "voice_capacity")
        self.assertEqual(self.s.admit_voice("kokoro", self.b), "engine_in_use")
        self.a.voice = self.b.voice = "kokoro"
        self.assertEqual(self.s.admit_voice("kokoro", self.c), "voice_capacity")

    def test_load_limit_refuses_voice(self):
        self.assertEqual(self.s.admit_voice("qwen", self.a), "voice_capacity")   # 3 x 0.19 + 0.43 > 0.70
        self.s.remove(self.b)
        self.assertEqual(self.s.admit_voice("taiwan_f", self.a), "voice_capacity")   # 2 x 0.19 + 0.50
        self.s.remove(self.c)
        self.assertIsNone(self.s.admit_voice("qwen", self.a))
        self.s.rtf["taiwan_f"].extend([(self.s.clock(), 0.65)] * 20)
        self.assertGreater(self.s.load("taiwan_f"), 0.70)
        self.assertIsNone(self.s.admit_voice("taiwan_f", self.a))    # alone: measured overload decides
        self.s.frozen = True
        self.assertEqual(self.s.admit_voice("taiwan_f", self.a), "voice_capacity")

    def test_a_connected_but_silent_viewer_does_not_block_the_voice(self):
        now = [1000.0]
        s = Scheduler(clock=lambda: now[0])
        left_on, mine = Lane("left_on"), Lane("mine")
        s.add(left_on)
        now[0] += 31
        s.add(mine)
        self.assertIsNone(s.admit_voice("taiwan_f", mine))
        mine.voice = "taiwan_f"
        self.assertLess(s.load(), 0.70)
        s.put_caption(left_on, "speech again")                 # counted from its first sentence on
        self.assertGreater(s.load(), 0.70)
        mine.voice = None
        self.assertEqual(s.admit_voice("taiwan_f", mine), "voice_capacity")
        now[0] += 31
        left_on.voice = "taiwan_f"                             # a voice keeps its place while it is quiet
        self.assertEqual(s.admit_voice("taiwan_f", mine), "voice_capacity")


if __name__ == "__main__":
    unittest.main()
