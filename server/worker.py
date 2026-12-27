"""Inference worker. Started by the Relay inside YTTranslateServer.app; speaks
length-prefixed messages on stdin/stdout. Diagnostics go to stderr and contain
event codes only, never audio, transcripts or translations."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import secrets
import signal
import sys
import threading
import time
from collections import Counter, deque
from pathlib import Path

import numpy as np

from . import numcheck, wire
from .asr_audio import MAX_ASR_GUEST_REQUESTS, MAX_ASR_REQUESTS, AsrRefused, audible, language_of, split
from .captions import Piece
from .engine import Engine, looks_hallucinated
from .guard import Guard, Reading
from .memory import GIB, STEP, Budget, OutOfBudget, Watch
from .scheduler import (DROP_AFTER, MAX_LOAD, MAX_SESSIONS, MAX_WAITING_CAPTIONS, OVERLOAD, PARTIAL_LOAD,
                        Scheduler)
from .session import CaptionJob, EarlyJob, PartialJob, ProtocolError, Session, SpeechJob
from .taiwan import RejectedText, is_han
from .theater import kill_children
from .vad import RATE, Silero, Tuning

HEAVY = ("taiwan_f", "taiwan_m", "qwen")         # 3 GiB on the GPU; suspended earlier and longer than the light ones
LIGHT = ("meijia", "kokoro")
SHOW_EVERY = 4               # characters between two updates of a caption that is being translated
UNLOAD_VOICE_AFTER, UNLOAD_ALL_AFTER = 300.0, 900.0
STOP_WITHIN = 3.0
MAX_GUEST_CONCURRENT_STREAMS = 1                 # service.json: max_guest_streams


def log(code: str, **fields) -> None:
    print(json.dumps({"t": round(time.time(), 3), "event": code, **fields}, separators=(",", ":")), file=sys.stderr, flush=True)


def die(code: int, worker: Worker | None) -> None:
    """At once; the relay starts a new worker."""
    try:
        if worker is not None:
            worker.log_stats()
    finally:
        try:
            kill_children()
        finally:
            os._exit(code)


def wide(c: str) -> bool:
    """Written without blanks between: Han, kana, their punctuation and full-width forms."""
    return is_han(c) or "\u3000" <= c <= "\u30ff" or "\uff00" <= c <= "\uffef"


def common_prefix(a: str, b: str, spaced: bool) -> str:
    """Longest agreed prefix of two recognitions, cut at a word boundary."""
    if spaced:
        x, y = a.split(), b.split()
        n = 0
        while n < min(len(x), len(y)) and x[n].strip(".,!?").lower() == y[n].strip(".,!?").lower():
            n += 1
        return " ".join(y[:n]) if n >= 3 else ""
    n = 0
    while n < min(len(a), len(b)) and a[n] == b[n]:
        n += 1
    return b[:n].rstrip("。、！？") if n >= 5 else ""


class Background:
    """Work for the theater. `steps` is a generator that runs on the MLX thread; live work goes in between
    its steps. The awaited result is what it returns, or None if it was called off."""

    def __init__(self, steps, priority: int, voice: str | None, done, urgent: int = 0, queued: float = 0.0,
                 due: float = float("inf"), step: str = "caption"):
        self.steps, self.priority, self.voice, self.done, self.urgent = steps, priority, voice, done, int(urgent)
        self.queued, self.due = queued, due      # when it was asked for, and when the voice should begin
        self.step = step                         # its kind of memory need without a voice, as in STEP


class Worker:
    def __init__(self, engine, vad, send, guard=None, tuning: Tuning = Tuning(), clock=time.monotonic,
                 budget: Budget | None = None):
        self.engine, self.vad, self.tuning, self.clock = engine, vad, tuning, clock
        self._send = send                        # (conn, kind, bytes) -> None
        self.guard = guard
        self.budget = budget or Budget()
        self.captions_model = getattr(engine, "mt_dir", "mt")
        self._drop_voice = False                 # unload it as soon as nobody is speaking
        self.scheduler = Scheduler(clock)
        self.sessions: dict[int, Session] = {}
        self.active: set[Session] = set()
        self.counters: Counter = Counter()
        self.lat = {k: deque(maxlen=500) for k in ("asr", "mt", "first_phrase", "caption_total", "tts_first", "queue",
                                                   "asr_api")}
        self.asr_requests = 0                    # transcriptions asked for from outside and not answered yet
        self.suspended: dict[str, str | None] = dict.fromkeys(HEAVY + LIGHT)
        self.reading: Reading | None = None
        self.loaded = False
        self.fatal: str | None = None
        self.used = self.voice_used = clock()
        self._next_log = self.used + 60
        self._logged_counters = {}
        self._was_active = False
        self._shed_at = -1e9
        self._spoke = 0.0                        # time the caption in progress has given to voices
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread = threading.Thread(target=self._mlx_main, name="mlx", daemon=True)
        self.heartbeat = clock()
        self.max_guests = MAX_GUEST_CONCURRENT_STREAMS
        self.gateway = None                      # server.gateway, if this server has one
        self._aloud: Background | None = None    # the theater sentence the voice model is in the middle of

    # -- host interface used by Session ------------------------------------
    @staticmethod
    def new_sid() -> str:
        return secrets.token_hex(8)

    def count(self, name: str, n: int = 1) -> None:
        self.counters[name] += n

    def report(self, name: str, **fields) -> None:
        """For what must not happen unnoticed: counted, and in the log. Never what is being watched."""
        self.count(name)
        log(name, **fields)

    def send_json(self, conn: int, message: dict) -> None:
        self._send(conn, wire.JSON, json.dumps(message, ensure_ascii=False).encode())

    def charge(self, s: Session, seconds: float) -> bool:
        """False: this guest has used up today's minutes, and the session is over."""
        if not s.guest or self.gateway is None or self.gateway.charge(s.info.get("invite"), seconds):
            return True
        self.count("quota_exceeded")
        self.loop.call_soon(self.close, s, "quota")          # not while the caller is still working with it
        return False

    def owner_active(self) -> bool:
        return any(not s.guest for s in self.active) or bool(self.gateway and self.gateway.watching(guest=False))

    def guests(self, but: object = None) -> int:
        return (sum(s.guest and s is not but for s in self.active)
                + (self.gateway.watching(guest=True, but=but) if self.gateway else 0))

    def preempt_guests(self) -> None:
        """Priority 0: while the owner is watching, guests get captions only."""
        for s in list(self.active):
            if s.guest and s.voice != "off":
                self.count("guest_preempted")
                if s.state == "ready":
                    s.cut_voice("owner_active")
                else:
                    s.refused_voice, s.mode, s.voice, s.lane.voice = "owner_active", "captions", "off", None

    def _refuse_guest(self, s: Session) -> dict | None:
        busy = {"active": self.guests(s), "limit": self.max_guests}
        if self.gateway and self.gateway.exhausted(s.info.get("invite")):
            return {"reason": "quota", "retry_after_ms": 600000, **busy}
        if busy["active"] >= self.max_guests:
            return {"reason": "guest_capacity", "retry_after_ms": 15000, **busy}
        return None

    def acquire(self, s: Session) -> dict | None:
        """Reserves a slot (and a voice if asked for). Returns busy details when refused."""
        if s.guest:
            if busy := self._refuse_guest(s):
                self.count("busy_guest")
                return busy
        else:
            self.preempt_guests()
            if s not in self.active and len(self.active) >= MAX_SESSIONS:
                if guest := next((g for g in self.active if g.guest), None):
                    self.close(guest, "owner_active")
        if self.reading and self.reading.refuse:
            self.count("busy_memory")
            return {"reason": "memory", "active": len(self.active), "limit": MAX_SESSIONS, "retry_after_ms": 10000}
        if s not in self.active and len(self.active) >= MAX_SESSIONS:
            self.count("busy_capacity")
            return {"reason": "capacity", "active": len(self.active), "limit": MAX_SESSIONS, "retry_after_ms": 3000}
        if not self.loaded and not self.budget.reserve(self.captions_model):
            self.count("busy_memory")
            return {"reason": "memory", "active": len(self.active), "limit": MAX_SESSIONS, "retry_after_ms": 10000}
        self.active.add(s)
        s.lane.voice, s.lane.draining, s.ending = None, False, None
        s.lane.cost.clear()
        s.lane.length.clear()
        self.scheduler.add(s.lane)
        s.refused_voice = None
        if s.voice != "off" and s.guest and self.owner_active():
            s.refused_voice, s.mode, s.voice = "owner_active", "captions", "off"
        if s.voice != "off":
            s.refused_voice = self.scheduler.admit_voice(s.voice, s.lane) or self._book_voice(s.voice)
            if s.refused_voice:
                s.mode, s.voice = "captions", "off"
            else:
                s.lane.voice = s.voice
        self._make_room()
        return None

    def _book_voice(self, voice: str) -> str | None:
        loaded = getattr(self.engine, "voice", None)
        if loaded == voice or self.suspended[voice]:     # already there, or not going to be loaded now
            return None
        return None if self.budget.reserve(voice, replaces=loaded) else "memory"

    def _make_room(self) -> None:
        """The limit counts every session, in whatever order they came (B2). Captions go first, so
        when a newcomer brings the total above it, the newest voice ends after its sentence."""
        while len(self.active) > 1 and self.scheduler.load(draining=False) > MAX_LOAD:
            speaking = [s for s in self.active if s.voice != "off" and not s.ending]
            if not speaking:
                return
            s = max(speaking, key=lambda x: x.created)
            self.count("voice_shared_load")
            if s.state == "ready":
                s.end_voice("shared_load")
            else:                                # nothing spoken yet: _warmed tells the client
                s.refused_voice, s.mode, s.voice, s.lane.voice = "shared_load", "captions", "off", None

    # -- loading: runs on the MLX thread, always through the budget ---------
    def load_captions(self) -> None:
        if self.loaded:
            return
        self.budget.begin(self.captions_model)
        try:
            self.engine.load()
            self.loaded = True
        finally:
            self.budget.done(self.captions_model)

    def _load_voice(self, voice: str) -> None:
        if getattr(self.engine, "voice", None) == voice:
            return self.budget.done(voice)
        self._hush()                             # its model is about to go
        if getattr(self.engine, "voice", None):
            self.engine.unload_voice()           # free the old one before measuring
        try:
            self.budget.begin(voice)
            self.engine.load_voice(voice)
        except OutOfBudget:
            self._post(self._no_room, voice)
            raise
        finally:
            self.budget.done(voice)

    def _no_room(self, voice: str) -> None:
        self.count("voice_no_room")
        if voice in HEAVY:
            if self.guard:
                self.guard.hold()
            self.suspend(voice, "memory")

    def _prepare(self, s: Session, epoch: int, done) -> None:
        def job():
            error = None
            try:
                self.load_captions()
                voice = s.lane.voice             # as it is now, not as it was when this was queued
                if voice and not self.suspended[voice]:
                    self._load_voice(voice)
            except Exception as exc:             # noqa: BLE001 - reported, captions keep working
                error = type(exc).__name__
                log("load_failed", error=error, detail=str(exc)[:200])
            for v in self.suspended:             # a booking not used here must not linger; loading checks again
                self.budget.done(v)
            self._post(done, s, epoch, error)

        self.used = self.voice_used = self.clock()
        self.scheduler.put_control(job)

    def warm(self, s: Session, epoch: int) -> None:
        self._prepare(s, epoch, self._warmed)

    def rewarm(self, s: Session, epoch: int) -> None:
        """Control work runs before captions, so speech queued from now on waits for the models."""
        self._prepare(s, epoch, self._rewarmed)

    def caption_limit(self) -> int:
        return MAX_WAITING_CAPTIONS if self.loaded else 8    # a load takes seconds; do not lose what was said

    def after_speech(self, s: Session, epoch: int) -> None:
        self.scheduler.put_control(lambda: self._post(s.voice_drained, epoch))

    def _warmed(self, s: Session, epoch: int, error: str | None) -> None:
        if s.epoch != epoch or s.state != "warming":
            return
        if self._captions_failed(s, error):
            return
        self._settle_voice(s, error)
        s.ready()
        self._tell_suspended(s)

    def _rewarmed(self, s: Session, epoch: int, error: str | None) -> None:
        if s.epoch != epoch or s.state != "ready" or self._captions_failed(s, error):
            return
        self._settle_voice(s, error)
        s.awake()
        self._tell_suspended(s)

    def _captions_failed(self, s: Session, error: str | None) -> bool:
        if not error or self.loaded:
            return False
        self.fatal = error
        self.close(s, "model_unavailable")
        return True

    def _settle_voice(self, s: Session, error: str | None) -> None:
        refused = s.refused_voice or (error if error and error != "OutOfBudget" else None)
        s.refused_voice = None
        if refused:
            s.voice_off("engine_failed" if refused == error else refused)

    def _tell_suspended(self, s: Session) -> None:
        if reason := self.suspended.get(s.voice):
            s.event("voice.suspended", reason=reason)

    def partials_allowed(self) -> bool:
        return self.suspended["kokoro"] is None and self.scheduler.utilisation(10) < PARTIAL_LOAD

    def close(self, s: Session, reason: str) -> None:
        if s.state != "closed":
            s.event("session.closed", reason=reason)
        self.drop(s, reason)

    def drop(self, s: Session, reason: str) -> None:
        self.forget(s.conn)
        self._send(s.conn, wire.CLOSE, b"")

    def forget(self, conn: int) -> None:
        if s := self.sessions.pop(conn, None):
            s.release("closed")
            self.active.discard(s)

    # -- messages from the relay -------------------------------------------
    def receive(self, conn: int, kind: int, body: bytes) -> None:
        if kind == wire.OPEN:
            self.sessions[conn] = Session(self, conn, json.loads(body or b"{}"), self.clock)
            return
        s = self.sessions.get(conn)
        if conn == 0 and kind == wire.JSON:      # from the relay itself
            m = json.loads(body)
            if self.gateway and m.get("type") == "devices":
                self.gateway.store.keep_parents(set(m["ids"]))
            return
        if s is None:
            return
        if kind == wire.CLOSE:
            self.forget(conn)
            return
        try:
            if kind == wire.JSON:
                if len(body) > wire.MAX_JSON:
                    raise ProtocolError("too_large")
                m = json.loads(body)
                if not isinstance(m, dict):
                    raise ProtocolError("not_an_object")
                if m.get("type") == "theater.link":  # works without a session
                    return self._theater_link(s, m)
                s.on_json(m)
            else:
                s.on_frame(wire.decode(body, wire.UP))
        except (ProtocolError, ValueError, KeyError, TypeError) as exc:
            code = str(exc) if isinstance(exc, ProtocolError) else "bad_message"
            self.count("protocol_errors")
            self.send_json(conn, {"type": "error", "code": code, "retryable": False})
            self.drop(s, code)
        if s.state in ("paused", "idle", "closed"):
            self.active.discard(s)

    def _theater_link(self, s: Session, m: dict) -> None:
        reply = self.gateway.link(s.info, str(m.get("url") or "")) if self.gateway else {"code": "theater_unavailable"}
        self.send_json(s.conn, {"type": "theater.link", **reply})

    # -- event loop side of results ----------------------------------------
    def _post(self, fn, *args) -> None:
        self.loop.call_soon_threadsafe(fn, *args)

    def _live(self, s: Session, epoch: int) -> bool:
        return s.epoch == epoch and s.state in ("ready", "idle") and self.sessions.get(s.conn) is s

    def _assemble(self, s: Session, job: CaptionJob, text: str, detected: str | None,
                  reply: "queue.SimpleQueue") -> None:
        """MLX thread asks: what should be translated? Session state lives on the loop."""
        if not self._live(s, job.epoch):
            reply.put(None)
            return
        source = s.smooth_language(detected, job.span.voiced)
        if source is None:
            reply.put("language_unknown")
            return
        quiet = float(np.sqrt(np.mean(job.span.pcm ** 2))) < 0.005
        if quiet and len(s.recent) == 2 and all(r == text for r in s.recent):
            reply.put("repeated")
            return
        s.recent.append(text)
        held = s.assembler.tail
        pieces, old = s.assembler.feed(text, source, job.span.start, job.span.forced)
        if held and old is None:
            s.speak_tail(held)                   # too far apart to be one sentence: its turn comes first
        first, s.next_segment = s.next_segment, s.next_segment + len(pieces)
        reply.put((source, list(enumerate(pieces, first)), old, s.context_for(source, job.span.start)))

    def _writing(self, s: Session, job: CaptionJob, segment: int, zh: str, replaces: list) -> None:
        """The caption so far. Never shorter than what is on screen already."""
        if self._live(s, job.epoch) and len(zh) > s.written:
            s.written = len(zh)
            s.rev += 1
            s.event("caption.partial", segment=segment, rev=s.rev, text=zh, replaces=replaces)

    def _final(self, s: Session, job: CaptionJob, source: str, segment: int, piece: Piece, zh: str | None,
               error: str | None, spoken: bool, replaces: list, last: bool, timing: dict) -> None:
        if not self._live(s, job.epoch):
            return
        s.in_flight -= last
        s.written = 0
        end_us = job.span.end * 1_000_000 // RATE
        self.lat["caption_total"].append(self.clock() - job.queued)
        if error:
            self.count("rejected_" + error)
            s.event("segment.rejected", segment=segment, code=error, replaces=replaces)
        else:
            self.count("captions")
            if not numcheck.check(piece.text, zh):
                self.count("num_mismatch")
            s.event("caption.final", segment=segment, replaces=replaces, source=source, target="zh-TW",
                    text=zh, incomplete=piece.incomplete, forced=job.span.forced,
                    start_us=job.span.start * 1_000_000 // RATE, end_us=end_us,
                    **{k: round(v * 1000) for k, v in timing.items()})
            if piece.incomplete:
                s.note_tail(segment, piece, job.span, zh)
            else:
                s.remember(piece.text, zh, job.span.end)
                if not spoken:                   # says why there is no voice
                    s.speak(segment, zh, end_us)
        if last:
            s.look_ahead(source)

    def _nothing(self, s: Session, job: CaptionJob, code: str) -> None:
        if self._live(s, job.epoch):
            s.in_flight -= 1
            s.written = 0
            self.count("rejected_" + code)
            s.event("segment.rejected", segment=s.next_segment, code=code)

    def _partial_done(self, s: Session, job: PartialJob, hyp: str, stable: str, zh: str | None) -> None:
        if not self._live(s, job.epoch) or s.in_flight or not s.segmenter.open or job.segment != s.next_segment:
            return
        s.hyp = hyp
        if zh:
            s.shown, s.shown_at, s.written = stable, self.clock(), len(zh)
            s.rev += 1
            self.count("partials")
            s.event("caption.partial", segment=job.segment, rev=s.rev, text=zh)

    def _speech(self, s: Session, job: SpeechJob, pcm: bytes, done: bool, failed: bool) -> None:
        if not self._live(s, job.epoch):
            return
        if job.seq == 0 and pcm:
            first = round((self.clock() - job.began) * 1000)
            self.lat["tts_first"].append(first / 1000)
            s.event("tts.begin", segment=job.segment, format="pcm16le/24000/1", end_us=job.end_us,
                    first_chunk_ms=first)
        for i in range(0, len(pcm), wire.DOWN_BYTES):
            part = pcm[i:i + wire.DOWN_BYTES]
            self._send(s.conn, wire.BINARY, wire.encode(wire.Frame(
                wire.DOWN, job.epoch, job.segment, job.seq, job.samples * 1_000_000 // 24000, part)))
            job.seq += 1
            job.samples += len(part) // 2
        if pcm:
            s.sent_voice(job.segment, len(pcm) // 2)
        if done:
            if job.samples:
                self.count("spoken")
                s.event("tts.end", segment=job.segment, samples=job.samples,
                        total_ms=round((self.clock() - job.began) * 1000))
            else:
                s.event("tts.cancel", segment=job.segment, code="failed" if failed else "empty")
            s.voice_drained(job.epoch)

    # -- MLX thread ---------------------------------------------------------
    def _mlx_main(self) -> None:
        try:
            self.engine.adopt_thread()
            while not self.scheduler.stopped:
                self.heartbeat = self.clock()
                self._tidy()
                work = self.scheduler.next()
                if work is None:
                    continue
                kind, lane, job = work
                t = self.clock()
                if kind == "control":
                    job()
                    work = job = None
                    continue
                self._work(kind, lane, job)
                if kind not in ("partial", "ahead", "background"):
                    self.scheduler.note_busy(self.clock() - t)
        except BaseException as exc:             # noqa: BLE001
            self.fatal = type(exc).__name__
            log("mlx_thread_died", error=self.fatal, detail=str(exc)[:200])

    def _work(self, kind: str, lane, job) -> None:
        if kind == "background":
            return self._do_background(lane, job)
        try:
            if self._fits(kind, job):
                getattr(self, "_do_" + kind)(lane, job)
            elif kind == "caption":
                self._post(self._nothing, lane.key, job, "memory")
            elif kind == "speech":
                self._skip_speech(lane, job, "memory")
        except Exception as exc:                 # noqa: BLE001 - one bad clip must not end the service
            self.count("inference_errors")
            log("inference_error", kind=kind, error=type(exc).__name__)
            if kind == "caption":
                self._post(self._nothing, lane.key, job, "inference_error")
            elif kind == "speech":
                self._finish_speech(lane, job, failed=True)

    def _keep_speaking(self, before: str) -> None:
        """Between two steps of other work: enough sound for every voice to last through the next step."""
        t = self.clock()
        while work := self.scheduler.urgent_speech(before):
            self._work("speech", *work)
        self._spoke += self.clock() - t

    def _speaking(self) -> bool:
        with self.scheduler.cond:
            return any(l.active is not None and l.active.chunks is not None for l in self.scheduler.lanes)

    def _tidy(self) -> None:
        if self._drop_voice and not self._speaking() and not self._aloud:
            self._drop_voice = False
            if getattr(self.engine, "voice", None):
                self.engine.unload_voice()

    # -- theater ------------------------------------------------------------
    async def background(self, steps, guest: bool, voice: str | None = None, urgent: int = 0,
                         within: float = float("inf"), step: str = "caption"):
        """Runs `steps` on the MLX thread when nothing live needs it. `voice`: they need that voice loaded.
        `urgent`: goes in between the steps of a sentence that is being spoken; 2 is more than 1.
        `within`: seconds until a voice is needed. `step`: "early" never takes a viewer's voice to make room."""
        future = self.loop.create_future()

        def done(result, error=None):
            if not future.done():
                future.set_exception(error) if error else future.set_result(result)
        now = self.scheduler.clock()
        job = Background(steps, int(guest), voice, done, urgent, now, now + within, step)
        self.scheduler.put_background(job)
        try:
            return await future
        except asyncio.CancelledError:           # its models may be at work right now, so their thread clears up
            self.scheduler.put_control(lambda: self._call_off(job))
            raise

    # -- speech to text for others, with the recogniser that is loaded ------
    async def transcribe_audio(self, pcm: np.ndarray, language: str | None = None,
                               guest: bool = False) -> tuple[str, str | None, float]:
        """`pcm`: float32 mono 16 kHz. Returns (text, language code or None, milliseconds taken).
        Live captions and voices go first, also between the pieces of a long recording."""
        source, traditional = language_of(language)
        if self.asr_requests >= (MAX_ASR_GUEST_REQUESTS if guest else MAX_ASR_REQUESTS):
            self.count("asr_api_busy")
            raise AsrRefused("asr_busy", 429)
        began = self.used = self.clock()
        self.asr_requests += 1
        try:
            pieces = split(pcm)
            # Something short is being waited for: it goes in between the steps of a theater sentence.
            result = await self.background(self._transcribing(pieces, source, traditional), guest,
                                           urgent=int(len(pieces) == 1), step="early")
        except OutOfBudget:
            raise AsrRefused("server_busy", 503) from None
        finally:
            self.asr_requests -= 1
            self.used = self.clock()
        if result is None:                       # no memory for it right now
            raise AsrRefused("server_busy", 503)
        took = self.clock() - began
        self.lat["asr_api"].append(took)
        self.count("asr_api")
        return (*result, took * 1000)

    def _transcribing(self, pieces: list[np.ndarray], source: str, traditional: bool):
        """MLX thread. One piece a step."""
        text, spoken = "", Counter()
        for n, pcm in enumerate(pieces):
            if n:
                yield
            if not audible(pcm):
                continue
            if len(pcm) < RATE // 2:
                pcm = np.pad(pcm, (0, RATE // 2 - len(pcm)))
            part, detected = self.engine.recognize(pcm, source)
            if detected == "zh" and traditional:
                part = self.engine.taiwan.transcript(part)
            if part:
                if text:
                    text += "" if wide(text[-1]) and wide(part[0]) else " "
                text += part
                if detected:
                    spoken[detected] += len(part)
        heard = spoken.most_common(1)[0][0] if spoken else None
        return text, heard or (None if source == "auto" else source)

    def _call_off(self, job: Background) -> None:
        if self._aloud is job:
            self._aloud = None
        with self.scheduler.cond:
            if job in self.scheduler.background:
                self.scheduler.background.remove(job)
        job.steps.close()

    def _do_background(self, _lane, job: Background) -> None:
        self.used = self.clock()
        try:
            if not self._ready_for(job):
                job.steps.close()
                return self._post(job.done, None)
            next(job.steps)
        except StopIteration as end:
            if self._aloud is job:
                self._aloud = None
            return self._post(job.done, end.value)
        except Exception as exc:                 # noqa: BLE001 - reported to whoever is waiting
            if self._aloud is job:
                self._aloud = None
            return self._post(job.done, None, exc)
        self.scheduler.put_background(job, again=True)

    def _ready_for(self, job: Background) -> bool:
        self.load_captions()
        if self._aloud is job:
            self.voice_used = self.used
            return True
        if not self._fits("speech" if job.voice else job.step, job):
            return False
        if job.voice:
            # The voice model does one sentence at a time, and a live session decides which model it is.
            if self._speaking() or self.suspended[job.voice] or self.scheduler.live_voice() not in (None, job.voice):
                return False
            if self._aloud and job.priority < self._aloud.priority:
                self._hush()                     # the owner does not wait for a guest's sentence
            if self._aloud:
                return False
            try:
                self._load_voice(job.voice)
            except OutOfBudget:
                return False
            self.voice_used, self._aloud = self.used, job
        return True

    def _hush(self) -> None:
        """A live voice comes first. The theater asks for its sentence again later."""
        if job := self._aloud:
            self._call_off(job)
            self._post(job.done, None)

    def _fits(self, kind: str, job) -> bool:
        """Room for this piece of work, after freeing what can be freed. A sentence already being
        spoken goes on; the voice model is given up as soon as it ends."""
        if self.budget.fits(STEP[kind]) or (kind == "speech" and getattr(job, "chunks", None) is not None):
            return True
        self.engine.trim()
        if self.budget.fits(STEP[kind]):
            return True
        if kind in ("early", "ahead"):            # the caption itself will make room
            return False
        self.count("over_budget_" + kind)
        self._drop_voice = True
        self._tidy()
        return self.budget.fits(STEP[kind])

    def _do_early(self, lane, job: EarlyJob) -> None:
        if self.loaded:
            self._keep_speaking("recognition")
            t = self.clock()
            lane.recognized = (job.key, *self.engine.recognize(job.pcm, job.source), self.clock() - t)

    def _do_caption(self, lane, job: CaptionJob) -> None:
        s, t0 = lane.key, self.clock()
        early, lane.recognized = lane.recognized, None
        self.used = t0
        self.load_captions()                     # normally done long ago; never infer without the models
        self._spoke = 0.0
        self._keep_speaking("recognition")
        spent = 0.0
        if early and early[0] == (job.epoch, job.span.start, job.span.end):
            _, text, detected, spent = early
            self.count("recognized_early")
        else:
            text, detected = self.engine.recognize(job.span.pcm, job.source)
        t1 = self.clock()
        if not text or not any(c.isalnum() for c in text):
            return self._post(self._nothing, s, job, "no_speech")
        if looks_hallucinated(text, len(job.span.pcm) / RATE):
            return self._post(self._nothing, s, job, "hallucination")
        reply: queue.SimpleQueue = queue.SimpleQueue()
        self._post(self._assemble, s, job, text, detected, reply)
        plan = reply.get(timeout=5)
        if plan is None:
            return None
        if isinstance(plan, str):
            return self._post(self._nothing, s, job, plan)
        source, pieces, old, context = plan
        replaces = [old.segment] if old else []
        for segment, p in pieces:
            result = zh, *_ = self._translate(lane, job, segment, p, source, context, replaces)
            t2 = self.clock()
            self._post(self._final, s, job, source, segment, p, *result, replaces, segment == pieces[-1][0],
                       {"queue_ms": t0 - job.queued, "asr_ms": t1 - t0, "mt_ms": t2 - t1})
            self._keep_speaking("recognition")       # before the next piece is read
            replaces = []
            if zh and not p.incomplete:
                context = (*context, (p.text, zh))
        lane.cost.append(t2 - t0 + spent - self._spoke)
        lane.length.append(len(job.span.pcm) / RATE)
        self.lat["asr"].append(t1 - t0 + spent)
        self.lat["mt"].append(t2 - t1)
        self.lat["queue"].append(t0 - job.queued)

    def _translate(self, lane, job: CaptionJob, segment: int, p: Piece, source: str, context: tuple,
                   replaces: list) -> tuple[str | None, str | None, bool]:
        """(caption, error, spoken): shows and speaks a sentence while the rest of it is being translated."""
        s, raw, shown, speech = lane.key, "", 0, None
        phraser = None if p.incomplete else self.engine.phraser()
        tokens = self.engine.translating(p.text, source, context, lane)
        zh = error = None
        try:
            for new in tokens:
                if s.epoch != job.epoch or s.state not in ("ready", "idle"):
                    return None, "cancelled", True           # nobody is waiting for it any more
                raw += new
                if len(raw) - shown >= SHOW_EVERY and (text := self._readable(raw, p.text)):
                    shown = len(raw)
                    self._post(self._writing, s, job, segment, text, replaces)
                for phrase in phraser.feed(new) if phraser else ():
                    speech = self._say(lane, job, segment, speech, phrase)
                self._keep_speaking("token")
            zh = self.engine.finish(raw, p.text)
            if phraser and (rest := phraser.rest()):
                speech = self._say(lane, job, segment, speech, rest)
        except RejectedText as exc:
            error = str(exc)
        finally:
            tokens.close()
            if speech:
                speech.complete = True
        return zh, error, speech is not None

    def _readable(self, raw: str, text: str) -> str:
        try:
            return self.engine.finish(raw, text).rstrip("，、：；。…⋯「『（( ")
        except RejectedText:                     # not yet
            return ""

    def _say(self, lane, job: CaptionJob, segment: int, speech: SpeechJob | None, phrase: str) -> SpeechJob | None:
        """Hands a phrase to the voice. None: no voice now; the finished caption then says why."""
        text = self._readable_aloud(phrase)
        if speech:
            return speech.add(text)
        with self.scheduler.cond:
            if not lane.voice or lane.draining or self.suspended[lane.voice]:
                return None
            speech = SpeechJob(job.epoch, segment, job.span.end * 1_000_000 // RATE, complete=False).add(text)
            lane.speech.append(speech)
        self.lat["first_phrase"].append(self.clock() - job.queued)
        return speech

    def _readable_aloud(self, phrase: str) -> str:
        """The same wording as in the caption, but a phrase alone need not be a valid one."""
        try:
            return self.engine.finish(phrase, "")
        except RejectedText:
            return ""

    def _do_ahead(self, lane, job: tuple) -> None:
        self._keep_speaking("preparation")
        for _ in self.engine.prepare(*job, lane):
            self._keep_speaking("preparation")
            if self.scheduler.waiting():
                return self.scheduler.put_ahead(lane, job, again=True)       # it goes on from there

    def _do_partial(self, lane, job: PartialJob) -> None:
        hyp, _ = self.engine.recognize(job.pcm, job.source)
        if looks_hallucinated(hyp, len(job.pcm) / RATE):
            hyp = ""
        stable = common_prefix(job.previous, hyp, job.source not in ("ja", "zh"))
        zh = None
        if stable and stable != job.shown and job.may_show and not lane.captions:
            try:
                zh = self.engine.translate(stable, job.source, job.context, lane).rstrip("，、：；。…⋯")
            except RejectedText:
                zh = None
        self._post(self._partial_done, lane.key, job, hyp, stable, zh)

    def _do_speech(self, lane, job: SpeechJob) -> None:
        """One chunk per call so captions of any session can go in between."""
        t = self.clock()
        self.voice_used = self.used = t
        if job.chunks is None:
            if lane.voice is None:
                return self._finish_speech(lane, job, failed=False)
            # Measured lag only. How long the client still needs for the sentence it is speaking is
            # not part of it (B4); if this one turns out too late there, the client says so.
            if lane.key.lag(job.end_us) > DROP_AFTER:
                return self._skip_speech(lane, job, "stale")
            self._hush()
            try:
                self._load_voice(lane.voice)
            except OutOfBudget:
                return self._skip_speech(lane, job, "suspended")
            job.began = t
            job.chunks = self.engine.speak(job.text())
        if job.unwanted:
            job.close()
            return self._finish_speech(lane, job, failed=False)
        pcm = next(job.chunks, None)
        job.spent += self.clock() - t
        if not self.scheduler.add_generated(lane, job, len(pcm or b"") / 48000):
            job.close()                          # paused or stopped meanwhile
            return None
        if pcm is None:
            return self._finish_speech(lane, job, failed=False)
        job.starved = not pcm
        job.made += len(pcm) / 48000
        if pcm:
            self._post(self._speech, lane.key, job, pcm, False, False)

    def _skip_speech(self, lane, job: SpeechJob, code: str) -> None:
        with self.scheduler.cond:
            if lane.active is job:
                lane.active = None
        self.count("speech_skipped")
        self._post(self._skipped, lane.key, job, code)

    def _skipped(self, s: Session, job: SpeechJob, code: str) -> None:
        if self._live(s, job.epoch):
            s.event("tts.cancel", segment=job.segment, code=code)
            s.voice_drained(job.epoch)

    def _finish_speech(self, lane, job: SpeechJob, failed: bool) -> None:
        with self.scheduler.cond:
            if lane.active is job:
                lane.active = None
        if lane.voice and job.samples > 12000 and not failed:
            self.scheduler.record_rtf(lane.voice, job.spent / (job.samples / 24000))
        self._post(self._speech, lane.key, job, b"", True, failed)

    # -- housekeeping, every 100 ms / 1 s ----------------------------------
    def tick(self) -> None:
        for s in list(self.sessions.values()):
            s.tick()
            if s.state in ("idle", "paused"):
                self.active.discard(s)

    def suspend(self, voice: str, reason: str | None) -> None:
        before = self.suspended[voice]
        if reason == before:
            return
        self.suspended[voice] = reason
        log("voice_guard", voice=voice, reason=reason)
        for s in self.sessions.values():
            if s.voice != voice or s.state != "ready":
                continue
            if reason and not before:
                self.count("voice_suspensions")
                with self.scheduler.cond:        # whatever is being spoken now is finished
                    waiting = list(s.lane.speech)
                    s.lane.speech.clear()
                for job in waiting:
                    s.event("tts.cancel", segment=job.segment, code="suspended")
            s.event("voice.suspended", reason=reason) if reason else s.event("voice.resumed")

    def apply(self, r: Reading) -> None:
        self.reading = r
        for voice in LIGHT:
            self.suspend(voice, r.reason)
        for voice in HEAVY:
            self.suspend(voice, r.reason or r.heavy)
        self._drop_voice = r.unload              # done by the MLX thread between sentences
        if r.fatal:
            self.fatal = "over_memory_cap"

    def _watch_load(self) -> None:
        """Busy for 10 s: no new voice. Busy for 30 s: the newest voice ends after its sentence (B2)."""
        sched, now = self.scheduler, self.clock()
        recent = sched.utilisation(10)
        sched.frozen = recent > OVERLOAD or (sched.frozen and recent > MAX_LOAD)
        if sched.utilisation(30) <= OVERLOAD or now - self._shed_at < 30:
            return
        speaking = [s for s in self.active if s.voice != "off" and not s.ending and s.state == "ready"]
        if speaking:
            self._shed_at = now
            self.count("voice_overload")
            max(speaking, key=lambda x: x.created).end_voice("overload")

    def slow_tick(self) -> None:
        self._watch_load()
        now = self.clock()
        if self.active:
            self.used = max(self.used, now - 1)
            if any(s.voice != "off" for s in self.active):
                self.voice_used = max(self.voice_used, now - 1)
        if not self.loaded:
            return
        if now - self.used > UNLOAD_ALL_AFTER:
            self.scheduler.put_control(self._unload_all)
        elif self.engine.voice and not self._aloud and not self._speaking() and now - self.voice_used > UNLOAD_VOICE_AFTER:
            self.voice_used = now
            self.scheduler.put_control(self._unload_voice)

    def _unload_voice(self) -> None:
        if self._aloud is None and not self._speaking():     # someone may have begun since this was queued
            self.engine.unload_voice()

    def _unload_all(self) -> None:
        # someone may have started speaking since
        if not self.active and self._aloud is None and self.clock() - self.used > UNLOAD_ALL_AFTER:
            self.loaded = False
            self.engine.unload()

    def theater_rtf(self, voice: str, value: float) -> None:
        self.scheduler.record_rtf(voice, value)
        self.lat.setdefault("theater_rtf_" + voice, deque(maxlen=50)).append(value)

    def _metrics(self) -> dict:
        """Safe even when the gateway or the inference thread has failed."""
        def pct(v, p):
            v = sorted(v)
            return round(v[-(-len(v) * p // 100) - 1], 3) if v else None

        return {
            "latency": {k: {"p50": pct(v, 50), "p95": pct(v, 95), "n": len(v)} for k, v in self.lat.items()},
            "counters": dict(self.counters),
        }

    def log_stats(self, stats: dict | None = None) -> None:
        """The relay directs stderr to logs/worker.log. No argument forces a final snapshot."""
        if stats is None:
            log("stats", final=True, **self._metrics())
            return
        gateway = stats["gateway"]
        if stats["active"] or (isinstance(gateway, dict) and gateway["active"]):
            self._was_active = True
        now = self.clock()
        if now < self._next_log:
            return
        self._next_log = now + 60
        if self._was_active or stats["counters"] != self._logged_counters:
            log("stats", counters=stats["counters"], latency=stats["latency"])
            self._logged_counters = stats["counters"]
        self._was_active = False

    def stats(self) -> dict:
        r = self.reading
        return {
            "type": "stats", "models": self.engine.names(), "worker": self.fatal or "ok", "loaded": self.loaded,
            "voice_model": getattr(self.engine, "voice", None) or "cold", "voice_guard": self.suspended,
            "active": len(self.active), "limit": MAX_SESSIONS, "connections": len(self.sessions),
            "voices": sum(1 for s in self.active if s.voice != "off"),
            "load_estimate": round(self.scheduler.load(), 3), "utilisation_30s": round(self.scheduler.utilisation(), 3),
            "mlx": self.engine.memory() if self.loaded else {},
            "footprint": r.footprint if r else 0, "footprint_peak": r.peak if r else 0, "footprint_cap": self.budget.cap,
            "pageins_per_s": round(r.pageins_per_s, 1) if r else 0,
            "qwen_cpu": round(r.qwen_cpu, 3) if r else 0, "pressure": r.pressure if r else 1,
            **self._metrics(),
            "guests": self.guests(), "guest_limit": self.max_guests,
            "gateway": self.gateway.health() if self.gateway else "off",
            "stalled_s": round(self.clock() - self.heartbeat, 1),
        }


class Pipe:
    """stdout writer on its own thread so a slow relay cannot stall the loop."""
    LIMIT = 3 * 1024 * 1024

    def __init__(self, fd: int, worker: Worker | None = None):
        self.worker = worker
        self.fd = fd
        self.q: queue.SimpleQueue = queue.SimpleQueue()
        self.size = 0
        self.broken = False                      # the relay has gone; stdin ends as well, and that ends us
        threading.Thread(target=self._run, daemon=True).start()

    def send(self, conn: int, kind: int, body: bytes) -> None:
        if self.broken:
            return
        data = wire.pack_pipe(conn, kind, body)
        self.size += len(data)
        if self.size > self.LIMIT:
            log("relay_not_reading")
            die(3, self.worker)
        self.q.put(data)

    def _run(self) -> None:
        while True:
            data = view = memoryview(self.q.get())
            try:
                while view:
                    view = view[os.write(self.fd, view):]
            except OSError as exc:
                self.broken = True
                return log("relay_pipe_closed", error=type(exc).__name__)
            self.size -= len(data)


async def open_gateway(worker: Worker, root: Path) -> None:
    """A configured gateway is required. The relay backs off and retries on failure."""
    path = root / "run/service.json"
    try:
        config = json.loads(path.read_text()) if path.exists() else {}
        if not config.get("gateway_port"):
            return
        from .gateway import Gateway

        gateway = Gateway(worker, root, config)
        await gateway.start()
        log("gateway_listening", port=config["gateway_port"])
    except Exception as exc:                     # noqa: BLE001 - a missing package, a port in use
        worker.gateway = None
        log("gateway_unavailable", error=type(exc).__name__, errno=getattr(exc, "errno", None),
            name=getattr(exc, "name", None) if isinstance(exc, ImportError) else None)
        die(6, worker)


async def close_gateway(worker: Worker, timeout: float = STOP_WITHIN) -> None:
    """Leaves nothing behind that this process has started, however it goes."""
    try:
        if worker.gateway:
            await asyncio.wait_for(worker.gateway.stop(), timeout)
    except Exception as exc:                     # noqa: BLE001 - we are leaving in any case
        log("gateway_stop_failed", error=type(exc).__name__)
    finally:
        kill_children()


async def serve(a, out_fd: int) -> int:
    guard = Guard()
    budget = Budget(guard.footprint)

    def deliver(conn: int, kind: int, body: bytes) -> None:
        if worker.gateway and worker.gateway.owns(conn):
            worker.gateway.deliver(conn, kind, body)
        else:
            pipe.send(conn, kind, body)

    worker = Worker(Engine(a.models, mt=a.mt), Silero(a.models / "vad/onnx/model.onnx"), deliver, guard, budget=budget)
    pipe = Pipe(out_fd, worker)

    def over_cap(footprint: int) -> None:
        log("over_memory_cap", footprint=footprint)
        die(5, worker)

    Watch(budget, over_cap).start()
    worker.loop = loop = asyncio.get_running_loop()
    worker.thread.start()

    worker.apply(guard.poll())                   # before anyone connects: pressure, a second VM
    if reason := worker.suspended["kokoro"]:
        log("captions_only", reason=reason)

    def preload():
        try:
            worker.load_captions()
            log("ready")
        except Exception as exc:                 # noqa: BLE001
            worker.fatal = type(exc).__name__
            log("load_failed", error=worker.fatal, detail=str(exc)[:200])

    worker.scheduler.put_control(preload)
    # The relay ends us with SIGTERM, which by itself would skip every `finally` below.
    ending, me = [], asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, lambda: ending or (ending.append(True), me.cancel()))
    reader = asyncio.StreamReader(limit=1 << 20)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)

    async def ticks():
        n = 0
        while True:
            await asyncio.sleep(0.1)
            worker.tick()
            n += 1
            if n % 10 == 0:
                worker.apply(await loop.run_in_executor(None, worker.guard.poll))
                worker.slow_tick()
                if worker.gateway:
                    worker.gateway.tick()
                stats = worker.stats()
                worker.log_stats(stats)
                worker.send_json(0, stats)
                if worker.fatal or worker.clock() - worker.heartbeat > 120:
                    log("exiting", reason=worker.fatal or "stalled")
                    die(2, worker)

    def tick_done(task):
        if not task.cancelled():
            log("tick_failed", error=type(task.exception()).__name__)
            die(4, worker)

    task = asyncio.create_task(ticks())
    task.add_done_callback(tick_done)
    try:
        await open_gateway(worker, a.models.resolve().parent if a.root is None else a.root)
        while True:
            head = await reader.readexactly(wire.PIPE.size)
            length, conn, kind = wire.PIPE.unpack(head)
            if not 5 <= length <= wire.MAX_PIPE:
                raise ValueError("pipe out of sync")
            worker.receive(conn, kind, await reader.readexactly(length - 5))
    except asyncio.IncompleteReadError:
        log("relay_gone")
    except asyncio.CancelledError:
        if not ending:
            raise
        log("terminated")
    finally:
        ending.append(True)                      # a SIGTERM from now on changes nothing
        await close_gateway(worker)
        worker.scheduler.stop()
        worker.log_stats()
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(prog="server.worker")
    ap.add_argument("--models", type=Path, required=True)
    ap.add_argument("--mt", default="mt_8bit")
    ap.add_argument("--root", type=Path, help="directory with run/service.json (default: next to the models)")
    a = ap.parse_args()
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
    out_fd = os.dup(1)          # libraries print to stdout; keep the real one for the protocol
    os.dup2(2, 1)
    asyncio.run(serve(a, out_fd))
    os._exit(0)


if __name__ == "__main__":
    main()
