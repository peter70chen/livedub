"""Silero VAD (ONNX, CPU) and utterance segmentation. No MLX here: this runs on the
event loop thread and costs about 0.1 ms per 32 ms window."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

RATE = 16000
WINDOW = 512
CONTEXT = 64


class Silero:
    """One shared session; per-stream state is passed in and out."""

    def __init__(self, path: Path):
        import onnxruntime as ort

        opt = ort.SessionOptions()
        opt.intra_op_num_threads = opt.inter_op_num_threads = 1
        self._run = ort.InferenceSession(str(path), opt, providers=["CPUExecutionProvider"]).run
        self._sr = np.array(RATE, dtype=np.int64)

    def stream(self) -> "SileroStream":
        return SileroStream(self)


class SileroStream:
    def __init__(self, model: Silero):
        self.model = model
        self.reset()

    def reset(self) -> None:
        self.state = np.zeros((2, 1, 128), np.float32)
        self.context = np.zeros(CONTEXT, np.float32)

    def __call__(self, window: np.ndarray) -> float:
        x = np.concatenate([self.context, window])[None]
        out, self.state = self.model._run(None, {"input": x, "state": self.state, "sr": self.model._sr})
        self.context = window[-CONTEXT:]
        return float(out[0, 0])


@dataclass(frozen=True, slots=True)
class Tuning:
    on: float = 0.5
    off: float = 0.35
    start_windows: int = 2
    end_silence: float = 0.22
    early_silence: float = 0.06      # two windows: possibly the end, so recognition may start
    pre_roll: float = 0.2
    soft_cap: float = 2.0
    hard_cap: float = 3.2
    soft_gap: float = 0.15
    cut_search: float = 0.4
    min_speech: float = 0.25
    min_ratio: float = 0.25


@dataclass(frozen=True, slots=True)
class Span:
    """A piece of speech ready for recognition. Sample positions are per epoch."""
    pcm: np.ndarray
    start: int
    end: int            # last voiced sample, not the end of the trailing silence
    forced: bool        # cut while the speaker was still talking
    voiced: float


@dataclass
class Segmenter:
    vad: object
    t: Tuning = field(default_factory=Tuning)

    def __post_init__(self):
        self.reset()

    def reset(self) -> None:
        self.vad.reset()
        self.position = 0                       # samples consumed so far
        self._pending = np.zeros(0, np.float32)
        self._windows: list[np.ndarray] = []    # current utterance, or the pre-roll when idle
        self._probs: list[float] = []
        self.origin = 0
        self.open = False
        self._run = 0
        self._last_voice = 0

    @property
    def seconds(self) -> float:
        return len(self._windows) * WINDOW / RATE if self.open else 0.0

    def current(self) -> np.ndarray:
        """Audio of the utterance in progress, for partial captions."""
        return np.concatenate(self._windows) if self.open else np.zeros(0, np.float32)

    def pause(self) -> tuple[int, int] | None:
        """(start, last voiced sample) while the speaker pauses long enough that this may be the end.
        The span has the same two positions if it is."""
        t = self.t
        if not self.open or (self.position - self._last_voice) / RATE < t.early_silence:
            return None
        voiced = sum(p >= t.off for p in self._probs)
        if voiced * WINDOW / RATE < t.min_speech or voiced / len(self._probs) < t.min_ratio:
            return None
        return self.origin, self._last_voice

    def push(self, pcm: np.ndarray) -> list[Span]:
        self._pending = np.concatenate([self._pending, pcm])
        spans = []
        while len(self._pending) >= WINDOW:
            window, self._pending = self._pending[:WINDOW], self._pending[WINDOW:]
            if span := self._window(window):
                spans.append(span)
        return spans

    def _window(self, window: np.ndarray) -> Span | None:
        t = self.t
        p = self.vad(window)
        self.position += WINDOW
        self._windows.append(window)
        self._probs.append(p)
        if not self.open:
            self._run = self._run + 1 if p >= t.on else 0
            keep = round(t.pre_roll * RATE / WINDOW) + self._run
            del self._windows[:-keep], self._probs[:-keep]
            if self._run >= t.start_windows:
                self.open = True
                self.origin = self.position - len(self._windows) * WINDOW
                self._last_voice = self.position
            return None
        if p >= t.off:
            self._last_voice = self.position
        if (self.position - self._last_voice) / RATE >= t.end_silence:
            return self._close(len(self._windows), forced=False)
        if self.seconds >= t.hard_cap:
            return self._close(self._quietest(), forced=True)
        if self.seconds >= t.soft_cap and (gap := self._gap()):
            return self._close(gap, forced=False)  # pause, not a mid-word cut
        return None

    def _rms(self, i: int) -> float:
        return float(np.sqrt(np.mean(self._windows[i] ** 2)))

    def _gap(self) -> int | None:
        """A pause of at least soft_gap at the very end of the buffer."""
        need = -(-int(self.t.soft_gap * RATE) // WINDOW)
        if len(self._probs) > need and all(p < self.t.off for p in self._probs[-need:]):
            return len(self._windows)
        return None

    def _quietest(self) -> int:
        """Quietest window of the last cut_search seconds. Looking further back would add its
        full distance to the caption delay."""
        n = len(self._windows)
        return min(range(max(1, n - round(self.t.cut_search * RATE / WINDOW)), n), key=self._rms) + 1

    def _close(self, cut: int, forced: bool) -> Span | None:
        probs, windows = self._probs[:cut], self._windows[:cut]
        rest, rest_probs = self._windows[cut:], self._probs[cut:]
        start, end_of_cut = self.origin, self.origin + cut * WINDOW
        voiced = [i for i, p in enumerate(probs) if p >= self.t.off]
        last = start + (voiced[-1] + 1) * WINDOW if voiced else end_of_cut
        self._windows, self._probs, self.origin = rest, rest_probs, end_of_cut
        self.open = forced and any(p >= self.t.off for p in rest_probs)
        self._run = 0
        if not self.open:
            keep = round(self.t.pre_roll * RATE / WINDOW)
            del self._windows[:-keep], self._probs[:-keep]
        seconds = len(voiced) * WINDOW / RATE
        if seconds < self.t.min_speech or len(voiced) / max(1, len(probs)) < self.t.min_ratio:
            return None
        return Span(np.concatenate(windows), start, last, forced, seconds)
