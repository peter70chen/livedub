"""Optional source-language creator tracks. Accept one complete, bounded WebVTT track."""
from __future__ import annotations

import asyncio
import html
import re
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

from .engine import clean_source

MAX_BYTES = 2 << 20
SDH = re.compile(r"(?:\[[^\]]*\]|\([^)]*\)|（[^）]*）|【[^】]*】|[♪♫\s])+")
MAX_GAP = 120
MAX_TEXT = 500
STAMP = r"(?:\d{2,3}:)?[0-5]\d:[0-5]\d\.\d{3}"


class Line(NamedTuple):
    start: float
    end: float
    text: str


def creator_url(info, source):
    tracks = info.get("subtitles")
    if not source or not isinstance(tracks, dict):
        return None
    automatic = info.get("automatic_captions")
    auto_urls = {t.get("url") for group in automatic.values() if isinstance(group, list)
                 for t in group if isinstance(t, dict) and isinstance(t.get("url"), str)} if isinstance(automatic, dict) else set()
    for lang in sorted(tracks, key=lambda k: k != source):
        if not re.fullmatch(rf"{source}(?:-[a-zA-Z]{{2,4}})?", lang) or not isinstance(tracks[lang], list):
            continue
        for track in tracks[lang]:
            if (not isinstance(track, dict) or track.get("ext") != "vtt" or track.get("is_auto_generated")
                    or track.get("is_auto") or track.get("kind") == "asr"):
                continue
            url = track.get("url")
            if not isinstance(url, str) or url in auto_urls or re.search(r"auto.generated|automatic|\bASR\b", str(track.get("name")), re.I):
                continue
            u = urlsplit(url)
            q = parse_qs(u.query, keep_blank_values=True)
            if (u.scheme == "https" and u.netloc in {"www.youtube.com", "youtube.com", "m.youtube.com"}
                    and u.path == "/api/timedtext" and "tlang" not in q and "asr" not in q.get("kind", [])
                    and all(code.split("-")[0] == source for code in q.get("lang", []))):
                return url
    return None


def _seconds(stamp):
    h, m, s = ("0:" + stamp).split(":")[-3:]
    return int(h) * 3600 + int(m) * 60 + float(s)


def parse_vtt(raw: bytes, duration: float) -> list[Line]:
    blocks = re.split(r"\n[ \t]*\n+", raw.decode("utf-8-sig").replace("\r\n", "\n").strip())
    if not blocks or not re.match(r"WEBVTT(?:\s|$)", blocks[0]) or "-->" in blocks[0]:
        raise ValueError("header")
    lines = []
    for block in blocks[1:]:
        if re.match(r"NOTE(?:\s|$)", block):
            continue
        rows = block.splitlines()
        if rows and "-->" not in rows[0]:
            rows.pop(0)  # optional identifier
        if len(rows) < 2 or not (match := re.fullmatch(rf"({STAMP})\s+-->\s+({STAMP})(?:\s+.*)?", rows[0])):
            raise ValueError("timing")
        start, end = map(_seconds, match.groups())
        body = " ".join(rows[1:])
        if len(body) > 4096:
            raise ValueError("oversize cue")
        text = clean_source(html.unescape(re.sub(r"<[^<>]*>", "", body)))
        if (end <= start or end > duration + 1 or end - start > 30 or (lines and start < lines[-1].end)
                or "-->" in body or not text or len(text) > MAX_TEXT):
            raise ValueError("invalid cue")
        lines.append(Line(start, end, text))
    if not lines:
        raise ValueError("empty")
    # Validate the original timeline first. Only speech can justify skipping ASR.
    speech = [line for line in lines if any(c.isalnum() for c in line.text) and not SDH.fullmatch(line.text)]
    if not speech or speech[0].start > MAX_GAP or duration - speech[-1].end > min(duration * 0.15, MAX_GAP):
        return []
    if sum(line.end - line.start for line in speech) < duration * 0.25:
        return []
    if any(b.start - a.end > MAX_GAP for a, b in zip(speech, speech[1:])):
        return []
    return speech


async def download(url: str) -> bytes:
    import aiohttp
    from yarl import URL

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as client:
        async with client.get(URL(url, encoded=True), allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("unavailable")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise ValueError("oversize")
            return bytes(data)


async def load(info, source, duration):
    if not info.get("subtitles"):
        return []
    import aiohttp

    try:
        if duration > 0 and (url := creator_url(info, source)):
            return parse_vtt(await download(url), duration)
    except (ValueError, OSError, asyncio.TimeoutError, aiohttp.ClientError):
        pass
    return []
