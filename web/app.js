'use strict';

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

// Authenticated caller identity, populated by loadMe(); used to decide which
// tasks the current user may cancel/retry (own tasks, or any task if admin).
let currentMe = null;

function fmtBytes(n) {
  if (!n) {
    return '0 B';
  }
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < u.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(v < 10 && i > 0 ? 2 : 0)} ${u[i]}`;
}

function fmtSpeed(bps) {
  return bps > 0 ? fmtBytes(bps) + '/s' : '-';
}

function esc(text) {
  const box = document.createElement('div');
  box.textContent = (text === null || text === undefined) ? '' : String(text);
  return box.innerHTML;
}

function fmtEta(sec) {
  if (sec == null) {
    return '-';
  }
  if (sec < 60) {
    return `${sec}s`;
  }
  if (sec < 3600) {
    return `${Math.floor(sec / 60)}m${sec % 60}s`;
  }
  return `${Math.floor(sec / 3600)}h${Math.floor((sec % 3600) / 60)}m`;
}

async function api(path, opts) {
  const res = await fetch(path, opts);
  const isJson = (res.headers.get('content-type') || '').includes('application/json');
  if (!res.ok) {
    let detail = res.statusText;
    if (isJson) {
      try {
        detail = (await res.json()).detail || detail;
      } catch (_) {
        // content-type claimed JSON but the body was not; keep the status text
      }
    }
    throw new Error(detail);
  }
  if (res.status === 204) {
    return null;
  }
  if (!isJson) {
    // a 2xx non-JSON body is almost always an SSO gateway HTML page returned
    // when the login session expired or write access is missing; surface a clear
    // hint instead of a raw JSON parse error ("Unexpected token '<'")
    throw new Error('session expired or not permitted; reload the page and sign in again');
  }
  return res.json();
}

async function loadMe() {
  try {
    const me = await api('/api/me');
    currentMe = me;
    const el = $('#whoami');
    el.textContent = me.display_name ? `${me.display_name} (${me.username})` : me.username;
    el.classList.remove('hidden');
  } catch (_) {
    currentMe = null;
    $('#whoami').classList.add('hidden');
  }
}

async function submitForm(ev) {
  ev.preventDefault();
  const urls = $('#urls').value.split('\n').map(s => s.trim()).filter(Boolean);
  if (!urls.length) {
    return;
  }

  const out = $('#submit-result');
  out.textContent = 'Checking access\u2026';
  let items;
  try {
    items = await preflight(urls, null);
  } catch (e) {
    out.innerHTML = `<span class="err-text">access check failed: ${e.message}</span>`;
    return;
  }

  const blocked = items.filter(it => !it.accessible);
  const allowed = items.filter(it => it.accessible).map(it => it.url);
  if (blocked.length) {
    out.textContent = '';
    showAccessModal(urls, blocked, allowed);
    return;
  }
  await createTasks(allowed, null);
}

// Probe the given URLs for download access, optionally with a one-time token.
async function preflight(urls, token) {
  const body = token ? { urls, token } : { urls };
  const resp = await api('/api/tasks/preflight', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return resp.items;
}

async function createTasks(urls, token) {
  const out = $('#submit-result');
  if (!urls.length) {
    out.textContent = 'Nothing to download.';
    return;
  }
  out.textContent = 'Submitting\u2026';
  try {
    const body = token ? { urls, token } : { urls };
    const resp = await api('/api/tasks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    out.innerHTML = submitSummary(resp);
    $('#urls').value = '';
    refresh();
  } catch (e) {
    out.innerHTML = `<span class="err-text">submit failed: ${e.message}</span>`;
  }
}

// Created / skipped / failed are three different outcomes; only the last is red.
function submitSummary(resp) {
  const skipped = resp.skipped || [];
  const parts = [`Created ${resp.created.length} task(s).`];
  if (skipped.length) {
    const rows = skipped
      .map((s) => `  ${esc(s.repo_id || s.url)}: ${esc(s.reason)}`)
      .join('\n');
    parts.push(`<span class="note-text">Skipped ${skipped.length}:\n${rows}</span>`);
  }
  if (resp.errors.length) {
    const rows = resp.errors
      .map((e) => `  ${esc(e.url)}: ${esc(e.error)}`)
      .join('\n');
    parts.push(`<span class="err-text">Failed ${resp.errors.length}:\n${rows}</span>`);
  }
  if (resp.created.length) {
    // the task list is a separate page, so offer a direct way over there
    parts.push('<a class="inline-link" href="#/tasks">Watch progress in the task list &rarr;</a>');
  }
  return parts.join('\n');
}

// The full URL set awaiting the access modal's decision, and the subset already
// cleared without a token; re-validation re-probes the whole set with a token.
let accessUrls = [];
let accessAllowed = [];

function renderAccessBlocked(blocked, allowed) {
  const rows = blocked.map(it => {
    const a = `<a href="${it.request_url}" target="_blank" rel="noopener">Request access on Hugging Face</a>`;
    const link = it.request_url ? `<div class="access-link">${a}</div>` : '';
    return `<div class="access-item">
      <div class="access-repo mono">${it.repo_id || it.url}</div>
      <div class="access-reason">${it.reason || 'no download access'}</div>
      ${link}
    </div>`;
  }).join('');
  const intro = `<p class="access-intro">${blocked.length} of these repositories are gated ` +
    'and the configured credentials cannot download them. Paste your own Hugging Face ' +
    'access token to verify and download instead:</p>';
  const tail = allowed.length
    ? `<p class="access-tail">${allowed.length} other repositories are fine; "Download anyway" fetches only those.</p>`
    : '';
  $('#access-body').innerHTML = intro + rows + tail;
}

function showAccessModal(urls, blocked, allowed) {
  accessUrls = urls;
  accessAllowed = allowed;
  renderAccessBlocked(blocked, allowed);
  $('#access-token-input').value = '';
  $('#access-token-msg').textContent = '';
  const proceed = $('#access-proceed');
  if (allowed.length) {
    proceed.textContent = `Download the ${allowed.length} accessible one(s)`;
    proceed.classList.remove('hidden');
  } else {
    proceed.classList.add('hidden');
  }
  $('#access-modal').classList.remove('hidden');
}

// Re-probe every submitted URL with the entered token; download the ones it
// unlocks (carrying the token), or re-render whatever is still blocked.
async function validateWithToken() {
  const token = $('#access-token-input').value.trim();
  const msg = $('#access-token-msg');
  if (!token) {
    msg.innerHTML = '<span class="err-text">Paste an access token first.</span>';
    return;
  }
  const btn = $('#access-validate');
  btn.disabled = true;
  msg.textContent = 'Checking access with that token\u2026';
  let items;
  try {
    items = await preflight(accessUrls, token);
  } catch (e) {
    msg.innerHTML = `<span class="err-text">check failed: ${e.message}</span>`;
    btn.disabled = false;
    return;
  }
  btn.disabled = false;
  const stillBlocked = items.filter(it => !it.accessible);
  const nowAllowed = items.filter(it => it.accessible).map(it => it.url);
  if (!stillBlocked.length) {
    closeAccessModal();
    await createTasks(nowAllowed, token);
    return;
  }
  accessAllowed = nowAllowed;
  renderAccessBlocked(stillBlocked, nowAllowed);
  msg.innerHTML = '<span class="err-text">That token still cannot reach the repositories ' +
    'above; make sure the access request was approved on Hugging Face.</span>';
  if (nowAllowed.length) {
    const proceed = $('#access-proceed');
    proceed.textContent = `Download the ${nowAllowed.length} accessible one(s) with this token`;
    proceed.classList.remove('hidden');
    proceed.dataset.token = token;
  }
}

function closeAccessModal() {
  $('#access-modal').classList.add('hidden');
}

function taskRow(t, group, isHistory) {
  const pct = (t.progress_pct || 0).toFixed(1);
  const bar = `<div class="bar"><span style="width:${pct}%"></span><em>${pct}%</em></div>`;
  const size = t.total_bytes ? `${fmtBytes(t.downloaded_bytes)} / ${fmtBytes(t.total_bytes)}` : '-';
  // only the task owner or an admin may cancel/retry; others get view-only rows
  const canManage = !!currentMe && (currentMe.is_admin || currentMe.caller_id === t.created_by);
  const canCancel = canManage && !['COMPLETED', 'FAILED', 'CANCELLED'].includes(t.status);
  const canRetry = canManage && ['FAILED', 'CANCELLED'].includes(t.status);
  // A cancel is not instant: the worker has to stop aria2c and let it flush its
  // control files to disk, which takes tens of seconds on a large repo. Say so,
  // otherwise the row looks unchanged and the button gets clicked again and again.
  const cancelling = canCancel && t.cancel_requested;
  let cancelBtn = '';
  if (cancelling) {
    cancelBtn = '<button class="ghost" disabled>cancelling\u2026</button>';
  } else if (canCancel) {
    cancelBtn = `<button class="ghost" onclick="cancelTask('${t.id}')">Cancel</button>`;
  }
  const actions = [
    `<button class="ghost" onclick="showLogs('${t.id}','${t.repo_id}')">Log</button>`,
    cancelBtn,
    canRetry ? `<button class="ghost" onclick="retryTask('${t.id}')">Retry</button>` : '',
  ].join('');
  const errText = t.error_message ? t.error_message.slice(0, 60) : '';
  const err = t.error_message
    ? `<div class="err-text" title="${t.error_message}">${errText}</div>`
    : '';
  const sha = t.commit_sha ? ' · ' + t.commit_sha.slice(0, 7) : '';
  const cancelTag = cancelling ? '<small class="cancelling">cancelling\u2026</small>' : '';
  const dest = t.dest_path;
  const copyBtn =
    `<button class="ghost copy-btn" onclick="copyPath(this, '${encodeURIComponent(dest)}')">Copy</button>`;
  const history = historyCell(group);
  const badge = isHistory ? '<small class="history-badge">older run</small>' : '';
  // Each task spans two rows: a primary metrics row and a secondary strip that
  // carries the target path / creator / actions beneath it.
  return `<tbody class="task${isHistory ? ' task-history' : ''}">
    <tr class="task-main">
      <td class="mono">${t.repo_id || t.hf_url}<br><small>${t.repo_type}${sha}</small>${badge}</td>
      <td><span class="status ${t.status}">${t.status}</span>${cancelTag}${err}</td>
      <td>${bar}</td>
      <td>${fmtSpeed(t.speed_bps)}</td>
      <td>${fmtEta(t.eta_sec)}</td>
      <td>${size}</td>
    </tr>
    <tr class="task-sub">
      <td colspan="6">
        <div class="task-meta">
          <div class="meta-item meta-dest">
            <span class="meta-label">Destination</span>
            <span class="meta-value mono"><small>${dest}</small></span>
            ${copyBtn}
          </div>
          <div class="meta-item">
            <span class="meta-label">Created by</span>
            <span class="meta-value">${t.created_by || '-'}</span>
          </div>
          <div class="meta-item meta-actions">
            <span class="meta-label">Actions</span>
            <span class="actions">${actions}</span>
          </div>
          ${history}
        </div>
      </td>
    </tr>
  </tbody>`;
}

// Older tasks for the same repo are folded away behind this toggle, so a repo
// that was submitted or retried several times still occupies one row.
function historyCell(group) {
  if (!group || !group.history.length) {
    return '';
  }
  const open = expandedGroups.has(group.key);
  const label = open ? 'Hide older runs' : `${group.history.length} older run(s)`;
  const key = encodeURIComponent(group.key);
  return `<div class="meta-item">
            <span class="meta-label">Same repository</span>
            <span class="actions">
              <button class="ghost" onclick="toggleGroup('${key}')">${label}</button>
            </span>
          </div>`;
}

const PAGE_SIZE = 4;
let allTasks = [];
let currentPage = 1;
// '' means no filter; otherwise only tasks in exactly this status are listed.
let statusFilter = '';
// Group keys whose older records are currently unfolded.
const expandedGroups = new Set();

const EMPTY_ROW = '<tbody><tr class="empty-row"><td colspan="6">' +
  'No downloads yet. Submit a Hugging Face URL to get started.</td></tr></tbody>';

const NO_MATCH_ROW = '<tbody><tr class="empty-row"><td colspan="6">' +
  'No tasks in the selected status.</td></tr></tbody>';

function visibleTasks() {
  if (!statusFilter) {
    return allTasks;
  }
  return allTasks.filter((t) => t.status === statusFilter);
}

// One entry per repo, newest task first: the API already returns tasks in
// created_at desc order, so the first one seen for a key is the current one.
function groupTasks(tasks) {
  const groups = [];
  const byKey = new Map();
  tasks.forEach((t) => {
    const key = `${t.repo_type}:${t.repo_id || t.hf_url}`;
    const found = byKey.get(key);
    if (found) {
      found.history.push(t);
      return;
    }
    const group = { key, latest: t, history: [] };
    byKey.set(key, group);
    groups.push(group);
  });
  return groups;
}

function toggleGroup(encodedKey) {
  const key = decodeURIComponent(encodedKey);
  if (expandedGroups.has(key)) {
    expandedGroups.delete(key);
  } else {
    expandedGroups.add(key);
  }
  renderTasks();
}
window.toggleGroup = toggleGroup;

function renderGroup(group) {
  let html = taskRow(group.latest, group, false);
  if (expandedGroups.has(group.key)) {
    html += group.history.map((t) => taskRow(t, null, true)).join('');
  }
  return html;
}

function renderTasks() {
  const table = $('#tasks');
  const pager = $('#pager');
  const tasks = visibleTasks();
  const groups = groupTasks(tasks);
  table.querySelectorAll('tbody').forEach((b) => b.remove());
  if (!groups.length) {
    table.insertAdjacentHTML('beforeend', allTasks.length ? NO_MATCH_ROW : EMPTY_ROW);
    pager.classList.add('hidden');
    return;
  }
  const totalPages = Math.max(1, Math.ceil(groups.length / PAGE_SIZE));
  if (currentPage > totalPages) {
    currentPage = totalPages;
  }
  const start = (currentPage - 1) * PAGE_SIZE;
  const html = groups.slice(start, start + PAGE_SIZE).map(renderGroup).join('');
  table.insertAdjacentHTML('beforeend', html);
  pager.classList.remove('hidden');
  $('#pager-total').textContent = pagerTotalText(groups, tasks);
  $('#pager-info').textContent = `page ${currentPage} of ${totalPages}`;
  $('#pager-prev').disabled = currentPage <= 1;
  $('#pager-next').disabled = currentPage >= totalPages;
}

function pagerTotalText(groups, tasks) {
  const scope = statusFilter ? `${statusFilter} ` : '';
  if (groups.length === tasks.length) {
    return `${tasks.length} ${scope}task(s)`;
  }
  return `${groups.length} ${scope}repositor(ies), ${tasks.length} record(s)`;
}

function applyStatusFilter(value) {
  statusFilter = value;
  currentPage = 1;
  renderTasks();
}

function gotoPage(delta) {
  currentPage += delta;
  renderTasks();
}

// ------------------------------------------------------------------ routing
// The three pages switch on the location hash (#/submit, #/tasks, #/watch)
// rather than in-memory state, so a reload or a shared link lands on the same
// page. Only the first segment selects the page.
const PAGES = ['submit', 'tasks', 'watch'];
const DEFAULT_PAGE = 'tasks';
let currentPageName = '';
let watchLoaded = false;

function hashParts() {
  return (location.hash || '').replace(/^#\/?/, '').split('/').filter(Boolean);
}

function pageFromHash() {
  const name = hashParts()[0];
  return PAGES.includes(name) ? name : DEFAULT_PAGE;
}

function showPage(name) {
  currentPageName = name;
  PAGES.forEach((p) => {
    const panel = $(`#page-${p}`);
    const intro = $(`#intro-${p}`);
    const on = p === name;
    if (panel) {
      panel.classList.toggle('hidden', !on);
    }
    if (intro) {
      intro.classList.toggle('hidden', !on);
    }
  });
  $$('#tabs .tab').forEach((a) => {
    a.classList.toggle('active', a.dataset.page === name);
  });
  // Data is fetched when a page is entered: the task list refreshes on every
  // visit, the watcher config is read once (the Reload button re-reads it).
  if (name === 'tasks') {
    refresh();
  }
  if (name === 'watch' && !watchLoaded) {
    watchLoaded = true;
    loadWatch();
  }
}

function onRoute() {
  showPage(pageFromHash());
}

async function refresh() {
  try {
    allTasks = await api('/api/tasks');
    renderTasks();
  } catch (e) {
    console.error(e);
  }
}

// The periodic refresh only fires while the task list is the visible page.
function tick() {
  if (currentPageName === 'tasks') {
    refresh();
  }
}

async function cancelTask(id) {
  try {
    await api(`/api/tasks/${id}/cancel`, { method: 'POST' });
    refresh();
  } catch (e) {
    alert('cancel failed: ' + e.message);
  }
}

async function retryTask(id) {
  try {
    await api(`/api/tasks/${id}/retry`, { method: 'POST' });
    refresh();
  } catch (e) {
    alert('retry failed: ' + e.message);
  }
}

async function showLogs(id, repo) {
  $('#log-title').textContent = `Log \u00b7 ${repo}`;
  $('#log-body').textContent = 'Loading\u2026';
  $('#log-modal').classList.remove('hidden');
  try {
    const resp = await api(`/api/tasks/${id}/logs?tail=800`);
    $('#log-body').textContent = resp.lines.join('\n') || '(no log output yet)';
    const box = $('#log-body');
    box.scrollTop = box.scrollHeight;
  } catch (e) {
    $('#log-body').textContent = 'could not load the log: ' + e.message;
  }
}
window.cancelTask = cancelTask;
window.retryTask = retryTask;
window.showLogs = showLogs;

async function copyPath(btn, encoded) {
  const text = decodeURIComponent(encoded);
  const flash = () => {
    const original = btn.textContent;
    btn.textContent = 'Copied';
    setTimeout(() => {
      btn.textContent = original;
    }, 1200);
  };
  // navigator.clipboard needs a secure context (https/localhost); the app is
  // usually served over plain http behind the gateway, so fall back to a
  // hidden-textarea + execCommand copy when the async API is unavailable.
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      flash();
      return;
    } catch (_) {
      // fall through to the legacy path below
    }
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand('copy');
    flash();
  } catch (_) {
    alert('could not copy; please copy it manually');
  } finally {
    document.body.removeChild(ta);
  }
}
window.copyPath = copyPath;

// ------------------------------------------------------- release watcher UI

// Last payload from GET /api/watch: the settings plus whether we may edit them.
let watchState = null;

const MIB = 1048576;
const GIB = 1073741824;

// Field spec driving both the rendered form and the payload collected from it.
const WATCH_FIELDS = [
  { key: 'enabled', label: 'Watcher enabled', type: 'bool', hint: 'off = no polling at all' },
  {
    key: 'owners', label: 'Hub owners (one per line)', type: 'lines', wide: true, rows: 5,
    hint: 'the part before the slash in a repo id, e.g. moonshotai',
  },
  {
    key: 'start_at', label: 'Start time', type: 'text',
    hint: 'also the baseline for "new": only repos modified since then, e.g. 2026-08-01 12:00',
  },
  { key: 'interval_hours', label: 'Interval (hours)', type: 'number', step: '0.5' },
  {
    key: 'auto_download', label: 'Download automatically', type: 'bool',
    hint: 'off = record the release without queueing it',
  },
  { key: 'max_new_per_round', label: 'Max new per round', type: 'number', step: '1' },
  { key: 'scan_limit', label: 'Listings scanned per owner', type: 'number', step: '1' },
  {
    key: 'min_bytes', label: 'Minimum size (MiB)', type: 'mib',
    hint: 'below this the weights are not pushed yet; retry next round',
  },
  {
    key: 'warn_bytes', label: 'Size warning threshold (GiB)', type: 'gib',
    hint: 'above this it still downloads, the report just flags the size',
  },
  {
    key: 'quiet_minutes', label: 'Quiet period (minutes)', type: 'number', step: '1',
    hint: 'skip repos touched this recently, so an in-progress upload is not read',
  },
  {
    key: 'include_patterns', label: 'Include globs (one per line)', type: 'lines', wide: true,
    hint: 'empty means everything',
  },
  {
    key: 'exclude_patterns', label: 'Exclude globs (one per line)', type: 'lines', wide: true,
    hint: 'e.g. *-GGUF, to skip quantized derivatives',
  },
  {
    key: 'notify_users', label: 'Users (one per line)', type: 'lines', wide: true,
    hint: 'the first one becomes the creator of automatically queued tasks',
  },
];

function watchFieldValue(field, value) {
  if (field.type === 'mib') {
    return String(Math.round((value || 0) / MIB));
  }
  if (field.type === 'gib') {
    return String(Number(((value || 0) / GIB).toFixed(2)));
  }
  if (value === null || value === undefined) {
    return '';
  }
  return String(value);
}

function watchInput(field, value, editable) {
  let el;
  if (field.type === 'lines') {
    el = document.createElement('textarea');
    el.rows = field.rows || 3;
    el.value = (value || []).join('\n');
  } else if (field.type === 'bool') {
    el = document.createElement('input');
    el.type = 'checkbox';
    el.className = 'watch-check';
    el.checked = !!value;
  } else {
    el = document.createElement('input');
    el.type = field.type === 'text' ? 'text' : 'number';
    el.className = 'watch-text';
    if (field.step) {
      el.step = field.step;
    }
    el.value = watchFieldValue(field, value);
  }
  el.id = `watch-${field.key}`;
  el.disabled = !editable;
  return el;
}

function fmtTime(iso) {
  if (!iso) {
    return '-';
  }
  return new Date(iso).toLocaleString(undefined, { hour12: false });
}

function watchMetaText() {
  const next = watchState.next_run_at ? fmtTime(watchState.next_run_at) : 'not scheduled';
  const who = watchState.updated_by
    ? `changed by ${watchState.updated_by} at ${fmtTime(watchState.updated_at)}`
    : 'still the defaults from config.yaml';
  return `next run: ${next} \u00b7 ${who} \u00b7 timezone ${watchState.timezone}`;
}

function renderWatch() {
  const grid = $('#watch-grid');
  grid.innerHTML = '';
  if (!watchState) {
    $('#watch-meta').textContent = 'could not read the watcher configuration.';
    return;
  }
  const cfg = watchState.config;
  const editable = !!watchState.editable;
  WATCH_FIELDS.forEach((field) => {
    const cell = document.createElement('div');
    cell.className = field.wide ? 'watch-field watch-field-wide' : 'watch-field';
    const label = document.createElement('label');
    label.textContent = field.label;
    label.htmlFor = `watch-${field.key}`;
    cell.appendChild(label);
    cell.appendChild(watchInput(field, cfg[field.key], editable));
    if (field.hint) {
      const hint = document.createElement('small');
      hint.className = 'watch-hint';
      hint.textContent = field.hint;
      cell.appendChild(hint);
    }
    grid.appendChild(cell);
  });
  const state = $('#watch-state');
  state.textContent = cfg.enabled ? '\u25cf enabled' : '\u25cb disabled';
  state.className = cfg.enabled ? 'watch-state on' : 'watch-state off';
  $('#watch-meta').textContent = watchMetaText();
  $('#watch-save').classList.toggle('hidden', !editable);
}

function collectWatch() {
  const out = {};
  WATCH_FIELDS.forEach((field) => {
    const el = $(`#watch-${field.key}`);
    if (field.type === 'lines') {
      out[field.key] = el.value.split('\n').map((s) => s.trim()).filter(Boolean);
    } else if (field.type === 'bool') {
      out[field.key] = el.checked;
    } else if (field.type === 'mib') {
      out[field.key] = Math.round(Number(el.value || 0) * MIB);
    } else if (field.type === 'gib') {
      out[field.key] = Math.round(Number(el.value || 0) * GIB);
    } else if (field.type === 'number') {
      out[field.key] = Number(el.value || 0);
    } else {
      out[field.key] = el.value.trim();
    }
  });
  return out;
}

async function loadWatch() {
  try {
    watchState = await api('/api/watch');
  } catch (e) {
    watchState = null;
    console.error(e);
  }
  renderWatch();
}

async function saveWatch() {
  const out = $('#watch-result');
  const btn = $('#watch-save');
  btn.disabled = true;
  out.textContent = 'Saving\u2026';
  try {
    watchState = await api('/api/watch', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(collectWatch()),
    });
    renderWatch();
    out.textContent = 'Saved. The worker picks up the new settings on its next check.';
  } catch (e) {
    out.innerHTML = `<span class="err-text">save failed: ${e.message}</span>`;
  }
  btn.disabled = false;
}

async function health() {
  try {
    await api('/healthz');
    $('#health').textContent = '\u25cf online';
    $('#health').style.color = 'var(--ok)';
  } catch (_) {
    $('#health').textContent = '\u25cf offline';
    $('#health').style.color = 'var(--err)';
  }
}

function init() {
  $('#submit-form').addEventListener('submit', submitForm);
  $('#refresh').addEventListener('click', refresh);
  $('#status-filter').addEventListener('change', (ev) => applyStatusFilter(ev.target.value));
  $('#pager-prev').addEventListener('click', () => gotoPage(-1));
  $('#pager-next').addEventListener('click', () => gotoPage(1));
  $('#log-close').addEventListener('click', () => $('#log-modal').classList.add('hidden'));
  $('#access-cancel').addEventListener('click', closeAccessModal);
  $('#access-validate').addEventListener('click', validateWithToken);
  $('#watch-save').addEventListener('click', saveWatch);
  $('#watch-reload').addEventListener('click', loadWatch);
  $('#access-proceed').addEventListener('click', () => {
    const proceed = $('#access-proceed');
    const token = proceed.dataset.token || null;
    closeAccessModal();
    createTasks(accessAllowed, token);
  });
  loadMe();
  health();
  window.addEventListener('hashchange', onRoute);
  onRoute();
  setInterval(tick, 2500);
  setInterval(health, 10000);
}
document.addEventListener('DOMContentLoaded', init);
