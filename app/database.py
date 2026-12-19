import os, sqlite3
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()
ROOT = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("DATABASE_PATH", str(ROOT / "data/app.db")))
if not DB_PATH.is_absolute(): DB_PATH = ROOT / DB_PATH
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn

def init_db():
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL, stored_path TEXT,
            source TEXT NOT NULL DEFAULT 'upload', drive_file_id TEXT, channel_name TEXT,
            channel_id TEXT, video_type TEXT DEFAULT 'unknown', title TEXT DEFAULT '',
            description TEXT DEFAULT '', approved INTEGER DEFAULT 0, visibility TEXT DEFAULT 'private',
            status TEXT DEFAULT 'draft', youtube_video_id TEXT, youtube_url TEXT, error TEXT,
            analysis_summary TEXT DEFAULT '', tags TEXT DEFAULT '', created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, video_id INTEGER NOT NULL,
            event TEXT NOT NULL, details TEXT DEFAULT '', created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT UNIQUE NOT NULL,
            channel_name TEXT NOT NULL, thumbnail_url TEXT DEFAULT '', encrypted_credentials TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        existing = {r[1] for r in db.execute("PRAGMA table_info(videos)").fetchall()}
        for name, definition in [("analysis_summary", "TEXT DEFAULT ''"), ("tags", "TEXT DEFAULT ''"), ("title_options", "TEXT DEFAULT '[]'"), ("key_moments", "TEXT DEFAULT '[]'"), ("made_for_kids", "INTEGER DEFAULT NULL"), ("contains_synthetic_media", "INTEGER DEFAULT NULL"), ("contains_paid_promotion", "INTEGER DEFAULT NULL")]:
            if name not in existing: db.execute(f"ALTER TABLE videos ADD COLUMN {name} {definition}")
        db.execute("""CREATE TABLE IF NOT EXISTS analysis_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL UNIQUE REFERENCES videos(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','processing','completed','failed')),
            position INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
            stage TEXT NOT NULL DEFAULT 'queued', progress INTEGER, progress_message TEXT DEFAULT '',
            started_at TEXT, error TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS publishing_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL UNIQUE REFERENCES videos(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'scheduled' CHECK(status IN ('scheduled','processing','completed','failed','cancelled')),
            position INTEGER NOT NULL DEFAULT 0, scheduled_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, error TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS queue_settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        analysis_columns = {r[1] for r in db.execute("PRAGMA table_info(analysis_queue)").fetchall()}
        for name, definition in [("stage", "TEXT NOT NULL DEFAULT 'queued'"), ("progress", "INTEGER"), ("progress_message", "TEXT DEFAULT ''"), ("started_at", "TEXT")]:
            if name not in analysis_columns: db.execute(f"ALTER TABLE analysis_queue ADD COLUMN {name} {definition}")
        db.execute("INSERT OR IGNORE INTO queue_settings(key,value) VALUES('analysis_paused','0')")
        db.execute("INSERT OR IGNORE INTO queue_settings(key,value) VALUES('publishing_paused','0')")
        db.execute("CREATE INDEX IF NOT EXISTS idx_analysis_queue_status_position ON analysis_queue(status,position,id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_publishing_queue_status_schedule ON publishing_queue(status,scheduled_at,position,id)")
        db.execute("UPDATE analysis_queue SET status='queued',stage='queued',progress=0,progress_message='Waiting for analysis worker',started_at=NULL,updated_at=CURRENT_TIMESTAMP WHERE status='processing'")
        db.execute("UPDATE publishing_queue SET status='failed',error='Worker interrupted during publishing; verify the YouTube channel before retrying to avoid duplicate uploads.',updated_at=CURRENT_TIMESTAMP WHERE status='processing'")
        db.execute("UPDATE videos SET status='failed',error='Publishing was interrupted. Check YouTube Studio before retrying.',updated_at=CURRENT_TIMESTAMP WHERE id IN (SELECT video_id FROM publishing_queue WHERE status='failed' AND error LIKE 'Worker interrupted during publishing%')")
        db.execute("UPDATE videos SET status='failed',approved=0,error='Immediate publishing was interrupted. Verify YouTube Studio before approving and trying again.',updated_at=CURRENT_TIMESTAMP WHERE status='publishing'")
        db.commit()

def event(video_id, name, details=""):
    with connect() as db:
        db.execute("INSERT INTO events(video_id,event,details) VALUES(?,?,?)", (video_id, name, details))
        db.commit()
