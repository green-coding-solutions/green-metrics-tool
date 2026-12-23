#!/usr/bin/env python3

import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

import bisect
import math
from decimal import Decimal
from io import StringIO

from lib.db import DB
from lib import error_helpers

MAX_POSTGRES_BIGINT = 2**63 - 1

def _is_carbon_intensity_metric(metric, unit):
    # Matched by naming convention (any provider under metric_providers/carbon/intensity/*/machine) instead of
    # an explicit list of provider names, so a newly added provider is picked up automatically. The unit check
    # excludes metrics like carbon_intensitylevel_electricitymaps_machine, which also matches the naming
    # convention but reports a categorical 1/2/3 'level' rather than an actual gCO2e/kWh value and must never
    # be used as the source for the SCI carbon math.
    return metric.startswith('carbon_intensity_') and metric.endswith('_machine') and unit == 'gCO2e/kWh'

# Metrics whose providers do not sample anything but emit a value that stays in effect until the next
# one, and pad it onto a time grid (metric_providers/carbon/intensity/helpers.py) so it looks like a
# sampled metric. _compute_metric_phase_stats() must treat such a step function differently at the
# phase boundaries. A new provider that pads this way must be registered here, just like every new
# metric must be registered in the MEAN / TOTAL mapping in build_and_store_phase_stats().
STEP_FUNCTION_METRICS = (
    'carbon_intensity_static_machine',
    'carbon_intensity_electricity_maps_machine',
    'carbon_intensity_elephant_machine',
    'carbon_intensitylevel_electricitymaps_machine',
)

def reconstruct_runtime_phase(run_id, runtime_phase_idx, excluded_metrics):
    # excluded_metrics cannot be reconstructed from the phase_stats table. See store_runtime_custom_metrics()

    # First we create averages for all types. This includes means and totals
    DB().query('''
        INSERT INTO phase_stats
            ("run_id", "metric", "detail_name", "phase", "value", "type", "max_value", "min_value", "sampling_rate_avg", "sampling_rate_max", "sampling_rate_95p", "unit", "created_at")

            SELECT
                run_id,
                metric,
                detail_name,
                %s,
                SUM(value),
                type,
                MAX(max_value),
                MIN(min_value),
                AVG(sampling_rate_avg), -- approx, but good enough for overview.
                MAX(sampling_rate_max),
                AVG(sampling_rate_95p), -- approx, but good enough for overview
                unit,
                NOW()
            FROM phase_stats
            WHERE run_id = %s AND phase NOT LIKE '%%[%%' AND hidden IS FALSE AND metric != ALL(%s::TEXT[])
            GROUP BY run_id, metric, detail_name, type, unit
            ORDER BY MAX(id) ASC
        ''', params=(f"{runtime_phase_idx:03}_[RUNTIME]", run_id, excluded_metrics))

    # now we need to actually fix the totals. This is done in a separate step as we could not reference the total phase
    # time for the runtime phases and their aggreagate value in one query

    result = DB().fetch_one(
        "SELECT value FROM phase_stats WHERE phase = %s AND run_id = %s AND metric = 'phase_time_syscall_system' AND detail_name = '[SYSTEM]' AND unit = 'us' AND type = 'TOTAL' AND hidden IS FALSE ",
        params=(f"{runtime_phase_idx:03}_[RUNTIME]", run_id,)
    )
    if not result or result == []:
        return # can happen if no runtime phase was produced data

    total_runtime_sub_phase_duration = result[0]

    DB().query('''
        WITH tvt as (
            SELECT
                metric, detail_name, unit,
                (SELECT p2.value FROM phase_stats as p2 WHERE p2.metric = 'phase_time_syscall_system' AND p2.detail_name = '[SYSTEM]' AND p2.unit = 'us' AND p2.run_id = phase_stats.run_id AND p2.phase = phase_stats.phase) as time_of_the_sub_phase,
                value
            FROM phase_stats
            WHERE run_id = %s AND phase NOT LIKE '%%[%%' AND hidden IS FALSE AND type = 'MEAN'
        )
        UPDATE phase_stats
            SET value =
                -- we divide by /s here inside the bracket to make it more numerically stable. The sum of tvt*value * tvt.time_... will get too large otherwise
                (
                    SELECT ROUND(COALESCE(SUM(tvt.value * (tvt.time_of_the_sub_phase::DOUBLE PRECISION / %s)), 0))
                    FROM tvt WHERE tvt.metric = phase_stats.metric AND tvt.detail_name = phase_stats.detail_name AND tvt.unit = phase_stats.unit
                )::BIGINT

        WHERE phase = %s AND run_id = %s AND type = 'MEAN'
        ''', params=(run_id, total_runtime_sub_phase_duration, f"{runtime_phase_idx:03}_[RUNTIME]", run_id)
    )


def _csv_quote(value):
    # The COPY in build_and_store_phase_stats() reads CSV. Text columns can hold user input (custom metric unit,
    # flow names in the phase name) and thus the delimiter, quotes or newlines. Quoted they always stay one field.
    # A quoted empty string is an empty string and not NULL, which is fine as all these columns are NOT NULL
    return '"' + str(value).replace('"', '""') + '"'

def generate_csv_line(hidden, run_id, metric, detail_name, phase_name, value, value_type, max_value, min_value, sampling_rate_avg, sampling_rate_max, sampling_rate_95p, unit):
    # else '' resolves to NULL
    return f"{hidden},{run_id},{_csv_quote(metric)},{_csv_quote(detail_name)},{_csv_quote(phase_name)},{round(value)},{_csv_quote(value_type)},{round(max_value) if max_value is not None else ''},{round(min_value) if min_value is not None else ''},{round(sampling_rate_avg) if sampling_rate_avg is not None else ''},{round(sampling_rate_max) if sampling_rate_max is not None else ''},{round(sampling_rate_95p) if sampling_rate_95p is not None else ''},{_csv_quote(unit)},NOW()\n"


def _percentile_cont(sorted_values, p):
    # mirrors postgres' percentile_cont(p) WITHIN GROUP (ORDER BY ...): linear interpolation
    # between the two closest ranks. sorted_values must not contain None/NULL entries.
    n = len(sorted_values)
    if n == 0:
        return None
    if n == 1:
        return float(sorted_values[0])
    rank = p * (n - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return float(sorted_values[lower])
    frac = rank - lower
    return float(sorted_values[lower] + frac * (sorted_values[upper] - sorted_values[lower]))


def _compute_metric_phase_stats(times, values, phase_start, phase_end, next_phase_start, duration, step_function=False):
    # Re-implements in Python what used to be a per (metric, phase) SQL query against
    # measurement_values: sum/max/min/avg over the phase, a time-weighted average and
    # a derivative (both based on a LAG-style diff to the previous sample), plus the
    # sampling rate stats. `times`/`values` must already be sorted by time ascending.
    #
    # To be able to compute a diff/derivative at the phase boundary, the first sample
    # at or after phase_end (but still before the next phase starts) is folded into the
    # aggregates too - exactly like the previous query's "next_one" CTE did.
    # Derivative Values
    # These are only a true derivate if value is already a difference, which is the case for energy values
    # and for _io_ providers or any other that outputs increments instead of totals
    # using the derivative for other providers makes no sense atm

    # this results in phase_start < times < phase_end
    # Note that we do not do phase_start =< times < phase_end which is a design decision. We deem
    # a sample not to be included if it accumulated no data from the phase yet when it hits exactly on the timestamp
    left = bisect.bisect_right(times, phase_start)
    right = bisect.bisect_left(times, phase_end)

    combined_times = list(times[left:right])
    combined_values = list(values[left:right])

    # Which ONE sample from outside the phase boundaries may be used depends on what a sample means:
    #
    # - A step function (see STEP_FUNCTION_METRICS): the sample at time t is the value in effect
    #   FROM t onward. So the value at phase_start is the last sample at or before it. It belongs to
    #   this phase even if no padded grid point falls inside the boundaries, which is the case for
    #   phases shorter than the padding interval. We add it as a virtual sample at phase_start.
    #   The sample after phase_end is never used, it may already hold a value that was not in effect
    #   during this phase.
    #
    # - A sampled quantity (energy, utilization, network, ... - everything else): the sample at time t
    #   describes the interval that ENDS at t. So the first sample after phase_end may still belong to
    #   this phase and is folded in - the "phase_padding" mechanic, see the comment further down.
    if step_function and left > 0: # left == 0: provider only came up after phase_start, nothing to carry in
        # this effectively emulates phase_start <= times < phase_end, which is fine to do, as we excluded it
        # from the normal time range above. If we ever change this design decision we cannot use this "hack" here.
        combined_times.insert(0, phase_start)
        combined_values.insert(0, values[left - 1])

    if not combined_values:
        # No sample at all -> no value. We deliberately do not pad an empty phase with the next sample,
        # as that would report the same energy for a 10ms and a 1ms window at a 100ms sampling rate.
        # Even with one real sample the error of the padding is still substantial
        # (100 ms + 10 ms => 2 samples @ 100ms sampling rate ==> energy of a 200 ms window instead of 110 ms),
        # but here we at least have seen something. This could be improved by forcing a sample tick
        # in the provider at the phase boundaries.
        return {
            'value_sum': None, 'max_value': None, 'min_value': None, 'value_avg': None, 'last_value': None,
            'derivative_avg': None, 'derivative_max': None, 'derivative_min': None, 'value_count': 0,
            'sampling_rate_avg': None, 'sampling_rate_max': None, 'sampling_rate_95p': None,
        }

    # This part is the revamped "phase_padding" mechanic. Due to sampling we might have data that
    # technically should belong to this phase in the pause between phases as for instance kernel might report during
    # the sleep of the sampler. Only exception is if it already belongs to another phase or we have no more samples to map.
    #
    # - right boundary is not at phase border. (can be at max len(times) ... so right != len(times) would also work)
    # - AND not part of next phase
    # - AND not a step function (see above)
    if not step_function and right < len(times) and times[right] < next_phase_start:
        combined_times.append(times[right])
        combined_values.append(values[right])

    # we make everything Decimal so in subsequent divisions these values stay Decimal
    value_count = Decimal(len(combined_values))
    value_sum = Decimal(sum(combined_values))
    max_value = Decimal(max(combined_values))
    min_value = Decimal(min(combined_values))
    classic_value_avg = Decimal(value_sum) / Decimal(value_count)

    # The MEAN of a step function is a time weighted average, but weighted differently than the one for
    # a sampled quantity further down: the value of a sample is in effect FROM its timestamp onward, so
    # every interval must be weighted with the value at its LEFT edge. The generic weighting below uses
    # the right edge, which is only correct if a sample describes the interval that ENDS at it. On top of
    # that the interval from the last sample to phase_end must be closed here, as that value is still in
    # effect until the phase ends - the generic weighting has no such interval, because there its last
    # sample already terminates the last interval.
    # We deliberately also use this for value_count in (1,2), where the generic path falls back to the
    # classic average: for a step function the timing of the value change is known exactly, so there is
    # no reason to throw it away, and it is exactly the short phases that have so few samples.
    # All of this only makes a difference if the value actually changes inside the phase - a constant
    # step function comes out as that constant either way.
    #
    # The averaging window starts at combined_times[0], which is phase_start whenever we know the value
    # in effect there, and the first sample inside the phase otherwise (provider came up mid-phase, see
    # above). Weighting over the full duration in that case would silently treat the unknown part of the
    # phase as zero.
    if step_function:
        step_num = Decimal(0)
        for i in range(1, len(combined_values)):
            step_num += Decimal(combined_values[i - 1]) * (combined_times[i] - combined_times[i - 1])
        step_num += Decimal(combined_values[-1]) * (phase_end - combined_times[-1])
        step_value_avg = step_num / Decimal(phase_end - combined_times[0])

    # sampling rate is derivable as soon as there is at least one diff between two samples,
    # independent of whether that diff is trusted enough to build the weighted average from
    # (see the value_count <= 2 case below) - this matches the original query, where the LAG-based
    # diff column was never gated on how many rows the phase had.
    if value_count > 1:
        weighted_num = Decimal(0)
        weighted_den = 0
        derivative_values = []
        diff_values = []
        # index 0 has no predecessor, its diff is NULL by concept
        # We could estimate it with an AVG, but this would increase complexity of this query as well as create fake values in case of network,
        # where we cannot assume that the value before the first measurement is linearly extraploateable. thus we do skip it
        for i in range(1, int(value_count)):
            diff = combined_times[i] - combined_times[i - 1]
            weighted_num += Decimal(combined_values[i]) * diff
            weighted_den += diff
            derivative_values.append(Decimal(combined_values[i]) / diff) # can flake with division by zero if database is corrupted which should never be. Thus no guard. we simply fail
            diff_values.append(diff)
        weighted_value_avg = weighted_num / Decimal(weighted_den)

        weighted_derivative_avg = sum(derivative_values) / len(derivative_values)
        weighted_derivative_max = max(derivative_values)
        weighted_derivative_min = min(derivative_values)

        sampling_rate_avg = sum(diff_values) / len(diff_values)
        sampling_rate_max = max(diff_values)
        sampling_rate_95p = _percentile_cont(sorted(diff_values), 0.95)
    else:
        sampling_rate_avg = sampling_rate_max = sampling_rate_95p = None

    # Since we need to LAG the table the first value will be NULL. So it means we need at least
    # 3 rows to make a useful weighted average. In case we cannot do that we use the classic average.
    if value_count in (1,2):
        value_avg = classic_value_avg
        # This derivative is only an approximation, but better than delivering no value as it is at least based on one sample
        derivative_avg = classic_value_avg / (duration / value_count)
        derivative_max = Decimal(max_value) / (duration / value_count)
        derivative_min = Decimal(min_value) / (duration / value_count)
    else:
        value_avg = weighted_value_avg # pylint: disable=possibly-used-before-assignment
        derivative_avg = weighted_derivative_avg # pylint: disable=possibly-used-before-assignment
        derivative_max = weighted_derivative_max # pylint: disable=possibly-used-before-assignment
        derivative_min = weighted_derivative_min # pylint: disable=possibly-used-before-assignment

    if step_function: # neither of the two averages above fits a step function, see step_value_avg above
        value_avg = step_value_avg # pylint: disable=possibly-used-before-assignment
        # the derivatives are left as they are: they are meaningless for a step function, which is not an
        # accumulating counter, and no step function metric is mapped to a derivative in
        # build_and_store_phase_stats() - they all go to the MEAN branch, which only reads value_avg.


    return {
        'value_sum': value_sum, 'max_value': max_value, 'min_value': min_value, 'value_avg': value_avg, 'last_value': Decimal(combined_values[-1]),
        'derivative_avg': derivative_avg, 'derivative_max': derivative_max, 'derivative_min': derivative_min, 'value_count': value_count,
        'sampling_rate_avg': sampling_rate_avg, 'sampling_rate_max': sampling_rate_max, 'sampling_rate_95p': sampling_rate_95p,
    }



# custom_metric_defaults: {'custom_<name>': {'value': int, 'unit': str}} for every custom metric that has a
# 'default' in the usage_scenario. Every phase in which such a metric captured no value gets the default as
# its value instead, silently. A custom metric that captured nothing in the whole run has no detail_name to
# attach the default to and is thus stored under CUSTOM_METRIC_DEFAULT_DETAIL_NAME.
CUSTOM_METRIC_DEFAULT_DETAIL_NAME = '[DEFAULT]'

def _aggregate_custom_metric(custom_metric_type, stats):
    # Aggregates the results of _compute_metric_phase_stats() from one or more phases for a custom metric of type MEAN or LAST.
    # Custom metrics are single events and not samples of a signal. The time between two events says nothing about
    # how important a value is, so the MEAN is not time weighted but counts every captured value the same.
    if custom_metric_type == 'MEAN':
        value = sum(stat['value_sum'] for stat in stats) / sum(stat['value_count'] for stat in stats)
    elif custom_metric_type == 'LAST':
        value = stats[-1]['last_value']
    else:
        raise ValueError(f"Unknown custom metric type: {custom_metric_type}")

    return value, max(stat['max_value'] for stat in stats), min(stat['min_value'] for stat in stats)

def store_runtime_custom_metrics(run_id, runtime_phase_idx, runtime_custom_stats, custom_metric_types, custom_metric_defaults):
    for (metric, detail_name, unit), stats in runtime_custom_stats.items():
        if stats:
            value, max_value, min_value = _aggregate_custom_metric(custom_metric_types[metric], stats)
        else: # no sub phase has captured a value
            value, max_value, min_value = custom_metric_defaults[metric]['value'], None, None

        DB().query('''
            INSERT INTO phase_stats
                ("run_id", "metric", "detail_name", "phase", "value", "type", "max_value", "min_value", "unit", "created_at")
            VALUES
                (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
        ''', params=(run_id, metric, detail_name, f"{runtime_phase_idx:03}_[RUNTIME]", round(value), custom_metric_types[metric], max_value, min_value, unit))

# custom_metric_types: {'custom_<name>': 'TOTAL' | 'MEAN' | 'LAST'}. Custom metrics that are not in here are TOTAL
def build_and_store_phase_stats(run_id, sci=None, sci_metrics=None, custom_metric_defaults=None, custom_metric_types=None):
    if not sci:
        sci = {}
    if not sci_metrics:
        sci_metrics = []
    if not custom_metric_defaults:
        custom_metric_defaults = {}
    if not custom_metric_types:
        custom_metric_types = {}

    query = """
            SELECT id, metric, unit, detail_name
            FROM measurement_metrics
            WHERE run_id = %s
            ORDER BY metric ASC -- we need this ordering for later, when we read again
    """
    metrics = DB().fetch_all(query, (run_id, ))

    # Custom metric defaults are filled in even if nothing was measured, e.g. when all providers are disabled
    if not metrics and not custom_metric_defaults:
        error_helpers.log_error('Metrics was empty and no phase_stats could be created. This can happen for failed runs, but should be very rare ...', run_id=run_id)
        return

    # Determined once here, from the full set of metrics available for the run, instead of inside the
    # per-phase/per-metric loop below. Doing it there made the outcome depend on iteration order: whichever
    # metric happened to be processed first would see chosen_carbon_metric_name still as None, so any
    # '_carbon_' metric processed before its matching carbon_intensity_* metric silently failed to
    # accumulate into sci_phase_data['machine_carbon_ug'].
    chosen_carbon_metric_name = None
    for _, metric, unit, _ in metrics:
        if _is_carbon_intensity_metric(metric, unit):
            chosen_carbon_metric_name = metric
            break

    query = """
        SELECT phases
        FROM runs
        WHERE id = %s
        """
    phase_data = DB().fetch_one(query, (run_id, ))

    if not phase_data or not phase_data[0]:
        error_helpers.log_error('Phases object was empty and no phase_stats could be created. This can happen for failed runs, but should be very rare ...', run_id=run_id)
        return

    phases = phase_data[0]

    # Fetch every measurement value for the whole run in one go, pre-ordered by metric and
    # time, instead of issuing one SELECT per (phase, metric) pair further down. All the
    # window/aggregate math that used to live in that per-pair SQL query is now done in
    # _compute_metric_phase_stats() on these in-memory, per-metric time series.
    #
    # Note: This function is suprisingly efficient on CPU as even a 3 hour run only takes 11 seconds to process here
    # However it is very costly on memory as a 3 hour run uses 800 MB resident memory here
    # If we ever want to support really long runs like 24h+ or even monitoring mode this must be chunked / stream
    # or we need to process it on a machine directly locally connected to the database to not have connection overhead

    measurement_values_query = """
        SELECT mv.measurement_metric_id, mv.time, mv.value
        FROM measurement_values mv
        JOIN measurement_metrics mm ON mm.id = mv.measurement_metric_id
        WHERE mm.run_id = %s
        ORDER BY mv.measurement_metric_id ASC, mv.time ASC
    """
    metric_time_series = {}
    for measurement_metric_id, m_time, m_value in DB().fetch_all(measurement_values_query, (run_id, )):
        metric_time_series.setdefault(measurement_metric_id, ([], []))
        metric_time_series[measurement_metric_id][0].append(m_time)
        metric_time_series[measurement_metric_id][1].append(m_value)

    # A custom metric with a default that captured nothing in the whole run has no measurement_metrics row.
    # It is added with an empty time series, so the per-phase loop below fills in its default like for any other phase without data
    captured_metric_names = {metric for _, metric, _, _ in metrics}
    for metric, custom_metric_default in custom_metric_defaults.items():
        if metric not in captured_metric_names:
            metric_time_series[metric] = ([], []) # metric name as id, as it cannot collide with the integer ids from the DB
            metrics.append((metric, metric, custom_metric_default['unit'], CUSTOM_METRIC_DEFAULT_DETAIL_NAME))

    csv_buffer = StringIO()

    machine_power_baseline = None
    runtime_phase_idx = None

    # Custom metrics of type MEAN and LAST cannot be reconstructed for [RUNTIME] from the phase_stats table, as it does not
    # hold how many values a phase had and which values are only defaults. So we collect their stats of all runtime sub phases
    # here. A sub phase that only got the default adds nothing. The list stays empty if no sub phase has captured a value.
    runtime_custom_stats = {} # {(metric, detail_name, unit): [metric_stats, ...]}

    for idx, phase in enumerate(phases):
        if phase['name'] == '[RUNTIME]': # do not process runtime like this, but rather reconstruct it later. Still advance the idx counter though as we want to use the number later
            runtime_phase_idx = idx
            continue

        # reset all phase specific values
        phase_warnings = set()
        network_bytes_total = [] # we use array here and sum later, because checking for 0 alone not enough
        cpu_utilization_containers = {}
        cpu_utilization_machine = None
        network_io_carbon_in_ug = None
        carbon_intensity = None
        sci_phase_data = {}
        sci_phase_data_custom = {}
        machine_power_current_phase = None
        machine_energy_current_phase = None

        duration = Decimal(phase['end']-phase['start'])
        next_phase_start = phases[idx+1]['start'] if idx+1 < len(phases) else MAX_POSTGRES_BIGINT
        duration_in_s = Decimal(duration / 1_000_000)
        csv_buffer.write(generate_csv_line(phase['hidden'], run_id, 'phase_time_syscall_system', '[SYSTEM]', f"{idx:03}_{phase['name']}", duration, 'TOTAL', None, None, None, None, None, 'us'))

        is_runtime_sub_phase = not phase['hidden'] and '[' not in phase['name'] # same condition as in reconstruct_runtime_phase()

        # we go through all metrics in the run and aggregate them, using the pre-fetched
        # per-metric time series instead of running a SELECT per (phase, metric) pair
        for measurement_metric_id, metric, unit, detail_name in metrics: # unpack
            times = metric_time_series[measurement_metric_id][0] # can fail if metric does not exist. This should never be. Thus we simply crash
            values = metric_time_series[measurement_metric_id][1] # can fail if metric does not exist. This should never be. Thus we simply crash

            is_step_function_metric = metric in STEP_FUNCTION_METRICS
            custom_metric_type = custom_metric_types.get(metric, 'TOTAL')

            metric_stats = _compute_metric_phase_stats(times, values, phase['start'], phase['end'], next_phase_start, duration, step_function=is_step_function_metric)

            # no need to calculate if we have no results to work on
            # This can happen if the phase is too short
            if metric_stats['value_count'] == 0:
                if metric in custom_metric_defaults:
                    default_value = custom_metric_defaults[metric]['value']
                    sci_phase_data_custom.setdefault(metric, {})[detail_name] = {'value': default_value, 'unit': unit, 'is_default': True}
                    csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric, detail_name, f"{idx:03}_{phase['name']}", default_value, custom_metric_type, None, None, None, None, None, unit))
                    if custom_metric_type != 'TOTAL' and is_runtime_sub_phase:
                        runtime_custom_stats.setdefault((metric, detail_name, unit), [])
                continue

            if _is_carbon_intensity_metric(metric, unit):
                if metric == chosen_carbon_metric_name:
                    carbon_intensity = metric_stats['value_avg']
                else:
                    phase_warnings.add(f"More than one carbon intensity provider is configured. Now using {chosen_carbon_metric_name}")

            # Dynamic undersampling warning: flag when actual samples < 50% of what the observed
            # sampling rate implies we should have received over the phase duration.
            # Custom metrics are not flagged. Neither are step functions: their value holds for the whole
            # interval by definition, so the sample count says nothing about the accuracy of the MEAN.
            if not metric.startswith('custom_') and not is_step_function_metric:
                if metric_stats['sampling_rate_avg'] is not None and metric_stats['sampling_rate_avg'] > 0:
                    # sampling_rate_avg and duration are both in microseconds
                    expected_samples = duration / Decimal(metric_stats['sampling_rate_avg'])
                    is_undersampled = Decimal(metric_stats['value_count']) < expected_samples * Decimal('0.5')
                else:
                    # value_count == 1: no LAG diff available, cannot estimate rate — always undersampled
                    is_undersampled = True
                if is_undersampled:
                    phase_warnings.add(f"Very few samples (< 50% of observed duration or < 2) encountered in phase '{phase['name']}' and metric '{metric}', MEAN values might be inaccurate")

            # Must come first, as the name of a custom metric is chosen by the user and may match one of the patterns below (e.g. '_energy_')
            if metric.startswith('custom_'):
                if custom_metric_type == 'TOTAL':
                    sci_phase_data_custom.setdefault(metric, {})[detail_name] = {'value': metric_stats['value_sum'], 'unit': unit}
                    csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric, detail_name, f"{idx:03}_{phase['name']}", metric_stats['value_sum'], 'TOTAL', metric_stats['max_value'], metric_stats['min_value'], metric_stats['sampling_rate_avg'], metric_stats['sampling_rate_max'], metric_stats['sampling_rate_95p'], unit))
                else:
                    # Never part of sci_phase_data_custom. The schema checker only allows `sci: true` for TOTAL custom metrics.
                    value, max_value, min_value = _aggregate_custom_metric(custom_metric_type, [metric_stats])
                    csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric, detail_name, f"{idx:03}_{phase['name']}", value, custom_metric_type, max_value, min_value, None, None, None, unit))
                    if is_runtime_sub_phase:
                        runtime_custom_stats.setdefault((metric, detail_name, unit), []).append(metric_stats)

            elif metric in (
                'lmsensors_temperature_component',
                'lmsensors_fan_component',
                'cpu_utilization_procfs_system',
                'cpu_stats_procfs_system',
                'cpu_utilization_mach_system',
                'cpu_utilization_win32_system',
                'cpu_utilization_ntapi_core',
                'cpu_utilization_cgroup_container',
                'cpu_utilization_cgroup_system',
                'memory_used_cgroup_container',
                'memory_used_cgroup_system',
                'memory_used_procfs_system',
                'energy_impact_powermetrics_vm',
                'disk_used_statvfs_system',
                'cpu_frequency_perf_msr_component',
                'cpu_throttling_thermal_msr_component',
                'cpu_throttling_power_msr_component',
                'carbon_intensity_elephant_machine',
                'carbon_intensity_electricity_maps_machine',
                'carbon_intensity_static_machine',
                'carbon_intensitylevel_electricitymaps_machine',
            ):
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric, detail_name, f"{idx:03}_{phase['name']}", metric_stats['value_avg'], 'MEAN', metric_stats['max_value'], metric_stats['min_value'], metric_stats['sampling_rate_avg'], metric_stats['sampling_rate_max'], metric_stats['sampling_rate_95p'], unit))

                if metric in ('cpu_utilization_procfs_system', 'cpu_utilization_mach_system', 'cpu_utilization_win32_system'):
                    cpu_utilization_machine = metric_stats['value_avg']
                if metric in ('cpu_utilization_cgroup_container', 'cpu_utilization_cgroup_system', ):
                    cpu_utilization_containers[detail_name] = metric_stats['value_avg']
                if metric in ('cpu_throttling_thermal_msr_component', 'cpu_throttling_power_msr_component') and metric_stats['max_value']:
                    throttle_kind = 'Thermal' if metric == 'cpu_throttling_thermal_msr_component' else 'Power limit'
                    phase_warnings.add(f"{throttle_kind} throttling detected on {detail_name} during phase '{phase['name']}'. Measurements might be inaccurate.")

            elif metric in ['network_io_cgroup_container',
                            'network_io_procfs_system',
                            'disk_io_read_procfs_system',
                            'disk_io_write_procfs_system',
                            'disk_io_cgroup_container',
                            'disk_io_bytesread_powermetrics_vm',
                            'disk_io_byteswritten_powermetrics_vm',
                            'disk_io_read_cgroup_container',
                            'disk_io_write_cgroup_container',
                            'disk_io_write_cgroup_system',
                            'disk_io_read_cgroup_system',
                            ]:

                derivative_avg_s = metric_stats['derivative_avg'] * Decimal(1e6)
                derivative_max_s = metric_stats['derivative_max'] * Decimal(1e6)
                derivative_min_s = metric_stats['derivative_min'] * Decimal(1e6)

                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric, detail_name, f"{idx:03}_{phase['name']}", derivative_avg_s, 'MEAN', derivative_max_s, derivative_min_s, metric_stats['sampling_rate_avg'], metric_stats['sampling_rate_max'], metric_stats['sampling_rate_95p'], f"{unit}/s"))

                # we also generate a total line to see how much total data was processed
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric.replace('_io_', '_total_'), detail_name, f"{idx:03}_{phase['name']}", metric_stats['value_sum'], 'TOTAL', metric_stats['max_value'], metric_stats['min_value'], metric_stats['sampling_rate_avg'], metric_stats['sampling_rate_max'], metric_stats['sampling_rate_95p'], unit))

                if metric == 'network_io_cgroup_container': # save to calculate CO2 later. We do this only for the cgroups. Not for the system to not double count
                    # Traffic between two containers of the run is deliberately counted for both (tx of the sender + rx of the receiver),
                    # although it never leaves the machine. The containers are benchmarked on one machine, but accounted for as if
                    # each of them ran on a physically distant machine. See network/io/cgroup/container/source.c
                    network_bytes_total.append(metric_stats['value_sum'])

            elif metric in ('cpu_time_powermetrics_vm', ):
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric, detail_name, f"{idx:03}_{phase['name']}", metric_stats['value_sum'], 'TOTAL', metric_stats['max_value'], metric_stats['min_value'], metric_stats['sampling_rate_avg'], metric_stats['sampling_rate_max'], metric_stats['sampling_rate_95p'], unit))

            elif "_energy_" in metric and unit == 'uJ':
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric, detail_name, f"{idx:03}_{phase['name']}", metric_stats['value_sum'], 'TOTAL', metric_stats['max_value'], metric_stats['min_value'], metric_stats['sampling_rate_avg'], metric_stats['sampling_rate_max'], metric_stats['sampling_rate_95p'], unit))

                power_avg_mW = metric_stats['derivative_avg'] * Decimal(1e3)
                power_max_mW = metric_stats['derivative_max'] * Decimal(1e3)
                power_min_mW = metric_stats['derivative_min'] * Decimal(1e3)

                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, f"{metric.replace('_energy_', '_power_')}", detail_name, f"{idx:03}_{phase['name']}", power_avg_mW, 'MEAN', power_max_mW, power_min_mW, metric_stats['sampling_rate_avg'], metric_stats['sampling_rate_max'], metric_stats['sampling_rate_95p'], 'mW'))

                if metric.endswith('_machine'):
                    if phase['name'] == '[BASELINE]':
                        machine_power_baseline = power_avg_mW
                    else: # this will effectively happen for all subsequent phases where energy data is available
                        machine_energy_current_phase = metric_stats['value_sum']
                        machine_power_current_phase = power_avg_mW

            elif '_carbon_' in metric and unit == 'ugCO2e':
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric, detail_name, f"{idx:03}_{phase['name']}", metric_stats['value_sum'], 'TOTAL', metric_stats['max_value'], metric_stats['min_value'], metric_stats['sampling_rate_avg'], metric_stats['sampling_rate_max'], metric_stats['sampling_rate_95p'], unit))

                if metric.endswith('_machine') and chosen_carbon_metric_name is not None and chosen_carbon_metric_name in detail_name:
                    sci_phase_data['machine_carbon_ug'] = sci_phase_data.get('machine_carbon_ug', 0) + Decimal(metric_stats['value_sum'])

            else: # Default
                error_helpers.log_error('Unmapped phase_stat found, using default', metric=metric, detail_name=detail_name, run_id=run_id)
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, metric, detail_name, f"{idx:03}_{phase['name']}", metric_stats['value_sum'], 'TOTAL', metric_stats['max_value'], metric_stats['min_value'], metric_stats['sampling_rate_avg'], metric_stats['sampling_rate_max'], metric_stats['sampling_rate_95p'], unit))


        # after going through detail metrics, create cumulated ones
        if network_bytes_total:
            if sci.get('N', None) is not None:
                # build the network energy by using a formula: https://www.green-coding.io/co2-formulas/
                # pylint: disable=invalid-name
                network_io_in_kWh = Decimal(sum(network_bytes_total)) / 1_000_000_000 * Decimal(sci['N'])
                network_io_in_uJ = network_io_in_kWh * 3_600_000_000_000
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, 'network_energy_formula_global', '[FORMULA]', f"{idx:03}_{phase['name']}", network_io_in_uJ, 'TOTAL', None, None, None, None, None, 'uJ'))

                #power calculations
                network_io_power_in_mW = network_io_in_uJ / duration_in_s / 1_000
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, 'network_power_formula_global', '[FORMULA]', f"{idx:03}_{phase['name']}", network_io_power_in_mW, 'MEAN', None, None, None, None, None, 'mW'))

                # co2 calculations
                if carbon_intensity is not None:
                    network_io_carbon_in_ug = network_io_in_kWh * Decimal(carbon_intensity) * 1_000_000
                    csv_buffer.write(generate_csv_line(phase['hidden'], run_id, 'network_carbon_formula_global', '[FORMULA]', f"{idx:03}_{phase['name']}", network_io_carbon_in_ug, 'TOTAL', None, None, None, None, None, 'ugCO2e'))
                else:
                    error_helpers.log_error('Cannot calculate the total network carbon consumption. No carbon intensity provider data was found. Configure a carbon_intensity_*_machine provider (e.g. carbon_intensity_static_machine) in the config.', run_id=run_id)
                    network_io_carbon_in_ug = 0
            else:
                error_helpers.log_error('Cannot calculate the total network energy consumption. SCI value N is missing in the config.', run_id=run_id)
                network_io_carbon_in_ug = 0
        else:
            network_io_carbon_in_ug = 0

        if sci.get('EL', None) is not None and sci.get('TE', None) is not None and sci.get('RS', None) is not None:
            duration_in_years = duration_in_s / (60 * 60 * 24 * 365)
            embodied_carbon_share_g = (duration_in_years / Decimal(sci['EL']) ) * Decimal(sci['TE']) * Decimal(sci['RS'])
            embodied_carbon_share_ug = Decimal(embodied_carbon_share_g * 1_000_000)
            sci_phase_data['embodied_carbon_share_ug'] = sci_phase_data.get('embodied_carbon_share_ug', 0) + embodied_carbon_share_ug
            csv_buffer.write(generate_csv_line(phase['hidden'], run_id, 'embodied_carbon_share_machine', '[SYSTEM]', f"{idx:03}_{phase['name']}", embodied_carbon_share_ug, 'TOTAL', None, None, None, None, None, 'ugCO2e'))


        if machine_power_current_phase and machine_power_baseline and cpu_utilization_machine and cpu_utilization_containers:
            surplus_power_runtime = machine_power_current_phase - machine_power_baseline
            surplus_energy_runtime = machine_energy_current_phase - (machine_power_baseline * duration * Decimal('1e-3')) # we cannot directly subtract baseline energy, but need to stretch it to not subtract phase energy here but calculate, bc phases have different length

            total_container_utilization = Decimal(sum(cpu_utilization_containers.values()))

            for detail_name, container_utilization in cpu_utilization_containers.items():
                if int(total_container_utilization) == 0:
                    splitting_ratio = 0
                else:
                    splitting_ratio = container_utilization / total_container_utilization

                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, 'psu_energy_cgroup_slice', detail_name, f"{idx:03}_{phase['name']}", machine_energy_current_phase * splitting_ratio, 'TOTAL', None, None, None, None, None, 'uJ'))
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, 'psu_power_cgroup_slice', detail_name, f"{idx:03}_{phase['name']}", machine_power_current_phase * splitting_ratio, 'MEAN', None, None, None, None, None, 'mW'))
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, 'psu_energy_cgroup_container', detail_name, f"{idx:03}_{phase['name']}", surplus_energy_runtime * splitting_ratio, 'TOTAL', None, None, None, None, None, 'uJ'))
                csv_buffer.write(generate_csv_line(phase['hidden'], run_id, 'psu_power_cgroup_container', detail_name, f"{idx:03}_{phase['name']}", surplus_power_runtime * splitting_ratio, 'MEAN', None, None, None, None, None, 'mW'))

        if sci_metrics and sci_phase_data_custom \
            and sci_phase_data.get('machine_carbon_ug', None) is not None \
            and sci_phase_data.get('embodied_carbon_share_ug', None) is not None:

            for sci_metric in sci_metrics:
                if sci_phase_data_custom.get(sci_metric):
                    for detail_name, metric_data in sci_phase_data_custom[sci_metric].items():
                        if metric_data['value']:
                            csv_buffer.write(generate_csv_line(phase['hidden'], run_id, f"{sci_metric}_sci_global", detail_name, f"{idx:03}_{phase['name']}", (sci_phase_data['machine_carbon_ug'] + sci_phase_data['embodied_carbon_share_ug']) / Decimal(metric_data['value']), 'TOTAL', None, None, None, None, None, f"ugCO2e/{metric_data['unit']}"))
                        elif not metric_data.get('is_default'): # a default of 0 is set on purpose and shall not warn
                            phase_warnings.add(f"Custom metric '{sci_metric} [{detail_name}]'  had a total value of 0 and thus SCI could not be calculated (Division by zero error)")


        for phase_warning in phase_warnings:
            DB().query("INSERT INTO warnings (run_id, message) VALUES (%s, %s)", (run_id, phase_warning))


    csv_buffer.seek(0)  # Reset buffer position to the beginning
    DB().copy_from(
        csv_buffer,
        table='phase_stats',
        sep=',',
        columns=('hidden', 'run_id', 'metric', 'detail_name', 'phase', 'value', 'type', 'max_value', 'min_value', 'sampling_rate_avg', 'sampling_rate_max', 'sampling_rate_95p', 'unit', 'created_at')
    )
    csv_buffer.close()  # Close the buffer

    if runtime_phase_idx is not None:
        reconstruct_runtime_phase(run_id, runtime_phase_idx, list({metric for metric, _, _ in runtime_custom_stats}))
        store_runtime_custom_metrics(run_id, runtime_phase_idx, runtime_custom_stats, custom_metric_types, custom_metric_defaults)
