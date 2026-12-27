"""POST /v1/audio/transcriptions: the recogniser LiveDub has loaded already, for OpenAI clients."""
import asyncio
import base64
import io
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

import aiohttp
import numpy as np
from aiohttp.test_utils import TestClient, TestServer

from server.gateway import Gateway
from server.memory import OutOfBudget
from server.taiwan import Taiwan
from tests.fakes import Bench, Client, FakeEngine, tone

PATH = "/v1/audio/transcriptions"
RATE = 16000


def sine(seconds, rate=RATE, hz=440.0, level=0.5):
    return (level * np.sin(2 * np.pi * hz * np.arange(int(seconds * rate)) / rate)).astype(np.float32)


def samples(x, bits=16, floating=False):
    """Interleaved sample bytes; `x` is (frames,) or (frames, channels)."""
    x = np.asarray(x, np.float64).reshape(-1)
    if floating:
        return x.astype("<f4").tobytes()
    if bits == 8:
        return (np.round(x * 127) + 128).astype(np.uint8).tobytes()
    if bits == 16:
        return np.round(x * 32767).astype("<i2").tobytes()
    v = np.round(x * (2 ** 31 - 1)).astype("<i4")
    return v.tobytes() if bits == 32 else v.view(np.uint8).reshape(-1, 4)[:, 1:].tobytes()


def wav(x, rate=RATE, bits=16, floating=False, extensible=False):
    x = np.asarray(x)
    channels = 1 if x.ndim == 1 else x.shape[1]
    bits = 32 if floating else bits
    data, block = samples(x, bits, floating), channels * bits // 8
    tag = 3 if floating else 1
    fmt = struct.pack("<HHIIHH", 0xFFFE if extensible else tag, channels, rate, rate * block, block, bits)
    if extensible:
        fmt += struct.pack("<HHI", 22, bits, 0) + struct.pack("<H", tag) + bytes.fromhex("000000001000800000aa00389b71")
    chunks = (b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"JUNK" + struct.pack("<I", 3) + b"abc\0"
              + b"data" + struct.pack("<I", len(data)) + data)
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks


def form(data, filename="speech.wav", **fields):
    f = aiohttp.FormData()
    f.add_field("file", data, filename=filename, content_type="application/octet-stream")
    for name, value in fields.items():
        f.add_field(name, str(value))
    return f


class AsrEngine(FakeEngine):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.taiwan = Taiwan()
        self.loads, self.heard, self.replies = 0, [], []
        self.running = self.most = 0

    def load(self):
        self._on_thread()
        self.loads += 1

    def recognize(self, pcm, source):
        self._on_thread()
        self.running += 1
        self.most = max(self.most, self.running)
        self.heard.append((np.array(pcm), source, threading.current_thread().name))
        time.sleep(self.delay)
        self.running -= 1
        text, language = self.replies.pop(0) if self.replies else ("hello there.", "en")
        return text, (language if source == "auto" else source)


class AsrCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / "run").mkdir()
        self.engine = AsrEngine()
        self.b = Bench(self.engine)
        self.w = self.b.worker
        self.g = Gateway(self.w, root, {"gateway_port": 1})
        self.http = TestClient(TestServer(self.g.app()), cookie_jar=aiohttp.DummyCookieJar())
        await self.http.start_server()
        self.token, self.invite = self.device("owner")
        self.auth = {"Authorization": f"Bearer {self.token}"}

    async def asyncTearDown(self):
        await self.http.close()
        self.w.scheduler.stop()
        self.w.thread.join(2)

    def device(self, tier="guest", **kw):
        invite, code = self.g.store.create(tier=tier, **kw)
        _, token = self.g.store.exchange(code, "test", "peer")
        return token, invite

    async def post(self, data=None, headers=None, **kw):
        return await self.http.post(PATH, data=data, headers={**self.auth, **(headers or {})}, **kw)

    async def ok(self, data=None, headers=None, **kw):
        r = await self.post(data, headers, **kw)
        self.assertEqual(r.status, 200, await r.text())
        return await r.json()

    async def refused(self, status, code, data=None, headers=None, **kw):
        r = await self.post(data, headers, **kw)
        self.assertEqual((r.status, (await r.json())["error"]), (status, code))
        return r


class FormatTests(AsrCase):
    def assertHeard(self, expected, delta=0.01):
        pcm, _, thread = self.engine.heard[-1]
        self.assertEqual((pcm.dtype, thread, len(pcm)), (np.float32, "mlx", len(expected)))
        np.testing.assert_allclose(pcm, expected, atol=delta)

    async def test_multipart_wav(self):
        got = await self.ok(form(wav(sine(1)), model="whisper-1", prompt="names", language="auto"))
        self.assertEqual((got["text"], got["language"]), ("hello there.", "en"))
        self.assertEqual(sorted(got), ["language", "latency_ms", "text"])
        self.assertIsInstance(got["latency_ms"], float)
        self.assertEqual(got["latency_ms"], round(got["latency_ms"], 1))
        self.assertHeard(sine(1))
        self.assertEqual(self.engine.heard[0][1], "auto")

    async def test_multipart_44100_stereo_becomes_16k_mono(self):
        left, right = sine(1, 44100, level=0.6), sine(1, 44100, level=0.2)
        await self.ok(form(wav(np.stack([left, right], 1), 44100)))
        self.assertHeard(sine(1, level=0.4))

    async def test_resampling_does_not_fold_high_sounds_into_speech(self):
        await self.ok(form(wav(sine(1, 48000, hz=440) + sine(1, 48000, hz=12000, level=0.4), 48000)))
        pcm = self.engine.heard[-1][0]
        np.testing.assert_allclose(pcm[200:-200], sine(1, hz=440)[200:-200], atol=0.01)       # the ends ring a little

    async def test_sample_formats(self):
        stereo = np.stack([sine(0.5), sine(0.5)], 1)
        for name, data in (("8", wav(sine(0.5), bits=8)), ("24", wav(sine(0.5), bits=24)), ("32", wav(sine(0.5), bits=32)),
                           ("float", wav(sine(0.5), floating=True)), ("extensible", wav(stereo, bits=24, extensible=True)),
                           ("six channels", wav(np.stack([sine(0.5)] * 6, 1)))):
            with self.subTest(name):
                await self.ok(form(data))
                self.assertHeard(sine(0.5))

    async def test_a_streamed_wav_does_not_know_its_length(self):
        data = bytearray(wav(sine(0.5)))
        at = data.index(b"data") + 4
        data[at:at + 4] = b"\xff\xff\xff\xff"
        await self.ok(form(bytes(data)))
        self.assertHeard(sine(0.5))

    async def test_raw_wav(self):
        for kind in ("audio/wav", "audio/x-wav", "audio/wave", "application/octet-stream"):
            with self.subTest(kind):
                await self.ok(wav(sine(0.5)), {"Content-Type": kind})
                self.assertHeard(sine(0.5))

    async def test_raw_pcm(self):
        await self.ok(samples(sine(0.5)), {"Content-Type": "audio/pcm"})
        self.assertHeard(sine(0.5))
        stereo = np.stack([sine(0.5, 8000), sine(0.5, 8000)], 1)
        r = await self.post(samples(stereo), {"Content-Type": "audio/pcm"},
                            params={"sample_rate": "8000", "channels": "2", "language": "ja", "response_format": "text"})
        self.assertEqual((r.status, await r.text()), (200, "hello there."))
        self.assertHeard(sine(0.5), delta=0.02)
        self.assertEqual(self.engine.heard[-1][1], "ja")

    async def test_multipart_pcm_with_a_sample_rate(self):
        await self.ok(form(samples(sine(0.5)), "speech.pcm", sample_rate=16000))
        self.assertHeard(sine(0.5))

    async def test_json(self):
        b64 = lambda b: base64.b64encode(b).decode()      # noqa: E731
        for name, body in (
                ("wav", {"audio_base64": b64(wav(sine(0.5))), "format": "wav"}),
                ("guessed", {"audio_base64": b64(wav(sine(0.5)))}),
                ("wav called pcm", {"audio_base64": b64(wav(sine(0.5))), "format": "pcm_s16le"}),
                ("s16", {"audio_base64": b64(samples(sine(0.5))), "format": "pcm_s16le", "sample_rate": 16000, "channels": 1}),
                ("f32", {"audio_base64": b64(samples(sine(0.5), floating=True)), "format": "pcm_f32le"})):
            with self.subTest(name):
                got = await self.ok(json={**body, "language": "auto", "response_format": "json"})
                self.assertEqual(got["text"], "hello there.")
                self.assertHeard(sine(0.5))

    async def test_text_response(self):
        self.engine.replies = [("好的，OK。", "zh")]
        r = await self.post(form(wav(sine(0.5)), response_format="text"))
        self.assertEqual((r.status, r.headers["Content-Type"], await r.text()), (200, "text/plain; charset=utf-8", "好的，OK。"))
        self.assertEqual(r.headers["Cache-Control"], "no-store")

    async def test_a_very_short_sound_is_padded(self):
        await self.ok(form(wav(sine(0.05))))
        self.assertEqual(len(self.engine.heard[0][0]), RATE // 2)


class LanguageTests(AsrCase):
    SIMPLIFIED, TAIWAN = "帮我打开 YouTube 的 settings，这个视频很好。", "幫我開啟 YouTube 的 settings，這個影片很好。"

    async def say(self, text, detected, **fields):
        self.engine.replies = [(text, detected)]
        return await self.ok(form(wav(sine(0.5)), **fields))

    async def test_chinese_comes_back_as_taiwan_chinese_and_english_stays(self):
        for asked, hint in (("zh", "zh"), ("zh-TW", "zh"), ("zh-Hant", "zh"), ("auto", "auto"), ("", "auto"), (None, "auto")):
            with self.subTest(asked):
                got = await self.say(self.SIMPLIFIED, "zh", **({} if asked is None else {"language": asked}))
                self.assertEqual((got["text"], got["language"]), (self.TAIWAN, "zh"))
                self.assertEqual(self.engine.heard[-1][1], hint)

    async def test_simplified_only_when_asked_for(self):
        for asked in ("zh-CN", "zh-Hans", "zh_cn"):
            with self.subTest(asked):
                self.assertEqual((await self.say(self.SIMPLIFIED, "zh", language=asked))["text"], self.SIMPLIFIED)

    async def test_other_languages_are_left_alone(self):
        got = await self.say("これは発売する国です", "ja")
        self.assertEqual((got["text"], got["language"]), ("これは発売する国です", "ja"))
        self.assertEqual((await self.say("Hello.", "en", language="en-US"))["language"], "en")
        self.assertEqual(self.engine.heard[-1][1], "en")
        self.assertIsNone((await self.say("mm", None))["language"])

    async def test_what_a_translation_may_not_contain_a_transcript_may(self):
        for said in ("Please open the settings page for me right now.", "这个 café 很好"):
            with self.subTest(said):
                got = await self.say(said, "zh", language="zh")
                self.assertEqual(got["text"], said.replace("这个", "這個"))

    async def test_unknown_language(self):
        await self.refused(400, "unsupported_language", form(wav(sine(0.5)), language="tlh"))
        self.assertFalse(self.engine.heard)


class AccessTests(AsrCase):
    async def test_only_a_paired_device(self):
        cast = self.g.store.cast_token(self.invite)          # the iOS Shortcut's key may submit a video and nothing else
        for headers in ({}, {"Authorization": "Bearer nonsense"}, {"Authorization": f"Bearer {cast}"}):
            r = await self.http.post(PATH, data=wav(sine(0.5)), headers=headers)
            self.assertEqual((r.status, await r.json()), (401, {"error": "unauthorized"}))
        self.assertEqual((self.engine.loads, self.engine.heard), (0, []))
        await self.ok(form(wav(sine(0.5))))

    async def test_session_cookie_but_not_from_another_site(self):
        cookie = {"Cookie": f"ld_session={self.token}", "Content-Type": "audio/wav"}
        r = await self.http.post(PATH, data=wav(sine(0.5)), headers=cookie)
        self.assertEqual(r.status, 200)
        r = await self.http.post(PATH, data=wav(sine(0.5)), headers={**cookie, "Origin": "https://evil.example"})
        self.assertEqual(r.status, 403)
        self.assertEqual(len(self.engine.heard), 1)

    async def test_revoked_device(self):
        self.g.store.revoke(self.invite.id)
        self.assertEqual((await self.post(wav(sine(0.5)))).status, 401)

    async def test_guests_pay_with_their_minutes(self):
        token, invite = self.device(daily_minutes=1)
        guest = {"Authorization": f"Bearer {token}", "Content-Type": "audio/wav"}
        await self.ok(wav(sine(40)), guest)
        self.assertAlmostEqual(self.g.store.used_today(invite), 40, delta=0.01)
        await self.ok(wav(sine(30)), guest)                  # the last one may go over, as a sentence does
        await self.refused(403, "quota", wav(sine(1)), guest)

    async def test_owner_is_not_charged(self):
        await self.ok(form(wav(sine(2))))
        self.assertEqual(self.g.store.used_today(self.invite), 0)

    async def test_audio_may_be_large_but_nothing_else_may(self):
        self.assertGreater(len(wav(sine(30))), 16 * 1024)
        await self.ok(form(wav(sine(30))))
        await self.ok(wav(sine(30)), {"Content-Type": "audio/wav"})
        await self.ok(json={"audio_base64": base64.b64encode(wav(sine(30))).decode()})
        big = {"invite_code": "x" * 20000}
        self.assertEqual((await self.http.post("/api/v1/pair", json=big)).status, 413)
        self.assertEqual((await self.http.post("/api/v1/theater/jobs", json=big, headers=self.auth)).status, 413)

    async def test_more_than_the_limit(self):
        async def chunked():
            for _ in range(8):
                yield b"\1" * 1000

        with mock.patch("server.gateway.MAX_AUDIO_BODY", 4000):
            await self.refused(413, "too_large", wav(sine(1)), {"Content-Type": "audio/wav"})
            await self.refused(413, "too_large", chunked(), {"Content-Type": "audio/pcm"})
            await self.refused(413, "too_large", form(wav(sine(1))))
            await self.refused(413, "too_large", json={"audio_base64": "A" * 8000})
            many = form(wav(sine(0.05)), a="x" * 1500, b="x" * 1500)
            await self.refused(413, "too_large", many)
        self.assertFalse(self.engine.heard)

    async def test_limit_is_25_mib(self):
        from server import gateway

        self.assertEqual((gateway.MAX_AUDIO_BODY, gateway.MAX_BODY), (25 * 1024 * 1024, 16 * 1024))

    async def test_a_body_that_never_arrives(self):
        async def stuck():
            yield b"RIFF"
            await asyncio.sleep(1)

        with mock.patch("server.gateway.UPLOAD_SECONDS", 0.1):
            await self.refused(408, "upload_timeout", stuck(), {"Content-Type": "audio/wav"})
        self.assertEqual(self.g.asr_uploads, 0)


class ErrorTests(AsrCase):
    async def test_requests_that_make_no_sense(self):
        raw = {"Content-Type": "audio/wav"}
        b64 = base64.b64encode(wav(sine(0.5))).decode()
        no_file = aiohttp.FormData()
        no_file.add_field("model", "whisper-1", content_type="text/plain")
        cases = (
            ("empty body", "empty_audio", {"data": b"", "headers": raw}),
            ("empty file", "empty_audio", {"data": form(b"")}),
            ("no samples", "empty_audio", {"data": form(wav(sine(0)))}),
            ("silence", "silent_audio", {"data": form(wav(np.zeros(RATE)))}),
            ("corrupt wav", "bad_audio", {"data": b"RIFF\0\0\0\0WAVEjunk", "headers": raw}),
            ("header only", "bad_audio", {"data": wav(sine(0.5))[:30], "headers": raw}),
            ("not audio", "unsupported_audio", {"data": form(b"hello, this is text")}),
            ("playlist", "unsupported_audio", {"data": form(b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n")}),
            ("odd pcm", "bad_audio", {"data": b"\1\2\3", "headers": {"Content-Type": "audio/pcm"}}),
            ("not finite", "bad_audio", {"data": form(wav(np.full(800, np.nan), floating=True))}),
            ("absurd rate", "bad_audio", {"data": samples(sine(0.5)), "headers": {"Content-Type": "audio/pcm"},
                                          "params": {"sample_rate": "1"}}),
            ("rate is no number", "bad_request", {"data": samples(sine(0.5)), "headers": {"Content-Type": "audio/pcm"},
                                                  "params": {"sample_rate": "fast"}}),
            ("rate is infinite", "bad_request", {"data": '{"audio_base64": "AAAA", "format": "pcm_s16le", "sample_rate": Infinity}',
                                                 "headers": {"Content-Type": "application/json"}}),
            ("channels", "bad_audio", {"data": samples(sine(0.5)), "headers": {"Content-Type": "audio/pcm"},
                                       "params": {"channels": "0"}}),
            ("no file field", "missing_file", {"data": no_file}),
            ("bad base64", "bad_base64", {"json": {"audio_base64": "@@not base64@@"}}),
            ("no base64", "missing_file", {"json": {}}),
            ("base64 is a number", "bad_base64", {"json": {"audio_base64": 5}}),
            ("unknown format", "bad_request", {"json": {"audio_base64": b64, "format": "mp9"}}),
            ("not an object", "bad_request", {"json": [1]}),
            ("broken json", "bad_request", {"data": b"{", "headers": {"Content-Type": "application/json"}}),
            ("broken form", "bad_request", {"data": b"x", "headers": {"Content-Type": "multipart/form-data"}}),
            ("srt", "unsupported_response_format", {"data": form(wav(sine(0.5)), response_format="srt")}),
        )
        for name, code, kw in cases:
            with self.subTest(name):
                await self.refused(400, code, **kw)
        self.assertEqual((self.engine.heard, self.g.asr_uploads), ([], 0))

    async def test_recordings_are_decoded_one_at_a_time(self):
        """Converting may need much memory for a moment, and going over the worker's cap ends LiveDub too."""
        from server import asr_audio

        real, running, most = asr_audio.decode, 0, 0

        async def slow(*args):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.05)
            running -= 1
            return await real(*args)

        with mock.patch("server.asr_audio.decode", slow):
            await asyncio.gather(*(self.ok(form(wav(sine(0.5)))) for _ in range(3)))
        self.assertEqual(most, 1)

    async def test_other_content_types(self):
        await self.refused(415, "unsupported_media_type", "x", {"Content-Type": "text/plain"})

    async def test_longer_than_five_minutes(self):
        await self.refused(400, "audio_too_long", form(wav(sine(301, 8000), 8000, bits=8)))
        self.assertFalse(self.engine.heard)

    async def test_the_model_fails_and_nothing_private_is_told_or_logged(self):
        with mock.patch.object(self.engine, "recognize", side_effect=RuntimeError("secret words")), \
                mock.patch("server.worker.log") as log:
            r = await self.refused(500, "transcription_failed", form(wav(sine(0.5))))
        self.assertNotIn("secret", await r.text())
        self.assertNotIn("secret", str(log.call_args_list))
        self.assertIn("RuntimeError", str(log.call_args_list))
        self.assertEqual((self.w.asr_requests, self.g.asr_uploads), (0, 0))
        await self.ok(form(wav(sine(0.5))))

    async def test_nothing_said_is_logged(self):
        self.engine.replies = [("secret words", "en")]
        with mock.patch("server.worker.log") as log:
            await self.ok(form(wav(sine(0.5))))
        self.assertNotIn("secret", str(log.call_args_list) + str(self.w.stats()))
        self.assertEqual(self.w.counters["asr_api"], 1)


class ProcessTests(unittest.TestCase):
    def test_the_gateway_does_not_import_the_worker(self):
        """The worker runs as __main__. Importing server.worker would make a second module with other classes,
        and what the real one raises would not be caught."""
        code = "import sys, server.gateway; sys.exit('server.worker' in sys.modules)"
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent.parent).returncode, 0)


class ModelTests(AsrCase):
    async def test_the_loaded_model_is_used_and_never_loaded_again(self):
        self.w.scheduler.put_control(self.w.load_captions)          # as at the start of the worker
        await self.b.until(lambda: self.w.loaded)
        await asyncio.gather(*(self.ok(form(wav(sine(0.5)))) for _ in range(3)))
        self.assertEqual(self.engine.loads, 1)

    async def test_requests_at_once_take_turns_on_the_models_thread(self):
        self.engine.delay = 0.05
        await asyncio.gather(*(self.ok(form(wav(sine(0.5)))) for _ in range(4)))
        self.assertEqual((self.engine.loads, self.engine.most, len(self.engine.heard)), (1, 1, 4))
        self.assertEqual({t for *_, t in self.engine.heard}, {"mlx"})
        self.assertEqual((self.w.asr_requests, self.g.asr_uploads), (0, 0))

    async def test_loads_again_after_the_idle_unload(self):
        await self.ok(form(wav(sine(0.5))))
        self.w.loaded = False
        await self.ok(form(wav(sine(0.5))))
        self.assertEqual(self.engine.loads, 2)

    async def test_using_it_keeps_the_models_loaded(self):
        self.w.used -= 10_000
        await self.ok(form(wav(sine(0.5))))
        self.assertLess(self.w.clock() - self.w.used, 5)

    async def test_no_room_for_the_models(self):
        with mock.patch.object(self.w.budget, "begin", side_effect=OutOfBudget("mt")):
            await self.refused(503, "server_busy", form(wav(sine(0.5))))

    async def test_no_room_to_listen_does_not_take_a_viewers_voice(self):
        c = Client(self.b, 1)
        await self.b.ready(c, mode="voice", voice="kokoro")
        with mock.patch.object(self.w.budget, "fits", return_value=False):
            await self.refused(503, "server_busy", form(wav(sine(0.5))))
        self.assertEqual(self.engine.voice, "kokoro")

    async def test_too_many_at_once(self):
        self.engine.delay = 0.2
        got = await asyncio.gather(*(self.post(form(wav(sine(0.5)))) for _ in range(7)))
        self.assertEqual(sorted(r.status for r in got), [200] * 4 + [429] * 3)
        busy = next(r for r in got if r.status == 429)
        self.assertEqual((await busy.json(), busy.headers["Retry-After"]), ({"error": "asr_busy"}, "2"))

    async def test_guests_leave_room_for_the_owner(self):
        self.engine.delay = 0.2
        guest = {"Authorization": f"Bearer {self.device()[0]}"}
        theirs = [asyncio.create_task(self.post(form(wav(sine(0.5))), guest)) for _ in range(4)]
        await self.b.until(lambda: self.engine.heard)
        await self.ok(form(wav(sine(0.5))))
        self.assertEqual(sorted([(await t).status for t in theirs]), [200, 200, 429, 429])

    async def test_the_bound_holds_without_the_gateway_too(self):
        pcm = sine(0.5)
        got = await asyncio.gather(*(self.w.transcribe_audio(pcm) for _ in range(6)), return_exceptions=True)
        self.assertEqual([getattr(r, "status", 200) for r in got], [200] * 4 + [429] * 2)
        text, language, latency = got[0]
        self.assertEqual((text, language), ("hello there.", "en"))
        self.assertGreater(latency, 0)

    async def test_long_audio_is_heard_in_pieces_of_at_most_30_seconds(self):
        audio = sine(70)
        for quiet in (28, 55):
            audio[quiet * RATE: quiet * RATE + 3200] = 0
        self.engine.replies = [("one", "en"), ("two", "en"), ("three", "en")]
        got = await self.ok(form(wav(audio)))
        self.assertEqual((got["text"], got["language"]), ("one two three", "en"))
        lengths = [len(p) / RATE for p, *_ in self.engine.heard]
        self.assertEqual(len(lengths), 3)
        self.assertLessEqual(max(lengths), 30)
        self.assertEqual(sum(len(p) for p, *_ in self.engine.heard), len(audio))
        self.assertAlmostEqual(lengths[0], 28.1, delta=0.15)

    async def test_long_chinese_audio_joins_without_blanks_and_skips_silence(self):
        audio = np.concatenate([sine(29), np.zeros(35 * RATE, np.float32), sine(5)])
        self.engine.replies = [("这是", "zh"), ("中文。", "zh")]
        got = await self.ok(form(wav(audio)))
        self.assertEqual((got["text"], got["language"]), ("這是中文。", "zh"))
        self.assertEqual(len(self.engine.heard), 2)

    async def test_thirty_seconds_are_heard_at_once(self):
        await self.ok(form(wav(sine(30))))
        self.assertEqual(len(self.engine.heard), 1)

    async def test_live_captions_go_in_between_the_pieces(self):
        c = Client(self.b, 1)
        self.engine.script[0.5] = ["live words."]
        await self.b.ready(c)
        self.engine.delay = 0.15
        long = asyncio.create_task(self.ok(form(wav(sine(150, level=0.3)))))
        await self.b.until(lambda: self.engine.heard)
        c.feed(np.concatenate([tone(2), tone(0.8, 0)]))
        await self.b.until(lambda: c.of("caption.final"))
        self.assertFalse(long.done())
        await long
        self.assertEqual(c.of("caption.final")[0]["text"], "譯：hello there.")
        self.assertEqual(self.engine.most, 1)


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class CompressedTests(AsrCase):
    def encode(self, suffix, *codec):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / f"a.{suffix}"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", *codec, str(out)],
                           input=wav(sine(1, 44100), 44100), check=True)
            return out.read_bytes()

    async def test_other_containers_go_through_ffmpeg(self):
        for suffix, codec in (("ogg", ("-c:a", "libopus")), ("webm", ("-c:a", "libopus")), ("m4a", ("-c:a", "aac")),
                              ("mp3", ()), ("flac", ()), ("aac", ())):
            with self.subTest(suffix):
                try:
                    data = self.encode(suffix, *codec)
                except subprocess.CalledProcessError:
                    self.skipTest("this ffmpeg cannot encode " + suffix)
                await self.ok(form(data, "a." + suffix))
                pcm = self.engine.heard[-1][0]
                self.assertEqual(pcm.dtype, np.float32)
                self.assertAlmostEqual(len(pcm) / RATE, 1, delta=0.15)
                self.assertAlmostEqual(float(np.abs(pcm[4000:12000]).max()), 0.5, delta=0.1)

    async def test_broken_container(self):
        await self.refused(400, "bad_audio", form(b"OggS" + b"\0" * 100, "a.ogg"))

    async def test_too_long_after_decoding(self):
        with mock.patch("server.asr_audio.MAX_SECONDS", 0.5):
            await self.refused(400, "audio_too_long", form(self.encode("flac"), "a.flac"))

    async def test_without_ffmpeg(self):
        data = self.encode("flac")
        with mock.patch("server.asr_audio.find_tool", return_value=None):
            await self.refused(400, "unsupported_audio", form(data, "a.flac"))


if __name__ == "__main__":
    unittest.main()
