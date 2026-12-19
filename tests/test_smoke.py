import os
import subprocess
from pathlib import Path
import pytest
from contextlib import asynccontextmanager
from fastapi.testclient import TestClient

@pytest.fixture
def app_client(tmp_path, monkeypatch):
    import app.main as main
    import app.database as database
    database.DB_PATH = tmp_path / 'test.db'
    main.STORAGE = tmp_path / 'videos'
    main.STORAGE.mkdir()
    main.init_db()
    @asynccontextmanager
    async def no_background_worker(application):
        yield
    main.app.router.lifespan_context = no_background_worker
    analysis_result = lambda path, filename, video_type, progress_callback=None: {
        'title': 'A genuinely analyzed title', 'description': 'A content-specific description.',
        'tags': ['demo', 'video'], 'summary': 'The sampled clip shows a test scene.',
        'title_options': ['Alternative one', 'Alternative two'], 'key_moments': [],
        'provider': 'test model', 'duration': 5, 'transcript': ''}
    monkeypatch.setattr(main, 'analyze_video', analysis_result)
    import app.queue_service as queue_service
    monkeypatch.setattr(queue_service, 'analyze_video', analysis_result)
    with TestClient(main.app) as client:
        yield client

def test_dashboard_and_static_assets(app_client):
    response = app_client.get('/')
    assert response.status_code == 200
    assert 'Publishing dashboard' in response.text
    assert 'YouTube channels' in response.text
    assert app_client.get('/static/style.css').status_code == 200

def test_upload_edit_approve_and_delete(app_client):
    response = app_client.post('/upload', files={'file': ('sample.mp4', b'test video bytes', 'video/mp4')}, data={'video_type': 'short'}, follow_redirects=False)
    assert response.status_code == 303
    detail_url = response.headers['location']
    import app.queue_service as queue_service
    queue_service.process_analysis_once()
    detail = app_client.get(detail_url)
    assert detail.status_code == 200
    assert 'A genuinely analyzed title' in detail.text
    assert 'Alternative one' in detail.text
    video_id = detail_url.rsplit('/', 1)[1]
    assert app_client.post(f'/videos/{video_id}/metadata', data={'title': 'Edited title', 'description': 'Edited description', 'channel_id': '', 'visibility': 'private', 'made_for_kids': 'no', 'contains_synthetic_media': 'yes', 'contains_paid_promotion': 'no'}, follow_redirects=False).status_code == 303
    saved = app_client.get(detail_url)
    assert 'name="made_for_kids"' in saved.text
    assert 'name="contains_synthetic_media"' in saved.text
    assert 'name="contains_paid_promotion"' in saved.text
    import app.database as database
    with database.connect() as db:
        stored = db.execute('SELECT made_for_kids,contains_synthetic_media,contains_paid_promotion FROM videos WHERE id=?', (video_id,)).fetchone()
    assert tuple(stored) == (0, 1, 0)
    assert app_client.post(f'/videos/{video_id}/approve', follow_redirects=False).status_code == 303
    # Even approved metadata cannot publish without a connected/selected channel.
    from datetime import datetime, timedelta
    future = (datetime.now() + timedelta(days=1)).isoformat(timespec='minutes')
    assert app_client.post(f'/videos/{video_id}/publish', data={'scheduled_at': future}, follow_redirects=False).status_code == 400
    assert app_client.post(f'/videos/{video_id}/delete', follow_redirects=False).status_code == 303

def test_google_oauth_requires_credentials(app_client, monkeypatch):
    monkeypatch.delenv('GOOGLE_CLIENT_ID', raising=False)
    monkeypatch.delenv('GOOGLE_CLIENT_SECRET', raising=False)
    assert app_client.get('/oauth/google/start').status_code == 400

def test_real_ffmpeg_frame_extraction_and_analysis(tmp_path, monkeypatch):
    import imageio_ffmpeg
    import app.services as services
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    video = tmp_path / 'visual-test.mp4'
    result = subprocess.run([ffmpeg, '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=320x240:d=4:r=10', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(video)], capture_output=True)
    assert result.returncode == 0
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.setattr(services, '_ollama_analyze', lambda frames, transcript, filename, video_type, frame_times, progress_callback=None: {
        'recommended_title': 'Blue scene explained', 'description': 'The sampled frames show a blue scene.',
        'tags': ['blue', 'scene'], 'hashtags': ['BlueScene'], 'content_summary': 'A blue scene is visible.',
        'title_options': ['Blue scene explained', 'A closer look at the blue scene'], 'key_moments': []})
    result = services.analyze_video(str(video), 'misleading_filename.mp4', 'short')
    assert result['title'] == 'Blue scene explained'
    assert result['provider'].startswith('Local Ollama')
    assert len(result['title_options']) == 2


def test_google_oauth_pkce_verifier_is_passed_into_flow_constructor(app_client, monkeypatch):
    import app.main as main

    instances = []
    class FakeCredentials:
        def to_json(self):
            return '{"token":"fake"}'

    class FakeFlow:
        def __init__(self, state=None, code_verifier=None):
            self.state = state
            self.code_verifier = code_verifier
            self.credentials = FakeCredentials()
            self.received = None
            instances.append(self)
        def authorization_url(self, **kwargs):
            assert kwargs['code_challenge_method'] == 'S256'
            assert self.code_verifier and len(self.code_verifier) >= 43
            return 'https://accounts.google.test/authorize', 'test-state'
        def fetch_token(self, **kwargs):
            self.received = kwargs
            assert kwargs['code'] == 'test-code'
            assert self.code_verifier

    monkeypatch.setattr(main, 'oauth_ready', lambda: True)
    monkeypatch.setattr(
        main, 'google_flow',
        lambda state=None, code_verifier=None: FakeFlow(state, code_verifier)
    )
    monkeypatch.setattr(main, 'fetch_channels', lambda creds: [{
        'channel_id': 'UC-test', 'channel_name': 'Test Channel', 'thumbnail_url': ''
    }])
    monkeypatch.setattr(main, 'encrypt_credentials', lambda value: 'encrypted-test')

    start = app_client.get('/oauth/google/start', follow_redirects=False)
    assert start.status_code == 307
    assert len(instances) == 1
    verifier = instances[0].code_verifier
    assert verifier

    callback = app_client.get(
        '/oauth/google/callback?state=test-state&code=test-code',
        follow_redirects=False
    )
    assert callback.status_code == 307
    assert len(instances) == 2
    # Critical regression: verifier is injected at Flow construction, not assigned later.
    assert instances[1].code_verifier == verifier
    assert instances[1].state == 'test-state'
    assert instances[1].received == {'code': 'test-code'}


def test_google_flow_constructs_library_flow_with_pkce_verifier(monkeypatch):
    import sys
    import types
    import app.main as main

    captured = {}
    class FakeLibraryFlow:
        @classmethod
        def from_client_config(cls, config, **kwargs):
            captured['config'] = config
            captured['kwargs'] = kwargs
            return types.SimpleNamespace(redirect_uri=None)

    package = types.ModuleType('google_auth_oauthlib')
    flow_module = types.ModuleType('google_auth_oauthlib.flow')
    flow_module.Flow = FakeLibraryFlow
    package.flow = flow_module
    monkeypatch.setitem(sys.modules, 'google_auth_oauthlib', package)
    monkeypatch.setitem(sys.modules, 'google_auth_oauthlib.flow', flow_module)
    monkeypatch.setenv('GOOGLE_CLIENT_ID', 'test-client-id')
    monkeypatch.setenv('GOOGLE_CLIENT_SECRET', 'test-client-secret')

    verifier = 'v' * 64
    result = main.google_flow(state='test-state', code_verifier=verifier)

    assert result.redirect_uri == 'http://127.0.0.1:8000/oauth/google/callback'
    assert captured['kwargs']['state'] == 'test-state'
    assert captured['kwargs']['code_verifier'] == verifier


def test_ollama_uses_single_image_requests_then_text_model(monkeypatch):
    import app.services as services

    calls = []
    class FakeResponse:
        ok = True
        status_code = 200
        reason = "OK"
        text = ""
        def __init__(self, content):
            self.content = content
        def json(self):
            return {"message": {"content": self.content}}

    def fake_post(url, json, timeout):
        calls.append((json["model"], json["messages"][0].get("images")))
        if json["model"] == "moondream":
            assert len(json["messages"][0]["images"]) == 1
            if json["messages"][0]["images"][0] == "frame-b":
                return FakeResponse("")
            return FakeResponse("A person is speaking in front of a camera.")
        assert json["model"] == "llama3.2"
        assert "VISUAL OBSERVATIONS FROM THE ACTUAL VIDEO FRAMES" in json["messages"][0]["content"]
        assert "frame-b" not in json["messages"][0]["content"]
        assert json["messages"][0]["content"].count("A person is speaking") == 3
        return FakeResponse(json_module.dumps({
            "recommended_title": "A person explains a topic",
            "title_options": ["A person explains a topic"],
            "description": "A person speaks directly to the camera.",
            "tags": ["talking", "explainer"],
            "hashtags": ["Explainer"],
            "content_summary": "A person speaks to camera.",
            "key_moments": []
        }))

    import json as json_module
    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setenv("OLLAMA_VISION_MODEL", "moondream")
    monkeypatch.setenv("OLLAMA_TEXT_MODEL", "llama3.2")
    frames = ["frame-a", "frame-b", "frame-c", "frame-d"]
    result = services._ollama_analyze(frames, "", "clip.mp4", "short", [0, 1, 2, 3])
    assert result["recommended_title"] == "A person explains a topic"
    assert len([c for c in calls if c[0] == "moondream"]) == 4
    assert calls[-1] == ("llama3.2", None)


def test_ollama_error_includes_actual_http_response(monkeypatch):
    import app.services as services
    class FakeResponse:
        ok = False
        status_code = 400
        reason = "Bad Request"
        text = '{"error":"model does not support images"}'
    monkeypatch.setattr("requests.post", lambda *args, **kwargs: FakeResponse())
    with pytest.raises(services.AnalysisError, match="model does not support images"):
        services._ollama_post("http://localhost:11434", {}, "vision")


def test_youtube_publisher_sends_supported_disclosure_fields(monkeypatch, tmp_path):
    import app.integrations.youtube as youtube

    captured = {}
    class FakeUpload:
        def __init__(self, *args, **kwargs):
            pass
    class FakeRequest:
        def next_chunk(self):
            return None, {"id": "published-id"}
    class FakeVideos:
        def insert(self, **kwargs):
            captured.update(kwargs)
            return FakeRequest()
    class FakeService:
        def videos(self):
            return FakeVideos()
    monkeypatch.setattr(youtube, 'credentials_from_store', lambda blob: object())
    monkeypatch.setattr(youtube, 'fetch_channels', lambda creds: [{"channel_id": "UC-test"}])
    monkeypatch.setattr(youtube, 'build', None, raising=False)
    import sys, types
    googleapiclient = types.ModuleType('googleapiclient')
    discovery = types.ModuleType('googleapiclient.discovery')
    discovery.build = lambda *args, **kwargs: FakeService()
    http = types.ModuleType('googleapiclient.http')
    http.MediaFileUpload = FakeUpload
    monkeypatch.setitem(sys.modules, 'googleapiclient', googleapiclient)
    monkeypatch.setitem(sys.modules, 'googleapiclient.discovery', discovery)
    monkeypatch.setitem(sys.modules, 'googleapiclient.http', http)

    video_file = tmp_path / 'sample.mp4'
    video_file.write_bytes(b'video')
    result = youtube.YouTubePublisher().publish(
        file_path=str(video_file), title='Test', description='Description',
        channel_id='UC-test', visibility='private', credentials_blob='encrypted',
        made_for_kids=True, contains_synthetic_media=True,
        contains_paid_promotion=True,
    )
    assert result == 'published-id'
    assert captured['part'] == 'snippet,status,paidProductPlacementDetails'
    assert captured['body']['status']['selfDeclaredMadeForKids'] is True
    assert captured['body']['status']['containsSyntheticMedia'] is True
    assert 'containsPaidPromotion' not in captured['body']['status']
    assert captured['body']['paidProductPlacementDetails']['hasPaidProductPlacement'] is True


def test_ollama_fails_clearly_when_all_vision_frames_are_empty(monkeypatch):
    import app.services as services

    calls = []
    class FakeResponse:
        ok = True
        status_code = 200
        reason = "OK"
        text = ""
        def json(self):
            return {"message": {"content": ""}}

    def fake_post(url, json, timeout):
        calls.append(json["model"])
        return FakeResponse()

    monkeypatch.setattr("requests.post", fake_post)
    with pytest.raises(services.AnalysisError, match="no usable descriptions"):
        services._ollama_analyze(
            ["frame-a", "frame-b", "frame-c", "frame-d"],
            "", "clip.mp4", "short", [0, 1, 2, 3]
        )
    assert calls == ["moondream"] * 4
