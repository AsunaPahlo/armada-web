/**
 * Quartermaster restock: shared helpers (window.Restock) and the Restock page.
 *
 * Content ids are 64-bit and always handled as strings here: a JavaScript Number cannot hold them exactly.
 */
(function () {
    'use strict';

    const csrfMeta = document.querySelector('meta[name="csrf-token"]');

    function esc(value) {
        return String(value ?? '').replace(/[&<>"']/g, c => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        }[c]));
    }

    async function post(url, body) {
        const resp = await fetch(url, {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfMeta ? csrfMeta.content : ''},
            body: JSON.stringify(body || {}),
        });
        let data;
        try {
            data = await resp.json();
        } catch (e) {
            data = {success: false, message: `Request failed (${resp.status})`};
        }
        return data;
    }

    function levelClass(level) {
        return `restock-level-${level}`;
    }

    /** Days until restock, coloured like the dashboard (red under 7, yellow under 14); '-' when unknown. */
    function fmtDays(days, limiting) {
        if (days === null || days === undefined) return '<span class="text-muted">-</span>';
        const cls = days < 7 ? 'text-danger' : days < 14 ? 'text-warning' : 'text-success';
        const title = limiting ? ` title="${esc(limiting)} runs out first"` : '';
        return `<span class="${cls}"${title}>${days}d</span>`;
    }

    function fmtNumber(n) {
        return Number(n || 0).toLocaleString();
    }

    function fmtTime(iso) {
        if (!iso) return '—';
        const d = new Date(iso);
        return isNaN(d) ? iso : d.toLocaleString(undefined, {
            month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'
        });
    }

    /** A UTC ISO time as browser-local clock time: HH:MM, or HH:MM:SS with seconds. */
    function fmtClock(iso, seconds) {
        if (!iso) return '—';
        const d = new Date(iso);
        if (isNaN(d)) return String(iso);
        const opts = {hour: '2-digit', minute: '2-digit', hour12: false};
        if (seconds) opts.second = '2-digit';
        return d.toLocaleTimeString(undefined, opts);
    }

    function showMessage(el, text, kind) {
        if (!el) return;
        el.classList.remove('d-none', 'alert-success', 'alert-danger', 'alert-warning', 'alert-info');
        el.classList.add('alert', `alert-${kind}`);
        el.textContent = text;
        clearTimeout(el._hideTimer);
        el._hideTimer = setTimeout(() => el.classList.add('d-none'), 8000);
    }

    const HIDE_NO_SUBS_KEY = 'restock.hideNoSubs';

    /**
     * The filter bar shared by the Restock and Settings pages. ids: account, region, search, tanks, kits, nosubs
     * (element ids). onChange is called whenever a filter changes. The "hide characters without submarines"
     * box is on by default and remembered in this browser.
     */
    class RowFilter {
        constructor(ids, onChange) {
            this.el = {};
            for (const [name, id] of Object.entries(ids)) this.el[name] = document.getElementById(id);
            if (this.el.nosubs) {
                let saved = null;
                try { saved = localStorage.getItem(HIDE_NO_SUBS_KEY); } catch (e) { /* storage blocked */ }
                this.el.nosubs.checked = saved === null ? true : saved === '1';
                this.el.nosubs.addEventListener('change', () => {
                    try { localStorage.setItem(HIDE_NO_SUBS_KEY, this.el.nosubs.checked ? '1' : '0'); } catch (e) { /* ignore */ }
                });
            }
            for (const el of Object.values(this.el)) {
                if (el) el.addEventListener(el.type === 'search' ? 'input' : 'change', onChange);
            }
        }

        /** Fills the account and region selects, keeping the current choice. */
        setOptions(rows) {
            const fill = (select, values, allLabel) => {
                if (!select) return;
                const current = select.value;
                select.innerHTML = `<option value="">${allLabel}</option>` +
                    values.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
                select.value = values.includes(current) ? current : '';
            };
            fill(this.el.account, [...new Set(rows.map(r => r.account))].sort(), 'All accounts');
            fill(this.el.region, [...new Set(rows.map(r => r.region))].sort(), 'All regions');
        }

        matches(row) {
            const e = this.el;
            if (e.account && e.account.value && row.account !== e.account.value) return false;
            if (e.region && e.region.value && row.region !== e.region.value) return false;
            // Characters without submarines are clutter unless they matter to a run (included or a supplier)
            if (e.nosubs && e.nosubs.checked && !row.hasSubmarines && !row.included && !row.supplier) return false;
            if (e.tanks && e.tanks.checked && row.ceruleum >= row.targetTanks) return false;
            if (e.kits && e.kits.checked && row.repairKits >= row.targetKits) return false;
            const q = e.search ? e.search.value.trim().toLowerCase() : '';
            if (q && !`${row.name} ${row.homeWorld} ${row.account}`.toLowerCase().includes(q)) return false;
            return true;
        }
    }

    window.Restock = {esc, post, levelClass, fmtNumber, fmtTime, showMessage, RowFilter};

    // --- the Restock page ---

    const POLL_MS = 15000;
    const STRIP_LINGER_MS = 60000;  // the live run strip stays this long after a job ends

    class RestockPage {
        constructor() {
            this.state = null;
            this.ticks = new Map();       // cid -> ticked, where the person changed the default
            this.collapsed = new Set();   // collapsed account groups
            this.openRuns = new Set();    // expanded run ids
            this.lastJobId = null;
            this.message = document.getElementById('restock-message');
            this.filter = new RowFilter({account: 'filter-account', region: 'filter-region', search: 'filter-search',
                                         tanks: 'filter-tanks', kits: 'filter-kits', nosubs: 'filter-nosubs'},
                                        () => this.renderRows());
            document.getElementById('btn-run').addEventListener('click', () => this.run());
            document.getElementById('btn-refresh').addEventListener('click', () => this.refresh(null));
            document.getElementById('btn-upkeep').addEventListener('click', () => this.upkeep());
            document.getElementById('btn-abort').addEventListener('click', () => this.abort());
            document.getElementById('restock-rows').addEventListener('click', e => this.onTableClick(e));
            document.getElementById('restock-rows').addEventListener('change', e => this.onTableChange(e));
            document.getElementById('restock-runs').addEventListener('click', e => this.onRunsClick(e));
            document.getElementById('btn-hm-pause').addEventListener('click', () => this.toggleHarbormaster());
            setInterval(() => this.renderHarbormasterAge(), 5000);
            this.connectSocket();
            this.load();
            setInterval(() => this.load(), POLL_MS);
        }

        connectSocket() {
            const socket = (window.armada && window.armada.socket) ||
                (typeof io === 'function' ? io({transports: ['websocket', 'polling']}) : null);
            if (!socket) return;
            const join = () => socket.emit('join_restock');
            socket.on('connect', join);  // rooms are lost on reconnect
            if (socket.connected) join();
            socket.on('restock_status', payload => {
                const jobId = payload.job ? payload.job.id : null;
                if (this.state) {
                    this.state.status = {text: payload.text, busy: payload.busy};
                    this.state.job = payload.job;
                    this.renderStatus();
                }
                if (jobId !== this.lastJobId) this.load();  // a job started or ended: refresh rows and runs
            });
            socket.on('restock_harbormaster', payload => {
                if (!this.state) return;
                this.setHarbormaster(payload.harbormaster);
            });
            socket.on('restock_progress', payload => {
                if (!this.state) return;
                this.state.progress = payload.progress;
                this.renderProgress();
            });
        }

        async load() {
            try {
                const resp = await fetch('/restock/api/state', {headers: {'Accept': 'application/json'}});
                if (!resp.ok) return;
                this.state = await resp.json();
            } catch (e) {
                console.error('[Restock] state failed', e);
                return;
            }
            this.lastJobId = this.state.job ? this.state.job.id : null;
            document.getElementById('no-settings').classList.toggle('d-none', this.state.settings_stored);
            this.filter.setOptions(this.state.rows);
            this.renderStatus();
            this.renderProgress();
            this.renderRows();
            this.renderRuns();
            this.setHarbormaster(this.state.harbormaster);
        }

        // --- selection ---

        static defaultTick(row) {
            return row.included && row.hasSubmarines && !row.external;
        }

        // A supplier can be restocked when it has submarines (it tops itself up from its own stock first)
        static tickable(row) {
            return !row.supplier || row.hasSubmarines;
        }

        isTicked(row) {
            if (!RestockPage.tickable(row)) return false;
            return this.ticks.has(row.cid) ? this.ticks.get(row.cid) : RestockPage.defaultTick(row);
        }

        selectedRows() {
            return this.state ? this.state.rows.filter(r => this.isTicked(r)) : [];
        }

        // --- rendering ---

        renderStatus() {
            const s = this.state;
            const online = s.online;
            const presence = (id, on, label) => {
                const el = document.getElementById(id);
                el.className = `badge ${on ? 'bg-success' : 'bg-secondary'}`;
                el.lastChild.textContent = ` ${label}`;
            };
            presence('presence-distributor', online.distributor, `Distributor ${online.distributor ? 'online' : 'offline'}`);
            presence('presence-launcher', online.launcher, `Launcher ${online.launcher ? 'online' : 'offline'}`);
            presence('presence-workers', online.workers.length > 0, `Workers: ${online.workers.length}`);
            document.getElementById('presence-workers').title = online.workers.join(', ') || 'No workers connected';

            const active = Boolean(s.job) || s.starting;
            const busy = active || s.status.busy;
            document.getElementById('status-spinner').classList.toggle('d-none', !busy);
            const text = document.getElementById('status-text');
            text.textContent = s.status.text || (s.starting ? 'Starting the distributor…' : 'Idle');
            text.className = s.status.text || s.starting ? '' : 'text-muted';
            const job = document.getElementById('status-job');
            job.classList.toggle('d-none', !s.job);
            if (s.job) job.textContent = `${s.job.kind}: ${s.job.reason}`;

            document.getElementById('btn-run').disabled = active || this.selectedRows().length === 0;
            document.getElementById('btn-refresh').disabled = active || !online.distributor;
            document.getElementById('btn-refresh').title = online.distributor
                ? 'Ask every account to report its stock' : 'Refresh needs the distributor to be connected';
            document.getElementById('btn-upkeep').disabled = active || !online.distributor;
            document.getElementById('btn-upkeep').title = online.distributor
                ? 'Have the distributor buy tanks into the suppliers\' retainers and keep their bag stacks'
                : 'Upkeep needs the distributor to be connected';
            document.getElementById('btn-abort').disabled = !active;
        }

        /**
         * The live run: a one-line strip on the page (progress, counts, what it is doing now) and, in the Details
         * popup, the distributor's plan in serving order with each character's outcome, the character it is
         * working on (the first unserved one named in the latest log line), totals and the log. The strip stays
         * while the job runs and for STRIP_LINGER_MS after it ends; the popup keeps the last job's detail.
         */
        renderProgress() {
            const strip = document.getElementById('restock-progress');
            const p = this.state && this.state.progress;
            clearTimeout(this.stripTimer);
            const endedAgo = p && p.ended ? Date.now() - new Date(p.endedAt).getTime() : 0;
            const showStrip = Boolean(p) && (!p.ended || endedAgo < STRIP_LINGER_MS);
            strip.classList.toggle('d-none', !showStrip);
            if (showStrip && p.ended) this.stripTimer = setTimeout(() => this.renderProgress(), STRIP_LINGER_MS - endedAgo);
            if (!p) return;
            const outcomes = p.outcomes || {};
            const isUpkeepJob = p.kind === 'upkeep';
            const log = p.log || [];
            const plan = p.plan || [];
            const planned = new Set(plan.map(c => c.cid));
            // Characters the planner skipped up front are not in the plan: their outcomes show after the planned
            // ones and count as skipped, but not toward the planned total.
            const rows = plan.concat(Object.values(outcomes).filter(o => !planned.has(o.cid))
                .map(o => ({cid: o.cid, nameWorld: o.nameWorld, account: '', needTanks: 0, needKits: 0})));
            // A character that got something counts as served, even when it was only partly filled
            const gotSome = o => o.tanksAfter > o.tanksBefore || o.kitsAfter > o.kitsBefore;
            // An upkeep outcome has no skipReason: its note says why a supplier was not finished
            const served = isUpkeepJob
                ? rows.filter(c => outcomes[c.cid] && !outcomes[c.cid].note).length
                : rows.filter(c => outcomes[c.cid] && (!outcomes[c.cid].skipReason || gotSome(outcomes[c.cid])))
                    .length;
            const skipped = isUpkeepJob
                ? rows.filter(c => outcomes[c.cid] && outcomes[c.cid].note).length
                : rows.filter(c => outcomes[c.cid] && outcomes[c.cid].skipReason && !gotSome(outcomes[c.cid]))
                    .length;
            const plannedDone = plan.filter(c => outcomes[c.cid]).length;
            const given = {tanks: 0, kits: 0};
            const bought = {tanks: 0, entrusted: 0};
            for (const o of Object.values(outcomes)) {
                if (isUpkeepJob) {
                    bought.tanks += Number(o.bought) || 0;
                    bought.entrusted += Number(o.entrusted) || 0;
                    continue;
                }
                given.tanks += Math.max(0, (o.tanksAfter || 0) - (o.tanksBefore || 0));
                given.kits += Math.max(0, (o.kitsAfter || 0) - (o.kitsBefore || 0));
            }
            const need = {tanks: 0, kits: 0};
            for (const c of plan) {
                need.tanks += c.needTanks || 0;
                need.kits += c.needKits || 0;
            }

            const isUpkeep = p.kind === 'upkeep';
            const kind = p.kind === 'refresh' ? 'Refresh' : isUpkeep ? 'Upkeep' : 'Run';
            document.getElementById('progress-run-table').classList.toggle('d-none', isUpkeep);
            document.getElementById('progress-upkeep-table').classList.toggle('d-none', !isUpkeep);
            document.getElementById('progress-title').innerHTML =
                `${p.ended ? `Last ${kind.toLowerCase()}` : `Current ${kind.toLowerCase()}`}` +
                ` <span class="small text-muted">— started ${esc(fmtClock(p.startedAt, false))} by ${esc(p.reason)}` +
                `${p.ended ? `, ended ${esc(fmtClock(p.endedAt, false))}` : ''}</span>` +
                (!p.ended ? ' <span class="badge bg-info text-dark">running</span>'
                    : p.stoppedReason ? ` <span class="badge bg-warning text-dark">Stopped: ${esc(p.stoppedReason)}</span>`
                    : ' <span class="badge bg-success">finished</span>');
            document.getElementById('progress-strip-title').innerHTML = !p.ended
                ? `<span class="spinner-grow spinner-grow-sm text-info"></span> ${kind} in progress`
                : `<i class="bi bi-activity"></i> Last ${kind.toLowerCase()} ` + (p.stoppedReason
                    ? '<span class="badge bg-warning text-dark">stopped</span>'
                    : '<span class="badge bg-success">finished</span>');
            // A run with several distributors runs in sections, one distributor after another.
            const sections = p.sections || [];
            if (sections.length > 1) {
                const current = sections[p.section ?? 0] || {};
                const stateBadge = {pending: 'bg-secondary', launching: 'bg-info text-dark', running: 'bg-info text-dark',
                                    done: 'bg-success'};
                if (!p.ended) {
                    document.getElementById('progress-strip-title').innerHTML +=
                        ` <span class="small text-muted">· Section ${(p.section ?? 0) + 1} of ${sections.length}: ` +
                        `${esc(current.name || current.account || '?')}</span>`;
                }
                document.getElementById('progress-title').innerHTML += '<div class="small mt-1">' +
                    sections.map((sec, i) => `<span class="badge ${sec.stoppedReason ? 'bg-warning text-dark' : stateBadge[sec.state] || 'bg-secondary'} me-1"
                        title="${esc(sec.stoppedReason || sec.state)}">${i + 1}. ${esc(sec.name || sec.account || '?')} (${sec.cids})</span>`).join('') +
                    '</div>';
            }
            const counts = rows.length
                ? `<strong>${served} of ${plan.length}</strong> done · ` +
                  `<span class="${skipped ? 'text-warning' : 'text-muted'}">${skipped} skipped</span>`
                : '';
            document.getElementById('progress-counts').innerHTML = counts;
            document.getElementById('progress-modal-counts').innerHTML = counts;
            const pct = plan.length ? Math.round(100 * plannedDone / plan.length) : (p.ended ? 100 : 0);
            const bar = document.getElementById('progress-bar');
            bar.style.width = `${pct}%`;
            bar.classList.toggle('progress-bar-striped', !p.ended);
            bar.classList.toggle('progress-bar-animated', !p.ended);
            document.getElementById('progress-bar-wrap').setAttribute('aria-valuenow', String(pct));
            document.getElementById('progress-totals').textContent = isUpkeepJob
                ? `Bought ${fmtNumber(bought.tanks)} tanks � entrusted ${fmtNumber(bought.entrusted)}`
                : plan.length
                ? `Tanks given ${fmtNumber(given.tanks)} / ${fmtNumber(need.tanks)} · ` +
                  `kits given ${fmtNumber(given.kits)} / ${fmtNumber(need.kits)}`
                : '';

            const latest = log.length ? log[log.length - 1].text : '';
            const pending = rows.filter(c => !outcomes[c.cid]);
            // In progress: the planned character the latest status names; otherwise (e.g. a supplier gathering
            // for it, whose line names the supplier) the first character not served yet, with the whole line.
            const named = p.ended ? null : pending.find(c => c.nameWorld && latest.includes(c.nameWorld)) || null;
            const active = p.ended || !latest ? named : named || pending[0] || null;
            const activeStatus = !active ? '' : named ? latest.split(' / ').pop() : latest;
            const next = p.ended ? null : pending.find(c => c !== active) || null;
            const current = document.getElementById('progress-current');
            current.innerHTML = p.ended
                ? (p.stoppedReason ? `<span class="text-warning">Stopped: ${esc(p.stoppedReason)}</span>`
                    : `<span class="text-muted">Ended ${esc(fmtClock(p.endedAt, false))}</span>`)
                : active
                    ? `<i class="bi bi-play-circle text-info"></i> <strong>${esc(active.nameWorld || active.cid)}</strong>` +
                      ` <span class="text-info">${esc(activeStatus)}</span>` +
                      (next ? ` <span class="text-muted">· next: ${esc(next.nameWorld || next.cid)}</span>` : '')
                    : `<span class="text-muted">${esc(latest || 'Waiting for the distributor\'s plan…')}</span>`;
            current.title = latest;
            const body = document.getElementById('progress-rows');
            if (isUpkeepJob) {
                document.getElementById('progress-upkeep-rows').innerHTML = rows.length === 0
                    ? `<tr><td colspan="7" class="text-center text-muted py-3">${
                        p.ended && p.stoppedReason ? `Stopped before any supplier was upkept: ${esc(p.stoppedReason)}`
                        : p.ended ? 'No suppliers were upkept.' : 'Waiting for the distributor\'s plan�'}</td></tr>`
                    : rows.map(c => RestockPage.upkeepRowHtml(outcomes[c.cid] || {cid: c.cid, nameWorld: c.nameWorld},
                        Boolean(outcomes[c.cid]), p.ended)).join('');
            }
            if (isUpkeepJob) {
                body.innerHTML = '';
            } else if (rows.length === 0) {
                body.innerHTML = `<tr><td colspan="4" class="text-center text-muted py-3">${
                    p.ended && p.stoppedReason ? `Stopped before any character was planned: ${esc(p.stoppedReason)}`
                    : p.kind === 'refresh' ? 'A refresh has no character plan; see the log.'
                    : p.ended ? 'No characters were planned.' : 'Waiting for the distributor\'s plan…'}</td></tr>`;
            } else {
                body.innerHTML = rows.map(c => {
                    const o = outcomes[c.cid];
                    let icon, status, givenText = '—', cls = '';
                    const partly = o && o.skipReason &&
                        (o.tanksAfter > o.tanksBefore || o.kitsAfter > o.kitsBefore);
                    if (o && (!o.skipReason || partly)) {
                        icon = partly ? '<i class="bi bi-dash-circle text-warning"></i>'
                            : '<i class="bi bi-check-circle text-success"></i>';
                        status = partly ? `<span class="text-warning">${esc(o.skipReason)}</span>` : 'done';
                        givenText = `+${fmtNumber(Math.max(0, o.tanksAfter - o.tanksBefore))} / ` +
                            `+${fmtNumber(Math.max(0, o.kitsAfter - o.kitsBefore))}`;
                    } else if (o) {
                        icon = '<i class="bi bi-x-circle text-warning"></i>';
                        status = `<span class="text-warning">skipped: ${esc(o.skipReason)}</span>`;
                    } else if (c === active) {
                        icon = '<i class="bi bi-play-circle text-info"></i>';
                        status = `<span class="text-info">${esc(activeStatus)}</span>`;
                        cls = 'restock-progress-row-active';
                    } else if (c === next) {
                        icon = '<i class="bi bi-circle text-info"></i>';
                        status = 'next';
                    } else {
                        icon = '<i class="bi bi-circle text-muted"></i>';
                        status = `<span class="text-muted">${p.ended ? 'not served' : 'waiting'}</span>`;
                    }
                    return `<tr class="${cls}">
                        <td>${icon} ${esc(c.nameWorld || c.cid)}</td>
                        <td>${esc(c.account)}</td>
                        <td>${status}</td>
                        <td class="text-end">${givenText}</td>
                    </tr>`;
                }).join('');
            }
            const logEl = document.getElementById('progress-log');
            logEl.innerHTML = log.length
                ? log.slice().reverse().map(e =>
                    `<div><span class="log-time">${esc(fmtClock(e.at, true))}</span>${esc(e.text)}</div>`).join('')
                : '<span class="text-muted">No status lines yet.</span>';
        }

        renderSelection() {
            const selected = this.selectedRows();
            document.getElementById('run-count').textContent = selected.length;
            const need = {tanks: 0, kits: 0};
            for (const r of selected) {
                if (r.supplier) continue; // it tops itself up from its own stock, kept out of the supplier totals
                need.tanks += Math.max(0, r.targetTanks - r.ceruleum);
                need.kits += Math.max(0, r.targetKits - r.repairKits);
            }
            // Supplier stock comes from the server: bag tanks + what FC credits buy (each FC once), and kits
            // including retainers where the Armada plugin reports the supplier.
            const s = this.state.supply || {};
            const lowBag = s.lowBagSuppliers || 0;
            // Suppliers with submarines keep their own target: the server already left their kept kits out
            const hold = {
                bagTanks: s.supplierTanks || 0,
                buyable: s.buyableTanks || 0,
                kits: s.supplierKits || 0,
                keptTanks: s.keptTanks || 0,
                keptKits: s.keptKits || 0,
            };
            const totalTanks = Math.max(0, hold.bagTanks + hold.buyable - hold.keptTanks);
            const kept = hold.keptTanks || hold.keptKits
                ? `; ${fmtNumber(hold.keptTanks)} tanks / ${fmtNumber(hold.keptKits)} kits kept for suppliers' own submarines`
                : '';
            const retainers = !s.suppliers ? ''
                : s.retainersCounted >= s.suppliers ? ' (incl. retainers)'
                : ` (retainers counted for ${fmtNumber(s.retainersCounted || 0)} of ${fmtNumber(s.suppliers)} suppliers)`;
            document.getElementById('supply-line').innerHTML =
                `Needed: <strong>${fmtNumber(need.tanks)}</strong> tanks / <strong>${fmtNumber(need.kits)}</strong> kits` +
                ` — suppliers: <strong>${fmtNumber(totalTanks)}</strong> tanks` +
                ` (${fmtNumber(hold.bagTanks)} held + ${fmtNumber(hold.buyable)} buyable with ` +
                `${fmtNumber(s.fcCredits || 0)} FC credits${hold.keptTanks ? ` − ${fmtNumber(hold.keptTanks)} kept` : ''})` +
                ` / <strong>${fmtNumber(hold.kits)}</strong> kits${esc(retainers)}${esc(kept)}` +
                (lowBag > 0 ? ` � ${fmtNumber(lowBag)} supplier${lowBag === 1 ? ' has' : 's have'} fewer than ` +
                    `${fmtNumber(this.state.settings && this.state.settings.bagWarnSlots !== undefined
                        ? this.state.settings.bagWarnSlots : 10)} free bag slots` : '');
            document.getElementById('supply-warning').classList.toggle(
                'd-none', need.tanks <= totalTanks && need.kits <= hold.kits && lowBag === 0);
            this.renderStatus();
        }

        renderRows() {
            if (!this.state) return;
            const body = document.getElementById('restock-rows');
            const rows = this.state.rows;
            if (rows.length === 0) {
                body.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-4">No characters reported yet. ' +
                    'Workers report their characters when they connect; use Refresh to ask them.</td></tr>';
                this.renderSelection();
                document.getElementById('filter-summary').textContent = '';
                return;
            }
            const accounts = new Map(this.state.accounts.map(a => [a.name, a]));
            const groups = new Map();
            for (const r of rows) {
                if (!this.filter.matches(r)) continue;
                if (!groups.has(r.account)) groups.set(r.account, []);
                groups.get(r.account).push(r);
            }
            const active = Boolean(this.state.job) || this.state.starting;
            let html = '';
            let shown = 0;
            for (const [name, members] of groups) {
                shown += members.length;
                const account = accounts.get(name) || {online: false, external: false};
                const collapsed = this.collapsed.has(name);
                const tickable = members.filter(RestockPage.tickable);
                const ticked = tickable.filter(r => this.isTicked(r)).length;
                const all = tickable.length > 0 && ticked === tickable.length;
                html += `<tr class="restock-group-row ${collapsed ? 'collapsed' : ''}" data-account="${esc(name)}">
                    <td><input class="form-check-input" type="checkbox" data-group="${esc(name)}"
                        ${all ? 'checked' : ''} ${tickable.length === 0 ? 'disabled' : ''}
                        title="Tick or untick every shown character of this account"></td>
                    <td colspan="4"><i class="bi bi-chevron-down me-1"></i><strong>${esc(name)}</strong>
                        <span class="badge ${account.online ? 'bg-success' : 'bg-dark border'} ms-2">
                            ${account.online ? 'online' : 'offline'}</span>
                        ${account.external ? '<span class="badge bg-info text-dark ms-1">friend</span>' : ''}
                        <span class="text-muted small ms-2">${ticked}/${tickable.length} selected</span></td>
                    <td class="text-end" title="Soonest of this account's characters">${fmtDays(account.restockDays)}</td>
                    <td class="text-end">${account.external ? '' : `<button class="btn btn-sm btn-outline-info py-0"
                        data-refresh="${esc(name)}" ${active || !this.state.online.distributor ? 'disabled' : ''}
                        title="Refresh this account"><i class="bi bi-arrow-repeat"></i></button>`}</td>
                </tr>`;
                if (collapsed) continue;
                for (const r of members) html += this.rowHtml(r);
            }
            body.innerHTML = html ||
                '<tr><td colspan="7" class="text-center text-muted py-4">No characters match the filters.</td></tr>';
            for (const box of body.querySelectorAll('input[data-group]')) {
                const name = box.dataset.group;
                const tickable = (groups.get(name) || []).filter(RestockPage.tickable);
                const ticked = tickable.filter(r => this.isTicked(r)).length;
                box.indeterminate = ticked > 0 && ticked < tickable.length;
            }
            document.getElementById('filter-summary').textContent =
                `Showing ${shown} of ${rows.length} characters · ${this.selectedRows().length} selected`;
            this.renderSelection();
        }

        rowHtml(r) {
            const badges = [];
            if (r.supplier) badges.push('<span class="badge bg-warning text-dark">supplier</span>');
            if (r.external) badges.push('<span class="badge bg-info text-dark">friend</span>');
            if (!r.hasSubmarines) badges.push('<span class="badge bg-secondary">no subs</span>');
            if (r.supplier && r.freeSlots !== null && r.freeSlots !== undefined) {
                badges.push(`<span class="text-muted small">${fmtNumber(r.freeSlots)} free</span>`);
            }
            if (r.bagWarning) badges.push('<span class="badge bg-danger" title="Few free bag slots left">bags full</span>');
            if (!r.included && !r.supplier && !r.external) badges.push('<span class="badge bg-dark border">not included</span>');
            const stock = (count, target, level) =>
                `<span class="${levelClass(level)}">${fmtNumber(count)}</span>` +
                `<span class="restock-target"> / ${fmtNumber(target)}</span>`;
            return `<tr>
                <td><input class="form-check-input" type="checkbox" data-cid="${esc(r.cid)}"
                    ${this.isTicked(r) ? 'checked' : ''} ${RestockPage.tickable(r) ? '' : 'disabled title="A supplier without submarines only gives stock"'}></td>
                <td>${esc(r.name)} <span class="text-muted small">@${esc(r.homeWorld)}</span></td>
                <td><span class="badge bg-dark border">${esc(r.region)}</span></td>
                <td class="text-end">${stock(r.ceruleum, r.targetTanks, r.tankLevel)}</td>
                <td class="text-end">${stock(r.repairKits, r.targetKits, r.kitLevel)}</td>
                <td class="text-end">${fmtDays(r.restockDays, r.restockLimit)}</td>
                <td class="text-end">${badges.join(' ')}</td>
            </tr>`;
        }

        // --- Harbormaster ---

        setHarbormaster(hm) {
            this.state.harbormaster = hm;
            // Ages count from when the report came in, so the page keeps them current between reports
            this.hmReceivedAt = Date.now() - (hm ? hm.ageSeconds * 1000 : 0);
            this.renderHarbormaster();
        }

        static fmtSpan(seconds) {
            if (seconds === null || seconds === undefined) return '';
            if (seconds < 90) return `${Math.round(seconds)} s`;
            const minutes = Math.round(seconds / 60);
            if (minutes < 90) return `${minutes} min`;
            const hours = Math.floor(minutes / 60);
            return `${hours} h ${String(minutes % 60).padStart(2, '0')} min`;
        }

        hmElapsed() {
            return Math.max(0, (Date.now() - this.hmReceivedAt) / 1000);
        }

        renderHarbormasterAge() {
            const hm = this.state && this.state.harbormaster;
            const age = document.getElementById('hm-age');
            if (!hm) {
                age.textContent = '';
                return;
            }
            const elapsed = this.hmElapsed();
            age.textContent = `${hm.version ? 'v' + hm.version + ' · ' : ''}heard from ${RestockPage.fmtSpan(elapsed)} ago`;
            age.classList.toggle('text-warning', elapsed > 120);
            age.classList.toggle('text-muted', elapsed <= 120);
            this.renderHarbormasterBadge();
        }

        renderHarbormasterBadge() {
            const hm = this.state.harbormaster;
            const badge = document.getElementById('hm-state');
            if (!hm) {
                badge.className = 'badge bg-secondary';
                badge.textContent = 'No report yet';
            } else if (!hm.online) {
                badge.className = 'badge bg-danger';
                badge.textContent = 'Offline';
            } else if (hm.maintenance && hm.maintenance.state === 'down') {
                badge.className = 'badge bg-danger';
                badge.textContent = 'Maintenance';
            } else if (hm.paused) {
                badge.className = 'badge bg-warning text-dark';
                badge.textContent = hm.pausedForSeconds === null ? 'Paused'
                    : `Paused ${RestockPage.fmtSpan(hm.pausedForSeconds - hm.ageSeconds + this.hmElapsed())}`;
            } else if (hm.restock) {
                badge.className = 'badge bg-info text-dark';
                badge.textContent = 'Restock mode';
            } else {
                badge.className = 'badge bg-success';
                badge.textContent = 'Running';
            }
        }

        renderHarbormaster() {
            const hm = this.state.harbormaster;
            const button = document.getElementById('btn-hm-pause');
            const body = document.getElementById('hm-rows');
            this.renderHarbormasterAge();
            this.renderHarbormasterBadge();
            const maintenance = document.getElementById('hm-maintenance');
            const m = hm && hm.maintenance;
            maintenance.classList.toggle('d-none', !m);
            if (m) {
                maintenance.className = `alert ${m.state === 'down' ? 'alert-danger' : 'alert-warning'} mb-0 py-1 px-3 rounded-0 small`;
                maintenance.textContent = m.state === 'down'
                    ? `${m.text || 'Game maintenance'} (restock runs are skipped)`
                    : m.text || `Maintenance at ${m.at}`;
            }
            if (!hm) {
                button.classList.add('d-none');
                return;
            }
            button.disabled = false;
            button.innerHTML = hm.paused ? '<i class="bi bi-play-fill"></i> Resume' : '<i class="bi bi-pause-fill"></i> Pause';
            button.className = `btn btn-sm ${hm.paused ? 'btn-outline-success' : 'btn-outline-warning'}${hm.online ? '' : ' d-none'}`;

            const stateClass = {running: 'text-success', manual: 'text-info', launcher: 'text-danger',
                                disabled: 'text-muted', on_request: 'text-muted'};
            if (hm.accounts.length === 0) {
                body.innerHTML = '<tr><td colspan="6" class="text-center text-muted py-3">No accounts</td></tr>';
                return;
            }
            body.innerHTML = hm.accounts.map(a => {
                const queued = {launch: 'Launch queued', close: 'Close queued', launching: 'Launching',
                                closing: 'Closing'}[a.queued];
                const client = a.queued ? `${esc(queued || a.queued)}…` : esc(a.client || a.state);
                const recent = a.forceCloseAges.length;
                return `<tr${hm.online ? '' : ' class="opacity-50"'}>
                    <td>${esc(a.account)}</td>
                    <td class="${stateClass[a.state] || ''}">${client}</td>
                    <td>${esc(a.subs || '—')}</td>
                    <td class="text-truncate" style="max-width: 10rem;" title="${esc(a.next)}">${esc(a.next)}</td>
                    <td class="text-end">${a.crashInMinutes === null ? '' : `${a.crashInMinutes} min`}</td>
                    <td class="text-end${recent >= 3 ? ' text-danger fw-semibold' : ''}">${recent || ''}</td>
                </tr>`;
            }).join('');
        }

        async toggleHarbormaster() {
            const hm = this.state.harbormaster;
            if (!hm) return;
            const action = hm.paused ? 'resume' : 'pause';
            if (action === 'pause' && !confirm('Pause Harbormaster? Nothing automatic happens to any client until it is resumed.')) return;
            const button = document.getElementById('btn-hm-pause');
            button.disabled = true;
            const data = await post(`/restock/api/harbormaster/${action}`);
            if (!data.success) {
                button.disabled = false;
                showMessage(this.message, data.message || `Could not ${action} Harbormaster`, 'danger');
            }
            // Harbormaster sends a new report as soon as it pauses or resumes
        }

        renderRuns() {
            const body = document.getElementById('restock-runs');
            const runs = this.state.runs;
            if (runs.length === 0) {
                body.innerHTML = '<tr><td colspan="8" class="text-center text-muted py-4">No runs yet.</td></tr>';
                return;
            }
            body.innerHTML = runs.map(run => {
                const open = this.openRuns.has(run.id);
                const result = run.stopped_reason
                    ? `<span class="badge bg-warning text-dark" title="${esc(run.stopped_reason)}">stopped</span>
                       <span class="small text-muted">${esc(run.stopped_reason)}</span>`
                    : '<span class="badge bg-success">finished</span>';
                let html = `<tr class="restock-run-row" data-run="${run.id}">
                    <td><i class="bi ${open ? 'bi-chevron-down' : 'bi-chevron-right'}"></i></td>
                    <td class="small">${esc(fmtTime(run.ended_at))}</td>
                    <td>${esc(run.kind)}</td>
                    <td class="small">${esc(run.reason)}</td>
                    <td class="text-end">${run.characters}</td>
                    <td class="text-end">${fmtNumber(run.tanks_given)}</td>
                    <td class="text-end">${fmtNumber(run.kits_given)}</td>
                    <td>${result}</td>
                </tr>`;
                if (open) html += `<tr><td></td><td colspan="7">${this.outcomesHtml(run)}</td></tr>`;
                return html;
            }).join('');
        }

        /** One supplier's upkeep outcome as a table row; started: the outcome is in, ended: the job is over. */
        static upkeepRowHtml(o, started, ended) {
            const num = v => (started ? fmtNumber(v) : '�');
            const note = !started ? `<span class="text-muted">${ended ? 'not served' : 'waiting'}</span>`
                : o.note ? `<span class="text-warning">${esc(o.note)}</span>` : '<span class="text-muted">done</span>';
            return `<tr>
                <td>${esc(o.nameWorld || o.cid)}</td>
                <td class="text-end">${num(o.bought)}</td>
                <td class="text-end">${num(o.entrusted)}</td>
                <td class="text-end">${num(o.bagTanks)}</td>
                <td class="text-end">${num(o.retainerTanks)}</td>
                <td class="text-end">${num(o.creditsLeft)}</td>
                <td>${note}</td>
            </tr>`;
        }

        outcomesHtml(run) {
            if (run.outcomes.length === 0) return '<span class="text-muted small">No characters in this report.</span>';
            if (run.kind === 'upkeep') {
                return `<table class="table table-dark table-sm mb-0 small">
                <thead><tr><th>Supplier</th><th class="text-end">Bought</th><th class="text-end">Entrusted</th>
                <th class="text-end">Bags</th><th class="text-end">Retainers</th><th class="text-end">Credits left</th>
                <th>Note</th></tr></thead>
                <tbody>${run.outcomes.map(o => RestockPage.upkeepRowHtml(o, true, true)).join('')}</tbody></table>`;
            }
            const change = (before, after) => {
                const diff = (after || 0) - (before || 0);
                return `${fmtNumber(before)} → ${fmtNumber(after)}` +
                    (diff > 0 ? ` <span class="restock-level-good small">+${fmtNumber(diff)}</span>` : '');
            };
            return `<table class="table table-dark table-sm mb-0 small">
                <thead><tr><th>Character</th><th class="text-end">Tanks</th><th class="text-end">Kits</th><th>Note</th></tr></thead>
                <tbody>${run.outcomes.map(o => `<tr>
                    <td>${esc(o.nameWorld || o.cid)}</td>
                    <td class="text-end">${change(o.tanksBefore, o.tanksAfter)}</td>
                    <td class="text-end">${change(o.kitsBefore, o.kitsAfter)}</td>
                    <td class="text-muted">${esc(o.skipReason || '')}</td>
                </tr>`).join('')}</tbody></table>`;
        }

        // --- events ---

        onTableClick(e) {
            const refresh = e.target.closest('[data-refresh]');
            if (refresh) {
                e.stopPropagation();
                this.refresh([refresh.dataset.refresh]);
                return;
            }
            if (e.target.closest('input')) return;
            const group = e.target.closest('.restock-group-row');
            if (!group) return;
            const name = group.dataset.account;
            if (this.collapsed.has(name)) this.collapsed.delete(name); else this.collapsed.add(name);
            this.renderRows();
        }

        onTableChange(e) {
            const box = e.target;
            if (box.dataset.cid !== undefined) {
                this.ticks.set(box.dataset.cid, box.checked);
            } else if (box.dataset.group !== undefined) {
                for (const r of this.state.rows) {
                    if (r.account === box.dataset.group && RestockPage.tickable(r) && this.filter.matches(r)) {
                        this.ticks.set(r.cid, box.checked);
                    }
                }
            }
            this.renderRows();
        }

        onRunsClick(e) {
            const row = e.target.closest('[data-run]');
            if (!row) return;
            const id = Number(row.dataset.run);
            if (this.openRuns.has(id)) this.openRuns.delete(id); else this.openRuns.add(id);
            this.renderRuns();
        }

        async run() {
            const selected = this.selectedRows();
            if (selected.length === 0) return;
            const external = [...new Set(selected.filter(r => r.external).map(r => r.account))];
            let question = `Restock ${selected.length} character${selected.length === 1 ? '' : 's'} now?`;
            if (external.length) question += `\n\nIncludes friend accounts: ${external.join(', ')}.`;
            if (!this.state.online.distributor) question += "\n\nThe distributor is offline: Armada will ask the launcher to start it first.";
            if (!confirm(question)) return;
            document.getElementById('btn-run').disabled = true;
            const data = await post('/restock/api/run', {cids: selected.map(r => r.cid), include_external: external});
            showMessage(this.message, data.message || (data.success ? 'Run started' : 'Could not start'),
                data.success ? 'success' : 'danger');
            this.load();
        }

        async upkeep() {
            if (!confirm('Upkeep every supplier now?\n\nThe distributor buys ceruleum tanks into the suppliers\' ' +
                'retainers and keeps their bag stacks.')) return;
            document.getElementById('btn-upkeep').disabled = true;
            const data = await post('/restock/api/upkeep', {});
            showMessage(this.message, data.message || (data.success ? 'Upkeep started' : 'Could not start upkeep'),
                data.success ? 'success' : 'danger');
            this.load();
        }

        async refresh(accounts) {
            const data = await post('/restock/api/refresh', accounts ? {accounts} : {});
            showMessage(this.message, data.message || (data.success ? 'Refresh started' : 'Could not refresh'),
                data.success ? 'success' : 'danger');
            this.load();
        }

        async abort() {
            if (!confirm('Abort the current run?')) return;
            const data = await post('/restock/api/abort');
            showMessage(this.message, data.message || 'Abort requested', data.success ? 'warning' : 'danger');
            this.load();
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        if (document.getElementById('restock-table')) window.restockPage = new RestockPage();
    });
})();
