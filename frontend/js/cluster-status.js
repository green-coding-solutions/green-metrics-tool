"use strict";

async function deleteSystemLog(e){
    e.preventDefault()
    const log_id = this.getAttribute('data-log-id');
    try {
        await makeAPICall('/v1/system-log', {log_id: parseInt(log_id), action: 'delete'}, null, true)
        $('#system-logs-table').DataTable().row(this.closest('tr')).remove().draw();
        showNotification('Log deleted', 'System log entry deleted successfully', 'success');
    } catch (err) {
        showNotification('Could not delete log', err);
    }
    return false;
};

async function cancelJob(e){
    e.preventDefault()
    const job_id = this.getAttribute('data-job-id');
    try {
        await makeAPICall('/v1/job', {job_id: job_id, action: 'cancel'}, null, true)
        // update the DataTables data and not only the cells, so that the state filter and sorting see the new state.
        // The renderers then also replace the cancel link
        const dt_row = $('#jobs-table').DataTable().row(this.closest('tr'));
        const row_data = dt_row.data();
        row_data[8] = 'CANCELLED';
        dt_row.data(row_data).draw(false);

        const jobs_state_filter = document.getElementById('jobs-state-filter');
        if (![...jobs_state_filter.options].some((option) => option.value === 'CANCELLED')) {
            jobs_state_filter.appendChild(new Option('CANCELLED', 'CANCELLED'));
        }
        showNotification('Job cancelled', 'Job has been cancelled successfully', 'success');
    } catch (err) {
        showNotification('Could not cancel job', err);
    }
    return false; // bc link click
};

async function fetchSystemLogs(level) {
    const query = level ? `?level=${encodeURIComponent(level)}` : '';
    try {
        return (await makeAPICall(`/v1/system-logs${query}`))?.data ?? [];
    } catch (err) {
        if (err instanceof APIHTTPError && err.status === 204) return []; // no logs for this level
        throw err;
    }
}

// Shades per level, so that all error bars read as red and all warning bars as orange
const SYSTEM_LOG_COLORS = {
    error: ['#db2828', '#a01c1c', '#f06c6c', '#6b1010'],
    warning: ['#f2711c', '#fbbd08', '#c2570f', '#ffd76e', '#8f3f0a', '#e8a33d'],
};

// HTTP status codes ascending, 'other' last
const compareSystemLogLabels = (a, b) => (a === 'other') - (b === 'other') || a.localeCompare(b);

async function renderSystemLogsChart() {
    let stats = null;
    try {
        stats = (await makeAPICall('/v1/system-logs/stats'))?.data;
    } catch (err) {
        showNotification('Could not get system log statistics from API', err);
        return;
    }
    if (!stats) return;

    const days = stats.days;
    const day_index = Object.fromEntries(days.map((day, i) => [day, i]));
    const series_data = {error: {}, warning: {}}; // level => label => count per day. Only combinations present get a bar

    stats.counts.forEach(([day, label, errors, warnings]) => {
        const i = day_index[day];
        if (i === undefined) return;
        [['error', errors], ['warning', warnings]].forEach(([level, count]) => {
            if (count === 0) return;
            series_data[level][label] ??= days.map(() => 0); // days without logs for this label stay zero
            series_data[level][label][i] += count;
        });
    });

    const series = [];
    ['error', 'warning'].forEach(level => {
        Object.keys(series_data[level]).sort(compareSystemLogLabels).forEach((label, i) => {
            const colors = SYSTEM_LOG_COLORS[level];
            series.push({
                name: `${level === 'error' ? 'Error' : 'Warning'} ${label}`,
                type: 'bar',
                stack: 'system_logs', // one stacked bar per day
                data: series_data[level][label],
                itemStyle: {color: colors[i % colors.length]},
                label: {show: true, position: 'inside', formatter: (p) => p.value === 0 ? '' : p.value}, // empty segments must not show a 0
            });
        });
    });

    const chart = echarts.init(document.getElementById('system-logs-chart'));
    chart.setOption({
        title: {text: 'System logs per day by level and label', top: 0, padding: [0, 5]}, // pinned to the top so the legend below does not overlap
        tooltip: {trigger: 'axis', axisPointer: {type: 'shadow'}},
        legend: {data: series.map(s => s.name), top: 35},
        grid: {left: 50, right: 20, top: 85},
        xAxis: {type: 'category', data: days},
        yAxis: {type: 'value', minInterval: 1},
        series: series,
    });
    window.addEventListener('resize', () => chart.resize());
}

$(document).ready(function () {
    (async () => {

        let machines_data = null;
        let jobs_data = null;

        await getClusterStatus();

        try {
            machines_data = await makeAPICall('/v1/machines')
        } catch (err) {
            showNotification('Could not get machines data from API', err); // we do not return here, as empty data is an OK response
        }

        try {
            jobs_data = await makeAPICall('/v2/jobs')
        } catch (err) {
            showNotification('Could not get jobs data from API', err); // we do not return here, as empty data is an OK response
        }

        const system_logs_level_filter = document.getElementById('system-logs-level-filter');
        let system_logs_data = null;
        let system_logs_access = true;
        try {
            system_logs_data = await fetchSystemLogs(system_logs_level_filter.value)
        } catch (err) {
            if (err instanceof APIHTTPError && err.status === 401) {
                system_logs_access = false;
                document.getElementById('system-logs-section').style.display = 'none';
                document.getElementById('system-logs-no-access').style.display = '';
            } else {
                showNotification('Could not get system logs from API', err);
            }
        }

        $('#machines-table').DataTable({
            data: machines_data?.data,
            searching: false,
            columns: [
                { data: 0, title: 'ID'},
                { data: 1, title: 'Name', render: (el) => escapeString(el)},
                { data: 2, title: 'Available', render: function(el) {
                    return (el == true) ? '<i class="ui label mini empty green circular"></i>': '<i class="ui label mini empty red circular"></i>';
                }},
                { data: 5, title: 'Jobs processing'},
                { data: 3, title: 'State', render: function(el) {
                    switch (el) {
                            case 'job_no': return `${escapeString(el)} <span data-inverted data-tooltip="No job currently in queue"><i class="ui question circle icon fluid"></i></span>`;
                            case 'job_start': return `${escapeString(el)} <span data-inverted data-tooltip="Current job has started"><i class="ui question circle icon fluid"></i></span>`;
                            case 'job_error': return `${escapeString(el)} <span data-inverted data-tooltip="Last job failed"><i class="ui question circle icon fluid"></i></span>`;
                            case 'job_interrupt': return `${escapeString(el)} <span data-inverted data-tooltip="Job was interrupted. This means the machine will be rebooted soon or is currently being serviced"><i class="ui question circle icon fluid"></i></span>`;
                            case 'job_end': return `${escapeString(el)} <span data-inverted data-tooltip="Current job ended"><i class="ui question circle icon fluid"></i></span>`;
                            case 'configuration_error': return `${escapeString(el)} <span data-inverted data-tooltip="An error with the configuration or configuration guards was encountered. This can resolve on its own when machine cools down or becomes more idle but needs intervention when happens repeatedly"><i class="ui question circle icon fluid"></i></span>`;
                            case 'maintenance_start': return `${escapeString(el)} <span data-inverted data-tooltip="Maintenance after the job has started"><i class="ui question circle icon fluid"></i></span>`;
                            case 'maintenance_end': return `${escapeString(el)} <span data-inverted data-tooltip="Maintenance after the job has finished"><i class="ui question circle icon fluid"></i></span>`;
                            case 'maintenance_error': return `${escapeString(el)} <span data-inverted data-tooltip="Maintenance after the job has failed"><i class="ui question circle icon fluid"></i></span>`;
                            case 'measurement_control_start': return `${escapeString(el)} <span data-inverted data-tooltip="Periodic Measurement Control job has started"><i class="ui question circle icon fluid"></i></span>`;
                            case 'cooldown': return `${escapeString(el)} <span data-inverted data-tooltip="Machine is currently cooling down to base temperature"><i class="ui question circle icon fluid"></i></span>`;
                            case 'measurement_control_error': return `${escapeString(el)} <span data-inverted data-tooltip="Last periodic Measurement Control job has failed"><i class="ui question circle icon fluid"></i></span>`;
                            case 'measurement_control_end': return `${escapeString(el)} <span data-inverted data-tooltip="Periodic Measurement Control job has finished"><i class="ui question circle icon fluid"></i></span>`;
                            case 'reboot': return `${escapeString(el)} <span data-inverted data-tooltip="Machine is rebooting"><i class="ui question circle icon fluid"></i></span>`;
                            case 'suspend': return `${escapeString(el)} <span data-inverted data-tooltip="Machine is in suspend to save energy and will start when jobs are submitted"><i class="ui question circle icon fluid"></i></span>`;
                            case 'poweroff': return `${escapeString(el)} <span data-inverted data-tooltip="Machine is powered off to save energy and will start when jobs are submitted"><i class="ui question circle icon fluid"></i></span>`;
                            case undefined: // fallthrough
                            case null: return '-';
                    }
                    return escapeString(el);
                }},
                { data: 6, title: 'GMT version', render: function(el, type, row) {
                    if (el == null) return '-';

                    return `<a href="https://github.com/green-coding-solutions/green-metrics-tool/commit/${el}" title="${dateToYMD(new Date(row[7]), false, true)}">${`${escapeString(el.slice(0,3))}...${escapeString(el.slice(-3))}`}</a>`;

                }},
                { data: 13, title: 'Details', render: function(el, type, row) {
                    let timeline_link = '';
                    if (el?.cluster?.client?.control_workload != null) {
                        const cw = el.cluster.client.control_workload;
                        const params = new URLSearchParams();
                        params.set('uri', cw.uri ?? '');
                        params.set('branch', cw.branch ?? '');
                        params.set('machine_id', row[0]);
                        params.set('filename', cw.filename ?? '');
                        params.set('usage_scenario_variables', 'false');
                        const href = `/timeline.html?${params.toString().replace(/&/g, '&amp;')}`;
                        timeline_link = `<a title="Timeline Analysis" href="${href}" class="ui icon button no-wrap teal" target="_blank"><i class="ui icon clock"></i></a>`;
                    }
                    return `<div class="no-wrap"><button class="ui icon button show-machine-configuration"><i class="ui info icon"></i><span class="machine-configuration-details" style="display:none; ">${escapeString(JSON.stringify(el, undefined, 2))}</span></button>${timeline_link}</div>`;
                }},
                { data: 8, title: 'Base temp (°)'},
                { data: 9, title: 'Current temp (°)', render: (el) => el == null ? '-' : el},
                { data: 10, title: 'Expected cooldown time', render: function(el) {
                    return (el == null) ? 'awaiting info': `${Math.round(el/60)} Minutes`;
                }},
                { data: 11, title: 'Waiting Jobs'},
                { data: 13, title: 'Jobs queue update freq.', render: (el) => el?.cluster?.client?.sleep_time_no_job == null ? '-' : `${Math.round(el['cluster']['client']['sleep_time_no_job'] / 60)} Minutes` },
                { data: 12, title: 'Estimated waiting time', render: function(el, type, row) {
                    return (row[10] == null || row[12] == null) ? 'awaiting info' : `${Math.round(( (row[10]+row[12]) * row[11]) / 60)} Minutes`
                }},
                { data: 4, title: 'Updated at', render: (el) => el == null ? '-' : dateToYMD(new Date(el)) },
            ],
            deferRender: true,
            drawCallback: function(settings) {
                $('.show-machine-configuration').off('click').on('click', function(el) { // off() as drawCallback runs on every sort / page change
                        el.preventDefault();
                        $("#machine-configuration-details pre").text($(this).find('.machine-configuration-details').text())
                        $("#machine-configuration-details").removeClass("loading")
                        $('#machine-configuration').modal('show');
                    })
            },
            order: [[2, 'asc']], // API also orders, but we need to indicate order for the user
        });

        const jobs_table = $('#jobs-table').DataTable({
            data: jobs_data?.data,
            columns: [
                { data: 0, title: 'ID'},
                { data: 2, title: 'Name', render: (name, type, row) => row[1] == null ? escapeString(name) : `<a href="/stats.html?id=${row[1]}">${escapeString(name)}</a>`  },
                { data: 3, title: 'Url', render: (el) => `<span class="left-side-ellipsis long-ellipsis" title="${escapeString(el)}">${escapeString(el)}</span>`},
                {
                    data: 4,
                    title: 'Filename',
                    render: function(el, type, row) {
                        const usage_scenario_variables = Object.entries(row[5]).map(([k, v]) => `<span class="ui label">${escapeString(k)}=${escapeString(displayUsageScenarioVariableValue(k, v))}</span>`);
                        return `${escapeString(el)} ${usage_scenario_variables.join(' ')}`
                    }},
                { data: 6, title: 'Branch', render: (el) => escapeString(el)},
                { data: 7, title: 'Machine', render: (el) => escapeString(el)},
                { data: 8, title: 'State', class: "job-state", render: (el) => escapeString(el)},
                { data: 10, title: 'Created at', render: (el) => el == null ? '-' : dateToYMD(new Date(el)) },
                { data: 9, title: 'Updated at', render: (el) => el == null ? '-' : dateToYMD(new Date(el)) },
                { data: 8,  title: '-', class: "job-action",  render: (el, type, row) => {
                    if (el == 'WAITING') {
                        return `<a class="cancel-job" data-job-id="${row[0]}"><i class="ui large icon red times circle"></i></a>`
                    } else {
                        return `<i class="ui large icon grey minus"></i>`
                    }
                } },
            ],
            deferRender: true,
            order: [[7, 'desc']], // API also orders, but we need to indicate order for the user
            drawCallback: function(settings) {
                document.querySelectorAll('.cancel-job').forEach(el => {
                    el.removeEventListener('click', cancelJob)
                    el.addEventListener('click', cancelJob)
                })
            },
        });

        // Populate the state filter dropdown with the unique states present in the jobs queue
        const jobs_state_filter = document.getElementById('jobs-state-filter');
        const states = jobs_table.column(6).data().unique().sort().toArray();
        states.forEach(state => {
            if (state == null || state === '') return;
            const option = document.createElement('option');
            option.value = state;
            option.textContent = state;
            jobs_state_filter.appendChild(option);
        });
        jobs_state_filter.addEventListener('change', function() {
            // Exact-match search on the State column (anchored regex, no smart search)
            const value = this.value ? `^${this.value}$` : '';
            jobs_table.column(6).search(value, true, false).draw();
        });

        if (system_logs_access) await renderSystemLogsChart();

        const system_logs_table = $('#system-logs-table').DataTable({
            data: system_logs_data,
            columns: [
                { data: 0, title: 'ID'},
                { data: 1, title: 'Title', render: (el) => escapeString(el)},
                { data: 2, title: 'Message', render: (el, type, row) => {
                    const clipped_info = row[5] === true ? '<div class="ui mini orange label" title="This message is too long to display. Only the first 1,000,000 characters are shown.">Clipped to 1,000,000 characters</div>' : '';
                    return `${clipped_info}<pre class="system-log-message">${escapeString(el)}</pre>`;
                }},
                { data: 3, title: 'Level', render: (el) => escapeString(el)},
                { data: 6, title: 'Label', render: (el) => escapeString(el)},
                { data: 4, title: 'Created at', render: (el) => el == null ? '-' : dateToYMD(new Date(el))},
                { data: 0, title: '-', class: 'log-action', render: (el) =>
                    `<a class="delete-log" data-log-id="${el}"><i class="ui large icon red times circle"></i></a>`
                },
            ],
            deferRender: true,
            order: [[5, 'desc']], // Created at
            drawCallback: function() {
                document.querySelectorAll('.delete-log').forEach(el => {
                    el.removeEventListener('click', deleteSystemLog)
                    el.addEventListener('click', deleteSystemLog)
                })
            },
        });

        let system_logs_request_id = 0; // only the latest selection may fill the table, as responses can arrive out of order
        system_logs_level_filter.addEventListener('change', async function() {
            const request_id = ++system_logs_request_id;
            try {
                const data = await fetchSystemLogs(this.value);
                if (request_id !== system_logs_request_id) return;
                system_logs_table.clear().rows.add(data).draw();
            } catch (err) {
                if (request_id !== system_logs_request_id) return;
                showNotification('Could not get system logs from API', err);
            }
        });
        system_logs_level_filter.disabled = false;

    })();
});
