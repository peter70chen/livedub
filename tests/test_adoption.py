import asyncio
import json
import os
import time
from unittest.mock import patch

import pytest

from server.gateway import Gateway
from server.theater import Job, Run, YouTube
from tests.fakes import Bench, FakeEngine, tone
from tests.test_theater import ID, FakeMedia


def prepare(root, bench):
    (root / "run").mkdir()
    g = Gateway(bench.worker, root, {"gateway_port": 0})
    invite, code = g.store.create("viewer")
    g.store.exchange(code, "viewer", "local")
    folder = g.cache / ("a" * 16)
    folder.mkdir(parents=True)
    (folder / "info.json").write_text(json.dumps({"duration": 16, "language": "en"}))
    (folder / "video.mp4").write_bytes(b"movie")
    media = YouTube(ID, folder, root)
    media.restore()
    job = Job(bench.worker, media, folder.name, invite.id, invite.id, True, "en", "kokoro")
    g.jobs[job.id] = job
    return g, job


@pytest.mark.parametrize("graceful", [True, False])
def test_adopt_and_resume_without_retranslating(tmp_path, graceful):
    async def restart():
        bench = Bench(FakeEngine())
        g, job = prepare(tmp_path, bench)
        folder = job.media.folder
        await job._translate(Run(0, None, None), "Hello.", "en", 1, 4)
        path = folder / "cues.json"
        assert path.stat().st_mode & 0o777 == 0o600 and not path.with_suffix(".json.tmp").exists()
        cue, = job.timeline.cues
        assert job._store(cue, bytes(48000))
        job.timeline.voiced(cue, 1)
        job.timeline.cover(9, 16)
        job.checkpoint()
        if graceful:
            await g.stop()
        else:
            (folder / "cues.json.tmp").write_bytes(b"{")
            job._voice_file(cue.id).write_bytes(b"short")
        fresh = Gateway(bench.worker, tmp_path, {"gateway_port": 0})

        async def listen(site):
            assert job.id in fresh.jobs
            await Gateway._listen(site)

        try:
            with patch.object(fresh, "_listen", listen):
                await fresh.start()
            adopted = fresh.jobs[job.id]
            assert adopted.guest and not adopted.open and adopted.owner == job.invite
            assert adopted.media.file == folder / "video.mp4"
            assert adopted.ready_until == 4 and adopted.timeline.gap(9) == 16
            assert bool(await adopted.sound(1, 1)) == graceful
            assert bool(adopted.status(2)["cues"]) != graceful
            sound = FakeMedia(tone(16, 0))
            sound.folder.rmdir()
            sound.pcm[5 * 16000:7 * 16000] = 0.5
            bench.engine.script[0.5] = ["Next."]
            with patch.object(YouTube, "open", side_effect=sound.open) as decoder:
                adopted.sync(1, False)
                await bench.until(lambda: adopted.ready_until == 16 and all(c.seconds for c in adopted.timeline.cues))
                decoder.assert_called_once_with(4)
                assert [c[1] for c in bench.engine.calls if c[0] == "mt"] == ["Hello.", "Next."]
            first, second = adopted.timeline.cues
            assert first.id == 1 and second.id > 2 and second.start > 4
            assert adopted.status(2)["rev"] > 2
            fresh.remove(job.id)
        finally:
            await fresh.stop()
            bench.worker.scheduler.stop()
            bench.worker.thread.join(2)
        assert not folder.exists()
    asyncio.run(restart())


@pytest.mark.parametrize("problem", ["stale", "revoked", "corrupt", "nested", "bad_revision"])
def test_ineligible_cache_is_pruned(tmp_path, problem):
    async def restart():
        bench = Bench()
        g, job = prepare(tmp_path, bench)
        job.timeline.cover(0, 5)
        job.checkpoint()
        path = job.media.folder / "cues.json"
        if problem == "stale":
            os.utime(path, (0, time.time() - 1801))
        elif problem == "revoked":
            g.jobs.clear()
            g.store.revoke(job.invite)
        elif problem == "corrupt":
            path.write_text("{")
        elif problem == "nested":
            path.write_text("[" * 10000 + "]" * 10000)
        else:
            path.write_text(json.dumps({**json.loads(path.read_text()), "rev": -1}))
        fresh = Gateway(bench.worker, tmp_path, {"gateway_port": 0})
        fresh._adopt()
        bench.worker.scheduler.stop()
        bench.worker.thread.join(2)
        assert not fresh.jobs and not path.exists()
    asyncio.run(restart())


@pytest.mark.parametrize("tag", [None, "meijia", "taiwan_f"])
def test_taiwan_audio_requires_provenance_even_after_old_checkpoint_rewritten(tmp_path, tag):
    async def restart():
        bench = Bench()
        g, job = prepare(tmp_path, bench)
        try:
            job.pin_voice("taiwan_f")
            cue = job.timeline.add(45, 49, "line", "字")
            job.timeline.cover(0, 90)
            assert job._store(cue, bytes(48000))
            job.timeline.voiced(cue, 1)
            job.checkpoint()
            path = job.media.folder / "cues.json"
            data = json.loads(path.read_text())
            row = data["cues"][0]
            if tag is None:
                row.pop("audio_voice", None)  # 27b wrote fallback=false even for unmarked 27a audio
            elif tag == "meijia":
                row["audio_voice"] = tag
            path.write_text(json.dumps(data))
            fresh = Gateway(bench.worker, tmp_path, {"gateway_port": 0})
            fresh._adopt()
            adopted = fresh.jobs[job.id]
            assert adopted.timeline.covered == [(0, 90)] and adopted.voice_pinned
            assert bool(await adopted.sound(cue.id, 1)) == (tag == "taiwan_f")
            if tag != "taiwan_f":
                assert adopted.status(2)["cues"][0]["voice"] is False
                assert adopted._next_silent() is None  # outside prefetch
                adopted.position = 45
                assert adopted._next_silent().id == cue.id
        finally:
            bench.worker.scheduler.stop()
            bench.worker.thread.join(2)
    asyncio.run(restart())
