import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

from server import probe, worker
from tests.fakes import FakeEngine, LevelVad


def make_worker():
    return worker.Worker(FakeEngine(), LevelVad(), Mock(), clock=Mock(return_value=0))


def test_minute_snapshots_when_active_or_changed(capsys):
    w = make_worker()
    w.clock.return_value = 60
    w.log_stats(w.stats())
    w.count("theater_num_mismatch")
    w.lat["mt"].extend([0.2, 0.4])
    w.theater_rtf("taiwan_f", 0.62)
    w.clock.return_value = 119
    w.log_stats(w.stats())
    assert not capsys.readouterr().err
    w.clock.return_value = 120
    w.log_stats(w.stats())
    w.log_stats(w.stats())
    line, = capsys.readouterr().err.splitlines()
    record = json.loads(line)
    assert set(record) == {"t", "event", "counters", "latency"}
    assert record["counters"] == {"theater_num_mismatch": 1}
    assert record["latency"]["mt"] == {"p50": 0.2, "p95": 0.4, "n": 2}
    assert record["latency"]["theater_rtf_taiwan_f"] == {"p50": 0.62, "p95": 0.62, "n": 1}
    w.clock.return_value = 180
    w.log_stats(w.stats())
    assert not capsys.readouterr().err
    for active in ({"active": 1}, {"gateway": {"active": 1}}):
        w.log_stats({**w.stats(), **active})
        w.clock.return_value += 60
        w.log_stats(w.stats())
        assert json.loads(capsys.readouterr().err)["event"] == "stats"


@pytest.mark.parametrize("error", [OSError("private details"), ImportError("private details", name="aiohttp")])
def test_gateway_failure_logs_final_snapshot_and_exits(tmp_path, capsys, error):
    w = make_worker()
    w.count("captions", 2)
    (tmp_path / "run").mkdir()
    (tmp_path / "run/service.json").write_text('{"gateway_port":12345}')
    with patch("server.gateway.Gateway.start", new=AsyncMock(side_effect=error)), \
            patch.object(worker, "kill_children") as kill, patch.object(worker.os, "_exit", side_effect=SystemExit) as exit:
        with pytest.raises(SystemExit):
            asyncio.run(worker.open_gateway(w, tmp_path))
    kill.assert_called_once()
    exit.assert_called_once_with(6)
    output = capsys.readouterr().err
    assert "private details" not in output
    failure, final = map(json.loads, output.splitlines())
    assert failure["event"] == "gateway_unavailable"
    assert failure["error"] == type(error).__name__
    assert failure.get("name") == getattr(error, "name", None)
    assert final["event"] == "stats" and final["final"]
    assert final["counters"] == {"captions": 2}


@pytest.mark.parametrize("config", [None, "{}", '{"gateway_port":0}'])
def test_disabled_gateway_stays_off(tmp_path, config):
    w = make_worker()
    if config:
        (tmp_path / "run").mkdir()
        (tmp_path / "run/service.json").write_text(config)
    with patch.object(worker, "die") as die, patch("server.gateway.Gateway") as gateway:
        asyncio.run(worker.open_gateway(w, tmp_path))
    gateway.assert_not_called()
    die.assert_not_called()
    assert w.gateway is None


def test_probe_uses_theater_command_and_bounds_wait(capsys):
    raw = json.dumps({"id": probe.VIDEO, "formats": [{"format_id": "18", "url": "media"}]}).encode()
    with patch("server.theater.find_tool", return_value="yt-dlp"), \
            patch("server.theater.run", return_value=(0, raw, b"")) as run:
        assert asyncio.run(probe.main()) == 0
    assert run.await_args.args[:3] == ("yt-dlp", "-J", "--no-playlist")
    assert run.await_args.args[-1].endswith(probe.VIDEO)
    assert 0 < run.await_args.kwargs["timeout"] <= 20
    assert capsys.readouterr().out.strip() == "youtube_ok"


@pytest.mark.parametrize("result, error", [
    ((1, b"", b"Sign in"), "youtube_signin"),
    ((1, b"", b"private details"), "youtube_unavailable"),
    ((1, b"", b"error details"), "youtube_failed"),
    ((0, b"no", b""), "youtube_invalid_json"),
    ((0, b"{}", b""), "youtube_invalid_metadata"),
    ((0, json.dumps({"id": probe.VIDEO, "formats": [{}]}).encode(), b""), "youtube_no_formats"),
    (asyncio.TimeoutError(), "youtube_timeout"),
    (OSError(), "yt_dlp_launch_failed"),
])
def test_probe_errors_are_codes_only(result, error, capsys):
    run = AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)
    with patch("server.theater.find_tool", return_value="yt-dlp"), patch("server.theater.run", run):
        assert asyncio.run(probe.main()) != 0
    assert capsys.readouterr().err.strip() == error


def test_probe_missing_executable(capsys):
    with patch("server.theater.find_tool", return_value=None):
        assert asyncio.run(probe.main()) != 0
    assert capsys.readouterr().err.strip() == "missing_yt_dlp"
