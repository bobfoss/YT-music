(() => {
  'use strict';
  const api = window.YTLibraryBrowserPlugins;
  if (!api || api.apiVersion !== 2) return;
  const element = (tag, className, text = '') => {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  };
  const musicLink = {
    externalLabel: 'YouTube Music',
    externalIconHtml: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6.5" stroke-width="1.2"/><path d="M10 8.5v7l6-3.5z" fill="currentColor" stroke="none"/></svg>',
  };
  const musicUrl = videoId => videoId ? `https://music.youtube.com/watch?v=${encodeURIComponent(videoId)}` : '';

  async function prepareVideoLinks(entities, host) {
    const listened = new Set();
    const lookup = [];
    for (const {id, item} of entities) {
      if (!/^[A-Za-z0-9_-]{11}$/.test(id)) continue;
      if (item.provider_url === musicUrl(id)
          || item.track_activity?.some(play => play.pluginId === 'music' && play.count > 0)) {
        listened.add(id);
      } else {
        lookup.push(id);
      }
    }
    for (let start = 0; start < lookup.length; start += 500) {
      const result = await host.requestJson('videos', {id: lookup.slice(start, start + 500)});
      for (const id of result.videos) listened.add(id);
    }
    return listened;
  }

  function renderVideoLink({id, item}, listened) {
    if (!listened.has(id) || item.provider_url === musicUrl(id)) return null;
    const link = element('a', 'external-link');
    link.href = musicUrl(id);
    link.target = '_blank';
    link.rel = 'noreferrer';
    link.title = `Open on ${musicLink.externalLabel}`;
    link.setAttribute('aria-label', `Open ${item.metadata_title || id} on ${musicLink.externalLabel}`);
    link.innerHTML = musicLink.externalIconHtml;
    return {actions: [link]};
  }

  function renderHeader(payload, host) {
    const header = element('div', 'ytm-header');
    const exact = payload.source === 'activity';
    const message = element('div', 'details', exact
      ? `Exact listening history from Google activity${payload.historyComplete ? '' : (payload.syncing ? ' · Initial collection in progress' : ' · Initial collection incomplete')}`
      : 'YouTube Music history feed · Date groups are shown as supplied by YTM');
    if (payload.checkedAt) message.append(document.createTextNode(` · Checked ${host.ui.formatTime(payload.checkedAt)}`));
    const progress = element('span', 'details', payload.syncing ? 'Collecting history in the background. Use Refresh to check progress.' : '');
    progress.setAttribute('role', 'status');
    const controls = element('div', 'ytm-controls');
    const source = element('a', '', 'Open YTM history');
    source.href = 'https://music.youtube.com/history';
    source.target = '_blank'; source.rel = 'noreferrer';
    controls.append(source, progress);
    header.append(message, controls);
    if (payload.error) header.append(element('div', 'details', payload.error));
    if (!payload.checkedAt && !payload.syncing) header.append(element('div', 'details', 'Use Refresh Music history in Admin > Advanced > Plugins > YT Music to load your listening history.'));
    return header;
  }

  function trackPlayback(item, ui, watches = item.watch_activity) {
    const listens = (item.listen_times || []).map(value => ui.dateKey(value)).filter(Boolean);
    return {
      provider_label: 'Music', provider_action: 'Listened',
      latest_watch_at: item.listened_at, watch_count: item.play_count,
      watch_activity: watches, track_activity: [],
      is_listen: true,
      listen_dates: listens,
      watch_dates: ui.watchSparklineHtml ? watches?.watch_dates || [] : listens,
      watch_progress_percent: 0, watch_resume_seconds: 0,
    };
  }

  function trackRows(item, ui) {
    const plays = Number(item.play_count);
    const grouped = Number.isInteger(plays) && plays > 0;
    if (ui.playbackRowsHtml && grouped) {
      const playback = trackPlayback(item, ui);
      return {
        watchedHtml: ui.playbackRowsHtml(playback, item.listened_at ? undefined : item.played_label),
        sparklineHtml: ui.watchSparklineHtml?.(playback),
      };
    }
    const timing = item.listened_at
      ? `${grouped ? 'Last listened' : 'Listened'} ${ui.formatTime(item.listened_at)}`
      : item.played_label;
    if (ui.watchedLineHtml) {
      return {watchedHtml: ui.watchedLineHtml(
        {watch_count: grouped ? plays : 0}, {action: 'Listened', noun: 'play', plural: 'plays'}, timing,
      )};
    }
    const summary = [timing, grouped ? `${plays.toLocaleString()} ${plays === 1 ? 'play' : 'plays'}` : '']
      .filter(Boolean).join(' · ');
    return {watchDateHtml: `<div class="details video-watch-date">${ui.escapeHtml(summary)}</div>`};
  }

  function renderResult(item, host) {
    const escape = host.ui.escapeHtml;
    const card = host.ui.createVideoCard({
      className: 'ytm-card', resultKind: 'Music', title: item.title, videoId: item.video_id,
      thumbnailUrl: item.thumbnail_url,
      thumbnailPlaceholder: true,
      localUrl: host.ui.localCollectionItemHref(item.video_id),
      externalUrl: musicUrl(item.video_id), ...musicLink, detailLabel: 'music',
      channelHtml: escape(item.artists),
      details: [escape(item.album)], durationDetails: [item.duration ? `<span>Duration ${escape(item.duration)}</span>` : ''],
      badges: item.unavailable ? [{label: 'Unavailable'}] : [],
      ...trackRows(item, host.ui),
    });
    card.dataset.musicEntry = item.event_id || String(item.position);
    return card;
  }

  async function fetchItemDetail(videoId, host) {
    const [item, canonical] = await Promise.all([
      host.requestJson(`items/${encodeURIComponent(videoId)}`),
      /^[A-Za-z0-9_-]{11}$/.test(videoId) ? host.libraryVideoDetail(videoId) : null,
    ]);
    return { ...item, title: canonical?.metadata_title || item.title, canonical };
  }

  function renderItemDetail(item, host) {
    const canonical = item.canonical || {};
    const watches = canonical.watch_count && canonical.track_activity?.some(row => row.pluginId === 'music' && row.count > 0)
      ? {watch_count: canonical.watch_count, latest_watch_at: canonical.latest_watch_at,
        watch_progress_percent: canonical.watch_progress_percent, watch_dates: canonical.watch_dates} : undefined;
    const article = host.ui.createVideoDetailCard({
      ...canonical,
      video_id: item.video_id,
      metadata_title: item.title,
      metadata_channel: canonical.metadata_channel || item.artists,
      metadata_duration: canonical.metadata_duration || item.duration,
      album: item.album,
      provider_thumbnail_url: item.thumbnail_url,
      availability_category: canonical.availability_category || (item.unavailable ? 'unavailable' : 'unknown'),
      played_label: item.played_label,
      ...trackPlayback(item, host.ui, watches),
    }, { externalUrl: musicUrl(item.video_id), ...musicLink });
    return article;
  }

  const filterGroups = {
    Availability: ['public', 'unlisted', 'private', 'members_only', 'unavailable', 'unknown'],
    Reactions: ['none', 'liked', 'disliked'],
    'Playlist membership': ['member', 'non_member'],
  };
  const prefixes = {Availability: 'availability', Reactions: 'reaction', 'Playlist membership': 'membership'};
  const labels = {members_only: 'members only', none: 'no reaction', non_member: 'non-member'};
  const filters = Object.entries(filterGroups).flatMap(([group, values]) => values.map(value => {
    const key = `${prefixes[group]}_${value}`;
    return {key, group, label: labels[value] || value, hashParam: `music-${key}`,
      disabledPreferenceKey: `plugins.music.filters.hide_${key}`};
  }));

  const fetchMusic = ({query, limit, offset, sort, filters = {}}, host) => host.requestJson('collection', {
    q: query, limit, offset, sort: sort === 'oldest' ? 'oldest' : 'newest', filters: JSON.stringify(filters),
  });

  api.register({
    id: 'music',
    entityCards: api.features?.entityCards === 1 ? {
      capability: 'music_history', kinds: ['video'],
      prepare: prepareVideoLinks, render: renderVideoLink,
    } : undefined,
    collection: {
      sorts: ['newest', 'oldest'], renderHeader,
      fetch: fetchMusic,
      itemDetail: { fetch: fetchItemDetail, render: renderItemDetail, ...musicLink },
    },
    search: {
      capability: 'music_history', label: 'Music', filters,
      serverCollectionResults: true, fetchEmptyQuery: true, defaultEnabled: true,
      catalogCount: status => Number(status?.pluginStatus?.total || 0),
      renderResult,
    },
  });
})();
