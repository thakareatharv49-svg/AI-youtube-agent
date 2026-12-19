import os, json, base64
from app.integrations.security import decrypt_credentials, encrypt_credentials

SCOPES=["https://www.googleapis.com/auth/youtube.readonly","https://www.googleapis.com/auth/youtube.upload","https://www.googleapis.com/auth/drive.readonly"]

def credentials_from_store(blob):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    raw=decrypt_credentials(blob)
    data=json.loads(raw) if isinstance(raw,str) else raw
    if not isinstance(data,dict):
        raise ValueError("Invalid stored Google OAuth credentials")
    creds=Credentials.from_authorized_user_info(data,SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return creds

def fetch_channels(creds):
    from googleapiclient.discovery import build
    service=build('youtube','v3',credentials=creds,cache_discovery=False)
    response=service.channels().list(part='snippet,contentDetails',mine=True,maxResults=50).execute()
    return [{"channel_id":x['id'],"channel_name":x['snippet']['title'],"thumbnail_url":x['snippet'].get('thumbnails',{}).get('default',{}).get('url','')} for x in response.get('items',[])]

def _youtube_tags(tags):
    result=[]; total=0
    for tag in tags:
        value=str(tag).strip()[:100]
        if not value: continue
        extra=len(value)+(1 if result else 0)
        if total+extra>500: break
        result.append(value); total+=extra
    return result

class YouTubePublisher:
    def publish(self, *, file_path, title, description, channel_id, visibility, credentials_blob, tags=None, made_for_kids=False, contains_synthetic_media=False, contains_paid_promotion=False):
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload
        creds=credentials_from_store(credentials_blob)
        # Ensure the selected channel belongs to the authorized account.
        owned={c['channel_id'] for c in fetch_channels(creds)}
        if channel_id not in owned: raise RuntimeError("The selected YouTube channel is not available to this connected Google account.")
        service=build('youtube','v3',credentials=creds,cache_discovery=False)
        body={"snippet":{"title":title[:100],"description":description,"categoryId":"22","tags":_youtube_tags(tags or [])},"status":{"privacyStatus":visibility,"selfDeclaredMadeForKids":bool(made_for_kids),"containsSyntheticMedia":bool(contains_synthetic_media)},"paidProductPlacementDetails":{"hasPaidProductPlacement":bool(contains_paid_promotion)}}
        media=MediaFileUpload(file_path,chunksize=8*1024*1024,resumable=True)
        request=service.videos().insert(part='snippet,status,paidProductPlacementDetails',body=body,media_body=media)
        response=None
        while response is None:
            _,response=request.next_chunk()
        return response['id']
