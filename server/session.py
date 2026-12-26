"""One authenticated connection = one Session. Runs entirely on the event loop."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from . import wire
from .captions import MERGE_GAP, Assembler, Tail
from .engine import LANGUAGES
from .scheduler import MAX_VOICE, Lane
from .vad import RATE, Segmenter

CREDIT = 50                  # unacknowledged 20 ms frames the client may have in flight
ACK_EVERY = 5
CLOSED_GAP = 0.4             # silence after which a sentence that was cut but reads as finished is finished
HOLD = 0.9                   # seconds an unfinished sentence waits for its other half
PARTIAL_FIRST, PARTIAL_STEP, PARTIAL_MIN_GAP = 0.8, 0.75, 2.0
NO_FRAMES, SILENCE, PAUSED = 60.0, 300.0, 1800.0
GUEST_SILENCE = 180.0        # a guest gives the place back sooner
CONTEXT = 3                  # earlier sentences the translator sees; at the limit it goes on with the last two
CHARACTER = 0.15             # seconds one takes to say, at least
CONTEXT_GAP = 30.0           # after this much silence it is probably about something else


@dataclass(frozen=True, slots=True)
class CaptionJob:
    epoch: int
    source: str
    span: object
    queued: float


@dataclass(frozen=True, slots=True)
class PartialJob:
    epoch: int
    source: str
    pcm: np.ndarray
    previous: str
    shown: str
    may_show: bool
    segment: int
    context: tuple = ()


@dataclass(frozen=True, slots=True)
class EarlyJob:
    """Recognition of an utterance that has probably just ended. Used only if it really has."""
    key: tuple                   # epoch, start, last voiced sample
    source: str
    pcm: np.ndarray


@dataclass(slots=True)
class SpeechJob:
    epoch: int
    segment: int
    end_us: int
    phrases: deque = field(default_factory=deque)
    complete: bool = True        # False while the translator is still writing
    starved: bool = False        # the voice has said every phrase it was given
    given: int = 0               # characters in `phrases` so far, and seconds of voice made of them
    made: float = 0.0
    chunks: object = None
    samples: int = 0
    seq: int = 0
    began: float = 0.0
    unwanted: bool = False       # the client has already skipped it
    spent: float = 0.0

    @property
    def ready(self) -> bool:
        return bool(not self.starved or self.phrases or self.complete or self.unwanted)

    def add(self, phrase: str) -> "SpeechJob":
        self.phrases.append(phrase)
        self.given += len(phrase)
        return self

    @property
    def turning(self) -> bool:
        """Probably near the end of what it was given. Going on with the next phrase takes longer."""
        return self.given * CHARACTER - self.made < 0.4

    def text(self):
        """For Engine.speak: the phrases as they come, None while the next one is not known."""
        while self.phrases or not self.complete:
            yield self.phrases.popleft() if self.phrases else None

    def close(self) -> None:
        """Only on the MLX thread."""
        chunks, self.chunks = self.chunks, None
        if chunks is not None:
            chunks.close()


class ProtocolError(Exception):
    pass


class Session:
    def __init__(self, host, conn: int, info: dict, clock=time.monotonic):
        self.host, self.conn, self.info, self.clock = host, conn, info, clock
        self.sid = host.new_sid()
        self.state = "new"           # new, warming, ready, idle, paused, closed
        self.epoch = 0
        self.source = "auto"
        self.mode, self.voice = "captions", "off"
        self.guest = info.get("tier") == "guest"
        self.silence = GUEST_SILENCE if self.guest else SILENCE
        self.lane = Lane(key=self, priority=int(self.guest))
        self.segmenter = Segmenter(host.vad.stream(), host.tuning)
        self.created = self.touched = self.heard = clock()
        self.reset()

    def reset(self) -> None:
        self.segmenter.reset()
        self.assembler = Assembler()
        self.languages: deque[str] = deque(maxlen=3)
        self.recent: deque[str] = deque(maxlen=2)
        self.context: list[tuple[str, str]] = []
        self.context_source, self.context_end = None, 0
        self.written = 0             # characters of the caption in progress that are on screen
        self.next_segment = 1
        self.next_seq = 0
        self.acked = -1
        self.in_flight = 0           # caption jobs queued or running
        self.tail_text = ""          # translation of the held tail
        self.hyp, self.shown, self.hyp_at, self.shown_at = "", "", -1e9, -1e9
        self.paused_at = None        # the pause for which early recognition was asked
        self.rev = 0
        self.retry_at = -1e9
        self.sent: deque[list] = deque()   # [segment, samples sent, samples played, first sent at]
        self.skipped = 0             # last segment the client dropped because it was too late
        self.ending: str | None = None
        self.lane.draining = False
        self.host.scheduler.clear(self.lane)

    # -- outgoing -----------------------------------------------------------
    def event(self, kind: str, **fields) -> None:
        self.host.send_json(self.conn, {"type": kind, "sid": self.sid, "epoch": self.epoch, **fields})

    # -- incoming -----------------------------------------------------------
    def on_json(self, m: dict) -> None:
        self.touched = self.clock()
        kind = m.get("type")
        if kind == "session.start" and self.state == "new":
            if m.get("v") != 1 or m.get("epoch") != 1 or m.get("target") != "zh-TW":
                raise ProtocolError("bad_start")
            self._configure(m)
            self.epoch = 1
            self._begin(first=True)
        elif kind == "session.resume" and self.state == "paused":
            if m.get("sid") != self.sid or m.get("epoch") != self.epoch + 1:
                raise ProtocolError("bad_resume")
            self._configure(m)
            self._begin(first=False)
        elif kind == "session.pause" and self.state in ("ready", "idle", "warming"):
            self._check(m)
            self.release("paused")
            self.reset()
            self.event("session.paused")
        elif kind == "session.pause" and self.state == "paused":
            self.event("session.paused")
        elif kind == "session.stop" and self.state != "new":
            if m.get("sid") != self.sid:
                raise ProtocolError("wrong_sid")
            self.host.close(self, "stopped")
        elif kind == "playback.progress" and self.state == "ready":
            if m.get("epoch") == self.epoch:
                self._played(int(m["segment"]), int(m["played_samples"]))
        elif kind == "playback.dropped" and self.state == "ready":
            if m.get("epoch") == self.epoch:
                self._dropped(int(m["segment"]))
        elif kind in ("playback.progress", "playback.dropped"):
            pass
        else:
            raise ProtocolError("unexpected_message")

    def _check(self, m: dict) -> None:
        if m.get("sid") != self.sid or m.get("epoch") != self.epoch:
            raise ProtocolError("wrong_sid")

    def _configure(self, m: dict) -> None:
        source, mode, voice = m.get("source"), m.get("mode"), m.get("voice")
        if source != "auto" and source not in LANGUAGES:
            raise ProtocolError("unsupported_source")
        if mode not in ("captions", "voice") or (voice == "off") != (mode == "captions") or voice not in ("off", *MAX_VOICE):
            raise ProtocolError("bad_mode")
        self.source, self.mode, self.voice = source, mode, voice

    def _begin(self, first: bool) -> None:
        if busy := self.host.acquire(self):
            self.host.send_json(self.conn, {"type": "error", "code": "busy", "retryable": True, **busy,
                                            **({} if first else {"sid": self.sid, "epoch": self.epoch})})
            if first:
                self.host.drop(self, "busy")
            return
        if not first:
            self.epoch += 1
        self.reset()
        self.state = "warming"
        self.heard = self.clock()
        self.event("session.warming")
        self.host.warm(self, self.epoch)

    def ready(self) -> None:
        self.state = "ready"
        self.touched = self.heard = self.clock()
        self.event("session.ready", source=self.source, mode=self.mode, voice=self.voice,
                   credit_frames=CREDIT)
        self.look_ahead(self.source)

    def voice_off(self, reason: str) -> None:
        """Permanent for this epoch, unlike a suspension."""
        self.mode, self.voice, self.lane.voice = "captions", "off", None
        self.lane.draining, self.ending = False, None
        self.event("voice.unavailable", reason=reason)

    def end_voice(self, reason: str) -> None:
        """Captions only from now on, but the sentence being spoken is finished first (B4)."""
        if self.voice == "off" or self.ending:
            return
        self.ending, self.lane.draining = reason, True
        with self.host.scheduler.cond:
            waiting, busy = list(self.lane.speech), self.lane.active is not None
            self.lane.speech.clear()
        for job in waiting:
            self.event("tts.cancel", segment=job.segment, code="voice_ended")
        if not busy:
            # By way of the MLX thread: what it has already sent must reach the client first.
            self.host.after_speech(self, self.epoch)

    def cut_voice(self, reason: str) -> None:
        """At once, in mid-sentence: the owner needs the voice model now."""
        if self.voice == "off":
            return
        with self.host.scheduler.cond:
            jobs, active = list(self.lane.speech), self.lane.active
            self.lane.speech.clear()
            if active is not None:
                jobs.insert(0, active)
                self.lane.active = None
                self.host.scheduler.control.append(active.close)     # on the MLX thread
                self.host.scheduler.cond.notify()
        for job in jobs:
            self.event("tts.cancel", segment=job.segment, code="voice_ended")
        self.voice_off(reason)

    def voice_drained(self, epoch: int) -> None:
        if self.epoch == epoch and self.ending and self.state in ("ready", "idle"):
            self.voice_off(self.ending)

    def on_frame(self, f: wire.Frame) -> None:
        if f.epoch < self.epoch or self.state == "paused":
            return                   # late audio of an earlier epoch
        if f.epoch != self.epoch or self.state not in ("ready", "idle"):
            raise ProtocolError("early_audio")
        if f.seq < self.next_seq:
            raise ProtocolError("bad_sequence")
        self.touched = self.clock()
        if f.seq > self.next_seq:    # the client dropped audio: do not join across the hole
            self.host.count("gap_frames", f.seq - self.next_seq)
            missing = min(f.seq - self.next_seq, 50)
            for span in self.segmenter.push(np.zeros(missing * wire.FRAME_SAMPLES, np.float32)):
                self._span(span)
            self.segmenter.position += (f.seq - self.next_seq - missing) * wire.FRAME_SAMPLES
        self.next_seq = f.seq + 1
        pcm = np.frombuffer(f.pcm, "<i2").astype(np.float32) / 32768
        spans = self.segmenter.push(pcm)
        if self.state == "idle" and (spans or self.segmenter.open):
            self._wake()                     # before the span is queued, so nothing of it is lost
        for span in spans:
            self._span(span)
        self._early()
        if self.next_seq - 1 - self.acked >= ACK_EVERY:
            self.acked = self.next_seq - 1
            self.event("flow.ack", through_seq=self.acked, credit_frames=CREDIT)

    def _early(self) -> None:
        at = self.segmenter.pause()
        if at == self.paused_at:
            return
        self.paused_at = at
        wanted = at and self.state == "ready" and self.host.partials_allowed()
        self.host.scheduler.put_early(self.lane, EarlyJob(
            (self.epoch, *at), self.source, self.segmenter.current()) if wanted else None)

    def _span(self, span) -> None:
        self.heard = self.clock()
        self.hyp, self.shown, self.hyp_at = "", "", -1e9
        if self.state != "ready":
            return
        if not self.host.charge(self, span.voiced):
            return
        self.in_flight += 1
        dropped = self.host.scheduler.put_caption(
            self.lane, CaptionJob(self.epoch, self.source, span, self.clock()), self.host.caption_limit())
        if dropped:
            self.in_flight -= 1
            self.host.count("spans_dropped")
            self.event("segment.rejected", segment=0, code="overloaded")

    # -- results from the MLX thread, already checked against epoch ---------
    def smooth_language(self, detected: str | None, seconds: float) -> str | None:
        """Auto mode: a short clip may not overrule the language spoken so far."""
        if self.source != "auto":
            return self.source
        usual = self.languages[-1] if self.languages else None
        if detected is None or (seconds < 1.5 and usual and detected != usual):
            return usual
        self.languages.append(detected)
        return detected

    def _played(self, segment: int, samples: int) -> None:
        for s in self.sent:
            if s[0] <= segment:
                self._credit(s, s[1] if s[0] < segment else min(samples, s[1]))
        while self.sent and self.sent[0][0] < segment:
            self.sent.popleft()

    def _dropped(self, segment: int) -> None:
        """Without this the server would finish, and wait for, a sentence nobody will hear."""
        self.skipped = max(self.skipped, segment)
        with self.host.scheduler.cond:
            job = self.lane.active
            if job and job.segment == segment:
                job.unwanted = True
        for s in self.sent:
            if s[0] == segment:
                self._credit(s, s[1])

    def lag(self, end_us: int) -> float:
        """Seconds of audio captured since `end_us`."""
        return self.next_seq * wire.FRAME_SAMPLES / RATE - end_us / 1e6

    def _credit(self, s: list, played: int) -> None:
        if played > s[2]:
            self.host.scheduler.add_played(self.lane, (played - s[2]) / 24000)
            s[2] = played

    def sent_voice(self, segment: int, samples: int) -> None:
        if not self.sent or self.sent[-1][0] != segment:
            self.sent.append([segment, 0, 0, self.clock()])
        self.sent[-1][1] += samples
        if segment <= self.skipped:
            self._credit(self.sent[-1], self.sent[-1][1])

    def speak(self, segment: int, text: str, end_us: int) -> None:
        if self.mode != "voice" or self.state != "ready":
            return
        if self.ending or self.host.suspended[self.voice]:
            self.event("tts.cancel", segment=segment, code="voice_ended" if self.ending else "suspended")
            return
        self.host.scheduler.put_speech(self.lane, SpeechJob(self.epoch, segment, end_us).add(text))

    # -- what the translator is told about the conversation so far -----------
    def context_for(self, source: str, start: int) -> tuple:
        if source != self.context_source or (start - self.context_end) / RATE > CONTEXT_GAP:
            self.context, self.context_source = [], source
        return tuple(self.context)

    def remember(self, text: str, zh: str, end: int) -> None:
        """Grows to CONTEXT and then falls back to two, so that most prompts only add to the one before."""
        self.context.append((text, zh))
        self.context_end = end
        if len(self.context) > CONTEXT:
            del self.context[:-2]

    def look_ahead(self, source: str) -> None:
        """The next prompt is known up to the speaker's words. That much is read while they talk."""
        if source and source != "auto":
            self.host.scheduler.put_ahead(self.lane, (source, self.context_for(source, self.context_end)))

    def _expire(self) -> None:
        for job in self.host.scheduler.expire_speech(self.lane, lambda j: self.lag(j.end_us)):
            self.host.count("speech_dropped")
            self.event("tts.cancel", segment=job.segment, code="stale")

    def _wake(self) -> None:
        """Speech after a long silence. The models may have been unloaded meanwhile and the voice may
        have gone to someone else; `host.rewarm` settles both before any queued work runs."""
        now = self.clock()
        if now < self.retry_at:
            return
        if self.host.acquire(self):
            self.retry_at = now + 1.0
            return
        self.state, self.heard, self.touched = "ready", now, now
        self.host.rewarm(self, self.epoch)

    def awake(self) -> None:
        self.event("session.active", mode=self.mode, voice=self.voice)

    # -- periodic -----------------------------------------------------------
    def tick(self) -> None:
        now = self.clock()
        if self.state == "ready":
            self._release_tail(now)
            self._expire()
            self._partial(now)
            # A client that stopped reporting must not block its own voice forever.
            for s in self.sent:
                if now - s[3] > s[1] / 24000 + 6.0:
                    self._credit(s, s[1])
            if self.segmenter.open:
                self.heard = now
            elif now - self.heard > self.silence and not self.in_flight:
                self.release("idle")
                self.event("session.idle")
        elif self.state == "idle" and self.segmenter.open:
            self._wake()
        if self.state in ("ready", "idle") and now - self.touched > NO_FRAMES:
            self.host.close(self, "idle_timeout")
        elif self.state == "paused" and now - self.touched > PAUSED:
            self.host.close(self, "idle_timeout")
        elif self.state == "new" and now - self.created > 10:
            self.host.close(self, "idle_timeout")

    def _release_tail(self, now: float) -> None:
        """The rest of the sentence never came: say what we have."""
        t, seg = self.assembler.tail, self.segmenter
        if not t or self.in_flight:
            return
        if seg.open and (seg.origin - t.end) / RATE < MERGE_GAP:
            t.timer_from = None              # it is coming right now
            return
        t.timer_from = t.timer_from or now
        # A continuation would start within the merge gap plus pre-roll and onset detection.
        gap = CLOSED_GAP if t.closed else MERGE_GAP + 0.3
        if seg.open or (seg.position - t.end) / RATE > gap or now - t.timer_from >= HOLD:
            self.assembler.tail = None
            self.speak_tail(t)

    def speak_tail(self, t: Tail) -> None:
        if self.tail_text:
            self.remember(t.text, self.tail_text, t.end)
            self.look_ahead(self.context_source)
            self.speak(t.segment, self.tail_text, t.end * 1_000_000 // RATE)

    def _partial(self, now: float) -> None:
        seg = self.segmenter
        if (not seg.open or self.paused_at or self.in_flight or seg.seconds < PARTIAL_FIRST
                or now - self.hyp_at < PARTIAL_STEP or not self.host.partials_allowed()):
            return
        source = self.source if self.source != "auto" else (self.languages[-1] if self.languages else None)
        if source is None:
            return
        job = PartialJob(self.epoch, source, seg.current(), self.hyp, self.shown,
                         now - self.shown_at >= PARTIAL_MIN_GAP, self.next_segment,
                         self.context_for(source, seg.origin))
        if self.host.scheduler.put_partial(self.lane, job):
            self.hyp_at = now

    def release(self, state: str) -> None:
        self.state = state
        self.host.scheduler.remove(self.lane)
        self.lane.voice = None

    def note_tail(self, segment: int, piece, span, zh: str) -> None:
        self.tail_text = zh
        self.assembler.tail = Tail(segment, piece.text, span.start, span.end, closed=piece.closed)
        self._release_tail(self.clock())
