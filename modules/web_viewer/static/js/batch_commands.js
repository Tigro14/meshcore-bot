(() => {
    const byId = (id) => document.getElementById(id);
    const panel = byId('batch-panel');
    const api = panel.dataset.api;
    const maxTargets = Number(panel.dataset.maxTargets);
    const form = byId('batch-form');
    const commands = byId('batch-commands');
    const pilot = byId('batch-pilot');
    const search = byId('batch-search');
    const targetList = byId('batch-targets');
    const history = byId('batch-history');
    const start = byId('batch-start');
    const next = byId('batch-continue');
    const stop = byId('batch-stop');
    const error = byId('batch-error');
    const resultFilter = byId('batch-results-filter');
    const nextRun = byId('batch-next-run');
    const currentRun = byId('batch-current');
    let current = null;
    let timer;
    let pollVersion = 0;
    let posting = false;
    let running = false;
    let action = null;
    let activeId = null;
    let resultGroups = [];
    let renderedResult = '';
    let countdown = null;
    let stopping = false;

    const labels = {
        preparing_target: 'Preparing repeater',
        checking_access: 'Checking access',
        access_confirmed: 'Admin access confirmed',
        access_unconfirmed: 'Admin access unconfirmed',
        access_denied: 'Admin access denied',
        refreshing_route: 'Refreshing return path',
        sending: 'Sending',
        waiting_cli: 'Waiting for CLI reply',
        checking: 'Checking readback',
        accepted: 'Reply received',
        verified: 'Verified',
        already_absent: 'Region already absent',
        rejected: 'Rejected by repeater',
        not_sent: 'Not sent',
        sent_no_reply: 'Radio accepted · no reply expected',
        send_unconfirmed: 'Transmission unconfirmed',
        no_reply: 'No reply',
        mismatch: 'Readback did not match',
        check_not_sent: 'Readback not sent',
        check_rejected: 'Readback rejected',
        check_access_denied: 'Readback admin access denied',
        check_no_reply: 'No readback reply',
        check_sent_no_reply: 'Readback command sends no reply',
        check_send_unconfirmed: 'Readback transmission unconfirmed',
    };
    const routeRefreshLabels = {
        access_confirmed: 'Return path refreshed',
        access_unconfirmed: 'Return path refresh unconfirmed',
        access_denied: 'Admin access denied during return path refresh',
        not_sent: 'Return path refresh not sent',
        send_unconfirmed: 'Return path refresh transmission unconfirmed',
        cli_reply_received: 'CLI reply received during return path refresh',
    };
    const success = new Set(['accepted', 'verified', 'already_absent', 'sent_no_reply']);
    const working = new Set(['preparing_target', 'checking_access', 'access_confirmed', 'sending', 'waiting_cli', 'checking', 'refreshing_route']);

    function showError(message) {
        error.textContent = message;
        error.classList.toggle('d-none', !message);
    }

    const selected = () => [...(targetList?.querySelectorAll('input:checked') || [])];
    const targetRows = () => [...(targetList?.children || [])];

    function updateStart() {
        const size = selected().length;
        const count = commands.value.split('\n').filter((line) => line.trim()).length;
        const label = (n, word) => n + ' ' + word + (n === 1 ? '' : 's');
        start.disabled = posting || running || Boolean(activeId) || !size || size > maxTargets || !count;
        next.disabled = posting || running || Boolean(activeId);
        start.textContent = pilot?.value ? 'Run pilot' : 'Run batch';
        byId('batch-scope').textContent = label(count, 'command') + ' · ' + label(size, 'repeater');
        byId('batch-command-count').textContent = count ? label(count, 'command') : '';
        currentRun.classList.toggle('d-none', !activeId || current === activeId);
        byId('batch-new').classList.toggle('d-none', !current);
    }

    function updateFilters() {
        if (!targetList) return;
        const query = search.value.trim().toLowerCase();
        const hours = Number(byId('batch-recency').value);
        const cutoff = Date.now() / 1000 - hours * 3600;
        const favoritesOnly = byId('batch-favorites-only').checked;
        const selectedOnly = byId('batch-selected-only').checked;
        let visible = 0;
        for (const row of targetRows()) {
            const heard = Number(row.dataset.lastHeard);
            const input = row.querySelector('input');
            const match = (!selectedOnly || input.checked)
                && (!favoritesOnly || row.dataset.favorite === 'true')
                && (!hours || (heard > 0 && heard >= cutoff))
                && row.textContent.toLowerCase().includes(query);
            row.classList.toggle('d-none', !match);
            if (match) visible += 1;
        }
        byId('batch-no-match').classList.toggle('d-none', visible > 0);
        byId('batch-select-visible').disabled = !visible || selectedOnly;
        byId('batch-clear').disabled = !selected().length;
    }

    function updatePilot() {
        const previous = pilot.value;
        const selection = selected();
        pilot.replaceChildren(new Option('No pilot', ''));
        for (const input of selection) {
            pilot.add(new Option(input.parentElement.querySelector('[data-target-name]').textContent.trim(), input.value));
        }
        pilot.value = selection.some((input) => input.value === previous) ? previous : '';
        byId('batch-count').textContent = selection.length + ' selected';
        updateFilters();
        updateStart();
    }

    targetList?.addEventListener('change', updatePilot);
    pilot?.addEventListener('change', updateStart);
    search?.addEventListener('input', updateFilters);
    byId('batch-recency')?.addEventListener('change', updateFilters);
    byId('batch-favorites-only')?.addEventListener('change', updateFilters);
    byId('batch-selected-only')?.addEventListener('change', updateFilters);
    commands.addEventListener('input', updateStart);
    resultFilter.addEventListener('change', showResults);
    byId('batch-new').addEventListener('click', () => {
        open(null);
        commands.focus();
    });
    currentRun.addEventListener('click', () => open(activeId));
    nextRun.addEventListener('click', () => open(nextRun.dataset.job));

    const relativeTime = new Intl.RelativeTimeFormat('en', { numeric: 'always', style: 'short' });
    const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: 'short', timeStyle: 'short' });
    for (const row of targetRows()) {
        const heard = Number(row.dataset.lastHeard);
        if (!heard) continue;
        const age = Math.max(0, Date.now() / 1000 - heard);
        const unit = age >= 86400 ? 'day' : age >= 3600 ? 'hour' : 'minute';
        const seconds = { day: 86400, hour: 3600, minute: 60 }[unit];
        const time = row.querySelector('[data-heard]');
        time.textContent = age < 60 ? 'Just now' : relativeTime.format(-Math.floor(age / seconds), unit);
        time.title = dateTime.format(heard * 1000);
    }

    byId('batch-select-visible')?.addEventListener('click', () => {
        const extra = targetRows().filter((row) => !row.classList.contains('d-none'))
            .map((row) => row.querySelector('input')).filter((input) => !input.checked);
        if (selected().length + extra.length > maxTargets) {
            showError('Filter the list to select at most ' + maxTargets + ' repeaters.');
            return;
        }
        for (const input of extra) input.checked = true;
        showError('');
        updatePilot();
    });
    byId('batch-clear')?.addEventListener('click', () => {
        for (const input of selected()) input.checked = false;
        byId('batch-selected-only').checked = false;
        showError('');
        updatePilot();
    });

    byId('batch-check-add').addEventListener('click', () => {
        const row = byId('batch-check-template').content.firstElementChild.cloneNode(true);
        row.querySelector('button').addEventListener('click', () => row.remove());
        byId('batch-checks').append(row);
        row.querySelector('input').focus();
    });

    async function request(url = api, body) {
        const options = { cache: 'no-store', headers: { 'X-Requested-With': 'XMLHttpRequest' } };
        if (body !== undefined) {
            options.method = 'POST';
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify(body);
        }
        const response = await fetch(url, options);
        if ([401, 403].includes(response.status)) throw new Error('Admin sign-in required or expired.');
        if (!response.headers.get('Content-Type')?.includes('application/json')) {
            throw new Error('Batch Commands is temporarily unavailable.');
        }
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'Batch request failed.');
        return data;
    }

    async function refreshHistory() {
        const data = await request();
        history.replaceChildren(new Option('Recent runs', ''));
        for (const job of data.jobs) {
            const phase = job.phase === 'pilot' ? 'Pilot' : 'Batch';
            const date = Date.parse(job.created_at.replace(' ', 'T') + 'Z');
            history.add(new Option(`#${job.id} · ${phase} · ${Number.isFinite(date) ? dateTime.format(date) : job.created_at}`, job.id));
        }
        history.value = current || '';
        const active = data.jobs.find((job) => ['pending', 'processing'].includes(job.status));
        activeId = active?.id || null;
        updateStart();
        return active?.id;
    }

    function updateCountdown() {
        if (!countdown) return;
        const { element, deadline, attempt, attempts, seconds } = countdown;
        const left = Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
        element.textContent = attempt
            ? `Attempt ${attempt}/${attempts} · ${left} s left of ${Math.ceil(seconds)} s`
            : `Restart wait · ${left} s left`;
    }

    setInterval(updateCountdown, 250);

    function displaySkipped(entries) {
        const rows = byId('batch-skipped-rows');
        rows.replaceChildren();
        for (const entry of entries) {
            const row = rows.insertRow();
            row.insertCell().textContent = entry.target;
            row.insertCell().textContent = entry.line ? `Command ${entry.line}` : 'Admin access';
            const reason = row.insertCell();
            reason.textContent = entry.reason || labels[entry.status] || entry.status;
            reason.className = 'text-break';
        }
        byId('batch-skipped').classList.toggle('d-none', !entries.length);
    }

    function groupRepeaters(job) {
        const groups = new Map(job.repeaters.map(({ key, name }) => [key, { key, name, rows: new Map() }]));
        const rows = job.result.rows || [];
        const activeKey = job.status === 'processing' && job.result.state === 'running' ? rows.at(-1)?.target_key : null;
        for (const row of rows) {
            const group = groups.get(row.target_key);
            if (!group) continue;
            group.rows.set(row.line, row);
            group.last = row;
        }
        for (const entry of job.result.skipped || []) {
            const group = groups.get(entry.target_key) || { key: entry.target_key, name: entry.target, rows: new Map() };
            group.skipped = entry;
            groups.set(group.key, group);
        }
        for (const group of groups.values()) {
            const last = group.last;
            if (group.skipped) group.state = 'skipped';
            else if (last?.line === job.step_count && success.has(last.status)
                && !(last.status === 'sent_no_reply' && last.readback)) group.state = 'done';
            else if (!last) group.state = running || job.result.state === 'paused' ? 'queued' : 'unprocessed';
            else if (working.has(last.status) || success.has(last.status)) {
                group.state = group.key === activeKey ? 'working' : 'incomplete';
            }
            else group.state = 'failed';
        }
        return [...groups.values()];
    }

    function textNode(tag, text, css) {
        const element = document.createElement(tag);
        element.textContent = text;
        if (css) element.className = css;
        return element;
    }

    function hasIssue(group) {
        return group.state === 'skipped' || group.state === 'failed';
    }

    function sentWithoutReply(group) {
        return [...group.rows.values()].some((row) => row.status === 'sent_no_reply');
    }

    function showResults() {
        const filter = resultFilter.value;
        const groups = resultGroups.filter((group) => {
            if (filter === 'issues') return hasIssue(group);
            if (filter === 'done') return group.state === 'done';
            if (filter === 'todo') return !hasIssue(group) && group.state !== 'done';
            return true;
        });
        displayRepeaters(groups);
    }

    function displayRepeaters(groups) {
        const list = byId('batch-rows');
        const expanded = new Set([...list.querySelectorAll('details[open]')].map((row) => row.dataset.key));
        const focused = list.contains(document.activeElement) ? document.activeElement.dataset.key : null;
        let restoreFocus;
        const groupLabels = {
            skipped: ['Skipped', 'text-warning-emphasis'],
            done: ['Completed', 'text-success'],
            queued: ['Pending', 'text-muted'],
            unprocessed: ['Not run', 'text-muted'],
            working: ['In progress', 'text-primary'],
            incomplete: ['Incomplete', 'text-warning-emphasis'],
            failed: ['Failed', 'text-danger'],
        };
        const nodes = groups.map((group) => {
            const detail = document.createElement('details');
            detail.className = 'list-group-item batch-result py-2';
            detail.dataset.key = group.key;
            detail.open = expanded.has(group.key);
            const summary = textNode('summary', '', 'text-break');
            summary.dataset.key = group.key;
            const [label, color] = group.state === 'done' && sentWithoutReply(group)
                ? ['Sent · no reply expected', 'text-muted'] : groupLabels[group.state];
            summary.append(textNode('span', group.name, 'fw-semibold'));
            summary.append(textNode('span', label, 'ms-2 small fw-semibold ' + color));
            const failure = group.skipped || (group.state === 'failed' ? group.last : null);
            if (failure) {
                const step = failure.line ? `Command ${failure.line} · ` : '';
                summary.append(textNode('span', step + (labels[failure.status] || failure.status), 'ms-2 small text-muted'));
            } else if (group.state === 'done') {
                const verified = [...group.rows.values()].filter((row) => row.status === 'verified').length;
                if (verified) summary.append(textNode('span', verified + ' verified', 'ms-2 small text-muted'));
            }
            detail.append(summary);
            if (focused === group.key) restoreFocus = summary;

            const steps = document.createElement('div');
            steps.className = 'mt-2 ps-3';
            if (!group.rows.size) {
                const note = group.skipped?.reason || 'No command results yet.';
                steps.append(textNode('p', note, 'text-muted small mb-1'));
            }
            for (const entry of [...group.rows.values()].sort((a, b) => a.line - b.line)) {
                const section = document.createElement('div');
                section.className = 'border-top py-2';
                const line = entry.line ? entry.line + '. ' + (entry.command || '') : 'Admin access';
                section.append(textNode('span', line, 'font-monospace small text-break'));
                section.append(textNode('span', labels[entry.status] || entry.status, 'ms-2 small text-muted'));
                const message = [
                    entry.reply, entry.readback && ('> ' + entry.readback),
                    entry.expected && ('Expected: ' + entry.expected), entry.check_reply,
                ].filter(Boolean).join('\n');
                if (entry.route_refresh && routeRefreshLabels[entry.route_refresh]) {
                    section.append(textNode('div', routeRefreshLabels[entry.route_refresh], 'small text-muted'));
                }
                if (message) {
                    const reply = textNode('pre', message, 'batch-step-reply small mt-1 mb-0');
                    section.append(reply);
                }
                steps.append(section);
            }
            detail.append(steps);
            return detail;
        });
        list.replaceChildren(...(nodes.length ? nodes : [textNode('p', 'No repeaters match this filter.', 'small text-muted px-3 py-2 mb-0')]));
        restoreFocus?.focus({ preventScroll: true });
    }

    function display(job) {
        running = ['pending', 'processing'].includes(job.status);
        const phase = job.phase === 'pilot' ? 'Pilot' : 'Batch';
        const states = {
            pending: 'Queued',
            processing: 'Running',
            interrupted: 'Interrupted',
            failed: 'Failed',
            pilot_passed: 'Pilot complete',
            paused: 'Paused',
            stopped: 'Stopped',
            stopping: 'Stopping…',
            finished: 'Finished',
            finished_with_skips: 'Finished with skipped repeaters',
        };
        stopping = running && Boolean(job.stop_requested || stopping);
        const state = stopping ? 'stopping' : (job.status === 'completed' ? job.result.state : job.status);
        stop.classList.toggle('d-none', !running);
        stop.disabled = stopping;
        stop.textContent = stopping ? 'Stopping…' : 'Stop';
        byId('batch-status').textContent = `${phase} #${job.id} · ${states[state] || state}`;
        if (job.error) showError(job.error);
        action = job.continuation;
        const skipped = job.result.skipped || [];
        const actions = {
            skip: 'Skip this repeater and continue',
            run: 'Run remaining repeaters',
            retry: 'Retry failed repeaters (' + skipped.length + ')',
            resume: 'Resume batch',
        };
        byId('batch-actions').classList.toggle('d-none', !action && !job.next_job);
        next.classList.toggle('d-none', !action);
        next.textContent = actions[action] || '';
        nextRun.classList.toggle('d-none', !job.next_job);
        nextRun.dataset.job = job.next_job || '';
        nextRun.textContent = job.next_job ? `Open run #${job.next_job}` : '';
        const note = byId('batch-action-note');
        const notes = {
            retry: 'Runs the original commands again on these repeaters.',
            resume: job.resume && `Starts at ${job.resume.target} · Command ${job.resume.line}. An unconfirmed command may be sent again.`,
        };
        note.textContent = notes[action] || '';
        note.classList.toggle('d-none', !note.textContent);

        const groups = groupRepeaters(job);
        const completed = groups.filter(({ state }) => state === 'done').length;
        const issues = groups.filter(hasIssue).length;
        const processed = completed + issues;
        const active = groups.find(({ state }) => state === 'working');
        byId('batch-summary').classList.remove('d-none');
        byId('batch-progress-body').classList.remove('d-none');
        byId('batch-processed').textContent = processed + ' / ' + groups.length;
        byId('batch-completed').textContent = completed;
        const sentOnly = groups.filter((group) => group.state === 'done' && sentWithoutReply(group)).length;
        const sentNote = byId('batch-sent-only');
        sentNote.textContent = `${sentOnly} with no reply expected`;
        sentNote.classList.toggle('d-none', !sentOnly);
        byId('batch-issues').textContent = issues;
        byId('batch-issues').classList.toggle('text-warning-emphasis', issues > 0);
        const pct = groups.length ? Math.round(processed / groups.length * 100) : 0;
        const bar = byId('batch-progress-bar');
        bar.style.width = pct + '%';
        bar.setAttribute('aria-valuenow', pct);
        const activeLine = byId('batch-active');
        activeLine.classList.toggle('d-none', !running && !active);
        activeLine.replaceChildren();
        countdown = null;
        if (stopping) {
            activeLine.append(textNode('span', 'Waiting for the radio to stop sending.', 'small text-muted'));
        } else if (active) {
            const last = active.last;
            const step = last.line ? 'Command ' + last.line + ' / ' + job.step_count : 'Admin access';
            activeLine.append(textNode('strong', active.name + ' · ' + step, 'd-block text-break'));
            const statusLine = textNode('div', labels[last.status] || last.status, 'small text-muted');
            if (last.route) statusLine.append(textNode('span', ' · ' + (last.route === 'flood' ? 'Flood' : 'Direct')));
            activeLine.append(statusLine);
            if (Number.isFinite(last.wait_until) && Number.isFinite(job.server_time)) {
                const element = textNode('span', '', 'ms-2 text-muted text-nowrap');
                statusLine.append(element);
                countdown = {
                    element,
                    deadline: performance.now() + (last.wait_until - job.server_time) * 1000,
                    attempt: last.attempt, attempts: last.attempts, seconds: last.wait_seconds,
                };
            }
        } else if (running) {
            activeLine.append(textNode('span', job.status === 'pending' ? 'Waiting for the radio.' : 'Preparing the next repeater…', 'small text-muted'));
        }

        byId('batch-log').classList.toggle('d-none', !groups.length);
        const resultKey = JSON.stringify([job.status, job.result]);
        if (renderedResult !== resultKey) {
            renderedResult = resultKey;
            resultGroups = groups;
            showResults();
            displaySkipped(skipped);
        }
        updateCountdown();
        updateStart();
    }

    async function poll(id) {
        clearTimeout(timer);
        if (!id) return;
        const version = ++pollVersion;
        try {
            const job = await request(`${api}/${id}`);
            if (current !== id || version !== pollVersion) return;
            display(job);
            if (!running) await refreshHistory();
        } catch (err) {
            if (current === id && version === pollVersion) showError(err.message);
        }
        if (current === id && version === pollVersion && running) timer = setTimeout(() => poll(id), 2000);
    }

    function open(id) {
        clearTimeout(timer);
        pollVersion += 1;
        current = id ? Number(id) : null;
        running = Boolean(current);
        action = null;
        countdown = null;
        stopping = false;
        stop.classList.add('d-none');
        for (const id of ['batch-summary', 'batch-progress-body', 'batch-log', 'batch-skipped', 'batch-actions']) {
            byId(id).classList.add('d-none');
        }
        renderedResult = '';
        resultGroups = [];
        resultFilter.value = 'all';
        byId('batch-rows').replaceChildren();
        byId('batch-setup').classList.toggle('d-none', Boolean(current));
        byId('batch-run').classList.toggle('d-none', !current);
        history.value = current || '';
        showError('');
        updateStart();
        if (current) {
            byId('batch-status').textContent = 'Loading run…';
            poll(current);
        }
    }

    async function submit(url, data) {
        if (posting) return;
        posting = true;
        updateStart();
        showError('');
        try {
            const queued = await request(url, data);
            open(queued.id);
            await refreshHistory();
        } catch (err) {
            showError(err.message);
        } finally {
            posting = false;
            updateStart();
        }
    }

    form.addEventListener('invalid', (event) => {
        const section = event.target.closest('details');
        if (section) section.open = true;
    }, true);

    form.addEventListener('submit', (event) => {
        event.preventDefault();
        if (start.disabled) return;
        const checks = [...document.querySelectorAll('.batch-check')].map((row) => {
            const [line, command, expected] = row.querySelectorAll('input');
            return { line: Number(line.value), command: command.value, expected: expected.value };
        });
        submit(api, {
            targets: selected().map((input) => input.value),
            pilot: pilot?.value || null,
            commands: commands.value,
            cli_attempts: Number(byId('batch-cli-attempts').value),
            skip_on_error: byId('batch-skip-on-error').checked,
            checks,
        });
    });

    stop.addEventListener('click', async () => {
        if (!current || !running || stopping) return;
        const id = current;
        stopping = true;
        countdown = null;
        stop.disabled = true;
        stop.textContent = 'Stopping…';
        byId('batch-active').classList.add('d-none');
        try {
            await request(`${api}/${id}/stop`, {});
        } catch (err) {
            if (current === id) {
                stopping = false;
                showError(err.message);
            }
        }
        if (current === id) poll(id);
    });
    next.addEventListener('click', () => {
        if (current && action) submit(`${api}/${current}/continue`, { action });
    });
    history.addEventListener('change', () => open(history.value));
    updateFilters();
    updateStart();
    refreshHistory().then((active) => {
        if (active && !current) open(active);
    }).catch((err) => showError(err.message));
})();
