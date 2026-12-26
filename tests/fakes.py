import asyncio
import json
import threading
import time

import numpy as np

from server import wire
from server.phrases import Phraser
from server.vad import WINDOW
from server.worker import Worker


class LevelVad:
    """Speech probability = loudness. Lets tests write audio as numbers."""
    class S:
        def reset(self): pass
        def __call__(self, w): return 1.0 if np.abs(w).mean() > 0.05 else 0.0

    def stream(self): return self.S()


def tone(seconds, level=0.5):
    return np.full(int(seconds * 16000), level, np.float32)


class FakeEngine:
    """recognise() pops scripted texts per loudness 'speaker' so sessions stay distinguishable."""

    def __init__(self, delay=0.0, chunks=3, chunk_s=0.32):
        self.script, self.calls, self.delay = {}, [], delay
        self.voice, self.chunks, self.chunk_s = None, chunks, chunk_s
        self.lang = "en"
        self.written, self.contexts = {}, []     # source text -> what the translator writes, piece by piece
        self.thread = None

    def adopt_thread(self): self.thread = threading.get_ident()
    def _on_thread(self): assert threading.get_ident() == self.thread, "MLX call off its thread"
    def load(self): self._on_thread()
    def unload(self): self.voice = None
    def load_voice(self, v): self._on_thread(); self.voice = v; self.calls.append(("load_voice", v))
    def unload_voice(self): self.voice = None; self.calls.append(("unload_voice",))
    def trim(self): self._on_thread(); self.calls.append(("trim",))
    def names(self): return {"asr": "fake"}
    def memory(self): return {"active": 0, "cache": 0, "peak": 0}

    def recognize(self, pcm, source):
        self._on_thread(); time.sleep(self.delay)
        level = round(float(np.abs(pcm).max()), 1)
        texts = self.script.get(level) or ["hello there."]
        t = texts.pop(0) if len(texts) > 1 else texts[0]
        self.calls.append(("asr", level, t))
        return t, (self.lang if source == "auto" else source)

    def prepare(self, source, context=(), who=None):
        self._on_thread(); self.calls.append(("prepare", source, context)); yield

    def translating(self, text, source, context=(), who=None, hint=""):
        self._on_thread()
        self.calls.append(("mt", text, source)); self.contexts.append(context)
        out = self.written.get(text) or [f"譯：{text}"]
        for new in out:
            time.sleep(self.delay)
            if isinstance(new, Exception): raise new
            yield new

    def finish(self, raw, text): return raw
    def translate(self, *a, **kw): return "".join(self.translating(*a, **kw))
    def phraser(self): return Phraser()

    def speak(self, text):
        self._on_thread()
        self.calls.append(("speak", ""))
        at = len(self.calls) - 1
        for phrase in [text] if isinstance(text, str) else text:
            if phrase is None:
                yield b""
                continue
            self.calls[at] = ("speak", self.calls[at][1] + phrase)
            yield from self._sound()

    def _sound(self):
        for _ in range(self.chunks):
            time.sleep(self.delay)
            yield b"\1\0" * int(24000 * self.chunk_s)


class Client:
    """Drives a Worker as the relay would."""

    def __init__(self, bench, conn):
        self.b, self.conn, self.seq, self.epoch, self.sid = bench, conn, 0, 1, None
        self.closed = False
        self.events, self.audio, self.order = [], [], []     # order: everything as it arrived
        bench.clients[conn] = self
        bench.worker.receive(conn, wire.OPEN, b'{"route":"loopback"}')

    def send(self, **m): self.b.worker.receive(self.conn, wire.JSON, json.dumps(m).encode())

    def start(self, source="en", mode="captions", voice="off"):
        self.send(type="session.start", v=1, epoch=1, source=source, target="zh-TW", mode=mode, voice=voice)

    def feed(self, pcm):
        pcm = np.asarray(pcm, np.float32)
        for i in range(0, len(pcm) - 319, 320):
            body = (pcm[i:i + 320] * 32767).astype("<i2").tobytes()
            self.b.worker.receive(self.conn, wire.BINARY, wire.encode(
                wire.Frame(wire.UP, self.epoch, 0, self.seq, self.seq * 20000, body)))
            self.seq += 1

    def of(self, *kinds): return [e for e in self.events if e["type"] in kinds]


class Bench:
    def __init__(self, engine=None, **kw):
        self.clients = {}
        self.engine = engine or FakeEngine()
        self.worker = Worker(self.engine, LevelVad(), self._out, **kw)
        self.worker.loop = asyncio.get_running_loop()
        self.worker.thread.start()

    def _out(self, conn, kind, body):
        c = self.clients.get(conn)
        if not c: return
        if kind == wire.JSON:
            e = json.loads(body); c.events.append(e); c.order.append(e); c.sid = e.get("sid", c.sid)
        elif kind == wire.BINARY: c.audio.append(wire.decode(body, wire.DOWN)); c.order.append(c.audio[-1])
        else: c.closed = True

    async def until(self, cond, timeout=3.0):
        end = time.monotonic() + timeout
        while not cond():
            self.worker.tick()
            assert time.monotonic() < end, f"timed out; events={[c.events[-6:] for c in self.clients.values()]}"
            await asyncio.sleep(0.005)

    async def ready(self, c, **kw):
        c.start(**kw)
        await self.until(lambda: c.of("session.ready"))
