#!/usr/bin/env python3

import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

from lib.db import DB
from lib.phase_stats import build_and_store_phase_stats


def derive_sci_metrics(usage_scenario):
    # Re-derives the sci_metrics list that scenario_runner.py builds live from the usage_scenario
    # yml while running (self.__sci_metrics, see _initial_parse()). It is not persisted anywhere
    # of its own, so on rebuild we recompute it from runs.usage_scenario, which stores the parsed
    # yml (including the custom_metrics section) as it was at run time.
    sci_metrics = []
    for key, custom_metric in (usage_scenario or {}).get('custom_metrics', {}).items():
        if custom_metric.get('sci', False):
            sci_metrics.append(f"custom_{key}")
    return sci_metrics


def derive_custom_metric_types(usage_scenario):
    custom_metric_types = {}
    for key, custom_metric in (usage_scenario or {}).get('custom_metrics', {}).items():
        custom_metric_types[f"custom_{key}"] = custom_metric.get('type', 'TOTAL')
    return custom_metric_types


def derive_custom_metric_defaults(usage_scenario):
    # Same as derive_sci_metrics(), but for the optional 'default' value of a custom metric
    custom_metric_defaults = {}
    for key, custom_metric in (usage_scenario or {}).get('custom_metrics', {}).items():
        if custom_metric.get('default') is not None:
            custom_metric_defaults[f"custom_{key}"] = {'value': custom_metric['default'], 'unit': custom_metric['unit']}
    return custom_metric_defaults


def rebuild_phase_stats(run_id):
    query = '''
        SELECT id, measurement_config, usage_scenario
        FROM runs
        WHERE
            end_measurement IS NOT NULL AND phases IS NOT NULL
            AND id = %s

    '''
    data = DB().fetch_one(query, params=(run_id, ), fetch_mode='dict')
    if data is None:
        raise ValueError(f"Run {run_id} does not exist or has no finished measurement with phases")

    # build_and_store_phase_stats() only inserts. Without removing the existing phase_stats first every row would
    # exist twice, the [RUNTIME] phase would be summed up over the duplicates and the API would mix both rows
    DB().query('DELETE FROM phase_stats WHERE run_id = %s', params=(run_id, ))

    build_and_store_phase_stats(run_id, data['measurement_config']['sci'], derive_sci_metrics(data['usage_scenario']), derive_custom_metric_defaults(data['usage_scenario']), derive_custom_metric_types(data['usage_scenario']))


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('run_id', help='Run ID', type=str)

    args = parser.parse_args()  # script will exit if type is not present

    rebuild_phase_stats(args.run_id)
