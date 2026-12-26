"""The natural Taiwan voices: Qwen3-TTS Base continuing one fixed reference clip per voice.

The clips in config/voices were designed from a written description; they are nobody's voice. The model
continues the same clip for every sentence, so the speaker and the accent stay the same.

Text must arrive in Simplified characters. Given Traditional ones the model takes the language for
Cantonese: 5 to 68 of 68 test sentences, depending on the clip. The captions are not affected."""
from __future__ import annotations

import json
import wave
from collections.abc import Iterator
from pathlib import Path

import numpy as np

VOICES = Path(__file__).parent.parent / "config/voices"
NAMES = {"taiwan_f": "taiwan-f", "taiwan_m": "taiwan-m"}
SEED = 20
INTERVAL = 0.24                              # three codec frames; the player starts with 0.12-0.2 s


def read_reference(name: str, folder: Path = VOICES) -> tuple[np.ndarray, str]:
    with wave.open(str(folder / f"{name}.wav")) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (24000, 1, 2):
            raise ValueError("reference must be 24 kHz mono PCM16")
        pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
    return pcm, json.loads((folder / "voices.json").read_text(encoding="utf-8"))[name]["text"]


class Natural:
    """Runs on the MLX thread only. One sentence at a time: the decoder keeps its state in the model."""

    def __init__(self, folder: Path, mx, voices: Path = VOICES):
        from mlx_audio.tts.utils import load_model

        self.mx, self.voices = mx, voices
        self.model = load_model(folder)
        self.sample_rate = self.model.sample_rate
        if not self.model.speech_tokenizer.has_encoder:
            raise RuntimeError("voice model cannot read a reference")
        self._step = self.model.speech_tokenizer.decoder.streaming_step
        self._decoder = self._step.__self__      # the module itself; the library hands out a compiled wrapper
        self._decoder.streaming_step = self._primed_step
        self._state = None

    def close(self) -> None:
        """The patched decoder points back here. Without this, 3 GiB would wait for the garbage collector."""
        self._decoder.streaming_step = self._step
        self.model = self.reference = self._decoder = self._step = self._state = None

    def choose(self, voice: str) -> None:
        pcm, self.text = read_reference(NAMES[voice], self.voices)
        self.reference, self._state = self.mx.array(pcm), None

    # -- The library decodes the end of the reference before every sentence so that the first sound has
    # its context: 90 ms on the M1 Max, always with the same result. Keep that result instead.
    def _buffers(self):
        for _, m in self._decoder.named_modules():
            for name in ("_buffer", "_overflow"):
                if hasattr(m, name):
                    yield m, name

    def _primed_step(self, codes):
        if self._decoder._transformer_cache is not None:
            return self._step(codes)
        if self._state is None:                  # first sentence with this reference
            out = self._step(codes)
            cache = self._decoder._transformer_cache
            self.mx.eval(out, [c.state for c in cache])
            self._state = ([(m, n, getattr(m, n)) for m, n in self._buffers()],
                           [([self.mx.array(a) for a in c.state], c.meta_state) for c in cache])
            return out
        buffers, caches = self._state
        for m, n, value in buffers:
            setattr(m, n, value)
        fresh = self._decoder.pre_transformer.make_cache()
        for c, (arrays, meta) in zip(fresh, caches):
            c.state, c.meta_state = [self.mx.array(a) for a in arrays], meta   # written to in place, so a copy
        self._decoder._transformer_cache = fresh
        return self.mx.zeros((1, 1, 0))

    def stream(self, text: str) -> Iterator[np.ndarray]:
        self.mx.random.seed(SEED)                # the same sentence always sounds the same
        self._decoder.reset_streaming_state()    # whatever a cancelled sentence left behind
        for r in self.model.generate(text=text, ref_audio=self.reference, ref_text=self.text, lang_code="chinese",
                                     split_pattern="", stream=True, streaming_interval=INTERVAL, temperature=0.6,
                                     max_tokens=int(40 + 5 * len(text))):
            yield np.asarray(r.audio.astype(self.mx.float32)).reshape(-1)
