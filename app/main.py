import os, json, secrets, asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode
from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from dotenv import load_dotenv

ROOT=Path(__file__).resolve().parents[1]
load_dotenv(ROOT/'.env')
APP_NAME=os.getenv('APP_NAME','AI YouTube Publisher')
def absolute_path(value):
    p=Path(value); return p if p.is_absolute() else ROOT/p
STORAGE=absolute_path(os.getenv('VIDEO_STORAGE_PATH','storage/videos')); STORAGE.mkdir(parents=True,exist_ok=True)
MAX_MB=int(os.getenv('MAX_UPLOAD_MB','500'))
from app.database import init_db, connect, event
from app.services import analyze_video, AnalysisError
from app.integrations.youtube import YouTubePublisher, SCOPES, fetch_channels
from app.integrations.security import encrypt_credentials, decrypt_credentials
from app.integrations.drive import download_drive_file
from app.queue_service import enqueue_analysis, enqueue_publishing, process_analysis_once, process_publish_once, setting, set_setting

@asynccontextmanager
async def lifespan(application):
    init_db()
    async def queue_loop():
        while True:
            try:
                did_work = await asyncio.to_thread(process_analysis_once)
                did_work = await asyncio.to_thread(process_publish_once) or did_work
            except Exception:
                did_work = False
            await asyncio.sleep(0.5 if did_work else 2)
    worker = asyncio.create_task(queue_loop())
    try:
        yield
    finally:
        worker.cancel()
        try: await worker
        except asyncio.CancelledError: pass

app=FastAPI(title=APP_NAME,lifespan=lifespan)
secret_file=ROOT/'.session_secret'
if os.getenv('SESSION_SECRET'): session_secret=os.getenv('SESSION_SECRET')
else:
    if not secret_file.exists(): secret_file.write_text(secrets.token_urlsafe(48))
    session_secret=secret_file.read_text().strip()
app.add_middleware(SessionMiddleware,secret_key=session_secret,same_site='lax',https_only=os.getenv('COOKIE_HTTPS_ONLY','false').lower()=='true')
templates=Jinja2Templates(directory=str(ROOT/'app'/'templates'))
app.mount('/static',StaticFiles(directory=str(ROOT/'app'/'static')),name='static')

def get_video(video_id):
    with connect() as db: row=db.execute('SELECT * FROM videos WHERE id=?',(video_id,)).fetchone()
    if not row: raise HTTPException(404,'Video not found')
    return dict(row)

def list_channels():
    with connect() as db: return [dict(r) for r in db.execute('SELECT id,channel_id,channel_name,thumbnail_url FROM channels ORDER BY channel_name').fetchall()]

def oauth_ready(): return bool(os.getenv('GOOGLE_CLIENT_ID') and os.getenv('GOOGLE_CLIENT_SECRET'))
def google_flow(state=None, code_verifier=None):
    if not oauth_ready(): raise HTTPException(400,'Configure GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env first.')
    try:
        from google_auth_oauthlib.flow import Flow
    except ImportError as exc:
        raise HTTPException(500,'Google integration packages are missing. Install requirements.txt.') from exc
    config={'web':{'client_id':os.getenv('GOOGLE_CLIENT_ID'),'client_secret':os.getenv('GOOGLE_CLIENT_SECRET'),'auth_uri':'https://accounts.google.com/o/oauth2/auth','token_uri':'https://oauth2.googleapis.com/token','redirect_uris':[os.getenv('GOOGLE_REDIRECT_URI','http://127.0.0.1:8000/oauth/google/callback')]}}
    flow=Flow.from_client_config(
        config, scopes=SCOPES, state=state, code_verifier=code_verifier
    )
    flow.redirect_uri=os.getenv('GOOGLE_REDIRECT_URI','http://127.0.0.1:8000/oauth/google/callback')
    return flow

@app.get('/',response_class=HTMLResponse)
def dashboard(request:Request,q:str='',status:str=''):
    sql='SELECT * FROM videos WHERE 1=1'; args=[]
    if q: sql+=' AND (filename LIKE ? OR title LIKE ? OR channel_name LIKE ?)'; args += [f'%{q}%']*3
    if status: sql+=' AND status=?'; args.append(status)
    sql+=' ORDER BY id DESC'
    with connect() as db:
        videos=[dict(r) for r in db.execute(sql,args).fetchall()]
        counts={'total':db.execute('SELECT COUNT(*) FROM videos').fetchone()[0], 'published':db.execute("SELECT COUNT(*) FROM videos WHERE status='published'").fetchone()[0], 'approval':db.execute("SELECT COUNT(*) FROM videos WHERE status='awaiting_approval'").fetchone()[0], 'failed':db.execute("SELECT COUNT(*) FROM videos WHERE status IN ('failed','analysis_failed')").fetchone()[0]}
        analysis=[dict(r) for r in db.execute("SELECT q.*,v.filename,v.title FROM analysis_queue q JOIN videos v ON v.id=q.video_id ORDER BY q.position,q.id").fetchall()]
        publishing=[dict(r) for r in db.execute("SELECT q.*,v.filename,v.title FROM publishing_queue q JOIN videos v ON v.id=q.video_id ORDER BY q.position,q.id").fetchall()]
    return templates.TemplateResponse(request,'index.html',{'app_name':APP_NAME,'videos':videos,'counts':counts,'q':q,'selected_status':status,'channels':list_channels(),'oauth_ready':oauth_ready(),'ai_ready':bool(os.getenv('OPENAI_API_KEY') or os.getenv('OLLAMA_VISION_MODEL')),'ai_provider':'OpenAI + local fallback' if os.getenv('OPENAI_API_KEY') else 'Local Ollama' if os.getenv('OLLAMA_VISION_MODEL') else 'Not configured','analysis_queue':analysis,'publishing_queue':publishing,'analysis_paused':setting('analysis_paused')=='1','publishing_paused':setting('publishing_paused')=='1'})

@app.get('/api/analysis-progress')
def analysis_progress():
    with connect() as db:
        rows = db.execute("""SELECT q.id,q.video_id,q.status,q.stage,q.progress,q.progress_message,
            q.attempts,q.started_at,q.updated_at,q.error,v.filename,v.title
            FROM analysis_queue q JOIN videos v ON v.id=q.video_id
            ORDER BY q.position,q.id""").fetchall()
    return JSONResponse({'items': [dict(row) for row in rows],
                         'paused': setting('analysis_paused') == '1'})


@app.get('/oauth/google/start')
def google_start(request:Request):
    # PKCE verifier must survive the round-trip through Google's authorization page.
    # Store it in the signed server session and restore it before exchanging the code.
    code_verifier=secrets.token_urlsafe(64)
    flow=google_flow(code_verifier=code_verifier)
    url,state=flow.authorization_url(
        access_type='offline',
        include_granted_scopes='true',
        prompt='consent',
        code_challenge_method='S256'
    )
    request.session['oauth_state']=state
    request.session['oauth_code_verifier']=code_verifier
    return RedirectResponse(url)

@app.get('/oauth/google/callback')
def google_callback(request:Request,state:str=None,code:str=None,error:str=None):
    if error: return RedirectResponse('/?oauth_error='+error)
    expected=request.session.pop('oauth_state',None)
    code_verifier=request.session.pop('oauth_code_verifier',None)
    if not expected or state!=expected: raise HTTPException(400,'OAuth state validation failed. Please connect again.')
    if not code_verifier: raise HTTPException(400,'OAuth security verifier is missing or expired. Please connect Google again.')
    flow=google_flow(state=state, code_verifier=code_verifier)
    flow.fetch_token(code=code)
    creds=flow.credentials
    channels=fetch_channels(creds)
    if not channels: raise HTTPException(400,'Google account authorized, but no YouTube channel was found.')
    blob=encrypt_credentials(creds.to_json())
    with connect() as db:
        for channel in channels:
            db.execute('''INSERT INTO channels(channel_id,channel_name,thumbnail_url,encrypted_credentials,updated_at) VALUES(?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(channel_id) DO UPDATE SET channel_name=excluded.channel_name,thumbnail_url=excluded.thumbnail_url,encrypted_credentials=excluded.encrypted_credentials,updated_at=CURRENT_TIMESTAMP''',
            (channel['channel_id'],channel['channel_name'],channel['thumbnail_url'],blob))
        db.commit()
    return RedirectResponse('/?connected='+str(len(channels)))

@app.post('/channels/{channel_id}/disconnect')
def disconnect_channel(channel_id:str):
    with connect() as db: db.execute('DELETE FROM channels WHERE channel_id=?',(channel_id,)); db.commit()
    return RedirectResponse('/',status_code=303)

@app.post('/upload')
async def upload_video(files:list[UploadFile]=File(default=[]),file:UploadFile|None=File(default=None),video_type:str=Form('unknown')):
    files = files or ([file] if file else [])
    if not files or len(files)>100: raise HTTPException(400,'Select between 1 and 100 videos per batch.')
    created=[]
    for file in files:
        if not file.filename: continue
        suffix=Path(file.filename).suffix.lower()
        if suffix not in {'.mp4','.mov','.m4v','.webm','.avi','.mkv'}: raise HTTPException(400,f'Unsupported video format: {file.filename}')
        safe_name=Path(file.filename).name.replace('/','_').replace(chr(92),'_')
        target=STORAGE/f'{secrets.token_hex(8)}_{safe_name}'; size=0
        try:
            with target.open('wb') as out:
                while chunk:=await file.read(1024*1024):
                    size+=len(chunk)
                    if size>MAX_MB*1024*1024: raise HTTPException(413,f'{file.filename} exceeds {MAX_MB} MB limit')
                    out.write(chunk)
            with connect() as db:
                cur=db.execute("INSERT INTO videos(filename,stored_path,source,video_type,title,description,status) VALUES(?,?,?,?,?,?,?)",
                    (safe_name,str(target),'computer_upload',video_type,'Analysis queued — '+Path(safe_name).stem[:70],'','analysis_queued'))
                vid=cur.lastrowid; db.commit()
            event(vid,'uploaded',f'Computer upload; {size} bytes')
            enqueue_analysis(vid); created.append(vid)
        except Exception:
            target.unlink(missing_ok=True); raise
    if not created: raise HTTPException(400,'No valid video files were selected.')
    return RedirectResponse(f'/videos/{created[0]}',status_code=303)

@app.post('/drive-import')
def drive_import(file_id:str=Form(...),channel_id:str=Form(...),video_type:str=Form('unknown')):
    with connect() as db: ch=db.execute('SELECT * FROM channels WHERE channel_id=?',(channel_id,)).fetchone()
    if not ch: raise HTTPException(400,'Connect/select a YouTube account with Drive access first.')
    try: from google.oauth2.credentials import Credentials
    except ImportError as exc: raise HTTPException(500,'Google integration packages are missing. Install requirements.txt.') from exc
    creds=Credentials.from_authorized_user_info(json.loads(decrypt_credentials(ch['encrypted_credentials'])),SCOPES)
    target=STORAGE/f'{secrets.token_hex(8)}_drive_video'
    try:
        metadata=download_drive_file(creds,file_id,target); filename=metadata['name']
        with connect() as db:
            cur=db.execute("INSERT INTO videos(filename,stored_path,source,drive_file_id,video_type,title,description,status) VALUES(?,?,?,?,?,?,?,?)",
                (filename,str(target),'google_drive',file_id,video_type,'Analysis queued — '+Path(filename).stem[:70],'','analysis_queued'))
            vid=cur.lastrowid; db.commit()
        event(vid,'drive_imported','Downloaded from Google Drive; queued for analysis')
        enqueue_analysis(vid)
        return RedirectResponse(f'/videos/{vid}',status_code=303)
    except Exception as exc:
        target.unlink(missing_ok=True); raise HTTPException(400,f'Drive import failed: {exc}')

@app.post('/videos/bulk-approve')
def bulk_approve(video_ids:list[int]=Form(...)):
    if len(video_ids)>100: raise HTTPException(400,'Bulk approval is limited to 100 videos.')
    approved=[]
    with connect() as db:
        for vid in dict.fromkeys(video_ids):
            row=db.execute("SELECT * FROM videos WHERE id=?",(vid,)).fetchone()
            if not row or row['status']!='awaiting_approval': continue
            if not row['title'] or not row['title'].strip() or not row['description'] or not row['description'].strip(): continue
            if any(row[k] is None for k in ('made_for_kids','contains_synthetic_media','contains_paid_promotion')): continue
            db.execute("UPDATE videos SET approved=1,status='approved',updated_at=CURRENT_TIMESTAMP WHERE id=?",(vid,))
            approved.append(vid)
        db.commit()
    for vid in approved: event(vid,'approved','Bulk approved after review')
    return RedirectResponse('/',status_code=303)

@app.post('/queue/publish')
def queue_publish(video_ids:list[int]=Form(...),scheduled_at:str=Form(...)):
    if len(video_ids)>100: raise HTTPException(400,'Bulk scheduling is limited to 100 videos.')
    try:
        from datetime import datetime
        scheduled=datetime.fromisoformat(scheduled_at)
        if scheduled.tzinfo: scheduled=scheduled.astimezone().replace(tzinfo=None)
        if scheduled <= datetime.now(): raise HTTPException(400,'Choose a future publishing date and time.')
        stamp=scheduled.isoformat(timespec='seconds')
    except ValueError: raise HTTPException(400,'Enter a valid publishing date and time.')
    accepted=enqueue_publishing(list(dict.fromkeys(video_ids)),stamp)
    if not accepted: raise HTTPException(400,'No eligible approved videos selected. Review and approve videos first.')
    return RedirectResponse('/',status_code=303)

@app.post('/queue/{queue_type}/pause')
def pause_queue(queue_type:str):
    if queue_type not in ('analysis','publishing'): raise HTTPException(404,'Unknown queue')
    set_setting(queue_type+'_paused','1')
    return RedirectResponse('/',status_code=303)

@app.post('/queue/{queue_type}/resume')
def resume_queue(queue_type:str):
    if queue_type not in ('analysis','publishing'): raise HTTPException(404,'Unknown queue')
    set_setting(queue_type+'_paused','0')
    return RedirectResponse('/',status_code=303)

@app.post('/queue/analysis/{queue_id}/remove')
def remove_analysis_queue(queue_id:int):
    with connect() as db:
        row=db.execute("SELECT video_id FROM analysis_queue WHERE id=? AND status IN ('queued','failed')",(queue_id,)).fetchone()
        if not row: raise HTTPException(404,'Removable analysis item not found')
        db.execute("DELETE FROM analysis_queue WHERE id=?",(queue_id,))
        db.execute("UPDATE videos SET status='analysis_cancelled',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",(row['video_id'],))
        db.commit()
    event(row['video_id'],'analysis_queue_removed','Removed from analysis queue')
    return RedirectResponse('/',status_code=303)

@app.post('/queue/analysis/{queue_id}/retry')
def retry_analysis_queue(queue_id:int):
    with connect() as db:
        row=db.execute("SELECT video_id FROM analysis_queue WHERE id=? AND status='failed'",(queue_id,)).fetchone()
        if not row: raise HTTPException(404,'Failed analysis item not found')
        db.execute("""UPDATE analysis_queue SET status='queued',stage='queued',progress=0,
            progress_message='Waiting for analysis worker',started_at=NULL,error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?""",(queue_id,))
        db.execute("UPDATE videos SET status='analysis_queued',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",(row['video_id'],)); db.commit()
    event(row['video_id'],'analysis_retry_requested','Returned to analysis queue')
    return RedirectResponse('/',status_code=303)

@app.post('/queue/publishing/{queue_id}/retry')
def retry_publish_queue(queue_id:int):
    with connect() as db:
        row=db.execute("SELECT video_id FROM publishing_queue WHERE id=? AND status='failed'",(queue_id,)).fetchone()
        if not row: raise HTTPException(404,'Failed publishing item not found')
        db.execute("UPDATE publishing_queue SET status='scheduled',error=NULL,scheduled_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?",(queue_id,))
        db.execute("UPDATE videos SET status='approved',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=? AND approved=1",(row['video_id'],)); db.commit()
    event(row['video_id'],'publishing_retry_requested','Returned to publishing queue')
    return RedirectResponse('/',status_code=303)

@app.post('/queue/publishing/{queue_id}/remove')
def remove_publish_queue(queue_id:int):
    with connect() as db:
        row=db.execute("SELECT video_id FROM publishing_queue WHERE id=? AND status IN ('scheduled','failed')",(queue_id,)).fetchone()
        if not row: raise HTTPException(404,'Removable publishing item not found')
        db.execute("UPDATE publishing_queue SET status='cancelled',updated_at=CURRENT_TIMESTAMP WHERE id=?",(queue_id,)); db.commit()
    event(row['video_id'],'publishing_cancelled','Removed from publishing queue')
    return RedirectResponse('/',status_code=303)

@app.post('/queue/publishing/{queue_id}/move')
def move_publish_queue(queue_id:int,direction:str=Form(...)):
    if direction not in ('up','down'): raise HTTPException(400,'Invalid move direction')
    with connect() as db:
        current=db.execute("SELECT id,position FROM publishing_queue WHERE id=? AND status='scheduled'",(queue_id,)).fetchone()
        if not current: raise HTTPException(404,'Scheduled item not found')
        op='<' if direction=='up' else '>'
        order='DESC' if direction=='up' else 'ASC'
        other=db.execute("SELECT id,position FROM publishing_queue WHERE status='scheduled' AND position "+op+" ? ORDER BY position "+order+",id "+order+" LIMIT 1",(current['position'],)).fetchone()
        if other:
            db.execute("UPDATE publishing_queue SET position=? WHERE id=?",(other['position'],current['id']))
            db.execute("UPDATE publishing_queue SET position=? WHERE id=?",(current['position'],other['id']))
            db.commit()
    return RedirectResponse('/',status_code=303)

@app.get('/videos/{video_id}',response_class=HTMLResponse)
def video_detail(request:Request,video_id:int):
    video=get_video(video_id)
    with connect() as db: history=[dict(r) for r in db.execute('SELECT * FROM events WHERE video_id=? ORDER BY id DESC',(video_id,)).fetchall()]
    video['title_options']=json.loads(video.get('title_options') or '[]'); video['key_moments']=json.loads(video.get('key_moments') or '[]')
    return templates.TemplateResponse(request,'detail.html',{'video':video,'history':history,'channels':list_channels()})

@app.post('/videos/{video_id}/reanalyze')
def reanalyze(video_id:int):
    v=get_video(video_id)
    if not v['stored_path'] or not Path(v['stored_path']).exists(): raise HTTPException(400,'Local video file is unavailable for analysis.')
    enqueue_analysis(video_id)
    event(video_id,'reanalyze_queued','Reanalysis added to persistent analysis queue')
    return RedirectResponse(f'/videos/{video_id}',status_code=303)

@app.post('/videos/{video_id}/metadata')
def update_metadata(video_id:int,title:str=Form(...),description:str=Form(...),channel_id:str=Form(''),visibility:str=Form('private'),made_for_kids:str=Form(...),contains_synthetic_media:str=Form(...),contains_paid_promotion:str=Form(...)):
    get_video(video_id)
    if visibility not in {'public','unlisted','private'}: raise HTTPException(400,'Invalid visibility')
    disclosures = (made_for_kids, contains_synthetic_media, contains_paid_promotion)
    if any(value not in {'yes', 'no'} for value in disclosures):
        raise HTTPException(400, 'Answer all three YouTube disclosure questions.')
    made_for_kids_value, synthetic_value, promotion_value = (int(value == 'yes') for value in disclosures)
    if len(title.strip()) > 100: raise HTTPException(400,'YouTube titles must be 100 characters or fewer.')
    if len(description.strip()) > 5000: raise HTTPException(400,'YouTube descriptions must be 5,000 characters or fewer.')
    channel=next((c for c in list_channels() if c['channel_id']==channel_id),None)
    if channel_id and not channel: raise HTTPException(400,'Choose a connected channel.')
    with connect() as db:
        db.execute("UPDATE videos SET title=?,description=?,channel_name=?,channel_id=?,visibility=?,made_for_kids=?,contains_synthetic_media=?,contains_paid_promotion=?,approved=0,status='awaiting_approval',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",(title.strip(),description.strip(),channel['channel_name'] if channel else '',channel_id,visibility,made_for_kids_value,synthetic_value,promotion_value,video_id)); db.commit()
    event(video_id,'metadata_updated','Customer edited metadata and selected publishing settings')
    return RedirectResponse(f'/videos/{video_id}',status_code=303)

@app.post('/videos/{video_id}/approve')
def approve(video_id:int):
    v=get_video(video_id)
    if not v['title'].strip() or not v['description'].strip(): raise HTTPException(400,'Title and description are required')
    if any(v.get(key) is None for key in ('made_for_kids', 'contains_synthetic_media', 'contains_paid_promotion')):
        raise HTTPException(400, 'Answer all three YouTube disclosure questions before approval.')
    with connect() as db: db.execute("UPDATE videos SET approved=1,status='approved',updated_at=CURRENT_TIMESTAMP WHERE id=?",(video_id,)); db.commit()
    event(video_id,'approved','Customer approved title and description'); return RedirectResponse(f'/videos/{video_id}',status_code=303)

@app.post('/videos/{video_id}/publish')
def publish(video_id:int,scheduled_at:str=Form(...)):
    video=get_video(video_id)
    if not video['approved']: raise HTTPException(400,'Customer approval is required before scheduling')
    try:
        from datetime import datetime
        scheduled=datetime.fromisoformat(scheduled_at)
        if scheduled.tzinfo: scheduled=scheduled.astimezone().replace(tzinfo=None)
        if scheduled <= datetime.now(): raise HTTPException(400,'Choose a future publishing date and time.')
        stamp=scheduled.isoformat(timespec='seconds')
    except ValueError: raise HTTPException(400,'Enter a valid publishing date and time.')
    accepted=enqueue_publishing([video_id],stamp)
    if not accepted: raise HTTPException(400,'Select a connected channel and complete all required disclosures before scheduling.')
    return RedirectResponse(f'/videos/{video_id}',status_code=303)


@app.post('/videos/{video_id}/publish-now')
def publish_now(video_id:int):
    from app.integrations.youtube import YouTubePublisher
    video=get_video(video_id)
    if not video.get('approved') or video.get('status')!='approved':
        raise HTTPException(400,'Review and explicitly approve this video before publishing.')
    if any(video.get(key) is None for key in ('made_for_kids','contains_synthetic_media','contains_paid_promotion')):
        raise HTTPException(400,'Complete all required YouTube disclosures before publishing.')
    if not video.get('channel_id'):
        raise HTTPException(400,'Select a connected YouTube channel before publishing.')
    if not video.get('stored_path') or not Path(video['stored_path']).is_file():
        raise HTTPException(400,'The local video file is unavailable.')
    with connect() as db:
        channel=db.execute('SELECT * FROM channels WHERE channel_id=?',(video['channel_id'],)).fetchone()
        if not channel:
            raise HTTPException(400,'The selected YouTube channel is no longer connected.')
        queued=db.execute("SELECT 1 FROM publishing_queue WHERE video_id=? AND status IN ('scheduled','processing')",(video_id,)).fetchone()
        if queued:
            raise HTTPException(409,'This video is already in the publishing queue. Remove it from the queue before publishing now.')
        claimed=db.execute("UPDATE videos SET status='publishing',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=? AND approved=1 AND status='approved'",(video_id,)).rowcount
        if not claimed:
            raise HTTPException(409,'This video is no longer eligible for immediate publishing.')
        db.commit()
    event(video_id,'publish_now_started','User explicitly chose Publish now')
    try:
        youtube_id=YouTubePublisher().publish(
            file_path=video['stored_path'],title=video['title'],description=video['description'],
            channel_id=video['channel_id'],visibility=video['visibility'],
            credentials_blob=channel['encrypted_credentials'],
            tags=[x.strip() for x in (video.get('tags') or '').split(',') if x.strip()],
            made_for_kids=bool(video['made_for_kids']),
            contains_synthetic_media=bool(video['contains_synthetic_media']),
            contains_paid_promotion=bool(video['contains_paid_promotion']))
        url='https://www.youtube.com/watch?v='+youtube_id
        with connect() as db:
            db.execute("UPDATE videos SET status='published',youtube_video_id=?,youtube_url=?,error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",(youtube_id,url,video_id))
            db.commit()
        event(video_id,'published',url)
    except Exception as exc:
        with connect() as db:
            db.execute("UPDATE videos SET status='failed',approved=0,error=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",(str(exc),video_id))
            db.commit()
        event(video_id,'publish_failed',str(exc))
    return RedirectResponse(f'/videos/{video_id}',status_code=303)

@app.post('/videos/{video_id}/retry')
def retry(video_id:int):
    v=get_video(video_id)
    if not v['stored_path'] or not Path(v['stored_path']).exists(): raise HTTPException(400,'Local video file is unavailable for analysis.')
    enqueue_analysis(video_id)
    event(video_id,'retry_requested','Returned to analysis queue')
    return RedirectResponse(f'/videos/{video_id}',status_code=303)

@app.post('/videos/{video_id}/delete')
def delete_video(video_id:int):
    v=get_video(video_id)
    if v['stored_path']: Path(v['stored_path']).unlink(missing_ok=True)
    with connect() as db: db.execute('DELETE FROM events WHERE video_id=?',(video_id,)); db.execute('DELETE FROM videos WHERE id=?',(video_id,)); db.commit()
    return RedirectResponse('/',status_code=303)
