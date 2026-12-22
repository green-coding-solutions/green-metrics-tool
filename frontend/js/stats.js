"use strict";
// Intentionally defined here and not in metric-boxes.js, although <co2-tangible> is part of the shared <phase-metrics> markup.
// The CO2 values are only calculated for single runs (see calculateCO2 in phase-stats.js). On compare.html the tag thus
// stays an unknown element and renders nothing. Moving this definition would show an empty CO2 box on compare.html.
class CO2Tangible extends HTMLElement {
   connectedCallback() {
        this.innerHTML = `
                <div class="ui blue icon message">
                    <i class="question circle icon"></i>
                    <div class="content">
                        <div class="header">
                            How much is this value of CO2 to something tangible?
                        </div>
                        <p>CO2 of software per run is relatively small. The values get big though cause software is repeatedly run.<br>Therefore the following numbers reflect the CO2 value of the software as if it was run for 1,000 times a day over the course of a year (365 days).</p>
                        <p>Source of CO2 to Tree etc. conversion: <a href="https://www.epa.gov/energy/greenhouse-gas-equivalencies-calculator">EPA</a></p>
                    </div>
                </div>
                <div class="ui five cards stackable">
                    <div class="card">
                        <div class="content">
                            <div class="ui header">Trees</div>
                            <div class="ui small statistic">
                                <div class="value">
                                    <i class="tree icon"></i> <span class="co2-trees">-</span>
                                </div>
                            </div>
                        </div>
                    </div>
                    <div class="card">
                        <div class="content">
                            <div class="ui header">Distance driven</div>
                            <div class="ui small statistic">
                                <div class="value">
                                    <i class="truck pickup icon"></i> <span class="co2-distance-driven">-</span>
                                </div>
                            </div>
                            <div class="ui bottom right attached label distance-units">in miles by car</div>
                        </div>
                    </div>
                    <div class="card">
                        <div class="content">
                            <div class="ui header">Gasoline</div>
                            <div class="ui small statistic">
                                <div class="value">
                                    <i class="gas pump icon"></i> <span class="co2-gasoline">-</span>
                                </div>
                            </div>
                            <div class="ui bottom right attached label gasoline-units">in gallons</div>
                        </div>
                    </div>
                    <div class="card">
                        <div class="content">
                            <div class="ui header">Flights</div>
                            <div class="ui small statistic">
                                <div class="value">
                                    <i class="plane departure icon"></i> <span class="co2-flights">-</span>
                                </div>
                            </div>
                            <div class="ui bottom right attached label">Berlin &raquo; NYC</div>
                        </div>
                    </div>
                    <div class="ui card">
                        <div class="ui content">
                            <div class="ui header">co2 budget / day</div>
                            <div class="ui small statistic">
                                <div class="value">
                                    <i class="user icon"></i> <span class="co2-budget-utilization"> - %</span>
                                </div>
                            </div>
                            <div class="ui bottom right attached label">for CPU + Memory + Network</div>
                        </div>
                    </div>
                </div><!-- end ui five cards stackable -->`;
    }
}

customElements.define('co2-tangible', CO2Tangible);

const getElephantServiceUrl = () => {
    return typeof ELEPHANT_URL === 'string' ? ELEPHANT_URL.trim() : ''
};

const setAndShowAnalyticsLinks = (run_id, run_data) => {

    if (getElephantServiceUrl() !== '') {
        document.querySelector('#analytics-simulation-link').href = `simulation.html?id=${encodeURIComponent(run_id)}`;
        document.querySelector('#analytics-simulation-yearly-link').href = `simulation-yearly.html?id=${encodeURIComponent(run_id)}`;
    } else {
        document.querySelector('a[data-tab="analytics-simulation"]').classList.add('hidden');
    }

    const timelineLink = document.querySelector('#analytics-timeline-link');

    const timelineParams = new URLSearchParams();
    if (run_data.uri) timelineParams.set('uri', run_data.uri);
    if (run_data.branch) timelineParams.set('branch', run_data.branch);
    if (run_data.filename) timelineParams.set('filename', run_data.filename);
    if (run_data.machine_id != null) timelineParams.set('machine_id', String(run_data.machine_id));
    // same format as runs.js: timeline.html only parses usage_scenario_variables[KEY]=value or the literal 'false'
    if (run_data.usage_scenario_variables && Object.keys(run_data.usage_scenario_variables).length > 0) {
        Object.entries(run_data.usage_scenario_variables).forEach(([key, value]) => {
            timelineParams.append(`usage_scenario_variables[${key}]`, String(value));
        });
    } else {
        timelineParams.set('usage_scenario_variables', 'false');
    }

    if (timelineParams.get('uri')) {
        timelineLink.href = `timeline.html?${timelineParams.toString()}`;
        timelineLink.classList.remove('disabled');
        return;
    }

    timelineLink.removeAttribute('href');
    timelineLink.classList.add('disabled');
};

const loadRunLogs = async (run_id) => {
    const logsElement = document.querySelector("#logs");
    const loadLogsButton = document.querySelector("#load-logs");
    loadLogsButton.classList.add('loading', 'disabled');

    let logsData = null;
    try {
        logsData = (await makeAPICall('/v1/logs/' + run_id)).data;
    } catch (err) {
        if (err instanceof APIHTTPError && err.status === 204) {
            // Display simple message indicating no output was produced
            logsElement.innerHTML = '<pre>Run did not produce any logs to be captured</pre>';
        } else {
            showNotification('Could not get logs from API', err);
            loadLogsButton.classList.remove('loading', 'disabled');
        }
        return;
    }

    if (typeof logsData === 'object') {
        // Handle JSON structure logs
        // Check first if any logs have type 'legacy' - if so, render as simple text instead of structured interface
        const hasLegacyLogs = Object.values(logsData).some(containerLogs =>
            Array.isArray(containerLogs) && containerLogs.some(log => log.type === 'legacy')
        );
        if (!hasLegacyLogs) {
            renderLogsInterface(logsData);
        } else {
            renderLegacyLogsFromJson(logsData);
        }
    } else {
        // Handle legacy plain text logs (pre-JSON structure)
        displayLegacyLogs(logsData);
    }
};

const shellQuote = (value) => `'${String(value).replaceAll("'", "'\\''")}'`;

// Defaults of the runner.py switches, keyed by their runner_arguments name. A switch is only put
// into the CLI command when the run deviated from its default.
// Kept in sync with runner.py by tests/frontend/test_stats_cli_command.py
const CLI_ARGUMENT_DEFAULTS = {
    skip_unsafe: false,
    allow_unsafe: false,
    docker_prune: false,
    full_docker_prune: false,
    dev_no_system_checks: false,
    dev_flow_timetravel: false,
    dev_no_metrics: false,
    dev_no_sleeps: false,
    dev_no_phase_stats: false,
    dev_cache_build: false,
    dev_no_save: false,
    dev_stream_outputs: false,
    dev_cache_repos: false,
    dev_no_container_dependency_collection: false,
    dev_no_resource_limits: false,
    measurement_system_check_threshold: 3,
    measurement_pre_test_sleep: 5,
    measurement_idle_duration: 60,
    measurement_baseline_duration: 60,
    measurement_post_test_sleep: 5,
    measurement_phase_transition_time: 1,
    measurement_wait_time_dependencies: 60,
    measurement_flow_process_duration: 86400,
    measurement_total_duration: 86400,
};

const toCliSwitch = (key) => `--${key.replaceAll('_', '-')}`;

const buildCliCommand = (run_data) => {
    const args = run_data.runner_arguments || {};
    const parts = ['python3 runner.py'];

    parts.push(`--uri ${shellQuote(run_data.uri)}`);

    // runner.py rejects --branch / --commit-hash for local folders. Only remote repositories can be checked out
    if (args.uri_type === 'URL') {
        if (args.commit_hash) {
            parts.push(`--commit-hash ${shellQuote(args.commit_hash)}`);
            // run_data.branch is "(HEAD detached at ...)" for pinned commits, so only the requested branch is usable
            if (args.branch) parts.push(`--branch ${shellQuote(args.branch)}`);
        } else {
            const branch = args.branch || run_data.branch;
            if (branch) parts.push(`--branch ${shellQuote(branch)}`);
        }
    }

    const filenames = Array.isArray(args.filename) ? args.filename : [run_data.filename];
    filenames.filter(Boolean).forEach(f => parts.push(`--filename ${shellQuote(f)}`));

    parts.push(`--name ${shellQuote(`${run_data.name} (cli re-run)`)}`);

    Object.entries(run_data.usage_scenario_variables || {}).forEach(([key, value]) => {
        // encrypted secrets cannot be decrypted on another installation. User must fill them in
        const cli_value = isSecretUsageScenarioVariable(key) ? '<PLEASE_FILL_IN_SECRET>' : value;
        parts.push(`--variable ${shellQuote(`${key}=${cli_value}`)}`);
    });

    (args.category_ids || []).forEach(id => parts.push(`--category ${shellQuote(id)}`));

    Object.entries(CLI_ARGUMENT_DEFAULTS).forEach(([key, default_value]) => {
        const value = args[key];
        if (value == null || value === default_value) return;

        if (key === 'dev_no_system_checks') {
            // can be True / 'ALL' (all checks), a comma-separated string or a list of check names
            if (value === true || value === 'ALL') {
                parts.push(toCliSwitch(key));
            } else if (Array.isArray(value) && value.length > 0) {
                parts.push(`${toCliSwitch(key)} ${shellQuote(value.join(','))}`);
            } else if (typeof value === 'string' && value !== '') {
                parts.push(`${toCliSwitch(key)} ${shellQuote(value)}`);
            }
        } else if (typeof default_value === 'boolean') {
            if (value === true) parts.push(toCliSwitch(key));
        } else {
            parts.push(`${toCliSwitch(key)} ${shellQuote(value)}`);
        }
    });

    return parts.join(' ');
};

const fetchAndFillRunData = async (run_id) => {

    let run = null;

    try {
        run = await makeAPICall('/v2/run/' + run_id)
    } catch (err) {
        showNotification('Could not get run data from API', err);
        return
    }

    const run_data = run.data
    const run_data_accordion_node = document.querySelector('#run-data-accordion');

    setAndShowAnalyticsLinks(run_id, run_data);

    for (const item in run_data) {
        if (item == 'machine_id') {
            run_data_accordion_node.insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(item)}</strong></td><td>${escapeString(run_data[item])} (${escapeString(GMT_MACHINES[run_data[item]] || run_data[item])})</td></tr>`);
        } else if (item == 'runner_arguments') {
            fillRunTab('#runner-arguments', run_data[item]); // recurse
        } else if (item == 'machine_specs') {
            fillRunTab('#machine-specs', run_data[item]); // recurse
        } else if(item == 'usage_scenario') {
            // we would really like to highlight here what was replaced, but since the replace mechanism is so powerful that even the !include command could be modified we can only replace after the file was merged. Thus it is not possible to know after what the replacements are
            document.querySelector("#usage-scenario").textContent = json2yaml(run_data[item]);
        } else if(item == 'usage_scenario_variables') {
            if (Object.keys(run_data[item]).length > 0) {
                const container = document.querySelector("#usage-scenario-variables ul");
                for (const key in run_data[item]) {
                    container.insertAdjacentHTML('beforeend', `<li><span class="ui label">${escapeString(key)}=${escapeString(displayUsageScenarioVariableValue(key, run_data[item][key]))}</span></li>`)
                }
            } else {
                document.querySelector("#usage-scenario-variables").insertAdjacentHTML('beforeend', `N/A`)
            }
        } else if(item == 'container_dependencies') {
             // skip. Is used in 'containers'
        } else if(item == 'containers') {
            if (run_data[item] == null) continue; // can be null
            const containers_node = document.querySelector('#containers');
            for (const ctr_name in run_data[item]) {
                containers_node.insertAdjacentHTML('beforeend', `
                    <div id="container-${escapeString(ctr_name)}" class="ui segment">
                        <h3>${escapeString(ctr_name)}</h3>
                        <p>CPUS: ${escapeString(run_data[item][ctr_name].cpus)}</p>
                        <p>CPUSet: ${escapeString(run_data[item][ctr_name].cpuset)}</p>
                        <p>Memory Limit: ${escapeString(run_data[item][ctr_name].mem_limit)} (${Math.round(run_data[item][ctr_name].mem_limit/1024**2)} MB)</p>
                        <p>Memory Swap: ${escapeString(run_data[item][ctr_name].memory_swap)} (${Math.round(run_data[item][ctr_name].memory_swap/1024**2)} MB)</p>
                        <p>Memory Swappiness: ${escapeString(run_data[item][ctr_name].memory_swappiness)}</p>
                        <p>OOM Score Adj.: ${escapeString(run_data[item][ctr_name].oom_score_adj)}</p>
                        <p>Image: ${escapeString(run_data?.container_dependencies?.[ctr_name]?.['source']?.['image'])}</p>
                        <p>Image Size: ${run_data[item][ctr_name].image_size == null ? 'N/A' : `${escapeString((run_data[item][ctr_name].image_size/1e6).toFixed(2))} MB`}</p>
                        <p>Hash: ${escapeString(run_data?.container_dependencies?.[ctr_name]?.['source']?.['hash'])}</p>
                        <p>OS: ${escapeString(run_data?.container_dependencies?.[ctr_name]?.['source']?.['os'])}</p>
                        <p data-tooltip="Kernel Version will be same as host for Linux docker containers. On macOS it will be the kernel of the VM" data-position="top center">Kernel Version <i class="question circle icon"></i>: ${escapeString(run_data?.container_dependencies?.[ctr_name]?.['source']?.['kernel_version'])}</p>
                        <h4>Mounts</h4>
                        ${renderContainerMounts(run_data[item][ctr_name].mounts)}
                        <h4>Dependencies</h4>
                        ${renderUsageScenarioDependencies(ctr_name, run_data?.container_dependencies)}
                </div>`);
            }
            document.querySelectorAll('.ui.accordion.container-dependencies').forEach(accordion => {
                $(accordion).accordion();
            });



        } else if(item == 'measurement_config') {
            fillRunTab('#measurement-config', run_data[item]); // recurse
        } else if(item == 'id' || item == 'phases') {
            // skip
        }  else if(item == 'relations') {
            if (run_data[item] == null) continue; // can be empty
            for (const relation in run_data[item]) {
                const url = run_data[item][relation]['url'];
                const httpsUrl = toHttpsUri(url);
                const relationHash = run_data[item][relation]['commit_hash'];
                const display = httpsUrl.startsWith('http')
                    ? `<a href="${escapeString(httpsUrl)}" target="_blank">${escapeString(url)} (${escapeString(relationHash)})</a>`
                    : `${escapeString(url)} (${escapeString(relationHash)})`;
                document.querySelector('#run-data-top').insertAdjacentHTML('beforeend', `<tr><td><strong>relation: ${escapeString(relation)}</strong></td><td>${display}</td></tr>`)
            }
        }  else if(item == 'commit_hash') {
            if (run_data[item] == null) continue; // some old runs did not save it
            const commit_link = getRepoRefUrl(run_data['uri'], 'tree');
            const display = commit_link
                ? `<a href="${escapeString(commit_link + run_data['commit_hash'])}" target="_blank">${escapeString(run_data[item])}</a>`
                : escapeString(run_data[item]);
            document.querySelector('#run-data-top').insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(item)}</strong></td><td>${display}</td></tr>`)
        } else if(item == 'name' || item == 'filename' || item == 'branch') {
            document.querySelector('#run-data-top').insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(item)}</strong></td><td>${escapeString(run_data[item])}</td></tr>`)
        } else if(item == 'failed' && run_data[item] == true) {
            const failedContainer = document.querySelector('#run-failed');
            failedContainer.classList.remove('hidden');

        } else if(item == 'start_measurement' || item == 'end_measurement') {
            // can be null if the run has not yet reached or never reached this point
            const measurement_date = run_data[item] == null ? 'N/A' : escapeString(new Date(run_data[item] / 1e3));
            run_data_accordion_node.insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(item)}</strong></td><td title="${escapeString(run_data[item])}">${measurement_date}</td></tr>`)
        } else if(item == 'created_at' ) {
            run_data_accordion_node.insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(item)}</strong></td><td title="${escapeString(run_data[item])}">${new Date(run_data[item])}</td></tr>`)
        } else if(item == 'gmt_hash') {
            run_data_accordion_node.insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(item)}</strong></td><td><a href="https://github.com/green-coding-solutions/green-metrics-tool/commit/${encodeURIComponent(run_data[item])}">${escapeString(run_data[item])}</a></td></tr>`);
        } else if(item == 'uri') {
            const uri = run_data[item];
            const httpsUri = toHttpsUri(uri);
            // toHttpsUri only rewrites SSH/git@ prefixes; it does not strip HTML-attribute-breaking chars,
            // so the href value still needs escapeString. Absolute paths stay as plain text.
            const uriDisplay = httpsUri.startsWith('http')
                ? `<a href="${escapeString(httpsUri)}">${escapeString(uri)}</a>`
                : escapeString(uri);
            document.querySelector('#run-data-top').insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(item)}</strong></td><td>${uriDisplay}</td></tr>`);
        } else if(item == 'note') {
            const note = run_data[item].trim();
            if (note !== '') {
                // no need to escape here as .value and .innerText will not execute HTML / JS
                document.querySelector('textarea[name=note]').value = note;
                document.querySelector('#run-note-text').innerText = note;
                document.querySelector('#run-note').classList.remove('hidden')
            }
        } else if(item == 'user_id') {
            continue
        } else if (item == 'user_name') {
            run_data_accordion_node.insertAdjacentHTML('beforeend', `<tr><td><strong>user</strong></td><td>${escapeString(run_data[item])} (${escapeString(run_data['user_id'])})</td></tr>`)
        } else if(item == 'archived') {
            const archive_run_button = document.querySelector('#archive-run');
            const unarchive_run_button = document.querySelector('#unarchive-run');

            if (run_data[item] === true) {
                archive_run_button.classList.add('hidden');
                unarchive_run_button.classList.remove('hidden');
            }

            archive_run_button.addEventListener('click', async () => {
                try {
                    await makeAPICall(`/v1/run/${run_id}`, {archived: true}, false, true);
                } catch (err) {
                    showNotification('Error while trying to archive run!', err);
                    return;
                }
                archive_run_button.classList.add('hidden');
                unarchive_run_button.classList.remove('hidden');
                showNotification('Run Archived!', '', 'success')
            })
            unarchive_run_button.addEventListener('click', async () => {
                try {
                    await makeAPICall(`/v1/run/${run_id}`, {archived: false}, false, true);
                } catch (err) {
                    showNotification('Error while trying to un-archive run!', err);
                    return;
                }
                archive_run_button.classList.remove('hidden');
                unarchive_run_button.classList.add('hidden');
                showNotification('Run Unarchived!', '', 'success')
            })

        } else if(item == 'public') {
            const public_button = document.querySelector('#make-run-public');
            const non_public_button = document.querySelector('#make-run-non-public');

            if (run_data[item] === true) {
                public_button.classList.add('hidden');
                non_public_button.classList.remove('hidden');
            }

            public_button.addEventListener('click', async () => {
                try {
                    await makeAPICall(`/v1/run/${run_id}`, {public: true}, false, true);
                } catch (err) {
                    showNotification('Error while trying to make run public!', err);
                    return;
                }
                public_button.classList.add('hidden');
                non_public_button.classList.remove('hidden');
                showNotification('Run Made Public!', '', 'success')
            })
            non_public_button.addEventListener('click', async () => {
                try {
                    await makeAPICall(`/v1/run/${run_id}`, {public: false}, false, true);
                } catch (err) {
                    showNotification('Error while trying to make run non-public!', err);
                    return;
                }
                public_button.classList.remove('hidden');
                non_public_button.classList.add('hidden');
                showNotification('Run Made Non-Public!', '', 'success')
            })

        } else {
            run_data_accordion_node.insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(item)}</strong></td><td>${escapeString(run_data[item])}</td></tr>`)
        }
    }

    document.querySelector('#load-logs').addEventListener('click', () => loadRunLogs(run_id));

    document.querySelector('#save-note').addEventListener('click', async () => {
        const note_text = document.querySelector('textarea[name=note]').value;
        try {
            await makeAPICall(`/v1/run/${run_id}`, {note: note_text}, false, true);
        } catch (err) {
            showNotification('Error while trying to save note!', err);
            return;
        }
        showNotification('Note saved!', '', 'success')
    });

    document.querySelectorAll('.re-submit-run').forEach(el => {
        el.addEventListener('click', () => {
            const params = new URLSearchParams();
            if (run_data.name) params.set('name', run_data.name);
            if (run_data.uri) params.set('repo_url', run_data.uri);
            if (run_data.filename) params.set('filename', run_data.filename);
            if (run_data.branch) params.set('branch', run_data.branch);
            if (run_data.machine_id) params.set('machine_id', run_data.machine_id);
            if (run_data.schedule_mode) params.set('schedule_mode', run_data.schedule_mode);
            if (run_data.usage_scenario_variables && Object.keys(run_data.usage_scenario_variables).length > 0) {
                Object.entries(run_data.usage_scenario_variables).forEach(([key, value]) => {
                    params.append(`usage_scenario_variables[${key}]`, String(value));
                });
            } else {
                params.set('usage_scenario_variables', 'false');
            }
            window.open(`request.html?${params.toString()}`, '_blank');
        });
    })

    document.querySelector('#copy-cli-command').addEventListener('click', async () => {
        try {
            await copyTextToClipboard(buildCliCommand(run_data));
            showNotification('Command copied', 'The CLI command has been copied to the clipboard.', 'success');
        } catch (err) {
            showNotification('Copy failed', `Could not copy the CLI command to the clipboard: ${err}`);
        }
    });
    // create new custom field
    // start / end can be null if the run is still running or failed before. Otherwise null would be treated as 0
    if (run_data.start_measurement == null || run_data.end_measurement == null) {
        run_data_accordion_node.insertAdjacentHTML('beforeend', `<tr><td><strong>duration</strong></td><td title="Measurement has not started or not ended">N/A</td></tr>`)
    } else {
        // timestamp is in microseconds, therefore divide by 10**6
        const measurement_duration_in_s = (run_data.end_measurement - run_data.start_measurement) / 1e6
        const measurement_duration_display = (measurement_duration_in_s > 60) ? `${numberFormatter.format(measurement_duration_in_s / 60)} min` : `${numberFormatter.format(measurement_duration_in_s)} s`

        run_data_accordion_node.insertAdjacentHTML('beforeend', `<tr><td><strong>duration</strong></td><td title="${measurement_duration_in_s} seconds">${measurement_duration_display}</td></tr>`)
    }

    // warnings will be fetched separately

    return run_data;
}

const renderContainerMounts = (mounts) => {
    // mounts are only logged by newer GMT versions
    if (!Array.isArray(mounts) || mounts.length == 0) return '<p>N/A</p>';
    const describe = (mount) => {
        const flags = [mount.readonly ? 'read-only' : 'read-write'];
        if (mount.ephemeral) flags.push('ephemeral');
        if (mount.in_repository) flags.push('in repository');
        const size = mount.size == null ? 'size not determined' : `${(mount.size/1e6).toFixed(2)} MB`;
        return `<li><strong>${escapeString(mount.type)}</strong>: ${escapeString(mount.name ?? mount.source ?? 'anonymous')} → ${escapeString(mount.target)} (${escapeString(flags.join(', '))}, ${escapeString(size)})</li>`;
    };
    return `<ul>${mounts.map(describe).join('')}</ul>`;
};

const fillRunTab = (selector, data, parent = '', is_top_level = true) => {
    const node = document.querySelector(selector);
    const isObject = (value) => value != null && typeof value == 'object';
    const addHeading = (text) => node.insertAdjacentHTML('beforeend', `<tr><td><strong><h2>${escapeString(text)}</h2></strong></td><td></td></tr>`);
    const addRow = (label, value) => node.insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(label)}</strong></td><td>${escapeString(value)}</td></tr>`);

    if (is_top_level) {
        // Top level scalars are collected in a "General" section first. Otherwise they would be displayed
        // after the previous section heading and look like they belong to it.
        // Top level objects become a heading and are thus not repeated in the labels below
        const entries = Object.entries(data ?? {});
        const scalar_entries = entries.filter(([, value]) => !isObject(value));
        if (scalar_entries.length > 0) {
            addHeading('General');
            scalar_entries.forEach(([item, value]) => addRow(item, value));
        }
        entries.filter(([, value]) => isObject(value)).forEach(([item, value]) => {
            addHeading(item);
            fillRunTab(selector, value, '', false);
        });
        return;
    }

    for (const item in data) {
        if (isObject(data[item])) {
            fillRunTab(selector, data[item], `${parent}${item}.`, false);
        } else {
            addRow(`${parent}${item}`, data[item]);
        }
    }
}

// Fills all {{placeholders}} in one pass. Values are inserted verbatim, so callers must escape them.
// Do not use chained String.replace(str, str) instead: it interprets $&, $', $` and $$ in the
// replacement (common in shell logs) and a value containing a later {{placeholder}} would be substituted again.
const fillTemplate = (template, values) => template.replace(/{{(\w+)}}/g, (match, key) =>
    Object.hasOwn(values, key) ? String(values[key] ?? '') : match
);


// Strip CSI / OSC / common ESC sequences. Used only on explicit user click (no pre-scan at render).
const stripAnsi = (text) => String(text).replace(
    // CSI (ESC[ ... or 8-bit CSI), OSC (ESC] ... BEL/ST), other 2-byte ESC Fe
    /(?:\u001b\[|\u009b)[0-?]*[ -/]*[@-~]|\u001b\][^\u0007\u001b]*(?:\u0007|\u001b\\)|\u001b[@-Z\\-_]/g,
    ''
);

const bindAnsiStripButtons = (root) => {
    if (!root) return;
    root.querySelectorAll('[data-ansi-strip]').forEach((btn) => {
        if (btn.dataset.ansiBound === '1') return;
        btn.dataset.ansiBound = '1';
        btn.addEventListener('click', () => {
            const block = btn.closest('.content') || btn.closest('.ui.segment') || root;
            const target = block.querySelector('[data-log-text]') || block.querySelector('pre');
            if (!target) return;
            target.textContent = stripAnsi(target.textContent || '');
            btn.disabled = true;
            btn.textContent = 'ANSI removed';
        });
    });
};

const displayLegacyLogs = (logData) => {
    const logsElement = document.querySelector("#logs");
    logsElement.innerHTML = `
        <div class="content">
            <h5 class="ui header">
                <span>Logs</span>
                <button type="button" class="ui mini compact basic button" data-ansi-strip
                    title="Does the output look garbled? Try removing ANSI control codes.">
                    Remove ANSI codes
                </button>
            </h5>
            <div class="ui segment">
                <pre data-log-text style="margin:0;white-space:pre-wrap;">${escapeString(logData)}</pre>
            </div>
        </div>`;
    bindAnsiStripButtons(logsElement);
};

const renderLegacyLogsFromJson = (logsData) => {
    const legacyLogTemplate = `
        <div class="ui segment">
            <h4 class="ui header">
                <span>{{containerName}}</span>
                <button type="button" class="ui mini compact basic button" data-ansi-strip
                    title="Does the output look garbled? Try removing ANSI control codes.">
                    Remove ANSI codes
                </button>
            </h4>
            <pre data-log-text>{{combinedOut}}</pre>
        </div>
    `;

    const logsElement = document.querySelector("#logs");
    let contentHTML = '';

    // actually, in the legacy case there is only one 'container' called "unified (legacy)"
    // but to be on the safe side, still use loops for all lists in the JSON structure
    Object.keys(logsData).forEach(containerName => {
        const containerLogs = logsData[containerName];
        containerLogs.forEach(logEntry => {
            // legacy logs do not have separate stdout and stderr but only a combined output
            // still it is funneled in the data structure through the stdout variable. This is just legacy naming. No stderr got lost :)
            if (logEntry.stdout) {
                contentHTML += fillTemplate(legacyLogTemplate, {
                    containerName: escapeString(containerName),
                    combinedOut: escapeString(logEntry.stdout),
                });
            }
        });
    });

    logsElement.innerHTML = contentHTML;
    bindAnsiStripButtons(logsElement);
};

const renderLogsInterface = (logsData) => {
    const containerTemplate = `
        <div class="title">
            <i class="dropdown icon"></i><i class="server icon"></i> {{containerName}}
            <div class="ui mini label">{{logCount}} log{{logPlural}}</div>
        </div>
        <div class="content">{{content}}</div>
    `;

    const logCardTemplate = `
        <div class="ui card fluid">
            {{metadataContent}}
            {{commandContent}}
            {{stdoutContent}}
            {{stderrContent}}
        </div>
    `;

    const metadataTemplate = `
        <div class="content">
            <div class="header">
                <div class="ui small labels">
                    {{typeLabel}}
                    {{flowLabel}}
                    {{classLabel}}
                    {{operationLabel}}
                    {{phaseLabel}}
                    {{idLabel}}
                </div>
            </div>
        </div>
    `;

    const commandTemplate = `
        <div class="content">
            <h5 class="ui header"><i class="terminal icon"></i> Command</h5>
            <div class="ui segment">
                <code>{{command}}</code>
            </div>
        </div>
    `;

    const stdoutTemplate = `
        <div class="content">
            <h5 class="ui header">
                <span><i class="file text outline icon"></i> Standard Output</span>
                <button type="button" class="ui mini compact basic button" data-ansi-strip
                    title="Does the output look garbled? Try removing ANSI control codes.">
                    Remove ANSI codes
                </button>
            </h5>
            <div class="ui segment stdout">
                <div data-log-text>{{stdout}}</div>
            </div>
        </div>
    `;

    const stderrTemplate = `
        <div class="content">
            <h5 class="ui header">
                <span><i class="exclamation triangle icon"></i> Standard Error</span>
                <button type="button" class="ui mini compact basic button" data-ansi-strip
                    title="Does the output look garbled? Try removing ANSI control codes.">
                    Remove ANSI codes
                </button>
            </h5>
            <div class="ui segment stderr">
                <div data-log-text>{{stderr}}</div>
            </div>
        </div>
    `;

    const logsElement = document.querySelector("#logs");
    let accordionHTML = '<div class="ui styled accordion">';

    const containerNames = Object.keys(logsData);
    // Display [SYSTEM] logs first
    const systemIndex = containerNames.indexOf('[SYSTEM]');
    if (systemIndex > -1) {
        containerNames.splice(systemIndex, 1);
        containerNames.unshift('[SYSTEM]');
    }

    containerNames.forEach(containerName => {
        const containerLogs = logsData[containerName];

        let contentHTML = '';
        containerLogs.forEach(logEntry => {
            let typeIcon, typeTooltip;
            switch (logEntry.type) {
                case 'container_execution':
                    typeIcon = 'cog';
                    typeTooltip = 'Logs from the entire container execution process';
                    break;
                case 'setup_command':
                    typeIcon = 'wrench';
                    typeTooltip = 'Logs from setup commands before flow execution';
                    break;
                case 'flow_command':
                    typeIcon = 'play';
                    typeTooltip = 'Logs from a specific flow execution';
                    break;
                case 'network_stats':
                    typeIcon = 'wifi';
                    typeTooltip = 'Network connection statistics from tcpdump';
                    break;
                case 'exception':
                    typeIcon = 'exclamation triangle';
                    typeTooltip = 'An error occurred during execution';
                    break;
                default:
                    typeIcon = 'question';
                    typeTooltip = 'Logs from an unknown or custom execution type';
                    break;
            }

            // Make the type name more visually appealing by replacing underscores with spaces and capitalising the first letter of each word
            const typeTitle = escapeString(logEntry.type.replaceAll('_', ' ').replace(/\b\w/g, l => l.toUpperCase()));
            const typeLabel = `<div class="ui purple label" data-tooltip="${typeTooltip}" data-position="top center"><i class="${typeIcon} icon"></i> ${typeTitle}</div>`;

            const phaseLabel = logEntry.phase ?
                `<div class="ui blue label" data-tooltip="Execution phase when this command was run" data-position="top center"><i class="clock icon"></i> ${escapeString(logEntry.phase)}</div>` : '';

            const flowLabel = logEntry.flow ?
                `<div class="ui green label" data-tooltip="Flow this command belongs to" data-position="top center"><i class="sitemap icon"></i> ${escapeString(logEntry.flow)}</div>` : '';

            const idLabel = `<div class="ui label" data-tooltip="Unique identifier for this log entry" data-position="top center"><i class="hashtag icon"></i> ID: ${escapeString(logEntry.id)}</div>`;

            const stdoutContent = logEntry.stdout ?
                fillTemplate(stdoutTemplate, { stdout: escapeString(logEntry.stdout) }) : '';

            const stderrContent = logEntry.stderr ?
                fillTemplate(stderrTemplate, { stderr: escapeString(logEntry.stderr) }) : '';

            // Show different information if the type is exception
            let operationLabel = '';
            let classLabel = '';
            if (logEntry.type === 'exception') {
                let operationTooltip;
                switch (logEntry.cmd) {
                    case 'run_scenario':
                        operationTooltip = 'Exception occurred during main scenario execution runtime';
                        break;
                    case 'post_process':
                        operationTooltip = 'Exception occurred during cleanup and post-processing phase';
                        break;
                    default:
                        operationTooltip = `Exception occurred during '${logEntry.cmd}' operation`;
                }
                // Make the operation name more visually appealing by replacing underscores with spaces and capitalising the first letter of each word
                const operationTitle = escapeString(logEntry.cmd.replaceAll('_', ' ').replace(/\b\w/g, l => l.toUpperCase()));
                operationLabel = `<div class="ui orange label" data-tooltip="${escapeString(operationTooltip)}" data-position="top center"><i class="cogs icon"></i> ${operationTitle}</div>`;

                if (logEntry.exception_class) {
                    classLabel = `<div class="ui red label" data-tooltip="Exception class type" data-position="top center"><i class="exclamation triangle icon"></i> ${escapeString(logEntry.exception_class)}</div>`;
                }
            }

            const metadataContent = fillTemplate(metadataTemplate, {
                flowLabel, typeLabel, operationLabel, classLabel, phaseLabel, idLabel,
            });

            // For exceptions or empty/null commands, don't show the command section
            const commandContent = (logEntry.type === 'exception' || !logEntry.cmd) ? '' :
                fillTemplate(commandTemplate, { command: escapeString(logEntry.cmd) });

            contentHTML += fillTemplate(logCardTemplate, {
                metadataContent, commandContent, stdoutContent, stderrContent,
            });
        });

        accordionHTML += fillTemplate(containerTemplate, {
            containerName: escapeString(containerName),
            logCount: containerLogs.length,
            logPlural: containerLogs.length === 1 ? '' : 's',
            content: contentHTML,
        });
    });

    accordionHTML += '</div>';
    logsElement.innerHTML = accordionHTML;
    $('.ui.accordion').accordion();
    bindAnsiStripButtons(logsElement);
}


// Energy units that convertValue() can return for energy metrics, mapped to their factor to Joules
const TIMELINE_ENERGY_UNIT_TO_JOULES = { 'J': 1, 'mWh': 3.6, 'kWh': 3_600_000 };

const buildTimelineChartData = (measurements_data) => {
    const metrics = {}
    const t0 = performance.now();

    const transform_timelines_energy_to_power = localStorage.getItem('transform_timelines_energy_to_power') === 'true';

    // declared outside of try so that the failing metric can be reported in the catch block.
    // This helps debugging quickly, as we apparently often forget to add new metrics to the converters
    let metric_name = null;
    let time_before = 0;
    let detail_name = null;

    try {
        measurements_data.forEach(el => {
            const time_after = el[1] / 1000000;
            const time_in_ms = el[1] / 1000; // divide microseconds timestamp to ms to be handled by charting lib
            let value = el[3];
            let metric_changed = false;
            let unit = el[4];

            if(metric_name !== el[2] || detail_name !== el[0]) {
                // metric changed -> reset time counter and update variables
                metric_name = el[2];
                detail_name = el[0];
                metric_changed = true;
            }

            [value, unit] = convertValue(value, unit);
            if (metrics[metric_name] == undefined) {
                metrics[metric_name] = {
                    series: {},
                    unit: unit,
                    converted_unit: unit
                }
            }

            // Downsampled rows carry the time since the previous measurement of the series as sixth column, as it
            // cannot be derived from the selection. It is null for the first measurement of a series
            let time_delta = null;
            if (el.length > 5) {
                time_delta = el[5] == null ? null : el[5] / 1000000;
            } else if (!metric_changed) {
                time_delta = time_after - time_before;
            }
            time_before = time_after;

            // convertValue() has already changed the unit. Energy can now be J, mWh or kWh, depending on display_in_joules
            const energy_to_joules = TIMELINE_ENERGY_UNIT_TO_JOULES[metrics[metric_name].unit];
            let rate_converted = false;
            if(transform_timelines_energy_to_power && energy_to_joules !== undefined) {
                value = value * energy_to_joules / time_delta; // convert energy to Watts by dividing through the time difference of two measurements
                metrics[metric_name].converted_unit = 'W';
                rate_converted = true;
            } else if(!transform_timelines_energy_to_power && metrics[metric_name].unit == 'W') {
                // convert Watts to Joules by multiplying with the time difference of two measurements.
                // Passed through convertValue() as mJ so that the result honours display_in_joules (J or mWh)
                [value, metrics[metric_name].converted_unit] = convertValue(value * time_delta * 1_000, 'mJ');
                rate_converted = true;
            }

            // the first value of a series has no time difference to a previous value and thus cannot be converted. We skip that.
            if(time_delta == null && rate_converted) return;

            // Depending on the charting library the object has to be reformatted
            // First we check if structure is initialized
            if (metrics[metric_name].series[detail_name] == undefined) {
                metrics[metric_name].series[detail_name] = { name: detail_name, data: [] }
            }

            metrics[metric_name].series[detail_name]['data'].push([time_in_ms, value]);

        })
    } catch (err) {
        console.error(`Could not build time series data for metric ${metric_name}`, err);
        showNotification('Could not build time series charts', `Failed at metric ${metric_name}: ${err.message}`);
    }

    const t1 = performance.now();
    console.log(`buildTimelineMetrics Took ${t1 - t0} milliseconds.`);
    return metrics;
}

const wrapNoteText = (text, maxLength = 80) => {
    if (text.length <= maxLength) return text;

    const lines = [];
    let currentLine = '';
    const breakChars = [' ', '/', ':', '-', '_'];

    for (const char of text) {
        currentLine += char;

        if (currentLine.length >= maxLength) {
            const breakIndex = currentLine.split('').findLastIndex(c => breakChars.includes(c));

            if (breakIndex > maxLength * 0.5) {
                const breakChar = currentLine[breakIndex];
                const endIndex = breakChar === ' ' ? breakIndex : breakIndex + 1;
                lines.push(currentLine.substring(0, endIndex));
                currentLine = currentLine.substring(breakIndex + 1);
            } else {
                lines.push(currentLine.substring(0, maxLength));
                currentLine = currentLine.substring(maxLength);
            }
        }
    }

    if (currentLine) lines.push(currentLine);
    return lines.join('\n');
};

// The API reduces every timeline to the first, last, smallest and biggest value of this many time buckets.
// A bit more than a full width chart has pixels, so the chart looks the same as with all values.
// When the user zooms in, the values of the visible window are fetched again with the same resolution
const TIMELINE_BUCKETS = 2000;

const createTimelineChart = (metric_name) => {
    const element = createChartContainer("#chart-container", `${escapeString(getPretty(metric_name, 'clean_name'))} via ${escapeString(getPretty(metric_name, 'source'))} <i data-tooltip="${escapeString(getPretty(metric_name, 'explanation'))}" data-position="bottom center" data-inverted><i class="question circle icon link"></i></i>`);
    const chart_instance = echarts.init(element);
    chart_instance.showLoading('default', {text: 'Loading data ...'});
    return chart_instance;
}

const showTimelineChartMessage = (chart_instance, message) => {
    chart_instance.hideLoading();
    chart_instance.setOption({graphic: getChartGraphic(message)}, true);
}

const renderTimelineChart = (chart_instance, metric_data, notes) => {
    const note_positions = [
        'insideStartTop',
        'insideEndBottom'
        ];
    const t0 = performance.now();

    let markline = {};
    if(localStorage.getItem('time_series_avg') === 'true') {
        markline = {
                    precision: 4, // generally annoying that precision is by default 2. Wrong AVG if values are smaller than 0.001 and no autoscaling!
                    data: [ {type: "average",label: {formatter: "AVG\n(selection):\n{c}"}}]
        }
    }

    let legend = [];
    let series = [];

    for (const detail_name in metric_data.series) {
        legend.push(detail_name)
        series.push({
            id: detail_name, // updateTimelineChartData() replaces the data of the series by id
            name: detail_name,
            type: 'line',
            // Long runs have hundreds of thousands of points per series. Drawing all of them as a smoothed
            // and filled path blocks the browser for many seconds. LTTB only reduces what is drawn to the
            // available pixels and keeps the full data, so zooming in still shows every value
            smooth: false,
            sampling: 'lttb',
            symbol: 'none',
            areaStyle: {},
            data: metric_data.series[detail_name].data,
            markLine: markline,
        });
    }
    // now we add all notes to every chart
    legend.push('Notes')
    let notes_labels = [];
    let inner_counter = 0;
    if (notes != null) {
        notes.forEach(note => {
            // formatter as function, as ECharts would interpret {a}, {b}, {c} etc. in a formatter string as template variables
            const note_text = wrapNoteText(note[2]);
            notes_labels.push({xAxis: note[3]/1000, label: {formatter: () => note_text, position: note_positions[inner_counter%2]}})
            inner_counter++;
        });
    }

    series.push({
        name: "Notes",
        type: 'line',
        smooth: true,
        symbol: 'none',
        areaStyle: {},
        data: [],
        markLine: { data: notes_labels}
    });

    chart_instance.hideLoading();
    let options = getLineBarChartOptions(legend, null, series, 'Time', metric_data.converted_unit); // time axis needs no labels
    chart_instance.setOption(options, true);

    const t1 = performance.now();
    console.log(`renderTimelineChart took ${t1 - t0} milliseconds.`);
}

const updateTimelineChartData = (chart_instance, metric_data) => {
    chart_instance.setOption({
        series: Object.keys(metric_data.series).map(detail_name => ({id: detail_name, data: metric_data.series[detail_name].data}))
    });
}

// Returns the visible time range in ms, or null if the chart is not zoomed in.
// The dataZoom components of the toolbox are internal and thus not part of getOption(), so we read the model
const getTimelineZoomWindow = (chart_instance) => {
    const model = chart_instance.getModel();
    const data_zoom = model.getComponent('dataZoom', 0);
    if (data_zoom == null) return null;
    const [start_percent, end_percent] = data_zoom.getPercentRange();
    if (start_percent <= 0 && end_percent >= 100) return null;
    const [start_ms, end_ms] = model.getComponent('xAxis', 0).axis.scale.getExtent();
    return [start_ms, end_ms];
}

// The overview outside of the window plus the detailed values inside of it.
// The overview stays around the window so that the x axis keeps the range of the whole run
const mergeTimelineWindow = (overview, detail, start_ms, end_ms) => {
    const merged = {...overview, series: {}};
    for (const detail_name in overview.series) {
        const overview_data = overview.series[detail_name].data;
        const detail_data = detail?.series[detail_name]?.data ?? [];
        merged.series[detail_name] = {
            name: detail_name,
            data: [
                ...overview_data.filter(point => point[0] < start_ms),
                ...detail_data,
                ...overview_data.filter(point => point[0] > end_ms),
            ]
        };
    }
    return merged;
}

const loadTimelineZoomWindow = async (run_id, timeline) => {
    const zoom_window = getTimelineZoomWindow(timeline.chart);
    const request_id = ++timeline.request_counter; // makes a still running request of an earlier zoom stale
    timeline.chart.hideLoading();

    if (zoom_window == null) {
        timeline.detail_window = null;
        updateTimelineChartData(timeline.chart, timeline.overview);
        return;
    }

    const [start_ms, end_ms] = zoom_window;
    const loaded = timeline.detail_window;
    if (loaded != null && !loaded.downsampled && loaded.start_ms <= start_ms && end_ms <= loaded.end_ms) return; // all values of the window are already in the chart

    const start_time = Math.floor(start_ms * 1000);
    const end_time = Math.ceil(end_ms * 1000);
    timeline.chart.showLoading('default', {text: '', maskColor: 'rgba(255, 255, 255, 0.4)'});
    const measurements = await fetchTimelineData(run_id, timeline.metric_name, start_time, end_time);
    if (request_id !== timeline.request_counter) return; // the user zoomed again in the meantime. The newer zoom owns the loader
    timeline.chart.hideLoading();
    if (measurements == null) return;

    const detail = buildTimelineChartData(measurements.data)[timeline.metric_name];
    updateTimelineChartData(timeline.chart, mergeTimelineWindow(timeline.overview, detail, start_ms, end_ms));
    timeline.detail_window = {start_ms, end_ms, downsampled: measurements.downsampled};
}

const loadTimelineChart = async (run_id, timeline, notes) => {
    const measurements = await fetchTimelineData(run_id, timeline.metric_name);
    if (measurements == null) {
        showTimelineChartMessage(timeline.chart, 'Could not load data');
        return;
    }
    if (measurements.data.length === 0) {
        showTimelineChartMessage(timeline.chart, 'No data for this metric');
        return;
    }

    const metric_data = buildTimelineChartData(measurements.data)[timeline.metric_name];
    if (metric_data == null) {
        showTimelineChartMessage(timeline.chart, 'No data for this metric');
        return;
    }
    renderTimelineChart(timeline.chart, metric_data, notes);
    timeline.overview = metric_data;

    if (!measurements.downsampled) return; // the chart has all values already

    let zoom_timer = null;
    const onZoom = () => {
        clearTimeout(zoom_timer);
        zoom_timer = setTimeout(() => loadTimelineZoomWindow(run_id, timeline), 250);
    };
    timeline.chart.on('datazoom', onZoom);
    timeline.chart.on('restore', onZoom);
}

const renderBadges = (run_id, phase_stats) => {
    if (phase_stats == null) return;

    const phase_stats_keys = Object.keys(phase_stats);


    const badge_container = document.querySelector('#run-badges')

    phase_stats_keys.forEach(metric_name => {
        if (phase_stats[metric_name].type != 'TOTAL') return; // skip averaged metrics

        const encoded_run_id = encodeURIComponent(run_id);
        badge_container.insertAdjacentHTML('beforeend', `
            <div class="inline field">
                <a href="${escapeString(METRICS_URL)}/stats.html?id=${encoded_run_id}">
                    <img src="${escapeString(API_URL)}/v1/badge/single/${encoded_run_id}?metric=${encodeURIComponent(metric_name)}" loading="lazy">
                </a>
                <a class="copy-badge"><i class="copy icon"></i></a>
                <div class="ui left pointing blue basic label">
                    ${escapeString(getPretty(metric_name, 'explanation'))}
                </div>
                <hr class="ui divider"></hr>
            </div>`);

        const badge_field = badge_container.lastElementChild;
        badge_field.querySelector('img').addEventListener('error', () => {
            badge_field.remove();
            console.log(`Could not render ${metric_name} badge - Likely due to non public visibility of the run.`);
        });
    })
    document.querySelectorAll(".copy-badge").forEach(el => {
        el.addEventListener('click', copyToClipboard)
    })
}

const fetchAndFillPhaseStatsData = async (run_id) => {

    let phase_stats = null;
    try {
        phase_stats = await makeAPICall('/v1/phase_stats/single/' + run_id)
    } catch (err) {
        showNotification('Could not get phase_stats data from API', err);
        return
    }


    buildPhaseTabs(phase_stats.data)

    document.querySelectorAll('.ui.steps.phases .step, .runtime-step').forEach(node => node.addEventListener('click', el => {
            const phase = el.currentTarget.getAttribute('data-tab');
            renderCompareChartsForPhase(phase_stats.data, phase);
        })
    );

    bindMetricTabSyncOnPhaseChange();

    renderCompareChartsForPhase(phase_stats.data, getAndShowPhase());
    displayTotalChart(...buildTotalChartData(phase_stats.data));

    return phase_stats;
}

const fetchAndFillNetworkIntercepts = async (run_id) => {
    const showNetworkMessage = (message) => {
        document.querySelector("#network-divider").insertAdjacentHTML('afterend', `<p>${escapeString(message)}</p>`)
    };

    let network = null;
    try {
        network = await makeAPICall('/v1/network/' + run_id)
    } catch (err) {
        if (err instanceof APIHTTPError && err.status === 204) {
            // API returns 204 only if the network connections provider was active, but no connections were made
            showNetworkMessage('No external network connections were detected.');
        } else if (err instanceof APIHTTPError && err.status === 422) {
            // API returns 422 if the network connections provider was not active. Thus no statement can be made
            showNetworkMessage(`${err.message}. External network connections were not recorded.`);
        } else {
            showNotification('Could not get network intercepts data from API', err);
        }
        return
    }

    if (!network?.data?.length) {
        showNetworkMessage('No external network connections were detected.');
    } else {
        const node = document.querySelector("#network-intercepts");
        for (const item of network.data) {
            const date = dateToYMD(new Date(Number(item[2])), false, true);
            node.insertAdjacentHTML('beforeend', `<tr><td><strong>${escapeString(date)}</strong></td><td>${escapeString(item[3])}</td><td>${escapeString(item[4])}</td></tr>`)
        }
    }
}

const fetchAndFillOptimizationsData = async (run_id) => {

    let optimizations = null;
    try {
        optimizations = await makeAPICall('/v1/optimizations/' + run_id)
    } catch (err) {
        if (!(err instanceof APIHTTPError && err.status === 204)) { // 204 = no optimizations found. Count in HTML stays at 0
            showNotification('Could not get optimizations data from API', err);
        }
        return
    }

    const optimizationTemplate = `
            <div class="content">
                <div class="header">{{header}}
                    <span class="right floated time">
                        <div class="ui label"><i class="{{subsystem_icon}} icon"></i>{{subsystem}}</div>
                        <div class="ui {{label_colour}} label">{{label}}</div>
                    </span>
                </div>
                <div class="description">
                    <p>{{description}}</p>
                </div>
                <div class="extra content">
                    <span class="right floated time">
                    {{link}}
                    </span>
                </div>
            </div>
    `;
    const container = document.getElementById("optimizationsContainer");

    optimizations.data.forEach(optimization => {
        const link = optimization[6] ? `
            <a class="ui mini icon primary basic button" href="${escapeString(optimization[6])}">
                <i class="angle right icon"></i>
            </a>` : '';

        const optimizationHTML = fillTemplate(optimizationTemplate, {
            header: escapeString(optimization[0]),
            label: escapeString(optimization[1]),
            label_colour: escapeString(optimization[2]),
            description: escapeString(optimization[5]),
            subsystem: escapeString(optimization[3]),
            subsystem_icon: escapeString(optimization[4]),
            link,
        });

        const optimizationElement = document.createElement("div");
        optimizationElement.classList.add("ui", "horizontal", "fluid", "card");
        optimizationElement.innerHTML = optimizationHTML;
        container.appendChild(optimizationElement);

    });

    $('#optimization_count').html(optimizations.data.length)
}

const fetchAndFillAIData = async (run_id) => {

    if (ACTIVATE_AI_OPTIMISATIONS !== true) return;

    let ai_data = null;
    try {
        // makeAPICall returns the whole response object. The list is in .data, like for all other endpoints
        ai_data = (await makeAPICall('/v1/ai/' + run_id))?.data;
    } catch (err) {
        // Do nothing as ai data will be empty most of the time
        return
    }
    if (!Array.isArray(ai_data) || ai_data.length === 0) return;

    ai_data.sort((a, b) => a.rating - b.rating);

    const stats = {
        'green':0,
        'yellow':0,
        'red':0
    };

    ai_data.forEach(d => {
        if (d.rating > 75) {
            d.color = "green";
        } else if (d.rating > 35) {
            d.color = "yellow";
        } else if (d.rating > 0) {
            d.color = "red";
        } else {
            console.log('Massive error. We need to report this');
            return;
        }

        stats[d.color] += 1;
    });

    const progressBar = `
        <div id="ai_progress" class="ui multiple progress" data-value="${stats['red']},${stats['yellow']},${stats['green']}" data-total=${ai_data.length}>
            <div class="red bar"></div>
            <div class="yellow bar"></div>
            <div class="green bar"></div>
        </div>
        `

    const aiTemplate = `
        <div class="title">
            <div class="ui {{color}} label">{{rating}}</div> {{filename}}:{{function_name}} <i class="dropdown icon"></i>
        </div>
        <div class="content">
            <h4 class="ui horizontal divider header">
            <i class="barcode icon"></i>
                Your code
            </h4>
            <pre>{{code}}</pre>
            <h4 class="ui horizontal divider header">
            <i class="brain icon"></i>
                {{model}}
            </h4>
            <p>{{ret_val}}</p>
            <button class="ui primary basic button copy-button">Improve this with AI</button>
        </div>
    `;
    const ai_container = document.getElementById("ai-container");

    ai_container.innerHTML = progressBar;

    ai_data.forEach(d => {
        let optimizationHTML = aiTemplate
            // replacer functions are used so that "$&", "$'" etc. in the data are not interpreted as replacement patterns
            .replace("{{function_name}}", () => escapeString(d.name))
            .replace("{{rating}}", () => escapeString(d.rating))
            .replace("{{filename}}", () => escapeString(d.filename))
            .replace("{{code}}", () => escapeString(d.code))
            .replace("{{model}}", () => escapeString(d.model))
            .replace("{{color}}", () => escapeString(d.color))
            .replace("{{ret_val}}", () => escapeString(d.ret_val || '').replace(/\n/g, '<br>'))

        const optimizationElement = document.createElement("div");
        optimizationElement.classList.add("ui", "styled","fluid", "accordion");
        optimizationElement.innerHTML = optimizationHTML;
        ai_container.appendChild(optimizationElement);

    });

    $('#ai_progress').progress();

    $('body').on('click', '.copy-button', async function() {
        var code = $(this).closest('.content').find('pre').text();
        try {
            await copyTextToClipboard('You are a world class programmer. Please improve:' + code); // TODO: Refactor to use central function in main.js
            showNotification('Code copied', 'The code has been copied to the clipboard.', 'success')
        } catch (err) {
            showNotification('Copy failed', `Could not copy the code to the clipboard: ${err}`);
        }
    });

}

// Resolves once the text is in the clipboard and rejects otherwise, so callers can report the real outcome
async function copyTextToClipboard(text) {
    if (navigator.clipboard) {
        try {
            await navigator.clipboard.writeText(text);
        } catch (err) {
            console.error("Failed to copy text: ", err);
            throw err;
        }
    } else {
        // Fallback for older browsers
        var textArea = $('<textarea>');
        $('body').append(textArea);
        textArea.val(text).select();
        const copied = document.execCommand('copy');
        textArea.remove();
        if (!copied) throw new Error('document.execCommand("copy") was rejected by the browser');
    }
}

const fetchTimelineMetrics = async (run_id) => {
    let metrics = null;
    try {
        metrics = await makeAPICall('/v1/measurements/metrics/' + run_id)
    } catch (err) {
        showNotification('Could not get metrics from API', err);
    }
    return metrics?.data;
}

// Returns {data, downsampled}. Without a time window the whole run is fetched.
// data is empty if the metric has no measurements and the return value is null if the request failed
const fetchTimelineData = async (run_id, metric_name, start_time=null, end_time=null) => {
    let url = `/v1/measurements/single/${run_id}?metric=${encodeURIComponent(metric_name)}`;

    // The average of the selection must be calculated over all values, so we cannot downsample then
    if (localStorage.getItem('time_series_avg') !== 'true') {
        url = `${url}&buckets=${TIMELINE_BUCKETS}`;
        if (start_time != null) url = `${url}&start_time=${start_time}&end_time=${end_time}`;
    }

    try {
        const measurements = await makeAPICall(url);
        return {data: measurements.data, downsampled: measurements.downsampled === true};
    } catch (err) {
        if (err instanceof APIHTTPError && err.status === 204) {
            return {data: [], downsampled: false};
        }
        showNotification(`Could not get stats data for metric ${metric_name} from API`, err);
        return null;
    }
}

const fetchAndShowTimelineCharts = async (run_id) => {
    document.querySelector('#api-loader').classList.remove('hidden');
    document.querySelector('#loader-question').remove();

    const [metric_names, timeline_notes] = await Promise.all([
        fetchTimelineMetrics(run_id),
        fetchTimelineNotes(run_id)
    ]);

    document.querySelector('#api-loader').remove();

    if (metric_names == null) {
        document.querySelector('#message-chart-load-failure').classList.remove('hidden');
        return
    }

    // Every metric gets its chart with a loader right away. The data of a chart is only fetched when the chart comes
    // close to the viewport. The requests run one after the other, so the charts the user looks at come first
    const timelines = metric_names.map(metric_name => ({
        metric_name,
        chart: createTimelineChart(metric_name),
        overview: null,
        detail_window: null,
        request_counter: 0,
    }));

    const queue = [];
    let queue_running = false;
    const runQueue = async () => {
        if (queue_running) return;
        queue_running = true;
        while (queue.length > 0) {
            const timeline = queue.shift();
            try {
                await loadTimelineChart(run_id, timeline, timeline_notes);
            } catch (err) { // one broken chart must not stop the queue for the others
                console.error(`Could not render timeline chart for metric ${timeline.metric_name}`, err);
                showTimelineChartMessage(timeline.chart, 'Could not render data');
            }
        }
        queue_running = false;
    };

    const observer = new IntersectionObserver((entries) => {
        entries.forEach(entry => {
            if (!entry.isIntersecting) return;
            observer.unobserve(entry.target);
            queue.push(timelines.find(timeline => timeline.chart.getDom() === entry.target));
            runQueue();
        });
    }, {rootMargin: '400px 0px'});
    timelines.forEach(timeline => observer.observe(timeline.chart.getDom()));

    $(window).on('resize', () => { // set callback when ever the user changes the viewport. Adds to and does not replace other resize handlers
        timelines.forEach(timeline => {
            timeline.chart.resize();
        })
    });

    // after all charts instances have been placed
    // the flexboxes might have rearranged. We need to trigger resize
    setTimeout(function(){console.log("Resize"); window.dispatchEvent(new Event('resize'))}, 500);
}



// Templates for usage scenario dependencies
const dependencies_templates = {
    scopeAccordion: `
        <div class="ui accordion container-dependencies">
            {{accordion_items}}
        </div>
    `,

    accordionItem: `
        <div class="title">
            <i class="dropdown icon"></i>
            {{scopeDisplayName}} Packages ({{totalDeps}} packages)
        </div>
        <div class="content">
            {{scopeMetadata}}
            {{depsTable}}
        </div>
    `,

    scopeMetadata: `
        <div>
            {{metadataContent}}
        </div>
    `,

    depsTable: `
        <table class="ui celled compact table">
            <thead>
                <tr>
                    <th>Name</th>
                    <th>Version</th>
                    <th>Hash</th>
                </tr>
            </thead>
            <tbody>
                {{tableRows}}
            </tbody>
        </table>
    `,

    depsTableRow: `
        <tr>
            <td>{{depName}}</td>
            <td>{{version}}</td>
            <td><code title="{{fullHash}}">{{truncatedHash}}</code></td>
        </tr>
    `,

    noDepsMessage: `<div class="ui message">{{message}}</div>`
};

function renderUsageScenarioDependencies(container_name, dependency_data) {

    if (dependency_data == null || dependency_data?.[container_name] == null) {
        return '<em>No dependency information available</em>';
    }

    const container_dependencies = dependency_data[container_name];
    const container_data = container_dependencies['source'] || {};

    const package_managers = Object.keys(container_dependencies).filter(key => key !== 'source');

    let package_manager_content = '';

    if (package_managers.length > 0) {
        const accordion_items = buildPackageManagerAccordionItems(package_managers, container_dependencies);

        package_manager_content = fillTemplate(dependencies_templates.scopeAccordion, { accordion_items });
    } else {
        package_manager_content = fillTemplate(dependencies_templates.noDepsMessage, { message: '<em>No package dependencies found</em>' });
    }

    return package_manager_content;

}

function buildSingleAccordionItem(packageManager, displayName, data, parentData) {
    const dependencies = data.dependencies || {};
    const dependenciesArray = Object.entries(dependencies).map(([name, pkgData]) => ({
        name: name,
        version: pkgData.version || 'N/A',
        type: packageManager,
        hash: pkgData.hash || 'N/A'
    }));
    const totalDeps = dependenciesArray.length;

    // Build metadata content
    let metadataContent = '';
    if (data.scope) {
        metadataContent += `<strong>Scope:</strong> ${escapeString(data.scope)}<br>`;
    }
    if (data.location) {
        metadataContent += `<strong>Location:</strong> ${escapeString(data.location)}<br>`;
    }
    if (parentData.php_version) {
        metadataContent += `<strong>PHP Version:</strong> ${escapeString(parentData.php_version)}<br>`;
    }
    if (parentData.node_version) {
        metadataContent += `<strong>NodeJS Version:</strong> ${escapeString(parentData.node_version)}<br>`;
    }
    if (parentData.python_version) {
        metadataContent += `<strong>Python Version:</strong> ${escapeString(parentData.python_version)}<br>`;
    }
    if (data.hash) {
        metadataContent += `<strong>Hash:</strong> <code>${escapeString(data.hash)}</code><br>`;
    }

    const packageManagerMetadata = metadataContent ?
        fillTemplate(dependencies_templates.scopeMetadata, { metadataContent }) : '';

    let depsTable = '';
    if (totalDeps > 0) {
        const tableRows = buildDependencyTableRows(dependenciesArray);
        depsTable = fillTemplate(dependencies_templates.depsTable, { tableRows });
    } else {
        depsTable = fillTemplate(dependencies_templates.noDepsMessage, { message: '<em>No dependencies found</em>' });
    }

    return fillTemplate(dependencies_templates.accordionItem, {
        scopeDisplayName: escapeString(displayName),
        totalDeps,
        scopeMetadata: packageManagerMetadata,
        depsTable,
    });
}

function buildPackageManagerAccordionItems(package_managers, container_dependencies) {
    let accordion_items = '';

    package_managers.forEach(packageManager => {
        const packageManagerData = container_dependencies[packageManager];

        // Check if this is a mixed-scope with multiple locations
        if (packageManagerData.locations) {
            // Handle mixed-scope with multiple locations
            for (const [location, locationData] of Object.entries(packageManagerData.locations)) {
                const scope = locationData.scope || 'unknown';
                const displayName = `${packageManager} (${scope})`;
                const dataWithLocation = { ...locationData, location: location };
                accordion_items += buildSingleAccordionItem(packageManager, displayName, dataWithLocation, packageManagerData);
            }
        } else {
            // Handle system or project scope with direct dependencies
            accordion_items += buildSingleAccordionItem(packageManager, packageManager, packageManagerData, packageManagerData);
        }
    });

    return accordion_items;
}

function buildDependencyTableRows(packages) {
    let tableRows = '';

    packages.forEach(pkg => {
        const version = escapeString(pkg.version || 'N/A');
        const depHash = pkg.hash || 'N/A';
        const truncatedHash = depHash !== 'N/A' ? depHash.substring(0, 12) + '...' : 'N/A';

        const row = fillTemplate(dependencies_templates.depsTableRow, {
            depName: escapeString(pkg.name || 'N/A'),
            version,
            fullHash: escapeString(depHash),
            truncatedHash: escapeString(truncatedHash),
        });

        tableRows += row;
    });

    return tableRows;
}


/* Chart starting code*/
$(document).ready( () => {
    (async () => {

        $('.run-data-tabs .item').tab({childrenOnly: true, context: '.run-data-container'}); // activate tabs for run data
        $('.analytics-tabs .item').tab({childrenOnly: true, context: '.analytics-tab-container'}); // activate tabs for analytics
        $('.ui.accordion').accordion();

        let url_params = getURLParams();

        if(url_params['id'] == null || url_params['id'] == '' || url_params['id'] == 'null') {
            showNotification('No run id', 'ID parameter in URL is empty or not present. Did you follow a correct URL?');
            return;
        }

        if (!isValidUUID(url_params['id'])) {
            showNotification('Invalid run id', 'ID parameter in URL is not a valid run ID. Did you follow a correct URL?');
            return;
        }

        const run_id = url_params['id'];

        // run all without await, as they have no blocking visuals or depended upon changes
        fetchAndFillNetworkIntercepts(run_id);
        fetchAndFillAIData(run_id);
        fetchWarningsForRuns([run_id]).then(fillWarnings);
        fetchAndFillRunData(run_id).then((run_data) => {
            // optimizations are opt-in. Only fetch them if the run was started with --optimizations.
            // Legacy runs (pre opt-in) have no `optimizations` key. For them we fetch unless skip_optimizations was set.
            const runner_arguments = run_data?.runner_arguments;
            if (runner_arguments?.optimizations === true
                || (runner_arguments?.optimizations === undefined && runner_arguments?.skip_optimizations !== true)) {
                fetchAndFillOptimizationsData(run_id);
            } else {
                document.querySelector('#optimizationsContainer').insertAdjacentHTML('beforeend', '<div class="ui info message">Optimizations were not enabled for this run. Use <code>--optimizations</code> in the CLI or activate them in your user settings to get them.</div>');
            }
        });

        (async () => { // since we need to wait for fetchAndFillPhaseStatsData we wrap in async so later calls cann already proceed
            const phase_stats = await fetchAndFillPhaseStatsData(run_id);
            renderBadges(run_id, phase_stats?.data?.data?.['[RUNTIME]']?.data); // phase_stats can be empty when returned if run is broken or not done. thus the safe access
        })();


        if (localStorage.getItem('fetch_time_series') === 'true') {
            fetchAndShowTimelineCharts(run_id);
        } else {
            document.querySelector('#fetch-time-series').addEventListener('click', () => fetchAndShowTimelineCharts(run_id));
        }
    })();
});
