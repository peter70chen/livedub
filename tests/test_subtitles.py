import asyncio
from unittest.mock import patch

import pytest

from server import subtitles
from server.theater import Job
from tests.fakes import Bench, FakeEngine
from tests.test_theater import FakeMedia, talk

URL = "https://www.youtube.com/api/timedtext?lang=en"
TRACK = {"en-US": [{"ext": "vtt", "url": URL}]}
VTT = b"WEBVTT\nKind: captions\n\n1\n00:00:00.500 --> 00:00:02.000 align:start\n<i>open sores models</i>\n&amp; more\n"


@pytest.mark.parametrize("info", [
    {"automatic_captions": TRACK, "subtitles": TRACK},
    {"subtitles": {"en": [{"ext": "vtt", "url": URL, "kind": "asr"}]}},
    {}, {"automatic_captions": TRACK}, {"subtitles": {"ja": TRACK["en-US"]}},
    {"subtitles": {"en": [{"ext": "vtt", "url": URL + "&kind=asr"}]}},
    {"subtitles": {"en": [{"ext": "vtt", "url": URL + "&tlang=en"}]}},
    {"subtitles": {"en": [{"ext": "vtt", "url": URL, "name": "auto-generated"}]}},
    {"subtitles": {"en": [{"ext": "vtt", "url": URL.replace("www.youtube.com", "example.org")}]}},
])
def test_no_request_for_other_tracks(info):
    assert subtitles.creator_url(info, "en") is None


@pytest.mark.parametrize("raw", [b"", b"WEBVTT\n\n", VTT + b"\ninvalid", VTT.replace(b"02.", b"00."), b"\xff"])
def test_invalid_track_is_discarded_whole(raw):
    with patch.object(subtitles, "download", return_value=raw):
        assert asyncio.run(subtitles.load({"subtitles": TRACK}, "en", 10)) == []


@pytest.mark.parametrize("fallback", [False, True])
def test_source_selection(fallback):
    async def watch():
        bench = Bench(FakeEngine())
        media = FakeMedia(talk(2))
        media.info = {"subtitles": TRACK, "title": "AI"}
        job = Job(bench.worker, media, "j", "owner", "", False, voice="off")
        try:
            with patch.object(subtitles, "download", return_value=VTT, side_effect=TimeoutError if fallback else None):
                job.start()
                await bench.until(lambda: job.ready_until >= media.duration)
            assert bool(media.opened) == fallback
            assert any(call[0] == "asr" for call in bench.engine.calls) == fallback
            if not fallback:
                cue, = job.timeline.cues
                assert (cue.start, cue.end, cue.src) == (0.5, 2, "open sores models & more")
                assert ("mt", cue.src, "en") in bench.engine.calls
        finally:
            await job.close()
            bench.worker.scheduler.stop()
            bench.worker.thread.join(2)
    asyncio.run(watch())
