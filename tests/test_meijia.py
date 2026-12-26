import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from server.engine import Engine
from server.meijia import Meijia
from server.natural import NAMES, VOICES, read_reference
from server.scheduler import MAX_VOICE
from server.taiwan import Taiwan
from server.worker import HEAVY, LIGHT
from tests.fakes import Bench, Client, tone


class TaiwanVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_voice_session_and_no_substitution(self):
        b = Bench()
        self.addCleanup(b.worker.scheduler.stop)
        c = Client(b, 1)
        await b.ready(c, mode="voice", voice="meijia")
        c.feed(np.concatenate([tone(1), tone(0.32, 0)]))
        await b.until(lambda: c.of("tts.end"))
        self.assertEqual(c.of("session.ready")[0]["voice"], "meijia")
        self.assertEqual([call for call in b.engine.calls if call[0] == "load_voice"],
                         [("load_voice", "meijia")])

    async def test_missing_voice_keeps_captions(self):
        b = Bench()
        self.addCleanup(b.worker.scheduler.stop)
        c = Client(b, 1)
        with patch.object(b.engine, "load_voice", side_effect=RuntimeError("missing")):
            await b.ready(c, mode="voice", voice="meijia")
        self.assertEqual(c.of("session.ready")[0]["mode"], "captions")
        self.assertEqual(c.of("voice.unavailable")[0]["reason"], "engine_failed")

    @unittest.skipUnless(sys.platform == "darwin", "requires signed TaiwanVoice and macOS voices")
    def test_local_voice_consistent_across_language_changes(self):
        exe = Path(os.environ.get("YTT_VOICE", Path(__file__).resolve().parents[2] / "bin/TaiwanVoice"))
        voice = Meijia(exe)
        self.addCleanup(voice.close)
        sentence = "大家好，歡迎回到我的頻道。"
        first = voice.render(sentence)
        self.assertGreater(first.size, 24000)
        for s in ["我哋今日要去睇戲。", "今天介紹 MacBook Pro 以及 AI。", "Apple", "台灣的計程車。"]:
            audio = voice.render(s)
            self.assertGreater(np.max(np.abs(audio)), 0.01)
            self.assertTrue(np.isfinite(audio).all())
        np.testing.assert_allclose(voice.render(sentence), first, atol=1e-5)

    @unittest.skipUnless(sys.platform == "darwin", "requires signed TaiwanVoice and macOS voices")
    def test_local_voice_streams_before_the_sentence_is_finished(self):
        voice = Meijia(Path(os.environ.get("YTT_VOICE", Path(__file__).resolve().parents[2] / "bin/TaiwanVoice")))
        self.addCleanup(voice.close)
        voice.render("你好。")
        chunks = list(voice.stream("麻煩大家按讚、訂閱、分享，開啟小鈴鐺，這樣才不會錯過下一支影片。"))
        self.assertGreater(len(chunks), 10)
        self.assertLess(chunks[0].size, 24000 // 4)


HELPER = """#!{python}
import struct, sys
for line in sys.stdin.buffer:                      # frame k of a sentence holds its length + k
    n = float(len(line.decode().strip()))
    for k in range(4):
        sys.stdout.buffer.write(struct.pack("<I3f", 12, *[n + k] * 3)); sys.stdout.buffer.flush()
    sys.stdout.buffer.write(struct.pack("<I", 0)); sys.stdout.buffer.flush()
"""


class StreamingTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        exe = Path(d.name) / "helper"
        exe.write_text(HELPER.format(python=sys.executable)); exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        self.voice = Meijia(exe); self.addCleanup(self.voice.close)

    def test_two_listeners_take_turns_without_mixing(self):
        a, b = self.voice.stream("一"), self.voice.stream("二二二二二二二二二二")
        got = [next(a), next(b), next(a), next(b), *a, *b]
        self.assertEqual([x[0] for x in got], [1, 10, 2, 11, 3, 4, 12, 13])

    def test_cancelled_sentence_does_not_leak_into_the_next(self):
        a = self.voice.stream("一"); next(a); a.close()
        self.assertEqual(self.voice.render("二二").tolist(), [2.0] * 3 + [3.0] * 3 + [4.0] * 3 + [5.0] * 3)

    def test_dead_helper_is_an_error(self):
        self.voice.proc.kill()
        with self.assertRaises((RuntimeError, OSError)):
            self.voice.render("一")


class NaturalVoiceTests(unittest.IsolatedAsyncioTestCase):
    def test_references_are_complete_and_simplified(self):
        taiwan = Taiwan()
        self.assertEqual(set(NAMES), {"taiwan_f", "taiwan_m"})
        for name in NAMES.values():
            pcm, text = read_reference(name)
            self.assertTrue(4 < len(pcm) / 24000 < 10)
            self.assertGreater(np.abs(pcm).max(), 0.3)
            self.assertLess(np.abs(pcm[-11000:]).max(), 0.001)         # or every sentence starts with silence
            self.assertEqual(text, taiwan.to_simplified(text))     # Traditional text makes it speak Cantonese
            self.assertIn("description", json.loads((VOICES / "voices.json").read_text(encoding="utf-8"))[name])

    def test_the_model_never_sees_traditional_text(self):
        seen = []

        class Voice:
            def stream(self, phrases):
                for text in phrases:
                    seen.append(text)
                    yield np.full(4800, 0.5, np.float32)

        e = Engine(Path("/nowhere"))
        e.voice, e._tts = "taiwan_f", Voice()
        self.assertTrue(b"".join(e.speak("這不是科學家第一次嘗試這個實驗。")))
        self.assertEqual(seen, ["这不是科学家第一次尝试这个实验。"])

    def test_every_voice_has_limits_and_a_guard(self):
        self.assertEqual(set(HEAVY + LIGHT), set(MAX_VOICE))

    async def test_each_choice_is_kept_as_asked(self):
        for voice in NAMES:
            b = Bench()
            self.addCleanup(b.worker.scheduler.stop)
            c = Client(b, 1)
            await b.ready(c, mode="voice", voice=voice)
            c.feed(np.concatenate([tone(1), tone(0.32, 0)]))
            await b.until(lambda: c.of("tts.end"))
            self.assertEqual(c.of("session.ready")[0]["voice"], voice)
            self.assertEqual([x for x in b.engine.calls if x[0] == "load_voice"], [("load_voice", voice)])

    async def test_mode_and_voice_must_agree(self):
        for i, (mode, voice) in enumerate([("captions", "taiwan_f"), ("voice", "off"), ("voice", "someone"), ("voice", ["x"])]):
            b = Bench()
            self.addCleanup(b.worker.scheduler.stop)
            c = Client(b, 1); c.start(mode=mode, voice=voice)
            self.assertEqual(c.of("error")[0]["code"], "bad_mode", (mode, voice))
