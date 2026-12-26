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
from .phrases import Phraser
from .taiwan import RejectedText, Taiwan, is_han
from .tts_norm import normalize_for_tts

GIB = 1024**3
STYLE = "Use concise spoken Taiwan Mandarin (台灣繁體中文口語), with Taiwanese vocabulary. "
MAX_PREFIXES = 3             # one per viewer
PREPARE_STEP = 96            # tokens, about 0.1 s
MLX_LIMIT = 14 * GIB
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


def digits(text: str, *, small: bool = False) -> str:
    """'one thousand two hundred' -> '1,200'. The 4-bit translator misreads spelled-out
    English numbers from one hundred up; digits come through intact."""
    def value(m: re.Match) -> str:
        words = [w for w in re.split(r"[\s-]+", m.group().lower()) if w != "and"]
        if not small and not any(w in _SCALES for w in words):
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

    text = _SPOKEN.sub(value, text)
    if small:
        # Standalone "one" is often a pronoun ("the new one").
        text = re.sub(r"\b(?!one\b)(?:" + "|".join(_UNITS) + r")\b", lambda m: str(_UNITS[m[0].lower()]), text, flags=re.I)
    return text


def looks_hallucinated(text: str, seconds: float) -> bool:
    """Repeated n-grams, or more text than anyone can say in the time (H5)."""
    units = text.split() if len(text.split()) > 3 else list(text)
    for n in range(1, 7):
        for i in range(len(units) - 4 * n + 1):
            gram = units[i:i + n]
            if all(units[i + k * n:i + (k + 1) * n] == gram for k in range(1, 4)) and "".join(gram).strip():
                return True
    return len(text) > 40 * max(seconds, 0.5)


class Prefix:
    """The translator's state after everything it has read and written for one viewer. The next prompt starts
    with the same words, so only what is new has to be read."""

    def __init__(self, model):
        from mlx_lm.models.cache import make_prompt_cache

        self.model, self._make = model, make_prompt_cache
        self.cache, self.ids = make_prompt_cache(model), []

    def keep(self, ids: list[int]) -> list[int]:
        """Goes back to where `ids` begins to differ. Returns the part still to be read, never nothing."""
        n = 0
        while n < min(len(self.ids), len(ids) - 1) and self.ids[n] == ids[n]:
            n += 1
        extra = self.cache[0].offset - n
        if extra and all(c.is_trimmable() for c in self.cache):
            for c in self.cache:
                c.trim(extra)
        elif extra:                              # longer than the model's sliding window: read it again
            self.cache, n = self._make(self.model), 0
        self.ids = ids[:n]
        return ids[n:]

    def note(self, ids: list[int]) -> None:
        """`ids` were read or written. The library may be one token further; `keep` takes that back."""
        self.ids = (self.ids + ids)[:self.cache[0].offset]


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
        self._prefixes: dict[object, Prefix] = {}
        end = self.tok.convert_tokens_to_ids("<end_of_turn>")
        if end not in self.tok.eos_token_ids:
            self.tok.add_eos_token(end)
        ids = self._prompt("Hello.", "en")
        if not isinstance(ids[0], int):
            raise RuntimeError("chat template did not return token ids")
        text = self.tok.decode(ids)
        if STYLE.strip() not in text or "(zh-TW)" not in text or text.count("<bos>") != 1:
            raise RuntimeError("unexpected TranslateGemma template")
        self.recognize(np.zeros(8000, np.float32), "en")  # compile kernels
        self.translate("Hello.", "en")
        import jieba

        jieba.initialize()                       # a second of reading its dictionary; not in mid-sentence

    def _output_mask(self):
        """Bias that forbids tokens which can never be part of Taiwan Chinese output:
        simplified-only characters, letters that are neither Han nor ASCII, runs of blanks. The
        quantised model otherwise occasionally switches language mid-sentence."""
        size = self.mt.args.text_config["vocab_size"] if hasattr(self.mt.args, "text_config") else None
        words = self.tok.batch_decode([[i] for i in range(len(self.tok))])
        size = max(size or 0, len(words))
        bias = np.zeros(size, np.float32)
        for i, w in enumerate(words):
            if (len(w) > 1 and w.isspace()) or any((c in self.taiwan.simplified_only) or (ord(c) > 127 and c.isalpha() and not is_han(c))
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

    def _prompt(self, text: str, source: str, context=(), hint: str = "") -> list[int]:
        """`context`: earlier (original, translation) pairs. They become earlier turns of the same
        conversation, so pronouns, subjects and wording carry over."""
        messages = []
        for original, zh in (*context, (text, None)):
            original = clean_source(original)
            messages.append({"role": "user", "content": [
                {"type": "text", "source_lang_code": source, "target_lang_code": "zh-TW",
                 "text": digits(original) if source == "en" else original}]})
            if zh is not None:
                messages.append({"role": "assistant", "content": zh})
        prompt = self.tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        # Modify the instruction, never the delimited source text. The template
        # already contains BOS, so encoding must not insert a second one.
        prompt = re.sub(r"(cultural sensitivities\.\n)(?=Produce only the )", lambda m: m[1] + STYLE, prompt)
        if hint:
            prompt = prompt.replace(STYLE, STYLE + hint, 1)
        return self.tok.encode(prompt, add_special_tokens=False)

    def _prefix(self, who) -> Prefix:
        p = self._prefixes.pop(who, None) or Prefix(self.mt)
        self._prefixes[who] = p                  # most recent last
        while len(self._prefixes) > MAX_PREFIXES:
            del self._prefixes[next(iter(self._prefixes))]
        return p

    def prepare(self, source: str, context=(), who=None) -> Iterator[None]:
        """Reads everything of the next prompt that is known before the speaker has said anything.
        Pauses after every step so that a voice can go on in between; may be abandoned at any of them."""
        self._check_thread()
        if source == "zh":
            return
        ids, other = self._prompt("A", source, context), self._prompt("一", source, context)
        same = next((i for i, (a, b) in enumerate(zip(ids, other)) if a != b), 0)
        prefix = self._prefix(who)
        todo = prefix.keep(ids[:same + 1])[:-1]
        while todo:
            step, todo = todo[:PREPARE_STEP], todo[PREPARE_STEP:]
            self.mt(self.mx.array(step)[None], cache=prefix.cache)
            self.mx.eval([c.state for c in prefix.cache])
            prefix.note(step)
            yield

    def translating(self, text: str, source: str, context=(), who=None, hint: str = "") -> Iterator[str]:
        """The translation in pieces, as the model writes it. Give all of it to `finish`."""
        self._check_thread()
        text = clean_source(text)
        if not text:
            raise RejectedText("empty")
        if source == "zh":
            yield text
            return
        ids, prefix = self._prompt(text, source, context, hint), self._prefix(who)
        read, written, reason = prefix.keep(ids), [], None
        stream = self._stream(self.mt, self.tok, prompt=read, prompt_cache=prefix.cache,
                              max_tokens=max(64, min(320, 3 * len(text))), sampler=self._greedy,
                              logits_processors=[self._constrain])
        try:
            for r in stream:
                if not r.finish_reason:
                    written.append(int(r.token))
                reason = r.finish_reason or reason
                if r.text:
                    yield r.text
        finally:
            stream.close()
            prefix.note(read + written)
        if reason != "stop":
            raise RejectedText("truncated")

    def finish(self, raw: str, text: str) -> str:
        """Raises RejectedText when this is no trustworthy Taiwan Chinese."""
        return self.taiwan.to_taiwan(drop_glosses(raw, text))

    def translate(self, text: str, source: str, context=(), who=None, hint: str = "") -> str:
        return self.finish("".join(self.translating(text, source, context, who, hint)), text)

    def phraser(self) -> Phraser:
        """Between words only for the natural voices, which go on in the same breath."""
        import jieba

        def words(t: str) -> list[str]:
            simple, at, out = self.taiwan.to_simplified(t), 0, []
            if len(simple) != len(t):
                return [t]
            for w in jieba.cut(simple):          # its dictionary is Simplified
                out.append(t[at:at + len(w)])
                at += len(w)
            return out

        terms = self.taiwan.apply_terms
        return Phraser(words if self.voice in NATURAL else None, lambda a, b: terms(a + b) == terms(a) + terms(b))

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
        self._prefixes = {}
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

    def speak(self, text) -> Iterator[bytes]:
        """Yields 24 kHz mono PCM16LE. `text`: final Taiwan Chinese, or an iterator of its phrases that gives
        None while the next one is not known yet; b"" is yielded then."""
        self._check_thread()
        phrases = iter([text]) if isinstance(text, str) else text
        # Figures written out for the voice. Captions were sent before this and keep their digits.
        phrases = (p and normalize_for_tts(p) for p in phrases)
        if self.voice == "meijia":
            try:
                yield from pcm16(trim_silence(each(self._tts.stream, phrases)))
            except Exception:
                self.unload_voice()
                raise
            return
        simple = (p and self.taiwan.to_simplified(p) for p in phrases)
        if self.voice in NATURAL:
            yield from pcm16(trim_silence(self._tts.stream(simple), max_pause=0.16))
        elif self.voice == "qwen":
            yield from pcm16(trim_silence(self._vivian(phrases), max_pause=0.16))
        else:
            yield from pcm16(trim_silence(each(self._kokoro, simple)))

    def _samples(self, chunks) -> Iterator[np.ndarray]:
        return (np.asarray(p.audio.astype(self.mx.float32)).reshape(-1) for p in chunks)

    def _vivian(self, phrases) -> Iterator[np.ndarray]:
        """Would sound different in every phrase, so it waits for the whole sentence."""
        text = ""
        for p in phrases:
            if p is None:
                yield NOTHING
            text += p or ""
        yield from self._samples(self._tts.generate_custom_voice(
            text=text, speaker=VOICES["qwen"], language="Chinese", stream=True,
            # Reduce pace and timbre variance for the optional generative voice.
            # This is a style hint, not a guarantee of accent.
            instruct="請用台灣華語快速播報，語速很快，一口氣說完。", temperature=0.5,
            streaming_interval=0.32, max_tokens=int(40 + 6 * len(text))))

    def _kokoro(self, simple: str) -> Iterator[np.ndarray]:
        pieces = "\n".join(p for p in re.split(r"(?<=[。！？；])", simple) if p.strip())
        # Shorten predicted phoneme durations on long lines, without resampling.
        speed = 1.25 if len(simple) >= 25 else 1.15 if len(simple) >= 18 else 1.0
        return self._samples(self._tts.generate(text=pieces, voice=VOICES["kokoro"], lang_code="z", speed=speed))

    def names(self) -> dict[str, str]:
        """What is in use, for `ytt status`."""
        m = json.loads((Path(__file__).parent.parent / "config/models.json").read_text(encoding="utf-8"))["models"]
        return {k: m[d]["id"].split("/")[-1] for k, d in
                (("asr", self.asr_dir), ("mt", self.mt_dir), ("taiwan_f / taiwan_m", "tts_base"))}

    def memory(self) -> dict[str, int]:
        mx = self.mx
        return {"active": mx.get_active_memory(), "cache": mx.get_cache_memory(), "peak": mx.get_peak_memory()}


NOTHING = np.zeros(0, np.float32)     # from a voice: it needs more text first


def each(voice, phrases) -> Iterator[np.ndarray]:
    for p in phrases:
        if p is None:
            yield NOTHING
        elif any(c.isalnum() for c in p):
            yield from (a for a in voice(p) if a.size)


def pcm16(chunks) -> Iterator[bytes]:
    """b"" for NOTHING: the caller may do something else before it asks again."""
    for audio in chunks:
        yield (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()


def trim_silence(chunks, rate: int = 24000, level: float = 0.008, max_pause: float = 0.35) -> Iterator[np.ndarray]:
    """Kokoro puts 0.4 s before and 1.1 s after every sentence, a third of its running time.
    Keeps 50 ms before, 120 ms after, and caps internal pauses (default 350 ms)."""
    step, before, after, pause = rate // 100, rate // 20, rate * 12 // 100, round(rate * max_pause)
    held, started = np.zeros(0, np.float32), False       # silence whose fate is not known yet
    for chunk in chunks:
        if not chunk.size:
            yield chunk
            continue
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
    if started and len(held):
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
