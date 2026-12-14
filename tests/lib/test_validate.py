import copy

import pytest

from lib.global_config import GlobalConfig
from lib.db import DB
from lib import validate
from lib.stats_helpers import prediction_interval_p_value

RUNTIME = '004_[RUNTIME]'
BASELINE = '000_[BASELINE]'
ENERGY = 'psu_energy_ac_mcp_machine'
POWER = 'cpu_power_rapl_msr_component'
NETWORK = 'network_total_cgroup_container'

CWL = {
    'name': 'Measurement control Workload',
    'uri': 'https://example.com/measurement-control-workload',
    'filename': 'usage_scenario.yml',
    'branch': 'main',
    'comparison_window': 5,
    'significance_level': 0.01,
    'phases': {
        RUNTIME: {
            ENERGY: {'type': 'relative', 'max_stddev': 0.01, 'max_deviation': 0.01},
            NETWORK: {'type': 'absolute', 'max_stddev': 10000, 'max_deviation': 10000},
        },
        BASELINE: {
            POWER: {'type': 'relative', 'max_stddev': 0.01, 'max_deviation': 0.01},
        },
    },
}

MACHINE_ID = 1

# reference values: mean 100000, sample stddev ~7.9 => 0.008 % relative
STABLE = [100000, 100010, 99990, 100005, 99995]

def insert_control_run(energy, *, power=5000, network=1000, failed=False, archived=False, finished=True, skip_metrics=()):
    # every INSERT is its own transaction, so created_at (now()) increases with every run
    run_id = DB().fetch_one('''
        INSERT INTO runs (name, uri, branch, filename, machine_id, user_id, end_measurement, failed, archived)
        VALUES (%s, %s, %s, %s, %s, 1, %s, %s, %s)
        RETURNING id
    ''', params=(CWL['name'], CWL['uri'], CWL['branch'], CWL['filename'], MACHINE_ID, 123 if finished else None, failed, archived))[0]

    values = [
        (RUNTIME, ENERGY, '[MACHINE]', energy, 'uJ'),
        (RUNTIME, NETWORK, 'test-container', network, 'Bytes'),
        (BASELINE, POWER, 'Package_0', power, 'mW'),
        (RUNTIME, POWER, 'Package_0', 999999999, 'mW'), # not configured for this phase. Must be ignored
    ]
    for phase, metric, detail_name, value, unit in values:
        if metric in skip_metrics:
            continue
        DB().query('''
            INSERT INTO phase_stats (run_id, metric, detail_name, phase, value, type, unit)
            VALUES (%s, %s, %s, %s, %s, 'MEAN', %s)
        ''', params=(run_id, metric, detail_name, phase, value, unit))
    return run_id

def insert_reference(values=STABLE, **kwargs):
    for value in values:
        insert_control_run(value, **kwargs)


## prediction_interval_p_value

def test_p_value_known_value():
    # t = 7 / (stdev(1..5) * sqrt(1 + 1/5)) = 4.0415, dof = 4 => p = 0.0155853 (closed form for dof = 4)
    assert prediction_interval_p_value([1, 2, 3, 4, 5], 10) == pytest.approx(0.0155853, abs=1e-6)

def test_p_value_no_deviation():
    assert prediction_interval_p_value([1, 2, 3, 4, 5], 3) == pytest.approx(1.0)

def test_p_value_edge_cases():
    assert prediction_interval_p_value([5], 10) is None
    assert prediction_interval_p_value([5, 5, 5], 5) is None
    assert prediction_interval_p_value([5, 5, 5], 6) == 0.0


## validate_workload

def test_stable_reference_and_matching_run_passes():
    insert_reference()
    run_id = insert_control_run(100003)

    message = validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    joined = '\n'.join(message)
    assert f"{RUNTIME} {ENERGY} [MACHINE]" in joined
    assert f"{RUNTIME} {NETWORK} test-container" in joined
    assert f"{BASELINE} {POWER} Package_0" in joined
    assert 'n=5' in joined
    assert f"{RUNTIME} {POWER}" not in joined # only configured for baseline

def test_large_deviation_fails():
    insert_reference()
    run_id = insert_control_run(102000) # +2 %

    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    assert 'New run is significantly different' in str(e.value)
    assert 'STDDEV of reference runs' not in str(e.value)

def test_significant_but_small_deviation_passes():
    insert_reference()
    run_id = insert_control_run(100500) # +0.5 %: highly significant on this stable reference, but below max_deviation

    assert prediction_interval_p_value(STABLE, 100500) < CWL['significance_level']
    validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

def test_large_but_insignificant_deviation_passes():
    cwl = copy.deepcopy(CWL)
    cwl['phases'][RUNTIME][ENERGY]['max_stddev'] = 0.1 # allow noisy reference to isolate the t-test
    reference = [100000, 103000, 97000, 101500, 98500] # stddev ~2.4 %
    insert_reference(reference)
    run_id = insert_control_run(102000) # +2 %, but well within the noise

    assert prediction_interval_p_value(reference, 102000) > CWL['significance_level']
    validate.validate_workload(cwl, MACHINE_ID, expected_run_id=run_id)

def test_noisy_reference_fails():
    insert_reference([100000, 104000, 96000, 102000, 98000]) # stddev ~3.2 %
    run_id = insert_control_run(100000)

    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    assert 'STDDEV of reference runs' in str(e.value)
    assert f"{RUNTIME} {ENERGY} [MACHINE]" in str(e.value)

def test_absolute_type():
    insert_reference(network=1000)
    run_id = insert_control_run(100000, network=50000) # zero spread reference => p = 0 and above 10000 absolute

    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    assert f"{RUNTIME} {NETWORK} test-container" in str(e.value)
    assert '(absolute)' in str(e.value)

def test_baseline_phase_deviation_fails():
    insert_reference(power=5000)
    run_id = insert_control_run(100000, power=5500) # +10 % only in baseline

    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    error_lines = [line for line in str(e.value).split('\n') if 'Error!' in line]
    assert len(error_lines) == 1
    assert f"{BASELINE} {POWER} Package_0" in str(e.value)

def test_zero_spread_reference():
    insert_reference([100000] * 5)

    validate.validate_workload(CWL, MACHINE_ID, expected_run_id=insert_control_run(100000))

def test_zero_spread_reference_small_deviation_passes():
    insert_reference([100000] * 5)

    validate.validate_workload(CWL, MACHINE_ID, expected_run_id=insert_control_run(100100)) # +0.1 %, p = 0 but below max_deviation

def test_too_few_reference_values_passes():
    insert_control_run(100000)
    run_id = insert_control_run(200000)

    message = validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    assert 'Only 1 reference value(s) found' in '\n'.join(message)

def test_metric_missing_in_new_run_fails():
    insert_reference()
    run_id = insert_control_run(100000, skip_metrics=(NETWORK, ))

    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    assert f"{RUNTIME} {NETWORK}:\n\t=> Error! Metric not found" in str(e.value)

def test_reference_selection():
    insert_control_run(500000) # outside of comparison_window, as 5 newer runs follow
    insert_reference()
    insert_control_run(500000, failed=True)
    insert_control_run(500000, archived=True)
    insert_control_run(500000, finished=False)
    run_id = insert_control_run(100000)

    message = validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    assert 'reference 100000.0 +/- 7.91 uJ' in '\n'.join(message)

def test_validates_newest_run_without_expected_run_id():
    insert_reference()
    insert_control_run(102000) # +2 %

    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(CWL, MACHINE_ID)

    assert 'New run is significantly different' in str(e.value)

def test_expected_run_id_not_newest_fails():
    insert_reference()
    run_id = insert_control_run(100000)
    insert_control_run(100000) # a newer run

    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    assert f"but expected {run_id}" in str(e.value)

def test_no_control_run_fails():
    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(CWL, MACHINE_ID)

    assert 'No finished control workload run found' in str(e.value)

def test_newest_run_without_any_metric_fails():
    insert_reference()
    run_id = insert_control_run(100000, skip_metrics=(ENERGY, NETWORK, POWER))

    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(CWL, MACHINE_ID, expected_run_id=run_id)

    assert 'Metric not found' in str(e.value)

def test_warn_only_metric_does_not_fail(capsys):
    cwl = copy.deepcopy(CWL)
    cwl['phases'][RUNTIME][ENERGY]['warn_only'] = True
    insert_reference()
    run_id = insert_control_run(102000) # +2 %

    message = validate.validate_workload(cwl, MACHINE_ID, expected_run_id=run_id)

    assert 'Warning (warn_only)! New run is significantly different' in '\n'.join(message)
    assert 'Error!' not in '\n'.join(message)
    err = capsys.readouterr().err
    assert f"{RUNTIME} {ENERGY} [MACHINE]: => Warning (warn_only)! New run is significantly different" in err
    assert f"Machine_id (int): {MACHINE_ID}" in err
    assert f"Machine (str): {GlobalConfig().config['machine']['description']}" in err
    assert DB().fetch_one("SELECT COUNT(*) FROM system_logs WHERE level = 'error' AND message LIKE %s", params=('%warn_only failed their checks%', ))[0] == 1

def test_warn_only_metric_missing_does_not_fail():
    cwl = copy.deepcopy(CWL)
    cwl['phases'][RUNTIME][NETWORK]['warn_only'] = True
    insert_reference()
    run_id = insert_control_run(100000, skip_metrics=(NETWORK, ))

    message = validate.validate_workload(cwl, MACHINE_ID, expected_run_id=run_id)

    assert f"{RUNTIME} {NETWORK}:\n\t=> Warning (warn_only)! Metric not found" in '\n'.join(message)

def test_warn_only_does_not_mask_other_metrics():
    cwl = copy.deepcopy(CWL)
    cwl['phases'][RUNTIME][ENERGY]['warn_only'] = True
    insert_reference()
    run_id = insert_control_run(102000, power=5500) # energy +2 % (warn_only), power +10 % (fails)

    with pytest.raises(validate.ValidationWorkloadError) as e:
        validate.validate_workload(cwl, MACHINE_ID, expected_run_id=run_id)

    assert 'Warning (warn_only)! New run is significantly different' in str(e.value)
    assert 'Error! New run is significantly different' in str(e.value)

def test_warn_only_false_still_fails():
    cwl = copy.deepcopy(CWL)
    cwl['phases'][RUNTIME][ENERGY]['warn_only'] = False
    insert_reference()
    run_id = insert_control_run(102000) # +2 %

    with pytest.raises(validate.ValidationWorkloadError):
        validate.validate_workload(cwl, MACHINE_ID, expected_run_id=run_id)


## check_control_workload_config

def test_config_valid():
    validate.check_control_workload_config(CWL)

def test_config_legacy_format_rejected():
    cwl = copy.deepcopy(CWL)
    del cwl['phases']
    cwl['phase'] = RUNTIME
    cwl['metrics'] = {ENERGY: {'threshold': 0.01, 'type': 'stddev_rel'}}

    with pytest.raises(validate.ValidationWorkloadConfigError) as e:
        validate.check_control_workload_config(cwl)

    assert "['phase', 'metrics'] are not supported anymore" in str(e.value)
    assert 'See config.yml.example' in str(e.value)

@pytest.mark.parametrize('mutate, expected', [
    (lambda c: c['phases'][RUNTIME][ENERGY].update({'type': 'stddev_rel'}), "unknown type 'stddev_rel'"),
    (lambda c: c['phases'][RUNTIME][ENERGY].pop('max_deviation'), "'max_deviation' as a number >= 0"),
    (lambda c: c['phases'][RUNTIME][ENERGY].update({'threshold': 0.01}), "unknown keys ['threshold']"),
    (lambda c: c['phases'][RUNTIME][ENERGY].update({'warn_only': 'yes'}), "'warn_only' as a boolean"),
    (lambda c: c.update({'significance_level': 5}), "'significance_level' must be a number between 0 and 1"),
    (lambda c: c.update({'comparison_window': 1}), "'comparison_window' must be an integer >= 2"),
    (lambda c: c.update({'phases': {}}), "'phases' must be a non-empty dictionary"),
    (lambda c: c['phases'].update({BASELINE: {}}), f"Phase '{BASELINE}' must be a non-empty dictionary"),
])
def test_config_invalid(mutate, expected):
    cwl = copy.deepcopy(CWL)
    mutate(cwl)

    with pytest.raises(validate.ValidationWorkloadConfigError) as e:
        validate.check_control_workload_config(cwl)

    assert expected in str(e.value)
