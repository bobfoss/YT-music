# YT Music

Optional YouTube Music listening history for YT Library. Adds **Music → Music**
at `/music`, with search, chronological sorting, pagination and shared card layouts.
Track titles and thumbnails in the library open a local Music detail page at
`/music/<video-id>`. It uses saved listening history and available library metadata.
The detail title and circular play icon open the track in YouTube Music.
The same icon marks YouTube Music links on collection, History and Search cards.

On video cards, a circular play icon beside the YouTube link opens the same
video ID in YouTube Music when saved activity or the Music history feed shows
a listen. The plugin uses the host's card actions and checks missing evidence
in batches of up to 500 IDs against its local database. Cards already linking
to YouTube Music keep a single shortcut.

On hosts with `video_listen_occurrences_v1`, video details show the last
listen and play count alongside watches, newest first. The plugin looks up
only the requested video ID and prefers saved exact listens even while the
Music page is using its backup feed. If only feed entries exist for that ID,
the card shows a play count without assigning a time. YTL matches shared
activity IDs or exact video/time overlaps once, so a matched listen no longer
counts as a watch. Music details reuse the separate watches from that lookup.

On hosts with `ui.watchSparklineHtml`, Music cards and details show watches
as teal circles and listens as amber diamonds on one chart. Hover over a
group to see each day's counts. Feed entries without dates still count
toward plays and leave the timeline unchanged.

With `library_watch_summaries_v1`, the Music collection and standalone Search
cards also show watches, including completion. The plugin supplies listens for
the current page in one batch. Both activity lines use YTL's newest-first
ordering, with undated feed entries last. Track sorting still follows listens.

The page prefers exact Google My Activity records whose source URL identifies
`music.youtube.com`. Ordinary YouTube watches are not classified by title, artist
or video category. The plugin stores each listening occurrence, with stable IDs
to make refreshes idempotent. No core history rows are inserted or removed.

If Google authentication is unavailable, the page switches to the authenticated YouTube
Music history feed. It displays the feed's date groups and ordering without
inventing timestamps. The saved exact history survives this fallback. A later
successful Google refresh returns to exact history automatically. A transient
network or parser failure retains available exact history. The source and
last successful check are shown on the page.

The home Search page and Music page include Availability, Reactions and Playlist
membership filters under the Music sidebar section. Home Search includes Music
results, with a Music checkbox checked by default. Unchecking it hides Music
occurrences and canonical cards identified by the host as Music-only history.
The top-level choice persists in the Search URL, including across reloads.
In home Search, Titles matches track titles, IDs matches track identifiers, and
Channels matches the artists supplied by YouTube Music.
With a host supporting `search_exclusions_v1`, use `song -remix` to exclude
matching tracks before counting and paging. This keeps all plays of a track
together even if the title changed between listens.
This version requires YTL's `search_prefixes_v1`. Update YTL first.
Unquoted words match prefixes in any order within one field. For example,
`liv str` matches “Streaming live” in a track title. The Music page checks
titles, artists and albums separately. Double quotes match consecutive whole
words. `festival -"live stream"` excludes tracks containing that phrase.
An ID fragment matches anywhere. A quoted ID requires the complete value.
Home Search and the Music page group saved listens by video ID, with the latest
listen and total plays per track. Home Search labels mixed results Music even
with a single listen. The plugin marks listens in History so that a match
on the video's description alone can use the same label.
Newest sorts tracks by their latest listen. Undated
backup tracks follow dated results in Search and keep their feed ordering on the
Music page. History shows individual listens.
The Music filters use current canonical library metadata through the host's read-only lookup;
no account fetch is needed when toggling a filter. Membership means membership in
any playlist stored in YTL. Tracks absent from YTL have unknown availability
(unless the feed explicitly says unavailable), no known reaction, and no library
playlist membership. Filters combine across groups and apply before pagination.
Filter counts represent matching tracks on both pages, independently of filter
selection. Choices persist across both pages
in preferences and shareable URLs.

Music also contributes listens to the combined **History** page and daily heatmap.
The host merges shared Google activity IDs and exact video/time overlaps once,
labels listens as Music, and keeps distinct repetitions. It uses canonical video
metadata where available, without importing Music rows into core storage.
Artwork is rendered by the host's shared video-card builder, also used by Search
and History, through the `browser_video_card_artwork_v1` feature.
Saved exact listens remain on History when the Google cookie expires; the Music
page still switches to its feed backup. With no exact listens saved, History
shows feed entries at the end with their original date-group labels, excluded
from the daily heatmap. Music sidebar filters do not filter the combined History.

## Install for development

Requires YTL plugin API 2 and the feature declarations in `ytl-plugin.json`.
From the YT Library checkout:

```powershell
.\.venv\Scripts\python.exe -m pip install --no-deps -e '../YT Music'
```

Add `"music": {"enabled": true, "config": "plugin-data/music/yt_music.config.json"}`
under `plugins` in `yt_library.config.json`, then restart using
`scripts\service.ps1 restart`. Open **Admin**, enable **Advanced**, then select
**Plugins → YT Music → Refresh Music history**. Normal library Update also queues
it. The Music page shows collection status and a link to YTM history.

YTL owns both cookie sessions, proxy policy, authenticated requests, request
pacing, queue state, and logs. No new OAuth grant or copied credentials are needed.
The Google cookie must cover My Activity; YTM uses the configured YouTube cookie.

The initial Google collection walks the account's YouTube activity and selects
explicit Music listens. It can take time for large accounts. Completed baselines
allow subsequent updates to stop at the previous collection's start time. A
cancelled or failed initial collection retains its saved listens and can safely
be retried. `max_activity_pages` (default 10000) and `max_feed_pages` (100) bound
collection. Reaching a limit does not claim a complete history. Data deleted from
Google is not automatically deleted from this local history.

Configuration and SQLite data live outside the package under `plugin-data/music/`
by default. They are personal runtime data. Disabling or removing the plugin hides
the Music page and preserves its data. Database schema 1 supports fresh creation
and repeat initialization; future changes require explicit migrations.

## Verification

Run with the host virtual environment:

```powershell
$env:PYTHONPATH = (Resolve-Path '../YT Library').Path
..\'YT Library'\.venv\Scripts\python.exe -m unittest discover -s tests -v
..\'YT Library'\.venv\Scripts\python.exe -m ruff check .
```

The tests import the host's pure search hit helpers from the adjacent YTL checkout.
