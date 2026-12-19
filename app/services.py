"""Hybrid video analysis: hosted OpenAI vision/audio when configured, otherwise local Ollama.
The service inspects sampled frames and (when available) a speech transcript. It never uses
filename-only metadata as if it were content analysis.
"""
import os, json, subprocess, tempfile, base64, re
from pathlib import Path

class AnalysisError(RuntimeError): pass

def _ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        raise AnalysisError("Video analysis needs FFmpeg. Install the bundled imageio-ffmpeg dependency and retry.") from exc

def _probe_duration(path):
    ff = _ffmpeg()
    p = subprocess.run([ff, '-i', str(path)], capture_output=True, text=True)
    text = p.stderr
    m = re.search(r'Duration: (\d+):(\d+):(\d+(?:\.\d+)?)', text)
    if not m: raise AnalysisError("Could not read video duration. Please upload a valid video file.")
    h, minute, sec = m.groups()
    return int(h)*3600 + int(minute)*60 + float(sec)

def _extract_frames(path, max_frames=None, progress_callback=None):
    if progress_callback: progress_callback("extracting_frames", 2, "Reading video duration")
    ff = _ffmpeg(); duration = _probe_duration(path)
    max_frames = max(4, min(16, int(os.getenv('MAX_ANALYSIS_FRAMES', '10')))) if max_frames is None else max_frames
    if duration <= 0: raise AnalysisError("The uploaded video has no readable duration.")
    # Evenly sample the full timeline, avoiding only the very first/last black frames.
    points = [duration * (i + 0.5) / max_frames for i in range(max_frames)]
    points = [min(max(0.1, p), max(0.1, duration - 0.1)) for p in points]
    frames=[]
    with tempfile.TemporaryDirectory(prefix="ytpub_frames_") as tmp:
        for i, stamp in enumerate(points):
            out = str(Path(tmp)/f"frame_{i}.jpg")
            subprocess.run([ff, '-y', '-ss', str(stamp), '-i', str(path), '-frames:v', '1', '-vf', 'scale=768:-1', '-q:v', '5', out], capture_output=True, check=False)
            if Path(out).exists():
                frames.append(base64.b64encode(Path(out).read_bytes()).decode('ascii'))
            if progress_callback:
                progress_callback("extracting_frames", 5 + int((i + 1) / len(points) * 30),
                                  f"Extracting sampled frame {i + 1} of {len(points)}")
    if not frames: raise AnalysisError("Could not extract frames from this video. Check that FFmpeg can decode it.")
    return frames, duration, points

def _transcribe_openai(path, key):
    """Transcribe audio in bounded chunks so long-form videos stay under upload limits."""
    try:
        from openai import OpenAI
        client=OpenAI(api_key=key); ff=_ffmpeg(); transcript=[]
        with tempfile.TemporaryDirectory(prefix="ytpub_audio_") as tmp:
            pattern=str(Path(tmp)/"part_%03d.mp3")
            p=subprocess.run([ff,'-y','-i',str(path),'-vn','-ac','1','-ar','16000','-b:a','48k','-f','segment','-segment_time','480','-reset_timestamps','1',pattern],capture_output=True)
            if p.returncode != 0: return ""
            parts=sorted(Path(tmp).glob('part_*.mp3'))
            for part in parts:
                if part.stat().st_size < 1000: continue
                with part.open('rb') as audio:
                    result=client.audio.transcriptions.create(model=os.getenv('OPENAI_TRANSCRIPTION_MODEL','whisper-1'),file=audio)
                text=getattr(result,'text','') or ''
                if text: transcript.append(text)
        return "\n".join(transcript)
    except Exception:
        # Visual analysis can still proceed if the clip has no speech or transcription fails.
        return ""

def _transcribe_local(path):
    """Optional local speech-to-text; install local-requirements.txt to enable."""
    if os.getenv('LOCAL_WHISPER_ENABLED','false').lower() != 'true': return ""
    try:
        from faster_whisper import WhisperModel
        model_name=os.getenv('LOCAL_WHISPER_MODEL','base')
        model=WhisperModel(model_name,device=os.getenv('LOCAL_WHISPER_DEVICE','cpu'),compute_type=os.getenv('LOCAL_WHISPER_COMPUTE_TYPE','int8'))
        segments,_=model.transcribe(path,beam_size=5,vad_filter=True)
        return "\n".join(segment.text.strip() for segment in segments if segment.text.strip())
    except Exception:
        return ""

def _openai_analyze(frames, transcript, filename, video_type, frame_times):
    from openai import OpenAI
    client=OpenAI(api_key=os.getenv('OPENAI_API_KEY'))
    content=[{"type":"text","text": _prompt(transcript,filename,video_type,frame_times)}]
    for index, frame in enumerate(frames):
        stamp=frame_times[index] if index < len(frame_times) else 0
        content.append({"type":"text","text":f"Sampled frame timestamp: {int(stamp//60):02d}:{int(stamp%60):02d}"})
        content.append({"type":"image_url","image_url":{"url":"data:image/jpeg;base64,"+frame,"detail":"high"}})
    result=client.chat.completions.create(model=os.getenv('OPENAI_VISION_MODEL','gpt-4o-mini'),temperature=0.4,
        response_format={"type":"json_object"},messages=[{"role":"user","content":content}])
    return json.loads(result.choices[0].message.content)

def _ollama_post(host, payload, stage):
    """Call Ollama and preserve its response body in errors for actionable diagnostics."""
    import requests
    try:
        response = requests.post(host + '/api/chat', json=payload, timeout=300)
    except requests.RequestException as exc:
        raise AnalysisError(f"Ollama {stage} request failed: {exc}") from exc
    if not response.ok:
        detail = (response.text or response.reason or "Unknown Ollama error").strip()
        raise AnalysisError(f"Ollama {stage} returned HTTP {response.status_code}: {detail[:1200]}")
    try:
        return response.json()
    except ValueError as exc:
        raise AnalysisError(f"Ollama {stage} returned an invalid JSON response.") from exc


def _ollama_analyze(frames, transcript, filename, video_type, frame_times, progress_callback=None):
    """Use Moondream for visual observations and a text model for metadata writing.

    Sending every base64 frame in one request is fragile (large payloads and some
    vision-model adapters reject multi-image chat messages). Analyze frames one at
    a time, then give only the observations to the text model.
    """
    host=os.getenv('OLLAMA_BASE_URL','http://localhost:11434').rstrip('/')
    vision_model=os.getenv('OLLAMA_VISION_MODEL','moondream')
    text_model=os.getenv('OLLAMA_TEXT_MODEL','llama3.2')
    observations=[]
    # A small, evenly distributed subset keeps CPU-only analysis practical.
    count=min(len(frames), 6)
    indexes=sorted({round(i*(len(frames)-1)/max(1,count-1)) for i in range(count)})
    for frame_number, index in enumerate(indexes, start=1):
        stamp=frame_times[index] if index < len(frame_times) else 0
        payload={"model":vision_model,"stream":False,"messages":[{
            "role":"user",
            "content":(
                "Describe only what is visibly present in this video frame. "
                "Mention people, objects, actions, setting, and any readable on-screen text. "
                "Be concise and do not guess."
            ),
            "images":[frames[index]]
        }]}
        result=_ollama_post(host,payload,f"vision ({vision_model}, frame {index+1})")
        observation=(result.get('message') or {}).get('content','').strip()
        if observation:
            observations.append(f"Frame {int(stamp//60):02d}:{int(stamp%60):02d}: {observation}")
        if progress_callback:
            progress_callback("analyzing_frames", 40 + int(frame_number / len(indexes) * 45),
                              f"Analyzing sampled frame {frame_number} of {len(indexes)}")

    if not observations:
        raise AnalysisError(
            f"Ollama vision model '{vision_model}' returned no usable descriptions "
            f"for any of the {len(indexes)} sampled frames. Check the model or retry analysis."
        )

    if progress_callback: progress_callback("generating_metadata", 90, "Generating title and description")
    prompt=_prompt(transcript,filename,video_type,frame_times)
    prompt += "\\n\\nVISUAL OBSERVATIONS FROM THE ACTUAL VIDEO FRAMES:\\n" + "\\n".join(observations)
    result=_ollama_post(host,{
        "model":text_model,
        "stream":False,
        "format":"json",
        "messages":[{"role":"user","content":prompt}]
    },f"metadata generation ({text_model})")
    raw=(result.get('message') or {}).get('content','').strip()
    if not raw:
        raise AnalysisError(f"Ollama text model '{text_model}' returned an empty metadata response.")
    try:
        data=json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AnalysisError(f"Ollama text model '{text_model}' did not return valid JSON: {raw[:500]}") from exc
    return data

def _prompt(transcript, filename, video_type, frame_times):
    kind = video_type if video_type != 'unknown' else 'determine whether this is a Short or long-form video'
    frame_labels=', '.join(f"{int(t//60):02d}:{int(t%60):02d}" for t in frame_times)
    return f"""You are an expert YouTube metadata strategist. Analyze the actual sampled video frames and transcript, not just the filename. Filename is only a weak clue: {filename!r}. Requested format: {kind}.\n\nSampled frame timestamps, in the same order as attached images: {frame_labels}.\nTranscript (may be empty):\n{transcript[:12000] or '[No transcript available; infer only what the frames visibly support.]'}\n\nCreate accurate, compelling metadata. Never invent names, events, claims, quotes, locations, or facts not supported by frames/transcript. If uncertain, be conservative. Make the title specific, curiosity-building, natural, not clickbait, and under 95 characters. Description should explain the actual content and include relevant search phrases naturally. Provide 5 distinct title options and choose one recommended title. Return ONLY JSON with keys: recommended_title, title_options (array of 5 strings), description, tags (array of 8-15 strings), hashtags (array of 3-5 strings), content_summary, key_moments (array of objects with timestamp and description; only when directly supported by a sampled frame, and use only one of the supplied sampled frame timestamps; do not invent interpolated timestamps). For Shorts keep concise and punchy; for long-form give a richer description. Do not add generic filler."""

def analyze_video(path: str, filename: str, video_type: str, progress_callback=None):
    if not path or not Path(path).exists():
        raise AnalysisError("The video file is not available for content analysis.")
    frames, duration, frame_times = _extract_frames(path, progress_callback=progress_callback)
    api_key=os.getenv('OPENAI_API_KEY','').strip()
    if progress_callback: progress_callback("transcribing_audio", 40, "Checking audio and preparing transcript")
    transcript=''
    if api_key:
        transcript=_transcribe_openai(path,api_key)
        try:
            if progress_callback: progress_callback("analyzing_video", 55, "Analyzing video with OpenAI")
            data=_openai_analyze(frames,transcript,filename,video_type,frame_times)
            if progress_callback: progress_callback("generating_metadata", 92, "Finalizing generated metadata")
            provider='OpenAI vision + audio' if transcript else 'OpenAI vision (no usable speech transcript)'
        except Exception as cloud_error:
            try:
                data=_ollama_analyze(frames,transcript,filename,video_type,frame_times,progress_callback)
                provider='Local Ollama vision fallback (OpenAI request failed)'
            except Exception as local_error:
                raise AnalysisError(f"Cloud analysis failed: {cloud_error}. Local Ollama fallback failed: {local_error}") from local_error
    else:
        transcript=_transcribe_local(path)
        try:
            data=_ollama_analyze(frames,transcript,filename,video_type,frame_times,progress_callback)
            provider='Local Ollama vision + local Whisper speech' if transcript else 'Local Ollama vision (no local speech transcript)'
        except Exception as exc:
            raise AnalysisError(f"Local video analysis failed: {exc}. Start Ollama and pull a vision model, or configure OPENAI_API_KEY in .env.") from exc
    if progress_callback: progress_callback("finalizing", 97, "Saving analysis results")
    title=str(data.get('recommended_title') or '').strip()
    description=str(data.get('description') or '').strip()
    if not title or not description: raise AnalysisError("The AI model returned incomplete metadata. Try again or choose a stronger vision model.")
    if len(title)>100: title=title[:97].rstrip()+"..."
    tags=data.get('tags',[]); hashtags=data.get('hashtags',[])
    summary=str(data.get('content_summary') or '')
    extra=' '.join('#'+str(x).lstrip('#').replace(' ','') for x in hashtags if str(x).strip())
    if extra and extra not in description: description=description.rstrip()+"\n\n"+extra
    return {"title":title,"description":description,"tags":tags,"summary":summary,"title_options":data.get('title_options',[]),"key_moments":data.get('key_moments',[]),"provider":provider,"duration":duration,"transcript":transcript}
