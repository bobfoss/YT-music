const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.dataset = {}; this.handlers = {}; this.isConnected = true; }
  append(...children) { this.children.push(...children); }
  prepend(child) { this.children.unshift(child); }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, callback) { this.handlers[name] = callback; }
}

function setup(features = {entityCards: 1}) {
  let plugin;
  const context = {window: {YTLibraryBrowserPlugins: {apiVersion: 2, features, register: value => { plugin = value; }}},
    document: {createElement: tag => new Element(tag), createTextNode: text => ({textContent: text})},
    setTimeout: callback => { callback(); }};
  vm.runInNewContext(fs.readFileSync('yt_music/browser.js', 'utf8'), context);
  const host = {ui: {formatTime: value => `local:${value}`, escapeHtml: value => String(value || '').replaceAll('<', '&lt;'),
    localCollectionItemHref: id => id ? `/music/${id}` : '', dateKey: value => value.slice(0, 10),
    createVideoCard: options => Object.assign(new Element('article'), {options})}};
  return {plugin, host};
}

test('video shortcut uses Music evidence and leaves Music occurrences with their original link', async () => {
  const {plugin, host} = setup();
  const cards = plugin.entityCards;
  assert.deepEqual([...cards.kinds], ['video']);
  assert.equal(cards.capability, 'music_history');
  const id = '-abcdefghij';
  const url = 'https://music.youtube.com/watch?v=' + id;
  const mixed = {id, item: {metadata_title: 'A & B', track_activity: [{pluginId: 'music', count: 1}]}};
  const listened = await cards.prepare([mixed], host);
  const {actions: [link]} = cards.render(mixed, listened);
  assert.equal(link.tagName, 'a');
  assert.equal(link.className, 'external-link');
  assert.equal(link.href, url);
  assert.equal(link.target, '_blank');
  assert.equal(link.rel, 'noreferrer');
  assert.equal(link.title, 'Open on YouTube Music');
  assert.equal(link['aria-label'], 'Open A & B on YouTube Music');
  assert.match(link.innerHTML, /<svg .*aria-hidden="true"><circle/);
  assert.equal(plugin.collection.itemDetail.externalIconHtml, link.innerHTML);
  const occurrence = {id, item: {provider_url: url}};
  const history = await cards.prepare([occurrence], host);
  assert.equal(cards.render(occurrence, history), null);
  assert.equal(cards.render({id, item: {}}, history).actions[0].href, url);
  assert.equal(setup({}).plugin.entityCards, undefined);
});

test('video shortcut batches unknown IDs and never infers listens from category or other providers', async () => {
  const {plugin, host} = setup();
  const requests = [];
  host.requestJson = async (path, {id}) => {
    assert.equal(path, 'videos');
    requests.push(id.length);
    return {videos: [id[0]]};
  };
  const entities = Array.from({length: 501}, (_, i) => ({
    id: String(i).padStart(11, '0'),
    item: {uploader_category: 'Music', track_activity: [{pluginId: 'other', count: 4}, {pluginId: 'music', count: 0}]},
  }));
  const invalid = {id: 'bad', item: {}};
  const listened = await plugin.entityCards.prepare([...entities, invalid], host);
  assert.deepEqual(requests, [500, 1]);
  assert.equal(plugin.entityCards.render(entities[0], listened).actions.length, 1);
  assert.equal(plugin.entityCards.render(entities[500], listened).actions.length, 1);
  assert.equal(plugin.entityCards.render(entities[1], listened), null);
  assert.equal(plugin.entityCards.render(invalid, listened), null);
});

test('Music reuses shared cards, escapes source text and never invents a date', () => {
  const {plugin, host} = setup();
  const coarse = plugin.search.renderResult({video_id: 'abcdefghijk', title: '<title>', artists: '<artist>',
    album: '<album>', played_label: 'Last week', play_count: 2, position: 2, thumbnail_url: 'javascript:bad'}, host);
  assert.equal(coarse.options.title, '<title>'); // Shared card owns title escaping.
  assert.equal(coarse.options.channelHtml, '&lt;artist>');
  assert.equal(coarse.options.localUrl, '/music/abcdefghijk');
  assert.equal(coarse.options.externalUrl, 'https://music.youtube.com/watch?v=abcdefghijk');
  assert.equal(coarse.options.externalLabel, 'YouTube Music');
  assert.equal(coarse.options.externalIconHtml, plugin.collection.itemDetail.externalIconHtml);
  assert.match(coarse.options.watchDateHtml, /Last week · 2 plays/);
  assert.equal(coarse.children.length, 0);
  assert.equal(coarse.options.thumbnailUrl, 'javascript:bad'); // Shared host validates artwork URLs.
  const artwork = plugin.search.renderResult({thumbnail_url: 'https://example.test/art.jpg'}, host);
  assert.equal(artwork.options.thumbnailUrl, 'https://example.test/art.jpg');
  assert.equal(artwork.children.length, 0); // No plugin-owned thumbnail DOM.
  const exact = plugin.search.renderResult({video_id: 'abcdefghijk', event_id: 'event', listened_at: '2026-11-22T00:00:00Z'}, host);
  assert.match(exact.options.watchDateHtml, /Listened local:2026-11-22T00:00:00Z/);
  const track = plugin.search.renderResult({listened_at: '2026-11-22T00:00:00Z', play_count: 4}, host);
  assert.match(track.options.watchDateHtml, /Last listened local:2026-11-22T00:00:00Z · 4 plays/);
});

test('Music lists pass separate watches and plays to the shared playback renderer', () => {
  const {plugin, host} = setup();
  const watch = {watch_count: 4, latest_watch_at: '2026-11-23T01:00:00Z', watch_progress_percent: 70};
  host.ui.playbackRowsHtml = (video, timing) => {
    assert.equal(video.watch_activity, watch);
    assert.equal(video.watch_count, 2);
    assert.equal(video.provider_action, 'Listened');
    assert.equal(timing, 'Last week');
    return 'Shared playback rows';
  };
  const card = plugin.search.renderResult({play_count: 2, played_label: 'Last week', watch_activity: watch}, host);
  assert.equal(card.options.watchedHtml, 'Shared playback rows');
  assert.equal(card.options.watchDateHtml, undefined);
});

test('Music list and detail charts pass separate dates to the same host renderer', () => {
  const {plugin, host} = setup();
  const watch = {watch_count: 1, watch_dates: ['2026-11-15']};
  const item = {play_count: 2, listened_at: '2026-11-22T03:00:00Z',
    listen_times: ['2026-11-22T03:00:00Z', '2026-11-22T04:00:00Z'], watch_activity: watch};
  host.ui.dateKey = () => '2026-11-21';
  host.ui.playbackRowsHtml = () => 'rows';
  host.ui.watchSparklineHtml = video => {
    assert.deepEqual([...video.listen_dates], ['2026-11-21', '2026-11-21']);
    assert.deepEqual([...video.watch_dates], watch.watch_dates);
    assert.equal(video.is_listen, true);
    return 'combined chart';
  };
  host.ui.createVideoDetailCard = video => host.ui.watchSparklineHtml(video);
  assert.equal(plugin.search.renderResult(item, host).options.sparklineHtml, 'combined chart');
  const canonical = {...watch, track_activity: [{pluginId: 'music', count: 2}]};
  assert.equal(plugin.collection.itemDetail.render({...item, watch_activity: undefined, canonical}, host), 'combined chart');
});

test('Music details retain the listen sparkline and add only reconciled library watches', async () => {
  const {plugin, host} = setup();
  const id = 'abcdefghijk';
  host.requestJson = async path => {
    assert.equal(path, `items/${id}`);
    return {video_id: id, title: 'Feed title', artists: 'Artist', album: 'Album', play_count: 2,
      listened_at: '2026-11-22T00:00:00Z', listen_times: ['2026-11-22T00:00:00Z'], thumbnail_url: 'https://example.test/art'};
  };
  host.libraryVideoDetail = async videoId => {
    assert.equal(videoId, id);
    return {metadata_title: 'Canonical title', metadata_description: 'Description', watch_count: 29, watch_progress_percent: 100,
      track_activity: [{pluginId: 'music', count: 2, latest_at: '2026-11-22T00:00:00Z'}]};
  };
  host.ui.createVideoDetailCard = (video, options) => ({video, options});
  const detail = plugin.collection.itemDetail;
  const {video, options} = detail.render(await detail.fetch(id, host), host);
  assert.equal(video.metadata_title, 'Canonical title');
  assert.equal(video.metadata_description, 'Description');
  assert.equal(video.metadata_channel, 'Artist');
  assert.equal(video.watch_count, 2);
  assert.equal(video.watch_activity.watch_count, 29);
  assert.equal(video.watch_activity.watch_progress_percent, 100);
  assert.equal(video.track_activity.length, 0);
  assert.equal(video.watch_progress_percent, 0);
  assert.equal(video.provider_action, 'Listened');
  assert.deepEqual([...video.watch_dates], ['2026-11-22']);
  assert.equal(options.externalUrl, `https://music.youtube.com/watch?v=${id}`);
  assert.equal(options.externalIconHtml, detail.externalIconHtml);
  const legacy = detail.render({video_id: id, canonical: {watch_count: 2}, play_count: 2}, host);
  assert.equal(legacy.video.watch_activity, undefined);
});

test('collection forwards query, pagination and chronological order to its own API', async () => {
  const {plugin, host} = setup();
  let args;
  host.requestJson = async (...value) => { args = value; return {total: 1}; };
  await plugin.collection.fetch({query: 'song', limit: 50, offset: 100, sort: 'oldest'}, host);
  assert.equal(args[0], 'collection');
  assert.deepEqual({...args[1]}, {q: 'song', limit: 50, offset: 100, sort: 'oldest', filters: '{}'});
});

test('home Search registers Music for server ordering, including blank queries', () => {
  const {plugin} = setup();
  assert.equal(plugin.search.fetchEmptyQuery, true);
  assert.equal(plugin.search.defaultEnabled, true);
  assert.equal(plugin.search.serverCollectionResults, true);
});

test('Music header is read-only and directs initial collection to Advanced Admin', () => {
  const {plugin, host} = setup();
  const header = plugin.collection.renderHeader({source: 'feed', error: 'Saved history retained'}, host);
  const controls = header.children[1];
  assert.deepEqual(controls.children.map(node => node.tagName), ['a', 'span']);
  assert.equal(controls.children[0].href, 'https://music.youtube.com/history');
  assert.equal(header.children[2].textContent, 'Saved history retained');
  assert.match(header.children[3].textContent, /Admin > Advanced > Plugins > YT Music/);
  const syncing = plugin.collection.renderHeader({source: 'activity', syncing: true, checkedAt: '2026-11-23T08:00:00Z'}, host);
  assert.match(syncing.children[1].children[1].textContent, /Collecting history in the background/);
  assert.equal(syncing.children.length, 2);
});

test('Music declares independent persistent facet groups and forwards every choice', async () => {
  const {plugin, host} = setup();
  assert.equal(plugin.search.filters.length, 11);
  assert.deepEqual([...new Set(plugin.search.filters.map(option => option.group))],
    ['Availability', 'Reactions', 'Playlist membership']);
  const keys = new Set();
  for (const option of plugin.search.filters) {
    assert.ok(option.disabledPreferenceKey.startsWith('plugins.music.'));
    assert.ok(!keys.has(option.hashParam));
    keys.add(option.hashParam);
  }
  let request;
  host.requestJson = async (_path, params) => { request = params; };
  const filters = {reaction_liked: false, membership_non_member: false};
  await plugin.collection.fetch({query: '', limit: 50, offset: 0, sort: 'newest', filters}, host);
  assert.deepEqual(JSON.parse(request.filters), filters);
});
