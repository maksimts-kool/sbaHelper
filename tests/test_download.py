"""The yt-dlp engine. yt-dlp itself is replaced by fakes: no network, no ffmpeg."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yt_dlp

from sbahelper import cookies, download, media, texts
from sbahelper.config import settings
from sbahelper.download import (
    Blocked,
    DownloadError,
    LoginRequired,
    Rejected,
    clean_error,
    download_video,
    format_selector,
    parse_count,
    user_error,
    validate,
    video_info,
)

TIKTOK = "https://www.tiktok.com/@user/video/123"
YOUTUBE = "https://youtube.com/shorts/abc123"


def meta(**overrides) -> dict:
    return {
        "title": "Clip",
        "uploader": "Author",
        "duration": 30,
        "width": 720,
        "height": 1280,
        "formats": [{"vcodec": "h264", "width": 720, "height": 1280}],
        **overrides,
    }


# --------------------------------------------------------------------------- #
#  Options                                                                    #
# --------------------------------------------------------------------------- #


def test_selectors_cap_the_short_side_and_the_size() -> None:
    for platform in ("tiktok", "youtube"):
        selector = format_selector(platform)
        assert "[width<=?1080]" in selector
        assert "height<=" not in selector  # vertical video: height is the long side
        assert selector.endswith("/bv*+ba/b/bv*")
    # Plain bytes: yt-dlp reads "50M" as 10^6 and "50MiB" as 2^20 bytes.
    assert "[filesize<45000000]" in format_selector("tiktok")
    assert "[filesize<40000000]" in format_selector("youtube")
    assert "[filesize_approx<40000000]" in format_selector("youtube")


def _select_format(platform: str, formats: list[dict]) -> str:
    opts = {"format": format_selector(platform), "quiet": True, "ignoreconfig": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = {"id": "x", "title": "t", "extractor": platform, "formats": formats}
        return ydl.process_video_result(info, download=False)["format_id"]


def test_youtube_selector_prefers_dash_filesize_over_hls_and_handles_all_layouts() -> None:
    # Direct HTTPS DASH (filesize) is preferred over HLS m3u8 (filesize_approx).
    assert (
        _select_format(
            "youtube",
            [
                {
                    "format_id": "232",
                    "ext": "mp4",
                    "vcodec": "avc1.64001F",
                    "acodec": "none",
                    "width": 576,
                    "height": 1022,
                    "filesize_approx": 5_000_000,
                    "url": "https://x/hls",
                },
                {
                    "format_id": "136",
                    "ext": "mp4",
                    "vcodec": "avc1.64001F",
                    "acodec": "none",
                    "width": 576,
                    "height": 1022,
                    "filesize": 1_800_000,
                    "url": "https://x/dash",
                },
                {
                    "format_id": "140",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "filesize": 500_000,
                    "url": "https://x/a",
                },
            ],
        )
        == "136+140"
    )

    # VP9 + Opus (no H.264, no m4a, filesize only) still selects cleanly.
    assert (
        _select_format(
            "youtube",
            [
                {
                    "format_id": "248",
                    "ext": "webm",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "width": 1080,
                    "height": 1920,
                    "filesize": 5_000_000,
                    "url": "https://x/v",
                },
                {
                    "format_id": "251",
                    "ext": "webm",
                    "vcodec": "none",
                    "acodec": "opus",
                    "filesize": 500_000,
                    "url": "https://x/a",
                },
            ],
        )
        == "248+251"
    )

    # HLS with unknown size and mp4 audio (no m4a, no combined `b` format).
    assert (
        _select_format(
            "youtube",
            [
                {
                    "format_id": "270",
                    "ext": "mp4",
                    "vcodec": "avc1.640028",
                    "acodec": "none",
                    "width": 1080,
                    "height": 1920,
                    "url": "https://x/v",
                },
                {
                    "format_id": "234",
                    "ext": "mp4",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "url": "https://x/a",
                },
            ],
        )
        == "270+234"
    )

    # >1080p-only and silent video-only fall back instead of failing format selection.
    assert (
        _select_format(
            "youtube",
            [
                {
                    "format_id": "313",
                    "ext": "webm",
                    "vcodec": "vp9",
                    "acodec": "none",
                    "width": 2160,
                    "height": 3840,
                    "url": "https://x/v",
                },
                {
                    "format_id": "251",
                    "ext": "webm",
                    "vcodec": "none",
                    "acodec": "opus",
                    "url": "https://x/a",
                },
            ],
        )
        == "313+251"
    )
    assert (
        _select_format(
            "youtube",
            [
                {
                    "format_id": "136",
                    "ext": "mp4",
                    "vcodec": "avc1.64001F",
                    "acodec": "none",
                    "width": 720,
                    "height": 1280,
                    "url": "https://x/v",
                },
            ],
        )
        == "136"
    )


def test_tiktok_prefers_single_file_hevc_over_merged_tracks() -> None:
    assert (
        _select_format(
            "tiktok",
            [
                {
                    "format_id": "bytevc1_720p",
                    "ext": "mp4",
                    "vcodec": "h265",
                    "acodec": "aac",
                    "width": 720,
                    "height": 1280,
                    "filesize": 3_800_000,
                    "url": "https://x/hevc",
                },
                {
                    "format_id": "video_only",
                    "ext": "mp4",
                    "vcodec": "h264",
                    "acodec": "none",
                    "width": 720,
                    "height": 1280,
                    "url": "https://x/v",
                },
                {
                    "format_id": "audio_only",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "aac",
                    "url": "https://x/a",
                },
            ],
        )
        == "bytevc1_720p"
    )


def test_js_runtimes_detects_installed_binaries(monkeypatch, tmp_path: Path) -> None:
    bins = {"bun": "/usr/local/bin/bun", "qjs": "/usr/bin/qjs"}
    monkeypatch.setattr(download.shutil, "which", bins.get)

    assert download.js_runtimes() == {
        "bun": {"path": "/usr/local/bin/bun"},
        "quickjs": {"path": "/usr/bin/qjs"},
    }
    opts = download._options("youtube", tmp_path, None, None)
    assert opts["js_runtimes"] == {
        "bun": {"path": "/usr/local/bin/bun"},
        "quickjs": {"path": "/usr/bin/qjs"},
    }


def test_tiktok_prefers_files_that_already_have_audio() -> None:
    selector = format_selector("tiktok")
    assert "[acodec!=none]" in selector.split("/")[0]
    assert selector.index("[acodec!=none]") < selector.index("+ba")


def test_youtube_prefers_h264() -> None:
    assert "[vcodec^=avc]" in format_selector("youtube").split("/")[0]


def test_options_wire_cookies_and_progress(tmp_path: Path) -> None:
    seen: list[float] = []
    opts = download._options("tiktok", tmp_path, "/c/tiktok.txt", seen.append)
    hook = opts["progress_hooks"][0]

    hook({"status": "downloading", "downloaded_bytes": 25, "total_bytes": 100})
    hook({"status": "downloading", "downloaded_bytes": 5})  # no total yet
    hook({"status": "finished"})

    assert opts["cookiefile"] == "/c/tiktok.txt"
    assert opts["outtmpl"] == str(tmp_path / "video.%(ext)s")
    assert seen == [25.0]
    assert "-generic" not in opts["allowed_extractors"] and "generic" not in str(
        opts["allowed_extractors"]
    )


def test_progress_callback_errors_never_break_the_download(tmp_path: Path) -> None:
    def broken(_: float) -> None:
        raise RuntimeError("UI is gone")

    opts = download._options("youtube", tmp_path, None, broken)
    opts["progress_hooks"][0]({"status": "downloading", "downloaded_bytes": 1, "total_bytes": 2})
    assert "cookiefile" not in opts


# --------------------------------------------------------------------------- #
#  Metadata and validation                                                    #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(1500, 1500), (2.7, 2), ("1.5K", 1500), ("2 M", 2_000_000), ("1,234", 1234), ("many", None)],
)
def test_counts(raw, expected) -> None:
    assert parse_count(raw) == expected


def test_missing_fields_get_placeholders() -> None:
    info = video_info("youtube", {})
    # Placeholders are rendered by `texts`, not stored.
    assert (info.title, info.uploader, info.duration, info.view_count) == ("", "", 0, None)
    assert texts.caption(info).startswith("🎬 <b>Без названия</b>\n👤 Неизвестно")


def test_tiktok_generated_title_is_replaced_by_the_description() -> None:
    info = video_info(
        "tiktok",
        {
            "title": "TikTok video #7234567890",
            "description": "Кот",
            "channel": "cat",
            "play_count": "1.2K",
        },
    )
    assert (info.title, info.uploader, info.view_count) == ("Кот", "cat", 1200)


def test_dimensions_fall_back_to_the_formats() -> None:
    info = video_info("tiktok", {"formats": [{"width": 576, "height": 1024}]})
    assert (info.width, info.height) == (576, 1024)


def test_short_vertical_video_passes() -> None:
    assert validate("youtube", meta()).duration == 30


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"_type": "playlist", "entries": []}, "profile"),
        ({"live_status": "is_live"}, "live"),
        ({"live_status": "was_live"}, "live"),
        ({"formats": [{"vcodec": "none"}, {"vcodec": None}]}, "photo"),
        # Orientation is checked first: the length is not the real problem here.
        ({"width": 1920, "height": 1080, "duration": 1200}, "horizontal"),
        ({"width": 1080, "height": 1080}, "horizontal"),
        ({"duration": 301}, "too long"),
    ],
)
def test_everything_else_is_rejected(overrides: dict, reason: str) -> None:
    with pytest.raises(Rejected, match=reason):
        validate("youtube", meta(**overrides))


def test_unknown_size_and_length_are_allowed() -> None:
    validate("tiktok", meta(width=None, height=None, duration=None, formats=[]))


def test_youtube_storyboards_alone_are_not_misclassified_as_photo() -> None:
    storyboards = [{"ext": "mhtml", "vcodec": "none", "acodec": "none"}]
    assert validate("youtube", meta(formats=storyboards)).duration == 30


# --------------------------------------------------------------------------- #
#  Errors                                                                     #
# --------------------------------------------------------------------------- #


def test_ytdlp_prefixes_are_stripped() -> None:
    assert clean_error("ERROR: [TikTok] 7234: Video unavailable") == "Video unavailable"
    assert clean_error("ERROR: [youtube:tab] abc-1: Private video") == "Private video"
    assert (
        clean_error("WARNING: [youtube] The provided YouTube account cookies are no longer valid.")
        == "The provided YouTube account cookies are no longer valid."
    )


@pytest.mark.parametrize(
    ("message", "kind", "alert"),
    [
        ("ERROR: [TikTok] 1: Unexpected response from webpage request", Blocked, True),
        (
            "ERROR: [TikTok] 1: Your IP address is blocked from accessing this post",
            Blocked,
            True,
        ),
        (
            "ERROR: [youtube] x: Sign in to confirm you're not a bot. Use --cookies",
            LoginRequired,
            True,
        ),
        ("ERROR: getaddrinfo failed", download.NetworkFailure, False),
        ("ERROR: Unsupported URL: https://www.tiktok.com/@u/photo/1", Rejected, False),
        ("ERROR: [youtube] x: Video unavailable", download.Unavailable, False),
        (
            "ERROR: [youtube] x: Private video. Sign in if you've been granted access",
            download.PrivateVideo,
            False,
        ),
        ("ERROR: No suitable extractor found for URL https://x.y", Rejected, False),
        ("ERROR: ffmpeg is not installed", download.ToolMissing, True),
        ("ERROR: [youtube] x: something odd", DownloadError, False),
    ],
)
def test_errors_are_mapped_for_chat(message: str, kind: type, alert: bool) -> None:
    error = user_error(message, TIKTOK)
    assert type(error) is kind
    assert error.alert is alert
    assert "ERROR:" not in error.reason


def test_unknown_errors_show_the_reason() -> None:
    error = user_error("ERROR: [youtube] x: Something new <b>", YOUTUBE)
    assert "<code>Something new &lt;b&gt;</code>" in texts.error_text(error, 45_000_000)


def test_error_reasons_are_redacted() -> None:
    error = user_error("ERROR: HTTP 403 https://rr1.googlevideo.com/videoplayback?sig=abc", YOUTUBE)
    assert "abc" not in error.reason and "sig=" in error.reason


# --------------------------------------------------------------------------- #
#  Extraction retries                                                         #
# --------------------------------------------------------------------------- #


def fake_ydl_factory(monkeypatch, outcomes: list, targets=("chrome-146", "chrome-142")):
    """Each constructed YoutubeDL returns the next outcome from `extract_info`."""
    opened: list[tuple[str, ...]] = []
    monkeypatch.setattr(download, "impersonate_targets", lambda: tuple(targets))
    monkeypatch.setattr(download.Cancel, "sleep", lambda self, seconds: None)

    def factory(opts, *, targets=()):
        opened.append(targets)
        ydl = MagicMock()
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            ydl.extract_info.side_effect = outcome
        else:
            ydl.extract_info.return_value = outcome
        return ydl

    monkeypatch.setattr(download, "_YoutubeDL", factory)
    return opened


def blocked() -> yt_dlp.utils.DownloadError:
    return yt_dlp.utils.DownloadError("ERROR: [TikTok] 1: Unexpected response from webpage request")


def test_network_errors_are_retried(monkeypatch) -> None:
    fake_ydl_factory(
        monkeypatch, [yt_dlp.utils.DownloadError("Connection reset by peer"), {"id": 1}]
    )
    _, info = download._extract(TIKTOK, {})
    assert info == {"id": 1}


def test_network_retries_give_up(monkeypatch) -> None:
    errors = [yt_dlp.utils.DownloadError("Read timed out") for _ in range(download.RETRIES)]
    fake_ydl_factory(monkeypatch, errors)
    with pytest.raises(DownloadError) as caught:
        download._extract(TIKTOK, {})
    assert caught.value.code == "network"


def test_permanent_errors_are_not_retried(monkeypatch) -> None:
    opened = fake_ydl_factory(monkeypatch, [yt_dlp.utils.DownloadError("Video unavailable")])
    with pytest.raises(DownloadError):
        download._extract(TIKTOK, {})
    assert len(opened) == 1


def test_blocked_target_is_swapped_for_the_next(monkeypatch) -> None:
    opened = fake_ydl_factory(monkeypatch, [blocked(), {"id": 1}])
    download._extract(TIKTOK, {})
    assert opened == [("chrome-146", "chrome-142"), ("chrome-142",)]


def test_block_is_reported_when_targets_run_out(monkeypatch) -> None:
    fake_ydl_factory(monkeypatch, [blocked(), blocked()])
    with pytest.raises(Blocked):
        download._extract(TIKTOK, {})


def test_ip_block_does_not_rotate_impersonation_targets(monkeypatch) -> None:
    ip_blocked = yt_dlp.utils.DownloadError(
        "ERROR: [TikTok] 1: Your IP address is blocked from accessing this post"
    )
    opened = fake_ydl_factory(monkeypatch, [ip_blocked])
    with pytest.raises(Blocked):
        download._extract(TIKTOK, {})
    assert len(opened) == 1


def test_any_target_request_uses_our_preferences() -> None:
    with download._YoutubeDL({"quiet": True}, targets=("chrome-131", "firefox-144")) as ydl:
        _, requested = ydl._parse_impersonate_targets(True)
        _, explicit = ydl._parse_impersonate_targets("safari-18.4")
    assert [str(t) for t in requested] == ["chrome-131", "firefox-144"]
    assert [str(t) for t in explicit] == ["safari-18.4"]


# --------------------------------------------------------------------------- #
#  Audio probe                                                                #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ('{"streams":[{"codec_type":"video"},{"codec_type":"audio"}]}', True),
        ('{"streams":[{"codec_type":"video"}]}', False),
        ("not json", None),  # None ≠ False: without ffprobe we cannot say there is no sound
    ],
)
def test_audio_probe(monkeypatch, stdout: str, expected) -> None:
    monkeypatch.setattr(media.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=stdout))
    assert download.has_audio(Path("video.mp4")) is expected


def test_missing_ffprobe_is_inconclusive(monkeypatch) -> None:
    def missing(*args, **kwargs):
        raise FileNotFoundError("ffprobe")

    monkeypatch.setattr(media.subprocess, "run", missing)
    assert download.has_audio(Path("video.mp4")) is None


# --------------------------------------------------------------------------- #
#  download_video                                                             #
# --------------------------------------------------------------------------- #


class FakeYDL:
    """Stands in for the YoutubeDL `_extract` returns; "downloads" a file of `payload`."""

    def __init__(self, opts: dict, payload: bytes | None, hook_updates=()) -> None:
        self.opts = opts
        self.payload = payload
        self.hook_updates = hook_updates

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def process_ie_result(self, info: dict, download: bool) -> None:
        for update in self.hook_updates:
            for hook in self.opts["progress_hooks"]:
                hook(update)
        if self.payload is not None:
            Path(self.opts["outtmpl"].replace("%(ext)s", "mp4")).write_bytes(self.payload)


def probed(**overrides) -> media.MediaInfo:
    fields = {
        "format_names": ("mov", "mp4"),
        "duration": 30.0,
        "width": 720,
        "height": 1280,
        "video_codec": "h264",
        "audio_codec": "aac",
    }
    return media.MediaInfo(**{**fields, **overrides})


@pytest.fixture
def run(monkeypatch):
    def run_download(
        url=YOUTUBE, *, info=None, payload=b"video", probe=None, hook_updates=(), **kwargs
    ):
        seen: dict = {}

        def fake_extract(_url, opts, cancel=None):
            seen["opts"] = opts
            return FakeYDL(opts, payload, hook_updates), info or meta()

        monkeypatch.setattr(download, "_extract", fake_extract)
        monkeypatch.setattr(download.media, "probe", lambda path, timeout=0: probe or probed())
        monkeypatch.setattr(download.media, "moov_after_mdat", lambda path: False)
        return download_video(url, **kwargs), seen

    return run_download


def test_successful_download(run) -> None:
    infos = []
    result, _ = run(info=meta(title="Кот"), on_info=infos.append)

    assert result.path.read_bytes() == b"video"
    assert result.size_bytes == 5
    assert result.info.title == "Кот" and result.info.platform == "youtube"
    assert infos == [result.info]
    result.cleanup()
    assert not result.path.parent.exists()


def test_platform_cookies_are_used(run) -> None:
    settings.cookies_dir.mkdir()
    (settings.cookies_dir / "tiktok.txt").write_text(".tiktok.com\tTRUE\t/\tTRUE\t0\ta\tb\n")

    result, seen = run(TIKTOK)

    assert Path(seen["opts"]["cookiefile"]).parent == settings.cookies_dir
    result.cleanup()


def workdirs() -> set[str]:
    return {p.name for p in settings.temp_dir.glob("sbahelper-*")}


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"info": meta(width=1920, height=1080)}, Rejected),
        ({"payload": None}, DownloadError),
        ({"url": TIKTOK, "probe": probed(audio_codec=None)}, DownloadError),
        ({"probe": probed(video_codec=None)}, download.MediaError),
        ({"probe": probed(duration=5.0)}, download.MediaError),  # 5 s of a 30 s video
        ({"probe": probed(width=1920, height=1080)}, Rejected),  # metadata had it wrong
        ({"hook_updates": [{"status": "downloading", "downloaded_bytes": 46_000_000}]}, Rejected),
    ],
)
def test_failures_leave_no_files(run, kwargs: dict, error: type) -> None:
    before = workdirs()
    with pytest.raises(error):
        run(**kwargs)
    assert workdirs() == before


def test_oversized_file_is_rejected(run, monkeypatch) -> None:
    monkeypatch.setattr(settings, "max_file_size_bytes", 1_000_000)
    with pytest.raises(Rejected, match="too big 1000001 bytes") as caught:
        run(payload=b"x" * 1_000_001)
    assert caught.value.code == "too_big" and caught.value.params["size"] == 1_000_001


def test_exactly_the_limit_is_allowed(run, monkeypatch) -> None:
    monkeypatch.setattr(settings, "max_file_size_bytes", 1_000_000)
    result, _ = run(payload=b"x" * 1_000_000)
    assert result.size_bytes == 1_000_000
    result.cleanup()


def test_estimated_size_rejects_before_downloading(run) -> None:
    info = meta(requested_formats=[{"filesize": 40_000_000}, {"filesize_approx": 15_000_000}])
    with pytest.raises(Rejected) as caught:
        run(info=info, payload=None)
    assert caught.value.code == "too_big"


def test_unknown_estimate_is_not_a_rejection() -> None:
    assert download.estimated_size(meta(requested_formats=[{"filesize": 1}, {}])) is None


def test_silent_youtube_video_is_fine(run) -> None:
    # Only TikTok produces silent merges; YouTube videos may legitimately be silent.
    result, _ = run(probe=probed(audio_codec=None))
    result.cleanup()


def test_real_dimensions_and_duration_come_from_the_file(run) -> None:
    result, _ = run(
        info=meta(width=None, height=None), probe=probed(width=1080, height=1920, duration=29.6)
    )
    assert (result.info.width, result.info.height, result.info.duration) == (1080, 1920, 30)
    result.cleanup()


def test_cancel_stops_the_download_and_cleans_up(run) -> None:
    cancel = download.Cancel()
    cancel.cancel("shutdown")
    before = workdirs()
    with pytest.raises(download.Cancelled):
        run(cancel=cancel)
    assert workdirs() == before


def test_deadline_inside_the_transfer_aborts_it(run) -> None:
    cancel = download.Cancel(deadline=0.0)  # already past
    with pytest.raises(download.TimedOut):
        run(cancel=cancel, hook_updates=[{"status": "downloading", "downloaded_bytes": 1}])


def test_on_info_may_stop_before_downloading(run) -> None:
    def satisfied(info):
        raise download.Satisfied("cached")

    before = workdirs()
    with pytest.raises(download.Satisfied):
        run(on_info=satisfied, payload=None)
    assert workdirs() == before


def test_resolving_to_another_site_is_rejected(run) -> None:
    with pytest.raises(Rejected) as caught:
        run(info=meta(webpage_url="https://example.com/x"))
    assert caught.value.code == "unsupported"


def test_stale_workdirs_are_cleaned_but_foreign_dirs_are_not(tmp_path: Path) -> None:
    ours = download.make_workdir(tmp_path)
    lookalike = tmp_path / "sbahelper-dl-foreign"
    lookalike.mkdir()  # no marker file: not ours
    other = tmp_path / "keep"
    other.mkdir()

    assert download.cleanup_stale_workdirs(tmp_path) == 1
    assert not ours.exists() and lookalike.exists() and other.exists()


def test_recent_workdirs_survive_age_based_cleanup(tmp_path: Path) -> None:
    ours = download.make_workdir(tmp_path)
    assert download.cleanup_stale_workdirs(tmp_path, older_than_sec=3600) == 0
    assert ours.exists()


# --------------------------------------------------------------------------- #
#  Cookie health and refresh                                                  #
# --------------------------------------------------------------------------- #

YOUTUBE_COOKIES = ".youtube.com\tTRUE\t/\tTRUE\t1893456000\tLOGIN_INFO\tlogin\n"


def test_accepted_cookies_are_recorded(run) -> None:
    cookies.import_text(settings.cookies_dir, YOUTUBE_COOKIES)
    result, _ = run()
    result.cleanup()
    health = cookies.health("youtube")
    assert health is not None and health.ok


def test_login_request_is_recorded_only_when_cookies_were_sent(monkeypatch) -> None:
    def asks_to_log_in(url, opts, cancel=None):
        raise LoginRequired("Sign in to confirm you're not a bot")

    monkeypatch.setattr(download, "_extract", asks_to_log_in)
    with pytest.raises(LoginRequired):
        download_video(YOUTUBE)
    assert cookies.health("youtube") is None

    cookies.import_text(settings.cookies_dir, YOUTUBE_COOKIES)
    with pytest.raises(LoginRequired):
        download_video(YOUTUBE)
    health = cookies.health("youtube")
    assert health is not None and not health.ok and "not a bot" in health.reason


def test_refresh_opens_the_page_without_downloading(monkeypatch) -> None:
    cookies.import_text(settings.cookies_dir, YOUTUBE_COOKIES)
    ydl = MagicMock()
    seen: dict = {}

    def fake_extract(url, opts, cancel=None):
        seen["opts"] = opts
        return ydl, meta()

    monkeypatch.setattr(download, "_extract", fake_extract)
    download.refresh(YOUTUBE)

    assert Path(seen["opts"]["cookiefile"]).parent == settings.cookies_dir
    assert seen["opts"]["ignore_no_formats_error"] is True
    assert "format" not in seen["opts"]
    ydl.close.assert_called_once()
    ydl.process_ie_result.assert_not_called()
    assert cookies.health("youtube").ok


def test_silent_cookie_invalidation_warning_records_unhealthy_and_alerts(
    monkeypatch, caplog
) -> None:
    cookies.import_text(settings.cookies_dir, YOUTUBE_COOKIES)
    warning = "WARNING: [youtube] The provided YouTube account cookies are no longer valid."

    def fake_extract(url, opts, cancel=None):
        opts["logger"].warning(warning)
        return FakeYDL(opts, b"video"), meta()

    monkeypatch.setattr(download, "_extract", fake_extract)
    monkeypatch.setattr(download.media, "probe", lambda path, timeout=0: probed())
    monkeypatch.setattr(download.media, "moov_after_mdat", lambda path: False)

    with caplog.at_level("ERROR", logger="sbahelper.download"):
        result = download_video(YOUTUBE)
    result.cleanup()

    health = cookies.health("youtube")
    assert health is not None and not health.ok and "no longer valid" in health.reason
    assert any("Send fresh cookies" in record.getMessage() for record in caplog.records)


def test_invalid_cookies_turn_extraction_failure_into_login_required(monkeypatch) -> None:
    cookies.import_text(settings.cookies_dir, YOUTUBE_COOKIES)

    def fake_extract(url, opts, cancel=None):
        opts["logger"].warning(
            "WARNING: [youtube] The provided YouTube account cookies are no longer valid."
        )
        raise DownloadError("Requested format is not available.")

    monkeypatch.setattr(download, "_extract", fake_extract)
    with pytest.raises(LoginRequired, match="no longer valid"):
        download_video(YOUTUBE)
    health = cookies.health("youtube")
    assert health is not None and not health.ok


def test_refresh_raises_login_required_when_cookies_warn_invalid(monkeypatch) -> None:
    cookies.import_text(settings.cookies_dir, YOUTUBE_COOKIES)
    ydl = MagicMock()

    def fake_extract(url, opts, cancel=None):
        opts["logger"].warning(
            "WARNING: [youtube] The provided YouTube account cookies are no longer valid."
        )
        return ydl, meta()

    monkeypatch.setattr(download, "_extract", fake_extract)
    with pytest.raises(LoginRequired, match="no longer valid"):
        download.refresh(YOUTUBE)
    ydl.close.assert_called_once()
    health = cookies.health("youtube")
    assert health is not None and not health.ok


def test_refresh_without_cookies_does_nothing(monkeypatch) -> None:
    monkeypatch.setattr(download, "_extract", MagicMock(side_effect=AssertionError))
    download.refresh(YOUTUBE)


# --------------------------------------------------------------------------- #
#  Random video discovery                                                     #
# --------------------------------------------------------------------------- #


def test_discover_videos_filters_tiktok_photos_and_long_videos(monkeypatch) -> None:
    entries = [
        {"id": "1", "url": "https://www.tiktok.com/@u/video/1", "duration": None},  # photo post
        {"id": "2", "url": "https://www.tiktok.com/@u/video/2", "duration": 0},  # photo post
        {"id": "3", "url": "https://www.tiktok.com/@u/video/3", "duration": 999},  # too long
        {"id": "4", "url": "https://www.tiktok.com/@u/video/4", "duration": 25},
        {"id": "5", "duration": 15},  # id fallback
    ]
    seen_opts: dict = {}

    def fake_extract(source, opts, cancel=None):
        seen_opts.update(opts)
        return FakeYDL(opts, None), {"entries": iter(entries)}

    monkeypatch.setattr(download, "_extract", fake_extract)
    urls = download.discover_videos("tiktok", limit=5)

    assert set(urls) == {
        "https://www.tiktok.com/@u/video/4",
        "https://www.tiktok.com/@_/video/5",
    }
    assert seen_opts["extract_flat"] is True
    assert "noplaylist" not in seen_opts


def test_discover_videos_falls_back_to_second_source(monkeypatch) -> None:
    calls: list[str] = []

    def fake_extract(source, opts, cancel=None):
        calls.append(source)
        if len(calls) == 1:
            raise DownloadError("temporary listing failure")
        return FakeYDL(opts, None), {
            "entries": [{"id": "abcdefghijk", "url": "https://www.youtube.com/shorts/abcdefghijk"}]
        }

    monkeypatch.setattr(download, "_extract", fake_extract)
    assert download.discover_videos("youtube", limit=3) == [
        "https://www.youtube.com/shorts/abcdefghijk"
    ]
    assert len(calls) == 2


def test_discover_videos_raises_when_all_sources_fail(monkeypatch) -> None:
    def fail(source, opts, cancel=None):
        raise Blocked("waf")

    monkeypatch.setattr(download, "_extract", fail)
    with pytest.raises(Blocked):
        download.discover_videos("tiktok")


def test_discover_videos_raises_when_sources_yield_nothing(monkeypatch) -> None:
    monkeypatch.setattr(
        download,
        "_extract",
        lambda source, opts, cancel=None: (FakeYDL(opts, None), {"entries": []}),
    )
    with pytest.raises(DownloadError, match="no youtube videos found"):
        download.discover_videos("youtube")
