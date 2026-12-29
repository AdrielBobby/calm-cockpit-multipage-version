/* resolutions.js - Resolutions page: one card per resolution, progress shown by type.
   weight: weigh-ins + chart, counter: named entries, checkbox: done flag, github: commit count from /api/resolutions/github.
   Cards come in four sizes and are sorted big-first so the dense grid packs them without gaps. */
(function () {
    const $ = (id) => document.getElementById(id);
    const esc = window.esc;
    const state = { year: null, items: [], github: null, charts: [], confirmDelete: null, editing: null };

    let statusTimer = null;
    function setStatus(msg, isError) {
        const el = $('res-status');
        el.textContent = msg || '';
        el.classList.toggle('is-error', !!isError);
        clearTimeout(statusTimer);
        if (msg) statusTimer = setTimeout(() => { el.textContent = ''; }, 3500);
    }

    async function api(url, method, body) {
        const opts = { method: method || 'GET', headers: {} };
        if (body !== undefined) {
            opts.headers['Content-Type'] = 'application/json';
            opts.body = JSON.stringify(body);
        }
        const resp = await fetch(url, opts);
        let json = {};
        try { json = await resp.json(); } catch (e) { /* non-JSON error body */ }
        if (!resp.ok || json.status === 'error') {
            const err = new Error(json.message || 'Request failed (' + resp.status + ')');
            err.code = json.code;
            throw err;
        }
        return json;
    }

    /* ── Progress ──────────────────────────────────────────────── */
    const today = () => new Date().toLocaleDateString('en-CA');
    const fmt = (n) => Number(n).toLocaleString(undefined, { maximumFractionDigits: 1 });
    const clamp = (p) => Math.max(0, Math.min(100, p));
    const shortDate = (d) => new Date(d + 'T00:00:00').toLocaleDateString(undefined, { day: 'numeric', month: 'short' });

    function progress(r) {
        if (r.type === 'checkbox') return { pct: r.done ? 100 : 0 };
        if (r.type === 'counter') return { pct: r.target ? clamp(r.entries.length / r.target * 100) : 0, value: r.entries.length };
        if (r.type === 'github') {
            const d = state.github && state.github.data;
            return { pct: d && r.target ? clamp(d.commits / r.target * 100) : 0, value: d ? d.commits : null };
        }
        // weight: share of the distance from the starting weight to the target covered by the latest weigh-in
        const last = r.entries[r.entries.length - 1];
        if (!last || r.start_value == null || r.target == null || r.start_value === r.target) return { pct: 0, value: last && last.value };
        return { pct: clamp((r.start_value - last.value) / (r.start_value - r.target) * 100), value: last.value };
    }

    /* ── Sizes: weight 2x2, big counters 1x3, the rest 1x1 ────── */
    const SIZE_RANK = { xl: 0, tall: 1, md: 2, sm: 3 };
    function size(r) {
        if (r.type === 'weight') return 'xl';
        if (r.type === 'counter') return r.target >= 20 ? 'tall' : 'md';
        return 'sm';
    }

    // Big number left, percentage right, then the bar; the same in every card so rows line up.
    const stat = (big, pct, unit) => `
        <div class="res-stat">
            <span class="res-big torn-num">${big}${unit ? `<small>${unit}</small>` : ''}</span>
            <span class="res-pct torn-num">${Math.round(pct)}%</span>
        </div>
        <div class="res-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(pct)}">
            <div class="res-fill" style="width:${pct}%"></div></div>`;

    const delEntryBtn = (e, what) => `<button type="button" class="acad-icon-btn" data-del-entry="${esc(e.id)}"
        aria-label="Delete ${esc(what)}">${window.icon('x', { size: 14 })}</button>`;

    /* ── Card bodies ───────────────────────────────────────────── */
    function bodyWeight(r, p) {
        const left = p.value != null && r.target != null ? p.value - r.target : null;
        const note = p.value == null ? `Start ${fmt(r.start_value)} kg · goal ${fmt(r.target)} kg`
            : (p.pct >= 100 ? 'Goal reached!' : `${fmt(Math.abs(left))} kg to go · ${fmt(r.start_value)} → ${fmt(r.target)} kg`);
        const recent = r.entries.slice(-5).reverse();
        return `
            <div class="res-weight-chart">${r.entries.length ? `<canvas data-chart="${esc(r.id)}" aria-label="Weight over time" role="img"></canvas>`
                : '<p class="acad-empty">Log a weigh-in to start the graph.</p>'}</div>
            <div class="res-weight-side">
                ${stat(p.value != null ? fmt(p.value) : '—', p.pct, ' kg')}
                <p class="res-note">${note}</p>
                <ul class="res-entries">${recent.map((e) => `
                    <li><span class="res-entry-name torn-num">${fmt(e.value)} kg</span><span class="res-entry-date">${shortDate(e.date)}</span>${delEntryBtn(e, 'weigh-in')}</li>`).join('')}</ul>
                <form class="res-entry-form" data-entry-form="${esc(r.id)}">
                    <input class="acad-input res-grow" name="value" type="number" min="20" max="300" step="0.1" placeholder="kg" aria-label="Weight in kg" required>
                    <input class="acad-input res-date" name="date" type="date" value="${today()}" aria-label="Weigh-in date" required>
                    <button type="submit" class="acad-btn acad-btn-primary">Log</button>
                </form>
            </div>`;
    }

    function bodyCounter(r, p) {
        const list = r.entries.slice().reverse();
        return `
            ${stat(p.value, p.pct, ` / ${fmt(r.target)}`)}
            ${list.length ? `<ol class="res-entries">${list.map((e) => `
                <li><span class="res-entry-name">${esc(e.name)}</span><span class="res-entry-date">${shortDate(e.date)}</span>${delEntryBtn(e, e.name)}</li>`).join('')}</ol>`
                : '<p class="res-empty-list">Nothing logged yet.</p>'}
            <form class="res-entry-form" data-entry-form="${esc(r.id)}">
                <input class="acad-input res-grow" name="name" maxlength="160" placeholder="Name" aria-label="Name" required>
                <input class="acad-input res-date" name="date" type="date" value="${today()}" aria-label="Date">
                <button type="submit" class="acad-btn acad-btn-primary" aria-label="Add one">+1</button>
            </form>`;
    }

    function bodyCheckbox(r) {
        return `<button type="button" class="res-toggle${r.done ? ' is-done' : ''}" data-toggle="${esc(r.id)}" aria-pressed="${r.done}">
            <span class="res-toggle-box" aria-hidden="true">${r.done ? window.icon('check', { size: 28 }) : ''}</span>
            <span class="res-toggle-text">${r.done ? 'Done!' : 'Not yet'}</span>
            <span class="res-toggle-hint">${r.done ? 'Tap to undo' : 'Tap when it happens'}</span>
        </button>`;
    }

    function bodyGithub(r, p) {
        const g = state.github;
        if (!g) return '<p class="res-empty-list">Loading commits…</p>';
        if (g.error) {
            const setup = g.code === 'no_key' || g.code === 'bad_key';
            return `${stat('—', 0, ` / ${fmt(r.target)}`)}
                <p class="res-note">${setup ? (g.code === 'bad_key' ? 'GitHub rejected the token.' : 'Not connected.') : esc(g.error)}</p>
                ${setup ? `<details class="res-setup"><summary>How to connect</summary>
                    <ol><li>GitHub → <strong>Settings → Developer settings → Personal access tokens</strong>: a classic token with
                        <code>read:user</code> (add <code>repo</code> for private repos).</li>
                        <li>Add <code>set GITHUB_TOKEN=…</code> to <code>start-cockpit.bat</code> and restart.</li></ol></details>` : ''}`;
        }
        const d = g.data;
        const note = !d.started ? `Counting starts on 1 Jan ${state.year}.`
            : `@${esc(d.login)} · default-branch commits${g.stale ? ' · offline, last count' : ''}`;
        return `${stat(fmt(d.commits), p.pct, ` / ${fmt(r.target)}`)}<p class="res-note">${note}</p>`;
    }

    const DIFFICULTIES = [['easy', 'Easy'], ['medium', 'Medium'], ['hard', 'Hard']];
    const diffTag = (d) => {
        const hit = DIFFICULTIES.find(([k]) => k === d);
        return hit ? `<span class="res-diff res-diff-${hit[0]}">${hit[1]}</span>` : '';
    };

    function editForm(r) {
        return `<form class="res-edit" data-edit-form="${esc(r.id)}">
            <label class="acad-field res-grow"><span>Title</span><input class="acad-input" name="title" value="${esc(r.title)}" maxlength="120" required></label>
            <label class="acad-field"><span>Difficulty</span><select class="acad-input" name="difficulty">
                <option value="">None</option>${DIFFICULTIES.map(([k, label]) =>
                    `<option value="${k}"${r.difficulty === k ? ' selected' : ''}>${label}</option>`).join('')}
            </select></label>
            ${r.type !== 'checkbox' ? `<label class="acad-field"><span>Target</span>
                <input class="acad-input acad-input-sm" name="target" type="number" min="0" step="any" value="${r.target ?? ''}" required></label>` : ''}
            ${r.type === 'weight' ? `<label class="acad-field"><span>Start</span>
                <input class="acad-input acad-input-sm" name="start_value" type="number" min="0" step="0.1" value="${r.start_value ?? ''}" required></label>` : ''}
            <button type="submit" class="acad-btn acad-btn-primary">Save</button>
            <button type="button" class="acad-btn" data-edit-cancel>Cancel</button>
        </form>`;
    }

    function card(r) {
        const p = progress(r);
        const body = { weight: bodyWeight, counter: bodyCounter, checkbox: bodyCheckbox, github: bodyGithub }[r.type](r, p);
        const confirming = state.confirmDelete === r.id;
        return `<section class="tile res-card res-${size(r)} res-${r.type}${p.pct >= 100 ? ' is-complete' : ''}" data-id="${esc(r.id)}">
            <div class="tile-header">
                <h2 title="${esc(r.title)}">${esc(r.title)}</h2>
                ${diffTag(r.difficulty)}
                <span class="res-head-actions">
                    <button type="button" class="res-head-btn" data-edit="${esc(r.id)}" aria-label="Edit ${esc(r.title)}">Edit</button>
                    <button type="button" class="res-head-btn${confirming ? ' is-danger' : ''}" data-delete="${esc(r.id)}"
                        aria-label="${confirming ? 'Confirm delete' : 'Delete'} ${esc(r.title)}">${confirming ? 'Delete?' : window.icon('x', { size: 16 })}</button>
                </span>
            </div>
            ${state.editing === r.id ? editForm(r) : ''}
            <div class="res-body">${body}</div>
        </section>`;
    }

    function render() {
        $('res-year').textContent = state.year;
        state.charts.forEach((c) => c.destroy());
        state.charts = [];
        const sorted = state.items.map((r, i) => [r, i])
            .sort((a, b) => SIZE_RANK[size(a[0])] - SIZE_RANK[size(b[0])] || a[1] - b[1]).map(([r]) => r);
        $('res-grid').innerHTML = sorted.length ? sorted.map(card).join('')
            : `<p class="acad-empty res-empty">No resolutions for ${state.year} yet. Add one below.</p>`;
        fillLastRow();
        const pcts = state.items.map((r) => progress(r).pct);
        const done = pcts.filter((p) => p >= 100).length;
        $('res-overall').textContent = pcts.length
            ? `${done} of ${pcts.length} done · ${Math.round(pcts.reduce((a, b) => a + b, 0) / pcts.length)}% overall` : '';
        state.items.filter((r) => r.type === 'weight' && r.entries.length).forEach(drawChart);
    }

    // The default set packs exactly; after adding or deleting, stretch the last card across whatever the final row leaves empty.
    // Column counts and spans mirror the .res-grid media queries in style.css.
    const WIDE = matchMedia('(min-width: 1280px)'), MID = matchMedia('(min-width: 768px)');
    function fillLastRow() {
        const cards = [...document.querySelectorAll('.res-card')];
        const cols = WIDE.matches ? 4 : MID.matches ? 2 : 1;
        const cells = cards.reduce((n, c) => n + (c.classList.contains('res-xl') ? (cols === 4 ? 4 : cols)
            : c.classList.contains('res-tall') && cols > 1 ? 3 : 1), 0);
        const gap = cells % cols;
        const last = cards[cards.length - 1];
        if (last && gap && !last.classList.contains('res-xl') && !last.classList.contains('res-tall')) {
            last.style.gridColumn = `span ${cols - gap + 1}`;
        }
    }
    [WIDE, MID].forEach((mq) => mq.addEventListener('change', render));

    function drawChart(r) {
        const canvas = document.querySelector(`canvas[data-chart="${CSS.escape(r.id)}"]`);
        if (!canvas) return;
        if (typeof Chart === 'undefined') {
            canvas.replaceWith(Object.assign(document.createElement('p'), { className: 'acad-empty', textContent: 'Chart library failed to load.' }));
            return;
        }
        const css = getComputedStyle(document.documentElement);
        const line = css.getPropertyValue('--accent-teal').trim();
        const goal = css.getPropertyValue('--accent').trim();
        const muted = css.getPropertyValue('--text-muted').trim();
        const grid = css.getPropertyValue('--chart-grid').trim();
        const values = r.entries.map((e) => e.value);
        const lo = Math.floor(Math.min(...values, r.target) - 1);
        const hi = Math.ceil(Math.max(...values, r.start_value ?? -Infinity) + 1);
        Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
        state.charts.push(new Chart(canvas, {
            type: 'line',
            data: {
                labels: r.entries.map((e) => shortDate(e.date)),
                datasets: [
                    { label: 'Weight', data: values, borderColor: line, backgroundColor: line,
                      borderWidth: 2, tension: 0.3, pointRadius: 4, pointHoverRadius: 6 },
                    { label: 'Target', data: values.map(() => r.target), borderColor: goal, borderDash: [6, 4],
                      borderWidth: 1.5, pointRadius: 0, pointHoverRadius: 0 }
                ]
            },
            options: {
                responsive: true, maintainAspectRatio: false,
                plugins: { legend: { display: false },
                           tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${fmt(c.parsed.y)} kg` } } },
                scales: {
                    x: { ticks: { color: muted }, grid: { color: grid } },
                    y: { min: lo, max: hi, ticks: { color: muted }, grid: { color: grid } }
                }
            }
        }));
    }

    // Chart.js colours are resolved once at draw time, so redraw after a theme flip.
    document.addEventListener('themechange', render);

    /* ── Data ──────────────────────────────────────────────────── */
    async function load() {
        try {
            const res = await api('/api/resolutions');
            state.year = res.year;
            state.items = res.data;
            render();
            if (!state.github && state.items.some((r) => r.type === 'github')) loadGithub();
        } catch (e) {
            setStatus(e.message, true);
        }
    }

    async function loadGithub() {
        try {
            const res = await api('/api/resolutions/github?year=' + state.year);
            state.github = { data: res.data, stale: res.stale };
        } catch (e) {
            state.github = { error: e.message, code: e.code };
        }
        render();
    }

    async function act(fn, okMsg) {
        try {
            await fn();
            await load();
            if (okMsg) setStatus(okMsg);
            return true;
        } catch (e) {
            setStatus(e.message, true);
            return false;
        }
    }

    /* ── Events ────────────────────────────────────────────────── */
    const grid = $('res-grid');
    let confirmTimer = null;

    grid.addEventListener('click', (ev) => {
        const del = ev.target.closest('[data-delete]');
        if (del) {
            const id = del.dataset.delete;
            clearTimeout(confirmTimer);
            if (state.confirmDelete !== id) {
                state.confirmDelete = id;
                render();
                confirmTimer = setTimeout(() => { state.confirmDelete = null; render(); }, 3000);
                return;
            }
            state.confirmDelete = null;
            act(() => api('/api/resolutions/' + id, 'DELETE'), 'Resolution deleted.');
            return;
        }
        const edit = ev.target.closest('[data-edit]');
        if (edit) {
            state.editing = state.editing === edit.dataset.edit ? null : edit.dataset.edit;
            render();
            return;
        }
        if (ev.target.closest('[data-edit-cancel]')) { state.editing = null; render(); return; }
        const toggle = ev.target.closest('[data-toggle]');
        if (toggle) {
            const done = toggle.getAttribute('aria-pressed') !== 'true';
            act(() => api('/api/resolutions/' + toggle.dataset.toggle, 'PATCH', { done }), done ? 'Nice one!' : null);
            return;
        }
        const delEntry = ev.target.closest('[data-del-entry]');
        if (delEntry) act(() => api('/api/resolution-entries/' + delEntry.dataset.delEntry, 'DELETE'), 'Removed.');
    });

    grid.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const form = ev.target;
        const data = Object.fromEntries(new FormData(form));
        if (form.dataset.entryForm) {
            const id = form.dataset.entryForm;
            const ok = await act(() => api(`/api/resolutions/${id}/entries`, 'POST', data), 'Logged.');
            const next = ok && document.querySelector(`[data-entry-form="${CSS.escape(id)}"] input`);
            if (next) next.focus();
        } else if (form.dataset.editForm) {
            const id = form.dataset.editForm;
            state.editing = null;
            if (!await act(() => api('/api/resolutions/' + id, 'PATCH', data), 'Saved.')) state.editing = id;
        }
    });

    /* ── Add card: folds down to its heading, collapsed on load ── */
    const addCard = document.querySelector('.res-add');
    const addHeader = addCard.querySelector('.tile-header');
    const collapseBtn = document.createElement('button');
    collapseBtn.type = 'button';
    collapseBtn.className = 'torn-collapse';
    const setCollapsed = (isCollapsed) => {
        addCard.classList.toggle('is-collapsed', isCollapsed);
        collapseBtn.setAttribute('aria-expanded', String(!isCollapsed));
        collapseBtn.setAttribute('aria-label', (isCollapsed ? 'Expand' : 'Collapse') + ' add a resolution');
    };
    setCollapsed(true);
    addHeader.prepend(collapseBtn);
    addHeader.addEventListener('click', () => {
        setCollapsed(!addCard.classList.contains('is-collapsed'));
        if (!addCard.classList.contains('is-collapsed')) addCard.querySelector('input[name="title"]').focus();
    });

    const typeSel = $('res-add-type');
    typeSel.addEventListener('change', () => {
        $('res-add-target').hidden = typeSel.value === 'checkbox';
        $('res-add-start').hidden = typeSel.value !== 'weight';
    });

    $('res-add-form').addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const form = ev.target;
        const data = Object.fromEntries(new FormData(form));
        data.year = state.year;
        if (await act(() => api('/api/resolutions', 'POST', data), 'Resolution added.')) {
            form.reset();
            typeSel.dispatchEvent(new Event('change'));
            setCollapsed(true);
        }
    });

    load();
})();
