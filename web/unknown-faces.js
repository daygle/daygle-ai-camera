// unknown-faces.js - Review card for the Face Recognition page.
// Manages the unknown face capture review workflow: list, assign, dismiss.

(function () {
  const PAGE_SIZE = 20;

  const grid = document.getElementById('reviewGrid');
  const emptyMsg = document.getElementById('reviewEmpty');
  const message = document.getElementById('reviewMessage');
  const pager = document.getElementById('reviewPager');
  const prevBtn = document.getElementById('reviewPrev');
  const nextBtn = document.getElementById('reviewNext');
  const pageInfo = document.getElementById('reviewPageInfo');
  const badge = document.getElementById('reviewBadge');

  if (!grid) return; // not on the face-recognition page

  let offset = 0;
  let total = 0;
  let faces = [];
  let persons = []; // cached for the assign dropdown

  // ── Load helpers ──────────────────────────────────────────────────
  async function loadPersons() {
    try {
      const body = await api('/api/persons');
      persons = body.persons || [];
    } catch { persons = []; }
  }

  async function loadFaces() {
    message.textContent = '';
    try {
      const body = await api(`/api/unknown-faces?status=pending&limit=${PAGE_SIZE}&offset=${offset}`);
      faces = body.faces || [];
      total = body.total || 0;
      if (!faces.length && total > 0 && offset > 0) {
        // The last face on the last page was just handled: show the page
        // before it instead of an empty queue.
        offset = Math.floor((total - 1) / PAGE_SIZE) * PAGE_SIZE;
        await loadFaces();
        return;
      }
    } catch (err) {
      message.textContent = err.message || 'Failed to load unknown faces.';
      faces = [];
      total = 0;
    }
    render();
  }

  // ── Render ────────────────────────────────────────────────────────
  function render() {
    grid.innerHTML = '';
    if (!faces.length) {
      emptyMsg.hidden = false;
      pager.hidden = true;
    } else {
      emptyMsg.hidden = true;
      pager.hidden = total <= PAGE_SIZE;
      faces.forEach((face) => grid.appendChild(createCard(face)));
    }
    updatePager();
    updateBadge();
  }

  function createCard(face) {
    const card = document.createElement('div');
    card.className = 'unknown-face-card';
    card.dataset.faceId = face.id;

    // Thumbnail
    const thumbWrap = document.createElement('div');
    thumbWrap.className = 'unknown-face-thumb';
    const img = document.createElement('img');
    img.src = `/api/unknown-faces/${face.id}/thumbnail`;
    img.alt = 'Unknown face';
    img.loading = 'lazy';
    img.onerror = () => { img.style.display = 'none'; };
    thumbWrap.appendChild(img);
    card.appendChild(thumbWrap);

    // Info
    const info = document.createElement('div');
    info.className = 'unknown-face-info';

    const time = document.createElement('div');
    time.className = 'unknown-face-time';
    time.textContent = formatTime(face.created_at);
    info.appendChild(time);

    if (face.camera_id) {
      const cam = document.createElement('div');
      cam.className = 'unknown-face-camera muted';
      cam.textContent = face.camera_id;
      info.appendChild(cam);
    }
    if (face.confidence != null) {
      const conf = document.createElement('div');
      conf.className = 'muted';
      conf.textContent = `Confidence: ${(face.confidence * 100).toFixed(0)}%`;
      info.appendChild(conf);
    }
    card.appendChild(info);

    // Actions
    const actions = document.createElement('div');
    actions.className = 'unknown-face-actions';

    // Assign dropdown
    const assignWrap = document.createElement('div');
    assignWrap.className = 'unknown-face-assign';
    const select = document.createElement('select');
    select.className = 'unknown-face-select';
    const defaultOpt = document.createElement('option');
    defaultOpt.value = '';
    defaultOpt.textContent = 'Assign to...';
    select.appendChild(defaultOpt);

    // "Create new" option
    const newOpt = document.createElement('option');
    newOpt.value = '__new__';
    newOpt.textContent = '+ Create New Person';
    select.appendChild(newOpt);

    persons.forEach((p) => {
      const opt = document.createElement('option');
      opt.value = String(p.id);
      opt.textContent = p.name;
      select.appendChild(opt);
    });
    assignWrap.appendChild(select);

    const assignBtn = document.createElement('button');
    assignBtn.className = 'btn-success btn-sm';
    assignBtn.textContent = 'Assign';
    assignBtn.type = 'button';
    assignBtn.addEventListener('click', () => handleAssign(face.id, select));
    assignWrap.appendChild(assignBtn);
    actions.appendChild(assignWrap);

    // Dismiss button
    const dismissBtn = document.createElement('button');
    dismissBtn.className = 'secondary btn-sm';
    dismissBtn.textContent = 'Dismiss';
    dismissBtn.type = 'button';
    dismissBtn.addEventListener('click', () => handleDismiss(face.id));
    actions.appendChild(dismissBtn);

    card.appendChild(actions);
    return card;
  }

  // ── Actions ───────────────────────────────────────────────────────
  async function handleAssign(faceId, select) {
    const val = select.value;
    if (!val) return;

    let body;
    if (val === '__new__') {
      const name = prompt('Enter a name for the new person:');
      if (!name || !name.trim()) return;
      body = JSON.stringify({ name: name.trim() });
    } else {
      body = JSON.stringify({ person_id: parseInt(val, 10) });
    }

    const card = grid.querySelector(`[data-face-id="${faceId}"]`);
    const btn = card?.querySelector('.btn-success');
    if (btn) btn.disabled = true;

    try {
      const result = await api(`/api/unknown-faces/${faceId}/assign`, { method: 'POST', body });
      showToast(`Assigned to ${result.person_name || 'person'}.`);
      await loadPersons();
      await loadFaces();
      // Let the People card (people.js) refresh its face counts.
      window.dispatchEvent(new CustomEvent('daygle:people-changed', { detail: { source: 'review' } }));
    } catch (err) {
      showToast(err.message || 'Failed to assign face.', true);
      if (btn) btn.disabled = false;
    }
  }

  async function handleDismiss(faceId) {
    const card = grid.querySelector(`[data-face-id="${faceId}"]`);
    const btn = card?.querySelector('.secondary');
    if (btn) btn.disabled = true;

    try {
      await api(`/api/unknown-faces/${faceId}/dismiss`, { method: 'POST' });
      showToast('Face dismissed.');
      await loadFaces();
    } catch (err) {
      showToast(err.message || 'Failed to dismiss face.', true);
      if (btn) btn.disabled = false;
    }
  }

  // ── Pager ─────────────────────────────────────────────────────────
  function updatePager() {
    if (total <= PAGE_SIZE) {
      pager.hidden = true;
      return;
    }
    pager.hidden = false;
    const totalPages = Math.ceil(total / PAGE_SIZE);
    const currentPage = Math.floor(offset / PAGE_SIZE) + 1;
    pageInfo.textContent = `Page ${currentPage} of ${totalPages} (${total} faces)`;
    prevBtn.disabled = offset <= 0;
    nextBtn.disabled = offset + PAGE_SIZE >= total;
  }

  function updateBadge() {
    if (!badge) return;
    if (total > 0) {
      badge.textContent = total > 99 ? '99+' : String(total);
      badge.hidden = false;
    } else {
      badge.hidden = true;
    }
  }

  prevBtn?.addEventListener('click', () => {
    offset = Math.max(0, offset - PAGE_SIZE);
    loadFaces();
  });

  nextBtn?.addEventListener('click', () => {
    offset += PAGE_SIZE;
    loadFaces();
  });

  // ── Time formatting ───────────────────────────────────────────────
  function formatTime(iso) {
    if (!iso) return '';
    try {
      const d = new Date(iso);
      return d.toLocaleString();
    } catch { return iso; }
  }

  // An empty Review card is ambiguous: no strangers yet, or nothing is being
  // captured at all. Captures need recognition actually running (not just
  // switched on), so when it is not, say so here with the reason.
  async function explainEmptyQueue() {
    if (!emptyMsg) return;
    try {
      const status = await api('/api/settings/face-recognition');
      if (!status.enabled) {
        // The settings card's status banner already explains why and what to
        // do; say it once there and point at it here.
        emptyMsg.textContent = 'Nothing is being captured - face recognition is off. See the status at the top of this page.';
        emptyMsg.classList.add('review-empty-problem');
      } else if (!status.model_loaded) {
        emptyMsg.textContent = 'Nothing is being captured - face recognition is not running. See the status at the top of this page.';
        emptyMsg.classList.add('review-empty-problem');
      }
    } catch {
      // Leave the default empty message: the settings card reports load errors.
    }
  }

  // ── Initialise ────────────────────────────────────────────────────
  // Review is a card on the face page rather than a tab, so the list simply
  // loads with the page instead of on tab activation.
  loadPersons().then(() => loadFaces());
  explainEmptyQueue();

  // A person added, renamed or deleted on the People card (people.js) changes
  // the assign dropdown, so reload the list and redraw the cards.
  window.addEventListener('daygle:people-changed', (event) => {
    if (event.detail?.source === 'review') return;
    loadPersons().then(render);
  });
})();
