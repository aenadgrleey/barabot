import os
from datetime import timedelta

from barabot.domains.scraper.photo_cleanup import PhotoCleaner

NOW = 1_800_000_000.0
DAY = 86400


def write(path, age_days):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"jpeg")
    os.utime(path, (NOW - age_days * DAY, NOW - age_days * DAY))
    return path


def test_deletes_only_listing_photos_past_the_keep_window(tmp_path):
    old = write(tmp_path / "1-x.jpg", 4)
    stale_part = write(tmp_path / "2-x.jpg.part", 4)
    fresh = write(tmp_path / "3-x.jpg", 1)
    avatar = write(tmp_path / "chat-photos" / "9.jpg", 30)
    other = write(tmp_path / "notes.txt", 30)

    deleted = PhotoCleaner(tmp_path, backfill_hours=24, keep=timedelta(days=3)).clean(now=NOW)

    assert deleted == 2
    assert not old.exists() and not stale_part.exists()
    assert fresh.exists() and avatar.exists() and other.exists()


def test_keeps_the_whole_backfill_window_when_it_is_longer(tmp_path):
    photo = write(tmp_path / "1-x.jpg", 4)
    assert PhotoCleaner(tmp_path, backfill_hours=24 * 5, keep=timedelta(days=3)).clean(now=NOW) == 0
    assert photo.exists()


def test_a_missing_media_directory_is_not_an_error(tmp_path):
    assert PhotoCleaner(tmp_path / "media", backfill_hours=24).clean(now=NOW) == 0
