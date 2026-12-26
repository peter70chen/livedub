"""Speaking and showing a sentence while it is being translated, and what the translator remembers."""
import unittest
from pathlib import Path

import numpy as np

from server.engine import NOTHING, Engine, Prefix, pcm16, trim_silence
from server.phrases import Phraser
from server.scheduler import IN_HAND
from server.taiwan import RejectedText, Taiwan
from tests.fakes import Bench, Client, FakeEngine, tone

SENTENCE = np.concatenate([tone(1), tone(0.8, 0)])


def cut(pieces, **kw):
    p = Phraser(**kw)
    out = [x for piece in pieces for x in p.feed(piece)]
    return out + [r] if (r := p.rest()) else out


class PhraserTests(unittest.TestCase):
    def test_cuts_at_punctuation_in_any_chunking(self):
        text = "說真的，這台相機比我的好用，而且便宜。"
        want = ["說真的，這台相機比我的好用，", "而且便宜。"]
        for n in (1, 2, 3, 7, 50):
            self.assertEqual(cut([text[i:i + n] for i in range(0, len(text), n)]), want)

    def test_short_openings_wait_for_company(self):
        self.assertEqual(cut("不過，我覺得還好，你呢？"), ["不過，我覺得還好，", "你呢？"])

    def test_numbers_and_closing_marks_stay_whole(self):
        self.assertEqual(cut("價格大約是12，000元，很貴。"), ["價格大約是12，000元，", "很貴。"])
        self.assertEqual(cut("我們約在早上10：30出發，好嗎？"), ["我們約在早上10：30出發，", "好嗎？"])
        self.assertEqual(cut("他問我：「真的假的？」我說對。"), ["他問我：「真的假的？」", "我說對。"])

    def test_nothing_is_spoken_from_an_open_bracket(self):
        self.assertEqual(cut("這是拉麵（日本的，很有名）很好吃。"), ["這是拉麵（日本的，很有名）很好吃。"])

    def test_without_punctuation_only_before_a_word_where_one_can_breathe(self):
        words = lambda t: [w for w in __import__("re").split(r"(因為|所以|上個禮拜|終於|它|送去|維修)", t) if w]
        text = "我爺爺的相機壞掉很久了所以上個禮拜送去維修"
        self.assertEqual(cut(text, words=words), ["我爺爺的相機壞掉很久了", "所以上個禮拜送去維修"])
        self.assertEqual(cut(text), [text])

    def test_terms_are_never_cut(self):
        engine = Engine(Path("/nowhere"))
        engine.voice = "taiwan_f"
        for text in ("這個影片的評論區裡面大家都在討論人工智慧到底會不會取代工程師的工作",
                     "我們公司明年要僱用300個人來開發新的大型語言模型和相關的演算法"):
            p = engine.phraser()
            parts = [x for c in text for x in p.feed(c)] + [p.rest()]
            self.assertEqual("".join(parts), text)
            self.assertGreater(len(parts), 1)
            terms = engine.taiwan.apply_terms
            self.assertEqual("".join(map(terms, parts)), terms(text))
            self.assertFalse([a for a, b in zip(parts, parts[1:]) if a[-1].isdigit() and b[0] in "0123456789個"])


class SoundTests(unittest.TestCase):
    def test_waiting_for_text_passes_through_and_costs_no_sound(self):
        loud, quiet = np.full(4800, 0.5, np.float32), np.zeros(9600, np.float32)
        got = list(pcm16(trim_silence([loud, quiet, NOTHING, NOTHING, loud], max_pause=0.16)))
        self.assertEqual(got.count(b""), 2)
        whole = b"".join(got)
        self.assertEqual(whole, b"".join(pcm16(trim_silence([loud, quiet, loud], max_pause=0.16))))
        self.assertEqual(len(whole) // 2, 4800 + round(24000 * 0.16) + 4800)


class PrefixTests(unittest.TestCase):
    class Cache:
        def __init__(self): self.offset, self.limit = 0, 20
        def is_trimmable(self): return self.offset < self.limit
        def trim(self, n): self.offset -= n

    def prefix(self):
        p = Prefix.__new__(Prefix)
        p.model, p._make = None, lambda _: [self.Cache()]
        p.cache, p.ids = p._make(None), []
        return p

    def read(self, p, ids, ahead=0):
        todo = p.keep(ids)
        p.cache[0].offset += len(todo) + ahead
        p.note(todo)
        return todo

    def test_only_what_is_new_is_read(self):
        p = self.prefix()
        self.assertEqual(self.read(p, [1, 2, 3]), [1, 2, 3])
        self.assertEqual(self.read(p, [1, 2, 3, 4, 5], ahead=1), [4, 5])
        self.assertEqual(self.read(p, [1, 2, 9]), [9])               # and the library's extra token is gone
        self.assertEqual((p.ids, p.cache[0].offset), ([1, 2, 9], 3))
        self.assertEqual(self.read(p, [1, 2, 9]), [9])               # never nothing: the model needs an input

    def test_beyond_the_window_it_starts_again(self):
        p = self.prefix()
        self.read(p, list(range(25)))
        self.assertEqual(self.read(p, [0, 1, 7]), [0, 1, 7])


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def bench(self, **kw):
        self.b = Bench(engine=FakeEngine(**kw))
        self.addCleanup(self.b.worker.scheduler.stop)
        self.c = Client(self.b, 1)
        return self.b, self.b.engine, self.c

    async def test_voice_and_caption_begin_before_the_translation_is_complete(self):
        b, e, c = await self.bench(delay=0.02)
        e.written["hello there."] = ["說真的這台，", "相機", "比我", "的還", "要好", "用很", "多。"]
        await b.ready(c, mode="voice", voice="kokoro")
        c.feed(SENTENCE)
        await b.until(lambda: c.of("tts.end") and c.of("caption.final"))
        kinds = [x["type"] for x in c.order if isinstance(x, dict)]
        self.assertLess(kinds.index("caption.partial"), kinds.index("caption.final"))
        self.assertLess(kinds.index("tts.begin"), kinds.index("caption.final"))
        self.assertEqual({x["segment"] for x in c.of("tts.begin", "caption.partial", "caption.final", "tts.end")}, {1})
        shown = [x["text"] for x in c.of("caption.partial")]
        self.assertEqual(sorted(shown, key=len), shown)
        final = c.of("caption.final")[0]["text"]
        self.assertEqual(final, "說真的這台，相機比我的還要好用很多。")
        self.assertEqual([x[1] for x in e.calls if x[0] == "speak"], [final])        # one voice, one sentence
        self.assertEqual(sum(len(f.pcm) for f in c.audio) // 2, c.of("tts.end")[0]["samples"])

    async def test_voice_has_enough_in_hand_before_every_other_step(self):
        b, e, c = await self.bench(delay=0.004, chunk_s=0.1)
        e.written["hello there."] = ["先說這一段，"] + ["再說"] * 30
        await b.ready(c, mode="voice", voice="kokoro")
        lane, urgent, seen = b.worker.sessions[1].lane, b.worker.scheduler.urgent_speech, []

        def watch(before):
            got = urgent(before)
            if got is None and lane.active and lane.active.ready:
                seen.append((before, lane.until - b.worker.clock()))
            return got

        b.worker.scheduler.urgent_speech = watch
        c.feed(SENTENCE)
        await b.until(lambda: c.of("caption.final"))
        self.assertTrue(seen)
        for before, margin in seen:
            self.assertGreater(margin, IN_HAND[before] - 0.02)

    async def test_whole_sentence_cut_by_the_limit_is_spoken_soon(self):
        """It waited a full second for a continuation although the speaker had stopped."""
        for text, soon in (("It works well.", True), ("It works because", False)):
            b, e, c = await self.bench()
            e.script[0.5] = [text]
            await b.ready(c, mode="voice", voice="kokoro")
            c.feed(np.concatenate([tone(3.1), tone(0.4, 0)]))          # the cut falls into the last word
            s = b.worker.sessions[1]
            await b.until(lambda: c.of("caption.final"))
            self.assertTrue(c.of("caption.final")[0]["forced"] and c.of("caption.final")[0]["incomplete"])
            c.feed(tone(0.3, 0)); s.tick()
            self.assertEqual(s.assembler.tail is None, soon, text)
            b.worker.scheduler.stop()

    async def test_interrupted_preparation_is_taken_up_again(self):
        b, e, c = await self.bench()
        await b.ready(c)
        await b.until(lambda: ("prepare", "en", ()) in e.calls)
        w, lane, busy = b.worker, b.worker.sessions[1].lane, [True, False]
        w.scheduler.waiting = lambda: busy.pop(0) if busy else False
        n = len(e.calls)
        w.scheduler.put_ahead(lane, ("en", ()))
        await b.until(lambda: e.calls[n:].count(("prepare", "en", ())) == 2)

    async def test_unfinished_sentence_is_shown_but_not_spoken_early(self):
        b, e, c = await self.bench()
        e.script[0.5] = ["I bought it because"]
        e.written["I bought it because"] = ["我買了它，", "因為"]
        await b.ready(c, mode="voice", voice="kokoro")
        c.feed(np.concatenate([tone(1), tone(0.3, 0)]))
        await b.until(lambda: c.of("caption.final"))
        self.assertTrue(c.of("caption.final")[0]["incomplete"])
        self.assertFalse(c.of("tts.begin"))

    async def test_rejected_in_the_middle_ends_the_voice_cleanly(self):
        b, e, c = await self.bench()
        e.script[0.5] = ["first one.", "second one."]
        e.written["first one."] = ["前半句還可以，後面", RejectedText("truncated")]
        await b.ready(c, mode="voice", voice="kokoro")
        c.feed(SENTENCE)
        await b.until(lambda: c.of("tts.end"))
        self.assertEqual(c.of("segment.rejected")[0]["code"], "truncated")
        c.feed(SENTENCE)
        await b.until(lambda: len(c.of("tts.end")) == 2)
        self.assertEqual(c.of("caption.final")[0]["text"], "譯：second one.")
        self.assertEqual(e.contexts[-1], ())                             # nothing to learn from a failure

    async def test_pause_in_the_middle_stops_translation_and_voice(self):
        b, e, c = await self.bench(delay=0.03)
        e.written["hello there."] = ["先說這一段，"] + ["再說"] * 40
        await b.ready(c, mode="voice", voice="kokoro")
        c.feed(SENTENCE)
        await b.until(lambda: c.of("tts.begin"))
        c.send(type="session.pause", sid=c.sid, epoch=1)
        await b.until(lambda: c.of("session.paused"))
        n = len(c.order)
        c.send(type="session.resume", sid=c.sid, epoch=2, source="en", mode="voice", voice="kokoro")
        await b.until(lambda: len(c.of("session.ready")) == 2, timeout=0.8)      # not after 40 more pieces
        self.assertFalse([x for x in c.order[n:] if not isinstance(x, dict)])
        self.assertIsNone(b.worker.sessions[1].lane.active)

    async def test_translator_sees_the_last_two_or_three_sentences(self):
        b, e, c = await self.bench()
        e.script[0.5] = [f"number {i}." for i in range(6)]
        await b.ready(c)
        for i in range(6):
            c.feed(SENTENCE)
            await b.until(lambda: len(c.of("caption.final")) == i + 1)
        pair = lambda i: (f"number {i}.", f"譯：number {i}.")
        self.assertEqual(e.contexts, [(), (pair(0),), (pair(0), pair(1)), (pair(0), pair(1), pair(2)),
                                      (pair(2), pair(3)), (pair(2), pair(3), pair(4))])
        await b.until(lambda: e.calls[-1][0] == "prepare")               # and the next prompt is read ahead
        self.assertEqual(e.calls[-1], ("prepare", "en", (pair(4), pair(5))))

    async def test_context_ends_with_the_language_a_long_silence_and_the_epoch(self):
        b, e, c = await self.bench()
        await b.ready(c)
        s = b.worker.sessions[1]
        s.context_for("en", 0)
        s.remember("a", "甲", 16000)
        self.assertEqual(s.context_for("en", 16000 * 20), (("a", "甲"),))
        self.assertEqual(s.context_for("en", 16000 * 40), ())
        s.remember("a", "甲", 16000)
        self.assertEqual(s.context_for("ja", 16000), ())
        s.remember("a", "甲", 16000); s.reset()
        self.assertEqual(s.context_for("ja", 16000), ())

    async def test_two_halves_reach_the_context_as_one_sentence(self):
        b, e, c = await self.bench()
        e.script[0.5] = ["彼が行くとは思い", "ません。", "はい。"]
        await b.ready(c, source="ja")
        c.feed(np.concatenate([tone(1), tone(0.3, 0), tone(1), tone(0.8, 0)]))
        await b.until(lambda: len(c.of("caption.final")) == 2)
        c.feed(SENTENCE)
        await b.until(lambda: len(c.of("caption.final")) == 3)
        self.assertEqual(e.contexts[-1], (("彼が行くとは思いません。", "譯：彼が行くとは思いません。"),))


if __name__ == "__main__":
    unittest.main()
