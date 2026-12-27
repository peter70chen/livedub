import asyncio
from unittest.mock import patch

import pytest

from server import subtitles, theater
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


def track(*cues):
    def stamp(t):
        return f"{t // 60:02d}:{t % 60:02d}.000"
    return ("WEBVTT\n\n" + "\n\n".join(f"{stamp(a)} --> {stamp(b)}\n{text}" for a, b, text in cues)).encode()


@pytest.mark.parametrize("raw,duration", [
    (VTT, 600),
    (track((0, 30, "Intro."), (30, 60, "Opening.")), 100),
    (track((0, 5, "Intro."), (95, 100, "End.")), 100),
    (track((0, 30, "Early."), (151, 181, "Late.")), 181),
    (track((0, 20, "[Music]"), (20, 25, "End.")), 25),
    (track((0, 10, "Speech."), (10, 25, "♪")), 25),
])
def test_partial_track_cannot_replace_asr(raw, duration):
    assert subtitles.parse_vtt(raw, duration) == []


@pytest.mark.parametrize("sound", ["[Music]", "♪", "♫ ♪", "(Applause)", "（音樂）", "【拍手】", "..."])
def test_non_speech_does_not_count_as_dialogue(sound):
    assert subtitles.parse_vtt(track((0, 5, sound)), 5) == []
    raw = track((0, 2, sound), (2, 4, "你好"), (4, 6, sound), (6, 8, "Goodbye!"))
    assert subtitles.parse_vtt(raw, 8) == [(2, 4, "你好"), (6, 8, "Goodbye!")]


@pytest.mark.parametrize("raw,fallback", [
    (None, True), (VTT, True), (track((0, 2, "[Music]")), True),
    (VTT + b"\n00:02.200 --> 00:04.000\nare available.\n\n00:05.000 --> 00:06.500\nGoodbye!\n", False),
])
def test_source_selection(raw, fallback):
    async def watch():
        bench = Bench(FakeEngine())
        media = FakeMedia(talk(8 if fallback else 2))
        media.info = {"subtitles": TRACK, "title": "AI"}
        job = Job(bench.worker, media, "j", "owner", "", False, voice="off")
        try:
            with patch.object(subtitles, "download", return_value=raw, side_effect=TimeoutError if raw is None else None):
                job.start()
                await bench.until(lambda: job.ready_until >= media.duration)
            assert bool(media.opened) == fallback
            assert any(call[0] == "asr" for call in bench.engine.calls) == fallback
            if not fallback:
                cue, last = job.timeline.cues
                assert last.src == "Goodbye!"
                assert (cue.start, cue.end, cue.src) == (0.5, 4, "open sores models & more are available.")
                assert [c[1] for c in bench.engine.calls if c[0] == "mt"] == [cue.src, last.src]
        finally:
            await job.close()
            bench.worker.scheduler.stop()
            bench.worker.thread.join(2)
    asyncio.run(watch())


def test_join_fragments_respects_punctuation_pauses_and_span_limit():
    raw = track((0, 2, "When we"), (2, 4, "arrived,"), (4, 6, "it was dark."),
                (6, 8, "Wait!"), (8, 9, "After"), (10, 17, "a long"), (17, 24, "pause"), (24, 26, "we left."))
    lines = subtitles.parse_vtt(raw, 26)
    assert theater.creator_sentences(lines, "en") == [
        (0, 6, "When we arrived, it was dark."), (6, 8, "Wait!"), (8, 9, "After"),
        (10, 24, "a long pause"), (24, 26, "we left."),
    ]


def test_join_japanese_fragments_preserves_negation_without_spaces():
    lines = subtitles.parse_vtt(track((1, 3, "行きたく"), (3, 5, "ありません。"), (5, 7, "本当？")), 7)
    assert theater.creator_sentences(lines, "ja") == [(1, 5, "行きたくありません。"), (5, 7, "本当？")]
