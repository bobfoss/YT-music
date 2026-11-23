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

function setup() {
  let plugin;
  const context = {window: {YTLibraryBrowserPlugins: {apiVersion: 2, register: value => { plugin = value; }}},
    document: {createElement: tag => new Element(tag), createTextNode: text => ({textContent: text})},
    setTimeout: callback => { callback(); }};
  vm.runInNewContext(fs.readFileSync('yt_music/browser.js', 'utf8'), context);
  const host = {ui: {formatTime: value => `local:${value}`, escapeHtml: value => String(value || '').replaceAll('<', '&lt;'),
    createVideoCard: options => Object.assign(new Element('article'), {options})}};
  return {plugin, host};
}

test('Music reuses shared cards, escapes source text and never invents a date', () => {
  const {plugin, host} = setup();
  const coarse = plugin.search.renderResult({video_id: 'abcdefghijk', title: '<title>', artists: '<artist>',
    album: '<album>', played_label: 'Last week', position: 2, thumbnail_url: 'javascript:bad'}, host);
  assert.equal(coarse.options.title, '<title>'); // Shared card owns title escaping.
  assert.equal(coarse.options.channelHtml, '&lt;artist>');
  assert.equal(coarse.options.titleHref, 'https://music.youtube.com/watch?v=abcdefghijk');
  assert.match(coarse.options.watchDateHtml, /Last week/);
  assert.equal(coarse.children.length, 0);
  assert.equal(coarse.options.thumbnailUrl, 'javascript:bad'); // Shared host validates artwork URLs.
  const artwork = plugin.search.renderResult({thumbnail_url: 'https://example.test/art.jpg'}, host);
  assert.equal(artwork.options.thumbnailUrl, 'https://example.test/art.jpg');
  assert.equal(artwork.children.length, 0); // No plugin-owned thumbnail DOM.
  const exact = plugin.search.renderResult({video_id: 'abcdefghijk', event_id: 'event', listened_at: '2026-11-22T00:00:00Z'}, host);
  assert.match(exact.options.watchDateHtml, /Listened local:2026-11-22T00:00:00Z/);
});

test('collection forwards query, pagination and chronological order to its own API', async () => {
  const {plugin, host} = setup();
  let args;
  host.requestJson = async (...value) => { args = value; return {total: 1}; };
  await plugin.collection.fetch({query: 'song', limit: 50, offset: 100, sort: 'oldest'}, host);
  assert.equal(args[0], 'collection');
  assert.deepEqual({...args[1]}, {q: 'song', limit: 50, offset: 100, sort: 'oldest', filters: '{}'});
});

test('home Search exposes Music results and uses the same filters as the collection', async () => {
  const {plugin, host} = setup();
  assert.equal(plugin.search.fetchEmptyQuery, true);
  assert.equal(plugin.search.defaultEnabled, true);
  assert.equal(plugin.search.fetch, plugin.collection.fetch);
  let params;
  host.requestJson = async (_path, value) => { params = value; return {total: 4}; };
  const filters = {availability_public: false, reaction_liked: false, membership_member: false};
  assert.equal((await plugin.search.fetch({query: '', limit: 10, offset: 5, sort: 'relevance', filters}, host)).total, 4);
  assert.deepEqual(JSON.parse(params.filters), filters);
  assert.equal(params.sort, 'newest');
  assert.equal(params.offset, 5);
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
