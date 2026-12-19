import os, json, secrets, asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode
from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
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
async def upload_video(file:UploadFile=File(...),video_type:str=Form('unknown')):
    if not file.filename: raise HTTPException(400,'Missing filename')
    suffix=Path(file.filename).suffix.lower()
    if suffix not in {'.mp4','.mov','.m4v','.webm','.avi','.mkv'}: raise HTTPException(400,'Unsupported video format')
    safe_name=Path(file.filename).name.replace('/','_').replace('\\','_')
    target=STORAGE/f'{secrets.token_hex(8)}_{safe_name}'; size=0; record_created=False
    try:
        with target.open('wb') as out:
            while chunk:=await file.read(1024*1024):
                size+=len(chunk)
                if size>MAX_MB*1024*1024: raise HTTPException(413,f'File exceeds {MAX_MB} MB limit')
                out.write(chunk)
        analysis=None; failure=''
        try: analysis=analyze_video(str(target),safe_name,video_type)
        except Exception as exc: failure=str(exc)
        title=analysis['title'] if analysis else 'Analysis required — '+Path(safe_name).stem[:70]
        description=analysis['description'] if analysis else ''
        with connect() as db:
            cur=db.execute('''INSERT INTO videos(filename,stored_path,source,video_type,title,description,status,analysis_summary,tags,error,title_options,key_moments) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                (safe_name,str(target),'computer_upload',video_type,title,description,'awaiting_approval' if analysis else 'analysis_failed',analysis['summary'] if analysis else '',', '.join(analysis['tags']) if analysis else '',failure or None,json.dumps(analysis.get('title_options',[])) if analysis else '[]',json.dumps(analysis.get('key_moments',[])) if analysis else '[]'))
            vid=cur.lastrowid; db.commit(); record_created=True
        event(vid,'uploaded',f'Computer upload; {size} bytes')
        if analysis: event(vid,'video_analyzed',f"{analysis['provider']}; {len(analysis.get('title_options',[]))} title alternatives; {len(analysis.get('transcript',''))} transcript characters")
        else: event(vid,'analysis_failed',failure)
        return RedirectResponse(f'/videos/{vid}',status_code=303)
    except Exception:
        if not record_created: target.unlink(missing_ok=True)
        raise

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
        analysis=analyze_video(str(target),filename,video_type)
        with connect() as db:
            cur=db.execute('''INSERT INTO videos(filename,stored_path,source,drive_file_id,video_type,title,description,status,analysis_summary,tags,title_options,key_moments) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
              (filename,str(target),'google_drive',file_id,video_type,analysis['title'],analysis['description'],'awaiting_approval',analysis['summary'],', '.join(analysis['tags']),json.dumps(analysis.get('title_options',[])),json.dumps(analysis.get('key_moments',[]))))
            vid=cur.lastrowid; db.commit()
        event(vid,'drive_imported','Downloaded from Google Drive and analyzed: '+analysis['provider'])
        return RedirectResponse(f'/videos/{vid}',status_code=303)
    except Exception as exc:
        target.unlink(missing_ok=True); raise HTTPException(400,f'Drive import/analysis failed: {exc}')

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
    try: a=analyze_video(v['stored_path'],v['filename'],v['video_type'])
    except Exception as exc:
        with connect() as db: db.execute("UPDATE videos SET status='analysis_failed',error=?,approved=0,updated_at=CURRENT_TIMESTAMP WHERE id=?",(str(exc),video_id)); db.commit()
        event(video_id,'analysis_failed',str(exc)); return RedirectResponse(f'/videos/{video_id}',status_code=303)
    with connect() as db:
        db.execute("UPDATE videos SET title=?,description=?,analysis_summary=?,tags=?,title_options=?,key_moments=?,status='awaiting_approval',approved=0,error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",(a['title'],a['description'],a['summary'],', '.join(a['tags']),json.dumps(a.get('title_options',[])),json.dumps(a.get('key_moments',[])),video_id)); db.commit()
    event(video_id,'reanalyzed',a['provider']); return RedirectResponse(f'/videos/{video_id}',status_code=303)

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
def publish(video_id:int):
    v=get_video(video_id)
    if not v['approved']: raise HTTPException(400,'Customer approval is required before publishing')
    if not v['channel_id']: raise HTTPException(400,'Select a connected YouTube channel before publishing')
    with connect() as db: ch=db.execute('SELECT * FROM channels WHERE channel_id=?',(v['channel_id'],)).fetchone()
    if not ch: raise HTTPException(400,'Selected YouTube channel is no longer connected')
    if not v['stored_path'] or not Path(v['stored_path']).exists(): raise HTTPException(400,'Video file is unavailable locally')
    try:
        video_id_y=YouTubePublisher().publish(file_path=v['stored_path'],title=v['title'],description=v['description'],channel_id=v['channel_id'],visibility=v['visibility'],credentials_blob=ch['encrypted_credentials'],tags=[x.strip() for x in (v.get('tags') or '').split(',') if x.strip()],made_for_kids=bool(v['made_for_kids']),contains_synthetic_media=bool(v['contains_synthetic_media']),contains_paid_promotion=bool(v['contains_paid_promotion']))
        url='https://www.youtube.com/watch?v='+video_id_y
        with connect() as db: db.execute("UPDATE videos SET status='published',youtube_video_id=?,youtube_url=?,error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",(video_id_y,url,v['id'])); db.commit()
        event(v['id'],'published',url)
    except Exception as exc:
        with connect() as db: db.execute("UPDATE videos SET status='failed',error=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",(str(exc),v['id'])); db.commit()
        event(v['id'],'publish_failed',str(exc))
    return RedirectResponse(f"/videos/{v['id']}",status_code=303)

@app.post('/videos/{video_id}/retry')
def retry(video_id:int):
    get_video(video_id)
    with connect() as db: db.execute("UPDATE videos SET status='awaiting_approval',approved=0,error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",(video_id,)); db.commit()
    event(video_id,'retry_requested','Returned to approval stage'); return RedirectResponse(f'/videos/{video_id}',status_code=303)

@app.post('/videos/{video_id}/delete')
def delete_video(video_id:int):
    v=get_video(video_id)
    if v['stored_path']: Path(v['stored_path']).unlink(missing_ok=True)
    with connect() as db: db.execute('DELETE FROM events WHERE video_id=?',(video_id,)); db.execute('DELETE FROM videos WHERE id=?',(video_id,)); db.commit()
    return RedirectResponse('/',status_code=303)
