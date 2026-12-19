
def download_drive_file(credentials, file_id, destination):
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload
    service=build('drive','v3',credentials=credentials,cache_discovery=False)
    metadata=service.files().get(fileId=file_id,fields='id,name,mimeType,size').execute()
    if not metadata.get('mimeType','').startswith('video/'): raise ValueError('Selected Google Drive file is not a video.')
    request=service.files().get_media(fileId=file_id)
    with open(destination,'wb') as fh:
        downloader=MediaIoBaseDownload(fh,request)
        done=False
        while not done: _,done=downloader.next_chunk()
    return metadata
