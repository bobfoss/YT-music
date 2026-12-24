from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock

from yt_music.acquisition import CaptureStopped, capture_feed, parse_feed_page
from yt_music.database import connection, initialize, search, set_setting, setting, store_feed, store_listens
from yt_music.plugin import YTMusicPlugin


def row(video_id="abcdefghijk", title="Song"):
    return {"musicResponsiveListItemRenderer": {
        "playlistItemData": {"videoId": video_id},
        "flexColumns": [{"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": value}]}}}
                        for value in (title, "Artist", "Album")],
    }}


def page(*items, token=""):
    shelf = {"title": {"runs": [{"text": "Last week"}]}, "contents": list(items)}
    if token:
        shelf["continuations"] = [{"nextContinuationData": {"continuation": token}}]
    return {"contents": [{"musicShelfRenderer": shelf}]}


def event(identity="one", date="2026-11-22T08:15:00.123456Z", host="music.youtube.com"):
    return {"event_id": identity, "video_id": "abcdefghijk", "watched_at": date, "title": "Song",
            "url": f"https://{host}/watch?v=abcdefghijk"}


class AuthError(RuntimeError):
    authentication_required = True


class AcquisitionTests(unittest.TestCase):
    def test_feed_preserves_duplicates_missing_titles_and_coarse_dates(self):
        rows, tokens = parse_feed_page(page(row(), row(title="")))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["title"], "")
        self.assertEqual(rows[0]["played_label"], "Last week")
        self.assertNotIn("listened_at", rows[0])
        self.assertEqual(tokens, [])

    def test_complete_pagination_and_loop_or_limit_rejection(self):
        transport = Mock()
        transport.browse.side_effect = [page(row(), token="next"), page(row())]
        self.assertEqual(len(capture_feed(transport, lambda: False)), 2)
        transport.browse.side_effect = [page(row(), token="next"), page(row(), token="next")]
        with self.assertRaisesRegex(ValueError, "repeated"):
            capture_feed(transport, lambda: False)
        transport.browse.side_effect = [page(row(), token="next")]
        with self.assertRaisesRegex(ValueError, "page limit"):
            capture_feed(transport, lambda: False, 1)

    def test_unrecognized_signed_out_and_cancelled_feeds_are_not_empty_success(self):
        for data in ({}, {"error": {}}, {"responseContext": {"loggedOut": True}}, page({"unknownRenderer": {}})):
            with self.assertRaises(ValueError):
                parse_feed_page(data)
        transport = Mock()
        with self.assertRaises(CaptureStopped):
            capture_feed(transport, lambda: True)
        transport.browse.assert_not_called()
        self.assertEqual(parse_feed_page({"musicNotifierShelfRenderer": {"title": {"simpleText": "Your history is empty"}}}), ([], []))


class MusicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.context = Mock()
        self.context.plugin_config = {}
        self.context.host_features = frozenset()
        self.context.library_videos.return_value = ()
        self.context.resolve_path.side_effect = lambda value: self.root / value
        self.context.youtube_browse_session.return_value.browse.return_value = page(row())
        self.activity = Mock()
        self.activity.youtube_watch_pages.return_value = iter([{"events": [event(), event("two", "2026-11-22T08:16:00Z"), event("ordinary", host="www.youtube.com")], "complete": True}])
        self.context.my_activity_session.return_value = nullcontext(self.activity)
        self.runtime = Mock()
        self.runtime.stop_requested.return_value = False
        self.plugin = YTMusicPlugin()
        self.plugin.start(self.context)

    def test_video_links_match_saved_events_and_feed_by_exact_id_only(self):
        self.plugin.run_worker("history", {}, self.runtime)
        with connection(self.plugin.db_path) as conn:
            feed, _ = parse_feed_page(page(row("-1234567890"), row("-1234567890"), row("other000000")))
            store_feed(conn, feed)
            conn.execute("INSERT INTO tracks(video_id, title) VALUES ('nolisten123', 'Song')")
        self.context.library_videos.reset_mock()
        ids = ["abcdefghijk", "-1234567890", "abcdefghijk", "nolisten123", "missing0000"]
        code, payload = self.plugin.handle_api("GET", "videos", {"id": ids})
        self.assertEqual(code, 200)
        self.assertCountEqual(payload["videos"], ["abcdefghijk", "-1234567890"])
        self.context.library_videos.assert_not_called()
        self.assertEqual(self.plugin.handle_api("GET", "videos", {"id": ["missing0000"]}), (200, {"videos": []}))
        for invalid in ([], ["abc"], ["abcdefghijk", "wrong"], ["abcdefghijk"] * 501):
            self.assertEqual(self.plugin.handle_api("GET", "videos", {"id": invalid})[0], 400)
        self.assertIsNone(self.plugin.handle_api("POST", "videos", {"id": ids}))

    def test_item_detail_shows_saved_listen_summary_and_coarse_feed_fallback(self):
        self.plugin.run_worker("history", {}, self.runtime)
        status, item = self.plugin.handle_api("GET", "items/abcdefghijk", {})
        self.assertEqual(status, 200)
        self.assertEqual(item["source"], "activity")
        self.assertEqual(item["play_count"], 2)
        self.assertEqual(item["listened_at"], "2026-11-22T08:16:00Z")
        self.assertEqual(len(item["listen_times"]), 2)
        projected, = self.plugin.project_videos(frozenset({"abcdefghijk", "missing0000"}))
        self.assertEqual(projected, {"video_id": "abcdefghijk", "title": item["title"]})
        self.context.my_activity_session.side_effect = AuthError("cookie expired")
        self.plugin.run_worker("history", {}, self.runtime)
        status, item = self.plugin.handle_api("GET", "items/abcdefghijk", {})
        self.assertEqual(status, 200)
        self.assertEqual(item["source"], "feed")
        self.assertEqual(item["played_label"], "Last week")
        self.assertIsNone(item["listened_at"])
        self.assertEqual(item["listen_times"], [])
        for item_id in ("missing0000", "wrong"):
            self.assertEqual(self.plugin.handle_api("GET", f"items/{item_id}", {})[0], 404)

    def test_search_groups_by_track_with_latest_listen_count_and_shared_filters(self):
        self.plugin.run_worker("history", {}, self.runtime)
        projection = self.plugin.standalone_search_result_descriptors("Song")
        track, = projection["descriptors"]
        self.assertEqual(track["history_event_id"], "two")
        self.assertEqual(track["newest_at"], "2026-11-22T08:16:00Z")
        self.assertEqual(track["play_count"], 2)
        self.assertEqual(projection["filterCounts"]["reaction_none"], 1)
        excluded = self.plugin.standalone_search_result_descriptors("Song", filters={"reaction_none": False})
        self.assertEqual(excluded["descriptors"], [])
        self.assertEqual(excluded["filterCounts"], projection["filterCounts"])
        hydrated = self.plugin.hydrate_search_results(["activity:two"], "Song")
        self.assertEqual({key: row["event_id"] for key, row in hydrated.items()}, {"activity:two": "two"})
        self.assertEqual(len(list(self.plugin.history_occurrences())), 2)
        code, collection = self.plugin.handle_api("GET", "collection", {"q": ["Song"]})
        self.assertEqual(code, 200)
        self.assertEqual(collection["total"], 1)
        self.assertEqual(collection["filterCounts"], projection["filterCounts"])
        item, = collection["results"]
        self.assertEqual(item["result_id"], track["id"])
        self.assertEqual(item["listened_at"], track["newest_at"])
        self.assertEqual(item["play_count"], track["play_count"])
        self.assertEqual(self.plugin.status()["total"], 1)
        self.assertEqual(self.plugin.status()["listens"], 2)

    def test_watch_summaries_use_one_batch_for_only_the_visible_tracks(self):
        self.plugin.run_worker("history", {}, self.runtime)
        with connection(self.plugin.db_path) as conn:
            store_listens(conn, [{**event("other", "2026-11-20T08:00:00Z"), "video_id": "12345678901"}])
        self.context.host_features = {"library_watch_summaries_v1"}
        watch = {"watch_count": 3, "latest_watch_at": "2026-11-20T06:00:00Z", "watch_progress_percent": 80}
        batches = []

        def lookup(events):
            batches.append([item["id"] for item in events])
            return {"abcdefghijk": watch}

        self.context.library_watch_summaries.side_effect = lookup
        _, page = self.plugin.handle_api("GET", "collection", {"limit": ["1"]})
        item, = page["results"]
        self.assertEqual(item["watch_activity"], watch)
        self.assertEqual(item["play_count"], 2)
        self.assertEqual(item["listen_times"], ["2026-11-22T08:16:00Z", event()["watched_at"]])
        self.assertEqual(batches, [["two", "one"]])
        hydrated = self.plugin.hydrate_search_results(["activity:two", "activity:other"], "")
        self.assertEqual(hydrated["activity:two"]["watch_activity"], watch)
        self.assertNotIn("watch_activity", hydrated["activity:other"])
        self.assertEqual(hydrated["activity:two"]["listen_times"], item["listen_times"])
        self.assertEqual(hydrated["activity:other"]["listen_times"], ["2026-11-20T08:00:00Z"])
        self.assertEqual(batches[1:], [["two", "one", "other"]])
        self.context.host_features = frozenset()
        _, page = self.plugin.handle_api("GET", "collection", {})
        self.assertNotIn("watch_activity", page["results"][0])
        self.assertEqual(len(batches), 2)

    def test_feed_page_never_plots_exact_listens_from_a_different_source(self):
        self.plugin.run_worker("history", {}, self.runtime)
        with connection(self.plugin.db_path) as conn:
            set_setting(conn, "active_source", "feed")
        self.context.host_features = {"library_watch_summaries_v1"}
        self.context.library_watch_summaries.side_effect = lambda rows: dict.fromkeys(
            (row["video_id"] for row in rows), {"watch_count": 1, "watch_dates": ["2026-11-20"]})
        _, page = self.plugin.handle_api("GET", "collection", {})
        item, = page["results"]
        self.assertEqual(item["watch_activity"]["watch_dates"], ["2026-11-20"])
        self.assertNotIn("listen_times", item)

    def test_feed_descriptors_keep_unknown_times_and_reject_previous_feed_snapshots(self):
        self.activity.youtube_watch_pages.return_value = iter([])
        self.context.my_activity_session.side_effect = AuthError("expired")
        self.plugin.run_worker("history", {}, self.runtime)
        entry, = self.plugin.standalone_search_result_descriptors("")["descriptors"]
        self.assertIsNone(entry["newest_at"])
        self.assertIsNone(entry["history_event_id"])
        self.assertEqual(entry["feed_ordinal"], 1)
        self.assertEqual(self.plugin.hydrate_search_results([entry["id"]], "")[entry["id"]]["played_label"], "Last week")
        self.plugin.run_worker("history", {}, self.runtime)
        self.assertEqual(self.plugin.hydrate_search_results([entry["id"]], ""), {})

    def test_grouped_feed_keeps_distinct_ids_and_preserves_latest_observation_for_text_match(self):
        self.context.my_activity_session.side_effect = AuthError("expired")
        self.context.youtube_browse_session.return_value.browse.return_value = page(
            row(title="Current title"), row(title="Old title"), row(video_id="zyxwvutsrqp", title="Current title"),
            row(video_id="", title="Unavailable"), row(video_id="", title="Unavailable"),
        )
        self.plugin.run_worker("history", {}, self.runtime)
        tracks = self.plugin.standalone_search_result_descriptors("Current title")["descriptors"]
        self.assertEqual({r["video_id"]: r["play_count"] for r in tracks}, {"abcdefghijk": 2, "zyxwvutsrqp": 1})
        track, = self.plugin.standalone_search_result_descriptors("Old title")["descriptors"]
        self.assertEqual(track["title"], "Current title")
        self.assertEqual(track["feed_ordinal"], 1)
        self.assertIsNone(track["newest_at"])
        _, collection = self.plugin.handle_api("GET", "collection", {"q": ["Old title"]})
        item, = collection["results"]
        self.assertEqual(item["result_id"], track["id"])
        self.assertEqual(item["play_count"], 2)
        hit, = item["searchHits"]
        self.assertEqual(hit["field"], "titles")
        self.assertEqual("".join(segment["text"] for segment in hit["segments"]), "Old title")
        self.assertEqual([segment["text"] for segment in hit["segments"] if segment.get("match")], ["Old", "title"])
        self.assertEqual(item["played_label"], "Last week")
        self.assertIsNone(item["listened_at"])
        self.assertEqual(collection["catalogTotal"], 4)
        _, collection = self.plugin.handle_api("GET", "collection", {"sort": ["oldest"]})
        self.assertEqual([item["position"] for item in collection["results"]], [4, 3, 2, 0])
        self.assertEqual(len(list(self.plugin.history_occurrences())), 5)

    def test_exact_source_repeated_listens_idempotence_and_fallback_recovery(self):
        result = self.plugin.run_worker("history", {}, self.runtime)
        self.assertEqual(result["found"], 2)
        self.assertEqual(self.plugin.status()["source"], "activity")
        self.assertEqual(self.plugin.status()["listens"], 2)
        self.context.my_activity_session.side_effect = AuthError("cookie expired")
        self.plugin.run_worker("history", {}, self.runtime)
        self.assertEqual(self.plugin.status()["source"], "feed")
        self.assertEqual(self.plugin.status()["listens"], 2)
        self.context.my_activity_session.side_effect = None
        self.activity.youtube_watch_pages.return_value = iter([{"events": [event()], "complete": True}])
        self.plugin.run_worker("history", {}, self.runtime)
        self.assertEqual(self.plugin.status()["source"], "activity")
        self.assertEqual(self.plugin.status()["listens"], 2)
        self.runtime.discover_videos.assert_not_called()

    def test_valid_empty_primary_is_preferred_over_feed(self):
        self.activity.youtube_watch_pages.return_value = iter([{"events": [], "complete": True}])
        self.plugin.run_worker("history", {}, self.runtime)
        self.assertEqual(self.plugin.status()["source"], "activity")
        self.assertEqual(self.plugin.status()["total"], 0)

    def test_transient_failure_preserves_available_exact_history(self):
        self.plugin.run_worker("history", {}, self.runtime)
        self.context.my_activity_session.side_effect = RuntimeError("temporary network failure")
        self.plugin.run_worker("history", {}, self.runtime)
        self.assertEqual(self.plugin.status()["source"], "activity")
        self.assertEqual(self.plugin.status()["listens"], 2)

    def test_failed_partial_feed_retains_snapshot_and_exact_data(self):
        self.plugin.run_worker("history", {}, self.runtime)
        self.context.youtube_browse_session.return_value.browse.side_effect = [page(row(title="Different"), token="next"), RuntimeError("network")]
        self.context.my_activity_session.side_effect = RuntimeError("expired")
        self.plugin.run_worker("history", {}, self.runtime)
        with connection(self.plugin.db_path) as conn:
            self.assertEqual(conn.execute("SELECT title FROM feed_entries").fetchone()[0], "Song")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM listening_events").fetchone()[0], 2)

    def test_no_completed_baseline_on_limit_and_incremental_early_stop_after_baseline(self):
        self.plugin.config["max_activity_pages"] = 1
        self.activity.youtube_watch_pages.return_value = iter([{"events": [event()], "complete": False}])
        result = self.plugin.run_worker("history", {}, self.runtime)
        self.assertEqual(result["outcome"], "partial")
        self.assertFalse(self.plugin.status()["historyComplete"])
        self.activity.youtube_watch_pages.return_value = iter([{"events": [event()], "complete": True}])
        self.plugin.run_worker("history", {}, self.runtime)
        def pages():
            yield {"events": [event(date="2020-01-01T00:00:00Z")], "complete": False}
            raise AssertionError("Must stop after reaching completed baseline")
        self.activity.youtube_watch_pages.return_value = pages()
        self.assertEqual(self.plugin.run_worker("history", {}, self.runtime)["outcome"], "complete")

    def test_search_sort_unicode_pagination_and_invalid_input(self):
        self.plugin.run_worker("history", {}, self.runtime)
        with connection(self.plugin.db_path) as conn:
            other_id = "12345678901"
            store_listens(conn, [{**event("other", "2026-11-22T08:16:00.500Z"), "video_id": other_id}])
            rows, _ = parse_feed_page(page(row(title="Beyoncé 100%_"), row(other_id, title="Beyoncé 100%_")))
            store_feed(conn, rows)
            result = search(conn, "BEYONCÉ 100%_", 1, 0, "oldest")
            self.assertEqual(result["total"], 2)
            self.assertEqual(result["results"][0]["event_id"], "two")
            self.assertEqual(search(conn, "", 1, 0, "newest")["results"][0]["event_id"], "other")
            last_page = search(conn, "", 1, 99, "newest")
            self.assertEqual(last_page["offset"], 1)
            self.assertEqual(last_page["results"][0]["event_id"], "two")
        self.assertEqual(self.plugin.handle_api("GET", "collection", {"limit": ["invalid"]})[0], 400)
        self.assertEqual(self.plugin.handle_api("GET", "collection", {"sort": ["sql"]})[0], 400)
        self.assertIsNone(self.plugin.handle_api("POST", "collection", {}))

    def test_standalone_search_respects_host_title_and_channel_name_fields(self):
        with connection(self.plugin.db_path) as conn:
            rows, _ = parse_feed_page(page(row("Abcdefghijk")))
            store_feed(conn, rows)
        lookup = self.plugin.standalone_search_result_descriptors
        self.assertEqual(lookup('Artist', search_fields={'titles'})['descriptors'], [])
        self.assertEqual(lookup('Song', search_fields={'channel_names'})['descriptors'], [])
        artist, = lookup('Artist', search_fields={'channel_names'})['descriptors']
        self.assertEqual(artist['video_id'], 'Abcdefghijk')
        items = self.plugin.hydrate_standalone_search_results([artist['id']], 'Artist', search_fields={'channel_names'})
        self.assertEqual(items[artist['id']]['searchHits'], [
            {"field": "channel_names", "label": "Artist", "segments": [{"text": "Artist", "match": True}]},
        ])
        self.assertEqual(lookup('abcdefghijk', search_fields={'titles'})['descriptors'], [])
        self.assertEqual(lookup('abcdefghijk', search_fields={'ids'})['descriptors'][0]['title'], 'Song')
        self.assertEqual(lookup('Song', search_fields=set())['descriptors'], [])

    def test_quoted_search_matches_one_field_for_collection_and_standalone_tracks(self):
        with connection(self.plugin.db_path) as conn:
            rows, _ = parse_feed_page(page(row("Abcdefghijk", title="Live stream from festival"),
                                           row("12345678901", title="Festival live new stream")))
            store_feed(conn, rows)
        query = 'festival "live stream"'
        collection = lambda params: self.plugin.handle_api("GET", "collection", params)[1]
        positive = collection({"q": [query]})
        self.assertEqual(positive["total"], 1)
        hits = positive["results"][0]["searchHits"]
        self.assertEqual([s["text"] for s in hits[0]["segments"] if s.get("match")], ["Live stream", "festival"])
        self.assertEqual(collection({"q": ['artist "live stream"']})["total"], 0)
        self.assertEqual(collection({"q": ['"stream live"']})["total"], 0)
        self.assertEqual(collection({"q": ['"festival artist"']})["total"], 0)
        negative = collection({"q": ["festival"], "excluded_terms": ['"live stream"']})
        self.assertEqual([r["video_id"] for r in negative["results"]], ["12345678901"])
        lookup = self.plugin.standalone_search_result_descriptors
        self.assertEqual([r["video_id"] for r in lookup(query)["descriptors"]], ["Abcdefghijk"])

    def test_prefixes_quotes_and_id_fragments_use_the_same_track_fields(self):
        with connection(self.plugin.db_path) as conn:
            rows, _ = parse_feed_page(page(row("Abcdefghijk", title="Streaming live"),
                                           row("12345678901", title="Olive stream")))
            store_feed(conn, rows)
        collection = lambda params: self.plugin.handle_api("GET", "collection", params)[1]
        for query, ids in (("liv str", ["Abcdefghijk"]), ("str live", ["Abcdefghijk"]),
                           ('"streaming live"', ["Abcdefghijk"]), ('"stream live"', []),
                           ('"live stream"', []), ("artist stream", []), ("album artist", []),
                           ("defgh", ["Abcdefghijk"]), ('"defgh"', []), ('"abcdefghijk"', ["Abcdefghijk"])):
            with self.subTest(query=query):
                result = collection({"q": [query]})
                self.assertEqual([item["video_id"] for item in result["results"]], ids)
                standalone = self.plugin.standalone_search_result_descriptors(
                    query, search_fields={"titles", "ids", "channel_names"})
                self.assertEqual([item["video_id"] for item in standalone["descriptors"]], ids)
        hits = collection({"q": ["liv str"]})["results"][0]["searchHits"]
        self.assertEqual([s["text"] for s in hits[0]["segments"] if s.get("match")], ["Streaming", "live"])
        for exclusion, total in (("liv", 1), ('"liv"', 2), ("defgh", 1), ('"defgh"', 2)):
            result = collection({"q": ["str"], "excluded_terms": [exclusion]})
            self.assertEqual((result["total"], result["filterCounts"]["reaction_none"]), (total, total))

    def test_track_exclusions_precede_paging_and_filter_counts(self):
        with connection(self.plugin.db_path) as conn:
            rows, _ = parse_feed_page(page(row("Abcdefghijk", title="Song remix"), row("12345678901", title="Song")))
            store_feed(conn, rows)
        for term in ("", "song"):
            status, result = self.plugin.handle_api("GET", "collection", {
                "q": [term], "excluded_terms": ["REMIX", "live"], "limit": ["1"], "offset": ["1"],
            })
            self.assertEqual((status, result["total"], result["offset"]), (200, 1, 0))
            self.assertEqual(result["results"][0]["video_id"], "12345678901")
            self.assertEqual(result["filterCounts"]["reaction_none"], 1)
        lookup = self.plugin.standalone_search_result_descriptors
        self.assertEqual(len(lookup("Song", search_fields={"titles"}, excluded_terms=("artist",))["descriptors"]), 2)
        self.assertFalse(lookup("Song", search_fields={"titles", "channel_names"}, excluded_terms=("artist",))["descriptors"])

    def test_collection_filters_count_tracks_in_both_sources(self):
        from yt_music.database import FILTER_GROUPS, set_setting
        self.plugin.run_worker("history", {}, self.runtime)
        with connection(self.plugin.db_path) as conn:
            store_listens(conn, [{**event("other"), "video_id": "12345678901"}])
            rows, _ = parse_feed_page(page(row(), row(), row("12345678901")))
            store_feed(conn, rows)
        self.context.library_videos.return_value = (
            {"video_id": "abcdefghijk", "availability_category": "public", "reaction": "LIKE", "playlist_member": 1},
        )
        def request(filters=None, **kwargs):
            code, result = self.plugin.handle_api("GET", "collection", {
                "filters": [json.dumps(filters or {})], **{key: [str(value)] for key, value in kwargs.items()}})
            self.assertEqual(code, 200)
            return result
        for source in ("activity", "feed"):
            with connection(self.plugin.db_path) as conn:
                set_setting(conn, "active_source", source)
            baseline = request()
            self.assertEqual(baseline["total"], 2)
            self.assertEqual(baseline["filterCounts"]["availability_unknown"], 1)
            for group, values in FILTER_GROUPS.items():
                filters = {f"{group}_{value}": False for value in values}
                self.assertEqual(request(filters)["total"], 0)
            for filters in ({"availability_unknown": False}, {"reaction_none": False}, {"membership_non_member": False}):
                result = request(filters, limit=1, offset=99)
                self.assertEqual(result["total"], 1)
                self.assertEqual(result["offset"], 0)
                self.assertEqual(result["catalogTotal"], 2)
                self.assertEqual(result["results"][0]["play_count"], 2)
                self.assertEqual(result["filterCounts"], baseline["filterCounts"])
            self.assertEqual(request({"reaction_liked": False, "membership_non_member": False})["total"], 0)
            self.assertEqual(request(q="absent")["filterCounts"]["reaction_liked"], 0)
        # Read current metadata on every request; do not persist a stale canonical copy.
        self.context.library_videos.return_value = ()
        self.assertEqual(request({"availability_unknown": False})["total"], 0)
        for value in ('[]', '{"bogus":true}', '{"reaction_liked":1}', 'not json'):
            self.assertEqual(self.plugin.handle_api("GET", "collection", {"filters": [value]})[0], 400)

    def test_explicit_unavailable_feed_evidence_and_all_host_categories(self):
        from yt_music.database import FILTER_GROUPS
        rows, _ = parse_feed_page(page(row()))
        rows[0]["unavailable"] = 1
        with connection(self.plugin.db_path) as conn:
            store_feed(conn, rows)
            self.assertEqual(search(conn, "", 10, 0, "newest")["filterCounts"]["availability_unavailable"], 1)
            for category in FILTER_GROUPS["availability"]:
                result = search(conn, "", 10, 0, "newest", library_videos=(
                    {"video_id": "abcdefghijk", "availability_category": category, "reaction": "DISLIKE", "playlist_member": 0},))
                self.assertEqual(result["filterCounts"][f"availability_{category}"], 1)
                self.assertEqual(result["filterCounts"]["reaction_disliked"], 1)

    def test_video_listens_prefer_saved_exact_events_then_feed_for_that_id(self):
        feed, _ = parse_feed_page(page(row(), row("12345678901"), row("12345678901")))
        with connection(self.plugin.db_path) as conn:
            store_feed(conn, feed)
            store_listens(conn, [event(), event("two"), {**event("other"), "video_id": "23456789012"}])
        listens = self.plugin.video_listen_occurrences
        exact = list(listens("abcdefghijk"))
        self.assertEqual([item["id"] for item in exact], ["one", "two"])
        for item in exact:
            self.assertEqual(item["video_id"], "abcdefghijk")
            self.assertEqual(item["activity_id"], item["id"])
            self.assertEqual(item["watched_at"], event()["watched_at"])
        fallback = list(listens("12345678901"))
        self.assertEqual([item["id"] for item in fallback], ["feed:1", "feed:2"])
        self.assertTrue(all(item["played_label"] == "Last week" and not item.get("watched_at") for item in fallback))
        self.assertEqual(list(listens("nothinghere")), [])
        self.assertEqual(list(listens("")), [])

    def test_history_contribution_keeps_exact_identities_and_raw_fallback_labels(self):
        self.plugin.run_worker("history", {}, self.runtime)
        rows = list(self.plugin.history_occurrences())
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], "two")
        self.assertEqual(rows[0]["activity_id"], "two")
        self.assertEqual(rows[0]["watched_at"], "2026-11-22T08:16:00Z")
        self.assertEqual(rows[0]["label"], "Music")
        self.assertIs(rows[0]["is_listen"], True)
        self.context.my_activity_session.side_effect = AuthError("expired")
        self.plugin.run_worker("history", {}, self.runtime)
        rows = list(self.plugin.history_occurrences())
        self.assertEqual(len(rows), 2)  # Credential expiry cannot erase dated History.
        with connection(self.plugin.db_path) as conn:
            conn.execute("DELETE FROM listening_events")
        rows = list(self.plugin.history_occurrences())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["played_label"], "Last week")
        self.assertIs(rows[0]["is_listen"], True)
        self.assertNotIn("watched_at", rows[0])
        self.assertNotIn("watch_date", rows[0])

    def test_fresh_schema_reinitialization_preserves_data_and_rejects_future_version(self):
        with connection(self.plugin.db_path) as conn:
            store_listens(conn, [event()])
            conn.execute("DROP INDEX listening_events_video")
        initialize(self.plugin.db_path)
        with connection(self.plugin.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM listening_events").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA index_info(listening_events_video)").fetchone()["name"], "video_id")
            conn.execute("PRAGMA user_version=999")
        with self.assertRaises(ValueError):
            initialize(self.plugin.db_path)

    def test_assets_manifest_and_stable_worker_identity(self):
        process, = self.plugin.worker_processes()
        self.assertEqual(process["admin_surface"], "advanced")
        self.assertEqual(process["button_label"], "Refresh Music history")
        self.assertEqual(process["hooks"], ["library_update"])
        one = list(self.plugin.plan_worker("history", SimpleNamespace(), {}))
        self.assertEqual(one, list(self.plugin.plan_worker("history", SimpleNamespace(), {"manual": True})))
        manifest = json.loads(Path(__file__).parents[1].joinpath("yt_music/ytl-plugin.json").read_text())
        self.assertEqual(set(manifest["required_host_features"]), self.plugin.required_host_features)
        with self.assertRaises(FileNotFoundError):
            self.plugin.handle_browser_asset("../schema.sql")
        with connection(self.plugin.db_path) as conn:
            self.assertEqual(setting(conn, "syncing"), "0")


if __name__ == "__main__":
    unittest.main()
