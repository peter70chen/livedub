"""Optional YouTube cookies for yt-dlp. HOME is a temporary folder throughout: no real cookie file is ever read."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from server import probe, theater

ID = "dQw4w9WgXcQ"
JAR = "# Netscape HTTP Cookie File\n"            # made up: no domain, no value
OPTIONS = ("--cookies", "--cookies-from-browser")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.delenv("LIVEDUB_YT_COOKIES", raising=False)
    monkeypatch.delenv("LIVEDUB_YT_COOKIES_BROWSER", raising=False)
    return path


def jar(path: Path, text: str = JAR) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return str(path)


def default(home: Path) -> Path:
    return home / ".config/livedub/youtube-cookies.txt"


# -- which cookies ------------------------------------------------------------
def test_nothing_is_passed_when_nothing_is_configured():
    assert theater._yt_dlp_cookie_args() == []


def test_default_file_is_used(home):
    path = jar(default(home))
    assert theater._yt_dlp_cookie_args() == ["--cookies", path]


def test_empty_default_file_is_ignored(home):
    jar(default(home), "")
    assert theater._yt_dlp_cookie_args() == []


def test_folder_in_place_of_the_default_file_is_ignored(home):
    default(home).mkdir(parents=True)
    assert theater._yt_dlp_cookie_args() == []


def test_override_wins_over_the_default_file(home, tmp_path, monkeypatch):
    jar(default(home))
    path = jar(tmp_path / "mine.txt")
    monkeypatch.setenv("LIVEDUB_YT_COOKIES", path)
    assert theater._yt_dlp_cookie_args() == ["--cookies", path]


def test_override_expands_the_home_folder(home, monkeypatch):
    path = jar(home / "mine.txt")
    monkeypatch.setenv("LIVEDUB_YT_COOKIES", "~/mine.txt")
    assert theater._yt_dlp_cookie_args() == ["--cookies", path]


@pytest.mark.parametrize("kind", ["missing", "empty", "folder"])
def test_unusable_override_does_not_fall_back_to_the_default_file(home, tmp_path, monkeypatch, kind):
    jar(default(home))
    path = tmp_path / "mine.txt"
    if kind == "empty":
        jar(path, "")
    elif kind == "folder":
        path.mkdir()
    monkeypatch.setenv("LIVEDUB_YT_COOKIES", str(path))
    assert theater._yt_dlp_cookie_args() == []
    monkeypatch.setenv("LIVEDUB_YT_COOKIES_BROWSER", "safari")         # the browser is still asked, if wanted
    assert theater._yt_dlp_cookie_args() == ["--cookies-from-browser", "safari"]


def test_empty_override_means_unset(home, monkeypatch):
    path = jar(default(home))
    monkeypatch.setenv("LIVEDUB_YT_COOKIES", "")
    assert theater._yt_dlp_cookie_args() == ["--cookies", path]


@pytest.mark.parametrize("value", [None, "", "  "])
def test_browser_cookies_are_off_unless_asked_for(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("LIVEDUB_YT_COOKIES_BROWSER", value)
    assert theater._yt_dlp_cookie_args() == []


def test_browser_is_used_when_asked_for(monkeypatch):
    monkeypatch.setenv("LIVEDUB_YT_COOKIES_BROWSER", " chrome:Profile 1 \n")
    assert theater._yt_dlp_cookie_args() == ["--cookies-from-browser", "chrome:Profile 1"]


@pytest.mark.parametrize("override", [False, True])
def test_a_usable_file_wins_over_the_browser(home, tmp_path, monkeypatch, override):
    path = jar(tmp_path / "mine.txt" if override else default(home))
    if override:
        monkeypatch.setenv("LIVEDUB_YT_COOKIES", path)
    monkeypatch.setenv("LIVEDUB_YT_COOKIES_BROWSER", "chrome")
    assert theater._yt_dlp_cookie_args() == ["--cookies", path]


@pytest.mark.parametrize("error", [PermissionError("denied"), OSError("broken"), ValueError("bad path")])
def test_a_file_that_cannot_be_examined_counts_as_absent(home, monkeypatch, capsys, error):
    jar(default(home))
    monkeypatch.setenv("LIVEDUB_YT_COOKIES", str(default(home)))

    def stat(*_, **__):
        raise error
    with monkeypatch.context() as m:
        m.setattr(os, "stat", stat)
        assert theater._yt_dlp_cookie_args() == []
    assert capsys.readouterr() == ("", "")


# -- what yt-dlp is given -----------------------------------------------------
def calls_of_theater(tmp_path: Path) -> list[tuple]:
    """The command lines of one metadata request and one download."""
    run = AsyncMock(return_value=(0, b"{}", b""))
    with patch("server.theater.run", run), patch("server.theater.find_tool", side_effect=lambda name, _: name):
        asyncio.run(theater.youtube_metadata(tmp_path, ID, timeout=5))
        asyncio.run(theater.YouTube(ID, tmp_path, tmp_path).fetch())
    return [call.args for call in run.await_args_list]


@pytest.mark.parametrize("source", ["default", "override", "browser"])
def test_both_commands_carry_the_cookies(home, tmp_path, monkeypatch, source):
    if source == "default":
        wanted = ("--cookies", jar(default(home)))
    elif source == "override":
        wanted = ("--cookies", jar(tmp_path / "mine.txt"))
        monkeypatch.setenv("LIVEDUB_YT_COOKIES", wanted[1])
    else:
        wanted = ("--cookies-from-browser", "firefox")
        monkeypatch.setenv("LIVEDUB_YT_COOKIES_BROWSER", wanted[1])
    metadata, fetch = calls_of_theater(tmp_path)
    for args in (metadata, fetch):
        at = args.index(wanted[0])
        assert args[at:at + 2] == wanted
        assert sum(a in OPTIONS for a in args) == 1
    assert metadata.index(wanted[0]) < metadata.index("--")
    assert metadata[-2:] == ("--", f"https://www.youtube.com/watch?v={ID}")


def test_neither_command_carries_cookies_when_none_are_configured(tmp_path):
    for args in calls_of_theater(tmp_path):
        assert not set(OPTIONS) & set(args)


def test_the_file_is_looked_for_at_every_call(home, tmp_path):
    """Cookies can be put in place, or taken away, without restarting the server."""
    assert not set(OPTIONS) & set(calls_of_theater(tmp_path)[0])
    jar(default(home))
    assert "--cookies" in calls_of_theater(tmp_path)[0]
    default(home).unlink()
    assert not set(OPTIONS) & set(calls_of_theater(tmp_path)[0])


@pytest.mark.parametrize("stderr, code", [
    (b"ERROR: Sign in to confirm you're not a bot", "youtube_signin"),
    (b"ERROR: Video unavailable", "youtube_unavailable"),
    (b"ERROR: something else", "youtube_failed"),
    (None, "youtube_timeout"),
])
def test_error_codes_are_the_same_with_cookies(home, tmp_path, stderr, code):
    path = jar(default(home))
    run = AsyncMock(side_effect=asyncio.TimeoutError()) if stderr is None else AsyncMock(return_value=(1, b"", stderr))
    with patch("server.theater.run", run), patch("server.theater.find_tool", return_value="yt-dlp"):
        with pytest.raises(theater.TheaterError) as failure:
            asyncio.run(theater.youtube_metadata(tmp_path, ID, timeout=5))
    assert "--cookies" in run.await_args.args
    assert str(failure.value) == code
    assert path not in str(failure.value)


def test_probe_uses_the_cookies_too(home, capsys):
    path = jar(default(home))
    run = AsyncMock(return_value=(1, b"", b"Sign in"))
    with patch("server.theater.run", run), patch("server.theater.find_tool", return_value="yt-dlp"):
        assert asyncio.run(probe.main()) == 1
    assert path in run.await_args.args
    assert capsys.readouterr().err.strip() == "youtube_signin"
