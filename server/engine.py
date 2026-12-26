"""Model access. Every method, including the MLX imports, must run on the one
dedicated MLX thread owned by server.worker (REVIEW-OPUS H6)."""
from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import numpy as np

from .meijia import Meijia
from .natural import NAMES as NATURAL, Natural
from .taiwan import RejectedText, Taiwan, is_han

GIB = 1024**3
MLX_LIMIT = 12 * GIB
MLX_CACHE_LIMIT = 1 * GIB
TTS_RATE = 24000

# Languages supported by both Qwen3-ASR and TranslateGemma. zh is only converted.
LANGUAGES = {
    "en": "English", "ja": "Japanese", "ko": "Korean", "de": "German", "es": "Spanish",
    "fr": "French", "it": "Italian", "pt": "Portuguese", "ru": "Russian", "zh": "Chinese",
}
CODES = {v: k for k, v in LANGUAGES.items()} | {"Cantonese": "zh"}
VOICES = {"qwen": "Vivian", "kokoro": "zf_xiaobei"}

_CONTROL = re.compile(r"[\x00-\x1f\x7f]|<[a-z_]+>|<\|[^|]*\|>")


def clean_source(text: str) -> str:
    return re.sub(r"\s+", " ", _CONTROL.sub(" ", text)).strip()


_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen".split())}
_UNITS |= {w: 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_SCALES = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9}
_W = "|".join([*_UNITS, *_SCALES])
_SPOKEN = re.compile(rf"\b(?:{_W})(?:(?:[\s-]+(?:and\s+)?)(?:{_W}))+\b", re.I)


def digits(text: str) -> str:
    """'one thousand two hundred' -> '1,200'. The 4-bit translator misreads spelled-out
    English numbers from one hundred up; digits come through intact."""
    def value(m: re.Match) -> str:
        words = [w for w in re.split(r"[\s-]+", m.group().lower()) if w != "and"]
        if not any(w in _SCALES for w in words):
            return m.group()
        total = group = 0
        last = None
        for w in words:
            if w in _UNITS:
                # "one two hundred" or "twenty twelve" is a list or a year, not one number
                if last is not None and not (last % 100 == 0 or (last % 10 == 0 and last >= 20 and _UNITS[w] < 10)):
                    return m.group()
                group += _UNITS[w]
                last = _UNITS[w] if _UNITS[w] else 1
            elif w == "hundred":
                group, last = max(group, 1) * 100, 100
            else:
                total, group, last = total + max(group, 1) * _SCALES[w], 0, 100
        return f"{total + group:,}"

    return _SPOKEN.sub(value, text)


def looks_hallucinated(text: str, seconds: float) -> bool:
    """Repeated n-grams, or more text than anyone can say in the time (H5)."""
    units = text.split() if len(text.split()) > 3 else list(text)
    for n in range(1, 7):
        for i in range(len(units) - 4 * n + 1):
            gram = units[i:i + n]
            if all(units[i + k * n:i + (k + 1) * n] == gram for k in range(1, 4)) and "".join(gram).strip():
                return True
    return len(text) > 40 * max(seconds, 0.5)


class Engine:
    def __init__(self, models: Path, taiwan: Taiwan | None = None, mt: str = "mt_8bit"):
        self.models = Path(models)
        self.mt_dir, self.asr_dir = mt, "asr"    # Qwen3-ASR 1.7B; "asr_small" is the 0.6B one
        self.taiwan = taiwan or Taiwan()
        self.voice: str | None = None
        self._tts = None
        self._thread = threading.get_ident()

    def adopt_thread(self) -> None:
        self._thread = threading.get_ident()

    def _check_thread(self) -> None:
        if threading.get_ident() != self._thread:
            raise RuntimeError("MLX used from the wrong thread")

    def load(self) -> None:
        self._check_thread()
        import mlx.core as mx

        mx.set_memory_limit(MLX_LIMIT)
        mx.set_cache_limit(MLX_CACHE_LIMIT)
        self.mx = mx
        from mlx_audio.stt import load as load_asr
        from mlx_lm import load as load_mt, stream_generate
        from mlx_lm.sample_utils import make_sampler

        self._stream = stream_generate
        self._greedy = make_sampler(0.0)
        self.asr = load_asr(str(self.models / self.asr_dir))
        self.mt, self.tok = load_mt(str(self.models / self.mt_dir))
        self._mask = self._output_mask()
        end = self.tok.convert_tokens_to_ids("<end_of_turn>")
        if end not in self.tok.eos_token_ids:
            self.tok.add_eos_token(end)
        ids = self._prompt("Hello.", "en")
        if not isinstance(ids[0], int):
            raise RuntimeError("chat template did not return token ids")
        text = self.tok.decode(ids)
        if "(zh-TW)" not in text or text.count("<bos>") != 1:
            raise RuntimeError("unexpected TranslateGemma template")
        self.recognize(np.zeros(8000, np.float32), "en")  # compile kernels
        self.translate("Hello.", "en")

    def _output_mask(self):
        """Bias that forbids tokens which can never be part of Taiwan Chinese output:
        simplified-only characters and letters that are neither Han nor ASCII. The
        quantised model otherwise occasionally switches language mid-sentence."""
        size = self.mt.args.text_config["vocab_size"] if hasattr(self.mt.args, "text_config") else None
        words = self.tok.batch_decode([[i] for i in range(len(self.tok))])
        size = max(size or 0, len(words))
        bias = np.zeros(size, np.float32)
        for i, w in enumerate(words):
            if any((c in self.taiwan.simplified_only) or (ord(c) > 127 and c.isalpha() and not is_han(c))
                   for c in w):
                bias[i] = -np.inf
        return self.mx.array(bias)

    def _constrain(self, _tokens, logits):
        n = logits.shape[-1]
        return logits + self._mask[:n]

    # -- captions -----------------------------------------------------------
    def recognize(self, pcm: np.ndarray, source: str) -> tuple[str, str | None]:
        """float32 mono 16 kHz -> (text, language code or None)."""
        self._check_thread()
        hint = None if source == "auto" else LANGUAGES[source]
        budget = int(24 + 14 * len(pcm) / 16000)
        tokens = [int(t) for t, _ in self.asr.stream_generate(pcm, max_tokens=budget, language=hint)]
        text = self.asr._tokenizer.decode(tokens, skip_special_tokens=True)
        if hint:
            return text.strip(), source
        name, text = self.asr.extract_language(text)
        return text.strip(), CODES.get(name or "")

    def _prompt(self, text: str, source: str) -> list[int]:
        prompt = self.tok.apply_chat_template(
            [{"role": "user", "content": [{"type": "text", "source_lang_code": source,
                                          "target_lang_code": "zh-TW", "text": text}]}],
            tokenize=False, add_generation_prompt=True)
        # Modify the instruction, never the delimited source text. The template
        # already contains BOS, so encoding must not insert a second one.
        instruction = "Use concise spoken Taiwan Mandarin (台灣繁體中文口語), with Taiwanese vocabulary. "
        prompt = prompt.replace("Produce only the ", instruction + "Produce only the ", 1)
        return self.tok.encode(prompt, add_special_tokens=False)

    def translate(self, text: str, source: str) -> str:
        """Raises RejectedText when no trustworthy Taiwan Chinese came out."""
        self._check_thread()
        text = clean_source(text)
        if not text:
            raise RejectedText("empty")
        if source == "zh":
            return self.taiwan.to_taiwan(text)
        if source == "en":
            text = digits(text)
        parts, reason = [], None
        for r in self._stream(self.mt, self.tok, prompt=self._prompt(text, source),
                              max_tokens=max(64, min(320, 3 * len(text))), sampler=self._greedy,
                              logits_processors=[self._constrain]):
            parts.append(r.text)
            reason = r.finish_reason or reason
        if reason != "stop":
            raise RejectedText("truncated")
        return self.taiwan.to_taiwan(drop_glosses("".join(parts), text))

    # -- voice --------------------------------------------------------------
    def load_voice(self, engine: str) -> None:
        self._check_thread()
        if self.voice == engine:
            return
        self.unload_voice()
        if engine == "meijia":
            voice = Meijia(self.models.parent / "bin/TaiwanVoice")
            try:
                if not voice.render("你好。").size:   # to the end, so nothing is left in the pipe
                    raise RuntimeError("empty TaiwanVoice warmup")
            except Exception:
                voice.close()
                raise
            self._tts, self.voice = voice, engine
            return
        if engine in NATURAL:
            voice = Natural(self.models / "tts_base", self.mx)
            if voice.sample_rate != TTS_RATE:
                raise RuntimeError(f"unexpected TTS rate {voice.sample_rate}")
            voice.choose(engine)
            self._tts, self.voice = voice, engine
            for text in ("你好。", "大家好。"):       # the second one runs the way all later ones do
                for _ in self.speak(text):
                    pass
            return
        from mlx_audio.tts.utils import load_model

        if engine == "kokoro":
            pack = self.models / "tts_kokoro/voices" / f"{VOICES[engine]}.safetensors"
            if not pack.is_file():  # mlx-audio would try to download it
                raise FileNotFoundError(pack)
        self._tts = load_model(self.models / f"tts_{engine}")
        if engine == "qwen":
            names = {s.lower() for s in self._tts.get_supported_speakers()}
            if VOICES[engine].lower() not in names:
                raise RuntimeError(f"speaker {VOICES[engine]} not in model")
        if self._tts.sample_rate != TTS_RATE:
            raise RuntimeError(f"unexpected TTS rate {self._tts.sample_rate}")
        self.voice = engine
        for _ in self.speak("你好。"):
            pass

    def unload(self) -> None:
        self.unload_voice()
        self.asr = self.mt = self.tok = self._mask = None
        self.mx.clear_cache()

    def trim(self) -> None:
        self._check_thread()
        self.mx.clear_cache()

    def unload_voice(self) -> None:
        self._check_thread()
        if self.voice == "meijia" or self.voice in NATURAL:
            self._tts.close()
        self._tts, self.voice = None, None
        self.mx.clear_cache()

    def speak(self, text: str) -> Iterator[bytes]:
        """Yields 24 kHz mono PCM16LE. Only ever call with a final caption."""
        self._check_thread()
        if self.voice == "meijia":
            try:
                yield from pcm16(trim_silence(self._tts.stream(text)))
            except Exception:
                self.unload_voice()
                raise
            return
        if self.voice in NATURAL:
            yield from pcm16(trim_silence(self._tts.stream(self.taiwan.to_simplified(text)), max_pause=0.16))
            return
        if self.voice == "qwen":
            chunks = self._tts.generate_custom_voice(
                text=text, speaker=VOICES["qwen"], language="Chinese", stream=True,
                # Reduce pace and timbre variance for the optional generative voice.
                # This is a style hint, not a guarantee of accent.
                instruct="請用台灣華語快速播報，語速很快，一口氣說完。", temperature=0.5,
                streaming_interval=0.32, max_tokens=int(40 + 6 * len(text)))
        else:
            simple = self.taiwan.to_simplified(text)
            pieces = "\n".join(p for p in re.split(r"(?<=[。！？；])", simple) if p.strip())
            # Shorten predicted phoneme durations on long lines, without resampling.
            speed = 1.25 if len(simple) >= 25 else 1.15 if len(simple) >= 18 else 1.0
            chunks = self._tts.generate(text=pieces, voice=VOICES["kokoro"], lang_code="z", speed=speed)
        samples = (np.asarray(p.audio.astype(self.mx.float32)).reshape(-1) for p in chunks)
        yield from pcm16(trim_silence(samples, max_pause=0.16 if self.voice == "qwen" else 0.35))

    def names(self) -> dict[str, str]:
        """What is in use, for `ytt status`."""
        m = json.loads((Path(__file__).parent.parent / "config/models.json").read_text(encoding="utf-8"))["models"]
        return {k: m[d]["id"].split("/")[-1] for k, d in
                (("asr", self.asr_dir), ("mt", self.mt_dir), ("taiwan_f / taiwan_m", "tts_base"))}

    def memory(self) -> dict[str, int]:
        mx = self.mx
        return {"active": mx.get_active_memory(), "cache": mx.get_cache_memory(), "peak": mx.get_peak_memory()}


def pcm16(chunks) -> Iterator[bytes]:
    for audio in chunks:
        if audio.size:
            yield (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()


def trim_silence(chunks, rate: int = 24000, level: float = 0.008, max_pause: float = 0.35) -> Iterator[np.ndarray]:
    """Kokoro puts 0.4 s before and 1.1 s after every sentence, a third of its running time.
    Keeps 50 ms before, 120 ms after, and caps internal pauses (default 350 ms)."""
    step, before, after, pause = rate // 100, rate // 20, rate * 12 // 100, round(rate * max_pause)
    held, started = np.zeros(0, np.float32), False       # silence whose fate is not known yet
    for chunk in chunks:
        data = np.concatenate([held, chunk])
        n = len(data) // step
        loud = np.flatnonzero(np.sqrt(np.mean(data[:n * step].reshape(n, step) ** 2, axis=1)) > level) if n else []
        if not len(loud):
            held = data
            continue
        done = 0
        for run in np.split(loud, np.flatnonzero(np.diff(loud) * step > pause) + 1):
            first, last = int(run[0]) * step, (int(run[-1]) + 1) * step
            yield data[first - min(first - done, pause if started else before):last]
            done, started = last, True
        held = data[done:]
    if started:
        yield held[:after]


def drop_glosses(out: str, source: str) -> str:
    """The model sometimes explains itself in brackets, e.g. pinyin. Keep only brackets the speaker's text has."""
    if re.search(r"[(（]", source):
        return out
    return re.sub(r"\s*[(（][^)）]*(?:[)）]|$)", "", out)


def timed(fn, *args):
    t = time.monotonic()
    out = fn(*args)
    return out, time.monotonic() - t
