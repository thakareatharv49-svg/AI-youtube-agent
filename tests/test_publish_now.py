import pytest
from contextlib import asynccontextmanager
from fastapi.testclient import TestClient
from app.database import connect


@pytest.fixture
def app_client(tmp_path,monkeypatch):
    import app.main as main
    import app.database as database
    import app.queue_service as queue_service
    database.DB_PATH=tmp_path/'publish-now-test.db'
    main.STORAGE=tmp_path/'videos'
    main.STORAGE.mkdir()
    main.init_db()
    @asynccontextmanager
    async def no_background_worker(application):
        yield
    main.app.router.lifespan_context=no_background_worker
    queue_service.set_setting('analysis_paused','1')
    queue_service.set_setting('publishing_paused','1')
    with TestClient(main.app) as client:
        yield client


from app.database import connect


def _approved_video(tmp_path):
    media=tmp_path/'ready.mp4'
    media.write_bytes(b'video')
    with connect() as db:
        db.execute("INSERT INTO channels(channel_id,channel_name,encrypted_credentials) VALUES(?,?,?)",
                   ('UC-now','Immediate Channel','encrypted-token'))
        cur=db.execute("""INSERT INTO videos(filename,stored_path,source,channel_id,title,description,
            approved,status,visibility,made_for_kids,contains_synthetic_media,contains_paid_promotion)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            ('ready.mp4',str(media),'computer_upload','UC-now','Ready title','Ready description',
             1,'approved','private',0,0,0))
        video_id=cur.lastrowid
        db.commit()
    return video_id


def test_publish_now_publishes_approved_video_immediately(app_client,tmp_path,monkeypatch):
    import app.main as main
    import app.integrations.youtube as youtube
    video_id=_approved_video(tmp_path)
    calls={}
    class FakePublisher:
        def publish(self,**kwargs):
            calls.update(kwargs)
            return 'youtube-now-id'
    monkeypatch.setattr(youtube,'YouTubePublisher',FakePublisher)
    response=app_client.post(f'/videos/{video_id}/publish-now',follow_redirects=False)
    assert response.status_code==303
    assert calls['channel_id']=='UC-now'
    assert calls['title']=='Ready title'
    with connect() as db:
        saved=db.execute('SELECT status,youtube_video_id,youtube_url FROM videos WHERE id=?',(video_id,)).fetchone()
    assert saved['status']=='published'
    assert saved['youtube_video_id']=='youtube-now-id'
    assert saved['youtube_url']=='https://www.youtube.com/watch?v=youtube-now-id'


def test_publish_now_rejects_video_already_in_scheduled_queue(app_client,tmp_path,monkeypatch):
    import app.main as main
    from datetime import datetime,timedelta
    video_id=_approved_video(tmp_path)
    future=(datetime.now()+timedelta(days=1)).isoformat(timespec='seconds')
    with connect() as db:
        db.execute("INSERT INTO publishing_queue(video_id,status,position,scheduled_at) VALUES(?,'scheduled',1,?)",(video_id,future))
        db.commit()
    response=app_client.post(f'/videos/{video_id}/publish-now',follow_redirects=False)
    assert response.status_code==409
    assert 'already in the publishing queue' in response.text


def test_publish_now_requires_explicit_approval(app_client,tmp_path):
    media=tmp_path/'unapproved.mp4'
    media.write_bytes(b'video')
    with connect() as db:
        cur=db.execute("INSERT INTO videos(filename,stored_path,source,status) VALUES(?,?,?,?)",
                       ('unapproved.mp4',str(media),'computer_upload','awaiting_approval'))
        video_id=cur.lastrowid
        db.commit()
    response=app_client.post(f'/videos/{video_id}/publish-now',follow_redirects=False)
    assert response.status_code==400
