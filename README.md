# AI YouTube Publisher — Hybrid AI + YouTube OAuth

A local-first YouTube publishing workspace for finished videos. It does **not** create or edit videos. Customers upload a finished file (or import a Drive video), inspect AI-generated metadata, edit it, explicitly approve it, select one of their connected YouTube channels, and publish.

## What is implemented

- FastAPI dashboard, persistent SQLite Video Library, activity history, search/filter, retry and delete.
- Direct upload (single file or batches up to 100) and Google Drive file-ID import (Drive file is downloaded only through the authorized Google account).
- Persistent SQLite-backed analysis and scheduled-publishing queues with in-process background workers, pause/resume, failed-job retry, queue removal, publishing reordering, and recovery of in-flight jobs after restart.
- Bulk review/approval for analyzed videos and scheduled publishing of approved videos only. Scheduled jobs publish automatically when due while the publishing queue is running.
- Hybrid video analysis:
  - If `OPENAI_API_KEY` is set: extracts 10 evenly spaced representative frames (configurable), transcribes audio in 8-minute chunks with OpenAI transcription, and sends frames + transcript to an OpenAI vision model for grounded title/description/tags. If the cloud analysis request fails, it falls back to local Ollama vision when available.
  - Without an OpenAI key: sends sampled frames one at a time to a local Ollama vision model (default `moondream`), then uses a separate local text model (default `llama3.2`) to generate structured metadata. This avoids sending a large multi-image payload to the vision model. Local inference has no per-call cloud model charge but depends on local hardware/model availability. Optional local speech transcription can be enabled with faster-whisper.
  - Generates one recommended title, five alternatives, a content summary, description, tags, hashtags and key moments where detectable.
  - If analysis cannot run, it marks the record `analysis_failed` and explains why; it does not pretend filename-based analysis is genuine.
- Google OAuth connection and channel discovery through the official YouTube Data API. Multiple channels returned by the authorized Google account are stored.
- OAuth credentials are encrypted at rest using a generated local Fernet key (`.token_key`). Session signing secret is generated locally (`.session_secret`). Both files are ignored by Git.
- Real resumable YouTube upload through `videos.insert`; publishing is blocked unless the user explicitly approves metadata and chooses a connected channel.
- Required per-video YouTube disclosures: made-for-kids audience setting, realistic altered/synthetic media disclosure, and paid product placement declaration. Answers are saved with the video and required before approval.
- Google Drive import via the same authorized account, with `drive.readonly` scope.

## Requirements

- Python 3.10+
- FFmpeg is bundled through `imageio-ffmpeg` for frame extraction/audio conversion.
- For cloud hybrid analysis: OpenAI API key.
- For local analysis: Ollama installed and running with a vision model, e.g. `ollama pull llava:7b`.
- For channel connection/publishing: Google Cloud project with YouTube Data API v3 enabled and OAuth Web Client credentials.

## Windows PowerShell setup

Extract the ZIP, open the inner `ai-youtube-publisher` folder in VS Code, then run:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
code .
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000 . API docs are at http://127.0.0.1:8000/docs .

## Configure Google OAuth (required to add a channel)

1. Open Google Cloud Console and create/select a project.
2. Enable **YouTube Data API v3** and **Google Drive API** (Drive import is optional).
3. Configure the OAuth consent screen. Add your Google account as a test user while the app is in Testing mode.
4. Create an OAuth Client ID of type **Web application**.
5. Add this exact Authorized redirect URI: `http://127.0.0.1:8000/oauth/google/callback`.
6. Copy the Client ID and Client Secret into `.env`:

```dotenv
GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-client-secret
GOOGLE_REDIRECT_URI=http://127.0.0.1:8000/oauth/google/callback
```

7. Restart the app, open the dashboard and click **Connect Google / YouTube**. Sign in with the Google account that owns/manages the YouTube channel and grant access. All channels returned by `channels.list(mine=true)` are listed in the dashboard.

Google may require OAuth verification for public use, and YouTube API quota/policy restrictions apply. A local desktop test setup should use a consent-screen test user. Never share `.env`, `.token_key`, `.session_secret`, or the database containing encrypted tokens.

## Configure hybrid video analysis

### Option A — Cloud model (recommended for stronger analysis)

Set in `.env`:

```dotenv
OPENAI_API_KEY=your-openai-api-key
OPENAI_VISION_MODEL=gpt-4o-mini
OPENAI_TRANSCRIPTION_MODEL=whisper-1
```

The service samples up to five frames across the video, extracts audio to mono MP3 for transcription, then asks the vision model to generate grounded metadata. API usage is billed by the provider. Large files may take time to analyze.

### Option B — Local Ollama vision

Install Ollama, then run:

```powershell
ollama pull moondream
ollama pull llama3.2
```

Set:

```dotenv
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_VISION_MODEL=moondream
OLLAMA_TEXT_MODEL=llama3.2
```

The first analysis may be slow while the model loads. Use a vision-capable model; text-only models cannot inspect frames. For offline speech transcription, optionally run `python -m pip install -r local-requirements.txt`, then set `LOCAL_WHISPER_ENABLED=true` and choose `LOCAL_WHISPER_MODEL=base` or `small`. On CPU, local transcription can be slow; a hosted transcription model is faster on many computers.

## Publishing workflow

1. Connect Google / YouTube account.
2. Upload a finished video or import a Drive video.
3. Inspect the content summary and title alternatives.
4. Edit title and description if needed.
5. Choose the connected channel and Public / Unlisted / Private visibility.
6. Save, then explicitly approve title and description.
7. Choose **Publish now** for an immediate upload, or choose a future date/time and **Add to publishing queue**. Both paths require explicit approval and use resumable upload; the app records the returned YouTube video ID and URL. Failures are recorded instead of reported as success.

## Important limitations before public SaaS launch

This is a single-user local application, not yet a multi-tenant hosted SaaS. Before exposing it to customers, add user login, workspace/tenant isolation, CSRF protection, HTTPS-only cookies, rate limiting, dedicated external/distributed job workers, managed object storage, per-tenant OAuth token encryption/key management, deletion/retention controls, audit/security review, and YouTube API compliance checks. OAuth scopes include YouTube read/upload and Drive read access. Use only channels and Drive files the authorizing user is entitled to manage.

## Troubleshooting

- `Google integration packages are missing`: rerun `python -m pip install -r requirements.txt`.
- `Configure GOOGLE_CLIENT_ID...`: complete the OAuth setup above.
- `Could not connect to Ollama`: ensure `ollama serve` is running and the configured vision model is pulled.
- `Video analysis needs FFmpeg`: reinstall requirements; `imageio-ffmpeg` supplies an FFmpeg binary.
- `Analysis failed`: open the video record to see the provider error, correct the configuration, then retry from the analysis queue or video record.
- Queue paused: use the Resume control on the corresponding queue panel.
- Scheduled videos are not publishing: confirm the publishing queue is resumed, the scheduled time has arrived, the video remains approved, and its selected channel is connected.
- Google OAuth redirect mismatch: the redirect URI in Google Cloud must exactly match `GOOGLE_REDIRECT_URI`.
