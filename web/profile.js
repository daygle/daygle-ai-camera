const profileForm = document.getElementById('profileForm');
const passwordForm = document.getElementById('passwordForm');
const messageEl = document.getElementById('profileMessage');
const summaryEl = document.getElementById('profileSummary');

// api() is provided by web/utils.js (loaded before this script). The local
// duplicate + page-local csrfToken were removed so every page shares the
// same fetch contract (CSRF on state-changing verbs, 401 -> /login,
// JSON Content-Type only on bodies).

function setMessage(text, isError = false) {
  messageEl.textContent = text;
  if (text) window.showToast?.(text, isError);
}

function renderProfile(user) {
  // Normalise once. ``window.daygleAuth.user`` is null whenever no session is
  // cached - nav.js's daygleAuthReady leaves it null on a non-401 error
  // response, and every setApiAuth writer collapses falsy users to null. The
  // field reads below are unguarded, so without this the profile page throws
  // "Cannot read properties of null" instead of rendering its defaults.
  const u = user || {};
  profileForm.elements.username.value = u.username || '';
  profileForm.elements.first_name.value = u.first_name || '';
  profileForm.elements.last_name.value = u.last_name || '';
  profileForm.elements.email.value = u.email || '';
  profileForm.elements.ntfy_topic.value = u.ntfy_topic || '';
  profileForm.elements.timezone.value = u.timezone || 'Australia/Sydney';
  profileForm.elements.date_format.value = u.date_format || 'locale';
  profileForm.elements.time_format.value = u.time_format || '24h';
  profileForm.elements.theme.value = u.theme || 'light';
  profileForm.elements.temp_unit.value = u.temp_unit === 'f' ? 'f' : 'c';
  const fullName = [u.first_name, u.last_name].filter(Boolean).join(' ');
  // Each row is built via ``safeHtml`` (web/utils.js) so server-supplied
  // fields (username, role, timezone, etc.) can't smuggle HTML into the
  // profile summary. Conditional rows (Name, Email) are pushed onto the
  // array separately so the optional markup is not re-escaped by an outer
  // ``safeHtml`` template.
  const rows = [
    safeHtml`<div><span>Username</span><strong>${u.username || ''}</strong></div>`,
  ];
  if (fullName) rows.push(safeHtml`<div><span>Name</span><strong>${fullName}</strong></div>`);
  if (u.email) rows.push(safeHtml`<div><span>Email</span><strong>${u.email}</strong></div>`);
  rows.push(
    safeHtml`<div><span>Role</span><strong>${u.role || ''}</strong></div>`,
    safeHtml`<div><span>Timezone</span><strong>${u.timezone || 'Australia/Sydney'}</strong></div>`,
    safeHtml`<div><span>Date/Time</span><strong>${titleCase(u.date_format || 'locale')} / ${u.time_format || '24h'}</strong></div>`,
    safeHtml`<div><span>Temperature</span><strong>${u.temp_unit === 'f' ? 'Fahrenheit' : 'Celsius'}</strong></div>`,
  );
  summaryEl.innerHTML = rows.join('');
}

async function loadProfile() {
  // nav.js's daygleAuthReady IIFE has already populated window.daygleAuth.{user, csrfToken}.
  await window.daygleAuthReady;
  renderProfile(window.daygleAuth.user);
}

profileForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const btn = profileForm.querySelector('[type="submit"]');
  if (btn) btn.disabled = true;
  const payload = Object.fromEntries(new FormData(profileForm).entries());
  // ``current_password`` is only needed when the username or email actually
  // changes (enforced server-side). Drop it when blank so ordinary edits
  // (timezone, theme, name) don't carry an empty string the backend would
  // otherwise treat as "password not supplied".
  if (!payload.current_password) delete payload.current_password;
  try {
    const updated = await api('/api/profile', { method: 'PUT', body: JSON.stringify(payload) });
    renderProfile(updated);
    // Keep the shared auth state (and the nav account area) in step with the
    // saved profile; setApiAuth also broadcasts the auth-state-changed event.
    if (typeof setApiAuth === 'function') {
      setApiAuth(updated, window.daygleAuth?.csrfToken, window.daygleAuth?.expiresAt);
    }
    // Clear the current-password field on success so the typed secret does
    // not linger in the form (renderProfile does not touch this field).
    if (profileForm.elements.current_password) profileForm.elements.current_password.value = '';
    // Apply the new display preferences locally so this tab's timestamps and
    // temperature readouts refresh immediately, then broadcast so every other
    // open Daygle tab re-renders without a manual refresh.
    // utils.js is loaded by profile.html before this script, so
    // setDaygleDatePrefs + broadcastDaygleDatePrefs are reliably available.
    window.setDaygleDatePrefs({
      date_format: updated.date_format,
      time_format: updated.time_format,
      temp_unit: updated.temp_unit,
    });
    window.broadcastDaygleDatePrefs({
      dateFormat: updated.date_format,
      timeFormat: updated.time_format,
      tempUnit: updated.temp_unit,
    });
    // Apply theme preference immediately and broadcast to other tabs.
    if (updated.theme && typeof window.setDaygleThemePref === 'function') {
      window.setDaygleThemePref(updated.theme);
    }
    setMessage('Profile saved.');
  } catch (error) {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    setMessage(error.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
});

passwordForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const btn = passwordForm.querySelector('[type="submit"]');
  if (btn) btn.disabled = true;
  const payload = Object.fromEntries(new FormData(passwordForm).entries());
  if (payload.new_password !== payload.confirm_password) {
    setMessage('Passwords do not match.', true);
    if (btn) btn.disabled = false;
    return;
  }
  delete payload.confirm_password;
  try {
    await api('/api/profile/password', { method: 'POST', body: JSON.stringify(payload) });
    passwordForm.reset();
    setMessage('Password changed.');
  } catch (error) {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    setMessage(error.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
});

document.querySelectorAll('.field-help').forEach((el) => {
  if (!el.title) el.title = el.textContent;
});

loadProfile().catch((error) => {
  // Skip UI updates if api() triggered a 401 redirect
  if (window.daygleAuth?.redirecting) return;
  setMessage(error.message, true);
});
