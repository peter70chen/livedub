"""Theater: a YouTube video translated ahead of the picture, so that caption and voice start with the speaker.

A job reads the sound from where the viewer is, faster than it is played, and stops AHEAD seconds further on.
Nothing beyond that is computed: a viewer who jumps costs nothing for what they skipped. All model work goes
through Worker.background, so live captions always come first."""
from __future__ import annotations

import asyncio
import bisect
import io
import json
import os
import re
import shutil
import signal
import stat
import time
import wave
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import numpy as np

from . import numcheck, subtitles
from .captions import MERGE_GAP, _END, _TERMINAL, join, split_tail
from .engine import LANGUAGES, looks_hallucinated
from .install import write_private
from .taiwan import RejectedText
from .topic import Topic
from .vad import RATE, Segmenter, Tuning

AHEAD, VOICE_AHEAD = 30.0, 25.0      # seconds prepared in front of the viewer
SEEK_BUFFER = 4.0                    # seconds of context before a jump and coverage after it
TAIWAN_VOICES = ("taiwan_f", "taiwan_m")
READY = 6.0                          # this much translated, and playback may begin
READ = 2.0                           # seconds of sound per step
LONGEST = 14.0                       # an unfinished sentence is not held any longer
MAX_RATE = 1.22                      # a translation longer than its original is spoken this much faster at most
CONTEXT = 3
RETRY, RETRY_MOST = 1.0, 10.0        # seconds before the sound is asked for again after the connection broke
# YouTube refuses yt-dlp's usual clients from some addresses ("Sign in to confirm you're not a bot"). These two still
# answer without an account; with all of them listed, whatever each one gives is put together.
CLIENTS = ("--extractor-args", "youtube:player_client=default,web_embedded,mweb")
# Where an address is still refused, the cookies of an account may help. Only used if the file is there.
COOKIE_FILE = "~/.config/livedub/youtube-cookies.txt"
BREAKS, SHORT = 5, 2                 # that often at the same place; a video whose sound simply ends earlier
REFRESH = (2, 4)                     # these attempts ask YouTube for new addresses first
# Nothing may wait for ever. Each limit is shorter than the one around it: ffmpeg gives up on a silent connection, then
# we give up on ffmpeg, then the watchdog gives up on the reader.
SOCKET, SILENT = 8.0, 15.0           # seconds
STALL, SLOW_STALL, WATCH = 45.0, 180.0, 1.0      # the reader without progress; while it waits for YouTube or the models
NO_MEMORY = 90.0                     # the models have no room for that long: said instead of waited for
PARK = 30.0                          # a decoder nobody has read from for that long is closed; it holds a connection
CATCH_UP = 4.0                       # a viewer this little ahead of the reader is not worth a new decoder
GRACE, REAP = 0.3, 2.0               # seconds a program has to end by itself, and to be gone once it is killed
VOICE_WARMUP = 15                    # seconds of advancing playback before measuring sustained pressure
RECOVERY_DWELL = 15                  # wall seconds of sustainable lead before trying the selected voice again
VOICE_RATE = 24000
MAKING, REST = 0.4, 0.35             # seconds of work per second of voice, at best; the page starts no voice with less left
TUNING = Tuning(end_silence=0.32, soft_cap=6.0, hard_cap=10.0, soft_gap=0.2)     # there is time for whole sentences
WATCHING, GUEST_IDLE, PREFETCH = 15.0, 180.0, 120.0
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com",
         "www.youtube-nocookie.com"}


class TheaterError(Exception):
    """str(exc) is a code for the client."""


class Interrupted(Exception):
    """The sound stopped before its end. What is missing must be read again."""


def video_id(text: str) -> str | None:
    """From whatever the share sheet gives, which may be a sentence with a link in it. Only the id is kept, so
    nothing a client sends ever becomes an address or an argument."""
    for word in re.findall(r"(?:https?://)?[\w.-]+\.(?:com|be)/[^\s<>\"']*", text[:4096]):
        u = urlsplit(word if "://" in word else "https://" + word)
        host, parts = (u.hostname or "").lower(), [p for p in u.path.split("/") if p]
        found = ""
        if host == "youtu.be" and parts:
            found = parts[0]
        elif host in HOSTS and parts:
            found = (parse_qs(u.query).get("v") or [""])[0] if parts[0] == "watch" else \
                parts[1] if parts[0] in ("shorts", "live", "embed", "v") and len(parts) > 1 else ""
        if VIDEO_ID.fullmatch(found):
            return found
    return None


# -- what has been prepared ---------------------------------------------------
@dataclass(slots=True)
class Cue:
    id: int
    start: float
    end: float
    src: str
    zh: str
    rev: int
    seconds: float = 0.0         # length of its voice before fitting; 0: none
    tries: int = 0
    caption_only: bool = False
    audio_voice: str = ""        # actual synthesizer, absent in legacy checkpoints
    fallback: bool = False       # temporary audio must not survive a manual override or reopen


class Timeline:
    """Cues in order of time, and which parts of the video have been read. Times are seconds of the video."""

    def __init__(self):
        self.cues: list[Cue] = []
        self.covered: list[tuple[float, float]] = []
        self.rev = 0

    def cover(self, a: float, b: float) -> None:
        if b <= a:
            return
        out = []
        for x, y in self.covered:
            if y < a - 0.01 or x > b + 0.01:
                out.append((x, y))
            else:
                a, b = min(a, x), max(b, y)
        self.covered = sorted([*out, (a, b)])

    def gap(self, t: float) -> float:
        """The first moment from `t` on that has not been read."""
        for a, b in self.covered:
            if a <= t + 0.01 and t < b:
                return b
        return t

    def limit(self, t: float) -> float:
        """Where the next part begins that has been read already."""
        return min((a for a, _ in self.covered if a > t + 0.01), default=float("inf"))

    def add(self, start: float, end: float, src: str, zh: str) -> Cue:
        self.rev += 1
        c = Cue(self.rev, round(start, 3), round(max(end, start + 0.4), 3), src, zh, self.rev)
        bisect.insort(self.cues, c, key=lambda x: x.start)
        return c

    def voiced(self, c: Cue, seconds: float) -> None:
        self.rev += 1
        c.seconds, c.rev = seconds, self.rev
        if not seconds:
            c.audio_voice = ""

    def by_id(self, id: int) -> Cue | None:
        return next((c for c in self.cues if c.id == id), None)

    def rate(self, c: Cue) -> float:
        """How much faster this voice is played so that it is over when the next one begins."""
        i = self.cues.index(c)
        room = (self.cues[i + 1].start if i + 1 < len(self.cues) else float("inf")) - c.start
        return round(min(MAX_RATE, max(1.0, c.seconds / max(room, 0.1))), 3)

    def payload(self, c: Cue) -> dict:
        return {"id": c.id, "start": c.start, "end": c.end, "src": c.src, "zh": c.zh, "voice": c.seconds > 0,
                "audio_voice": c.audio_voice, "fallback": c.fallback, "audio_rev": c.rev}

    def since(self, rev: int, limit: int = 300) -> tuple[list[dict], int]:
        new = sorted((c for c in self.cues if c.rev > rev), key=lambda c: c.rev)[:limit]
        return [self.payload(c) for c in new], (new[-1].rev if new else rev)

    def vtt(self) -> str:
        def at(t: float) -> str:
            ms = round(t * 1000)
            return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02}.{ms % 1000:03}"

        def safe(s: str) -> str:
            return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", " ")
        return "WEBVTT\n\n" + "".join(f"{c.id}\n{at(c.start)} --> {at(c.end)}\n{safe(c.zh)}\n{safe(c.src)}\n\n" for c in self.cues)


def sentences(text: str, source: str) -> list[str]:
    """Whole sentences, very short ones together with the next."""
    least, out, at = (8 if source in ("ja", "zh", "ko") else 24), [], 0
    for m in _END.finditer(text):
        if m.end() - at >= least:
            out.append(text[at:m.end()].strip())
            at = m.end()
    if rest := text[at:].strip():
        if out and len(rest) < least:
            out[-1] = f"{out[-1]}{'' if source in ('ja', 'zh') else ' '}{rest}"
        else:
            out.append(rest)
    return out


def creator_sentences(lines: list[subtitles.Line], source: str) -> list[subtitles.Line]:
    """Join adjacent fragments at original cue boundaries, before the reader seeks by end time."""
    out = []
    for line in lines:
        if out:
            prev = out[-1]
            if (line.start - prev.end <= MERGE_GAP and line.end - prev.start <= LONGEST
                    and not _TERMINAL.search(prev.text)):
                text = join(prev.text, line.text, source)
                if len(text) <= subtitles.MAX_TEXT:
                    out[-1] = subtitles.Line(prev.start, line.end, text)
                    continue
        out.append(line)
    return out


def spread(parts: list[str], start: float, end: float) -> list[tuple[float, float]]:
    """When each part was said, by its share of the letters."""
    total, at, out = sum(map(len, parts)) or 1, start, []
    for p in parts:
        to = at + (end - start) * len(p) / total
        out.append((at, to))
        at = to
    return out


# -- where picture and sound come from ----------------------------------------
def find_tool(name: str, root: Path) -> str | None:
    for folder in (root / ".venv/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if os.access(folder / name, os.X_OK):
            return str(folder / name)
    return shutil.which(name)


def missing_tools(root: Path) -> list[str]:
    return [t for t in ("yt-dlp", "ffmpeg") if not find_tool(t, root)]


def _yt_dlp_cookie_args() -> list[str]:
    """For every call of yt-dlp. LIVEDUB_YT_COOKIES names a file in place of COOKIE_FILE. A browser is read only when
    LIVEDUB_YT_COOKIES_BROWSER names it and there is no file: macOS may then ask for the Keychain. Looked up each
    time, so that new cookies need no restart."""
    try:
        path = os.path.expanduser(os.environ.get("LIVEDUB_YT_COOKIES") or COOKIE_FILE)
        info = os.stat(path)
        if stat.S_ISREG(info.st_mode) and info.st_size > 0:
            return ["--cookies", path]
    except (OSError, ValueError):
        pass
    browser = os.environ.get("LIVEDUB_YT_COOKIES_BROWSER", "").strip()
    return ["--cookies-from-browser", browser] if browser else []


_children: set = set()               # yt-dlp and ffmpeg, each with a process group of its own


async def spawn(*args: str, **options):
    async def begin():
        p = await asyncio.create_subprocess_exec(*args, start_new_session=True, **options)
        _children.add(p)
        return p
    starting = asyncio.ensure_future(begin())
    try:
        return await asyncio.shield(starting)
    except asyncio.CancelledError:               # asyncio would end the program, but not what that has started already
        for p in await asyncio.gather(starting, return_exceptions=True):
            if not isinstance(p, BaseException):
                await finish(p)
        raise


def kill(p, how: int = signal.SIGKILL) -> None:
    """With everything it has started: yt-dlp runs ffmpeg."""
    with suppress(ProcessLookupError, PermissionError):      # it has just ended
        os.killpg(p.pid, how)


def kill_children() -> None:
    """Before a sudden exit. They would go on without us."""
    for p in list(_children):
        kill(p)


async def _gone(p, seconds: float) -> bool:
    """Has it ended, and has the system been told that we know? Not Process.wait(): that also waits until the pipes
    are closed, which never happens while a StreamReader is full and has stopped reading (a decoder that is far enough
    ahead). `returncode` is set when the process has been reaped, whatever the pipes do."""
    end = time.monotonic() + seconds
    while p.returncode is None and time.monotonic() < end:
        await asyncio.sleep(0.005)
    return p.returncode is not None


async def _end(p) -> None:
    pipes = getattr(p, "_transport", None)       # Process offers no way to close a pipe that is read from
    for fd in (0, 1, 2):
        if pipes and (pipe := pipes.get_pipe_transport(fd)):
            pipe.close()
    if p.returncode is None:
        kill(p, signal.SIGTERM)
        await _gone(p, GRACE)
        kill(p)                                  # also what the program has left behind in its group
        if not await _gone(p, REAP):
            return                               # stays in _children, for kill_children
    _children.discard(p)


_ending: set = set()


async def finish(p) -> None:
    """Ends and reaps it in bounded time, also if whoever asked for it is cancelled meanwhile."""
    task = asyncio.ensure_future(_end(p))
    _ending.add(task)
    task.add_done_callback(_ending.discard)
    await asyncio.shield(task)


async def run(*args: str, timeout: float, data: bytes | None = None) -> tuple[int, bytes, bytes]:
    env = {"HOME": os.environ.get("HOME", "/"), "LANG": "en_US.UTF-8",
           "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}      # yt-dlp looks for its JavaScript runtime
    p = await spawn(*args, stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
    try:
        out, err = await asyncio.wait_for(p.communicate(data), timeout)
        return p.returncode, out, err
    finally:
        await finish(p)                          # timed out or cancelled, if it is still there


def google_video(url: str) -> bool:
    u = urlsplit(url)
    return u.scheme == "https" and (u.hostname or "").endswith(".googlevideo.com")


def promised(url: str, name: str) -> float:
    """A number YouTube writes into its addresses: `dur`, the length of this sound; `expire`, when the address ends."""
    try:
        return float(parse_qs(urlsplit(url).query).get(name, ["0"])[0])
    except ValueError:
        return 0.0


def choose(info: dict, height: int) -> tuple[dict | None, dict | None]:
    """(picture with sound in one file, original sound alone). YouTube also offers machine-dubbed tracks;
    `language_preference` marks the original."""
    ok = [f for f in info.get("formats") or [] if f.get("protocol") == "https" and google_video(f.get("url") or "")
          and not str(f.get("format_id")).endswith("-drc")]          # the same with its loudness evened out
    first = lambda f: f.get("language_preference") or -1                                     # noqa: E731
    both = [f for f in ok if (f.get("vcodec") or "").startswith("avc1") and (f.get("acodec") or "none") != "none"
            and (f.get("height") or 0) <= height]
    sound = [f for f in ok if (f.get("vcodec") or "none") == "none" and (f.get("acodec") or "").startswith("mp4a")]
    return (max(both, key=lambda f: (first(f), f.get("height") or 0), default=None),
            max(sound, key=lambda f: (first(f), f.get("abr") or 0), default=None))


async def youtube_metadata(root: Path, video: str, timeout: float) -> bytes:
    """Use the same clients and failure codes in theater and in the standalone probe."""
    tool = find_tool("yt-dlp", root)
    if not tool:
        raise TheaterError("missing_yt_dlp")
    try:
        code, out, err = await run(tool, "-J", "--no-playlist", "--no-warnings", *CLIENTS, *_yt_dlp_cookie_args(), "--",
                                   f"https://www.youtube.com/watch?v={video}", timeout=timeout)
    except asyncio.TimeoutError:
        raise TheaterError("youtube_timeout") from None
    if code:
        text = err.decode(errors="replace").lower()
        raise TheaterError("youtube_signin" if "sign in" in text or "bot" in text
                           else "youtube_unavailable" if "unavailable" in text or "private" in text else "youtube_failed")
    return out


class YouTube:
    """One video. A small file that can be played at once comes first; the sharper one is fetched meanwhile."""

    def __init__(self, id: str, folder: Path, root: Path, height: int = 1080):
        self.id, self.folder, self.root, self.height = id, folder, root, height
        self.title, self.duration, self.language = "", 0.0, None
        self.info = {}
        self.direct: dict | None = None
        self.sound: dict | None = None
        self.file: Path | None = None

    async def resolve(self) -> None:
        if gone := missing_tools(self.root):
            raise TheaterError("missing_" + gone[0].replace("-", "_"))
        out = await youtube_metadata(self.root, self.id, timeout=60)
        self._metadata(json.loads(out))
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(self.folder / "info.json", out)

    def restore(self) -> None:
        self._metadata(json.loads((self.folder / "info.json").read_bytes()))
        video = self.folder / "video.mp4"
        if video.is_file() and not video.is_symlink() and video.stat().st_size:
            self.file = video

    def _metadata(self, info) -> None:
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            raise TheaterError("live_not_supported")
        self.title, self.duration = str(info.get("title") or "")[:200], float(info.get("duration") or 0)
        self.direct, self.sound = choose(info, 720)
        audio = self.sound or self.direct or {}
        language = str(info.get("language") or audio.get("language") or "").split("-")[0]
        self.language = language if language in LANGUAGES else None
        self.info = info

    async def fetch(self) -> None:
        """The sharp version, as one file that can be played from anywhere."""
        out = self.folder / "video.mp4"
        code, _, _ = await run(
            find_tool("yt-dlp", self.root), "--load-info-json", str(self.folder / "info.json"), "--no-warnings", "--no-playlist", *CLIENTS,
            *_yt_dlp_cookie_args(),
            "-f", f"bv*[vcodec^=avc1][height<={self.height}]+ba[ext=m4a]/b[ext=mp4]", "--merge-output-format", "mp4",
            "--ffmpeg-location", find_tool("ffmpeg", self.root), "--ppa", "Merger+ffmpeg_o:-movflags +faststart",
            "--max-filesize", "4G", "-o", str(out), timeout=3600)
        if code == 0 and out.exists():
            self.file = out

    @property
    def resolved(self) -> bool:
        return bool(self.direct and promised(self._address(), "expire") >= time.time() + 60)

    @property
    def playable(self) -> bool:
        return bool(self.file or self.direct)

    def _address(self) -> str:
        return (self.sound or self.direct or {}).get("url") or ""

    @property
    def sounding(self) -> float:
        """How long the sound is for certain, which may be less than the picture; 0 if YouTube does not say."""
        return promised(self._address(), "dur")

    async def open(self, start: float) -> "Decoder":
        if not self.file and 0 < promised(self._address(), "expire") < time.time() + 60:
            with suppress(TheaterError, OSError, ValueError):        # then the old address says what is wrong
                await self.resolve()
        source = str(self.file) if self.file else self._address()
        if not source:
            raise TheaterError("not_ready")
        return await Decoder.start(find_tool("ffmpeg", self.root), source, start)


class Decoder:
    """16 kHz mono sound of the video from one moment on."""

    def __init__(self, process):
        self.process = process
        self.failed = False                      # ended with an error, not at the end of the file

    @classmethod
    async def start(cls, ffmpeg: str, source: str, at: float) -> "Decoder":
        network = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "3",
                   "-rw_timeout", str(int(SOCKET * 1e6))] if source.startswith(("https:", "http:")) else []
        return cls(await spawn(
            ffmpeg, "-nostdin", "-loglevel", "error", *network, "-ss", f"{at:.3f}", "-i", source, "-vn", "-ac", "1",
            "-ar", str(RATE), "-f", "s16le", "pipe:1", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=1 << 18))

    async def read(self, seconds: float) -> np.ndarray:
        """Shorter than asked for only at the end, or where the connection broke: see `failed`."""
        try:
            data = await asyncio.wait_for(self.process.stdout.readexactly(int(seconds * RATE) * 2), SILENT)
        except asyncio.IncompleteReadError as end:
            data = end.partial
            self.failed = not await _gone(self.process, 5) or self.process.returncode != 0
        except asyncio.TimeoutError:
            data, self.failed = b"", True
        return np.frombuffer(data[:len(data) // 2 * 2], "<i2").astype(np.float32) / 32768

    async def close(self) -> None:
        await finish(self.process)


# -- one viewer's video -------------------------------------------------------
@dataclass
class Tail:
    text: str
    start: float
    end: float


class Run:
    """Reading on from one position without a break."""

    def __init__(self, begin: float, segmenter: Segmenter, decoder):
        self.begin = self.done = begin
        self.segmenter, self.tail, self.context, self.decoder = segmenter, None, [], decoder

    def reaches(self, at: float) -> bool:
        """Will reading on get to `at`? A sentence that is not over yet counts as read only when it is; a viewer who has
        gone on into it has not jumped, and starting anew with every second of theirs would never finish it."""
        return self.done - 0.02 <= at <= self.begin + self.segmenter.position / RATE + CATCH_UP


@dataclass
class Job:
    worker: object
    media: YouTube
    id: str
    owner: str                       # who may see it
    invite: str                      # who is charged
    guest: bool
    source: str = "auto"
    voice: str = "taiwan_f"
    charge: object = lambda seconds: True
    clock: object = time.monotonic
    timeline: Timeline = field(default_factory=Timeline)
    position: float = 0.0
    playing: bool = False
    state: str = "resolving"         # resolving, preparing, ready, error
    error: str = ""

    def __post_init__(self):
        now = self.clock()
        self.created = self.synced = self.played = now
        self.breaks, self.broke_at = 0, -1e9     # interruptions in a row at about the same moment
        self._beat()
        self.language = None if self.source == "auto" else self.source
        self.speed = 1.0
        self.seek_start = None
        self.voice_pinned = False
        self.voice_rev = 0
        self.voice_samples = deque(maxlen=5)
        self.advancing_since = None
        self.light = False
        self.switch_since = None
        self.recovery_dwell = RECOVERY_DWELL
        self.light_failed = False
        self.dormant = False
        self.saved = now
        self.track = []
        self.fill_until = 0.0
        self.summary_task = None
        self.summary_token = None
        self.summary_partial = False
        self.topic = Topic()
        self.heard: list[str] = []
        self.wake = asyncio.Event()
        self.tasks: list[asyncio.Task] = []

    def checkpoint(self) -> None:
        """Publish a complete revision before clients can observe it. No credentials or media URLs."""
        timeline = self.timeline
        data = {"version": 1, "video": self.media.id, "invite": self.invite, "source": self.source,
                "voice": self.voice, "voice_pinned": self.voice_pinned, "voice_rev": self.voice_rev,
                "language": self.language, "position": self.position,
                "covered": timeline.covered, "rev": timeline.rev,
                "cues": [{key: getattr(c, key) for key in Cue.__slots__} for c in timeline.cues]}
        try:
            write_private(self.media.folder / "cues.json", json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())
            self.saved = self.clock()
        except OSError:
            self.worker.count("theater_save_failed")

    def restore(self, data: dict, age: float) -> None:
        """An adopted job takes no GPU or guest slot until the viewer returns."""
        self.media.restore()
        self.voice_pinned = data.get("voice_pinned") is True
        self.voice_rev = data.get("voice_rev", 0)
        if type(self.voice_rev) is not int or self.voice_rev < 0:
            raise ValueError("voice revision")
        self.language, self.position = data["language"], data["position"]
        if self.language not in (None, *LANGUAGES) or not 0 <= self.position < 1e6:
            raise ValueError("settings")
        timeline = self.timeline
        timeline.rev = data["rev"]
        if type(timeline.rev) is not int or timeline.rev < 0:
            raise ValueError("revision")
        for a, b in data["covered"]:
            if not 0 <= a < b < 1e6 or (timeline.covered and a <= timeline.covered[-1][1]):
                raise ValueError("coverage")
            timeline.covered.append((a, b))
        seen, revisions = set(), set()
        missing = []
        for row in data["cues"]:
            c = Cue(**row)
            if (type(c.id) is not int or type(c.rev) is not int or not 0 < c.id <= c.rev <= timeline.rev
                    or c.id in seen or c.rev in revisions or not 0 <= c.start < c.end < 1e6
                    or (timeline.cues and c.start < timeline.cues[-1].start)
                    or not isinstance(c.src, str) or not isinstance(c.zh, str) or type(c.caption_only) is not bool or type(c.fallback) is not bool
                    or not 0 <= c.seconds < 1e6 or type(c.tries) is not int or not 0 <= c.tries <= 3):
                raise ValueError("cue")
            seen.add(c.id)
            revisions.add(c.rev)
            timeline.cues.append(c)
            if c.seconds:
                pcm = self._voice_file(c.id)
                # A 27a cache rewritten by 27b can say fallback=false for Meijia.
                # Keep its translations, but never infer a PCM's identity from the job.
                if (c.fallback or c.audio_voice != self.voice or pcm.is_symlink() or not pcm.is_file()
                        or pcm.stat().st_size != round(c.seconds * VOICE_RATE * 2)):
                    missing.append(c)
        if missing:
            self.voice_rev += 1
        for c in missing:
            c.tries, c.fallback = 0, False
            timeline.voiced(c, 0)  # tell even a returning client to discard its old voice flag
        self.synced = self.created = self.saved = self.clock() - age
        self.dormant, self.state = True, "preparing"

    # -- life ---------------------------------------------------------------
    def start(self) -> None:
        self.dormant = False
        self.tasks.append(asyncio.create_task(self._guarded(self._main)))

    async def _guarded(self, work) -> None:
        try:
            await work()
        except asyncio.CancelledError:
            raise
        except TheaterError as exc:
            self.fail(str(exc))
        except Exception as exc:                 # noqa: BLE001 - this video failed, nothing else
            self.worker.count("theater_errors")
            self.fail("failed_" + type(exc).__name__)

    async def _warm(self) -> None:
        """Loads the voice while YouTube is still being asked."""
        if not self.voice_note:
            try:
                await self.worker.background((x for x in ()), self.guest, self.voice)
            except Exception:                    # noqa: BLE001 - the first sentence tries again and reports it
                pass

    async def _main(self) -> None:
        self.tasks.append(asyncio.create_task(self._warm()))
        if not self.media.file and not getattr(self.media, "resolved", False):
            await self.media.resolve()
        self.language = self.language or self.media.language
        self.topic = Topic.from_info(getattr(self.media, "info", {}))
        self.state = "preparing"
        if not self.media.file:
            fetch = asyncio.create_task(self._fetch())
            self.tasks.append(fetch)
            if not self.media.sound and not self.media.direct:
                await fetch
        self.tasks.append(asyncio.create_task(self._guarded(self._speak)))
        lines = await subtitles.load(getattr(self.media, "info", {}), self.language, self.media.duration)
        self.track = creator_sentences(lines, self.language)
        if self.track:
            self.worker.count("theater_creator_subtitles")
        await self._read()

    async def _fetch(self) -> None:
        try:
            await self.media.fetch()
        except (OSError, asyncio.TimeoutError):
            pass
        if not self.media.playable:
            self.fail("video_unavailable")

    def fail(self, code: str) -> None:
        self.state, self.error = "error", code
        self.worker.report("theater_failed", error=code, at=round(self.position))

    async def close(self, preserve=False) -> None:
        tasks = [*self.tasks, self.summary_task] if self.summary_task else self.tasks
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if preserve and self.state != "error" and self.timeline.covered:
            if not self.dormant:
                self.checkpoint()
                last = time.time() - (self.clock() - max(self.created, self.synced))
                with suppress(OSError):
                    os.utime(self.media.folder / "cues.json", (last, last))
        else:
            shutil.rmtree(self.media.folder, ignore_errors=True)

    def sync(self, position: float, playing: bool, speed: float = 1.0, *, seek: bool = False) -> None:
        """The page reports once a second, and at once after a jump."""
        now = self.clock()
        changed = seek or abs(position - self.position) > 7 or speed != self.speed
        if changed:
            self.recovery_dwell = RECOVERY_DWELL
        if changed or now - self.synced > 3 or not playing or position <= self.position or self.state != "ready":
            self.advancing_since = self.switch_since = None
        elif self.advancing_since is None:
            self.advancing_since = now
        self.synced, self.speed = now, speed
        if self.dormant:
            self.created = self.synced
            self.start()
        if self.synced - self.saved >= 30:
            with suppress(OSError):
                os.utime(self.media.folder / "cues.json", None)
            self.saved = self.synced
        if playing:
            self.played = self.synced
        self.position, self.playing = min(max(0.0, position), self.media.duration or position), playing
        if seek:
            self.voice_samples.clear()
            # Do not backfill a previous hole across an already translated island.
            floor = max((b for _, b in self.timeline.covered if b <= self.position), default=0)
            self.seek_start = max(floor, self.position - SEEK_BUFFER) if self.ready_until == self.position else None
        elif changed:
            self.seek_start = None
        self._adapt_voice()
        self.wake.set()

    @property
    def open(self) -> bool:
        """Is anybody there? A video sent from the phone is prepared for two minutes before it is opened."""
        now = self.clock()
        if self.dormant or self.state == "error":
            return False
        if self.guest and now - self.played > GUEST_IDLE:
            return False
        return now - self.synced < 2 * WATCHING or now - self.created < PREFETCH

    @property
    def watched(self) -> bool:
        return self.playing and self.clock() - self.synced < WATCHING and self.state != "error"

    # -- progress -----------------------------------------------------------
    @property
    def ready_until(self) -> float:
        return self.timeline.gap(self.position)

    def request_transcript(self) -> None:
        # Renewed by the open modal. Stop expensive backfill if the viewer leaves.
        if self.dormant:
            self.start()
        self.synced = self.played = self.clock()
        self.fill_until = self.synced + 15
        self.wake.set()

    def _read_window(self) -> tuple[float, float]:
        """Keep playback buffered first, then read every hole, even behind the viewer."""
        end = self.media.duration or float("inf")
        at = self._read_at()
        if self.media.duration and self.clock() < self.fill_until:
            if at >= min(end, self.position + AHEAD):
                at = self.timeline.gap(0)
            return at, end
        return at, min(end if self.track else end - 0.05, self.position + AHEAD)

    def _read_at(self) -> float:
        if self.seek_start is not None:
            if self.ready_until == self.position:
                return self.timeline.gap(self.seek_start)
            self.seek_start = None
        return self.ready_until

    def _thin(self) -> int:
        """May the captions run out? 2: any moment, 1: soon.
        What is ready grows by whole sentences, so one of them may be all there is left.
        Before the start the first voice is waited for as well, and the captions must not push it back."""
        lead = self.ready_until - self.position
        return 2 if lead < READY else 1 if lead < READY + LONGEST and self.state != "preparing" else 0

    def _first_voice(self, lead: float) -> Cue | None:
        if self.voice_note:
            return None
        return next((c for c in self.timeline.cues if c.end > self.position and c.start < self.position + lead
                     and not c.caption_only and c.tries < 3), None)

    def _enough(self, lead: float = READY) -> bool:
        end = self.media.duration or float("inf")
        if not self.media.playable or self.ready_until < min(self.position + lead, end - 0.05):
            return False
        first = self._first_voice(lead)
        return first is None or first.seconds > 0

    @property
    def synthesis_voice(self) -> str:
        return "meijia" if self.light and self.voice == "qwen" and not self.voice_pinned else self.voice

    def pin_voice(self, voice: str) -> None:
        """Explicit in-player choice, including reselecting the preferred voice during fallback."""
        if self.voice_pinned and voice == self.voice:
            return  # a retry after a lost sync response
        self.voice_pinned = True
        self._reset_voice(voice)
        self.worker.report("theater_voice_pin", voice=voice)

    def reopen(self) -> None:
        """Start a fresh playback window even when reusing translations from a previous viewing."""
        self.advancing_since = self.switch_since = None
        self.voice_samples.clear()
        if self.light or any(c.fallback for c in self.timeline.cues):
            self._reset_voice(self.voice)

    def _reset_voice(self, voice: str) -> None:
        changed = voice != self.voice
        self.voice = voice
        self.voice_rev += 1
        self.light = self.light_failed = False
        self.switch_since = None
        self.voice_samples.clear()
        for c in self.timeline.cues:
            if changed or c.fallback:
                c.tries, c.fallback = 0, False
                if c.seconds:
                    self.timeline.voiced(c, 0)
        self.checkpoint()
        self.wake.set()

    def _adapt_voice(self) -> None:
        """Only unpinned Qwen may trade voice for speed. Taiwan voices stay selected even under load."""
        if (self.voice_pinned or self.advancing_since is None
                or (not self.light and self.synced - self.advancing_since < VOICE_WARMUP)
                or self.voice != "qwen" or self.light_failed
                or self.voice_note or self.worker.scheduler.live_voice() or self.worker.suspended["meijia"]):
            self.switch_since = None
            return
        pending = next((c for c in self.timeline.cues if c.end > self.position and not c.seconds
                        and not c.caption_only and c.tries < 3), None)
        lead = (min(self.ready_until, pending.start) if pending else self.ready_until) - self.position
        samples = self.voice_samples
        load = sum(samples) / len(samples) * self.speed if samples else 0
        slow = len(samples) >= 3 and load >= 0.8
        # Thin captions or waiting behind live work alone do not imply a slow voice.
        pressure = slow and pending is not None and lead / self.speed < 9
        # A buffer built by the light voice says nothing about the selected voice's throughput.
        finished = pending is None and self.ready_until >= (self.media.duration or float("inf"))
        # While on Meijia the selected model has no fresh samples. At normal speed let it
        # try again after a sustained recovery, with increasing backoff on repeated overload.
        recovered = (load < 0.7 or self.speed <= 1) and (lead >= 20 or finished)
        if not (recovered if self.light else pressure):
            self.switch_since = None
        elif self.switch_since is None:
            self.switch_since = self.synced
        elif self.synced - self.switch_since >= (self.recovery_dwell if self.light else 5):
            if self.light:
                self.voice_samples.clear()
                self.advancing_since = None
                self.recovery_dwell = min(120, 2 * self.recovery_dwell)
            self.light = not self.light
            self.switch_since = None
            self.worker.report("theater_voice_switch", voice=self.synthesis_voice, speed=self.speed,
                               lead=round(lead, 2), load=round(load, 2))

    @property
    def voice_note(self) -> str:
        """Why there is no voice at the moment; empty if there is."""
        if self.voice == "off":
            return "off"
        if self.language == "zh":
            return "same_language"
        if self.guest and self.worker.owner_active():
            return "owner_active"
        if self.worker.scheduler.live_voice() not in (None, self.synthesis_voice):
            return "live_session"
        return self.worker.suspended[self.synthesis_voice] or ""

    def status(self, since: int = 0) -> dict:
        if self.state == "preparing" and self._enough():
            self.state = "ready"
        cues, rev = self.timeline.since(since)
        first = self._first_voice(SEEK_BUFFER)
        # Synthesizing ahead can resume before the viewer hears the last fallback cue.
        buffered = next((c.fallback for c in self.timeline.cues if c.seconds and c.end > self.position), False)
        return {"id": self.id, "video_id": self.media.id, "state": self.state, "error": self.error, "title": self.media.title,
                "duration": self.media.duration, "language": self.language, "voice": self.voice,
                "synthesis_voice": self.synthesis_voice, "voice_rev": self.voice_rev, "speed": self.speed,
                "voice_note": self.voice_note or ("catching_up" if self.light or buffered else ""),
                "covered": list(self.timeline.covered), "seek_ready": self._enough(SEEK_BUFFER),
                "seek_voice": first.id if first else None,
                "ready_until": round(self.ready_until, 2), "cues": cues, "rev": rev,
                "video": [q for q, there in (("hd", self.media.file), ("sd", self.media.direct)) if there]}

    async def _pause(self, seconds: float = 1.0) -> None:
        self.wake.clear()
        try:
            await asyncio.wait_for(self.wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    # -- captions -----------------------------------------------------------
    def _beat(self, patience: float | None = None) -> None:
        """The reader is alive, and will say so again within `patience` seconds."""
        self.beat, self.patience = self.clock(), patience or STALL

    async def _read(self) -> None:
        """The watchdog. Every wait of the reader has a limit of its own; should it stand still all the same, it is
        ended with its ffmpeg, and another one goes on from the first moment that is missing."""
        while True:
            self._beat()
            reader = asyncio.ensure_future(self._reading())
            try:
                while not reader.done() and self.clock() - self.beat < self.patience:
                    await asyncio.wait({reader}, timeout=WATCH)
                if reader.done():
                    return await reader
            finally:
                if not reader.done():
                    reader.cancel()
                    await asyncio.wait({reader}, timeout=GRACE + REAP + 1)
            at = self.timeline.gap(self.position)
            again = self._broke(at) <= BREAKS
            self.worker.report("theater_stalled", at=round(at), attempt=self.breaks)
            if not again:
                raise TheaterError("stalled")
            await self._recover()

    async def _read_track(self) -> None:
        """Use the creator's times directly, including on seeks across long silences."""
        run = None
        while True:
            at, horizon = self._read_window()
            self._beat()
            if not self.open or at >= horizon:
                await self._pause()
                continue
            if run is None or run.done != at:
                run = Run(at, None, None)
            limit = min(self.timeline.limit(at), self.media.duration)
            i = bisect.bisect_right(self.track, at, key=lambda line: line.end)
            line = self.track[i] if i < len(self.track) else None
            if line is None or line.start >= min(limit, horizon):
                self.timeline.cover(at, min(limit, line.start if line else limit))
                self.checkpoint()
            else:
                if not self.charge(line.end - line.start):
                    raise TheaterError("quota")
                await self._translate(run, line.text, self.language, line.start, line.end)
            run.done = self.timeline.gap(at)

    async def _reading(self) -> None:
        if self.track:
            return await self._read_track()
        run, idle = None, self.clock()
        try:
            while True:
                at, horizon = self._read_window()
                if not self.open or at >= horizon:
                    if run and (not self.open or self.clock() - idle > PARK):
                        old, run = run, None
                        await old.decoder.close()
                    self._beat()
                    await self._pause()
                    continue
                if run and not run.reaches(at):              # the viewer jumped
                    old, run = run, None
                    await old.decoder.close()
                if run is None:
                    self._beat(SLOW_STALL)                   # may have to ask YouTube
                    run = Run(at, Segmenter(self.worker.vad.stream(), TUNING), await self.media.open(at))
                    self._beat()
                try:
                    ended = await self._advance(run)
                    self._beat()
                except Interrupted:
                    old, run = run, None
                    await old.decoder.close()
                    self.worker.report("theater_interrupted", at=round(self.broke_at), attempt=self.breaks)
                    await self._recover()
                    continue
                if ended:
                    old, run = run, None
                    await old.decoder.close()
                idle = self.clock()
        finally:
            if run:
                await run.decoder.close()

    def _broke(self, at: float) -> int:
        """How many times in a row without getting on. Reading begins again at the last sentence that was not over, so the
        next failure may be a little before this one."""
        same = -LONGEST - 1 < at - self.broke_at < 1
        self.breaks, self.broke_at = (self.breaks + 1, max(at, self.broke_at)) if same else (1, at)
        return self.breaks

    async def _recover(self) -> None:
        """Then reading goes on from the first moment that is missing."""
        self._beat(SLOW_STALL)
        await asyncio.sleep(min(RETRY * 2 ** (self.breaks - 1), RETRY_MOST))
        if self.breaks in REFRESH and not self.media.file:   # YouTube's addresses expire
            try:
                await self.media.resolve()
            except (TheaterError, OSError, ValueError):
                pass

    def _cut_off(self, run: Run, at: float, limit: float) -> bool:
        """The sound stopped at `at`. Was that too early? ffmpeg may report success when a connection breaks,
        so the length counts as well: that of the sound if YouTube has said it, otherwise that of the video."""
        sounding = getattr(self.media, "sounding", 0.0)
        end = min(sounding or self.media.duration or float("inf"), limit)
        failed = run.decoder.failed or bool(sounding and at < end - 3)
        early = at < end - 3 and (failed or end != float("inf"))
        if at >= limit or not (failed or early):
            return False
        if self._broke(at) <= (BREAKS if failed and early else SHORT):
            return True
        if early and not self.timeline.covered:
            raise TheaterError("audio_unavailable")
        if early and failed:
            raise TheaterError("audio_interrupted")
        return False                             # it ends here every time: that is all there is

    async def _advance(self, run: Run) -> bool:
        """One step. True when there is nothing more to read here."""
        pcm = await run.decoder.read(READ)
        last, limit = len(pcm) < int(READ * RATE), self.timeline.limit(run.done)
        if last and self._cut_off(run, run.begin + (run.segmenter.position + len(pcm)) / RATE, limit):
            raise Interrupted
        spans = run.segmenter.push(np.concatenate([pcm, np.zeros(RATE, np.float32)]) if last else pcm)
        for span in spans:
            start, stop = run.begin + span.start / RATE, run.begin + span.end / RATE
            if start >= limit - 0.1:
                last = True
                break
            if not self.charge(span.voiced):
                raise TheaterError("quota")
            text, detected = await self._recognize(span.pcm)
            if not any(c.isalnum() for c in text):
                continue
            if looks_hallucinated(text, len(span.pcm) / RATE):
                self.worker.count("theater_hallucination")
            else:
                await self._understood(run, text, self._language(detected, span.voiced), start, stop, span.forced)
        seg = run.segmenter
        if run.tail and (last or (not seg.open and run.begin + seg.position / RATE - run.tail.end > MERGE_GAP)):
            await self._flush(run)
        if last:
            done = min(limit, self.media.duration or run.begin + seg.position / RATE)
        else:
            done = run.begin + (seg.origin if seg.open else max(0, seg.position - RATE // 2)) / RATE
            if run.tail:
                done = min(done, run.tail.start)
        self.timeline.cover(run.begin, max(done, run.done))
        run.done = self.timeline.gap(run.begin)
        if last or self.clock() - self.saved >= 10:
            self.checkpoint()
        return last or run.done >= limit

    async def _recognize(self, pcm: np.ndarray) -> tuple[str, str | None]:
        def steps():
            return self.worker.engine.recognize(pcm, self.language or "auto")
            yield
        return await self._compute(steps)

    async def _compute(self, steps):
        since = self.clock()
        while True:                              # None: no memory for it right now
            self._beat(SLOW_STALL)               # live captions come first, and the models may have to be loaded
            # The picture stops without captions but not without a voice, and on a busy GPU one sentence of voice takes
            # longer than the viewer has left.
            if (result := await self.worker.background(steps(), self.guest, urgent=self._thin())) is not None:
                self._beat()
                return result
            if self.clock() - since > NO_MEMORY:
                raise TheaterError("server_busy")
            await asyncio.sleep(1)

    def _language(self, detected: str | None, seconds: float) -> str:
        """Three clips that agree settle it; a wrong guess on one short clip does not."""
        if self.language:
            return self.language
        if detected and seconds > 1:
            self.heard.append(detected)
            if self.heard[-3:] == [detected] * 3:
                self.language = detected
        return detected or (self.heard[-1] if self.heard else "en")

    async def _understood(self, run: Run, text: str, source: str, start: float, end: float, forced: bool) -> None:
        if run.tail and start - run.tail.end < MERGE_GAP and end - run.tail.start < LONGEST:
            text, start = join(run.tail.text, text, source), run.tail.start
            run.tail = None
        elif run.tail:
            await self._flush(run)
        done, rest = split_tail(text, source, forced)
        parts = sentences(done, source)
        times = spread(parts + [rest] * bool(rest), start, end)
        for part, (a, b) in zip(parts, times):
            await self._translate(run, part, source, a, b)
        if rest:
            run.tail = Tail(rest, *times[-1])
            if end - run.tail.start >= LONGEST:
                await self._flush(run)

    async def _flush(self, run: Run) -> None:
        t, run.tail = run.tail, None
        await self._translate(run, t.text, self._language(None, 0), t.start, t.end)

    async def _translate(self, run: Run, text: str, source: str, start: float, end: float) -> None:
        original = text if self.track else self.topic.correct(text, source)
        prompt, context = original, tuple(run.context)
        first_zh = None

        def steps():
            return self.worker.engine.translate(prompt, source, context, self.id, hint=self.topic.hint)
            yield

        def record(zh, caption_only=False):
            self.timeline.add(start, end, text, zh).caption_only = caption_only
            # Include silence preceding the cue, never an unfinished tail.
            self.timeline.cover(min(run.begin, start), min(end, self.timeline.limit(run.done)))
            self.checkpoint()

        # Schedule each attempt separately so live captions still take priority.
        for attempt in range(2):
            try:
                zh = await self._compute(steps)
            except RejectedText as exc:
                self.worker.count(f"theater_rejected_{exc}")
                if attempt:
                    record(text, caption_only=True)
                    return
            else:
                if numcheck.check(text, zh):
                    break
                if attempt:
                    self.worker.count("theater_num_mismatch_after_retry")
                    # Prefer the contextual translation unless it was rejected.
                    record(first_zh or zh)
                    return
                first_zh = zh
                self.worker.count("theater_num_mismatch")
                prompt = numcheck.normalize_magnitudes(original)
            context = ()

        record(zh)
        run.context.append((original, zh))
        if len(run.context) > CONTEXT:  # as in Session.remember, preserve the prefix on append
            del run.context[:-2]

    # -- voice --------------------------------------------------------------
    def _in_time(self, c: Cue, making: float | None = None) -> bool:
        """Would its voice still be heard, or be over before it is made?"""
        if making is None:
            samples = self.worker.scheduler.recent_rtf(self.synthesis_voice)[-5:]
            making = sum(samples) / len(samples) if samples else MAKING
        spent = self.speed * making * (c.end - c.start) if self.playing else 0
        return self.position + spent < c.end - (REST if spent else 0)

    def _next_silent(self) -> Cue | None:
        for c in self.timeline.cues:
            if c.start > self.position + VOICE_AHEAD:
                return None
            if not c.caption_only and not c.seconds and c.tries < 3 and self._in_time(c):
                near = c.start < self.position + READY
                return c if near or self.ready_until > self.position + READY else None      # captions first
        return None

    async def _speak(self) -> None:
        while True:
            cue = self._next_silent() if self.open and not self.voice_note else None
            if cue is None:
                await self._pause(0.3)
                continue

            voice, revision = self.synthesis_voice, self.voice_rev
            spent = 0.0

            def steps(cue=cue):
                # Exclude model loading, queue time and other work between chunks.
                nonlocal spent
                parts = []
                start = self.worker.clock()
                for sound in self.worker.engine.speak(cue.zh):
                    spent += self.worker.clock() - start
                    if revision != self.voice_rev or not self._in_time(cue, 0):
                        return None
                    parts.append(sound)
                    yield
                    start = self.worker.clock()
                spent += self.worker.clock() - start
                return b"".join(parts)
            try:
                pcm = await self.worker.background(steps(), self.guest, voice, within=(cue.start - self.position) / self.speed)
            except Exception:                    # noqa: BLE001 - this sentence stays a caption
                self.worker.count("theater_voice_errors")
                pcm = b""
            if revision != self.voice_rev:
                continue  # an old model may have completed while the override was being processed
            if pcm is None:                      # a live voice was using the model, or it is not needed any more
                await asyncio.sleep(0.5 if self._in_time(cue, 0) else 0)
            elif pcm and self._store(cue, pcm, voice):
                seconds = len(pcm) / 2 / VOICE_RATE
                if seconds > 0.5:
                    self.worker.theater_rtf(voice, spent / seconds)
                    if voice == self.voice:
                        self.voice_samples.append(spent / seconds)
                cue.fallback = voice != self.voice
                self.timeline.voiced(cue, seconds)
                self.checkpoint()
            elif voice != self.voice and not pcm:
                self.voice_samples.clear()
                self.light_failed, self.light = True, False
                self.worker.count("theater_fallback_failed")
            else:
                cue.tries += 1

    def _voice_file(self, id: int) -> Path:
        return Path(self.media.folder) / f"cue-{id}.pcm"

    def _store(self, cue: Cue, pcm: bytes, voice: str | None = None) -> bool:
        """On disk: an hour is 170 MB, and the worker ends itself when it needs more than its share of memory."""
        try:
            write_private(self._voice_file(cue.id), pcm)
            cue.audio_voice = voice or self.synthesis_voice
            return True
        except OSError:
            self.worker.count("theater_voice_errors")
            return False

    async def sound(self, id: int, speed: float, revision: int | None = None) -> bytes | None:
        """The voice of one cue as WAV, fitted to its place and to the speed of the video. The pitch stays."""
        cue = self.timeline.by_id(id)
        if cue is None or not cue.seconds or (revision is not None and revision != cue.rev):
            return None
        if self.voice in TAIWAN_VOICES and (cue.fallback or cue.audio_voice != self.voice):
            return None
        revision = cue.rev
        try:
            pcm = await asyncio.to_thread(self._voice_file(id).read_bytes)
        except OSError:
            pcm = b""
        if revision != cue.rev:
            return None
        if not pcm or len(pcm) != round(cue.seconds * VOICE_RATE * 2):
            # A seek waits on this file. Publish the loss and queue a replacement.
            cue.fallback = False
            self.timeline.voiced(cue, 0)
            self.wake.set()
            return None
        rate = self.timeline.rate(cue) * speed
        if abs(rate - 1) > 0.01:
            code, out, _ = await run(find_tool("ffmpeg", self.media.root) or "ffmpeg", "-nostdin", "-loglevel", "error",
                                     "-f", "s16le", "-ar", str(VOICE_RATE), "-ac", "1", "-i", "pipe:0", "-af", f"atempo={rate:.3f}",
                                     "-f", "s16le", "pipe:1", timeout=10, data=pcm)
            pcm = out if code == 0 and out else pcm
        if revision != cue.rev:  # voice changed while reading or fitting the WAV
            return None
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(VOICE_RATE)
            w.writeframes(pcm)
        return buffer.getvalue()
