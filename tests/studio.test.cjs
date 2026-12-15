// Run the actual Studio script with deterministic timers and no network/WebView.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../static/app.js'), 'utf8');
const available = {current_version: '1.2.0', latest_version: '1.3.0', status: 'available', can_self_update: true};
const downloading = {...available, status: 'downloading', download_progress: 42};

function element() {
  const selectors = new Map(), events = new Map();
  return {
    textContent: '', hidden: false, disabled: false, children: [], dataset: {},
    classList: {add() {}, remove() {}}, setAttribute() {},
    addEventListener(name, fn) { events.set(name, fn); },
    emit(name) { return events.get(name)?.(); },
    getBoundingClientRect() { return {bottom: 120}; },
    focus() { this.focused = true; }, scrollIntoView() { this.scrolled = true; },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    querySelector(key) {
      if (!selectors.has(key)) selectors.set(key, element());
      return selectors.get(key);
    },
  };
}

async function studio(jobs = [], update = available, {desktop = true, hidden = false} = {}) {
  const intervals = new Set(), timers = new Map(), messages = [], requests = [], opened = [];
  const document = {
    ...element(), title: 'Sonder', hidden, hasFocus: () => !document.hidden,
    createDocumentFragment: element, createElement: element,
  };
  const select = id => document.querySelector('#' + id);
  select('downloadModel').previousElementSibling = element();
  select('settingsModal').hidden = true;
  const state = {jobs, update};
  const webview = {addEventListener(_, fn) { this.receive = fn; }, postMessage(message) { messages.push(message); }};
  const ui = vm.createContext({
    document, window: {...element(), chrome: desktop ? {webview} : undefined, confirm: () => true, open(url) { opened.push(url); }},
    AbortSignal: {timeout() {}}, URL,
    setInterval(fn) { intervals.add(fn); return fn; }, clearInterval(fn) { intervals.delete(fn); },
    setTimeout(fn, delay) { timers.set(fn, delay); return fn; }, clearTimeout(fn) { timers.delete(fn); },
    async fetch(url) {
      requests.push(url);
      let data;
      if (url === '/api/status') data = {jobs: state.jobs};
      else if (url === '/api/update/install') data = downloading;
      else if (url === '/api/update' || url === '/api/update/check') data = state.update;
      else throw new Error(`Unexpected URL: ${url}`);
      if (data instanceof Error) throw data;
      return {ok: true, json: async () => data};
    },
  });
  vm.runInContext(source, ui);
  await Promise.all([ui.refresh(), ui.refreshUpdateStatus()]);
  return {ui, state, select, intervals, timers, messages, webview, requests, opened};
}

test('finishing one track keeps polling until the entire queue finishes', async () => {
  const a = {id: 'a', title: 'First', status: 'Working', progress: 45};
  const b = {id: 'b', title: 'Second', status: 'Queued', progress: 0};
  const {ui, select, state, intervals} = await studio([a]);
  state.jobs = [b, a];
  await ui.refresh();
  assert.match(select('studioStatus').textContent, /First · 1 waiting/);
  a.status = 'Complete';
  b.status = 'Separating';
  await ui.refresh();
  assert.equal(intervals.size, 1);
  assert.match(select('studioStatus').textContent, /Second/);
  b.status = 'Complete';
  await ui.refresh();
  assert.equal(intervals.size, 0);
  assert.match(select('studioStatus').textContent, /Saved .*Second/);
});

test('an immediate provider failure still displays the retry option', async () => {
  const {webview, select, state, intervals} = await studio();
  state.jobs = [{id: 'fast', title: 'Track', status: 'Could not finish', error: 'No model', retryable: true}];
  await webview.receive({data: 'spotisaver-imported|fast'});
  assert.match(select('studioStatus').textContent, /No model.*Retry/);
  const row = select('jobs').children[0].children[0];
  const actions = row.querySelector('.job-state').children[0];
  assert.deepEqual(actions.children.map(button => button.textContent), ['Retry', 'Remove']);
  assert.equal(intervals.size, 0);
});

test('a failed update poll retries and recovers without an unsolicited restart', async () => {
  const {ui, state, timers, select, messages} = await studio([], downloading);
  assert.equal(timers.get(ui.refreshUpdateStatus), 500);
  state.update = new Error('timeout');
  await ui.refreshUpdateStatus();
  assert.equal(timers.get(ui.refreshUpdateStatus), 1000);
  assert.match(select('updateMessage').textContent, /Retrying/);
  state.update = {...available, status: 'ready'};
  await ui.refreshUpdateStatus();
  assert.equal(timers.get(ui.refreshUpdateStatus), 3600000);
  assert.equal(select('updateInstallButton').disabled, false);
  assert.equal(select('checkUpdatesButton').disabled, false);
  assert.deepEqual(messages, []);
});

test('persistent failures switch to slow recovery, restore controls and allow manual refresh', async () => {
  const {ui, state, timers, select} = await studio([], downloading);
  state.update = new Error('offline');
  for (const delay of [1000, 2000, 4000, 60000]) {
    await ui.refreshUpdateStatus();
    assert.equal(timers.get(ui.refreshUpdateStatus), delay);
  }
  assert.equal(select('checkUpdatesButton').disabled, false);
  assert.equal(select('updateInstallButton').disabled, false);
  assert.equal(select('updateDismissButton').hidden, false);
  state.update = downloading;
  await select('checkUpdatesButton').onclick();
  assert.equal(timers.get(ui.refreshUpdateStatus), 500);
});

test('long-running Studio alerts once per version in the background, including verified cached updates', async () => {
  const initial = {current_version: '1.2.0', status: 'up_to_date', check_after_seconds: 3600};
  const {ui, state, timers, select, messages, webview, requests} = await studio([], initial, {hidden: true});
  assert.equal(timers.get(ui.refreshUpdateStatus), 3600000);
  assert.equal(select('updateBanner').hidden, true);
  assert.deepEqual(messages, []);
  state.update = {...initial, status: 'checking'};
  await ui.refreshUpdateStatus();
  assert.equal(timers.get(ui.refreshUpdateStatus), 700);
  state.update = available;
  await ui.refreshUpdateStatus();
  assert.equal(select('updateBanner').hidden, false);
  assert.match(select('updateTitle').textContent, /1\.3\.0/);
  assert.match(select('updateAnnouncement').textContent, /1\.3\.0/);
  assert.match(ui.document.title, /Update available/);
  assert.equal(select('updateInstallButton').textContent, 'Update now');
  assert.deepEqual(messages, ['update-available|1.3.0']);
  select('updateDismissButton').onclick();
  await ui.refreshUpdateStatus();
  assert.equal(select('updateBanner').hidden, true);
  assert.equal(select('reviewUpdateButton').hidden, false);
  assert.equal(ui.document.title, 'Sonder');
  assert.deepEqual(messages, ['update-available|1.3.0']);
  state.update = {...available, latest_version: '1.4.0', status: 'ready'};
  await ui.refreshUpdateStatus();
  await ui.refreshUpdateStatus();
  assert.equal(select('updateBanner').hidden, false);
  assert.equal(select('updateInstallButton').textContent, 'Restart & update');
  await webview.receive({data: 'show-update'});
  assert.equal(select('updateBanner').focused, true);
  assert.equal(select('updateBanner').scrolled, true);
  assert.deepEqual(messages, ['update-available|1.3.0', 'update-available|1.4.0']);
  assert.ok(!requests.includes('/api/update/install'));
});

test('offline launch retries automatically, reconnect bypasses the delay only after a failed check', async () => {
  const offline = {status: 'unavailable', retry_on_connect: true, check_after_seconds: 300};
  const {ui, state, timers, select, messages, requests} = await studio([], offline);
  assert.equal(timers.get(ui.refreshUpdateStatus), 300000);
  assert.equal(select('updateBanner').hidden, true);
  assert.match(select('settingsUpdateStatus').textContent, /retry automatically/);
  state.update = {...available, retry_on_connect: false, check_after_seconds: 3590};
  await ui.window.emit('online');
  assert.equal(requests.at(-1), '/api/update/check');
  assert.equal(select('updateBanner').hidden, false);
  assert.equal(timers.get(ui.refreshUpdateStatus), 3590000);
  select('updateDismissButton').onclick();
  await ui.window.emit('online');
  assert.equal(requests.at(-1), '/api/update');
  assert.equal(select('updateBanner').hidden, true);
  select('settingsModal').hidden = false;
  select('reviewUpdateButton').onclick();
  assert.equal(select('settingsModal').hidden, true);
  assert.equal(select('updateBanner').hidden, false);
  assert.deepEqual(messages, []);
});

test('installed, portable and browser clients without a verified installer still get a release link', async () => {
  const url = 'https://github.com/rudra97305-star/Sonder/releases/tag/v1.3.0';
  for (const [desktop, portable] of [[true, true], [true, false], [false, false]]) {
    const state = {...available, can_self_update: false, portable_app: portable, release_url: url};
    const {select, messages, opened, requests} = await studio([], state, {desktop});
    assert.equal(select('updateBanner').hidden, false);
    assert.equal(select('updateInstallButton').textContent, 'View release');
    await select('updateInstallButton').onclick();
    assert.deepEqual(messages, desktop ? ['open-release'] : []);
    assert.deepEqual(opened, desktop ? [] : [url]);
    assert.ok(!requests.includes('/api/update/install'));
  }
});

test('users scrolled past the banner are notified on resume without interrupting a track', async () => {
  const job = {id: 'a', title: 'Track', status: 'Working'};
  const {ui, state, select, messages, requests} = await studio([job], {status: 'up_to_date'});
  select('updateBanner').getBoundingClientRect = () => ({bottom: -10});
  state.update = available;
  ui.document.emit('visibilitychange');
  await ui.refreshUpdateStatus();
  assert.equal(select('updateBanner').hidden, false);
  assert.match(select('toast').textContent, /1\.3\.0/);
  assert.equal(select('audioFile').disabled, false);
  await select('updateInstallButton').onclick();
  assert.match(select('toast').textContent, /Finish the active track/);
  assert.ok(!requests.includes('/api/update/install'));
  assert.deepEqual(messages, []);
});

test('desktop handoff locks new work and a launch failure releases controls', async () => {
  const {ui, state, select, messages, webview} = await studio();
  await select('updateInstallButton').onclick();
  assert.equal(select('audioFile').disabled, true);
  state.update = {...available, status: 'ready'};
  await ui.refreshUpdateStatus();
  assert.deepEqual(messages, ['install-update']);
  assert.equal(select('separateLink').disabled, true);
  await webview.receive({data: 'update-error|Launch failed'});
  assert.equal(select('separateLink').disabled, false);
  assert.equal(select('audioFile').disabled, false);
  assert.equal(select('updateInstallButton').disabled, false);
  assert.equal(select('updateMessage').textContent, 'Launch failed');
});

test('a changed release never inherits the previous install request', async () => {
  const {ui, state, select, messages} = await studio();
  await select('updateInstallButton').onclick();
  state.update = {...available, latest_version: '1.4.0', status: 'ready'};
  await ui.refreshUpdateStatus();
  assert.deepEqual(messages, []);
  assert.equal(select('updateInstallButton').disabled, false);
});

test('model installation and engine readiness are separate states', async () => {
  const {ui, select} = await studio();
  ui.renderModelStatus({installed: true, ready: false, engine_status: 'error', engine_error: 'Unavailable'});
  assert.equal(select('downloadModel').textContent, 'Retry engine');
  assert.equal(select('downloadModel').disabled, false);
  ui.renderModelStatus({installed: true, ready: true, engine_status: 'cpu_ready', provider: 'CPU'});
  assert.equal(select('downloadModel').disabled, true);
  assert.match(select('engineStatus').textContent, /Ready on CPU/);
});
