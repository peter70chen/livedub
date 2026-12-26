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
FIRST, LATER = 2, 3                          # codec frames of 80 ms per piece of sound; the first two leave early
NOTHING = np.zeros(0, np.float32)


def read_reference(name: str, folder: Path = VOICES) -> tuple[np.ndarray, str]:
    with wave.open(str(folder / f"{name}.wav")) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (24000, 1, 2):
            raise ValueError("reference must be 24 kHz mono PCM16")
        pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
    return pcm, json.loads((folder / "voices.json").read_text(encoding="utf-8"))[name]["text"]


class Natural:
    """Runs on the MLX thread only. One sentence at a time: the decoder keeps its state in the model.

    A sentence may arrive in phrases. The model then continues its own voice: what it has said so far is added
    to the reference, and the decoder is not reset, so there is no seam in tone, pace or waveform."""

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
        self._key = (self.reference.size, float(self.reference.sum()))    # how the library names this clip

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

    def stream(self, phrases) -> Iterator[np.ndarray]:
        """`phrases`: a sentence, or an iterator that gives None while the next phrase is not known."""
        mx = self.mx
        mx.random.seed(SEED)                     # the same sentence always sounds the same
        self._decoder.reset_streaming_state()    # whatever a cancelled sentence left behind
        said, codes, size = self.text, None, FIRST
        for phrase in [phrases] if isinstance(phrases, str) else phrases:
            if phrase is None:
                yield NOTHING
                continue
            if not any(c.isalnum() for c in phrase):
                continue
            frames, done = [], 0
            inputs, reference = self._inputs(phrase, said, codes)
            if codes is None:
                mx.eval(self._primed_step(reference[:, :, -25:]))
            for frame in self._frames(*inputs, limit=int(40 + 5 * len(phrase))):
                frames.append(frame)
                if len(frames) - done >= size:
                    yield self._sound(frames[done:])
                    done, size = len(frames), LATER if done else FIRST
            if frames[done:]:
                yield self._sound(frames[done:])
            if frames:
                said += phrase
                codes = mx.concatenate([reference, mx.stack(frames, axis=2)], axis=2)
                mx.eval(codes)
        mx.clear_cache()

    def _sound(self, frames) -> np.ndarray:
        wav = self._step(self.mx.stack(frames, axis=2)).reshape(-1)
        return np.asarray(wav.astype(self.mx.float32))

    def _inputs(self, phrase: str, said: str, codes):
        """The library continues a reference it finds in its own cache: (codes, text tokens)."""
        m, key = self.model, (said, self._key)
        if codes is not None:
            ids = m.tokenizer.encode(f"<|im_start|>assistant\n{said}<|im_end|>\n")[3:-2]
            m._icl_cache[key] = (codes, self.mx.array(ids)[None])
        try:
            embeds, _, pad, reference = m._prepare_icl_generation_inputs(
                text=phrase, ref_audio=self.reference, ref_text=said, language="chinese")
        finally:
            if codes is not None:
                m._icl_cache.pop(key, None)
        return (embeds, pad), reference

    def _frames(self, embeds, pad, limit: int):
        """mlx-audio's `_generate_icl` without the decoder, one [1, 16] frame at a time."""
        mx, talker, sample = self.mx, self.model.talker, self.model._sample_token
        config, predictor = self.model.config.talker_config, talker.code_predictor
        end = config.codec_eos_token_id
        special = [i for i in range(config.vocab_size - 1024, config.vocab_size) if i != end]
        cache, small, before = talker.make_cache(), predictor.make_cache(), []
        for _ in range(limit):
            logits, hidden = talker(embeds, cache=cache)
            token = sample(logits, temperature=0.6, repetition_penalty=1.5,
                           generated_tokens=before or None, suppress_tokens=special)
            over = token[0, 0] == end
            first = talker.get_input_embeddings()(token)
            row, embeds = [token], pad + first
            for c in small:
                c.keys, c.values, c.offset = None, None, 0
            given = mx.concatenate([hidden[:, -1:, :], first], axis=1)
            for i in range(config.num_code_groups - 1):
                logits, small, _ = predictor(given, cache=small, generation_step=i)
                row.append(sample(logits, temperature=0.6))
                given = predictor.codec_embedding[i](row[-1])
                embeds = embeds + given
            frame = mx.concatenate(row, axis=1)
            mx.eval(embeds, frame, over)
            if over.item():
                return
            before.append(int(token[0, 0]))
            yield frame
