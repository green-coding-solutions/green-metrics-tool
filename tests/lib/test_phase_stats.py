import io
import json
import math
import os
import shutil
import tempfile

from decimal import Decimal
from pathlib import Path

GMT_ROOT_DIR = Path(__file__).parent.parent.parent

import pandas
import pytest
from contextlib import redirect_stdout, redirect_stderr

from tests import test_functions as Tests
from lib.db import DB
from lib.phase_stats import build_and_store_phase_stats, _compute_metric_phase_stats
from lib.post_metric_providers.calculate_co2_intensity import calculate_co2_intensity
from lib import metric_importer
from lib.scenario_runner import ScenarioRunner
from lib.utils import container_name
from tools.phase_stats import rebuild_phase_stats

MICROJOULES_TO_KWH = 1/(3_600*1_000_000_000)

GMT_METRICS_DIR = Path(tempfile.mkdtemp(prefix='green-metrics-tool-phase-stats-'))

## Create a tmp folder only for this run
@pytest.fixture(autouse=True, scope='module')
def setup_test_metrics_tmp_folder():
    GMT_METRICS_DIR.mkdir(parents=True, exist_ok=True) # might be deleted depending on which tests run before
    yield
    shutil.rmtree(GMT_METRICS_DIR)

def import_custom_metric(run_id, metric_name, unit, measurements, detail_name='test-container'):
    df = pandas.DataFrame(measurements, columns=['time', 'value'])
    df['metric'] = metric_name
    df['detail_name'] = detail_name
    df['unit'] = unit
    metric_importer.import_measurements(df, metric_name, run_id)
    return df

def import_static_carbon_intensity(run_id, value):
    measurements = []
    for phase in Tests.TEST_MEASUREMENT_PHASES:
        # phase_stats selects with strict time > start AND time < end, so offset slightly
        measurements.append((phase['start'] + 1, value))
        measurements.append((phase['end'] - 1, value))
    import_custom_metric(
        run_id,
        'carbon_intensity_static_machine',
        'gCO2e/kWh',
        measurements,
        detail_name='static',
    )

def test_phase_stats_single_energy():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    df = Tests.import_machine_energy(run_id)

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase = %s ', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 3
    assert data[0]['metric'] == 'phase_time_syscall_system'
    assert data[0]['detail_name'] == '[SYSTEM]'
    assert data[0]['unit'] == 'us'
    assert data[0]['value'] == Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN
    assert data[0]['type'] == 'TOTAL'
    assert data[0]['sampling_rate_avg'] is None
    assert data[0]['sampling_rate_max'] is None
    assert data[0]['sampling_rate_95p'] is None


    assert data[1]['metric'] == 'psu_energy_ac_mcp_machine'
    assert data[1]['detail_name'] == '[MACHINE]'
    assert data[1]['unit'] == 'uJ'
    assert data[1]['value'] == Tests.filter_df_runtime_subphase(df, hidden=False)['value'].sum()
    assert data[1]['type'] == 'TOTAL'
    assert data[1]['sampling_rate_avg'] == 99502 # hardcoded for now. due for refactor
    assert data[1]['sampling_rate_max'] == 101999 # hardcoded for now. due for refactor
    assert data[1]['sampling_rate_95p'] == 100183 # hardcoded for now. due for refactor
    assert isinstance(data[1]['sampling_rate_95p'], int)

    assert data[2]['metric'] == 'psu_power_ac_mcp_machine'
    assert data[2]['detail_name'] == '[MACHINE]'
    assert data[2]['unit'] == 'mW'
    assert data[2]['value'] == 8384760 # hardcoded bc it is not energy / divided by total_runtime but rather by the samples seen
    assert data[2]['type'] == 'MEAN'
    assert data[2]['sampling_rate_avg'] == 99502 # hardcoded for now. due for refactor
    assert data[2]['sampling_rate_max'] == 101999  # hardcoded for now. due for refactor
    assert data[2]['sampling_rate_95p'] == 100183  # hardcoded for now. due for refactor
    assert isinstance(data[2]['sampling_rate_95p'], int)

def test_phase_stats_single_container():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_cpu_utilization_container(run_id)

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase = %s ORDER BY metric, detail_name, type', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 3
    assert data[2]['metric'] == 'phase_time_syscall_system'
    assert data[2]['detail_name'] == '[SYSTEM]'
    assert data[2]['unit'] == 'us'
    assert data[2]['value'] == Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN
    assert data[2]['type'] == 'TOTAL'

    assert data[0]['metric'] == 'cpu_utilization_cgroup_container'
    assert data[0]['sampling_rate_avg'] == 99956
    assert data[0]['sampling_rate_max'] == 101708
    assert data[0]['sampling_rate_95p'] == 100602
    assert isinstance(data[0]['sampling_rate_95p'], int)


def test_phase_stats_sub_phase():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    df_cpu_energy = Tests.import_cpu_energy(run_id)
    df_cpu_utilization = Tests.import_cpu_utilization_container(run_id)


    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p, phase FROM phase_stats WHERE phase LIKE %s ORDER BY phase, metric, detail_name, type', params=('%Stress', ), fetch_mode='dict')

    assert len(data) == 5
    assert data[4]['metric'] == 'phase_time_syscall_system'
    assert data[4]['phase'] == '007_Stress'
    assert data[4]['value'] == Tests.TEST_MEASUREMENT_STRESS_SUBPHASE_DURATION
    assert data[4]['type'] == 'TOTAL'
    assert data[4]['unit'] == 'us'
    assert data[4]['detail_name'] == '[SYSTEM]'
    assert data[4]['sampling_rate_avg'] is None
    assert data[4]['sampling_rate_max'] is None
    assert data[4]['sampling_rate_95p'] is None


    assert data[0]['metric'] == 'cpu_energy_rapl_msr_component'
    assert data[0]['phase'] == '007_Stress'
    assert data[0]['value'] == Tests.filter_df_runtime_subphase(df_cpu_energy, phase_name='Stress')['value'].sum()
    assert data[0]['type'] == 'TOTAL'
    assert data[0]['unit'] == 'uJ'
    assert data[0]['detail_name'] == 'Package_0'
    assert data[0]['sampling_rate_avg'] == 100105 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring
    assert data[0]['sampling_rate_max'] == 101764 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring
    assert data[0]['sampling_rate_95p'] == 101364 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring


    df = df_cpu_utilization.loc[df_cpu_utilization['detail_name'] == data[3]['detail_name']]
    df = Tests.filter_df_runtime_subphase(df, phase_name='Stress')
    df['weighted_value'] = df['value'] * df['time_diff']
    assert data[3]['metric'] == 'cpu_utilization_cgroup_container'
    assert data[3]['phase'] == '007_Stress'
    assert data[3]['value'] == round(df['weighted_value'].sum() / df['time_diff'].sum())
    assert data[3]['type'] == 'MEAN'
    assert data[3]['unit'] == 'Ratio'
    assert data[3]['detail_name'] == df_cpu_utilization['detail_name'].iloc[1]
    assert data[3]['sampling_rate_avg'] == 100413
    assert data[3]['sampling_rate_max'] == 101708
    assert data[3]['sampling_rate_95p'] == 101392

    df = df_cpu_utilization.loc[df_cpu_utilization['detail_name'] == data[2]['detail_name']]
    df = Tests.filter_df_runtime_subphase(df, phase_name='Stress')
    df['weighted_value'] = df['value'] * df['time_diff']
    assert data[2]['metric'] == 'cpu_utilization_cgroup_container'
    assert data[2]['phase'] == '007_Stress'
    assert data[2]['value'] == round(df['weighted_value'].sum() / df['time_diff'].sum())
    assert data[2]['type'] == 'MEAN'
    assert data[2]['unit'] == 'Ratio'
    assert data[2]['detail_name'] == df_cpu_utilization['detail_name'].iloc[0]
    assert data[2]['sampling_rate_avg'] == 100413
    assert data[2]['sampling_rate_max'] == 101708
    assert data[2]['sampling_rate_95p'] == 101392

def test_phase_stats_multi():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    df_machine_energy = Tests.import_machine_energy(run_id)
    df_cpu_energy = Tests.import_cpu_energy(run_id)

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p, phase FROM phase_stats WHERE phase = %s ORDER BY metric, detail_name, type', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 5
    assert data[0]['metric'] == 'cpu_energy_rapl_msr_component'
    assert data[0]['phase'] == '004_[RUNTIME]'
    assert data[0]['value'] == Tests.filter_df_runtime_subphase(df_cpu_energy, hidden=False)['value'].sum()
    assert data[0]['type'] == 'TOTAL'
    assert data[0]['unit'] == 'uJ'
    assert data[0]['detail_name'] == 'Package_0'
    assert data[0]['sampling_rate_avg'] == 99524
    assert data[0]['sampling_rate_max'] == 101764
    assert data[0]['sampling_rate_95p'] ==  100111

    assert data[1]['metric'] == 'cpu_power_rapl_msr_component'
    assert data[1]['phase'] == '004_[RUNTIME]'
    assert data[1]['value'] == 4728 # hardcoded bc it is not energy / divided by total_runtime but rather by the samples seen
    assert data[1]['type'] == 'MEAN'
    assert data[1]['unit'] == 'mW'
    assert data[1]['detail_name'] == 'Package_0'
    assert data[1]['sampling_rate_avg'] == 99524 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring
    assert data[1]['sampling_rate_max'] == 101764 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring
    assert data[1]['sampling_rate_95p'] ==  100111 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring


    assert data[3]['metric'] == 'psu_energy_ac_mcp_machine'
    assert data[3]['phase'] == '004_[RUNTIME]'
    assert data[3]['value'] == Tests.filter_df_runtime_subphase(df_machine_energy, hidden=False)['value'].sum()
    assert data[3]['type'] == 'TOTAL'
    assert data[3]['unit'] == 'uJ'
    assert data[3]['detail_name'] == '[MACHINE]'
    assert data[3]['sampling_rate_avg'] == 99502 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring
    assert data[3]['sampling_rate_max'] == 101999 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring
    assert data[3]['sampling_rate_95p'] ==  100183 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring

    assert data[4]['metric'] == 'psu_power_ac_mcp_machine'
    assert data[4]['phase'] == '004_[RUNTIME]'
    assert data[4]['value'] == 8384760 # hardcoded bc it is not energy / divided by total_runtime but rather by the samples seen
    assert data[4]['type'] == 'MEAN'
    assert data[4]['unit'] == 'mW'
    assert data[4]['detail_name'] == '[MACHINE]'
    assert data[4]['sampling_rate_avg'] == 99502 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring
    assert data[4]['sampling_rate_max'] == 101999 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring
    assert data[4]['sampling_rate_95p'] ==  100183 # hardcoded for now ... try Tests.filter_df_runtime_subphase(df_cpu_energy)['time_diff'].mean() when refactoring


'''
    The weighted average is notoiously hard to replay, this we work here
    with only static values. Otherwise we need to re-create SQL functions, which kind if defys the use-case of a test to
    not introduce possilby errorneous code, but test against a ground truth
'''
def test_cpu_utilization_weighted_average_multi():

    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    df_cpu_utilization = Tests.import_cpu_utilization_container(run_id)

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p, phase FROM phase_stats WHERE phase = %s ORDER BY metric, detail_name, type', params=('004_[RUNTIME]', ), fetch_mode='dict')
    assert len(data) == 3


    df = df_cpu_utilization.loc[df_cpu_utilization['detail_name'] == data[1]['detail_name']]
    df = Tests.filter_df_runtime_subphase(df)

    assert data[1]['metric'] == 'cpu_utilization_cgroup_container'
    assert data[1]['phase'] == '004_[RUNTIME]'
    assert data[1]['value'] == 8
    assert data[1]['type'] == 'MEAN'
    assert data[1]['unit'] == 'Ratio'
    assert data[1]['detail_name'] == '939f410a21730a2275e91b8a949884f7f426b89e50e8b2ffceca271b6a4573b6'
    assert data[1]['sampling_rate_avg'] == 99956
    assert data[1]['sampling_rate_max'] == 101708
    assert data[1]['sampling_rate_95p'] ==  100602

    assert data[0]['metric'] == 'cpu_utilization_cgroup_container'
    assert data[0]['phase'] == '004_[RUNTIME]'
    assert data[0]['value'] == 1285
    assert data[0]['type'] == 'MEAN'
    assert data[0]['unit'] == 'Ratio'
    assert data[0]['detail_name'] == '38d1e484f336c40a6e60e4518915a4e385f62fdddd47994d6adcb4fb294b2ec8'
    assert data[1]['sampling_rate_avg'] == 99956
    assert data[1]['sampling_rate_max'] == 101708
    assert data[1]['sampling_rate_95p'] ==  100602


def test_phase_embodied_and_operational_carbon():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_machine_energy(run_id)

    carbon_intensity_value = 436
    import_static_carbon_intensity(run_id, carbon_intensity_value)

    calculate_co2_intensity(run_id)

    sci = {"R":0,"EL":4,"RS":1,"TE":181000}
    build_and_store_phase_stats(run_id, sci=sci)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p, phase FROM phase_stats WHERE phase = %s ', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 6
    psu_energy_ac_mcp_machine = next(d for d in data if d['metric'] == 'psu_energy_ac_mcp_machine')
    psu_carbon_ac_mcp_machine = next(d for d in data if d['metric'] == 'psu_carbon_ac_mcp_machine')

    assert psu_carbon_ac_mcp_machine['detail_name'] == '[MACHINE]_carbon_intensity_static_machine_static'
    assert psu_carbon_ac_mcp_machine['unit'] == 'ugCO2e'

    operational_carbon_expected = int(psu_energy_ac_mcp_machine['value'] * MICROJOULES_TO_KWH * carbon_intensity_value * 1_000_000)
    assert psu_carbon_ac_mcp_machine['value'] == pytest.approx(operational_carbon_expected, abs=10)
    assert psu_carbon_ac_mcp_machine['type'] == 'TOTAL'

    phase_time_in_years = Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN_S / (60 * 60 * 24 * 365)
    embodied_carbon_expected = int((phase_time_in_years / sci['EL']) * sci['TE'] * sci['RS'] * 1_000_000)

    embodied_carbon_share_machine = next(d for d in data if d['metric'] == 'embodied_carbon_share_machine')
    assert embodied_carbon_share_machine['detail_name'] == '[SYSTEM]'
    assert embodied_carbon_share_machine['unit'] == 'ugCO2e'
    assert embodied_carbon_share_machine['value'] == embodied_carbon_expected
    assert embodied_carbon_share_machine['type'] == 'TOTAL'

    assert embodied_carbon_share_machine['sampling_rate_avg'] is None
    assert embodied_carbon_share_machine['sampling_rate_max'] is None
    assert embodied_carbon_share_machine['sampling_rate_95p'] is None


def test_phase_operational_carbon_generated_for_cpu_component():
    # Regression test: carbon must be generated for energy components (e.g. CPU), not only for the machine.
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    df = Tests.import_cpu_energy(run_id)

    carbon_intensity_value = 436
    import_static_carbon_intensity(run_id, carbon_intensity_value)

    calculate_co2_intensity(run_id)

    build_and_store_phase_stats(run_id, sci={})

    data = DB().fetch_all(
        'SELECT metric, detail_name, unit, value, type FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('004_[RUNTIME]', 'cpu_carbon_rapl_msr_component'), fetch_mode='dict'
    )

    assert len(data) == 1, 'CPU component carbon metric must be generated in phase_stats'
    cpu_carbon = data[0]
    assert cpu_carbon['metric'] == 'cpu_carbon_rapl_msr_component'
    assert cpu_carbon['detail_name'] == 'Package_0_carbon_intensity_static_machine_static'
    assert cpu_carbon['unit'] == 'ugCO2e'
    assert cpu_carbon['type'] == 'TOTAL'

    cpu_energy = Tests.filter_df_runtime_subphase(df, hidden=False)['value'].sum()
    operational_carbon_expected = int(cpu_energy * MICROJOULES_TO_KWH * carbon_intensity_value * 1_000_000)
    assert cpu_carbon['value'] == pytest.approx(operational_carbon_expected, abs=10)


def test_phase_operational_carbon_uses_dynamic_intensity_without_sci_i():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    energy_df = Tests.import_machine_energy(run_id)
    stress_phase = next(phase for phase in Tests.TEST_MEASUREMENT_PHASES if phase['name'] == 'Stress')

    import_custom_metric(
        run_id,
        'carbon_intensity_elephant_machine',
        'gCO2e/kWh',
        [
            [stress_phase['start'] + 100, 200],
            [stress_phase['start'] + 500_000, 200],
            [stress_phase['end'] - 100, 200],
        ],
        detail_name='simulation',
    )

    calculate_co2_intensity(run_id)
    build_and_store_phase_stats(run_id, sci={})

    data = DB().fetch_one(
        'SELECT value FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('007_Stress', 'psu_carbon_ac_mcp_machine'),
    )

    stress_energy = int(Tests.filter_df_runtime_subphase(energy_df, hidden=False, phase_name='Stress')['value'].sum())
    operational_carbon_expected = round(Decimal(stress_energy) / Decimal(3_600_000) * Decimal(200))
    assert data[0] == operational_carbon_expected

def test_phase_stats_energy_one_measurement():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_cpu_energy(run_id, filename='cpu_energy_rapl_msr_component_single_measurement.log')

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase = %s ORDER BY metric, detail_name, type', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 3
    assert data[2]['metric'] == 'phase_time_syscall_system'
    assert data[2]['detail_name'] == '[SYSTEM]'
    assert data[2]['value'] == Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN
    assert data[2]['sampling_rate_95p'] is None

    assert data[0]['metric'] == 'cpu_energy_rapl_msr_component'
    assert data[0]['detail_name'] == 'Package_0'
    assert data[0]['value'] == 412000
    assert data[0]['sampling_rate_95p'] is None

def test_phase_stats_hidden_energy():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    df = Tests.import_cpu_energy(run_id)

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase LIKE %s ORDER BY phase, metric, detail_name, type', params=('%_Hidden warmup', ), fetch_mode='dict')

    assert len(data) == 3
    assert data[2]['metric'] == 'phase_time_syscall_system'
    assert data[2]['detail_name'] == '[SYSTEM]'
    assert data[2]['value'] == Tests.TEST_MEASUREMENT_HIDDEN_WARMUP_SUBPHASE_DURATION
    assert data[2]['sampling_rate_95p'] is None

    assert data[0]['metric'] == 'cpu_energy_rapl_msr_component'
    assert data[0]['detail_name'] == 'Package_0'
    assert data[0]['value'] == Tests.filter_df_runtime_subphase(df, phase_name='Hidden warmup')['value'].sum()
    assert data[0]['sampling_rate_95p'] == 99361


def test_phase_stats_network_io_one_measurement():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)

    with pytest.raises(RuntimeError) as e:
        Tests.import_network_io_procfs(run_id, filename='network_io_procfs_system_single_measurement.log')

    assert str(e.value) == 'Metrics provider network_io_procfs_system seems to have not produced any measurements. Metrics log file was empty. Either consider having a higher sample rate or turn off provider.'



def test_phase_stats_network_io_phase_border_in():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    df_network_io = Tests.import_network_io_procfs(run_id, filename='network_io_procfs_system_two_measurements_at_phase_border_in.log')

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase = %s ORDER BY metric, detail_name, type', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 5
    assert data[4]['metric'] == 'phase_time_syscall_system'
    assert data[4]['detail_name'] == '[SYSTEM]'
    assert data[4]['value'] == Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN
    assert data[4]['sampling_rate_95p'] is None

    assert data[2]['metric'] == 'network_total_procfs_system'
    assert data[2]['detail_name'] == 'CURRENT_ACTUAL_NETWORK_INTERFACE'
    assert data[2]['value'] == 100 # as seen in file network_io_procfs_system_two_measurements_at_phase_border.log
    assert data[2]['sampling_rate_95p'] is None
    assert data[2]['sampling_rate_avg'] is None
    assert data[2]['sampling_rate_max'] is None

    df = df_network_io.loc[df_network_io['detail_name'] == data[0]['detail_name']]
    assert data[0]['metric'] == 'network_io_procfs_system'
    assert data[0]['detail_name'] == 'CURRENT_ACTUAL_NETWORK_INTERFACE'
    assert data[0]['value'] == round(Tests.filter_df_runtime_subphase(df, hidden=False)['value'].sum()/Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN * 1e6)
    assert data[0]['sampling_rate_95p'] is None
    assert data[0]['sampling_rate_avg'] is None
    assert data[0]['sampling_rate_max'] is None

def test_phase_stats_network_io_phase_border_out():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_network_io_procfs(run_id, filename='network_io_procfs_system_two_measurements_at_phase_border_out.log')

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase = %s ', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 1
    assert data[0]['metric'] == 'phase_time_syscall_system'
    assert data[0]['detail_name'] == '[SYSTEM]'
    assert data[0]['value'] == Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN
    assert data[0]['sampling_rate_95p'] is None

def test_phase_stats_network_io_in_hidden_phase():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_network_io_procfs(run_id, filename='network_io_procfs_system_in_hidden_phase.log')

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase = %s ', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 1
    assert data[0]['metric'] == 'phase_time_syscall_system'
    assert data[0]['detail_name'] == '[SYSTEM]'
    assert data[0]['value'] == Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN
    assert data[0]['sampling_rate_95p'] is None

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase LIKE %s ORDER BY phase, metric, detail_name, type', params=('%_Hidden warmup', ), fetch_mode='dict')

    assert len(data) == 5
    assert data[4]['metric'] == 'phase_time_syscall_system'
    assert data[4]['detail_name'] == '[SYSTEM]'
    assert data[4]['value'] == Tests.TEST_MEASUREMENT_HIDDEN_WARMUP_SUBPHASE_DURATION
    assert data[4]['sampling_rate_95p'] is None

    assert data[2]['metric'] == 'network_total_procfs_system'
    assert data[2]['detail_name'] == 'CURRENT_ACTUAL_NETWORK_INTERFACE'
    assert data[2]['value'] == 200 # as seen in file network_io_procfs_system_in_hidden_phase.log
    assert data[2]['sampling_rate_95p'] == 99999


def test_phase_stats_network_procfs_manually_verifyable():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    df_network_io = Tests.import_network_io_procfs(run_id, filename='network_io_procfs_system_two_measurements.log')

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase = %s ORDER BY metric, detail_name, type', params=('008_Download', ), fetch_mode='dict')

    assert len(data) == 5

    assert data[4]['metric'] == 'phase_time_syscall_system'
    assert data[4]['detail_name'] == '[SYSTEM]'
    assert data[4]['unit'] == 'us'
    assert data[4]['value'] == Tests.TEST_MEASUREMENT_DOWNLOAD_SUBPHASE_DURATION
    assert data[4]['type'] == 'TOTAL'
    assert data[4]['sampling_rate_avg'] is None
    assert data[4]['sampling_rate_max'] is None
    assert data[4]['sampling_rate_95p'] is None

    df = df_network_io.loc[df_network_io['detail_name'] == data[2]['detail_name']]
    assert data[2]['metric'] == 'network_total_procfs_system'
    assert data[2]['detail_name'] == 'CURRENT_ACTUAL_NETWORK_INTERFACE'
    assert data[2]['value'] == 3003 # hardcoded as readable in file
    assert data[2]['sampling_rate_avg'] == 100000 # we fixed it manually to 100000
    assert data[2]['sampling_rate_max'] == 100000
    assert data[2]['sampling_rate_95p'] == 100000
    assert isinstance(data[2]['sampling_rate_95p'], int)

    df = df_network_io.loc[df_network_io['detail_name'] == data[0]['detail_name']]
    assert data[0]['metric'] == 'network_io_procfs_system'
    assert data[0]['detail_name'] == 'CURRENT_ACTUAL_NETWORK_INTERFACE'
    assert data[0]['value'] == 10010
    assert data[0]['sampling_rate_avg'] == 100000 # we fixed it manually to 100000
    assert data[0]['sampling_rate_max'] == 100000
    assert data[0]['sampling_rate_95p'] == 100000
    assert isinstance(data[0]['sampling_rate_95p'], int)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase = %s ORDER BY metric, detail_name, type', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 5

    assert data[4]['metric'] == 'phase_time_syscall_system'
    assert data[4]['detail_name'] == '[SYSTEM]'
    assert data[4]['unit'] == 'us'
    assert data[4]['value'] == Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN
    assert data[4]['type'] == 'TOTAL'
    assert data[4]['sampling_rate_avg'] is None
    assert data[4]['sampling_rate_max'] is None
    assert data[4]['sampling_rate_95p'] is None


    df = df_network_io.loc[df_network_io['detail_name'] == data[2]['detail_name']]
    assert data[2]['metric'] == 'network_total_procfs_system'
    assert data[2]['detail_name'] == 'CURRENT_ACTUAL_NETWORK_INTERFACE'
    assert data[2]['value'] == Tests.filter_df_runtime_subphase(df, hidden=False)['value'].sum()
    assert data[2]['sampling_rate_avg'] == 100000 # we fixed it manually to 100000
    assert data[2]['sampling_rate_max'] == 100000
    assert data[2]['sampling_rate_95p'] == 100000
    assert isinstance(data[2]['sampling_rate_95p'], int)

    df = df_network_io.loc[df_network_io['detail_name'] == data[0]['detail_name']]
    assert data[0]['metric'] == 'network_io_procfs_system'
    assert data[0]['detail_name'] == 'CURRENT_ACTUAL_NETWORK_INTERFACE'
    assert data[0]['value'] == 878
    assert data[0]['sampling_rate_avg'] == 100000 # we fixed it manually to 100000
    assert data[0]['sampling_rate_max'] == 100000
    assert data[0]['sampling_rate_95p'] == 100000
    assert isinstance(data[0]['sampling_rate_95p'], int)



def test_phase_stats_network_procfs():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    df_network_io = Tests.import_network_io_procfs(run_id, filename='network_io_procfs_system.log')

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all('SELECT metric, detail_name, unit, value, type, sampling_rate_avg, sampling_rate_max, sampling_rate_95p FROM phase_stats WHERE phase = %s ', params=('004_[RUNTIME]', ), fetch_mode='dict')

    assert len(data) == 27

    # The [RUNTIME] rows are INSERTed and then their MEAN rows UPDATEd in reconstruct_runtime_phase().
    # Their physical (= unordered SELECT) order thus depends on tuple size / page free space and is not
    # stable. So we look rows up by (metric, detail_name) instead of relying on positional indices.
    rows = {(row['metric'], row['detail_name']): row for row in data}
    assert len(rows) == 27

    row = rows[('network_total_procfs_system', 'wlp170s0')]
    df = df_network_io.loc[df_network_io['detail_name'] == 'wlp170s0']
    assert row['value'] == Tests.filter_df_runtime_subphase(df, hidden=False)['value'].sum()
    assert row['sampling_rate_avg'] == 99771
    assert row['sampling_rate_max'] == 101780
    assert row['sampling_rate_95p'] == 100411
    assert isinstance(row['sampling_rate_95p'], int)

    row = rows[('network_total_procfs_system', 'br-f1a25ccf9cd0')]
    df = df_network_io.loc[df_network_io['detail_name'] == 'br-f1a25ccf9cd0']
    assert row['value'] == Tests.filter_df_runtime_subphase(df, hidden=False)['value'].sum()

    row = rows[('network_io_procfs_system', 'docker0')]
    df = df_network_io.loc[df_network_io['detail_name'] == 'docker0']
    assert row['value'] == round(Tests.filter_df_runtime_subphase(df, hidden=False)['value'].sum()/Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN * 1e6)
    assert row['sampling_rate_avg'] == 99771
    assert row['sampling_rate_max'] == 101780
    assert row['sampling_rate_95p'] == 100411
    assert isinstance(row['sampling_rate_95p'], int)


def test_phase_stats_network_data():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_network_io_cgroup_container(run_id)

    test_sci_config = {
        'N': 0.001,    # Network energy intensity (kWh/GB)
    }
    import_static_carbon_intensity(run_id, 500)

    build_and_store_phase_stats(run_id, sci=test_sci_config)

    # Network energy data
    network_energy_data = DB().fetch_all(
        'SELECT metric, detail_name, unit, value, type, phase FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('004_[RUNTIME]', 'network_energy_formula_global'), fetch_mode='dict'
    )

    assert len(network_energy_data) == 1, f"Expected 1 network energy formula entry, got {len(network_energy_data)}"

    network_energy_entry = network_energy_data[0]
    assert network_energy_entry['metric'] == 'network_energy_formula_global'
    assert network_energy_entry['detail_name'] == '[FORMULA]'
    assert network_energy_entry['unit'] == 'uJ'
    assert network_energy_entry['type'] == 'TOTAL'
    assert network_energy_entry['phase'] == '004_[RUNTIME]'

    network_totals = DB().fetch_all(
        'SELECT detail_name, value FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('004_[RUNTIME]', 'network_total_cgroup_container'), fetch_mode='dict'
    )
    total_network_bytes = sum(row['value'] for row in network_totals)
    expected_network_energy_kwh = Decimal(total_network_bytes) / 1_000_000_000 * Decimal(test_sci_config['N'])
    expected_network_energy_uj = expected_network_energy_kwh * 3_600_000_000_000
    assert math.isclose(network_energy_entry['value'], expected_network_energy_uj, abs_tol=1e-3), f"Expected network energy: {expected_network_energy_uj}, got: {network_energy_entry['value']}"

    # Network carbon data
    network_carbon_data = DB().fetch_all(
        'SELECT metric, detail_name, unit, value, type FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('004_[RUNTIME]', 'network_carbon_formula_global'), fetch_mode='dict'
    )

    assert len(network_carbon_data) == 1, "Expected 1 network carbon formula entry"

    network_carbon_entry = network_carbon_data[0]
    # expected_network_carbon_ug = expected_network_energy_kwh * Decimal(500) * 1_000_000 # not used ATM. See below

    assert network_carbon_entry['metric'] == 'network_carbon_formula_global'
    assert network_carbon_entry['detail_name'] == '[FORMULA]'
    assert network_carbon_entry['unit'] == 'ugCO2e'
    assert network_carbon_entry['type'] == 'TOTAL'
    assert network_carbon_entry['value'] == 6 # due to multiple rounding steps the current data actually gives 7 when calculated directly, but the rounding gets it down to 6


def test_phase_stats_network_carbon_uses_dynamic_intensity_without_sci_i():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_network_io_cgroup_container(run_id)

    carbon_measurements = []
    for phase in Tests.TEST_MEASUREMENT_PHASES:
        if ']' not in phase['name'] and not phase['hidden']:
            carbon_measurements.extend([
                [phase['start'] + 100, 200],
                [phase['start'] + ((phase['end'] - phase['start']) // 2), 200],
                [phase['end'] - 100, 200],
            ])

    import_custom_metric(
        run_id,
        'carbon_intensity_elephant_machine',
        'gCO2e/kWh',
        carbon_measurements,
        detail_name='simulation',
    )

    build_and_store_phase_stats(run_id, sci={'N': 0.001})

    network_carbon_data = DB().fetch_all(
        'SELECT metric, detail_name, unit, value, type FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('004_[RUNTIME]', 'network_carbon_formula_global'), fetch_mode='dict'
    )

    assert len(network_carbon_data) == 1
    assert network_carbon_data[0]['value'] > 0

def test_network_power_formula_is_energy_over_duration():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_network_io_cgroup_container(run_id)

    build_and_store_phase_stats(run_id, sci={'N': 0.001})

    data = DB().fetch_all(
        'SELECT metric, unit, value FROM phase_stats WHERE phase = %s AND metric IN (%s, %s)',
        params=('004_[RUNTIME]', 'network_energy_formula_global', 'network_power_formula_global'), fetch_mode='dict'
    )
    energy = next(d for d in data if d['metric'] == 'network_energy_formula_global')
    power = next(d for d in data if d['metric'] == 'network_power_formula_global')

    assert energy['unit'] == 'uJ'
    assert power['unit'] == 'mW'
    assert energy['value'] > 0
    assert power['value'] == pytest.approx(energy['value'] / Tests.TEST_MEASUREMENT_RUNTIME_DURATION_NON_HIDDEN_S / 1_000, abs=1)

def test_sci_calculation_for_custom_metric():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_machine_energy(run_id)  # Machine energy component
    custom_metric_value = 250
    import_custom_metric(
        run_id,
        'custom_hits',
        'Custom Hits',
        [
            (Tests.TEST_MEASUREMENT_PHASES[7]['start'] + 100_000, custom_metric_value),
        ],
        detail_name='gcb-alpine-stress',
    )

    import_static_carbon_intensity(run_id, 500)

    calculate_co2_intensity(run_id)

    # Define comprehensive SCI configuration with all required parameters
    test_sci_config = {
        'EL': 4,       # Expected lifespan (years)
        'TE': 300000,  # Total embodied emissions (gCO2e)
        'RS': 1,       # Resource share (100%)
    }

    build_and_store_phase_stats(run_id, sci=test_sci_config, sci_metrics=['custom_hits'])

    machine_carbon_data = DB().fetch_all(
        'SELECT metric, value, unit FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('007_Stress', 'psu_carbon_ac_mcp_machine'), fetch_mode='dict'
    )
    assert len(machine_carbon_data) == 1, "Machine carbon should be calculated"
    machine_carbon_ug = machine_carbon_data[0]['value']

    embodied_carbon_data = DB().fetch_all(
        'SELECT metric, value, unit FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('007_Stress', 'embodied_carbon_share_machine'), fetch_mode='dict'
    )
    assert len(embodied_carbon_data) == 1, "Embodied carbon should be calculated"
    embodied_carbon_ug = embodied_carbon_data[0]['value']

    sci_data = DB().fetch_all(
        'SELECT value, unit FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('007_Stress', 'custom_hits_sci_global'), fetch_mode='dict'
    )
    assert len(sci_data) == 1, "SCI should be calculated for the custom metric"
    sci_entry = sci_data[0]

    expected_unit = 'ugCO2e/Custom Hits'
    assert sci_entry['unit'] == expected_unit

    expected_sci_value = (machine_carbon_ug + embodied_carbon_ug) / Decimal(custom_metric_value)
    assert math.isclose(abs(sci_entry['value']), expected_sci_value, abs_tol=1), f"SCI calculation should be correct. Expected: {expected_sci_value}, got: {sci_entry['value']}"

def test_phase_stats_process_user_custom_metrics():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    import_custom_metric(
        run_id,
        'custom_my_coolness',
        'gigacools',
        [
            (Tests.TEST_MEASUREMENT_PHASES[7]['start'] + 100_000, 40),
            (Tests.TEST_MEASUREMENT_PHASES[7]['start'] + 300_000, 2),
        ],
        detail_name='gcb-alpine-stress',
    )

    build_and_store_phase_stats(run_id)

    stress_phase_data = DB().fetch_one(
        'SELECT metric, detail_name, unit, value, type FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('007_Stress', 'custom_my_coolness'),
        fetch_mode='dict',
    )

    assert stress_phase_data['metric'] == 'custom_my_coolness'
    assert stress_phase_data['detail_name'] == 'gcb-alpine-stress'
    assert stress_phase_data['unit'] == 'gigacools'
    assert stress_phase_data['value'] == 42
    assert stress_phase_data['type'] == 'TOTAL'

    runtime_data = DB().fetch_one(
        'SELECT metric, detail_name, unit, value, type FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('004_[RUNTIME]', 'custom_my_coolness'),
        fetch_mode='dict',
    )

    assert runtime_data['metric'] == 'custom_my_coolness'
    assert runtime_data['detail_name'] == 'gcb-alpine-stress'
    assert runtime_data['unit'] == 'gigacools'
    assert runtime_data['value'] == 42
    assert runtime_data['type'] == 'TOTAL'

def test_phase_stats_custom_metric_default_fills_phases_without_data():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    import_custom_metric(
        run_id,
        'custom_my_coolness',
        'gigacools',
        [
            (Tests.TEST_MEASUREMENT_PHASES[7]['start'] + 100_000, 40),
            (Tests.TEST_MEASUREMENT_PHASES[7]['start'] + 300_000, 2),
        ],
        detail_name='gcb-alpine-stress',
    )

    build_and_store_phase_stats(run_id, custom_metric_defaults={'custom_my_coolness': {'value': 5, 'unit': 'gigacools'}})

    data = DB().fetch_all(
        'SELECT phase, detail_name, unit, value, type FROM phase_stats WHERE run_id = %s AND metric = %s',
        params=(run_id, 'custom_my_coolness'),
        fetch_mode='dict',
    )
    values = {row['phase']: row['value'] for row in data}

    assert all(row['detail_name'] == 'gcb-alpine-stress' for row in data)
    assert all(row['unit'] == 'gigacools' for row in data)
    assert all(row['type'] == 'TOTAL' for row in data)

    assert values['007_Stress'] == 42 # captured values win over the default
    for phase in ('000_[BASELINE]', '001_[INSTALLATION]', '002_[BOOT]', '003_[IDLE]', '005_Idle a bit', '006_Hidden warmup', '008_Download', '009_Hidden cleanup', '010_[REMOVE]'):
        assert values[phase] == 5, f"Phase {phase} should hold the default, got {values.get(phase)}"
    assert values['004_[RUNTIME]'] == 5 + 42 + 5 # only the visible flow phases are summed up
    assert len(data) == len(Tests.TEST_MEASUREMENT_PHASES)

    assert DB().fetch_all('SELECT message FROM warnings WHERE run_id = %s', params=(run_id, )) == []

def test_phase_stats_custom_metric_default_never_captured():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_machine_energy(run_id) # some metric must exist for phase_stats to run at all

    build_and_store_phase_stats(run_id, custom_metric_defaults={'custom_errors': {'value': 0, 'unit': 'Errors'}})

    data = DB().fetch_all(
        'SELECT phase, detail_name, unit, value, type FROM phase_stats WHERE run_id = %s AND metric = %s',
        params=(run_id, 'custom_errors'),
        fetch_mode='dict',
    )

    assert len(data) == len(Tests.TEST_MEASUREMENT_PHASES)
    assert all(row['detail_name'] == '[DEFAULT]' for row in data)
    assert all(row['unit'] == 'Errors' for row in data)
    assert all(row['value'] == 0 for row in data)
    assert all(row['type'] == 'TOTAL' for row in data)

def test_phase_stats_custom_metric_default_without_any_measurements():
    # e.g. all metric providers disabled and the custom metric never printed: there is no measurement_metrics row at all
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)

    build_and_store_phase_stats(run_id, custom_metric_defaults={'custom_errors': {'value': 3, 'unit': 'Errors'}})

    data = DB().fetch_all(
        'SELECT phase, detail_name, value FROM phase_stats WHERE run_id = %s AND metric = %s',
        params=(run_id, 'custom_errors'), fetch_mode='dict'
    )
    values = {row['phase']: row['value'] for row in data}

    assert len(data) == len(Tests.TEST_MEASUREMENT_PHASES)
    assert all(row['detail_name'] == '[DEFAULT]' for row in data)
    assert values['007_Stress'] == 3
    assert values['004_[RUNTIME]'] == 3 * 3 # the three visible flow phases

def test_phase_stats_no_measurements_and_no_defaults_stores_nothing():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)

    build_and_store_phase_stats(run_id)

    assert DB().fetch_all('SELECT id FROM phase_stats WHERE run_id = %s', params=(run_id, )) == []

def test_phase_stats_custom_metric_unit_with_csv_special_chars():
    # units are free text from the usage_scenario and must not break the CSV based COPY into phase_stats
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    import_custom_metric(
        run_id,
        'custom_captured',
        'Hits, "total"',
        [(Tests.TEST_MEASUREMENT_PHASES[7]['start'] + 100_000, 42)],
        detail_name='gcb-alpine-stress',
    )

    build_and_store_phase_stats(run_id, custom_metric_defaults={'custom_never_captured': {'value': 1, 'unit': 'Errors, "fatal"'}})

    captured = DB().fetch_one(
        'SELECT unit, value FROM phase_stats WHERE run_id = %s AND metric = %s AND phase = %s',
        params=(run_id, 'custom_captured', '007_Stress'), fetch_mode='dict'
    )
    assert captured == {'unit': 'Hits, "total"', 'value': 42}

    defaulted = DB().fetch_one(
        'SELECT unit, value FROM phase_stats WHERE run_id = %s AND metric = %s AND phase = %s',
        params=(run_id, 'custom_never_captured', '007_Stress'), fetch_mode='dict'
    )
    assert defaulted == {'unit': 'Errors, "fatal"', 'value': 1}

def test_phase_stats_custom_metric_default_sci():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_machine_energy(run_id)
    import_static_carbon_intensity(run_id, 500)
    calculate_co2_intensity(run_id)

    test_sci_config = {'EL': 4, 'TE': 300000, 'RS': 1}

    build_and_store_phase_stats(
        run_id,
        sci=test_sci_config,
        sci_metrics=['custom_hits', 'custom_zero_hits'],
        custom_metric_defaults={
            'custom_hits': {'value': 10, 'unit': 'Hits'},
            'custom_zero_hits': {'value': 0, 'unit': 'Zero Hits'},
        },
    )

    sci_data = DB().fetch_all(
        'SELECT metric, value, unit FROM phase_stats WHERE run_id = %s AND phase = %s AND metric LIKE %s',
        params=(run_id, '007_Stress', 'custom_%%_sci_global'), fetch_mode='dict'
    )
    # a default of 0 cannot yield an SCI (division by zero), but must not warn either
    assert len(sci_data) == 1
    assert sci_data[0]['metric'] == 'custom_hits_sci_global'
    assert sci_data[0]['unit'] == 'ugCO2e/Hits'
    assert sci_data[0]['value'] > 0

    warnings = DB().fetch_all('SELECT message FROM warnings WHERE run_id = %s', params=(run_id, ))
    assert not [w for w in warnings if 'custom_' in w[0]], warnings

def test_phase_stats_custom_metric_type_mean():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    stress_start = Tests.TEST_MEASUREMENT_PHASES[7]['start']
    import_custom_metric(
        run_id,
        'custom_open_fds',
        'count',
        [
            (stress_start + 100_000, 40),
            (stress_start + 300_000, 2),
            (stress_start + 500_000, 30),
        ],
        detail_name='gcb-alpine-stress',
    )

    build_and_store_phase_stats(run_id, custom_metric_types={'custom_open_fds': 'MEAN'})

    stress_phase_data = DB().fetch_one(
        'SELECT detail_name, unit, value, type, max_value, min_value FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('007_Stress', 'custom_open_fds'),
        fetch_mode='dict',
    )

    # Every captured value counts the same: (40 + 2 + 30) / 3 = 24
    # A TOTAL would have given 72, which is meaningless for a gauge like open file descriptors.
    assert stress_phase_data['detail_name'] == 'gcb-alpine-stress'
    assert stress_phase_data['unit'] == 'count'
    assert stress_phase_data['value'] == 24
    assert stress_phase_data['type'] == 'MEAN'
    assert stress_phase_data['max_value'] == 40
    assert stress_phase_data['min_value'] == 2

    runtime_data = DB().fetch_one(
        'SELECT value, type, max_value, min_value FROM phase_stats WHERE phase = %s AND metric = %s',
        params=('004_[RUNTIME]', 'custom_open_fds'),
        fetch_mode='dict',
    )

    # The metric only has samples in the Stress sub phase. Its MEAN over the runtime must therefore be the
    # MEAN of the Stress phase and not be diluted by the sub phases in which the metric did not exist.
    assert runtime_data['value'] == 24
    assert runtime_data['type'] == 'MEAN'
    assert runtime_data['max_value'] == 40
    assert runtime_data['min_value'] == 2

def test_phase_stats_custom_metric_type_mean_over_multiple_sub_phases():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    stress_phase = Tests.TEST_MEASUREMENT_PHASES[7]
    download_phase = Tests.TEST_MEASUREMENT_PHASES[8]
    import_custom_metric(
        run_id,
        'custom_login_latency',
        'ms',
        [
            (stress_phase['start'] + 100_000, 100),
            (stress_phase['start'] + 200_000, 100),
            (stress_phase['start'] + 900_000, 700), # long gap to the previous value must not give it more weight
            (download_phase['start'] + 100_000, 1500),
        ],
        detail_name='k6',
    )

    build_and_store_phase_stats(run_id, custom_metric_types={'custom_login_latency': 'MEAN'})

    data = DB().fetch_all(
        'SELECT phase, value, type, max_value, min_value FROM phase_stats WHERE metric = %s ORDER BY phase ASC',
        params=('custom_login_latency', ),
        fetch_mode='dict',
    )

    # Phases without a value have no row (N/A) and do not count as 0
    assert [(row['phase'], row['value'], row['type'], row['max_value'], row['min_value']) for row in data] == [
        ('004_[RUNTIME]', 600, 'MEAN', 1500, 100), # mean of all four values. Not the mean of the two phases
        ('007_Stress', 300, 'MEAN', 700, 100),
        ('008_Download', 1500, 'MEAN', 1500, 1500),
    ]

@pytest.mark.parametrize('custom_metric_type, expected_stress, expected_download, expected_runtime', [
    ('LAST', 30, 5, 5), # RUNTIME is the value of the last sub phase
    ('TOTAL', 72, 105, 177), # unchanged default for comparison
])
def test_phase_stats_custom_metric_type_last(custom_metric_type, expected_stress, expected_download, expected_runtime):
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    stress_start = Tests.TEST_MEASUREMENT_PHASES[7]['start']
    download_start = Tests.TEST_MEASUREMENT_PHASES[8]['start']
    import_custom_metric(
        run_id,
        'custom_queue_length',
        'count',
        [
            (stress_start + 100_000, 40),
            (stress_start + 300_000, 2),
            (stress_start + 500_000, 30),
            (download_start + 100_000, 100),
            (download_start + 200_000, 5),
        ],
        detail_name='gcb-alpine-stress',
    )

    build_and_store_phase_stats(run_id, custom_metric_types={'custom_queue_length': custom_metric_type})

    data = DB().fetch_all(
        'SELECT phase, value, type, max_value, min_value FROM phase_stats WHERE metric = %s ORDER BY phase ASC',
        params=('custom_queue_length', ),
        fetch_mode='dict',
    )

    assert [(row['phase'], row['value'], row['type'], row['max_value'], row['min_value']) for row in data] == [
        ('004_[RUNTIME]', expected_runtime, custom_metric_type, 100, 2),
        ('007_Stress', expected_stress, custom_metric_type, 40, 2),
        ('008_Download', expected_download, custom_metric_type, 100, 5),
    ]

@pytest.mark.parametrize('custom_metric_type, expected_stress, expected_runtime', [
    ('MEAN', 24, 24),
    ('LAST', 30, 30), # the default of the later Download phase is not the last captured value
])
def test_phase_stats_custom_metric_type_with_default(custom_metric_type, expected_stress, expected_runtime):
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    stress_start = Tests.TEST_MEASUREMENT_PHASES[7]['start']
    import_custom_metric(
        run_id,
        'custom_queue_length',
        'count',
        [(stress_start + 100_000, 40), (stress_start + 300_000, 2), (stress_start + 500_000, 30)],
        detail_name='gcb-alpine-stress',
    )

    build_and_store_phase_stats(
        run_id,
        custom_metric_defaults={
            'custom_queue_length': {'value': 5, 'unit': 'count'},
            'custom_never_captured': {'value': 7, 'unit': 'count'},
        },
        custom_metric_types={'custom_queue_length': custom_metric_type, 'custom_never_captured': custom_metric_type},
    )

    data = DB().fetch_all('SELECT phase, metric, value, type FROM phase_stats WHERE metric LIKE %s', params=('custom_%%', ), fetch_mode='dict')
    values = {(row['metric'], row['phase']): row['value'] for row in data}

    assert len(data) == 2 * len(Tests.TEST_MEASUREMENT_PHASES) # exactly one row per phase. Also for [RUNTIME]
    assert all(row['type'] == custom_metric_type for row in data)

    assert values[('custom_queue_length', '007_Stress')] == expected_stress
    assert values[('custom_queue_length', '008_Download')] == 5
    assert values[('custom_queue_length', '004_[RUNTIME]')] == expected_runtime

    assert values[('custom_never_captured', '007_Stress')] == 7
    assert values[('custom_never_captured', '004_[RUNTIME]')] == 7 # not summed up over the sub phases

@pytest.mark.parametrize('custom_metric_type, expected_value', [
    ('TOTAL', 72),
    ('LAST', 30),
])
@pytest.mark.parametrize('metric, unit', [
    ('custom_energy_remaining', 'uJ'),
    ('custom_carbon_budget', 'ugCO2e'),
])
def test_phase_stats_custom_metric_type_wins_over_name_patterns(metric, unit, custom_metric_type, expected_value):
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    stress_start = Tests.TEST_MEASUREMENT_PHASES[7]['start']
    import_custom_metric(
        run_id,
        metric,
        unit,
        [(stress_start + 100_000, 40), (stress_start + 300_000, 2), (stress_start + 500_000, 30)],
        detail_name='gcb-alpine-stress',
    )

    build_and_store_phase_stats(run_id, custom_metric_types={metric: custom_metric_type})

    data = DB().fetch_all('SELECT phase, metric, value, type FROM phase_stats WHERE metric LIKE %s ORDER BY phase ASC', params=('custom_%%', ), fetch_mode='dict')

    # no additional power metric is derived either
    assert [(row['phase'], row['metric'], row['value'], row['type']) for row in data] == [
        ('004_[RUNTIME]', metric, expected_value, custom_metric_type),
        ('007_Stress', metric, expected_value, custom_metric_type),
    ]

@pytest.mark.parametrize('metric, unit', [
    ('custom_energy_delivered', 'uJ'),
    ('custom_carbon_saved', 'ugCO2e'),
])
def test_phase_stats_custom_metric_sci_wins_over_name_patterns(metric, unit):
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_machine_energy(run_id)
    import_static_carbon_intensity(run_id, 500)
    calculate_co2_intensity(run_id)
    # imported last, so that no carbon metric is derived from it
    import_custom_metric(
        run_id,
        metric,
        unit,
        [(Tests.TEST_MEASUREMENT_PHASES[7]['start'] + 100_000, 250)],
        detail_name='gcb-alpine-stress',
    )

    build_and_store_phase_stats(run_id, sci={'EL': 4, 'TE': 300000, 'RS': 1}, sci_metrics=[metric])

    data = DB().fetch_all('SELECT metric, value, unit FROM phase_stats WHERE phase = %s', params=('007_Stress', ), fetch_mode='dict')
    values = {row['metric']: row['value'] for row in data}
    units = {row['metric']: row['unit'] for row in data}

    assert values[metric] == 250
    assert units[f"{metric}_sci_global"] == f"ugCO2e/{unit}"
    expected_sci_value = (values['psu_carbon_ac_mcp_machine'] + values['embodied_carbon_share_machine']) / Decimal(250)
    assert math.isclose(values[f"{metric}_sci_global"], expected_sci_value, abs_tol=1)

# Starts the full default set of real metric providers from test-config.yml (dev_no_metrics=False)
# for real and asserts a narrow numeric range on the resulting real energy/SCI measurements
# (custom_api_hits_sci_global etc.) - same class of flakiness as test_metric_providers.py's
# cpu_utilization assertions: under -n/xdist every worker pins its containers to the same
# '--cpuset-cpus' range (resource_limits.get_assignable_cpus() is host-wide, not worker-aware), so
# concurrent workers contend for the same physical cores and skew the real measurements this test
# checks. So, like test_database_reconnection_during_run (tests/test_runner.py) and the whole of
# tests/metric_providers/test_metric_providers.py, this test is excluded from -n runs entirely and
# only runs in the separate, non-parallel 'pytest -m serial' pass - which also means it no longer
# overlaps in time with the rest of the real-metric-providers xdist_group, so that marker is no
# longer needed here either.
@pytest.mark.serial
@pytest.mark.skipif(bool(os.environ.get('PYTEST_XDIST_WORKER')), reason="needs the whole machine's CPUs uncontended for accurate real energy/SCI assertions - run this outside of -n/xdist, on its own")
def test_custom_metric_sci_run():
    runner = ScenarioRunner(uri=GMT_ROOT_DIR.as_posix(), uri_type='folder', filename='tests/data/usage_scenarios/stress_custom_metrics.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=False, dev_no_phase_stats=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        run_id = runner.run()

    data = DB().fetch_all("SELECT metric, value, unit, detail_name, phase FROM phase_stats WHERE run_id = %s AND metric LIKE 'custom_%%' ORDER BY phase ASC, metric ASC, detail_name ASC", params=(run_id, ), fetch_mode='dict')

    assert len(data) == 12

    # The query's 'ORDER BY ... detail_name ASC' isn't safe to index into positionally once
    # detail_name is worker-suffixed (container_name() appends '-<worker_id>', e.g. '-gw0'): that
    # suffix makes 'test-container-2-gw0' sort *before* 'test-container-gw0' ('2' < 'g'), the
    # opposite of the unsuffixed 'test-container' < 'test-container-2' order these indices used to
    # assume. Look rows up by (phase, metric, detail_name) instead so the assertions hold either way.
    tc1 = container_name('test-container')
    tc2 = container_name('test-container-2')

    def get_row(phase, metric, detail_name):
        matches = [d for d in data if d['phase'] == phase and d['metric'] == metric and d['detail_name'] == detail_name]
        assert len(matches) == 1, f"Expected exactly one row for phase={phase}, metric={metric}, detail_name={detail_name}, got {len(matches)}"
        return matches[0]

    # 004_[RUNTIME]
    row = get_row('004_[RUNTIME]', 'custom_api_hits', tc1)
    row2 = get_row('004_[RUNTIME]', 'custom_api_hits', tc2)
    assert row['unit'] == row2['unit'] == 'API Hits'
    assert 10 < row['value'] < 250
    assert 10 < row2['value'] < 250

    row = get_row('004_[RUNTIME]', 'custom_api_hits_sci_global', tc1)
    row2 = get_row('004_[RUNTIME]', 'custom_api_hits_sci_global', tc2)
    assert row['unit'] == row2['unit'] == 'ugCO2e/API Hits'
    assert 10 < row['value'] < 250
    assert 10 < row2['value'] < 250

    row = get_row('004_[RUNTIME]', 'custom_my_coolness', tc1)
    row2 = get_row('004_[RUNTIME]', 'custom_my_coolness', tc2)
    assert row['unit'] == row2['unit'] == 'gigacools'
    assert 10 < row['value'] < 250
    assert 10 < row2['value'] < 250

    # 005_Stress
    row = get_row('005_Stress', 'custom_api_hits', tc1)
    assert row['unit'] == 'API Hits'
    assert 10 < row['value'] < 250

    row = get_row('005_Stress', 'custom_api_hits_sci_global', tc1)
    assert row['unit'] == 'ugCO2e/API Hits'
    assert 10 < row['value'] < 250

    row = get_row('005_Stress', 'custom_my_coolness', tc1)
    assert row['unit'] == 'gigacools'
    assert 10 < row['value'] < 250

    # 006_Stress 2
    row = get_row('006_Stress 2', 'custom_api_hits', tc2)
    assert row['unit'] == 'API Hits'
    assert 10 < row['value'] < 250

    row = get_row('006_Stress 2', 'custom_api_hits_sci_global', tc2)
    assert row['unit'] == 'ugCO2e/API Hits'
    assert 10 < row['value'] < 250

    row = get_row('006_Stress 2', 'custom_my_coolness', tc2)
    assert row['unit'] == 'gigacools'
    assert 10 < row['value'] < 250

# Phase stats are only built with real metric providers (dev_no_metrics=False). See test_custom_metric_sci_run for the markers
@pytest.mark.serial
@pytest.mark.skipif(bool(os.environ.get('PYTEST_XDIST_WORKER')), reason="starts the real metric providers - run this outside of -n/xdist, on its own")
def test_custom_metric_types_run():
    runner = ScenarioRunner(uri=GMT_ROOT_DIR.as_posix(), uri_type='folder', filename='tests/data/usage_scenarios/stress_custom_metrics_types.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=False, dev_no_phase_stats=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        run_id = runner.run()

    data = DB().fetch_all("SELECT phase, metric, value, type, max_value, min_value, unit FROM phase_stats WHERE run_id = %s AND metric LIKE 'custom_%%' ORDER BY phase ASC, metric ASC", params=(run_id, ), fetch_mode='dict')

    assert [(d['phase'], d['metric'], d['value'], d['type'], d['max_value'], d['min_value'], d['unit']) for d in data] == [
        ('004_[RUNTIME]', 'custom_api_hits', 77, 'TOTAL', 44, 33, 'API Hits'),
        ('004_[RUNTIME]', 'custom_files_stored', 30, 'LAST', 30, 10, 'count'),
        ('004_[RUNTIME]', 'custom_open_fds', 20, 'MEAN', 30, 10, 'count'),
        ('005_Stress', 'custom_api_hits', 77, 'TOTAL', 44, 33, 'API Hits'),
        ('005_Stress', 'custom_files_stored', 30, 'LAST', 30, 10, 'count'),
        ('005_Stress', 'custom_open_fds', 20, 'MEAN', 30, 10, 'count'),
    ]


def test_calculate_co2_intensity_uses_microgram_scale():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)

    carbon_metric_id = DB().fetch_one(
        '''
        INSERT INTO measurement_metrics (run_id, metric, detail_name, unit)
        VALUES (%s, %s, %s, %s)
        RETURNING id
        ''',
        params=(run_id, 'carbon_intensity_elephant_machine', 'provider_1', 'gCO2e/kWh')
    )[0]

    energy_metric_id = DB().fetch_one(
        '''
        INSERT INTO measurement_metrics (run_id, metric, detail_name, unit)
        VALUES (%s, %s, %s, %s)
        RETURNING id
        ''',
        params=(run_id, 'psu_energy_ac_mcp_machine', '[MACHINE]', 'uJ')
    )[0]

    DB().query(
        '''
        INSERT INTO measurement_values (measurement_metric_id, time, value)
        VALUES
            (%s, %s, %s),
            (%s, %s, %s)
        ''',
        params=(carbon_metric_id, 500_000, 100, carbon_metric_id, 1_500_000, 200)
    )

    DB().query(
        '''
        INSERT INTO measurement_values (measurement_metric_id, time, value)
        VALUES
            (%s, %s, %s),
            (%s, %s, %s)
        ''',
        params=(energy_metric_id, 1_000_000, 3_600_000, energy_metric_id, 2_000_000, 7_200_000)
    )

    calculate_co2_intensity(run_id)

    derived_metric_id = DB().fetch_one(
        "SELECT id FROM measurement_metrics WHERE run_id = %s AND metric = %s AND unit = %s",
        params=(run_id, 'psu_carbon_ac_mcp_machine', 'ugCO2e')
    )[0]

    derived_values = DB().fetch_all(
        "SELECT value FROM measurement_values WHERE measurement_metric_id = %s ORDER BY time ASC",
        params=(derived_metric_id,)
    )

    assert derived_values == [(100,), (400,)]

def test_phase_stats_runtime_max_min_reconstruction():
    # reconstruct_runtime_phase() must take MAX(max_value)/MIN(min_value) across sub-phases
    # (the true sample extremes recorded per sub-phase), not MAX(value)/MIN(value) (the
    # sub-phases' own averaged "value" column, which can sit far away from the actual raw
    # sample extremes).
    phases = [
        {"start": 0, "name": "[BASELINE]", "end": 100_000, "hidden": False},
        {"start": 200_000, "name": "[RUNTIME]", "end": 3_200_000, "hidden": False},
        {"start": 200_000, "name": "Sub1", "end": 1_700_000, "hidden": False},
        {"start": 1_700_000, "name": "Sub2", "end": 3_200_000, "hidden": False},
    ]
    run_id = Tests.insert_run(phases)

    import_custom_metric(
        run_id,
        'cpu_utilization_cgroup_container',
        'Ratio',
        [
            (300_000, 40), (600_000, 40), (900_000, 40),        # Sub1: flat at 40
            (1_900_000, 5), (2_500_000, 30), (3_100_000, 200),  # Sub2: true extremes 5 / 200
        ],
        detail_name='containerA',
    )

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all(
        "SELECT value, max_value, min_value FROM phase_stats WHERE run_id = %s AND phase = %s AND metric = 'cpu_utilization_cgroup_container'",
        params=(run_id, '001_[RUNTIME]'), fetch_mode='dict'
    )
    assert len(data) == 1
    assert data[0]['max_value'] == 200, 'RUNTIME max_value must reflect the true sample max across sub-phases'
    assert data[0]['min_value'] == 5, 'RUNTIME min_value must reflect the true sample min across sub-phases'
    # sanity check that the averaged "value" column is unrelated to (and well inside) the true extremes
    assert 5 < data[0]['value'] < 200

@pytest.mark.parametrize('metric, unit, total_metric', [
    ('cpu_energy_rapl_msr_component', 'uJ', 'cpu_energy_rapl_msr_component'),
    ('network_io_cgroup_container', 'Bytes', 'network_total_cgroup_container'),
    ('cpu_carbon_rapl_msr_component', 'ugCO2e', 'cpu_carbon_rapl_msr_component'),
])
def test_phase_stats_total_max_min(metric, unit, total_metric):
    # TOTAL metrics must carry the single max / min sample of the series in the phase,
    # and reconstruct_runtime_phase() must aggregate them with MAX/MIN across sub-phases
    phases = [
        {"start": 0, "name": "[BASELINE]", "end": 100_000, "hidden": False},
        {"start": 200_000, "name": "[RUNTIME]", "end": 3_200_000, "hidden": False},
        {"start": 200_000, "name": "Sub1", "end": 1_700_000, "hidden": False},
        {"start": 1_700_000, "name": "Sub2", "end": 3_200_000, "hidden": False},
    ]
    run_id = Tests.insert_run(phases)

    import_custom_metric(
        run_id,
        metric,
        unit,
        [
            (300_000, 40), (600_000, 70), (900_000, 50),        # Sub1: 40 / 70
            (1_900_000, 5), (2_500_000, 30), (3_100_000, 200),  # Sub2: 5 / 200
        ],
    )

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all(
        "SELECT phase, value, max_value, min_value FROM phase_stats WHERE run_id = %s AND metric = %s AND type = 'TOTAL' ORDER BY phase",
        params=(run_id, total_metric), fetch_mode='dict'
    )
    data = {row['phase']: row for row in data}

    assert data['002_Sub1']['value'] == 160
    assert data['002_Sub1']['max_value'] == 70
    assert data['002_Sub1']['min_value'] == 40

    assert data['003_Sub2']['value'] == 235
    assert data['003_Sub2']['max_value'] == 200
    assert data['003_Sub2']['min_value'] == 5

    assert data['001_[RUNTIME]']['value'] == 395
    assert data['001_[RUNTIME]']['max_value'] == 200
    assert data['001_[RUNTIME]']['min_value'] == 5


def test_phase_stats_psu_cgroup_container_and_slice():
    # Covers two fixes in the psu_*_cgroup_* surplus block:
    # 1) psu_power_cgroup_slice/psu_power_cgroup_container must be stored as type MEAN (not TOTAL)
    # 2) surplus_energy_runtime's exact formula, pinned here so any accidental change to it is caught
    phases = [
        {"start": 0, "name": "[BASELINE]", "end": 100_000, "hidden": False},
        {"start": 200_000, "name": "[RUNTIME]", "end": 700_000, "hidden": False},
        {"start": 200_000, "name": "Sub1", "end": 700_000, "hidden": False},
    ]
    run_id = Tests.insert_run(phases)

    baseline_duration_us = Decimal(100_000)
    baseline_energy_uj = 500_000
    sub1_duration_us = Decimal(700_000 - 200_000)
    sub1_energy_uj = 3_000_000

    import_custom_metric(
        run_id,
        'psu_energy_ac_mcp_machine',
        'uJ',
        [
            (50_000, baseline_energy_uj),  # inside [BASELINE]
            (450_000, sub1_energy_uj),     # inside Sub1
        ],
        detail_name='[MACHINE]',
    )
    import_custom_metric(
        run_id,
        'cpu_utilization_procfs_system',
        'Ratio',
        [(450_000, 50)],
        detail_name='[SYSTEM]',
    )
    import_custom_metric(
        run_id,
        'cpu_utilization_cgroup_container',
        'Ratio',
        [(450_000, 30)],
        detail_name='containerA',
    )

    build_and_store_phase_stats(run_id)

    data = DB().fetch_all(
        "SELECT metric, detail_name, value, type, unit FROM phase_stats WHERE run_id = %s AND phase = %s AND metric IN ('psu_power_cgroup_slice','psu_energy_cgroup_slice','psu_power_cgroup_container','psu_energy_cgroup_container')",
        params=(run_id, '002_Sub1'), fetch_mode='dict'
    )
    by_metric = {row['metric']: row for row in data}
    assert set(by_metric.keys()) == {'psu_power_cgroup_slice', 'psu_energy_cgroup_slice', 'psu_power_cgroup_container', 'psu_energy_cgroup_container'}
    assert all(row['detail_name'] == 'containerA' for row in by_metric.values())

    # single container -> splitting_ratio == 1, so slice/container values equal the machine-wide figures
    assert by_metric['psu_power_cgroup_slice']['type'] == 'MEAN'
    assert by_metric['psu_energy_cgroup_slice']['type'] == 'TOTAL'
    assert by_metric['psu_power_cgroup_container']['type'] == 'MEAN'
    assert by_metric['psu_energy_cgroup_container']['type'] == 'TOTAL'

    machine_power_baseline_mw = Decimal(baseline_energy_uj) / baseline_duration_us * Decimal(1000)
    machine_power_current_phase_mw = Decimal(sub1_energy_uj) / sub1_duration_us * Decimal(1000)

    surplus_power_expected = machine_power_current_phase_mw - machine_power_baseline_mw
    # baseline energy over the phase = power_mW * duration_us * 1e-3
    # (mW * duration_s = mJ; duration_s = duration_us * 1e-6; mJ * 1000 = uJ -> combined factor 1e-3),
    # matching production's Decimal(1e-3). round() mirrors generate_csv_line()'s own rounding on store.
    surplus_energy_expected = round(Decimal(sub1_energy_uj) - (machine_power_baseline_mw * sub1_duration_us * Decimal(1e-3)))

    assert by_metric['psu_power_cgroup_slice']['value'] == machine_power_current_phase_mw
    assert by_metric['psu_energy_cgroup_slice']['value'] == sub1_energy_uj
    assert by_metric['psu_power_cgroup_container']['value'] == surplus_power_expected
    assert by_metric['psu_energy_cgroup_container']['value'] == surplus_energy_expected
    # sanity check: baseline power (5W) over 0.5s phase = 2.5J = 2,500,000 uJ subtracted from 3,000,000 uJ used
    assert surplus_energy_expected == 500_000


def test_phase_stats_maps_elephant_machine_carbon():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    stress_phase = next(phase for phase in Tests.TEST_MEASUREMENT_PHASES if phase['name'] == 'Stress')
    sample_times = [
        stress_phase['start'] + 100_000,
        stress_phase['start'] + 200_000,
        stress_phase['start'] + 300_000,
    ]

    carbon_metric_id = DB().fetch_one(
        '''
        INSERT INTO measurement_metrics (run_id, metric, detail_name, unit)
        VALUES (%s, %s, %s, %s)
        RETURNING id
        ''',
        params=(run_id, 'carbon_intensity_elephant_machine', 'bundesnetzagentur_de', 'gCO2e/kWh')
    )[0]

    energy_metric_id = DB().fetch_one(
        '''
        INSERT INTO measurement_metrics (run_id, metric, detail_name, unit)
        VALUES (%s, %s, %s, %s)
        RETURNING id
        ''',
        params=(run_id, 'psu_energy_ac_sdia_machine', '[MACHINE]', 'uJ')
    )[0]

    DB().query(
        '''
        INSERT INTO measurement_values (measurement_metric_id, time, value)
        VALUES
            (%s, %s, %s),
            (%s, %s, %s),
            (%s, %s, %s)
        ''',
        params=(
            carbon_metric_id, sample_times[0], 200,
            carbon_metric_id, sample_times[1], 200,
            carbon_metric_id, sample_times[2], 200,
        )
    )

    DB().query(
        '''
        INSERT INTO measurement_values (measurement_metric_id, time, value)
        VALUES
            (%s, %s, %s),
            (%s, %s, %s),
            (%s, %s, %s)
        ''',
        params=(
            energy_metric_id, sample_times[0], 3_600_000,
            energy_metric_id, sample_times[1], 7_200_000,
            energy_metric_id, sample_times[2], 10_800_000,
        )
    )

    calculate_co2_intensity(run_id)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        build_and_store_phase_stats(run_id, sci={})

    assert 'Unmapped phase_stat found' not in err.getvalue()

    data = DB().fetch_one(
        '''
        SELECT metric, detail_name, unit, value, type
        FROM phase_stats
        WHERE phase = %s AND metric = %s
        ''',
        params=('007_Stress', 'psu_carbon_ac_sdia_machine'),
        fetch_mode='dict',
    )

    assert data['metric'] == 'psu_carbon_ac_sdia_machine'
    assert data['detail_name'] == '[MACHINE]_carbon_intensity_elephant_machine_bundesnetzagentur_de'
    assert data['unit'] == 'ugCO2e'
    assert data['value'] == 1200
    assert data['type'] == 'TOTAL'


# --- Carbon intensity in phases shorter than the provider's padding interval ---
#
# The carbon intensity providers do not really measure per sample, they pad a step function over the
# run via metric_providers/carbon/intensity/helpers.py::expand_to_sampling_rate(). That padding grid
# starts at the provider's own start_profiling() time and steps by the configured sampling_rate
# (99 ms in all shipped configs), so its sample positions are completely unrelated to the phase
# boundaries. A phase that is shorter than that interval can therefore end up with zero padded
# samples inside it, while every other provider (started a few ms earlier/later, so on a differently
# offset grid) does have one. Without the step function handling in _compute_metric_phase_stats()
# the phase then has no carbon intensity at all, carbon_intensity stays None and the network / SCI
# carbon calculation reports that no carbon intensity provider data was found - even though the
# intensity for that interval is perfectly well known.

SHORT_PHASE_PROVIDER_START = 1_759_592_247_000_000
SHORT_PHASE_PADDING_INTERVAL = 99_000 # what sampling_rate: 99 pads to

# 'Quick command' is 60ms long, i.e. shorter than the 99ms padding interval, and is positioned
# between two carbon padding grid points (offset +1_089_000 and +1_188_000 relative to the provider
# start) so that not a single padded carbon sample falls inside it. The gap to the next phase is
# ~300us, as it is in real runs, so the next grid point already belongs to 'Long command' and cannot
# be folded in either - the phase has no carbon sample associated with it whatsoever.
SHORT_PHASE_PHASES = [
    {'start': SHORT_PHASE_PROVIDER_START +    50_000, 'name': '[BASELINE]',    'end': SHORT_PHASE_PROVIDER_START + 1_050_000, 'hidden': False},
    {'start': SHORT_PHASE_PROVIDER_START + 1_060_000, 'name': '[RUNTIME]',     'end': SHORT_PHASE_PROVIDER_START + 3_000_000, 'hidden': False},
    {'start': SHORT_PHASE_PROVIDER_START + 1_100_000, 'name': 'Quick command', 'end': SHORT_PHASE_PROVIDER_START + 1_160_000, 'hidden': False},
    {'start': SHORT_PHASE_PROVIDER_START + 1_160_300, 'name': 'Long command',  'end': SHORT_PHASE_PROVIDER_START + 2_900_000, 'hidden': False},
    {'start': SHORT_PHASE_PROVIDER_START + 3_010_000, 'name': '[REMOVE]',      'end': SHORT_PHASE_PROVIDER_START + 3_500_000, 'hidden': False},
]

def padding_grid(offset, value, samples=40, step=SHORT_PHASE_PADDING_INTERVAL):
    return [(SHORT_PHASE_PROVIDER_START + offset + idx*step, value) for idx in range(samples)]

def padding_grid_with_change(offset, value_before, value_after, change_offset, samples=40, step=SHORT_PHASE_PADDING_INTERVAL):
    # what expand_to_sampling_rate() emits when the provider value changes during the run: the padding
    # grid points, plus an additional sample at the exact time of the change
    series = [
        (SHORT_PHASE_PROVIDER_START + offset + idx*step, value_before if offset + idx*step < change_offset else value_after)
        for idx in range(samples)
    ]
    series.append((SHORT_PHASE_PROVIDER_START + change_offset, value_after))
    return sorted(series)

def test_compute_metric_phase_stats_carries_padded_value_into_short_phase():
    carbon_series = padding_grid(0, 436)
    times = [time for time, _ in carbon_series]
    values = [value for _, value in carbon_series]

    short_phase = SHORT_PHASE_PHASES[2]
    long_phase = SHORT_PHASE_PHASES[3]

    assert short_phase['end'] - short_phase['start'] < SHORT_PHASE_PADDING_INTERVAL

    def stats_for(phase, next_phase, **kwargs):
        return _compute_metric_phase_stats(
            times, values,
            phase['start'], phase['end'], next_phase['start'],
            Decimal(phase['end'] - phase['start']),
            **kwargs,
        )

    # treated as a sampled quantity the phase has no sample at all: none inside its boundaries and the
    # next grid point already belongs to the following phase, so it cannot be folded in either
    plain_stats = stats_for(short_phase, long_phase)
    assert plain_stats['value_count'] == 0
    assert plain_stats['value_avg'] is None

    # treated as a step function, the value in effect at phase start (= the last grid point before it)
    # is the value of the phase
    step_stats = stats_for(short_phase, long_phase, step_function=True)
    assert step_stats['value_count'] == 1
    assert step_stats['value_avg'] == 436
    assert step_stats['max_value'] == 436
    assert step_stats['min_value'] == 436

    # a phase that does contain grid points keeps its own samples and just gets the value at phase
    # start instead of the sample after phase end
    long_phase_step_stats = stats_for(long_phase, SHORT_PHASE_PHASES[4], step_function=True)
    assert long_phase_step_stats['value_count'] > 1
    assert long_phase_step_stats['value_avg'] == 436


def test_compute_metric_phase_stats_step_function_keeps_samples_inside_the_phase():
    # the value at phase start is added to the samples inside the phase, it must never replace them
    times = [0, 99_000]
    values = [400, 500]

    stats = _compute_metric_phase_stats(times, values, 90_000, 110_000, 200_000, Decimal(20_000), step_function=True)

    assert stats['value_count'] == 2
    assert stats['min_value'] == 400 # carried in from before the phase
    assert stats['max_value'] == 500 # the real sample inside the phase
    # 400 is in effect for the first 9ms of the phase, 500 for the remaining 11ms. The classic average
    # of (400+500)/2 = 450 that a sampled quantity gets for two samples would throw that timing away
    assert stats['value_avg'] == (400*9_000 + 500*11_000) / Decimal(20_000)
    assert stats['value_avg'] == 455


def test_compute_metric_phase_stats_step_function_has_no_value_before_first_sample():
    # a provider that only came up after a phase had already ended must not get values mapped
    # backwards into it
    carbon_series = padding_grid(0, 436)
    times = [time for time, _ in carbon_series]
    values = [value for _, value in carbon_series]

    phase_before_provider_start = {
        'start': SHORT_PHASE_PROVIDER_START - 500_000,
        'end': SHORT_PHASE_PROVIDER_START - 440_000,
    }

    stats = _compute_metric_phase_stats(
        times, values,
        phase_before_provider_start['start'], phase_before_provider_start['end'], SHORT_PHASE_PROVIDER_START,
        Decimal(phase_before_provider_start['end'] - phase_before_provider_start['start']),
        step_function=True,
    )

    assert stats['value_count'] == 0
    assert stats['value_avg'] is None


def test_compute_metric_phase_stats_step_function_weights_each_interval_with_its_starting_value():
    # A sample of a step function is the value in effect FROM its timestamp until the next one, so an
    # interval has to be weighted with the value at its start. Weighting it with the value at its end -
    # correct for a sampled quantity, where a sample describes the interval that ends at it - would
    # report 266.67 here, as it shifts every value one interval to the left.
    times = [0, 100, 200]
    values = [100, 200, 300]

    stats = _compute_metric_phase_stats(times, values, 50, 250, 400, Decimal(200), step_function=True)

    # 100 is in effect from 50 to 100, 200 from 100 to 200 and 300 from 200 to the phase end at 250
    assert stats['value_count'] == 3
    assert stats['value_avg'] == (100*50 + 200*100 + 300*50) / Decimal(200)
    assert stats['value_avg'] == 200


def test_compute_metric_phase_stats_step_function_closes_the_last_interval_at_phase_end():
    # the last sample of a phase is not terminated by a following sample like all the ones before it,
    # its value stays in effect until the phase ends - so that interval must be weighted in as well
    times = [0, 100_000]
    values = [400, 500]

    stats = _compute_metric_phase_stats(times, values, 50_000, 300_000, 400_000, Decimal(250_000), step_function=True)

    # 400 from the phase start at 50_000 to 100_000, 500 from there to the phase end at 300_000
    assert stats['value_count'] == 2
    assert stats['value_avg'] == (400*50_000 + 500*200_000) / Decimal(250_000)
    assert stats['value_avg'] == 480


def test_compute_metric_phase_stats_step_function_mean_is_exact_on_a_padded_grid():
    # The real providers do not only pad onto the grid, expand_to_sampling_rate() also emits an extra
    # sample at the exact time the value changes. Together with the interval weighting above that makes
    # the MEAN exact, not just an approximation limited by the padding interval.
    carbon_series = padding_grid_with_change(0, 436, 512, 2_000_000)
    times = [time for time, _ in carbon_series]
    values = [value for _, value in carbon_series]

    long_phase = SHORT_PHASE_PHASES[3]
    change = SHORT_PHASE_PROVIDER_START + 2_000_000
    assert long_phase['start'] < change < long_phase['end'], 'test setup broken - the change must fall inside the phase'

    stats = _compute_metric_phase_stats(
        times, values,
        long_phase['start'], long_phase['end'], SHORT_PHASE_PHASES[4]['start'],
        Decimal(long_phase['end'] - long_phase['start']),
        step_function=True,
    )

    expected = (
        Decimal(436) * (change - long_phase['start']) + Decimal(512) * (long_phase['end'] - change)
    ) / Decimal(long_phase['end'] - long_phase['start'])
    assert stats['value_avg'] == expected


def test_compute_metric_phase_stats_step_function_mean_in_phase_shorter_than_the_padding_interval():
    # the case this whole step function handling exists for: a phase too short to contain a grid point,
    # but the value does change inside it - so it has exactly the carried in value plus the change
    # sample, and the classic average of the two would place the change in the middle of the phase
    short_phase = SHORT_PHASE_PHASES[2]
    change = SHORT_PHASE_PROVIDER_START + 1_120_000

    carbon_series = padding_grid_with_change(0, 436, 512, 1_120_000)
    times = [time for time, _ in carbon_series]
    values = [value for _, value in carbon_series]

    assert short_phase['end'] - short_phase['start'] < SHORT_PHASE_PADDING_INTERVAL
    assert short_phase['start'] < change < short_phase['end']

    stats = _compute_metric_phase_stats(
        times, values,
        short_phase['start'], short_phase['end'], SHORT_PHASE_PHASES[3]['start'],
        Decimal(short_phase['end'] - short_phase['start']),
        step_function=True,
    )

    # 436 for the first 20ms of the phase, 512 for the remaining 40ms - not (436+512)/2 = 474
    assert stats['value_count'] == 2
    assert stats['value_avg'] == (436*20_000 + 512*40_000) / Decimal(60_000)


def test_phase_stats_carbon_intensity_survives_short_phase():
    run_id = Tests.insert_run(SHORT_PHASE_PHASES)

    # carbon intensity as the provider actually stores it: a padded step function on a 99ms grid
    # starting at the provider's own start time
    import_custom_metric(
        run_id,
        'carbon_intensity_static_machine',
        'gCO2e/kWh',
        padding_grid(0, 436),
        detail_name='static',
    )

    # the network provider runs on the same 99ms rate, but was started ~31ms later, so its grid is
    # offset against the carbon grid and it does hit the short phase
    import_custom_metric(
        run_id,
        'network_io_cgroup_container',
        'bytes',
        padding_grid(31_000, 1_000_000),
        detail_name='test-container',
    )

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        build_and_store_phase_stats(run_id, sci={'N': 0.001})

    # the phase has network traffic, so the network carbon calculation runs for it
    assert DB().fetch_one(
        'SELECT value FROM phase_stats WHERE run_id = %s AND phase = %s AND metric = %s',
        params=(run_id, '002_Quick command', 'network_total_cgroup_container'),
    ) is not None, 'test setup broken - the short phase must have network data'

    carbon_intensity = DB().fetch_one(
        'SELECT value FROM phase_stats WHERE run_id = %s AND phase = %s AND metric = %s',
        params=(run_id, '002_Quick command', 'carbon_intensity_static_machine'),
    )
    assert carbon_intensity is not None, 'carbon intensity was dropped for the short phase'
    assert carbon_intensity[0] == 436

    network_carbon = DB().fetch_one(
        'SELECT value FROM phase_stats WHERE run_id = %s AND phase = %s AND metric = %s',
        params=(run_id, '002_Quick command', 'network_carbon_formula_global'),
    )
    assert network_carbon is not None, 'network carbon was not calculated for the short phase'

    # the reconstructed runtime phase sums its sub-phases, so a dropped sub-phase would silently make
    # the total network carbon of the run too low rather than fail visibly
    runtime_network_carbon = DB().fetch_one(
        'SELECT value FROM phase_stats WHERE run_id = %s AND phase = %s AND metric = %s',
        params=(run_id, '001_[RUNTIME]', 'network_carbon_formula_global'),
    )
    long_phase_network_carbon = DB().fetch_one(
        'SELECT value FROM phase_stats WHERE run_id = %s AND phase = %s AND metric = %s',
        params=(run_id, '003_Long command', 'network_carbon_formula_global'),
    )
    assert runtime_network_carbon[0] == network_carbon[0] + long_phase_network_carbon[0]

    assert 'No carbon intensity provider data was found' not in err.getvalue()

    logged_errors = DB().fetch_all("SELECT message FROM system_logs WHERE level = 'error'")
    assert not [row for row in logged_errors if 'No carbon intensity provider data was found' in row[0]], \
        'a configured carbon intensity provider must not be reported as missing'

    # a padded step function has no undersampling problem - its value holds for the whole interval,
    # so the low sample count in the short phase must not produce a MEAN accuracy warning either
    warnings = DB().fetch_all('SELECT message FROM warnings WHERE run_id = %s', params=(run_id, ))
    assert not [row for row in warnings if 'carbon_intensity_static_machine' in row[0]], \
        f"expected no undersampling warning for the padded carbon intensity, got {warnings}"

def test_rebuild_phase_stats_does_not_duplicate_rows():
    run_id = Tests.insert_run(Tests.TEST_MEASUREMENT_PHASES)
    Tests.import_machine_energy(run_id)
    DB().query('UPDATE runs SET end_measurement = %s, measurement_config = %s WHERE id = %s',
               params=(Tests.TEST_MEASUREMENT_PHASES[-1]['end'], json.dumps({'sci': {}}), run_id))

    build_and_store_phase_stats(run_id)

    query = 'SELECT phase, metric, detail_name, value, max_value, min_value FROM phase_stats WHERE run_id = %s ORDER BY phase, metric, detail_name'
    phase_stats_before = DB().fetch_all(query, params=(run_id, ))

    # rebuilding must replace the phase stats and not add a second set. Also [RUNTIME] must not be summed up over both
    rebuild_phase_stats(run_id)

    assert DB().fetch_all(query, params=(run_id, )) == phase_stats_before
