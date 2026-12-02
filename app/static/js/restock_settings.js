/**
 * Quartermaster restock: the Settings and Schedule pages. Needs restock.js (window.Restock).
 *
 * Content ids stay strings throughout: a JavaScript Number cannot hold a 64-bit id exactly.
 */
(function () {
    'use strict';

    const {esc, post, levelClass, fmtNumber, showMessage, RowFilter} = window.Restock;
    const AETHERYTES = ['8', '2', '9'];
    const DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
    const REGIONS = ['NA', 'EU', 'OCE', 'JP'];

    function wholeNumber(value) {
        const text = String(value).trim();
        return /^\d+$/.test(text) ? parseInt(text, 10) : NaN;
    }

    // --- Settings page ---

    class SettingsPage {
        constructor() {
            this.settings = null;   // the document as loaded (cids as strings)
            this.rows = [];
            this.included = new Set();
            this.suppliers = new Set();
            this.overrides = {};    // cid -> {tanks, kits} (numbers or null)
            this.upkeepOverrides = {}; // cid -> {retainerTanks, bagStacks} (numbers or null)
            this.distributors = []; // [{cid, name, account}] in run order
            this.distributorAccounts = new Set();  // accounts with a distributor key
            this.travel = {};       // region -> [regions it can travel to]
            this.meetingWorlds = {}; // region -> world or null
            this.worlds = {};       // region -> [world names]
            this.dirty = false;
            this.message = document.getElementById('settings-message');
            this.filter = new RowFilter({account: 'filter-account', region: 'filter-region', search: 'filter-search',
                                         tanks: 'filter-tanks', kits: 'filter-kits', nosubs: 'filter-nosubs'},
                                        () => this.renderRows());
            const aetheryte = document.getElementById('aetheryte');
            aetheryte.addEventListener('change', () => {
                document.getElementById('aetheryte-custom').classList.toggle('d-none', aetheryte.value !== 'custom');
                this.markDirty();
            });
            for (const id of ['target-tanks', 'target-kits', 'aetheryte-custom', 'step-timeout', 'gather-timeout',
                              'upkeep-retainer-tanks', 'upkeep-bag-stacks', 'bag-warn-slots', 'upkeep-timeout']) {
                document.getElementById(id).addEventListener('input', () => {
                    this.markDirty();
                    if (id.startsWith('target-') || id.startsWith('upkeep-')) this.renderRows();
                });
            }
            const table = document.getElementById('settings-rows');
            table.addEventListener('change', e => this.onTableChange(e));
            document.getElementById('distributor-list').addEventListener('click', e => this.onDistributorClick(e));
            document.getElementById('travel-matrix').addEventListener('change', e => this.onTravelChange(e));
            document.getElementById('meeting-worlds').addEventListener('change', e => this.onMeetingWorldChange(e));
            document.getElementById('include-shown').addEventListener('click', () => this.setShown(true));
            document.getElementById('exclude-shown').addEventListener('click', () => this.setShown(false));
            document.getElementById('save-settings').addEventListener('click', () => this.save());
            window.addEventListener('beforeunload', e => {
                if (this.dirty) { e.preventDefault(); e.returnValue = ''; }
            });
            this.load();
        }

        async load() {
            const resp = await fetch('/restock/api/settings', {headers: {'Accept': 'application/json'}});
            if (!resp.ok) return;
            const data = await resp.json();
            const s = data.settings;
            this.settings = s;
            this.rows = data.rows;
            this.included = new Set(s.included);
            this.suppliers = new Set(s.suppliers);
            this.overrides = JSON.parse(JSON.stringify(s.overrides || {}));
            this.upkeepOverrides = JSON.parse(JSON.stringify(s.upkeepOverrides || {}));
            document.getElementById('settings-not-stored').classList.toggle('d-none', data.stored);
            document.getElementById('target-tanks').value = s.targetTanks;
            document.getElementById('target-kits').value = s.targetKits;
            const aetheryte = String(s.meetingAetheryteId);
            const known = AETHERYTES.includes(aetheryte);
            document.getElementById('aetheryte').value = known ? aetheryte : 'custom';
            document.getElementById('aetheryte-custom').value = known ? '' : aetheryte;
            document.getElementById('aetheryte-custom').classList.toggle('d-none', known);
            document.getElementById('step-timeout').value = s.stepTimeoutMinutes;
            document.getElementById('gather-timeout').value = s.gatherTimeoutMinutes;
            document.getElementById('upkeep-retainer-tanks').value = s.upkeepRetainerTanks ?? 0;
            document.getElementById('upkeep-bag-stacks').value = s.upkeepBagStacks ?? 1;
            document.getElementById('bag-warn-slots').value = s.bagWarnSlots ?? 10;
            document.getElementById('upkeep-timeout').value = s.upkeepTimeoutMinutes ?? 45;
            this.distributors = (s.distributors || []).map(d => ({...d}));
            this.distributorAccounts = new Set(data.distributorAccounts || []);
            this.travel = JSON.parse(JSON.stringify(s.travel || {}));
            this.meetingWorlds = {...(s.meetingWorlds || {})};
            this.worlds = data.worlds || {};
            this.renderDistributors();
            this.renderTravel();
            this.filter.setOptions(this.rows);
            this.dirty = false;
            this.renderDirty();
            this.renderRows();
        }

        static regionOf(world, worlds) {
            return REGIONS.find(r => (worlds[r] || []).includes(world)) || '?';
        }

        renderDistributors() {
            const list = document.getElementById('distributor-list');
            if (this.distributors.length === 0) {
                list.innerHTML = '<li class="list-group-item bg-transparent text-muted border-secondary">None yet: tick a character in the ' +
                    'Distributor column</li>';
                return;
            }
            list.innerHTML = this.distributors.map((d, i) => {
                const world = d.name.split('@').pop();
                const noKey = !this.distributorAccounts.has(d.account);
                return `<li class="list-group-item bg-transparent text-light border-secondary d-flex align-items-center gap-2 px-0">
                    <span class="badge bg-secondary">${SettingsPage.regionOf(world, this.worlds)}</span>
                    <span class="flex-grow-1">${esc(d.name)} <span class="text-muted small">${esc(d.account)}</span>
                        ${noKey ? '<span class="badge bg-warning text-dark" title="Create a client key for this account">no key</span>' : ''}</span>
                    <span class="btn-group btn-group-sm">
                        <button class="btn btn-outline-secondary" data-move="${i}" data-dir="-1" ${i === 0 ? 'disabled' : ''} title="Earlier"><i class="bi bi-arrow-up"></i></button>
                        <button class="btn btn-outline-secondary" data-move="${i}" data-dir="1" ${i === this.distributors.length - 1 ? 'disabled' : ''} title="Later"><i class="bi bi-arrow-down"></i></button>
                        <button class="btn btn-outline-danger" data-remove="${i}" title="Remove"><i class="bi bi-x-lg"></i></button>
                    </span></li>`;
            }).join('');
        }

        onDistributorClick(e) {
            const move = e.target.closest('[data-move]');
            const remove = e.target.closest('[data-remove]');
            if (move) {
                const i = parseInt(move.dataset.move, 10);
                const j = i + parseInt(move.dataset.dir, 10);
                [this.distributors[i], this.distributors[j]] = [this.distributors[j], this.distributors[i]];
            } else if (remove) {
                this.distributors.splice(parseInt(remove.dataset.remove, 10), 1);
            } else {
                return;
            }
            this.markDirty();
            this.renderDistributors();
            this.renderRows();
        }

        renderTravel() {
            const matrix = document.getElementById('travel-matrix');
            matrix.querySelector('thead tr').innerHTML = '<th class="text-start small">From ↓ can reach →</th>' +
                REGIONS.map(r => `<th>${r}</th>`).join('');
            matrix.querySelector('tbody').innerHTML = REGIONS.map(from => `<tr><th class="text-start">${from}</th>` +
                REGIONS.map(to => from === to
                    ? '<td><input class="form-check-input" type="checkbox" checked disabled></td>'
                    : `<td><input class="form-check-input" type="checkbox" data-from="${from}" data-to="${to}"
                        ${(this.travel[from] || []).includes(to) ? 'checked' : ''}></td>`).join('') + '</tr>').join('');
            document.getElementById('meeting-worlds').innerHTML = REGIONS.map(r => `
                <div class="input-group input-group-sm mb-1">
                    <span class="input-group-text" style="width: 9rem">Meet in ${r} on</span>
                    <select class="form-select" data-meeting="${r}">
                        <option value="">— not used —</option>
                        ${(this.worlds[r] || []).map(w => `<option value="${esc(w)}" ${this.meetingWorlds[r] === w ? 'selected' : ''}>${esc(w)}</option>`).join('')}
                    </select>
                </div>`).join('');
        }

        onTravelChange(e) {
            const {from, to} = e.target.dataset;
            if (!from) return;
            const list = new Set(this.travel[from] || []);
            if (e.target.checked) list.add(to); else list.delete(to);
            this.travel[from] = REGIONS.filter(r => list.has(r));
            this.markDirty();
        }

        onMeetingWorldChange(e) {
            const region = e.target.dataset.meeting;
            if (!region) return;
            this.meetingWorlds[region] = e.target.value || null;
            this.markDirty();
        }

        markDirty() {
            this.dirty = true;
            this.renderDirty();
        }

        renderDirty() {
            document.getElementById('dirty-note').textContent = this.dirty ? 'Unsaved changes' : '';
        }

        globalTarget(field) {
            const value = wholeNumber(document.getElementById(field === 'tanks' ? 'target-tanks' : 'target-kits').value);
            return isNaN(value) ? 0 : value;
        }

        globalUpkeep(field) {
            const value = wholeNumber(document.getElementById(
                field === 'retainerTanks' ? 'upkeep-retainer-tanks' : 'upkeep-bag-stacks').value);
            return isNaN(value) ? 0 : value;
        }

        /** The row with this page's (unsaved) targets and levels. */
        effective(row) {
            const o = this.overrides[row.cid] || {};
            const tanks = o.tanks ?? this.globalTarget('tanks');
            const kits = o.kits ?? this.globalTarget('kits');
            const level = (count, target) => target <= 0 || count >= target ? 'good'
                : (2 * count >= target ? 'low' : 'critical');
            // A row stays visible under "hide without submarines" if it is included or a supplier as saved or as
            // ticked now, so unticking a box doesn't make the row vanish under the pointer.
            return {...row, targetTanks: tanks, targetKits: kits,
                    included: row.included || this.included.has(row.cid),
                    supplier: row.supplier || this.suppliers.has(row.cid),
                    tankLevel: level(row.ceruleum, tanks), kitLevel: level(row.repairKits, kits)};
        }

        shownRows() {
            return this.rows.map(r => this.effective(r)).filter(r => this.filter.matches(r));
        }

        renderRows() {
            const body = document.getElementById('settings-rows');
            if (this.rows.length === 0) {
                body.innerHTML = '<tr><td colspan="11" class="text-center text-muted py-4">No characters reported yet. ' +
                    'Workers report their characters when they connect.</td></tr>';
                return;
            }
            const shown = this.shownRows();
            document.getElementById('filter-summary').textContent =
                `· showing ${shown.length} of ${this.rows.length} · ${this.included.size} included · ${this.suppliers.size} suppliers`;
            const override = (r, field, globalValue) => {
                const value = (this.overrides[r.cid] || {})[field];
                return `<input type="number" min="0" step="1" class="form-control form-control-sm restock-override"
                    data-cid="${esc(r.cid)}" data-override="${field}" value="${value ?? ''}"
                    placeholder="${fmtNumber(globalValue)}">`;
            };
            const upkeep = (r, field) => {
                if (!this.suppliers.has(r.cid)) return '<span class="text-muted small">supplier only</span>';
                const value = (this.upkeepOverrides[r.cid] || {})[field];
                return `<input type="number" min="0" step="1" class="form-control form-control-sm restock-override"
                    data-cid="${esc(r.cid)}" data-upkeep="${field}" value="${value ?? ''}"
                    placeholder="${fmtNumber(this.globalUpkeep(field))}">`;
            };
            body.innerHTML = shown.map(r => `<tr>
                <td>${esc(r.name)} <span class="text-muted small">@${esc(r.homeWorld)}</span>
                    ${r.hasSubmarines ? '' : '<span class="badge bg-secondary">no subs</span>'}</td>
                <td class="small">${esc(r.account)}${r.external ? ' <span class="badge bg-info text-dark">friend</span>' : ''}</td>
                <td class="text-end ${levelClass(r.tankLevel)}">${fmtNumber(r.ceruleum)}</td>
                <td class="text-end ${levelClass(r.kitLevel)}">${fmtNumber(r.repairKits)}</td>
                <td class="text-center"><input class="form-check-input" type="checkbox" data-cid="${esc(r.cid)}"
                    data-flag="included" ${this.included.has(r.cid) ? 'checked' : ''}
                    ${r.external ? 'disabled title="Friend accounts are only restocked when ticked on the Restock page"' : ''}></td>
                <td class="text-center"><input class="form-check-input" type="checkbox" data-cid="${esc(r.cid)}"
                    data-flag="supplier" ${this.suppliers.has(r.cid) ? 'checked' : ''}
                    ${r.external ? 'disabled title="Friend accounts are never suppliers"' : ''}></td>
                <td class="text-center"><input class="form-check-input" type="checkbox" data-cid="${esc(r.cid)}"
                    data-flag="distributor" ${this.distributors.some(d => d.cid === r.cid) ? 'checked' : ''}
                    ${this.distributorAccounts.has(r.account) ? ''
                        : 'disabled title="Only characters on your own accounts with a client key"'}></td>
                <td>${override(r, 'tanks', this.globalTarget('tanks'))}</td>
                <td>${override(r, 'kits', this.globalTarget('kits'))}</td>
                <td>${upkeep(r, 'retainerTanks')}</td>
                <td>${upkeep(r, 'bagStacks')}</td>
            </tr>`).join('') ||
                '<tr><td colspan="11" class="text-center text-muted py-4">No characters match the filters.</td></tr>';
        }

        onTableChange(e) {
            const el = e.target;
            const cid = el.dataset.cid;
            if (cid === undefined) return;
            if (el.dataset.flag === 'distributor') {
                const row = this.rows.find(r => r.cid === cid);
                this.distributors = this.distributors.filter(d => d.cid !== cid);
                if (el.checked && row) {
                    this.distributors.push({cid, name: `${row.name}@${row.homeWorld}`, account: row.account});
                }
                this.renderDistributors();
            } else if (el.dataset.flag) {
                const set = el.dataset.flag === 'included' ? this.included : this.suppliers;
                if (el.checked) set.add(cid); else set.delete(cid);
            } else if (el.dataset.override) {
                const text = el.value.trim();
                const value = text === '' ? null : wholeNumber(text);
                if (Number.isNaN(value)) {
                    el.classList.add('is-invalid');
                    return;
                }
                el.classList.remove('is-invalid');
                const entry = {tanks: null, kits: null, ...(this.overrides[cid] || {})};
                entry[el.dataset.override] = value;
                if (entry.tanks === null && entry.kits === null) delete this.overrides[cid];
                else this.overrides[cid] = entry;
            } else if (el.dataset.upkeep) {
                const field = el.dataset.upkeep;
                const max = field === 'retainerTanks' ? 500000 : 20;
                const text = el.value.trim();
                const value = text === '' ? null : wholeNumber(text);
                if (Number.isNaN(value) || (value !== null && value > max)) {
                    el.classList.add('is-invalid');
                    return;
                }
                el.classList.remove('is-invalid');
                const entry = {retainerTanks: null, bagStacks: null, ...(this.upkeepOverrides[cid] || {})};
                entry[field] = value;
                if (entry.retainerTanks === null && entry.bagStacks === null) delete this.upkeepOverrides[cid];
                else this.upkeepOverrides[cid] = entry;
            }
            this.markDirty();
            this.renderRows();
        }

        setShown(included) {
            for (const r of this.shownRows()) {
                if (r.external) continue;
                if (included) this.included.add(r.cid); else this.included.delete(r.cid);
            }
            this.markDirty();
            this.renderRows();
        }

        /** The full document to store, or a message saying what is wrong. */
        document() {
            const number = (id, label, min, max) => {
                const value = wholeNumber(document.getElementById(id).value);
                if (isNaN(value) || value < min || (max !== undefined && value > max)) {
                    throw new Error(max === undefined ? `${label} must be a whole number of at least ${min}`
                        : `${label} must be a whole number from ${min} to ${max}`);
                }
                return value;
            };
            const aetheryte = document.getElementById('aetheryte').value;
            return {
                targetTanks: number('target-tanks', 'Tank target', 0),
                targetKits: number('target-kits', 'Kit target', 0),
                included: [...this.included],
                suppliers: [...this.suppliers],
                overrides: this.overrides,
                meetingAetheryteId: aetheryte === 'custom'
                    ? number('aetheryte-custom', 'The aetheryte id', 1) : parseInt(aetheryte, 10),
                stepTimeoutMinutes: number('step-timeout', 'Step timeout', 1),
                gatherTimeoutMinutes: number('gather-timeout', 'Gather timeout', 1),
                upkeepRetainerTanks: number('upkeep-retainer-tanks', 'Upkeep retainer tanks', 0, 500000),
                upkeepBagStacks: number('upkeep-bag-stacks', 'Upkeep bag stacks', 0, 20),
                bagWarnSlots: number('bag-warn-slots', 'Bag warning slots', 0, 140),
                upkeepTimeoutMinutes: number('upkeep-timeout', 'Upkeep timeout', 5, 240),
                upkeepOverrides: this.upkeepOverrides,
                distributors: this.distributors,
                travel: this.travel,
                meetingWorlds: this.meetingWorlds,
            };
        }

        async save() {
            if (document.querySelector('#settings-rows .is-invalid')) {
                showMessage(this.message, 'A character target is not a whole number', 'danger');
                return;
            }
            let doc;
            try {
                doc = this.document();
            } catch (e) {
                showMessage(this.message, e.message, 'danger');
                return;
            }
            const button = document.getElementById('save-settings');
            button.disabled = true;
            const data = await post('/restock/api/settings', doc);
            button.disabled = false;
            if (data.success) {
                showMessage(this.message, data.pushed ? 'Saved and sent to the distributors'
                    : 'Saved; sent when a distributor connects', 'success');
                await this.load();
            } else {
                showMessage(this.message, data.message || 'Could not save', 'danger');
            }
        }
    }

    // --- Schedule page ---

    class SchedulePage {
        constructor() {
            this.entries = [];
            this.message = document.getElementById('schedule-message');
            this.form = document.getElementById('schedule-form');
            this.form.addEventListener('submit', e => { e.preventDefault(); this.save(); });
            document.getElementById('entry-mode').addEventListener('change', () => this.syncMode());
            document.getElementById('entry-cancel').addEventListener('click', () => this.resetForm());
            document.getElementById('schedule-rows').addEventListener('click', e => this.onRowsClick(e));
            document.getElementById('schedule-rows').addEventListener('change', e => this.onRowsChange(e));
            this.resetForm();
            this.load();
        }

        async load() {
            const resp = await fetch('/restock/api/schedule', {headers: {'Accept': 'application/json'}});
            if (!resp.ok) return;
            const data = await resp.json();
            this.entries = data.entries;
            document.getElementById('host-timezone').textContent = data.timezone || 'unknown';
            this.render();
        }

        render() {
            const body = document.getElementById('schedule-rows');
            if (this.entries.length === 0) {
                body.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-4">No scheduled runs yet.</td></tr>';
                return;
            }
            body.innerHTML = this.entries.map(e => `<tr class="${e.enabled ? '' : 'text-muted'}">
                <td><div class="form-check form-switch mb-0">
                    <input class="form-check-input" type="checkbox" data-toggle="${e.id}" ${e.enabled ? 'checked' : ''}
                        title="${e.enabled ? 'Disable' : 'Enable'}"></div></td>
                <td>${esc(e.name)}</td>
                <td>${DAY_NAMES.map((d, i) => `<span class="badge ${e.days.includes(i) ? 'bg-info text-dark' : 'bg-dark border text-muted'}">${d}</span>`).join(' ')}</td>
                <td class="font-monospace">${esc(e.time)}</td>
                <td>${e.mode === 'forecast'
                    ? `<span class="badge bg-warning text-dark">forecast</span> <span class="small">due within ${e.forecast_days} d</span>`
                    : e.mode === 'upkeep' ? '<span class="badge bg-primary">upkeep</span> <span class="small">suppliers</span>'
                    : '<span class="badge bg-success">included</span>'}</td>
                <td class="small">${e.next_fire_host ? esc(e.next_fire_host) : '—'}</td>
                <td class="text-end text-nowrap">
                    <button class="btn btn-sm btn-outline-info" data-edit="${e.id}" title="Edit"><i class="bi bi-pencil"></i></button>
                    <button class="btn btn-sm btn-outline-danger" data-delete="${e.id}" title="Delete"><i class="bi bi-trash"></i></button>
                </td>
            </tr>`).join('');
        }

        syncMode() {
            document.getElementById('forecast-group').classList.toggle(
                'd-none', document.getElementById('entry-mode').value !== 'forecast');
        }

        resetForm() {
            this.form.reset();
            document.getElementById('entry-id').value = '';
            document.getElementById('entry-enabled').checked = true;
            document.getElementById('entry-forecast').value = 3;
            document.getElementById('schedule-form-title').innerHTML = '<i class="bi bi-plus-circle"></i> Add a scheduled run';
            document.getElementById('entry-cancel').classList.add('d-none');
            document.getElementById('schedule-form-error').classList.add('d-none');
            this.syncMode();
        }

        edit(entry) {
            document.getElementById('entry-id').value = entry.id;
            document.getElementById('entry-name').value = entry.name;
            for (let i = 0; i < 7; i++) document.getElementById(`day-${i}`).checked = entry.days.includes(i);
            document.getElementById('entry-time').value = entry.time;
            document.getElementById('entry-mode').value = entry.mode;
            document.getElementById('entry-forecast').value = entry.forecast_days || 3;
            document.getElementById('entry-enabled').checked = entry.enabled;
            document.getElementById('schedule-form-title').innerHTML =
                `<i class="bi bi-pencil"></i> Edit "${esc(entry.name)}"`;
            document.getElementById('entry-cancel').classList.remove('d-none');
            this.syncMode();
            this.form.scrollIntoView({behavior: 'smooth', block: 'nearest'});
        }

        formEntry() {
            const id = document.getElementById('entry-id').value;
            const mode = document.getElementById('entry-mode').value;
            const entry = {
                name: document.getElementById('entry-name').value,
                days: [...Array(7).keys()].filter(i => document.getElementById(`day-${i}`).checked),
                time: document.getElementById('entry-time').value,
                mode,
                enabled: document.getElementById('entry-enabled').checked,
            };
            if (mode === 'forecast') entry.forecast_days = wholeNumber(document.getElementById('entry-forecast').value);
            if (id) entry.id = parseInt(id, 10);
            return entry;
        }

        async save() {
            const data = await post('/restock/api/schedule', this.formEntry());
            const error = document.getElementById('schedule-form-error');
            if (!data.success) {
                error.textContent = data.message || 'Could not save';
                error.classList.remove('d-none');
                return;
            }
            showMessage(this.message, `Saved "${data.entry.name}"`, 'success');
            this.resetForm();
            this.load();
        }

        async onRowsChange(e) {
            const id = e.target.dataset.toggle;
            if (id === undefined) return;
            const entry = this.entries.find(x => String(x.id) === id);
            const data = await post('/restock/api/schedule', {...entry, enabled: e.target.checked});
            if (!data.success) showMessage(this.message, data.message || 'Could not save', 'danger');
            this.load();
        }

        async onRowsClick(e) {
            const edit = e.target.closest('[data-edit]');
            if (edit) {
                this.edit(this.entries.find(x => String(x.id) === edit.dataset.edit));
                return;
            }
            const del = e.target.closest('[data-delete]');
            if (!del) return;
            const entry = this.entries.find(x => String(x.id) === del.dataset.delete);
            if (!confirm(`Delete the scheduled run "${entry.name}"?`)) return;
            const data = await post(`/restock/api/schedule/${entry.id}/delete`);
            showMessage(this.message, data.success ? `Deleted "${entry.name}"` : (data.message || 'Could not delete'),
                data.success ? 'success' : 'danger');
            if (String(entry.id) === document.getElementById('entry-id').value) this.resetForm();
            this.load();
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        if (document.getElementById('settings-page')) window.restockSettings = new SettingsPage();
        if (document.getElementById('schedule-page')) window.restockSchedule = new SchedulePage();
    });
})();
