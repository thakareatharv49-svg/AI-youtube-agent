from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from fastapi.testclient import TestClient
import pytest

from app.database import connect
from app.queue_service import process_publish_once, set_setting
from app.time_utils import IST


@pytest.fixture
def scheduling_app(tmp_path):
    import app.main as main
    import app.database as database
    database.DB_PATH = tmp_path / "schedule-test.db"
    main.STORAGE = tmp_path / "videos"
    main.STORAGE.mkdir()
    main.init_db()

    @asynccontextmanager
    async def no_background_worker(application):
        yield

    main.app.router.lifespan_context = no_background_worker
    with TestClient(main.app) as client:
        yield client


def _scheduled_video(tmp_path, scheduled_at):
    media = tmp_path / "scheduled.mp4"
    media.write_bytes(b"video")
    with connect() as db:
        db.execute(
            "INSERT INTO channels(channel_id,channel_name,encrypted_credentials) VALUES(?,?,?)",
            ("UC-scheduled", "Schedule Test Channel", "encrypted-token"),
        )
        cur = db.execute(
            """INSERT INTO videos(filename,stored_path,source,channel_id,title,description,
               approved,status,visibility,made_for_kids,contains_synthetic_media,contains_paid_promotion)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("scheduled.mp4", str(media), "computer_upload", "UC-scheduled",
             "Scheduled title", "Scheduled description", 1, "approved", "private", 0, 0, 0),
        )
        video_id = cur.lastrowid
        db.execute(
            "INSERT INTO publishing_queue(video_id,status,position,scheduled_at) VALUES(?,'scheduled',1,?)",
            (video_id, scheduled_at),
        )
        db.commit()
    return video_id


def test_future_schedule_waits_until_due(scheduling_app, tmp_path, monkeypatch):
    import app.integrations.youtube as youtube

    calls = []
    class FakePublisher:
        def publish(self, **kwargs):
            calls.append(kwargs)
            return "should-not-publish-yet"

    monkeypatch.setattr(youtube, "YouTubePublisher", FakePublisher)
    future = (datetime.now(IST) + timedelta(hours=2)).replace(tzinfo=None).isoformat(timespec="seconds")
    _scheduled_video(tmp_path, future)
    set_setting("publishing_paused", "0")

    assert process_publish_once() is False
    assert calls == []


def test_due_schedule_publishes_and_records_youtube_url(scheduling_app, tmp_path, monkeypatch):
    import app.integrations.youtube as youtube

    calls = []
    class FakePublisher:
        def publish(self, **kwargs):
            calls.append(kwargs)
            return "scheduled-youtube-id"

    monkeypatch.setattr(youtube, "YouTubePublisher", FakePublisher)
    due = (datetime.now(IST) - timedelta(minutes=1)).replace(tzinfo=None).isoformat(timespec="seconds")
    video_id = _scheduled_video(tmp_path, due)
    set_setting("publishing_paused", "0")

    assert process_publish_once() is True
    assert len(calls) == 1
    assert calls[0]["channel_id"] == "UC-scheduled"
    with connect() as db:
        video = db.execute("SELECT status,youtube_video_id,youtube_url FROM videos WHERE id=?", (video_id,)).fetchone()
        queue = db.execute("SELECT status FROM publishing_queue WHERE video_id=?", (video_id,)).fetchone()
    assert video["status"] == "published"
    assert video["youtube_video_id"] == "scheduled-youtube-id"
    assert video["youtube_url"] == "https://www.youtube.com/watch?v=scheduled-youtube-id"
    assert queue["status"] == "completed"


def test_paused_schedule_does_not_publish(scheduling_app, tmp_path, monkeypatch):
    import app.integrations.youtube as youtube

    class FakePublisher:
        def publish(self, **kwargs):
            pytest.fail("Publisher must not be called while publishing is paused")

    monkeypatch.setattr(youtube, "YouTubePublisher", FakePublisher)
    due = (datetime.now().astimezone() - timedelta(minutes=1)).replace(tzinfo=None).isoformat(timespec="seconds")
    _scheduled_video(tmp_path, due)
    set_setting("publishing_paused", "1")

    assert process_publish_once() is False
    with connect() as db:
        row = db.execute("SELECT status FROM publishing_queue").fetchone()
    assert row["status"] == "scheduled"
