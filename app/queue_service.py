"""Persistent background workers for video analysis and scheduled publishing."""
import json
from datetime import datetime
from pathlib import Path

from app.database import connect, event
from app.services import analyze_video


def setting(key, default="0"):
    with connect() as db:
        row = db.execute("SELECT value FROM queue_settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    with connect() as db:
        db.execute("""INSERT INTO queue_settings(key,value,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP""", (key, str(value)))
        db.commit()


def enqueue_analysis(video_id):
    with connect() as db:
        position = db.execute("SELECT COALESCE(MAX(position),0)+1 FROM analysis_queue").fetchone()[0]
        db.execute("""INSERT INTO analysis_queue(video_id,status,position,stage,progress,progress_message,started_at) VALUES(?,'queued',?,'queued',0,'Waiting for analysis worker',NULL)
        ON CONFLICT(video_id) DO UPDATE SET status='queued',stage='queued',progress=0,progress_message='Waiting for analysis worker',started_at=NULL,error=NULL,updated_at=CURRENT_TIMESTAMP""", (video_id, position))
        db.execute("UPDATE videos SET status='analysis_queued',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?", (video_id,))
        db.commit()
    event(video_id, "analysis_queued", "Added to persistent analysis queue")


def process_analysis_once():
    if setting("analysis_paused") == "1":
        return False
    with connect() as db:
        row = db.execute("""SELECT q.id AS queue_id,q.video_id,v.* FROM analysis_queue q
            JOIN videos v ON v.id=q.video_id WHERE q.status='queued'
            ORDER BY q.position,q.id LIMIT 1""").fetchone()
        if not row:
            return False
        item = dict(row)
        changed = db.execute("""UPDATE analysis_queue SET status='processing',stage='starting',progress=1,
            progress_message='Starting video analysis',started_at=CURRENT_TIMESTAMP,attempts=attempts+1,
            updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='queued'""", (item["queue_id"],)).rowcount
        if not changed:
            return False
        db.execute("UPDATE videos SET status='analyzing',updated_at=CURRENT_TIMESTAMP WHERE id=?", (item["video_id"],))
        db.commit()
    def report_progress(stage, progress, message):
        safe_progress = max(0, min(99, int(progress))) if progress is not None else None
        with connect() as progress_db:
            progress_db.execute("""UPDATE analysis_queue SET stage=?,progress=?,progress_message=?,
                updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='processing'""",
                (stage, safe_progress, str(message)[:240], item["queue_id"]))
            progress_db.commit()

    try:
        result = analyze_video(item["stored_path"], item["filename"], item.get("video_type") or "unknown",
                               progress_callback=report_progress)
        with connect() as db:
            db.execute("""UPDATE videos SET title=?,description=?,analysis_summary=?,tags=?,title_options=?,
                key_moments=?,status='awaiting_approval',approved=0,error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (result["title"], result["description"], result["summary"], ", ".join(result["tags"]),
                 json.dumps(result.get("title_options", [])), json.dumps(result.get("key_moments", [])), item["video_id"]))
            db.execute("""UPDATE analysis_queue SET status='completed',stage='completed',progress=100,
                progress_message='Analysis completed; ready for review',error=NULL,updated_at=CURRENT_TIMESTAMP
                WHERE id=?""", (item["queue_id"],))
            db.commit()
        event(item["video_id"], "video_analyzed", f"{result.get('provider','AI')}; completed by analysis queue")
    except Exception as exc:
        with connect() as db:
            db.execute("UPDATE videos SET status='analysis_failed',error=?,approved=0,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                       (str(exc), item["video_id"]))
            db.execute("""UPDATE analysis_queue SET status='failed',stage='failed',progress=NULL,
                progress_message='Analysis failed',error=?,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                       (str(exc), item["queue_id"]))
            db.commit()
        event(item["video_id"], "analysis_failed", str(exc))
    return True


def enqueue_publishing(video_ids, scheduled_at):
    accepted = []
    with connect() as db:
        for video_id in video_ids:
            row = db.execute("SELECT approved,status,channel_id,stored_path,made_for_kids,contains_synthetic_media,contains_paid_promotion FROM videos WHERE id=?", (video_id,)).fetchone()
            if (not row or not row["approved"] or row["status"] != "approved"
                    or not row["channel_id"] or not row["stored_path"] or not Path(row["stored_path"]).is_file()
                    or any(row[key] is None for key in ("made_for_kids","contains_synthetic_media","contains_paid_promotion"))
                    or not db.execute("SELECT 1 FROM channels WHERE channel_id=?", (row["channel_id"],)).fetchone()):
                continue
            if db.execute("SELECT 1 FROM publishing_queue WHERE video_id=? AND status IN ('scheduled','processing')", (video_id,)).fetchone():
                continue
            position = db.execute("SELECT COALESCE(MAX(position),0)+1 FROM publishing_queue").fetchone()[0]
            db.execute("""INSERT INTO publishing_queue(video_id,status,position,scheduled_at)
                VALUES(?,'scheduled',?,?) ON CONFLICT(video_id) DO UPDATE SET status='scheduled',
                position=excluded.position,scheduled_at=excluded.scheduled_at,error=NULL,updated_at=CURRENT_TIMESTAMP""",
                (video_id, position, scheduled_at))
            accepted.append(video_id)
        db.commit()
    for video_id in accepted:
        event(video_id, "publishing_scheduled", f"Scheduled for {scheduled_at}")
    return accepted


def process_publish_once():
    if setting("publishing_paused") == "1":
        return False
    now = datetime.now().astimezone().replace(tzinfo=None).isoformat(timespec="seconds")
    with connect() as db:
        row = db.execute("""SELECT q.id AS queue_id,q.video_id,v.* FROM publishing_queue q
            JOIN videos v ON v.id=q.video_id WHERE q.status='scheduled' AND q.scheduled_at<=?
            ORDER BY q.position,q.scheduled_at,q.id LIMIT 1""", (now,)).fetchone()
        if not row:
            return False
        item = dict(row)
        if not item.get("approved") or item.get("status") == "published":
            db.execute("UPDATE publishing_queue SET status='cancelled',error='Approval missing or already published',updated_at=CURRENT_TIMESTAMP WHERE id=?", (item["queue_id"],))
            db.commit()
            return True
        changed = db.execute("UPDATE publishing_queue SET status='processing',attempts=attempts+1,updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='scheduled'", (item["queue_id"],)).rowcount
        if not changed:
            return False
        db.commit()
    try:
        from app.integrations.youtube import YouTubePublisher
        if not item.get("channel_id"):
            raise RuntimeError("Select a connected YouTube channel before scheduling.")
        with connect() as db:
            channel = db.execute("SELECT * FROM channels WHERE channel_id=?", (item["channel_id"],)).fetchone()
        if not channel:
            raise RuntimeError("Selected YouTube channel is no longer connected.")
        if not item.get("stored_path") or not Path(item["stored_path"]).exists():
            raise RuntimeError("Video file is unavailable locally.")
        video_id = YouTubePublisher().publish(
            file_path=item["stored_path"], title=item["title"], description=item["description"],
            channel_id=item["channel_id"], visibility=item["visibility"],
            credentials_blob=channel["encrypted_credentials"],
            tags=[x.strip() for x in (item.get("tags") or "").split(",") if x.strip()],
            made_for_kids=bool(item["made_for_kids"]),
            contains_synthetic_media=bool(item["contains_synthetic_media"]),
            contains_paid_promotion=bool(item["contains_paid_promotion"]))
        url = "https://www.youtube.com/watch?v=" + video_id
        with connect() as db:
            db.execute("UPDATE videos SET status='published',youtube_video_id=?,youtube_url=?,error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?", (video_id,url,item["video_id"]))
            db.execute("UPDATE publishing_queue SET status='completed',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?", (item["queue_id"],))
            db.commit()
        event(item["video_id"], "published", url)
    except Exception as exc:
        with connect() as db:
            db.execute("UPDATE videos SET status='failed',error=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (str(exc),item["video_id"]))
            db.execute("UPDATE publishing_queue SET status='failed',error=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (str(exc),item["queue_id"]))
            db.commit()
        event(item["video_id"], "publish_failed", str(exc))
    return True
