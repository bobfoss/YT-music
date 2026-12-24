"""Plugin-owned current feed storage. No YT Library database access."""

from __future__ import annotations

import sqlite3
import re
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from yt_library.search_hits import text_segments

try:
    from yt_library.search_hits import search_parts
except ImportError:  # Hosts before search_phrases_v1.
    search_parts = None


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


def _music_terms(query: str) -> tuple[list[str], bool]:
    folded = query.casefold()
    if search_parts is not None and '"' in folded:
        parts = search_parts(folded)
        if any(quoted for _, quoted in parts):
            return [text for text, _ in parts], True
    return folded.split(), False


def music_search_hits(row: dict, query: str, fields: set[str] | None = None) -> list[dict]:
    terms, quoted = _music_terms(query)
    if not terms:
        return []
    columns = (("titles", "title", "Track title"), ("channel_names", "artists", "Artist"),
               ("album", "album", "Album"))
    allowed = [column for column in columns if fields is None or column[0] in fields]
    hits = []
    combined = " ".join(str(row.get(column) or "") for _, column, _ in allowed).casefold()
    for field, column, label in allowed:
        value = str(row.get(column) or "")
        if all(term in (combined if fields is None and not quoted else value.casefold()) for term in terms):
            segments = text_segments(value, terms)
            if any(segment.get("match") for segment in segments):
                hits.append({"field": field, "label": label, "segments": segments})
    if (fields is None or "ids" in fields) and len(terms) == 1 and re.fullmatch(r"[a-z0-9_-]{11}", terms[0]):
        if (video_id := str(row.get("video_id") or "")).lower() == terms[0]:
            hits.append({"field": "ids", "segments": [{"text": video_id, "match": True}]})
    return hits


def attach_music_search_hits(conn: sqlite3.Connection, source: str, rows: list[dict], query: str,
                             search_fields: set[str] | None = None) -> None:
    if not query.strip():
        return
    alternate = {}
    if source == "feed":
        for row in rows:
            row["searchHits"] = music_search_hits(row, query, search_fields)
        ids = {row["video_id"] for row in rows if row["video_id"] and not row["searchHits"]}
        if ids:
            for row in conn.execute("""
                SELECT * FROM feed_entries WHERE video_id IN (SELECT value FROM json_each(?)) ORDER BY position
            """, (json.dumps(sorted(ids)),)):
                if hits := music_search_hits(dict(row), query, search_fields):
                    alternate.setdefault(row["video_id"], hits)
    for row in rows:
        if source == "activity":
            row["searchHits"] = music_search_hits(row, query, search_fields)
        elif not row["searchHits"] and row["video_id"] in alternate:
            row["searchHits"] = alternate[row["video_id"]]


def _filtered_music(
    conn: sqlite3.Connection, source: str, query: str, filters: dict[str, bool] | None,
    library_videos: tuple[dict[str, Any], ...],
    search_fields: set[str] | None = None,
    excluded_terms: tuple[str, ...] = (),
) -> tuple[str, str, list[str], dict[str, int], int]:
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
    terms, quoted = _music_terms(query)
    columns = (
        ["title", "artists", "album"] if search_fields is None
        else [column for field, column in (("titles", "title"), ("channel_names", "artists")) if field in search_fields]
    )
    text_fields = columns if quoted or search_fields is not None else [" || ' ' || ".join(columns)]
    matches = "1"
    args = []
    if terms:
        matches = " OR ".join(
            "(" + " AND ".join(f"instr(casefold({column}), ?) > 0" for _ in terms) + ")"
            for column in text_fields
        ) or "0"
        args = terms * len(text_fields)
    if (search_fields is None or "ids" in search_fields) and len(terms) == 1 and re.fullmatch(r"[a-z0-9_-]{11}", terms[0]):
        matches = f"({matches}) OR lower(video_id) = ?"
        args.append(terms[0])
    track_matches = f"MAX(CASE WHEN {matches} THEN 1 ELSE 0 END) OVER track"
    if excluded_terms:
        omit = [f"instr(casefold({column}), omitted.value) > 0" for column in columns]
        if search_fields is None or "ids" in search_fields:
            omit.append("lower(video_id) = omitted.value")
        if omit:
            excluded = "EXISTS (SELECT 1 FROM json_each(?) omitted WHERE " + " OR ".join(omit) + ")"
            track_matches += f" AND NOT MAX({excluded}) OVER track"
            args.append(json.dumps([term for word in excluded_terms for term in _music_terms(word)[0]]))
    dataset = f"""(SELECT music.*,
        COUNT(*) OVER track AS play_count,
        ({track_matches}) AS track_matches,
        ROW_NUMBER() OVER (track ORDER BY rtrim(listened_at, 'Z') DESC, feed_ordinal, result_id) AS track_rank
        FROM {dataset} music
        WINDOW track AS (PARTITION BY video_id, CASE WHEN video_id='' THEN result_id END))"""
    facet_columns = [
        f"COUNT(*) FILTER (WHERE track_matches = 1 AND {group} = '{value}') AS {group}_{value}"
        for group, values in FILTER_GROUPS.items() for value in values
    ]
    filter_counts = dict(conn.execute(
        f"SELECT COUNT(*) AS catalog_total, {', '.join(facet_columns)} FROM {dataset} WHERE track_rank = 1",
        args,
    ).fetchone())
    catalog_total = filter_counts.pop("catalog_total")
    where = ["track_rank = 1", "track_matches = 1"]
    filters = filters or {}
    for group, values in FILTER_GROUPS.items():
        selected = [value for value in values if filters.get(f"{group}_{value}", True)]
        where.append(f"{group} IN ({','.join('?' for _ in selected)})" if selected else "0")
        args.extend(selected)
    clause = " WHERE " + " AND ".join(where)
    return dataset, clause, args, filter_counts, catalog_total


def search(conn: sqlite3.Connection, query: str, limit: int, offset: int, sort: str,
           filters: dict[str, bool] | None = None,
           library_videos: tuple[dict[str, Any], ...] = (), *, excluded_terms: tuple[str, ...] = ()) -> dict[str, Any]:
    source = setting(conn, "active_source") or "feed"
    dataset, clause, args, filter_counts, catalog_total = _filtered_music(
        conn, source, query, filters, library_videos, excluded_terms=excluded_terms,
    )
    if source == "activity":
        direction = "ASC" if sort == "oldest" else "DESC"
        order = f"rtrim(listened_at, 'Z') {direction}, event_id"
    else:
        order = "position DESC" if sort == "oldest" else "position ASC"
    total = conn.execute(f"SELECT COUNT(*) FROM {dataset}" + clause, args).fetchone()[0]
    offset = min(offset, max(0, (total - 1) // limit * limit))
    rows = [dict(row) for row in conn.execute(f"SELECT * FROM {dataset}{clause} ORDER BY {order} LIMIT ? OFFSET ?",
                                             [*args, limit, offset])]
    attach_music_search_hits(conn, source, rows, query)
    return {"total": total, "catalogTotal": catalog_total, "limit": limit, "offset": offset, "results": rows,
            "filterCounts": filter_counts, "source": source, "checkedAt": setting(conn, source + "_checked_at"), "lastAttempt": setting(conn, "last_attempt"),
            "historyComplete": setting(conn, "activity_complete") == "1", "syncing": setting(conn, "syncing") == "1",
            "error": setting(conn, "last_error")}


def search_descriptors(
    conn: sqlite3.Connection, query: str, filters: dict[str, bool] | None,
    library_videos: tuple[dict[str, Any], ...],
    *, search_fields: set[str] | None = None,
    excluded_terms: tuple[str, ...] = (),
) -> dict[str, Any]:
    source = setting(conn, "active_source") or "feed"
    dataset, clause, args, counts, _ = _filtered_music(
        conn, source, query, filters, library_videos, search_fields, excluded_terms,
    )
    event_id = "event_id" if source == "activity" else "NULL"
    rows = conn.execute(f"""SELECT result_id AS id, video_id, title, listened_at AS newest_at,
        listened_at AS oldest_at, feed_ordinal, play_count, {event_id} AS history_event_id FROM {dataset}{clause}""", args)
    return {"descriptors": [dict(row) for row in rows], "filterCounts": counts}


def listened_video_ids(conn: sqlite3.Connection, video_ids: list[str]) -> list[str]:
    """Match saved listens in either history source without loading track metadata."""
    rows = conn.execute("""
        WITH requested AS (SELECT value FROM json_each(?))
        SELECT video_id FROM listening_events WHERE video_id IN requested
        UNION
        SELECT video_id FROM feed_entries WHERE video_id IN requested
    """, (json.dumps(video_ids),))
    return [row[0] for row in rows]


def listen_occurrences(conn: sqlite3.Connection, video_ids: list[str]) -> Iterator[dict[str, Any]]:
    """Prefer exact events for each requested track, including during a feed fallback."""
    rows = conn.execute("""
        WITH requested AS (SELECT value FROM json_each(?))
        SELECT event_id AS id, event_id AS activity_id, video_id, listened_at AS watched_at,
               '' AS played_label, NULL AS position
        FROM listening_events WHERE video_id IN requested
        UNION ALL
        SELECT 'feed:' || position, NULL, video_id, NULL, played_label, position
        FROM feed_entries f WHERE video_id IN requested
            AND NOT EXISTS (SELECT 1 FROM listening_events e WHERE e.video_id=f.video_id)
        ORDER BY watched_at DESC, position, id
    """, (json.dumps(video_ids),))
    yield from map(dict, rows)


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


def hydrate_search_results(conn: sqlite3.Connection, ids: list[str], query: str = "",
                           search_fields: set[str] | None = None) -> dict[str, Any]:
    items = {}
    for source in ("activity", "feed"):
        source_ids = [identity for identity in ids if identity.startswith(source + ":")]
        if not source_ids:
            continue
        rows = [dict(row) for row in conn.execute(
            f"SELECT * FROM {_music_dataset(source)} WHERE result_id IN (SELECT value FROM json_each(?))",
            (json.dumps(source_ids),))]
        attach_music_search_hits(conn, source, rows, query, search_fields)
        items.update((row["result_id"], row) for row in rows)
    return items
