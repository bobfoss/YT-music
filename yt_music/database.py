"""Plugin-owned current feed storage. No YT Library database access."""

from __future__ import annotations

import sqlite3
import re
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@contextmanager
def connection(path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.create_function("casefold", 1, lambda value: str(value or "").casefold(), deterministic=True)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with connection(path) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            raise ValueError(f"Unsupported Music database version: {version}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))


def setting(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else ""


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def store_feed(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    conn.execute("DELETE FROM feed_entries")
    for position, row in enumerate(rows):
        conn.execute("""INSERT INTO feed_entries VALUES
            (:position,:video_id,:title,:artists,:album,:duration,:thumbnail_url,:played_label,:unavailable)""",
                     {**row, "position": position})
    set_setting(conn, "feed_checked_at", utc_now())
    set_setting(conn, "last_error", "")


def store_listens(conn: sqlite3.Connection, events: list[dict[str, Any]]) -> int:
    from urllib.parse import urlsplit

    added = 0
    for event in events:
        if urlsplit(event.get("url", "")).hostname != "music.youtube.com":
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", event.get("video_id", "")):
            continue
        conn.execute("""INSERT INTO tracks(video_id,title) VALUES (?,?) ON CONFLICT(video_id)
            DO UPDATE SET title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE tracks.title END""",
                     (event["video_id"], event.get("title") or ""))
        added += conn.execute("INSERT OR IGNORE INTO listening_events VALUES (?,?,?)",
                              (event["event_id"], event["video_id"], event["watched_at"])).rowcount
    return added


FILTER_GROUPS = {
    "availability": ("public", "unlisted", "private", "members_only", "unavailable", "unknown"),
    "reaction": ("none", "liked", "disliked"),
    "membership": ("member", "non_member"),
}
FILTER_KEYS = frozenset(f"{group}_{value}" for group, values in FILTER_GROUPS.items() for value in values)


def _music_dataset(source: str) -> str:
    if source == "activity":
        return """(SELECT e.event_id, e.video_id, e.listened_at, 'activity:' || e.event_id AS result_id,
            0 AS feed_ordinal,
            COALESCE(NULLIF(f.title,''), t.title) AS title, COALESCE(f.artists,'') AS artists,
            COALESCE(f.album,'') AS album, COALESCE(f.duration,'') AS duration,
            COALESCE(f.thumbnail_url,'') AS thumbnail_url, COALESCE(f.unavailable,0) AS unavailable
            FROM listening_events e JOIN tracks t ON t.video_id=e.video_id
            LEFT JOIN feed_entries f ON f.position=(SELECT MIN(position) FROM feed_entries WHERE video_id=e.video_id))"""
    return """(SELECT feed_entries.*, NULL AS listened_at, position + 1 AS feed_ordinal,
        'feed:' || position || ':' || COALESCE((SELECT value FROM settings WHERE key='feed_checked_at'), '') AS result_id
        FROM feed_entries)"""


def _filtered_music(
    conn: sqlite3.Connection, source: str, query: str, filters: dict[str, bool] | None,
    library_videos: tuple[dict[str, Any], ...], *, group_tracks: bool = False,
) -> tuple[str, str, list[str], dict[str, int]]:
    dataset = _music_dataset(source)
    conn.execute("DROP TABLE IF EXISTS temp.music_metadata")
    conn.execute("CREATE TEMP TABLE music_metadata(video_id TEXT PRIMARY KEY, availability TEXT, reaction TEXT, membership TEXT)")
    conn.executemany("INSERT INTO music_metadata VALUES (?,?,?,?)", (
        (video["video_id"], video["availability_category"],
         {"LIKE": "liked", "DISLIKE": "disliked"}.get(str(video.get("reaction") or "").upper(), "none"),
         "member" if video.get("playlist_member") else "non_member") for video in library_videos))
    dataset = f"""(SELECT music.*, COALESCE(meta.availability,
        CASE WHEN music.unavailable OR COALESCE(music.video_id,'')='' THEN 'unavailable' ELSE 'unknown' END) AS availability,
        COALESCE(meta.reaction,'none') AS reaction, COALESCE(meta.membership,'non_member') AS membership
        FROM {dataset} music LEFT JOIN music_metadata meta ON meta.video_id=music.video_id)"""
    where, args = [], []
    for term in query.casefold().split():
        where.append("instr(casefold(title || ' ' || artists || ' ' || album), ?) > 0")
        args.append(term)
    if group_tracks:
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", query):
            where = [f"({' AND '.join(where)}) OR video_id = ?"]
            args.append(query)
        matches = " AND ".join(where) or "1"
        dataset = f"""(SELECT music.*,
            COUNT(*) OVER track AS play_count,
            MAX(CASE WHEN {matches} THEN 1 ELSE 0 END) OVER track AS track_matches,
            ROW_NUMBER() OVER (track ORDER BY rtrim(listened_at, 'Z') DESC, feed_ordinal, result_id) AS track_rank
            FROM {dataset} music
            WINDOW track AS (PARTITION BY video_id, CASE WHEN video_id='' THEN result_id END))"""
        where = ["track_rank = 1", "track_matches = 1"]
    clause = " WHERE " + " AND ".join(where) if where else ""
    filter_counts = {key: 0 for key in FILTER_KEYS}
    for group in FILTER_GROUPS:
        for row in conn.execute(f"SELECT {group}, COUNT(*) FROM {dataset}{clause} GROUP BY {group}", args):
            filter_counts[f"{group}_{row[0]}"] = row[1]
    filters = filters or {}
    for group, values in FILTER_GROUPS.items():
        selected = [value for value in values if filters.get(f"{group}_{value}", True)]
        where.append(f"{group} IN ({','.join('?' for _ in selected)})" if selected else "0")
        args.extend(selected)
    clause = " WHERE " + " AND ".join(where)
    return dataset, clause, args, filter_counts


def search(conn: sqlite3.Connection, query: str, limit: int, offset: int, sort: str,
           filters: dict[str, bool] | None = None,
           library_videos: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    source = setting(conn, "active_source") or "feed"
    dataset, clause, args, filter_counts = _filtered_music(conn, source, query, filters, library_videos)
    if source == "activity":
        order = "listened_at ASC, event_id" if sort == "oldest" else "listened_at DESC, event_id"
    else:
        order = "position DESC" if sort == "oldest" else "position ASC"
    total = conn.execute(f"SELECT COUNT(*) FROM {dataset}" + clause, args).fetchone()[0]
    catalog_total = conn.execute(f"SELECT COUNT(*) FROM {dataset}").fetchone()[0]
    offset = min(offset, max(0, (total - 1) // limit * limit))
    rows = conn.execute(f"SELECT * FROM {dataset}{clause} ORDER BY {order} LIMIT ? OFFSET ?", [*args, limit, offset])
    return {"total": total, "catalogTotal": catalog_total, "limit": limit, "offset": offset, "results": [dict(row) for row in rows],
            "filterCounts": filter_counts, "source": source, "checkedAt": setting(conn, source + "_checked_at"), "lastAttempt": setting(conn, "last_attempt"),
            "historyComplete": setting(conn, "activity_complete") == "1", "syncing": setting(conn, "syncing") == "1",
            "error": setting(conn, "last_error")}


def search_descriptors(
    conn: sqlite3.Connection, query: str, filters: dict[str, bool] | None,
    library_videos: tuple[dict[str, Any], ...],
) -> dict[str, Any]:
    source = setting(conn, "active_source") or "feed"
    dataset, clause, args, counts = _filtered_music(conn, source, query, filters, library_videos, group_tracks=True)
    event_id = "event_id" if source == "activity" else "NULL"
    rows = conn.execute(f"""SELECT result_id AS id, video_id, title, listened_at AS newest_at,
        listened_at AS oldest_at, feed_ordinal, play_count, {event_id} AS history_event_id FROM {dataset}{clause}""", args)
    return {"descriptors": [dict(row) for row in rows], "filterCounts": counts}


def track_detail(conn: sqlite3.Connection, video_id: str) -> dict[str, Any] | None:
    preferred = setting(conn, "active_source") or "feed"
    for source in (preferred, "activity" if preferred == "feed" else "feed"):
        order = "rtrim(listened_at, 'Z') DESC, event_id" if source == "activity" else "position"
        row = conn.execute(
            f"SELECT *, COUNT(*) OVER () AS play_count FROM {_music_dataset(source)} WHERE video_id=? ORDER BY {order} LIMIT 1",
            (video_id,),
        ).fetchone()
        if row:
            listens = [value[0] for value in conn.execute(
                "SELECT listened_at FROM listening_events WHERE video_id=? ORDER BY listened_at", (video_id,),
            )] if source == "activity" else []
            return {**dict(row), "source": source, "listen_times": listens}
    return None


def hydrate_search_results(conn: sqlite3.Connection, ids: list[str]) -> dict[str, Any]:
    items = {}
    for source in ("activity", "feed"):
        source_ids = [identity for identity in ids if identity.startswith(source + ":")]
        if not source_ids:
            continue
        rows = conn.execute(f"SELECT * FROM {_music_dataset(source)} WHERE result_id IN (SELECT value FROM json_each(?))",
                            (json.dumps(source_ids),))
        items.update((row["result_id"], dict(row)) for row in rows)
    return items
