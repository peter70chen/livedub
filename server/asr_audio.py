"""Audio that comes to /v1/audio/transcriptions, made into what the recogniser hears: float32 mono 16 kHz.
No MLX and no HTTP here. It comes from the internet, so ffmpeg only ever sees a container known by its first
bytes, is told which one that is, and may open nothing but what it was given."""
from __future__ import annotations

import asyncio
import math
import struct
import tempfile
from pathlib import Path

import numpy as np

from .engine import LANGUAGES
from .theater import find_tool, run

RATE = 16000
MAX_SECONDS = 300
RATES = range(1000, 384_001)
MAX_CHANNELS = 32
SILENT = 1e-3                    # peak, -60 dBFS: nothing to hear, and the recogniser would make something up
CHUNK, SEARCH = 30 * RATE, 5 * RATE
FFMPEG_SECONDS = 60.0
MAX_ASR_REQUESTS, MAX_ASR_GUEST_REQUESTS = 4, 2  # waiting or being heard; guests leave room for the owner


class AudioError(ValueError):
    """str(exc) is the error code sent to the client."""


class AsrRefused(Exception):
    """str(exc) is the error code of a transcription that was not made; `status` goes with it over HTTP.
    Here and not in worker.py: that runs as __main__, and importing it again would make a second class."""

    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.status = status


def language_of(value: object) -> tuple[str, bool]:
    """'zh-TW' -> ('zh', True): what to tell the recogniser, and whether Chinese is to be Traditional."""
    tag = str(value or "").strip().lower().replace("_", "-")
    if tag in ("", "auto"):
        return "auto", True
    base = tag.split("-")[0]
    if base not in LANGUAGES:
        raise AudioError("unsupported_language")
    return base, not tag.startswith(("zh-cn", "zh-hans"))


def audible(pcm: np.ndarray) -> bool:
    return bool(pcm.size) and float(np.abs(pcm).max()) >= SILENT


def split(pcm: np.ndarray) -> list[np.ndarray]:
    """Pieces of at most 30 s, cut at the quietest 20 ms of the last 5 s of each."""
    out, window = [], RATE // 50
    while len(pcm) > CHUNK:
        tail = pcm[CHUNK - SEARCH:CHUNK]
        power = np.mean(tail[:len(tail) // window * window].reshape(-1, window) ** 2, axis=1)
        cut = CHUNK - SEARCH + int(power.argmin()) * window + window // 2
        out.append(pcm[:cut])
        pcm = pcm[cut:]
    return [*out, pcm]


def resample(x: np.ndarray, rate: int) -> np.ndarray:
    """By way of the spectrum, which also removes what 16 kHz cannot hold."""
    if rate == RATE or not x.size:
        return x
    n = round(len(x) * RATE / rate)
    step = rate // math.gcd(rate, RATE)
    size = -(-(len(x) + rate // 10) // step) * step          # whole samples on both sides, and room for the ends
    wanted = size * RATE // rate
    spectrum = np.fft.rfft(x, size)[:wanted // 2 + 1]
    return (np.fft.irfft(spectrum, wanted)[:n] * (wanted / size)).astype(np.float32)


def _mono(data: bytes, floating: bool, width: int, rate: int, channels: int) -> np.ndarray:
    if rate not in RATES or not 1 <= channels <= MAX_CHANNELS:
        raise AudioError("bad_audio")
    frames = len(data) // (width * channels)
    if frames > MAX_SECONDS * rate:                          # before any of it is converted
        raise AudioError("audio_too_long")
    data = data[:frames * width * channels]
    if floating:
        x = np.frombuffer(data, f"<f{width}").astype(np.float32)
    elif width == 1:
        x = (np.frombuffer(data, np.uint8).astype(np.float32) - 128) / 128
    elif width == 3:
        wide = np.zeros((len(data) // 3, 4), np.uint8)
        wide[:, 1:] = np.frombuffer(data, np.uint8).reshape(-1, 3)
        x = wide.view("<i4").reshape(-1).astype(np.float32) / 2**31
    else:
        x = np.frombuffer(data, f"<i{width}").astype(np.float32) / 2**(8 * width - 1)
    if not np.isfinite(x).all():
        raise AudioError("bad_audio")
    x = np.clip(x, -1, 1).reshape(-1, channels).mean(axis=1, dtype=np.float32)
    return np.clip(resample(x, rate), -1, 1)


def _wav(data: bytes) -> np.ndarray:
    fmt, at = None, 12
    while at + 8 <= len(data):
        name, size = data[at:at + 4], int.from_bytes(data[at + 4:at + 8], "little")
        body = data[at + 8:at + 8 + size]
        if name == b"fmt " and len(body) >= 16:
            tag, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", body)
            if tag == 0xFFFE and len(body) >= 26:            # "extensible": the real one is further on
                tag = int.from_bytes(body[24:26], "little")
            fmt = tag, channels, rate, bits
        elif name == b"data":
            # One written to a pipe does not know its length and claims the largest: take what is there.
            if fmt is None:
                break
            tag, channels, rate, bits = fmt
            if (tag, bits) not in ((1, 8), (1, 16), (1, 24), (1, 32), (3, 32)):
                raise AudioError("unsupported_audio")
            return _mono(body, tag == 3, bits // 8, rate, channels)
        at += 8 + size + (size & 1)
    raise AudioError("bad_audio")


def _container(data: bytes) -> tuple[str | None, bool]:
    """(ffmpeg's name for what this begins like, whether raw samples could not begin so by chance)."""
    for magic, name in ((b"OggS", "ogg"), (b"\x1aE\xdf\xa3", "matroska"), (b"fLaC", "flac"), (b"ID3", "mp3")):
        if data.startswith(magic):
            return name, True
    if data[4:8] == b"ftyp":
        return "mov", True
    if len(data) > 1 and data[0] == 0xFF:
        if data[1] & 0xF6 == 0xF0:
            return "aac", False
        if data[1] & 0xE0 == 0xE0 and data[1] & 0x06:
            return "mp3", False
    return None, False


async def _ffmpeg(data: bytes, container: str, root: Path) -> np.ndarray:
    ffmpeg = find_tool("ffmpeg", root)
    if not ffmpeg:
        raise AudioError("unsupported_audio")

    async def decode(source: str, protocol: str, given: bytes | None) -> np.ndarray:
        code, out, _ = await run(
            ffmpeg, "-nostdin", "-loglevel", "error", "-protocol_whitelist", protocol, "-f", container, "-i", source,
            "-map", "0:a:0", "-t", str(MAX_SECONDS + 1), "-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1",
            timeout=FFMPEG_SECONDS, data=given)
        if code:
            raise AudioError("bad_audio")
        return np.frombuffer(out[:len(out) // 4 * 4], "<f4").astype(np.float32)

    try:
        if container == "mov":                   # its index may be at the end, which a pipe cannot go back from
            with tempfile.NamedTemporaryFile(prefix="livedub-asr-") as f:       # readable by us only, then gone
                await asyncio.to_thread(lambda: (f.write(data), f.flush()))
                pcm = await decode(f.name, "file", None)
        else:
            pcm = await decode("pipe:0", "pipe", data)
    except (OSError, asyncio.TimeoutError):
        raise AudioError("bad_audio") from None
    if len(pcm) > MAX_SECONDS * RATE:
        raise AudioError("audio_too_long")
    if not np.isfinite(pcm).all():
        raise AudioError("bad_audio")
    return np.clip(pcm, -1, 1)


async def decode(data: bytes, root: Path, kind: str | None = None, rate: int | None = None,
                 channels: int = 1) -> np.ndarray:
    """`kind`: None (find out), 'wav', 'pcm_s16le' or 'pcm_f32le'. A WAV file says itself what it is."""
    if not data:
        raise AudioError("empty_audio")
    container, certain = _container(data)
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        pcm = await asyncio.to_thread(_wav, data)
    elif kind == "wav":
        raise AudioError("bad_audio")
    elif kind is None and container and (certain or rate is None):
        pcm = await _ffmpeg(data, container, root)
    elif kind or rate is not None:
        floating, width = kind == "pcm_f32le", 4 if kind == "pcm_f32le" else 2
        if len(data) % (width * max(1, channels)):
            raise AudioError("bad_audio")
        pcm = await asyncio.to_thread(_mono, data, floating, width, RATE if rate is None else rate, channels)
    else:
        raise AudioError("unsupported_audio")
    if not pcm.size:
        raise AudioError("empty_audio")
    if not audible(pcm):
        raise AudioError("silent_audio")
    return pcm
