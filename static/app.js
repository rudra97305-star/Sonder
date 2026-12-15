const $ = s => document.querySelector(s);
const modal = $('#settingsModal'), toast = $('#toast');
let toastTimer;
function notify(message){toast.textContent=message;toast.hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>toast.hidden=true,3800)}
async function api(url, body, signal) {
  const response = await fetch(url, {
    method: body ? 'POST' : 'GET',
    headers: body ? {'Content-Type': 'application/json'} : {},
    body: body ? JSON.stringify(body) : undefined,
    signal,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const detail = typeof data?.detail === 'string' ? data.detail : null;
    throw new Error(detail || `Request failed (HTTP ${response.status}). See the server log for details.`);
  }
  return data;
}
function isActiveJob(job) {
  return !job.error && job.status !== 'Complete' && job.status !== 'Could not finish';
}

function renderJobs(jobs) {
  const box = $('#jobs');
  if (!jobs.length) {
    box.className = 'jobs-empty';
    box.innerHTML = '<span class="empty-icon">◌</span><p>Your processed tracks will appear here.</p>';
    return;
  }
  box.className = '';
  const rows = document.createDocumentFragment();
  for (const job of jobs) {
    const row = document.createElement('div');
    row.className = 'job-row';
    row.innerHTML = '<div><b></b><small></small></div><div class="job-state"><span></span></div>';
    row.querySelector('b').textContent = job.title;
    const detail = row.querySelector('small');
    detail.textContent = job.error || job.folder;
    if (job.error) row.classList.add('job-failed');
    if (job.saved_file) {
      const saved = document.createElement('span');
      saved.className = 'saved-copy';
      saved.textContent = 'MP3 saved on this device';
      saved.title = job.saved_file;
      detail.append(saved);
    }
    const state = row.querySelector('.job-state');
    state.querySelector('span').textContent = job.status.toUpperCase();
    if (isActiveJob(job) && Number.isFinite(job.progress)) {
      const indicator = document.createElement('div');
      indicator.className = 'job-progress';
      const trackProgress = document.createElement('progress');
      trackProgress.max = 100;
      trackProgress.value = Math.round(job.progress);
      trackProgress.setAttribute('aria-label', `Overall progress for ${job.title}`);
      const percent = document.createElement('span');
      percent.textContent = `${trackProgress.value}%`;
      percent.setAttribute('aria-hidden', 'true');
      indicator.append(trackProgress, percent);
      state.append(indicator);
    }
    if (job.retryable) {
      const actions = document.createElement('div');
      actions.className = 'job-actions';
      for (const action of ['retry', 'discard']) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = action === 'retry' ? 'outline' : 'text-button';
        button.textContent = action === 'retry' ? 'Retry' : 'Remove';
        button.setAttribute('aria-label', `${button.textContent} saved download for ${job.title}`);
        button.onclick = () => manageDownload(job, action, actions);
        actions.append(button);
      }
      state.append(actions);
    }
    rows.append(row);
  }
  box.replaceChildren(rows);
}
let statusRequest;
function refresh() {
  if (!statusRequest) {
    statusRequest = api('/api/status', undefined, AbortSignal.timeout(5000))
      .then(({jobs, version}) => {
        if (version) applyVersionLabel(version);
        renderJobs(jobs);
        updateActivity(jobs);
      })
      .catch(() => {
        if (watchedJobs.size) showStudioStatus('Could not refresh activity. Retrying…');
        else notify('Could not refresh activity. Try again.');
      })
      .finally(() => { statusRequest = undefined; });
  }
  return statusRequest;
}
const modelButton = $('#downloadModel');
let modelBusy = false;
let modelStatusRequest;
let modelPoll;
let engineWarming = false;

function setModelButton(label, description, disabled) {
  modelButton.textContent = label;
  modelButton.disabled = modelBusy || disabled;
  modelButton.previousElementSibling.querySelector('small').textContent = description;
}

function showEngineStatus(state, message) {
  const element = $('#engineStatus');
  element.dataset.state = state;
  if (element.textContent !== message) element.textContent = message;
}

function renderModelStatus(model) {
  engineWarming = ['installing', 'warming'].includes(model.engine_status);
  if (model.ready) {
    setModelButton('Installed ✓', 'Verified on this device', true);
    const provider = model.provider === 'CPU' ? 'CPU (slower)' : model.provider;
    showEngineStatus('ready', `Ready on ${provider}`);
  } else if (engineWarming) {
    setModelButton('Preparing…', 'Runs locally', true);
    showEngineStatus('warming', model.engine_status === 'installing' ? 'Installing and verifying…' : 'Warming up…');
  } else {
    setModelButton(model.installed ? 'Retry engine' : 'Get model',
      model.installed ? 'Verified on this device' : 'Runs locally', false);
    if (model.engine_error) showEngineStatus('error', model.engine_error);
    else showEngineStatus('idle', model.installed ? 'Waiting to start' : 'Waiting for the model');
  }
}

function refreshModelStatus() {
  clearTimeout(modelPoll);
  if (!modelStatusRequest) {
    modelButton.disabled = true;
    modelStatusRequest = api('/api/model', undefined, AbortSignal.timeout(5000))
      .then(renderModelStatus)
      .catch(() => {
        showEngineStatus('error', engineWarming
          ? 'Could not check engine status. Retrying…'
          : 'Could not check engine status.');
      })
      .finally(() => {
        modelStatusRequest = undefined;
        if (!modelBusy && ['Get model', 'Retry engine'].includes(modelButton.textContent)) modelButton.disabled = false;
        if (!modal.hidden && engineWarming) modelPoll = setTimeout(refreshModelStatus, 1500);
      });
  }
  return modelStatusRequest;
}

function openSettings() {
  modal.hidden = false;
  refreshModelStatus();
  loadOutputFolder();
  if (!updateState || ['idle', 'checking', 'downloading'].includes(updateState.status)) {
    refreshUpdateStatus();
  } else {
    renderUpdate(updateState);
  }
}

function closeSettings() {
  modal.hidden = true;
  clearTimeout(modelPoll);
}

$('#settingsNav').onclick = openSettings;
$('#connection').onclick = openSettings;
$('#closeSettings').onclick = closeSettings;
modal.onclick = event => { if (event.target === modal) closeSettings(); };
document.addEventListener('keydown', event => {
  if (event.key === 'Escape') closeSettings();
});

const folderInput = $('#outputFolder');
const folderMessage = $('#outputMessage');
$('#browseOutput').hidden = !window.chrome?.webview;

async function loadOutputFolder() {
  try {
    const {folder} = await api('/api/output-folder');
    if (document.activeElement !== folderInput) folderInput.value = folder;
  } catch (error) {
    folderMessage.textContent = error.message;
  }
}

async function saveOutputFolder(folder) {
  const save = $('#saveOutput');
  const browse = $('#browseOutput');
  if (save.disabled) return;
  save.disabled = browse.disabled = true;
  try {
    const result = await api('/api/output-folder', {folder});
    folderInput.value = result.folder;
    folderMessage.textContent = 'Folder saved for new tracks.';
  } catch (error) {
    folderMessage.textContent = error.message;
  } finally {
    save.disabled = browse.disabled = false;
  }
}

$('#outputFolderForm').onsubmit = event => {
  event.preventDefault();
  saveOutputFolder(folderInput.value);
};
$('#browseOutput').onclick = () => window.chrome.webview.postMessage('choose-output|' + folderInput.value);

modelButton.onclick = async () => {
  if (updateLocksStudio()) return notify('Wait for the update to finish.');
  modelBusy = true;
  modelButton.disabled = true;
  modelButton.textContent = 'Preparing…';
  const message = $('#setupMessage');
  message.textContent = '';
  showEngineStatus('warming', 'Preparing and verifying Kim Vocal 2…');
  try {
    const result = await api('/api/model', {}, AbortSignal.timeout(185000));
    message.textContent = result.message;
    notify(result.message);
  } catch (error) {
    message.textContent = error.name === 'TimeoutError'
      ? 'Setup is taking longer than expected. Check the engine status below.'
      : error.message;
    modelButton.textContent = 'Get model';
    modelButton.disabled = false;
  } finally {
    modelBusy = false;
    if (modelStatusRequest) await modelStatusRequest;
    if (!modal.hidden) await refreshModelStatus();
  }
};
const audioPicker = $('#audioFile');
const linkInput = $('#query');
const linkButton = $('#separateLink');
let linkFetching = false;
const watchedJobs = new Set();
let activityPoll;
let importing = false;

function showStudioStatus(message) {
  const status = $('#studioStatus');
  if (status.textContent !== message) status.textContent = message;
}

function pollActivity() {
  if (!activityPoll) activityPoll = setInterval(refresh, 1500);
}

async function followAccepted(job) {
  // A poll started before the import cannot yet contain the newly accepted job.
  if (statusRequest) await statusRequest;
  watchedJobs.add(job.id);
  if (job.title) showStudioStatus(`${job.status} · ${job.title}`);
  pollActivity();
  await refresh();
}

function updateActivity(jobs) {
  const running = jobs.filter(isActiveJob);
  const finished = jobs.filter(job => watchedJobs.has(job.id) && !isActiveJob(job));
  watchedJobs.clear();
  for (const job of running) watchedJobs.add(job.id);
  for (const job of finished) {
    notify(job.error ? `Could not finish ${job.title}.` : `Saved all three MP3s for ${job.title}.`);
  }
  if (running.length) {
    pollActivity();
    const current = running.find(job => job.status !== 'Queued') || running[0];
    const pending = running.length > 1 ? ` · ${running.length - 1} waiting` : '';
    if (!linkFetching) showStudioStatus(`${current.status} · ${current.title}${pending}`);
    return;
  }
  clearInterval(activityPoll);
  activityPoll = undefined;
  if (!finished.length || linkFetching) return;
  const job = finished[0];
  showStudioStatus(job.error
    ? `Could not finish ${job.title}. ${job.error}${job.retryable ? ' Retry from Your sessions.' : ''}`
    : `Saved the original and both stems for ${job.title} as 320 kbps MP3.`);
}

async function manageDownload(job, action, actions) {
  if (updateLocksStudio()) return notify('Wait for the update to finish.');
  if (action === 'discard' && !window.confirm(`Delete the saved MP3 for “${job.title}”? You will need to download it again.`)) return;
  for (const button of actions.children) button.disabled = true;
  try {
    const result = await api(`/api/audio/${encodeURIComponent(job.id)}/${action}`, {});
    if (action === 'retry') await followAccepted(result.job);
    else {
      if (statusRequest) await statusRequest;
      await refresh();
      if (!watchedJobs.size && !linkFetching) showStudioStatus('');
      notify('Saved download removed.');
    }
  } catch (error) {
    notify(error.message);
  } finally {
    for (const button of actions.children) button.disabled = false;
  }
}

function updateLocksStudio() {
  return Boolean(updateHandoffVersion || autoInstallVersion || ['downloading', 'installing'].includes(updateState?.status));
}

function syncStudioControls() {
  const locked = updateLocksStudio();
  linkButton.disabled = linkFetching || locked;
  linkInput.disabled = locked;
  audioPicker.disabled = importing || locked;
  dropTarget.setAttribute('aria-disabled', String(audioPicker.disabled));
}

function setLinkFetching(active) {
  linkFetching = active;
  syncStudioControls();
  linkButton.textContent = active ? 'Working…' : 'Download & separate';
}

function submitTrackLink() {
  if (linkFetching || updateLocksStudio()) return;
  let spotify;
  try {
    const link = new URL(linkInput.value.trim());
    if (link.origin !== 'https://open.spotify.com' || link.username || link.password ||
        !/^\/(?:intl-[a-z-]+\/)?track\/[A-Za-z0-9]{22}\/?$/i.test(link.pathname)) throw Error();
    spotify = 'https://open.spotify.com/track/' + link.pathname.replace(/\/$/, '').split('/').pop();
  } catch {
    showStudioStatus('Paste an individual Spotify track link.');
    return;
  }
  if (!window.chrome?.webview) {
    showStudioStatus('Open Sonder.exe to download links, or choose a local audio file.');
    return;
  }
  setLinkFetching(true);
  showStudioStatus('Looking up the track…');
  window.chrome.webview.postMessage('fetch-spotisaver|' + spotify);
}

$('#searchForm').onsubmit = event => {
  event.preventDefault();
  submitTrackLink();
};
linkInput.addEventListener('paste', () => setTimeout(submitTrackLink, 0));

$('#tuneFabLink').onclick = event => {
  event.preventDefault();
  const url = 'https://player.tunefab.com/tools/spotify-to-mp3/';
  if (window.chrome?.webview) window.chrome.webview.postMessage('open-tunefab');
  else window.open(url, '_blank', 'noopener');
};

window.chrome?.webview?.addEventListener('message', async event => {
  const message = event.data;
  if (typeof message !== 'string') return;
  if (message.startsWith('spotisaver-imported|')) {
    setLinkFetching(false);
    await followAccepted({id: message.slice('spotisaver-imported|'.length)});
  } else if (message.startsWith('spotisaver-status|')) {
    showStudioStatus(message.slice('spotisaver-status|'.length));
  } else if (message.startsWith('spotisaver-error|')) {
    setLinkFetching(false);
    showStudioStatus(message.slice('spotisaver-error|'.length));
  } else if (message.startsWith('output-folder|')) {
    await saveOutputFolder(message.slice('output-folder|'.length));
  } else if (message === 'show-update') {
    reviewUpdate();
  } else if (message.startsWith('update-error|')) {
    handleUpdateHandoffError(message.slice('update-error|'.length));
  } else if (message.startsWith('tunefab-error|')) {
    showStudioStatus(message.slice('tunefab-error|'.length));
  }
});

async function importAudio(file) {
  if (!file || importing) return;
  if (updateLocksStudio()) return notify('Wait for the update to finish.');
  importing = true;
  syncStudioControls();
  showStudioStatus(`Importing ${file.name}…`);
  try {
    const response = await fetch('/api/audio/import?name=' + encodeURIComponent(file.name), {
      method: 'POST',
      headers: {'Content-Type': 'application/octet-stream'},
      body: file,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || 'The audio import failed.');
    await followAccepted(data.job);
  } catch (error) {
    showStudioStatus(error.message);
  } finally {
    importing = false;
    syncStudioControls();
    audioPicker.value = '';
  }
}

audioPicker.onchange = () => importAudio(audioPicker.files[0]);
const dropTarget = $('#audioDrop');
dropTarget.ondragover = event => { event.preventDefault(); dropTarget.classList.add('dragging'); };
dropTarget.ondragleave = () => dropTarget.classList.remove('dragging');
dropTarget.ondrop = event => {
  event.preventDefault();
  dropTarget.classList.remove('dragging');
  importAudio(event.dataTransfer.files[0]);
};

const studioTitle = document.title;
const updateBanner = $('#updateBanner');
const updateEyebrow = $('#updateEyebrow');
const updateTitle = $('#updateTitle');
const updateMessage = $('#updateMessage');
const updateProgressRow = $('#updateProgressRow');
const updateProgress = $('#updateProgress');
const updateProgressText = $('#updateProgressText');
const updateInstallButton = $('#updateInstallButton');
const updateDismissButton = $('#updateDismissButton');
const checkUpdatesButton = $('#checkUpdatesButton');
const settingsUpdateStatus = $('#settingsUpdateStatus');
const reviewUpdateButton = $('#reviewUpdateButton');
const announcedUpdates = new Set();

let updateState;
let updateRequest;
let updatePoll;
let updateDismissedVersion;
let autoInstallVersion;
let updateFailures = 0;
let updateHandoffVersion;

function applyVersionLabel(version) {
  const label = `Sonder v${version}`;
  $('#appVersion').textContent = label;
  $('#settingsVersion').textContent = label;
}

function scheduleUpdatePoll(delay) {
  clearTimeout(updatePoll);
  updatePoll = setTimeout(refreshUpdateStatus, delay);
}

function announceUpdate(state) {
  const version = state.latest_version;
  if (updateBanner.hidden || updateLocksStudio() || !['available', 'ready'].includes(state.status)
      || announcedUpdates.has(version)) return;
  announcedUpdates.add(version);
  $('#updateAnnouncement').textContent = `Sonder v${version} is available. Review the update in Studio.`;
  // The in-app banner is always available, even with Windows notifications off.
  if (window.chrome?.webview && (document.hidden || !document.hasFocus())) {
    window.chrome.webview.postMessage(`update-available|${version}`);
  } else if (modal.hidden && updateBanner.getBoundingClientRect().bottom <= 0) {
    notify(`Sonder v${version} is available. Review it in Settings.`);
  }
}

function reviewUpdate() {
  if (!updateState?.latest_version || updateLocksStudio()) return;
  closeSettings();
  updateDismissedVersion = undefined;
  renderUpdate(updateState);
  updateBanner.focus({preventScroll: true});
  updateBanner.scrollIntoView({block: 'nearest'});
}
reviewUpdateButton.onclick = reviewUpdate;

function triggerDesktopInstall(version) {
  autoInstallVersion = undefined;
  if (!window.chrome?.webview) {
    syncStudioControls();
    window.open(updateState?.release_url || 'https://github.com/rudra97305-star/Sonder/releases', '_blank', 'noopener');
    return;
  }
  clearTimeout(updatePoll);
  updateHandoffVersion = version;
  syncStudioControls();
  checkUpdatesButton.disabled = true;
  updateInstallButton.disabled = true;
  updateInstallButton.textContent = 'Installing…';
  updateDismissButton.hidden = true;
  updateMessage.textContent = 'Starting the verified installer. Sonder will restart automatically.';
  settingsUpdateStatus.textContent = 'Installing update and restarting…';
  window.chrome.webview.postMessage('install-update');
}

function handleUpdateHandoffError(detail) {
  autoInstallVersion = undefined;
  updateHandoffVersion = undefined;
  const message = detail || 'Could not launch the Sonder update installer.';
  if (updateState) {
    updateState = {...updateState, status: 'error', error: message};
    renderUpdate(updateState);
  } else {
    updateMessage.textContent = message;
    settingsUpdateStatus.textContent = message;
  }
  notify(message);
  scheduleUpdatePoll(60_000);
}

function renderUpdate(state) {
  updateState = state;
  if (state.current_version) applyVersionLabel(state.current_version);
  syncStudioControls();
  checkUpdatesButton.disabled = state.status === 'checking' || updateLocksStudio();

  switch (state.status) {
    case 'checking':
      settingsUpdateStatus.textContent = 'Checking GitHub Releases…';
      break;
    case 'unavailable':
      settingsUpdateStatus.textContent = 'Could not reach GitHub. Sonder will retry automatically.';
      break;
    case 'up_to_date':
      settingsUpdateStatus.textContent = 'Up to date';
      break;
    case 'available':
      settingsUpdateStatus.textContent = `Sonder v${state.latest_version} is available`;
      break;
    case 'downloading':
      settingsUpdateStatus.textContent = `Downloading Sonder v${state.latest_version} (${state.download_progress}%)…`;
      break;
    case 'installing':
      settingsUpdateStatus.textContent = 'Starting the verified installer…';
      break;
    case 'ready':
      settingsUpdateStatus.textContent = `Sonder v${state.latest_version} verified and ready to install`;
      break;
    case 'error':
      settingsUpdateStatus.textContent = state.error || 'Could not update Sonder.';
      break;
    default:
      settingsUpdateStatus.textContent = 'Checks for updates automatically';
  }

  const hasUpdate = Boolean(state.latest_version);
  reviewUpdateButton.hidden = !hasUpdate || updateLocksStudio() || state.status === 'checking';
  const dismissed = !updateLocksStudio() && updateDismissedVersion === state.latest_version;
  updateBanner.hidden = !hasUpdate || dismissed;
  document.title = updateBanner.hidden ? studioTitle : `Update available · Sonder v${state.latest_version}`;
  if (!hasUpdate) {
    $('#updateAnnouncement').textContent = '';
    return;
  }

  updateEyebrow.textContent = `UPDATE AVAILABLE · CURRENTLY V${state.current_version}`;
  updateTitle.textContent = `Sonder v${state.latest_version} is available`;
  const downloading = state.status === 'downloading';
  updateProgressRow.hidden = !downloading;
  if (downloading) {
    const progress = Math.max(0, Math.min(100, Math.round(state.download_progress || 0)));
    updateProgress.value = progress;
    updateProgressText.textContent = `${progress}%`;
  }

  if (state.status === 'checking') {
    updateInstallButton.disabled = true;
    updateInstallButton.textContent = 'Checking…';
    return;
  }
  if (state.can_self_update && window.chrome?.webview) {
    if (state.status === 'installing' || updateHandoffVersion) {
      updateMessage.textContent = 'Starting the verified installer…';
      updateInstallButton.textContent = 'Installing…';
      updateInstallButton.disabled = true;
      updateDismissButton.hidden = true;
    } else if (downloading) {
      updateMessage.textContent = 'Downloading and verifying the SHA-256 checksum from GitHub Releases…';
      updateInstallButton.textContent = 'Downloading…';
      updateInstallButton.disabled = true;
      updateDismissButton.hidden = true;
    } else if (state.status === 'ready') {
      updateMessage.textContent = 'SHA-256 verified. Click below to upgrade in place and reopen Sonder.';
      updateInstallButton.textContent = 'Restart & update';
      updateInstallButton.disabled = false;
      updateDismissButton.hidden = false;
      if (autoInstallVersion === state.latest_version) {
        triggerDesktopInstall(state.latest_version);
      }
    } else if (state.status === 'error') {
      updateMessage.textContent = state.error || 'Update download failed.';
      updateInstallButton.textContent = 'Retry update';
      updateInstallButton.disabled = false;
      updateDismissButton.hidden = false;
    } else {
      updateMessage.textContent = 'Update now to download and verify the installer. Sonder will restart when it’s ready.';
      updateInstallButton.textContent = 'Update now';
      updateInstallButton.disabled = false;
      updateDismissButton.hidden = false;
    }
    return;
  }

  updateMessage.textContent = state.portable_app
    ? 'Download the latest release from GitHub to update your portable Sonder folder.'
    : 'A newer release of Sonder is available on GitHub.';
  updateInstallButton.textContent = 'View release';
  updateInstallButton.disabled = false;
  updateDismissButton.hidden = false;
}

function acceptUpdateState(state) {
  updateFailures = 0;
  if (autoInstallVersion !== state.latest_version || !['downloading', 'ready'].includes(state.status)) {
    autoInstallVersion = undefined;
  }
  renderUpdate(state);
  announceUpdate(state);
  if (['idle', 'checking'].includes(state.status)) scheduleUpdatePoll(700);
  else if (state.status === 'downloading') scheduleUpdatePoll(500);
  else if (!updateLocksStudio()) scheduleUpdatePoll(Math.max(1, state.check_after_seconds ?? 3600) * 1000);
}

function refreshUpdateStatus(reason = 'poll') {
  if (updateRequest) return updateRequest;
  if (reason !== 'poll' && updateLocksStudio()) return;
  clearTimeout(updatePoll);
  const manual = reason === 'manual';
  const force = manual || (reason === 'online' && updateState?.retry_on_connect);
  if (manual) updateDismissedVersion = undefined;
  if (force) {
    checkUpdatesButton.disabled = updateInstallButton.disabled = true;
    settingsUpdateStatus.textContent = 'Checking GitHub Releases…';
  }
  const request = force
    ? api('/api/update/check', {}, AbortSignal.timeout(12000))
    : api('/api/update', undefined, AbortSignal.timeout(5000));
  updateRequest = request.then(state => {
    acceptUpdateState(state);
    if (manual && state.error) settingsUpdateStatus.textContent = state.error;
    else if (manual && state.status === 'up_to_date') notify('Sonder is up to date.');
  }).catch(error => {
    updateFailures += 1;
    if (!force && updateFailures <= 3) {
      const message = 'Could not refresh update progress. Retrying…';
      settingsUpdateStatus.textContent = message;
      updateMessage.textContent = message;
      scheduleUpdatePoll(1000 * 2 ** (updateFailures - 1));
    } else {
      autoInstallVersion = undefined;
      const message = manual ? error.message : 'Update status unavailable. Sonder will retry automatically.';
      renderUpdate({...updateState, status: 'error', error: message});
      scheduleUpdatePoll(60_000);
    }
  }).finally(() => { updateRequest = undefined; });
  return updateRequest;
}

checkUpdatesButton.onclick = () => refreshUpdateStatus('manual');
window.addEventListener('online', () => refreshUpdateStatus('online'));
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refreshUpdateStatus('resume');
});

updateInstallButton.onclick = async () => {
  if (!updateState || updateRequest || updateLocksStudio()) return;
  if (!updateState.can_self_update || !window.chrome?.webview) {
    if (window.chrome?.webview) window.chrome.webview.postMessage('open-release');
    else window.open(updateState.release_url || 'https://github.com/rudra97305-star/Sonder/releases', '_blank', 'noopener');
    return;
  }
  if (linkFetching || importing || modelBusy || watchedJobs.size) {
    notify('Finish the active track or model setup before updating.');
    return;
  }
  if (updateState.status === 'ready') {
    triggerDesktopInstall(updateState.latest_version);
    return;
  }
  clearTimeout(updatePoll);
  autoInstallVersion = updateState.latest_version;
  syncStudioControls();
  checkUpdatesButton.disabled = updateInstallButton.disabled = true;
  updateDismissButton.hidden = true;
  updateInstallButton.textContent = 'Starting…';
  try {
    updateRequest = api('/api/update/install', {}, AbortSignal.timeout(10000));
    acceptUpdateState(await updateRequest);
  } catch (error) {
    handleUpdateHandoffError(error.message);
  } finally {
    updateRequest = undefined;
  }
};

updateDismissButton.onclick = () => {
  autoInstallVersion = undefined;
  if (updateState?.latest_version) updateDismissedVersion = updateState.latest_version;
  updateBanner.hidden = true;
  $('#updateAnnouncement').textContent = '';
  document.title = studioTitle;
};

$('#refresh').onclick = refresh;
refresh();
refreshUpdateStatus();
