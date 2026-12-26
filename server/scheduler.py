"""Work selection for the single MLX thread, load estimate and admission control (B2)."""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field

MAX_SESSIONS = 3
MAX_VOICE = {"taiwan_f": 1, "taiwan_m": 1, "meijia": 2, "qwen": 1, "kokoro": 2}
MAX_LOAD = 0.70
OVERLOAD = 0.85
PARTIAL_LOAD = MAX_LOAD  # idle slots are useful even at the 0.62 single-Qwen load
MAX_WAITING_CAPTIONS = 2
MAX_AHEAD = 3.0          # seconds of voice sent but not yet played
# Seconds of voice the client must have before the thread does something else: a little more than that takes,
# so that the voice never stops, and not much more, so that the caption does not wait for it.
IN_HAND = {"token": 0.18, "recognition": 0.35, "preparation": 0.8}
TURN = 0.25              # more of it where one phrase ends and the voice has to take up the next
DROP_AFTER = 3.0         # a sentence not started this long after its original is dropped (B4)
QUIET_AFTER = 30.0       # a viewer without speech for this long costs nothing (left connected, video paused)
# Theater: captions the viewer is about to run out of go before a voice, but a voice must not wait for ever.
URGENT_ROW = 3           # captions in a row, however urgent, while a voice waits
VOICE_WAIT = 8.0         # seconds a voice may have waited, or have left until it is due, while captions can still wait a little
RTF_AGE = 600.0          # older speed samples say nothing about now

# Priors measured on this M1 Max in P0 (docs/P0.md); replaced by live p95 values.
PRIOR_CAPTION, PRIOR_SPAN = 0.67, 3.5
PRIOR_RTF = {"taiwan_f": 0.50, "taiwan_m": 0.50, "meijia": 0.04, "kokoro": 0.05, "qwen": 0.43}
ENOUGH = 20          # with fewer samples "p95" is simply the largest one; until then the benchmark counts


def p95(values) -> float:
    v = sorted(values)
    return v[-(-len(v) * 95 // 100) - 1]


@dataclass(eq=False)
class Lane:
    """Everything one session has queued for the MLX thread. Guarded by Scheduler.cond."""
    key: object
    captions: deque = field(default_factory=deque)
    speech: deque = field(default_factory=deque)
    active: object = None            # running TTS generator
    partial: object = None
    preparation: object = None       # reading the next prompt in advance
    early: object = None             # recognition started before the pause is long enough to be the end
    recognized: tuple | None = None  # its result; only the MLX thread touches it
    generated: float = 0.0           # seconds of voice produced; only the MLX thread adds to it
    played: float = 0.0              # seconds the client reported as played
    until: float = 0.0               # when the client will have played all it was sent, as far as we can tell
    voice: str | None = None
    heard: float = 0.0               # when it joined or last had something to caption
    draining: bool = False           # voice is ending: the current sentence is still finished
    priority: int = 0                # 0: the owner, always served first; 1: a guest
    cost: deque = field(default_factory=lambda: deque(maxlen=50))
    length: deque = field(default_factory=lambda: deque(maxlen=50))

    @property
    def ahead(self) -> float:
        return self.generated - self.played

    def load(self) -> float:
        cost = p95(self.cost) if len(self.cost) >= ENOUGH else PRIOR_CAPTION
        span = sum(self.length) / len(self.length) if len(self.length) >= ENOUGH else PRIOR_SPAN
        return cost / max(span, 1.0)


class Scheduler:
    def __init__(self, clock=time.monotonic):
        self.cond = threading.Condition()
        self.clock = clock
        self.lanes: list[Lane] = []          # rotated: the front lane is served next
        self.voices: list[Lane] = []
        self.control: deque = deque()        # model loading etc., always first
        self.rtf = {k: deque(maxlen=50) for k in PRIOR_RTF}
        self._busy: deque[tuple[float, float]] = deque()
        self.background: deque = deque()     # reading ahead for the theater: whenever nothing live is waiting
        self._row = 0                        # urgent captions in a row that went before a waiting voice
        self.stopped = False
        self.frozen = False                  # overloaded: no new voice

    # -- load ---------------------------------------------------------------
    def record_rtf(self, engine: str, value: float) -> None:
        with self.cond:
            self.rtf[engine].append((self.clock(), value))

    def recent_rtf(self, engine: str) -> list[float]:
        now = self.clock()
        with self.cond:
            return [x for t, x in self.rtf[engine] if now - t < RTF_AGE]

    def engine_rtf(self, engine: str) -> float:
        v = self.recent_rtf(engine)
        return p95(v) if len(v) >= ENOUGH else PRIOR_RTF[engine]

    def _quiet(self, lane: Lane) -> bool:
        return self.clock() - lane.heard > QUIET_AFTER

    def load(self, extra_voice: str | None = None, draining: bool = True) -> float:
        """Projected share of the MLX thread. `draining=False`: once ending voices are gone."""
        with self.cond:
            u = sum(l.load() for l in self.lanes if not self._quiet(l))
            u += sum(self.engine_rtf(l.voice) for l in self.lanes if l.voice and (draining or not l.draining))
            return u + (self.engine_rtf(extra_voice) if extra_voice else 0)

    def admit_voice(self, engine: str, lane: Lane | None = None) -> str | None:
        """None if a voice may start, otherwise the reason it may not."""
        with self.cond:
            using = [l.voice for l in self.lanes if l.voice and l is not lane]
            alone = not any(l is not lane and not self._quiet(l) for l in self.lanes)
        if using and any(v != engine for v in using):
            return "engine_in_use"
        if len(using) >= MAX_VOICE[engine]:
            return "voice_capacity"
        # The projection protects other viewers who are watching something. Without any, and when a
        # quiet one starts again, measured overload is what holds a voice back.
        if self.frozen or (not alone and self.load(engine) > MAX_LOAD):
            return "voice_capacity"
        return None

    def note_busy(self, seconds: float) -> None:
        self._busy.append((self.clock(), seconds))

    def utilisation(self, window: float = 30.0) -> float:
        """Measured share of the last `window` seconds the MLX thread spent on finals and voice."""
        now = self.clock()
        while self._busy and self._busy[0][0] < now - 30.0:
            self._busy.popleft()
        return sum(s for t, s in list(self._busy) if t >= now - window) / window

    # -- queues -------------------------------------------------------------
    def add(self, lane: Lane) -> None:
        with self.cond:
            lane.heard = self.clock()
            self.lanes.append(lane)
            self.voices.append(lane)

    def remove(self, lane: Lane) -> None:
        with self.cond:
            self.clear(lane)
            if lane in self.lanes:
                self.lanes.remove(lane)
                self.voices.remove(lane)

    def clear(self, lane: Lane) -> None:
        with self.cond:
            lane.captions.clear()
            lane.speech.clear()
            lane.partial = lane.early = lane.preparation = None
            if lane.active is not None:
                # Its generator holds MLX arrays. Dropping the last reference here would free them on
                # this thread, so the MLX thread gets it to close.
                self.control.append(lane.active.close)
                self.cond.notify()
            lane.active = None
            lane.generated = lane.played = lane.until = 0.0

    def put_caption(self, lane: Lane, job, limit: int = MAX_WAITING_CAPTIONS) -> object | None:
        """Returns the oldest waiting job if it had to be dropped."""
        with self.cond:
            lane.heard = self.clock()
            lane.captions.append(job)
            lane.partial = lane.early = None
            dropped = lane.captions.popleft() if len(lane.captions) > limit else None
            self.cond.notify()
            return dropped

    def put_early(self, lane: Lane, job) -> None:
        """None takes back what has not started: the speaker went on."""
        with self.cond:
            lane.early = job
            self.cond.notify()

    def put_ahead(self, lane: Lane, job, again: bool = False) -> None:
        with self.cond:
            if lane in self.lanes and not (again and lane.preparation):
                lane.preparation = job
                self.cond.notify()

    def put_partial(self, lane: Lane, job) -> bool:
        with self.cond:
            if lane.partial or lane.captions:
                return False
            lane.partial = job
            self.cond.notify()
            return True

    def put_speech(self, lane: Lane, job) -> None:
        """Never evicts. Production waits while the client has MAX_AHEAD seconds in hand, and
        `expire_speech` bounds what waits here by age."""
        with self.cond:
            lane.speech.append(job)
            self.cond.notify()

    def expire_speech(self, lane: Lane, lag) -> list:
        """Removes the oldest sentences not started yet while they are more than DROP_AFTER late.
        `lag(job)` is measured time; the sentence being spoken has no part in it."""
        out = []
        with self.cond:
            while lane.speech and lag(lane.speech[0]) > DROP_AFTER:
                out.append(lane.speech.popleft())
        return out

    def put_control(self, fn) -> None:
        with self.cond:
            self.control.append(fn)
            self.cond.notify()

    def put_background(self, job, again: bool = False) -> None:
        """`job.priority` as in Lane. `again`: it has more steps and keeps its place."""
        with self.cond:
            if again:
                self.background.appendleft(job)
            else:
                self.background.append(job)
            self.cond.notify()

    def live_voice(self) -> str | None:
        """The voice a live session is using. The theater must not replace that model."""
        with self.cond:
            return next((l.voice for l in self.lanes if l.voice), None)

    def add_generated(self, lane: Lane, job, seconds: float) -> bool:
        """False if the job was cancelled while the chunk was being produced."""
        with self.cond:
            if lane.active is not job:
                return False
            lane.generated += seconds
            lane.until = max(lane.until, self.clock()) + seconds
            return True

    def add_played(self, lane: Lane, seconds: float) -> None:
        with self.cond:
            lane.played += seconds
            self.cond.notify()

    def stop(self) -> None:
        with self.cond:
            self.stopped = True
            self.cond.notify_all()

    def urgent_speech(self, before: str):
        """(lane, job) of a voice that could begin right now, or would fall silent during that step."""
        with self.cond:
            now = self.clock()

            def urgent(l: Lane) -> bool:
                job = l.active or (l.speech[0] if l.speech else None)
                return (job is not None and job.ready and l.ahead < MAX_AHEAD
                        and l.until - now < IN_HAND[before] + TURN * job.turning)

            lane = self._rotate(self.voices, urgent)
            if lane and lane.active is None:
                lane.active = lane.speech.popleft()
            return (lane, lane.active) if lane else None

    def waiting(self) -> bool:
        """Is there anything more urgent than getting ready for the next sentence?"""
        with self.cond:
            return bool(self.control or any(l.captions or l.early for l in self.lanes))

    def _rotate(self, order: list[Lane], ready) -> Lane | None:
        for lane in sorted(order, key=lambda l: l.priority):      # stable: turns are taken within a priority
            if ready(lane):
                order.remove(lane)
                order.append(lane)
                return lane
        return None

    def _voice(self, priority: int):
        """The first theater voice that waits; the sentence in progress is in front."""
        return next((j for j in self.background if j.voice and j.priority == priority), None)

    def _next_background(self):
        """The first of the most important ones; captions a viewer is about to run out of go in between a sentence.
        `urgent` 2: they may be gone any moment; 1: soon."""
        job = min(self.background, key=lambda j: (j.priority, -j.urgent), default=None)
        if job is None or not job.urgent or (voice := self._voice(job.priority)) is None:
            return job
        now = self.clock()
        due = now - voice.queued > VOICE_WAIT or voice.due - now < VOICE_WAIT
        return voice if self._row >= URGENT_ROW or (due and job.urgent < 2) else job

    def _pick(self):
        if self.control:
            return ("control", None, self.control.popleft())
        if lane := self._rotate(self.lanes, lambda l: l.captions):
            return ("caption", lane, lane.captions.popleft())
        if lane := next((l for l in sorted(self.lanes, key=lambda l: l.priority) if l.early), None):
            job, lane.early = lane.early, None
            return ("early", lane, job)
        if lane := next((l for l in sorted(self.lanes, key=lambda l: l.priority) if l.preparation), None):
            job, lane.preparation = lane.preparation, None
            return ("ahead", lane, job)
        if lane := self._rotate(self.voices, lambda l: (l.active or l.speech) and l.ahead < MAX_AHEAD):
            if lane.active is None:
                lane.active = lane.speech.popleft()
            return ("speech", lane, lane.active)
        job = self._next_background()
        # A guess at what a guest is about to have said comes after everything the owner is waiting for.
        if lane := self._rotate(self.lanes, lambda l: l.partial and (job is None or l.priority <= job.priority)):
            guess, lane.partial = lane.partial, None
            return ("partial", lane, guess)
        if job:
            self.background.remove(job)
            self._row = self._row + 1 if job.urgent and self._voice(job.priority) else 0
            return ("background", None, job)
        return None

    def next(self, timeout: float = 1.0):
        """Blocks the MLX thread until there is work. None on timeout or stop."""
        with self.cond:
            work = self._pick()
            if work is None and not self.stopped:
                self.cond.wait(timeout)
                work = self._pick()
            return work
