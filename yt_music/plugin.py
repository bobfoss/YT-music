"""Optional Music page and shared-queue history acquisition."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import Any

from . import __version__
from .acquisition import CaptureStopped, capture_feed
from . import database
from .database import FILTER_KEYS, connection, initialize, search, set_setting, setting, store_feed, store_listens, utc_now


class YTMusicPlugin:
    plugin_id = "music"
    plugin_name = "YT Music"
    plugin_version = __version__
    plugin_api_version = 2
    required_host_features = {"youtube_browse_session_v1", "my_activity_watch_pages_v1", "my_activity_session_v1",
                              "browser_collections_v1", "browser_collection_sections_v1",
                              "browser_collection_headers_v1", "library_video_lookup_v1",
                              "library_video_filter_metadata_v1", "plugin_search_filters_v1",
                              "browser_collection_filter_groups_v1", "history_occurrences_v1",
                              "browser_result_filter_groups_v1", "browser_video_card_artwork_v1",
                              "standalone_search_cards_v1", "browser_collection_item_details_v1",
                              "search_hit_segments_v1", "search_prefixes_v1"}
    search_filter_keys = FILTER_KEYS
    standalone_search_fields = frozenset({"titles", "channel_names", "ids"})
    capabilities = {"music_history", "worker_processes"}
    browser_collection = {"label": "Music", "section": "Music", "item_details": True}
    search_exclusion_paths = {"collection"}
    standalone_search_exclusions = True
    browser_assets = ({"path": "browser.js", "type": "script"}, {"path": "browser.css", "type": "style"})

    def start(self, context: Any) -> None:
        self.context = context
        self.config_path = context.resolve_path(context.plugin_config.get("config") or "plugin-data/music/yt_music.config.json")
        self.config = {"database": "yt_music.sqlite3", "max_feed_pages": 100, "max_activity_pages": 10000}
        if self.config_path.exists():
            self.config.update(json.loads(self.config_path.read_text(encoding="utf-8-sig")))
        else:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self.config_path.write_text(json.dumps(self.config, indent=2) + "\n", encoding="utf-8")
        path = Path(self.config["database"])
        self.db_path = path if path.is_absolute() else self.config_path.parent / path
        initialize(self.db_path)
        with connection(self.db_path) as conn:
            if setting(conn, "syncing") == "1":
                set_setting(conn, "last_error", "The previous refresh was interrupted; saved history retained. Refresh to continue.")
            set_setting(conn, "syncing", "0")

    def status(self) -> dict[str, Any]:
        with connection(self.db_path) as conn:
            result = search(conn, "", 1, 0, "newest")
            result.pop("results")
            count = conn.execute("SELECT COUNT(*) FROM listening_events").fetchone()[0]
            feed_count = conn.execute("SELECT COUNT(*) FROM feed_entries").fetchone()[0]
        return {"state": "ready", **result, "listens": count, "feedEntries": feed_count,
                "adminMetrics": [{"id": "listens", "label": "Exact listens", "value": count, "format": "integer"},
                                 {"id": "feed", "label": "YTM feed entries", "value": feed_count, "format": "integer"}]}

    def worker_processes(self) -> tuple[dict[str, Any], ...]:
        return ({"id": "history", "name": "Refresh Music history", "service": "youtube", "max_in_flight": 1,
                 "description": "Read exact YouTube Music activity, with the YTM history feed as a fallback. Saved history survives failed refreshes.",
                 "hooks": ["library_update"], "admin_surface": "advanced", "button_label": "Refresh Music history"},)

    def plan_worker(self, worker_id: str, context: Any, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        if worker_id != "history":
            raise KeyError(worker_id)
        yield {"task_id": "history", "title": "Refresh YouTube Music listening history"}

    def run_worker(self, worker_id: str, task: dict[str, Any], runtime: Any) -> dict[str, Any]:
        if worker_id != "history":
            raise KeyError(worker_id)
        feed_error = ""
        with connection(self.db_path) as conn:
            set_setting(conn, "syncing", "1")
            set_setting(conn, "last_error", "")
            # A completed baseline may stop once it reaches the previous scan start.
            cutoff = setting(conn, "activity_started_at") if setting(conn, "activity_complete") == "1" else ""
        started_at = utc_now()
        try:
            try:
                rows = capture_feed(self.context.youtube_browse_session("https://music.youtube.com"), runtime.stop_requested,
                                    max(1, int(self.config["max_feed_pages"])))
                with connection(self.db_path) as conn:
                    store_feed(conn, rows)
                runtime.log("info", f"YTM feed: captured {len(rows)} entries")
            except CaptureStopped:
                raise
            except Exception:
                feed_error = "YTM feed could not be refreshed; its saved entries were retained."
                runtime.log("warn", feed_error)
            added = 0
            try:
                with self.context.my_activity_session() as session:
                    for page_number, page in enumerate(session.youtube_watch_pages(), 1):
                        if runtime.stop_requested():
                            raise CaptureStopped("Music history refresh stopped")
                        events = page["events"]
                        with connection(self.db_path) as conn:
                            added += store_listens(conn, events)
                            set_setting(conn, "active_source", "activity")
                            set_setting(conn, "activity_checked_at", utc_now())
                        runtime.log("info", f"Google activity page {page_number}: {added} new Music listens")
                        reached_cutoff = cutoff and any(event["watched_at"] < cutoff for event in events)
                        if page["complete"] or reached_cutoff:
                            with connection(self.db_path) as conn:
                                set_setting(conn, "activity_complete", "1")
                                set_setting(conn, "activity_started_at", started_at)
                                set_setting(conn, "last_error", feed_error)
                            return {"outcome": "complete", "found": added, "processed": page_number,
                                    "message": "Exact Music history refreshed"}
                        if page_number >= max(1, int(self.config["max_activity_pages"])):
                            raise RuntimeError("Activity page limit reached")
            except CaptureStopped:
                raise
            except Exception as exc:
                with connection(self.db_path) as conn:
                    has_feed = bool(setting(conn, "feed_checked_at"))
                    use_feed = has_feed and (getattr(exc, "authentication_required", False)
                                             or not setting(conn, "activity_checked_at"))
                    if use_feed:
                        set_setting(conn, "active_source", "feed")
                    message = ("Refresh the Google cookie. " if getattr(exc, "authentication_required", False)
                               else "Google activity could not finish refreshing. ")
                    message += ("Showing the YTM feed backup; saved exact listens are retained." if use_feed
                                else "Saved history is retained; try refreshing again.")
                    if feed_error:
                        message += " " + feed_error
                    set_setting(conn, "last_error", message)
                runtime.log("warn", message)
                return {"outcome": "partial" if has_feed else "unavailable", "found": added, "failed": 1, "message": message}
        except CaptureStopped:
            from yt_library.plugins import PluginWorkerStopped
            raise PluginWorkerStopped("Music history refresh stopped") from None
        finally:
            with connection(self.db_path) as conn:
                set_setting(conn, "syncing", "0")
                set_setting(conn, "last_attempt", utc_now())

    def video_listen_occurrences(self, video_id: str) -> Iterator[dict[str, Any]]:
        """Supply just the identities and times needed for one video detail card."""
        if not video_id:
            return
        with connection(self.db_path) as conn:
            yield from database.listen_occurrences(conn, [video_id])

    def _attach_playback(self, conn: sqlite3.Connection, items: Collection[dict[str, Any]]) -> None:
        if "library_watch_summaries_v1" not in self.context.host_features:
            return
        ids = sorted({item["video_id"] for item in items if item.get("video_id")})
        if not ids:
            return
        # Reuse the page's reconciliation batch. Feed groups have no exact dates of their own.
        times: dict[str, list[str]] = {}

        def occurrences() -> Iterator[dict[str, Any]]:
            for event in database.listen_occurrences(conn, ids):
                if event["watched_at"]:
                    times.setdefault(event["video_id"], []).append(event["watched_at"])
                yield event

        watches = self.context.library_watch_summaries(occurrences())
        for item in items:
            if item.get("listened_at"):
                item["listen_times"] = times.get(item["video_id"], [])
            if activity := watches.get(item.get("video_id")):
                item["watch_activity"] = activity

    def history_occurrences(self) -> Iterator[dict[str, Any]]:
        with connection(self.db_path) as conn:
            if setting(conn, "active_source") == "activity" or conn.execute("SELECT 1 FROM listening_events LIMIT 1").fetchone():
                rows = conn.execute("""SELECT e.event_id, e.video_id, e.listened_at,
                    COALESCE(NULLIF(f.title,''),t.title) AS title, COALESCE(f.artists,'') AS artists,
                    COALESCE(f.duration,'') AS duration, COALESCE(f.thumbnail_url,'') AS thumbnail_url
                    FROM listening_events e JOIN tracks t ON t.video_id=e.video_id
                    LEFT JOIN feed_entries f ON f.position=(SELECT MIN(position) FROM feed_entries WHERE video_id=e.video_id)
                    ORDER BY e.listened_at DESC, e.event_id""")
                for row in rows:
                    yield {**dict(row), "id": row["event_id"], "activity_id": row["event_id"],
                           "watched_at": row["listened_at"], "channel": row["artists"],
                           "label": "Music", "action": "Listened", "is_listen": True,
                           "url": f"https://music.youtube.com/watch?v={row['video_id']}"}
            else:
                for row in conn.execute("SELECT * FROM feed_entries ORDER BY position"):
                    yield {**dict(row), "id": f"feed:{row['position']}", "channel": row["artists"],
                           "label": "Music", "action": "Listened", "is_listen": True,
                           "url": f"https://music.youtube.com/watch?v={row['video_id']}" if row["video_id"] else ""}

    def _library_metadata(self, conn: sqlite3.Connection) -> tuple[dict[str, Any], ...]:
        video_ids = [row[0] for row in conn.execute(
            "SELECT video_id FROM tracks UNION SELECT video_id FROM feed_entries WHERE video_id<>''")]
        return tuple(self.context.library_videos(video_ids))

    def standalone_search_result_descriptors(
        self, query: str, *, filters: dict[str, bool] | None = None, search_fields: set[str] | None = None,
        excluded_terms: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        with connection(self.db_path) as conn:
            return database.search_descriptors(
                conn, query[:2000], filters, self._library_metadata(conn), search_fields=search_fields,
                excluded_terms=excluded_terms,
            )

    def hydrate_search_results(self, ids: list[str], query: str, *, filters: dict[str, bool] | None = None) -> dict[str, Any]:
        return self.hydrate_standalone_search_results(ids, query, filters=filters)

    def hydrate_standalone_search_results(
        self, ids: list[str], query: str, *, filters: dict[str, bool] | None = None,
        search_fields: set[str] | None = None,
    ) -> dict[str, Any]:
        with connection(self.db_path) as conn:
            items = database.hydrate_search_results(conn, ids, query, search_fields)
            self._attach_playback(conn, items.values())
            return items

    def project_videos(self, video_ids: frozenset[str]) -> Iterator[dict[str, Any]]:
        # A track known only to Music can still open a playable detail panel.
        with connection(self.db_path) as conn:
            rows = conn.execute("""SELECT requested.value AS video_id,
                COALESCE(NULLIF(track.title,''), feed.title,'') AS title
                FROM json_each(?) requested
                LEFT JOIN tracks track ON track.video_id=requested.value
                LEFT JOIN feed_entries feed ON feed.position=(
                    SELECT MIN(position) FROM feed_entries WHERE video_id=requested.value
                )
                WHERE track.video_id IS NOT NULL OR feed.video_id IS NOT NULL""",
                (json.dumps(sorted(video_ids)),))
            yield from map(dict, rows)

    def handle_api(self, method: str, path: str, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]] | None:
        if method != "GET":
            return None
        if path == "status":
            return 200, self.status()
        if path == "videos":
            ids = query.get("id", [])
            if not 1 <= len(ids) <= 500 or any(not re.fullmatch(r"[A-Za-z0-9_-]{11}", value) for value in ids):
                return 400, {"error": "Expected between 1 and 500 YouTube video IDs"}
            with connection(self.db_path) as conn:
                return 200, {"videos": database.listened_video_ids(conn, ids)}
        if path.startswith("items/"):
            video_id = path.removeprefix("items/")
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                return 404, {"error": "Music item not found."}
            with connection(self.db_path) as conn:
                item = database.track_detail(conn, video_id)
            return (200, item) if item else (404, {"error": "Music item not found."})
        if path != "collection":
            return None
        value = lambda key, default="": str((query.get(key) or [default])[0])
        try:
            limit = min(5000, max(1, int(value("limit", "100"))))
            offset = max(0, int(value("offset", "0")))
        except ValueError:
            return 400, {"error": "Invalid pagination"}
        sort = value("sort", "newest")
        if sort not in {"newest", "oldest"}:
            return 400, {"error": "Invalid Music sort"}
        try:
            filters = json.loads(value("filters", "{}"))
            if not isinstance(filters, dict) or any(key not in FILTER_KEYS or type(enabled) is not bool
                                                    for key, enabled in filters.items()):
                raise ValueError("Invalid filters")
        except (ValueError, TypeError):
            return 400, {"error": "Invalid Music filters"}
        with connection(self.db_path) as conn:
            page = search(conn, value("q")[:2000], limit, offset, sort, filters, self._library_metadata(conn),
                          excluded_terms=tuple(query.get("excluded_terms", ())))
            self._attach_playback(conn, page["results"])
            return 200, page

    def handle_browser_asset(self, path: str) -> tuple[str, bytes]:
        if path not in {"browser.js", "browser.css"}:
            raise FileNotFoundError(path)
        return ("text/javascript" if path.endswith(".js") else "text/css"), Path(__file__).with_name(path).read_bytes()


def create_plugin() -> YTMusicPlugin:
    return YTMusicPlugin()
