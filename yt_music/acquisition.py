"""Parse the authenticated Music feed without inventing listening timestamps."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlsplit


class CaptureStopped(RuntimeError):
    pass


def walk(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    return str(value.get("simpleText") or "".join(str(run.get("text") or "") for run in value.get("runs", []) if isinstance(run, dict)))


def parse_item(item: dict[str, Any], label: str) -> dict[str, Any]:
    columns = [col.get("musicResponsiveListItemFlexColumnRenderer", {}).get("text", {}) for col in item.get("flexColumns", [])]
    video_id = str(item.get("playlistItemData", {}).get("videoId") or "")
    if not video_id and columns:
        video_id = next((str(n["watchEndpoint"].get("videoId") or "") for n in walk(columns[0]) if "watchEndpoint" in n), "")
    if video_id and not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("YouTube Music returned an invalid video identity")
    title = text(columns[0]) if columns else ""
    if not video_id and not title:
        raise ValueError("YouTube Music returned a history entry without identity")
    thumbs = [t for n in walk(item.get("thumbnail", {})) for t in n.get("thumbnails", [])
              if isinstance(t, dict) and urlsplit(str(t.get("url", ""))).scheme == "https"]
    thumb = max(thumbs, key=lambda t: int(t.get("width") or 0), default={})
    fixed = item.get("fixedColumns", [])
    duration = text(fixed[0].get("musicResponsiveListItemFixedColumnRenderer", {}).get("text")) if fixed else ""
    return {"video_id": video_id, "title": title, "artists": text(columns[1]) if len(columns) > 1 else "",
            "album": text(columns[2]) if len(columns) > 2 else "", "duration": duration,
            "thumbnail_url": str(thumb.get("url") or ""), "played_label": label,
            "unavailable": int(not video_id or item.get("musicItemRendererDisplayPolicy") == "MUSIC_ITEM_RENDERER_DISPLAY_POLICY_GREY_OUT")}


def parse_feed_page(data: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    if data.get("error") or any(n.get("loggedOut") is True for n in walk(data)):
        raise ValueError("YouTube Music history could not be authenticated")
    shelves = [n[k] for n in walk(data) for k in ("musicShelfRenderer", "musicShelfContinuation") if k in n]
    rows = []
    for shelf in shelves:
        label = text(shelf.get("title"))
        for content in shelf.get("contents", []):
            renderer = content.get("musicResponsiveListItemRenderer")
            if renderer:
                rows.append(parse_item(renderer, label))
            elif "continuationItemRenderer" not in content:
                raise ValueError("YouTube Music history contains an unsupported entry; saved history retained")
    tokens = list(dict.fromkeys(str(n[k]["continuation"]) for n in walk(data)
                               for k in ("nextContinuationData", "continuationCommand")
                               if isinstance(n.get(k), dict) and n[k].get("continuation")))
    if not shelves:
        messages = [text(n["musicNotifierShelfRenderer"].get("title")) for n in walk(data) if "musicNotifierShelfRenderer" in n]
        if not any(message.lower() in {"your history is empty", "no history yet", "you haven't listened to anything yet"} for message in messages):
            raise ValueError("YouTube Music did not expose a recognized history feed; saved history retained")
    return rows, tokens


def capture_feed(session: Any, should_stop: Callable[[], bool], max_pages: int = 100) -> list[dict[str, Any]]:
    rows, pending, seen = [], [""], set()
    for _ in range(max_pages):
        if should_stop():
            raise CaptureStopped("Music history refresh stopped")
        token = pending.pop(0)
        data = session.browse(continuation=token) if token else session.browse(browse_id="FEmusic_history")
        page, tokens = parse_feed_page(data)
        rows.extend(page)
        if len(rows) > 250_000:
            raise ValueError("YouTube Music history exceeded the entry limit; saved history retained")
        for continuation in tokens:
            if continuation in seen:
                raise ValueError("YouTube Music repeated a continuation; saved history retained")
            seen.add(continuation)
            pending.append(continuation)
        if not pending:
            if should_stop():
                raise CaptureStopped("Music history refresh stopped")
            return rows
    raise ValueError("YouTube Music history exceeded the page limit; saved history retained")
