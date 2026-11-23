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
  let refreshing = false;

  function renderHeader(payload, host) {
    const header = element('div', 'ytm-header');
    const exact = payload.source === 'activity';
    const message = element('div', 'details', exact
      ? `Exact listening history from Google activity${payload.historyComplete ? '' : (payload.syncing ? ' · Initial collection in progress' : ' · Initial collection incomplete')}`
      : 'YouTube Music history feed · Date groups are shown as supplied by YTM');
    if (payload.checkedAt) message.append(document.createTextNode(` · Checked ${host.ui.formatTime(payload.checkedAt)}`));
    const button = element('button', '', refreshing || payload.syncing ? 'Refreshing…' : 'Refresh Music history');
    button.type = 'button';
    button.disabled = refreshing || payload.syncing;
    const progress = element('span', 'details', payload.syncing ? 'Collecting history in the background. Use Refresh to check progress.' : '');
    progress.setAttribute('role', 'status');
    button.addEventListener('click', async () => {
      if (refreshing) return;
      refreshing = true;
      button.disabled = true;
      button.textContent = 'Refreshing…';
      try {
        const previous = (await host.requestJson('status')).lastAttempt;
        await host.enqueueWorker('history');
        progress.textContent = 'Refresh queued…';
        for (let attempt = 0; attempt < 60; attempt++) {
          await new Promise(resolve => setTimeout(resolve, 1500));
          if (!header.isConnected) return;
          const status = await host.requestJson('status');
          progress.textContent = status.syncing ? `Collecting history… ${status.listens} exact listens saved` : 'Waiting for the worker queue…';
          if (status.lastAttempt !== previous && !status.syncing) {
            refreshing = false;
            await host.refreshSearch();
            return;
          }
        }
        progress.textContent = 'Collection continues in the background. Use Refresh to check progress, or view the queue in Admin.';
      } catch (error) {
        progress.textContent = error.message;
      } finally {
        refreshing = false;
        button.disabled = false;
        button.textContent = 'Refresh Music history';
      }
    });
    const controls = element('div', 'ytm-controls');
    const source = element('a', '', 'Open YTM history');
    source.href = 'https://music.youtube.com/history';
    source.target = '_blank'; source.rel = 'noreferrer';
    controls.append(button, source, progress);
    header.append(message, controls);
    if (payload.error) header.append(element('div', 'details', payload.error));
    if (!payload.checkedAt && !payload.syncing) header.append(element('div', 'details', 'Refresh Music history to load your listening history.'));
    return header;
  }

  function renderResult(item, host) {
    const escape = host.ui.escapeHtml;
    const url = item.video_id ? `https://music.youtube.com/watch?v=${encodeURIComponent(item.video_id)}` : '';
    const card = host.ui.createVideoCard({
      className: 'ytm-card', resultKind: 'Music', title: item.title,
      titleHref: url, titleTarget: '_blank',
      channelHtml: escape(item.artists),
      details: [escape(item.album)], durationDetails: [escape(item.duration)],
      badges: item.unavailable ? [{label: 'Unavailable'}] : [],
      watchDateHtml: `<div class="details video-watch-date">${escape(item.listened_at
        ? `Listened ${host.ui.formatTime(item.listened_at)}` : item.played_label)}</div>`,
    });
    card.dataset.musicEntry = item.event_id || String(item.position);
    // Keep the shared card body, typography and layout; the feed supplies remote artwork.
    if (item.thumbnail_url?.startsWith('https://')) {
      const wrap = element('div', 'thumb-wrap');
      const image = element('img', 'thumb');
      image.src = item.thumbnail_url; image.alt = ''; image.loading = 'lazy';
      image.referrerPolicy = 'no-referrer';
      wrap.append(image); card.prepend(wrap);
    }
    return card;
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
    collection: {
      sorts: ['newest', 'oldest'], renderHeader,
      fetch: fetchMusic,
    },
    search: {
      capability: 'music_history', label: 'Music', filters,
      fetch: fetchMusic, fetchEmptyQuery: true,
      catalogCount: status => Number(status?.pluginStatus?.total || 0),
      renderResult,
    },
  });
})();
