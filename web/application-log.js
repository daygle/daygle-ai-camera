// Streams journalctl output for daygle-ai-camera.
// REST:  GET /api/application-log?lines=200&level=...   (initial batch, server-side filtered)
// SSE:   GET /api/application-log/stream                (live follow, client-side filtered)
//
// Newest entries are listed first, matching the Camera, AI and Audit logs:
// the initial batch (returned oldest-to-newest) is inserted in reverse and
// each live entry is inserted at the top, so the latest activity is visible
// without scrolling.

const MAX_ROWS = 500;

const applicationLogBody = document.getElementById('applicationLogBody');
const applicationLogTable = document.getElementById('applicationLogTable');
const applicationLogEmpty = document.getElementById('applicationLogEmpty');
const applicationLogOutputWrap = document.getElementById('applicationLogOutputWrap');
const entryCount = document.getElementById('entryCount');
const liveBtn = document.getElementById('liveBtn');
const liveStatus = document.getElementById('liveStatus');
const autoScrollCheck = document.getElementById('autoScrollCheck');

let eventSource = null;
// Whether the operator asked for a live tail. Kept separate from
// `eventSource` so a background tab can drop the connection without
// pretending live mode was switched off: the SSE is an open server-side
// stream, so a hidden tab holding one keeps journalctl running for log
// lines nobody is looking at.
let liveWanted = false;
let activeLevel = '';
let activeSource = '';
let activeSearch = '';
let activeDateFrom = '';
let activeDateTo = '';
let connectTimeout = null;
let reconnectTimer = null;
let reconnectAttempts = 0;
const MAX_RECONNECT_ATTEMPTS = 5;

// Priority order for level filtering (highest severity first)
const LEVEL_ORDER = ['EMERG', 'ALERT', 'CRIT', 'ERROR', 'WARNING', 'NOTICE', 'INFO', 'DEBUG'];
const LEVEL_SETS = {
  error:   ['EMERG', 'ALERT', 'CRIT', 'ERROR'],
  warning: ['EMERG', 'ALERT', 'CRIT', 'ERROR', 'WARNING'],
  notice:  ['EMERG', 'ALERT', 'CRIT', 'ERROR', 'WARNING', 'NOTICE'],
  info:    ['EMERG', 'ALERT', 'CRIT', 'ERROR', 'WARNING', 'NOTICE', 'INFO'],
  debug:   LEVEL_ORDER,
};

// Friendly names for each entry's ``source`` (set by app_log_router from the
// logger name). The Source filter's options are the single source of truth
// for the values; labels are Title Case full words, and unknown or future
// sources fall back to their key in Title Case.
const SOURCE_LABELS = {
  cameras: 'Cameras',
  recording: 'Recording',
  ptz: 'PTZ',
  rtsp_broker: 'RTSP Broker',
  detection: 'Detection',
  analysis: 'AI Analysis',
  models: 'Models',
  ollama: 'Ollama Local Model',
  faces: 'Faces',
  sound: 'Sound',
  alerts: 'Alerts and Notifications',
  auth: 'Sign-In and Security',
  storage: 'Database and Storage',
  updates: 'Updates',
  tunnel: 'Cloudflare Tunnel',
  web: 'Web Server',
  core: 'Application Core',
  other: 'Raw Output',
};

function sourceLabel(source) {
  const key = String(source || '').trim();
  if (SOURCE_LABELS[key]) return SOURCE_LABELS[key];
  // Unknown or future sources: title-case the raw key (``new_area`` -> ``New Area``).
  return key.split(/[_\s]+/).filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1)).join(' ') || '-';
}

function levelBadgeClass(level) {
  const l = (level || 'INFO').toUpperCase();
  if (['EMERG', 'ALERT', 'CRIT', 'ERROR'].includes(l)) return 'status-failed';
  if (l === 'WARNING') return 'status-pending';
  if (l === 'DEBUG') return 'status-muted';
  return 'status-success';
}

// Honours the operator's preferred date + time format via
// ``window.daygleDatePrefs`` (set on ``profile.js`` save and propagated
// through ``daygleDatePrefsChanged``). ``formatDate`` composes the
// configured ``dateFormat`` + ``timeFormat`` + ``timezone`` exactly the
// same way the camera-log + audit pages already do, so all three log
// pages stay in step with each other and the rest of the dashboard when
// the operator changes their format under ``/profile``. The previous
// implementation called ``toLocaleDateString`` / ``toLocaleTimeString``
// with hard-coded option objects ignoring the operator preference.
function formatEntryTime(iso) {
  if (!iso) return '-';
  try {
    return formatDate(iso);
  } catch {
    return String(iso || '-');
  }
}

// The calendar day a row falls on IN THE VIEWER'S TIMEZONE. The server sends
// ``timestamp`` as a UTC ISO string while the date filter is a local calendar
// date (loadEntries sends tz_offset_minutes for the same reason), so slicing
// the raw string compared a UTC day against a local one: a UTC+10 operator
// filtering "from today" lost every local-morning row, whose UTC timestamp
// still reads as yesterday.
function localDateKey(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(iso || '').slice(0, 10);
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
}

function isRowVisible(tr) {
  const lvl = tr.dataset.level || 'INFO';
  if (activeLevel && !(LEVEL_SETS[activeLevel] || LEVEL_ORDER).includes(lvl)) return false;
  if (activeSource && tr.dataset.source !== activeSource) return false;
  if (activeSearch && !(tr.dataset.msg || '').includes(activeSearch)) return false;
  const dateKey = tr.dataset.timestamp ? localDateKey(tr.dataset.timestamp) : '';
  if (activeDateFrom && (!dateKey || dateKey < activeDateFrom)) return false;
  if (activeDateTo && (!dateKey || dateKey > activeDateTo)) return false;
  return true;
}

function makeRow(entry) {
  const tr = document.createElement('tr');
  tr.dataset.level = (entry.level || 'INFO').toUpperCase();
  tr.dataset.msg = (entry.message || '').toLowerCase();
  tr.dataset.timestamp = entry.timestamp || '';
  tr.dataset.source = entry.source || '';

  const tdTime = document.createElement('td');
  tdTime.dataset.label = 'Time';
  tdTime.style.whiteSpace = 'nowrap';
  tdTime.textContent = formatEntryTime(entry.timestamp);

  const tdLevel = document.createElement('td');
  tdLevel.dataset.label = 'Level';
  const badge = document.createElement('span');
  badge.className = `status-badge ${levelBadgeClass(entry.level)}`;
  badge.textContent = entry.level || 'INFO';
  tdLevel.appendChild(badge);

  const tdSource = document.createElement('td');
  tdSource.dataset.label = 'Source';
  tdSource.style.whiteSpace = 'nowrap';
  tdSource.textContent = sourceLabel(entry.source);
  if (entry.source) tdSource.title = entry.source;

  const tdMsg = document.createElement('td');
  tdMsg.dataset.label = 'Message';
  tdMsg.textContent = entry.message || '';

  tr.appendChild(tdTime);
  tr.appendChild(tdLevel);
  tr.appendChild(tdSource);
  tr.appendChild(tdMsg);
  return tr;
}

function updateCount() {
  const total = applicationLogBody.children.length;
  const visible = Array.from(applicationLogBody.children).filter((r) => !r.hidden).length;
  if (visible === total) {
    entryCount.textContent = `${total} entr${total === 1 ? 'y' : 'ies'}`;
  } else {
    entryCount.textContent = `${visible} of ${total} entr${total === 1 ? 'y' : 'ies'}`;
  }
  const hasVisible = visible > 0;
  applicationLogEmpty.hidden = hasVisible;
  applicationLogTable.hidden = total === 0;
}

function applyClientFilters() {
  for (const tr of applicationLogBody.children) {
    tr.hidden = !isRowVisible(tr);
  }
  updateCount();
}

// The oldest rows sit at the bottom, so trim from there.
function trimOldRows() {
  while (applicationLogBody.children.length > MAX_ROWS) {
    applicationLogBody.removeChild(applicationLogBody.lastChild);
  }
}

function scrollToNewest() {
  applicationLogOutputWrap.scrollTop = 0;
}

function prependEntry(entry) {
  const tr = makeRow(entry);
  tr.hidden = !isRowVisible(tr);
  // With auto-scroll off, keep whatever row the operator is reading in
  // place: a row inserted above it would otherwise push it down.
  const keepPosition = !autoScrollCheck.checked && applicationLogOutputWrap.scrollTop > 0;
  const heightBefore = applicationLogOutputWrap.scrollHeight;
  applicationLogBody.insertBefore(tr, applicationLogBody.firstChild);
  trimOldRows();
  applicationLogTable.hidden = false;
  if (!tr.hidden) applicationLogEmpty.hidden = true;
  updateCount();
  if (tr.hidden) return;
  if (autoScrollCheck.checked) {
    scrollToNewest();
  } else if (keepPosition) {
    applicationLogOutputWrap.scrollTop += applicationLogOutputWrap.scrollHeight - heightBefore;
  }
}

// Newest-request-wins guard for loadEntries (see audit.js).
let loadEntriesSeq = 0;

async function loadEntries() {
  const level = document.getElementById('filterLevel').value;
  const dateFrom = document.getElementById('filterDateFrom').value;
  const dateTo = document.getElementById('filterDateTo').value;
  if (dateFrom && dateTo && dateFrom > dateTo) {
    window.showToast?.('From date must not be after To date.', true);
    return;
  }
  const params = new URLSearchParams({ lines: 200 });
  if (level) params.set('level', level);
  if (dateFrom) {
    params.set('date_from', dateFrom);
    const start = new Date(dateFrom + 'T00:00:00');
    params.set('tz_offset_minutes', String(start.getTimezoneOffset()));
  }
  if (dateTo) {
    params.set('date_to', dateTo);
    const end = new Date(dateTo + 'T00:00:00');
    end.setDate(end.getDate() + 1);
    params.set('tz_end_offset_minutes', String(end.getTimezoneOffset()));
  }
  loadEntriesSeq += 1;
  const seq = loadEntriesSeq;
  try {
    const data = await api(`/api/application-log?${params}`);
    // A newer filter request superseded this one; let it render instead.
    if (seq !== loadEntriesSeq) return;
    applicationLogBody.innerHTML = '';
    if (data.unavailable) {
      liveStatus.textContent = 'journalctl unavailable';
      applicationLogEmpty.hidden = false;
      applicationLogTable.hidden = true;
      updateCount();
      return;
    }
    // The API returns oldest-to-newest; list newest first.
    for (const entry of [...(data.entries || [])].reverse()) {
      const tr = makeRow(entry);
      tr.hidden = !isRowVisible(tr);
      applicationLogBody.appendChild(tr);
    }
    trimOldRows();
    applicationLogTable.hidden = applicationLogBody.children.length === 0;
    applicationLogEmpty.hidden = applicationLogBody.children.length > 0;
    updateCount();
    if (autoScrollCheck.checked) scrollToNewest();
  } catch (err) {
    if (seq !== loadEntriesSeq || window.daygleAuth?.redirecting) return;
    window.showToast?.(err.message, true);
  }
}

function setLiveActive(active) {
  liveBtn.classList.toggle('application-log-live-active', active);
  liveBtn.textContent = active ? 'Live' : 'Resume';
}

function clearConnectTimeout() {
  if (connectTimeout) {
    clearTimeout(connectTimeout);
    connectTimeout = null;
  }
}

function clearReconnectTimer() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

// A dropped SSE connection is usually transient (server restart, proxy idle
// timeout). Retry with a bounded backoff instead of stopping live tailing
// until the operator clicks Resume.
function scheduleReconnect() {
  if (!liveWanted || reconnectTimer) return;
  if (reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
    liveWanted = false;
    liveStatus.textContent = 'Disconnected';
    setLiveActive(false);
    return;
  }
  reconnectAttempts += 1;
  const delay = Math.min(15000, 1000 * 2 ** (reconnectAttempts - 1));
  liveStatus.textContent = 'Reconnecting…';
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    if (liveWanted && !eventSource && !document.hidden) connectStream();
  }, delay);
}

function connectStream(resetRetries = false) {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  clearConnectTimeout();
  clearReconnectTimer();
  if (resetRetries) reconnectAttempts = 0;
  liveWanted = true;
  liveStatus.textContent = 'Connecting…';
  setLiveActive(true);

  eventSource = new EventSource('/api/application-log/stream');

  // Safety net: if onopen never fires within 8 seconds, treat as a failed
  // connection.  Without this the UI stays stuck on "Connecting…" when the
  // server accepts the TCP connection but never sends an HTTP response
  // (e.g. journalctl hangs or a proxy buffers the headers).
  connectTimeout = setTimeout(() => {
    if (eventSource && liveStatus.textContent === 'Connecting…') {
      eventSource.close();
      eventSource = null;
      scheduleReconnect();
    }
  }, 8000);

  eventSource.onopen = () => {
    clearConnectTimeout();
    reconnectAttempts = 0;
    liveStatus.textContent = 'Live';
  };

  eventSource.onmessage = (e) => {
    try {
      const entry = JSON.parse(e.data);
      if (entry.error) {
        clearConnectTimeout();
        liveStatus.textContent = `Unavailable: ${entry.error}`;
        return;
      }
      prependEntry(entry);
    } catch {
      // ignore malformed SSE frames
    }
  };

  eventSource.onerror = () => {
    clearConnectTimeout();
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
    scheduleReconnect();
  };
}

function disconnectStream() {
  clearConnectTimeout();
  clearReconnectTimer();
  reconnectAttempts = 0;
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  liveWanted = false;
  liveStatus.textContent = 'Paused';
  setLiveActive(false);
}

// Drop the connection because the tab went to the background, not because
// the operator paused live mode. The button keeps reading "Live" so returning
// to the tab resumes the tail (and the log catches up via loadEntries first).
function suspendStream() {
  // Nothing to suspend when live mode was never on (or is already paused):
  // leave the status line exactly as the operator left it.
  if (!eventSource) return;
  clearConnectTimeout();
  clearReconnectTimer();
  eventSource.close();
  eventSource = null;
  liveStatus.textContent = 'Paused (tab hidden)';
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    suspendStream();
    return;
  }
  if (!liveWanted || eventSource) return;
  // Re-read the tail that was written while the tab was hidden, then reopen
  // the stream so the view is current the instant it is looked at again.
  loadEntries()
    .catch((err) => {
      if (window.daygleAuth?.redirecting) return;
      window.showToast?.(err.message, true);
    })
    .finally(() => { if (liveWanted && !eventSource) connectStream(true); });
});

liveBtn.addEventListener('click', () => {
  if (liveWanted) {
    disconnectStream();
  } else {
    connectStream(true);
  }
});

document.getElementById('applyFiltersBtn').addEventListener('click', async () => {
  activeLevel = document.getElementById('filterLevel').value;
  activeSource = document.getElementById('filterSource').value;
  activeSearch = document.getElementById('filterSearch').value.trim().toLowerCase();
  activeDateFrom = document.getElementById('filterDateFrom').value;
  activeDateTo = document.getElementById('filterDateTo').value;
  if (activeDateFrom && activeDateTo && activeDateFrom > activeDateTo) {
    window.showToast?.('From date must not be after To date.', true);
    return;
  }
  await loadEntries();
  // Filtering must not restart a live tail the operator paused.
  if (liveWanted && !eventSource) connectStream(true);
});

document.getElementById('clearFiltersBtn').addEventListener('click', async () => {
  document.getElementById('filterDateFrom').value = '';
  document.getElementById('filterDateTo').value = '';
  document.getElementById('filterLevel').value = '';
  document.getElementById('filterSource').value = '';
  document.getElementById('filterSearch').value = '';
  activeLevel = '';
  activeSource = '';
  activeSearch = '';
  activeDateFrom = '';
  activeDateTo = '';
  await loadEntries();
  // Filtering must not restart a live tail the operator paused.
  if (liveWanted && !eventSource) connectStream(true);
});

// Source is applied client-side to the buffered rows, so it filters at once.
document.getElementById('filterSource').addEventListener('change', () => {
  activeSource = document.getElementById('filterSource').value;
  applyClientFilters();
});

document.getElementById('filterSearch').addEventListener('input', () => {
  activeSearch = document.getElementById('filterSearch').value.trim().toLowerCase();
  applyClientFilters();
});

document.getElementById('filterSearch').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    activeSearch = document.getElementById('filterSearch').value.trim().toLowerCase();
    applyClientFilters();
  }
});

document.getElementById('refreshBtn').addEventListener('click', () => loadEntries());

document.getElementById('clearDisplayBtn').addEventListener('click', () => {
  applicationLogBody.innerHTML = '';
  applicationLogTable.hidden = true;
  applicationLogEmpty.hidden = false;
  updateCount();
});

async function init() {
  await window.daygleAuthReady;
  activeLevel = document.getElementById('filterLevel').value;
  activeSource = document.getElementById('filterSource').value;
  activeSearch = document.getElementById('filterSearch').value.trim().toLowerCase();
  activeDateFrom = document.getElementById('filterDateFrom').value;
  activeDateTo = document.getElementById('filterDateTo').value;
  await loadEntries();
  connectStream(true);
}

init().catch((err) => {
  if (window.daygleAuth?.redirecting) return;
  window.showToast?.(err.message, true);
});
