import logging
from pathlib import Path

import pytest

from sbahelper import checks, download
from sbahelper.cache import FileCache
from sbahelper.db import Database
from sbahelper.download import (
    DownloadError,
    DownloadResult,
    LoginRequired,
    Rejected,
    Unavailable,
    VideoInfo,
)


def fake_result(tmp_path: Path, platform: str = "tiktok") -> DownloadResult:
    workdir = download.make_workdir(tmp_path)
    path = workdir / "video.mp4"
    path.write_bytes(b"x" * 1_000_000)
    return DownloadResult(path, VideoInfo(platform, "Кот", "cat", 14), path.stat().st_size, workdir)


def cache_video(db: Database, platform: str, video_id: str) -> None:
    cache = FileCache(db, bot_id=1, policy=1, ttl_days=30)
    info = VideoInfo(platform, "Кот", "cat", 14, video_id=video_id)
    cache.put(f"{platform}:{video_id}", f"file-{video_id}", "video", info, 1_000_000)


def test_passing_check_reports_the_video_and_cleans_up(monkeypatch, tmp_path: Path) -> None:
    result = fake_result(tmp_path)
    monkeypatch.setattr(
        checks, "discover_videos", lambda platform, limit=3: ["https://www.tiktok.com/@u/video/1"]
    )
    monkeypatch.setattr(checks, "download_video", lambda url: result)

    outcome = checks.run_check("tiktok")

    assert outcome.ok
    assert outcome.detail.startswith("Кот (1.0 MB, ")
    assert not result.path.parent.exists()


def test_check_prefers_cached_videos_before_live_discovery(monkeypatch, tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    cache_video(db, "tiktok", "7234567890123")
    seen: list[str] = []

    def no_discovery(*args, **kwargs):
        raise AssertionError("should not call live discovery when cache hit succeeds")

    monkeypatch.setattr(checks, "discover_videos", no_discovery)
    monkeypatch.setattr(
        checks, "download_video", lambda url: (seen.append(url), fake_result(tmp_path))[1]
    )

    outcome = checks.run_check("tiktok", db)

    assert outcome.ok
    assert seen == ["https://www.tiktok.com/@_/video/7234567890123"]


def test_unavailable_cached_video_falls_back_to_live_discovery(monkeypatch, tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    cache_video(db, "youtube", "aaaaaaaaaaa")
    tried: list[str] = []

    monkeypatch.setattr(
        checks,
        "discover_videos",
        lambda platform, limit=3: ["https://www.youtube.com/shorts/bbbbbbbbbbb"],
    )

    def download_or_gone(url: str) -> DownloadResult:
        tried.append(url)
        if "aaaaaaaaaaa" in url:
            raise Unavailable("Video unavailable")
        return fake_result(tmp_path, "youtube")

    monkeypatch.setattr(checks, "download_video", download_or_gone)

    outcome = checks.run_check("youtube", db)

    assert outcome.ok
    assert tried == [
        "https://www.youtube.com/shorts/aaaaaaaaaaa",
        "https://www.youtube.com/shorts/bbbbbbbbbbb",
    ]


def test_rejected_video_retries_next_candidate(monkeypatch, tmp_path: Path) -> None:
    tried: list[str] = []
    monkeypatch.setattr(
        checks,
        "discover_videos",
        lambda platform, limit=3: [
            "https://www.tiktok.com/@u/video/1",
            "https://www.tiktok.com/@u/video/2",
        ],
    )

    def download_fn(url: str) -> DownloadResult:
        tried.append(url)
        if url.endswith("/1"):
            raise Rejected("photo post", code="photo")
        return fake_result(tmp_path)

    monkeypatch.setattr(checks, "download_video", download_fn)

    outcome = checks.run_check("tiktok")

    assert outcome.ok
    assert tried == ["https://www.tiktok.com/@u/video/1", "https://www.tiktok.com/@u/video/2"]


def test_login_failure_stops_immediately_without_retrying(monkeypatch) -> None:
    tried: list[str] = []
    monkeypatch.setattr(
        checks,
        "discover_videos",
        lambda platform, limit=3: [
            "https://www.youtube.com/shorts/aaaaaaaaaaa",
            "https://www.youtube.com/shorts/bbbbbbbbbbb",
        ],
    )

    def login_fail(url: str) -> DownloadResult:
        tried.append(url)
        raise LoginRequired("Sign in to confirm you're not a bot")

    monkeypatch.setattr(checks, "download_video", login_fail)

    outcome = checks.run_check("youtube")

    assert not outcome.ok
    assert tried == ["https://www.youtube.com/shorts/aaaaaaaaaaa"]


def test_failed_check_is_logged_as_an_error(monkeypatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(checks, "discover_videos", lambda platform, limit=3: ["https://youtu.be/x"])

    def fail(url):
        raise DownloadError("Video unavailable")

    monkeypatch.setattr(checks, "download_video", fail)
    with caplog.at_level(logging.INFO):
        outcome = checks.run_check("youtube")

    assert (outcome.ok, outcome.detail) == (False, "Video unavailable")
    assert caplog.records[-1].levelno == logging.ERROR


def test_crash_is_reported_not_raised(monkeypatch) -> None:
    monkeypatch.setattr(checks, "discover_videos", lambda platform, limit=3: ["https://youtu.be/x"])

    def crash(url):
        raise KeyError("formats")

    monkeypatch.setattr(checks, "download_video", crash)
    outcome = checks.run_check("youtube")
    assert not outcome.ok and "KeyError" in outcome.detail


def test_run_checks_checks_every_platform(monkeypatch) -> None:
    monkeypatch.setattr(checks, "run_check", lambda platform, db=None: platform)
    assert checks.run_checks() == ["tiktok", "youtube"]


def test_last_results_are_kept_for_status(monkeypatch, tmp_path: Path) -> None:
    db = Database(tmp_path / "state.db")
    monkeypatch.setattr(
        checks, "discover_videos", lambda platform, limit=3: ["https://www.tiktok.com/@u/video/1"]
    )
    monkeypatch.setattr(checks, "download_video", lambda url: fake_result(tmp_path))
    checks.run_check("tiktok", db)

    results = checks.last_results(db)

    assert set(results) == {"tiktok"} and results["tiktok"][0] is True


def test_check_logs_do_not_leak_signed_urls(monkeypatch, caplog) -> None:
    monkeypatch.setattr(
        checks, "discover_videos", lambda platform, limit=3: ["https://youtu.be/x?si=tracking"]
    )

    def fail(url):
        raise DownloadError("HTTP Error 403 at https://cdn.example/v.mp4?sig=SECRET&expire=1")

    monkeypatch.setattr(checks, "download_video", fail)
    outcome = checks.run_check("youtube")

    assert "SECRET" not in outcome.detail
    assert "SECRET" not in caplog.text and "tracking" not in caplog.text
