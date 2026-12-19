from datetime import datetime, timedelta
from app.database import connect
from app.queue_service import enqueue_analysis, enqueue_publishing, set_setting, process_analysis_once
import pytest
from contextlib import asynccontextmanager
from fastapi.testclient import TestClient


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    import app.main as main
    import app.database as database
    import app.queue_service as queue_service
    database.DB_PATH = tmp_path / 'queue-test.db'
    main.STORAGE = tmp_path / 'videos'
    main.STORAGE.mkdir()
    main.init_db()
    @asynccontextmanager
    async def no_background_worker(application):
        yield
    main.app.router.lifespan_context = no_background_worker
    set_setting('analysis_paused', '1')
    set_setting('publishing_paused', '1')
    analysis_result = lambda path, filename, video_type: {
        'title': 'A genuinely analyzed title', 'description': 'A content-specific description.',
        'tags': ['demo', 'video'], 'summary': 'A test scene.',
        'title_options': [], 'key_moments': [], 'provider': 'test model',
        'duration': 5, 'transcript': ''}
    monkeypatch.setattr(queue_service, 'analyze_video', lambda path, filename, video_type, progress_callback=None: analysis_result(path, filename, video_type))
    with TestClient(main.app) as client:
        yield client


def test_queue_tables_are_created_and_persist(app_client):
    with connect() as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'analysis_queue', 'publishing_queue', 'queue_settings'} <= tables


def test_analysis_queue_respects_pause_and_processes_item(app_client, tmp_path):
    video = tmp_path / 'queued.mp4'
    video.write_bytes(b'video')
    with connect() as db:
        cur = db.execute("INSERT INTO videos(filename,stored_path,source,video_type,title,status) VALUES(?,?,?,?,?,?)",
                         ('queued.mp4', str(video), 'computer_upload', 'short', 'Pending', 'analysis_queued'))
        video_id = cur.lastrowid
        db.commit()
    enqueue_analysis(video_id)
    set_setting('analysis_paused', '1')
    assert process_analysis_once() is False
    set_setting('analysis_paused', '0')
    process_analysis_once()
    with connect() as db:
        queue = db.execute("SELECT status FROM analysis_queue WHERE video_id=?", (video_id,)).fetchone()
        saved = db.execute("SELECT status,title FROM videos WHERE id=?", (video_id,)).fetchone()
    assert queue['status'] == 'completed'
    assert saved['status'] == 'awaiting_approval'
    with connect() as db:
        progress = db.execute("SELECT stage,progress,progress_message,started_at FROM analysis_queue WHERE video_id=?", (video_id,)).fetchone()
    assert progress['stage'] == 'completed'
    assert progress['progress'] == 100
    assert progress['progress_message'] == 'Analysis completed; ready for review'
    assert progress['started_at'] is not None
    assert saved['title'] == 'A genuinely analyzed title'


def test_analysis_progress_endpoint_exposes_each_video(app_client, tmp_path):
    for filename in ('one.mp4', 'two.mp4'):
        path = tmp_path / filename
        path.write_bytes(b'video')
        with connect() as db:
            cur = db.execute("INSERT INTO videos(filename,stored_path,source,status) VALUES(?,?,?,?)",
                             (filename, str(path), 'computer_upload', 'analysis_queued'))
            video_id = cur.lastrowid
            db.commit()
        enqueue_analysis(video_id)
    response = app_client.get('/api/analysis-progress')
    assert response.status_code == 200
    payload = response.json()
    assert len(payload['items']) == 2
    assert {item['filename'] for item in payload['items']} == {'one.mp4', 'two.mp4'}
    assert all(item['status'] == 'queued' and item['progress'] == 0 for item in payload['items'])


def test_publishing_queue_rejects_unapproved_and_schedules_approved(app_client, tmp_path):
    media = tmp_path / 'approved.mp4'
    media.write_bytes(b'video')
    with connect() as db:
        db.execute("INSERT INTO channels(channel_id,channel_name,encrypted_credentials) VALUES(?,?,?)", ('UC-test','Test Channel','encrypted'))
        cur = db.execute("INSERT INTO videos(filename,stored_path,source,title,description,approved,status,channel_id,made_for_kids,contains_synthetic_media,contains_paid_promotion) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         ('approved.mp4', str(media), 'computer_upload', 'Reviewed title', 'Reviewed description', 1, 'approved','UC-test',0,0,0))
        approved_id = cur.lastrowid
        cur = db.execute("INSERT INTO videos(filename,source,title,description,approved,status) VALUES(?,?,?,?,?,?)",
                         ('unapproved.mp4', 'computer_upload', 'Pending title', 'Pending description', 0, 'awaiting_approval'))
        unapproved_id = cur.lastrowid
        db.commit()
    future = (datetime.now() + timedelta(days=1)).isoformat(timespec='seconds')
    accepted = enqueue_publishing([approved_id, unapproved_id], future)
    assert accepted == [approved_id]
    with connect() as db:
        rows = db.execute("SELECT video_id,status,scheduled_at FROM publishing_queue").fetchall()
    assert len(rows) == 1
    assert rows[0]['video_id'] == approved_id
    assert rows[0]['status'] == 'scheduled'
    assert rows[0]['scheduled_at'] == future


def test_bulk_upload_accepts_multiple_files(app_client):
    response = app_client.post('/upload', files=[
        ('files', ('one.mp4', b'video-one', 'video/mp4')),
        ('files', ('two.mp4', b'video-two', 'video/mp4')),
    ], data={'video_type': 'short'}, follow_redirects=False)
    assert response.status_code == 303
    with connect() as db:
        count = db.execute("SELECT COUNT(*) FROM videos WHERE source='computer_upload'").fetchone()[0]
    assert count == 2
