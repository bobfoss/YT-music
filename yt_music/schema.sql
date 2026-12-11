PRAGMA user_version = 1;
CREATE TABLE IF NOT EXISTS feed_entries (
    position INTEGER PRIMARY KEY,
    video_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artists TEXT NOT NULL,
    album TEXT NOT NULL,
    duration TEXT NOT NULL,
    thumbnail_url TEXT NOT NULL,
    played_label TEXT NOT NULL,
    unavailable INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS feed_entries_video ON feed_entries(video_id, position);
CREATE TABLE IF NOT EXISTS tracks (
    video_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS listening_events (
    event_id TEXT PRIMARY KEY,
    video_id TEXT NOT NULL REFERENCES tracks(video_id),
    listened_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS listening_events_time ON listening_events(listened_at DESC, event_id);
CREATE INDEX IF NOT EXISTS listening_events_video ON listening_events(video_id);
