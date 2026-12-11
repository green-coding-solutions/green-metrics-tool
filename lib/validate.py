#!/usr/bin/env python3

'''
This script can validate the current machines energy profile
when a control workload is given.

It will do so by running the workload and comparing the new run to the last `comparison_window`
runs of the same workload it can find in the database for this machine (the reference runs).

For every configured phase, metric and detail_name two checks are done:
- Noise gate: The STDDEV of the reference runs must not exceed `max_stddev`. Only a tight reference
  makes the following test meaningful and it characterizes the noise of the measurement setup.
- Deviation: A prediction-interval t-test checks if the new run is significantly different from the
  reference runs. It only fails if it is significant (p < `significance_level`) AND the deviation
  from the reference mean is larger than `max_deviation`. Without the latter a very stable machine
  would fail on tiny, irrelevant shifts.

A metric can be set to `warn_only: True`. Its failing checks are then only written to the error log
and do not fail the validation.

The configuration decides which phases and metrics to take into account. We recommend using only
energy / power metrics.

However if your workload also incorporates an SCI value it makes sense to also have that integrated
as it also tries to compare the throughput of the machine then.

There is intentionally no comparison against a fixed "golden" baseline or against runs from long ago.
OS updates constantly change the baseline of the system, so a stored baseline makes no sense.
A machine must always be looked at in its timeline context and never by comparing two points in time.
For the same reason runs that failed validation stay in the reference window.

This script is designed to be run manually via direct call or to be utilized as includes in the client.py

'''

import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

from collections import defaultdict

from lib.global_config import GlobalConfig
from lib.db import DB
from lib.terminal_colors import TerminalColors
from lib import error_helpers
from lib.stats_helpers import prediction_interval_p_value

VALIDATION_TYPES = ('relative', 'absolute')


class ValidationWorkloadError(RuntimeError):
    pass

class ValidationWorkloadConfigError(ValueError):
    pass


def check_control_workload_config(cwl):
    def fail(message):
        raise ValidationWorkloadConfigError(f"Invalid cluster.client.control_workload config: {message}\nSee config.yml.example for the expected format.")

    if not isinstance(cwl, dict):
        fail('control_workload must be a dictionary')

    if legacy_keys := [key for key in ('phase', 'metrics', 'threshold') if key in cwl]:
        fail(f"The keys {legacy_keys} are not supported anymore. Metrics are now configured per phase under 'phases' with 'type', 'max_stddev' and 'max_deviation'.")

    for key in ('name', 'uri', 'filename', 'branch'):
        if not isinstance(cwl.get(key), str) or not cwl[key]:
            fail(f"'{key}' must be a non-empty string")

    comparison_window = cwl.get('comparison_window')
    if not isinstance(comparison_window, int) or isinstance(comparison_window, bool) or comparison_window < 2:
        fail("'comparison_window' must be an integer >= 2")

    significance_level = cwl.get('significance_level')
    if not isinstance(significance_level, (int, float)) or isinstance(significance_level, bool) or not 0 < significance_level < 1:
        fail("'significance_level' must be a number between 0 and 1 (exclusive)")

    phases = cwl.get('phases')
    if not isinstance(phases, dict) or not phases:
        fail("'phases' must be a non-empty dictionary of phase names (e.g. '004_[RUNTIME]') to metrics")

    for phase, metrics in phases.items():
        if not isinstance(metrics, dict) or not metrics:
            fail(f"Phase '{phase}' must be a non-empty dictionary of metrics")
        for metric, settings in metrics.items():
            if not isinstance(settings, dict):
                fail(f"Metric '{metric}' in phase '{phase}' must be a dictionary with 'type', 'max_stddev' and 'max_deviation'")
            if settings.get('type') not in VALIDATION_TYPES:
                fail(f"Metric '{metric}' in phase '{phase}' has unknown type '{settings.get('type')}'. Must be one of {VALIDATION_TYPES}")
            for key in ('max_stddev', 'max_deviation'):
                value = settings.get(key)
                if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
                    fail(f"Metric '{metric}' in phase '{phase}' must have '{key}' as a number >= 0")
            if 'warn_only' in settings and not isinstance(settings['warn_only'], bool):
                fail(f"Metric '{metric}' in phase '{phase}' must have 'warn_only' as a boolean")
            if unknown_keys := set(settings.keys()) - {'type', 'max_stddev', 'max_deviation', 'warn_only'}:
                fail(f"Metric '{metric}' in phase '{phase}' has unknown keys {sorted(unknown_keys)}")


def get_last_control_runs_values(uri, filename, branch, machine_id, comparison_window, phases):
    # Fetches the last X+1 control runs. Position 1 is the run to validate, all others are the reference runs.
    # Runs that failed validation are intentionally still included. See docstring at top of file
    # LEFT JOIN so that the newest run is also returned if it has none of the configured metrics
    query = """
        WITH last_runs AS (
            SELECT id, ROW_NUMBER() OVER (ORDER BY created_at DESC) AS position
            FROM runs
            WHERE
                uri = %s
                AND filename = %s
                AND branch = %s
                AND machine_id = %s
                AND end_measurement IS NOT NULL
                AND failed != TRUE
                AND archived != TRUE
            ORDER BY created_at DESC
            LIMIT %s
        ) SELECT
            lr.id AS run_id, lr.position, ps.phase, ps.metric, ps.detail_name, ps.value, ps.unit
          FROM last_runs AS lr
          LEFT JOIN phase_stats AS ps ON
            ps.run_id = lr.id
            AND ps.phase IN ($phases_replace)
            AND ps.metric IN ($metrics_replace)
    """
    metrics = sorted({metric for phase_metrics in phases.values() for metric in phase_metrics})

    query = query.replace('$phases_replace', ', '.join(['%s'] * len(phases)))
    query = query.replace('$metrics_replace', ', '.join(['%s'] * len(metrics)))

    params = (uri, filename, branch, machine_id, comparison_window + 1, *phases.keys(), *metrics)
    return DB().fetch_all(query=query, params=params, fetch_mode='dict')


def run_workload(name, uri, filename, branch):
    config = GlobalConfig().config

    # Imported here and not at the top, as it pulls in pandas, numpy etc. which cron/client.py should not
    # carry while it waits for the isolated measurement process. See lib/process_isolation.py
    from lib.scenario_runner import ScenarioRunner # pylint: disable=import-outside-toplevel

    runner = ScenarioRunner(
        name=name,
        uri=uri,
        uri_type='URL',
        filename=filename,
        branch=branch,
        skip_unsafe=True,
        dev_no_system_checks=False,
        full_docker_prune=config['cluster']['client']['full_docker_prune'],
        docker_prune=config['cluster']['client']['docker_prune'],
        job_id=None,
        user_id=0, # User id 0 is the [GMT-SYSTEM] user
        measurement_system_check_threshold=2, # will also fail on WARN
        measurement_flow_process_duration=1800,
        measurement_total_duration=1800,
    )
    # Start main code. Only URL is allowed for cron jobs
    return runner.run()


def _relative(value, reference_mean):
    if reference_mean != 0:
        return value / abs(reference_mean)
    return 0.0 if value == 0 else float('inf')


def validate_workload(cwl, machine_id, expected_run_id=None):
    # Validates the newest control workload run against the ones before it.
    # expected_run_id guards against validating another run than the one just measured
    # Imported here and not at the top, as cron/client.py should not carry numpy. Call this function
    # through lib/process_isolation.py::run_isolated from long-running processes
    import numpy as np # pylint: disable=import-outside-toplevel

    data = get_last_control_runs_values(cwl['uri'], cwl['filename'], cwl['branch'], machine_id, cwl['comparison_window'], cwl['phases'])

    new_run_ids = {row['run_id'] for row in data if row['position'] == 1}
    if not new_run_ids:
        raise ValidationWorkloadError(f"No finished control workload run found for machine {machine_id}")
    new_run_id = new_run_ids.pop()
    if expected_run_id is not None and str(new_run_id) != str(expected_run_id):
        raise ValidationWorkloadError(f"Newest control workload run is {new_run_id}, but expected {expected_run_id}")

    new_values = {}
    reference_values = defaultdict(list)
    units = {}
    for row in data:
        if row['phase'] is None: # run has none of the configured metrics
            continue
        key = (row['phase'], row['metric'], row['detail_name'])
        units[key] = row['unit']
        if row['position'] == 1:
            new_values[key] = row['value']
        else:
            reference_values[key].append(row['value'])

    failed = False
    warnings = []
    info_string_acc = []
    significance_level = cwl['significance_level']

    for phase, metrics in cwl['phases'].items():
        for metric, settings in metrics.items():
            warn_only = settings.get('warn_only', False)
            level = 'Warning (warn_only)' if warn_only else 'Error'

            # Returns True if the reported check fails the validation, False if it is only a warning
            def report(text, context, warn_only=warn_only):
                info_string_acc.append(text)
                if warn_only:
                    warnings.append(f"{context}: {text.strip()}")
                    return False
                return True

            keys = sorted(key for key in new_values if key[0] == phase and key[1] == metric)
            if not keys:
                failed |= report(f"{phase} {metric}:\n\t=> {level}! Metric not found in run {new_run_id}. Is the metric provider enabled?", f"{phase} {metric}")
                continue

            relative = settings['type'] == 'relative'

            for key in keys:
                detail_name = key[2]
                unit = units[key]
                new_value = new_values[key]
                reference = reference_values.get(key, [])

                if len(reference) < 2:
                    info_string_acc.append(f"{phase} {metric} {detail_name}:\n\tnew {new_value} {unit} | Only {len(reference)} reference value(s) found. Need at least 2. Skipping check.")
                    continue

                # We are using now the STDDEV of the sample for two reasons:
                # It is required by the Blue Angel for Software
                # We got many debates that in cases where the average is only estimated through measurements and is not absolute
                # one MUST use the sample STDDEV.
                # Still one could argue that one does not want to characterize the measured software but rather the measurement setup
                # it is safer to use the sample STDDEV as it is always higher
                reference_mean = np.mean(reference).item()
                reference_stddev = np.std(reference, ddof=1).item()
                deviation = new_value - reference_mean
                p_value = prediction_interval_p_value(reference, new_value)

                stddev_rel = _relative(reference_stddev, reference_mean)
                deviation_rel = _relative(deviation, reference_mean)

                info_string_acc.append(
                    f"{phase} {metric} {detail_name}:\n\t"
                    f"reference {round(reference_mean, 2)} +/- {round(reference_stddev, 2)} {unit} ({round(stddev_rel*100, 2)} %, n={len(reference)}) | "
                    f"new {new_value} {unit} | deviation {round(deviation, 2)} {unit} ({round(deviation_rel*100, 2)} %) | "
                    f"p-value {'n/a' if p_value is None else round(p_value, 4)}"
                )

                stddev_check = stddev_rel if relative else reference_stddev
                if stddev_check > settings['max_stddev']:
                    failed |= report(f"\t=> {level}! STDDEV of reference runs {round(stddev_check, 4)} exceeds max_stddev of {settings['max_stddev']} ({settings['type']}).", f"{phase} {metric} {detail_name}")

                deviation_check = abs(deviation_rel) if relative else abs(deviation)
                if p_value is not None and p_value < significance_level and deviation_check > settings['max_deviation']:
                    failed |= report(f"\t=> {level}! New run is significantly different (p-value {round(p_value, 4)} < {significance_level}) and deviation {round(deviation_check, 4)} exceeds max_deviation of {settings['max_deviation']} ({settings['type']}).", f"{phase} {metric} {detail_name}")

    if warnings:
        error_helpers.log_error('Workload Validation: Metrics with warn_only failed their checks. Validation is not failed for these.',
            warnings='\n'.join(warnings),
            machine=GlobalConfig().config['machine']['description'],
            machine_id=machine_id,
            run_id=new_run_id,
        )

    if failed:
        print(TerminalColors.FAIL, 'Aborting!', TerminalColors.ENDC)
        raise ValidationWorkloadError("\n".join(info_string_acc))
    print(TerminalColors.OKGREEN, 'Machine is operating normally. Control workload within limits.', TerminalColors.ENDC)

    return info_string_acc

def is_validation_needed(machine_id, duration):
    query = '''
        SELECT id
        FROM client_status
        WHERE
            status_code = 'measurement_control_end'
            AND EXTRACT(EPOCH FROM CURRENT_TIMESTAMP - created_at) < %s
            AND machine_id = %s
        ORDER BY created_at DESC
    '''
    data = DB().fetch_one(query=query, params=(duration, machine_id))
    return data is None or data == []

if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('--skip-run', action='store_true', help='Skips running a workload and will just validate the newest control workload run')

    args = parser.parse_args()

    config_main = GlobalConfig().config
    client = config_main['cluster']['client']
    cwl_main = client['control_workload']
    check_control_workload_config(cwl_main)

    run_id_main = None # validates the newest control workload run
    if not args.skip_run:
        run_id_main = run_workload(cwl_main['name'], cwl_main['uri'], cwl_main['filename'], cwl_main['branch'])

    message = validate_workload(cwl_main, config_main['machine']['id'], expected_run_id=run_id_main)
    print('validate_workload returned:\n', '\n'.join(message))
