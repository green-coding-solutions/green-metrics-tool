import math
from collections import OrderedDict

import pytest

from api import api_helpers

def test_convert_value():
    [value, unit] = api_helpers.convert_value(100, 'uJ')

    assert unit == 'mWh'
    assert math.isclose(value, 0.00002777, rel_tol=1e-3)

    [value, unit] = api_helpers.convert_value(10000, 'uJ')

    assert unit == 'mWh'
    assert math.isclose(value, 0.002777, rel_tol=1e-3)

    [value, unit] = api_helpers.convert_value(10000, 'mJ')

    assert unit == 'mWh'
    assert math.isclose(value, 2.777, rel_tol=1e-3)

    assert api_helpers.convert_value(324_000_000_000, 'uJ') == [90000, 'mWh']

    assert api_helpers.convert_value(100, 'uJ', True) == [0.0001, 'J']

    assert api_helpers.convert_value(10000, 'uJ', True) == [0.01, 'J']

    assert api_helpers.convert_value(324_000_000_000, 'uJ', True) == [324000, 'J']

    assert api_helpers.convert_value(10000, 'mJ', True) == [10, 'J']


    assert api_helpers.convert_value(324_000_000_000, 'ugCO2e/Page Request') == [324000, 'gCO2e/Page Request']

    assert api_helpers.convert_value(222_000_000_000_000, 'ugCO2e/Kill') == [222000000, 'gCO2e/Kill']

    assert api_helpers.convert_value(0.0003, 'ugCO2e/Kill') == [0.0000000003, 'gCO2e/Kill']


    assert api_helpers.convert_value(100, 'xJ') == [100, 'xJ']

    assert api_helpers.convert_value(100, 'uj') == [100, 'uj']

def _repeated_run_key_stats(values):
    run_ids = [f"run-{i}" for i in range(len(values))]
    comparison_details = OrderedDict({'abc': OrderedDict((run_id, {'run_id': run_id, 'index': i}) for i, run_id in enumerate(run_ids))})
    phase_stats = [
        ['005_[RUNTIME]', 'cpu_energy_rapl_msr_component', 'Package_0', value, 'TOTAL', value, value, 100, 100, 100, 'uJ', False,
         run_id]
        for run_id, value in zip(run_ids, values) if value is not None
    ]
    phase_stats_object = api_helpers.get_phase_stats_object(phase_stats, 'Repeated Run on same Commit Hash', comparison_details)
    phase_stats_object = api_helpers.add_phase_stats_statistics(phase_stats_object)

    return phase_stats_object['data']['[RUNTIME]']['data']['cpu_energy_rapl_msr_component']['data']['Package_0']['data']['abc']

def test_newest_run_within_normal_spread_is_not_significant():
    # newest run is ~1.2 stddev above the previous runs: well within normal spread
    # scipy.stats.ttest_1samp(previous, newest) wrongly reported p=0.0063 here
    key_stats = _repeated_run_key_stats([1000, 1010, 990, 1000, 1020, 980, 1000, 1010, 990, 1015])

    assert math.isclose(key_stats['p_value'], 0.27877, rel_tol=1e-4)
    assert key_stats['is_significant'] is False

@pytest.mark.parametrize('newest', [1100, 900]) # two-sided: regressions and improvements
def test_newest_run_outlier_is_significant(newest):
    key_stats = _repeated_run_key_stats([1000, 1010, 990, 1000, 1020, 980, 1000, 1010, 990, newest])

    assert math.isclose(key_stats['p_value'], 5.5045e-05, rel_tol=1e-4)
    assert key_stats['is_significant'] is True

def test_newest_run_skips_missing_values():
    key_stats = _repeated_run_key_stats([1000, None, 1010, 990, 1015])

    assert math.isclose(key_stats['p_value'], 0.32352, rel_tol=1e-4)
    assert key_stats['is_significant'] is False

@pytest.mark.parametrize('values, p_value, is_significant', [
    ([1000, 1100], None, None), # less than 3 values: no test
    ([1000, 1000, 1000, 1000], None, None), # no spread and no change: test undefined
    ([1000, 1000, 1000, 1010], 0.0, True), # no spread in previous runs: any change is significant
])
def test_newest_run_degenerate_cases(values, p_value, is_significant):
    key_stats = _repeated_run_key_stats(values)

    assert key_stats['p_value'] == p_value
    assert key_stats['is_significant'] is is_significant

def _phase_stat_row(run_id, phase, value):
    return [
        phase, 'psu_energy_ac_mcp_machine', '[MACHINE]', value, 'TOTAL', value, value,
        None, None, None, 'uJ', False,
        run_id
    ]

def test_get_phase_stats_object_rejects_duplicate_phase_stats():
    run_id = 'a416057b-235f-41d8-9fb8-9bcc70a308e7'
    phase_stats = [_phase_stat_row(run_id, '000_[BASELINE]', 10), _phase_stat_row(run_id, '000_[BASELINE]', 20)]

    with pytest.raises(ValueError, match='duplicate phase stats'):
        api_helpers.get_phase_stats_object(phase_stats)

@pytest.mark.parametrize('case, comparison_details', [
    ('Repeated Run on same Commit Hash', None), # would label per-run data as grouped
    (None, {'test-commit': {'a416057b-235f-41d8-9fb8-9bcc70a308e7': {'index': 0}}}), # unlabeled comparison
])
def test_get_phase_stats_object_requires_case_and_comparison_details_together(case, comparison_details):
    phase_stats = [_phase_stat_row('a416057b-235f-41d8-9fb8-9bcc70a308e7', '000_[BASELINE]', 10)]

    with pytest.raises(RuntimeError, match='case and comparison_details must be given together or not at all'):
        api_helpers.get_phase_stats_object(phase_stats, case, comparison_details)

def test_get_phase_stats_object_same_metric_in_different_phases_and_runs():
    run_1 = 'a416057b-235f-41d8-9fb8-9bcc70a308e7'
    run_2 = 'f6167993-260e-41db-ab72-d9c3832f211d'
    phase_stats = [
        _phase_stat_row(run_1, '000_[BASELINE]', 10), _phase_stat_row(run_1, '001_[INSTALLATION]', 20),
        _phase_stat_row(run_2, '000_[BASELINE]', 30),
    ]
    comparison_details = {'test-commit': {run_1: {'index': 0}, run_2: {'index': 1}}}

    phase_stats_object = api_helpers.get_phase_stats_object(phase_stats, 'Repeated Run on same Commit Hash', comparison_details)

    assert phase_stats_object['data']['[BASELINE]']['data']['psu_energy_ac_mcp_machine']['data']['[MACHINE]']['data']['test-commit']['values'] == [10, 30]
    assert phase_stats_object['data']['[INSTALLATION]']['data']['psu_energy_ac_mcp_machine']['data']['[MACHINE]']['data']['test-commit']['values'] == [20, None]

def test_get_phase_stats_object_takes_comparison_key_from_comparison_details():
    # The comparison key of a run used to be derived a second time from the run columns. For a run without commit hash
    # it was None there, but 'None' in comparison_details, which crashed with a KeyError
    run_1 = 'a416057b-235f-41d8-9fb8-9bcc70a308e7'
    run_2 = 'f6167993-260e-41db-ab72-d9c3832f211d'
    run_3 = 'f4ed967e-7c27-4055-815f-ea437fc11d25'
    phase_stats = [_phase_stat_row(run_1, '000_[BASELINE]', 10), _phase_stat_row(run_2, '000_[BASELINE]', 20), _phase_stat_row(run_3, '000_[BASELINE]', 30)]
    comparison_details = OrderedDict({
        'abc': OrderedDict({run_1: {'index': 0}, run_3: {'index': 1}}),
        'None': OrderedDict({run_2: {'index': 0}}),
    })

    phase_stats_object = api_helpers.get_phase_stats_object(phase_stats, 'Repeated Run on same Commit Hash', comparison_details)

    assert phase_stats_object['comparison_identifiers'] == ['abc', 'None']
    key_data = phase_stats_object['data']['[BASELINE]']['data']['psu_energy_ac_mcp_machine']['data']['[MACHINE]']['data']
    assert key_data['abc']['values'] == [10, 30]
    assert key_data['None']['values'] == [20]

def test_get_phase_stats_object_rejects_run_missing_in_comparison_details():
    run_1 = 'a416057b-235f-41d8-9fb8-9bcc70a308e7'
    run_2 = 'f6167993-260e-41db-ab72-d9c3832f211d'
    phase_stats = [_phase_stat_row(run_1, '000_[BASELINE]', 10), _phase_stat_row(run_2, '000_[BASELINE]', 20)]
    comparison_details = {'test-commit': {run_1: {'index': 0}}}

    with pytest.raises(RuntimeError, match=f"Run {run_2} has phase stats but is missing in the comparison details"):
        api_helpers.get_phase_stats_object(phase_stats, 'Repeated Run on same Commit Hash', comparison_details)

def test_get_phase_stats_object_without_comparison_identifiers():
    run_1 = 'a416057b-235f-41d8-9fb8-9bcc70a308e7'
    run_2 = 'f6167993-260e-41db-ab72-d9c3832f211d'
    phase_stats = [_phase_stat_row(run_1, '000_[BASELINE]', 10), _phase_stat_row(run_2, '000_[BASELINE]', 30)]

    phase_stats_object = api_helpers.get_phase_stats_object(phase_stats)
    assert phase_stats_object['comparison_identifiers'] == [run_1, run_2]

    phase_stats_object = api_helpers.add_phase_stats_statistics(phase_stats_object) # must not fail on len(None)
    assert phase_stats_object['data']['[BASELINE]']['data']['psu_energy_ac_mcp_machine']['data']['[MACHINE]']['data'][run_2]['mean'] == 30

def test_get_phase_stats_object_phase_order_with_phases_only_in_later_run():
    run_1 = 'a416057b-235f-41d8-9fb8-9bcc70a308e7'
    run_2 = 'f6167993-260e-41db-ab72-d9c3832f211d'
    # run_2 has an additional runtime sub phase. Rows come ordered by run and then by phase like in get_phase_stats()
    phase_stats = [
        _phase_stat_row(run_1, '000_[BASELINE]', 1), _phase_stat_row(run_1, '001_[RUNTIME]', 1),
        _phase_stat_row(run_1, '002_Stress', 1), _phase_stat_row(run_1, '003_[REMOVE]', 1),
        _phase_stat_row(run_2, '000_[BASELINE]', 1), _phase_stat_row(run_2, '001_[RUNTIME]', 1),
        _phase_stat_row(run_2, '002_Warmup', 1), _phase_stat_row(run_2, '003_Stress', 1),
        _phase_stat_row(run_2, '004_Download', 1), _phase_stat_row(run_2, '005_[REMOVE]', 1),
    ]
    comparison_details = {'test-commit': {run_1: {'index': 0}, run_2: {'index': 1}}}

    phase_stats_object = api_helpers.get_phase_stats_object(phase_stats, 'Repeated Run on same Commit Hash', comparison_details)

    assert list(phase_stats_object['data'].keys()) == ['[BASELINE]', '[RUNTIME]', 'Warmup', 'Stress', 'Download', '[REMOVE]']
    assert phase_stats_object['data']['Download']['data']['psu_energy_ac_mcp_machine']['data']['[MACHINE]']['data']['test-commit']['values'] == [None, 1]

def test_get_phase_stats_object_rejects_changed_metric_type():
    run_1 = 'a416057b-235f-41d8-9fb8-9bcc70a308e7'
    run_2 = 'f6167993-260e-41db-ab72-d9c3832f211d'
    row_mean = _phase_stat_row(run_2, '000_[BASELINE]', 30)
    row_mean[4] = 'MEAN' # same metric and unit, but aggregated differently
    phase_stats = [_phase_stat_row(run_1, '000_[BASELINE]', 10), row_mean]
    comparison_details = {'test-commit': {run_1: {'index': 0}, run_2: {'index': 1}}}

    with pytest.raises(ValueError, match='types have changed: MEAN vs. TOTAL'):
        api_helpers.get_phase_stats_object(phase_stats, 'Repeated Run on same Commit Hash', comparison_details)
