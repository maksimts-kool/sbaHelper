"""Smoke checks: download a random video per platform and throw it away.

Run shortly after startup and on the admin /check command. Candidates come from
the bot's own video cache first, falling back to live discovery via yt-dlp when
the cache has none (or cached videos were removed). They exercise the same path
as a real link (extraction, format selection, ffmpeg merge, media checks), so a
broken extractor, rejected cookies or a missing ffmpeg shows up right away.
Failures are logged at ERROR and reach the admins. The last result per platform
is kept in the database for /status.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

from sbahelper.db import Database
from sbahelper.download import (
    DownloadError,
    DownloadResult,
    PrivateVideo,
    Rejected,
    Unavailable,
    discover_videos,
    download_video,
)
from sbahelper.links import PLATFORM_HOSTS, url_from_key
from sbahelper.redact import safe_url

log = logging.getLogger(__name__)

PLATFORMS = tuple(PLATFORM_HOSTS)
# Candidates tried per platform before giving up on video-specific failures.
CHECK_ATTEMPTS = 3
# Errors that belong to one specific video (deleted, private, photo…) rather than the bot.
_VIDEO_ERRORS = (Unavailable, PrivateVideo, Rejected)


@dataclass(frozen=True, slots=True)
class CheckResult:
    platform: str
    ok: bool
    detail: str


def _state_key(platform: str) -> str:
    return f"check:{platform}"


def save_result(db: Database | None, result: CheckResult) -> None:
    if db is None:
        return
    value = json.dumps({"ok": result.ok, "at": datetime.now(UTC).isoformat()})
    try:
        db.set_state(_state_key(result.platform), value)
    except sqlite3.Error as error:
        log.warning("Check result not saved. Platform=%s Error=%s", result.platform, error)


def last_results(db: Database | None) -> dict[str, tuple[bool, datetime]]:
    results: dict[str, tuple[bool, datetime]] = {}
    if db is None:
        return results
    for platform in PLATFORMS:
        try:
            raw = db.get_state(_state_key(platform))
            if raw:
                data = json.loads(raw)
                results[platform] = (bool(data["ok"]), datetime.fromisoformat(data["at"]))
        except (sqlite3.Error, ValueError, KeyError, TypeError) as error:
            log.debug("Check result unreadable. Platform=%s Error=%s", platform, error)
    return results


def cached_urls(db: Database | None, platform: str, *, limit: int = CHECK_ATTEMPTS) -> list[str]:
    """Random video URLs previously cached for `platform`."""
    if db is None or limit <= 0:
        return []
    try:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT video_key FROM video_cache WHERE platform = ? "
                "ORDER BY RANDOM() LIMIT ?",
                (platform, limit),
            ).fetchall()
    except sqlite3.Error as error:
        log.debug("Cached check candidates unreadable. Platform=%s Error=%s", platform, error)
        return []
    urls: list[str] = []
    for (key,) in rows:
        if url := url_from_key(str(key)):
            urls.append(url)
    return urls


def iter_check_urls(
    platform: str, db: Database | None = None, *, limit: int = CHECK_ATTEMPTS
) -> Iterator[str]:
    """Yield up to `limit` random candidate URLs: DB cache first, then live discovery."""
    seen: set[str] = set()
    # Keep at least one slot for live discovery if every cached candidate is gone.
    cache_limit = max(1, limit - 1) if limit > 1 else limit
    for url in cached_urls(db, platform, limit=cache_limit):
        if url not in seen:
            seen.add(url)
            yield url
    if len(seen) < limit:
        for url in discover_videos(platform, limit=limit):
            if url not in seen:
                seen.add(url)
                yield url
                if len(seen) >= limit:
                    return


def _finish_ok(
    platform: str, result: DownloadResult, started: float, db: Database | None
) -> CheckResult:
    result.cleanup()
    elapsed = time.monotonic() - started
    size_mb = result.size_bytes / 1_000_000
    log.info(
        "Check passed. Platform=%s Size=%d Time=%.1fs Video=%s",
        platform,
        result.size_bytes,
        elapsed,
        result.info.key,
    )
    outcome = CheckResult(
        platform, True, f"{result.info.title} ({size_mb:.1f} MB, {elapsed:.0f} s)"
    )
    save_result(db, outcome)
    return outcome


def _finish_error(
    platform: str, url: str, error: DownloadError, db: Database | None
) -> CheckResult:
    if url:
        log.error(
            "Check failed. Platform=%s URL=%s Code=%s Error=%s",
            platform,
            safe_url(url),
            error.code,
            error.reason,
        )
    else:
        log.error("Check failed. Platform=%s Code=%s Error=%s", platform, error.code, error.reason)
    outcome = CheckResult(platform, False, error.reason)
    save_result(db, outcome)
    return outcome


def run_check(platform: str, db: Database | None = None) -> CheckResult:
    started = time.monotonic()
    last_error: DownloadError | None = None
    last_url = ""
    current_url = ""
    try:
        for url in iter_check_urls(platform, db):
            current_url = last_url = url
            try:
                result = download_video(url)
            except _VIDEO_ERRORS as error:
                last_error = error
                current_url = ""
                log.debug(
                    "Check video unusable, trying another. Platform=%s URL=%s Code=%s Error=%s",
                    platform,
                    safe_url(url),
                    error.code,
                    error.reason,
                )
                continue
            return _finish_ok(platform, result, started, db)
    except DownloadError as error:
        return _finish_error(platform, current_url, error, db)
    except Exception as error:
        log.exception("Check crashed. Platform=%s URL=%s", platform, safe_url(current_url))
        outcome = CheckResult(platform, False, f"{type(error).__name__}: {error}")
        save_result(db, outcome)
        return outcome

    error = last_error or DownloadError(f"no {platform} videos found")
    return _finish_error(platform, last_url, error, db)


def run_checks(db: Database | None = None) -> list[CheckResult]:
    """Check every supported platform with a random video."""
    return [run_check(platform, db) for platform in PLATFORMS]
