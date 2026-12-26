"""One persistent, signed AVSpeechSynthesizer helper. No files or command-line text."""
import os
import select
import subprocess
import time
from collections import deque
from collections.abc import Iterator
from pathlib import Path

import numpy as np

LIMIT = 8.0                  # seconds without a frame before the helper counts as stuck


class _Utterance:
    def __init__(self):
        self.frames, self.ended, self.samples = deque(), False, 0


class Meijia:
    """The helper speaks one sentence at a time and sends it in pieces while macOS is still producing it.
    Two listeners may take turns, so whatever is left of one sentence is read before the next is sent."""

    def __init__(self, executable: Path):
        self.proc = subprocess.Popen([str(executable)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        self._open: _Utterance | None = None

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()

    def _read(self, size, deadline):
        data = bytearray()
        fd = self.proc.stdout.fileno()
        while len(data) < size:
            if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                raise TimeoutError("TaiwanVoice")
            block = os.read(fd, size - len(data))
            if not block:
                raise RuntimeError("TaiwanVoice unavailable")
            data.extend(block)
        return data

    def _frame(self, u: _Utterance) -> None:
        deadline = time.monotonic() + LIMIT
        size = int.from_bytes(self._read(4, deadline), "little")
        u.samples += size // 4
        if size % 4 or u.samples > 3_000_000:
            raise ValueError("invalid TaiwanVoice frame")
        if size:
            u.frames.append(np.frombuffer(self._read(size, deadline), "<f4"))
        else:
            u.ended, self._open = True, None

    def _drain(self) -> None:
        while u := self._open:
            self._frame(u)

    def stream(self, text: str) -> Iterator[np.ndarray]:
        line = " ".join(text.split()).encode()
        if not line or len(line) > 4096:
            raise ValueError("invalid utterance length")
        try:
            self._drain()
            u = self._open = _Utterance()
            self.proc.stdin.write(line + b"\n")
            self.proc.stdin.flush()
            while u.frames or not u.ended:
                if u.frames:
                    yield u.frames.popleft()
                else:
                    self._frame(u)
        except GeneratorExit:                    # cancelled: the rest is read before the next sentence
            raise
        except Exception:
            self.close()
            raise

    def render(self, text: str) -> np.ndarray:
        return np.concatenate([np.zeros(0, "<f4"), *self.stream(text)])
