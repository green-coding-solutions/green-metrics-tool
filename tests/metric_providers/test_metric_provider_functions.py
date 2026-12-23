import os
import math
import pandas
import pytest
import shutil
import signal
import tempfile
import time
import xml.parsers.expat

from pathlib import Path

GMT_ROOT_DIR = Path(__file__).parent.parent.parent.as_posix()

from tests import test_functions as Tests

from metric_providers.base import BaseMetricProvider, MetricProviderConfigurationError
from metric_providers.network.io.procfs.system.provider import NetworkIoProcfsSystemProvider
from metric_providers.cpu.energy.rapl.msr.component.provider import CpuEnergyRaplMsrComponentProvider
from metric_providers.network.connections.tcpdump.system.provider import NetworkConnectionsTcpdumpSystemProvider, generate_stats_string
from metric_providers.powermetrics.provider import PowermetricsProvider
from metric_providers.psu.energy.ac.xgboost.machine.provider import PsuEnergyAcXgboostMachineProvider
from metric_providers.cpu.utilization.cgroup.system.provider import CpuUtilizationCgroupSystemProvider
from metric_providers.cpu.utilization.cgroup.container.provider import CpuUtilizationCgroupContainerProvider
from metric_providers.cpu.utilization.procfs.system.provider import CpuUtilizationProcfsSystemProvider, calculate_cpu_utilization, calculate_cpu_stats, CPU_STATS_FIELDS
from metric_providers.psu.energy.ac.mcp.machine.provider import PsuEnergyAcMcpMachineProvider
from metric_providers.psu.energy.ac.sdia.machine.provider import PsuEnergyAcSdiaMachineProvider

from unittest.mock import MagicMock, patch

from lib.db import DB

GMT_METRICS_DIR = Path(tempfile.mkdtemp(prefix='green-metrics-tool-metrics-'))

## Create a tmp folder only for this run
@pytest.fixture(autouse=True, scope='module')
def setup_test_metrics_tmp_folder():
    GMT_METRICS_DIR.mkdir(parents=True, exist_ok=True) # might be deleted depending on which tests run before
    yield
    shutil.rmtree(GMT_METRICS_DIR)

def test_check_unique_time_values():
    obj = CpuUtilizationCgroupContainerProvider(100, folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/cpu_utilization_cgroup_container_non_unique.log')
    with pytest.raises(ValueError) as e:
        obj.read_metrics()
    assert str(e.value) == 'Metric provider cpu_utilization_cgroup_container did contain non unique timestamps for measurement values. This is not allowed and indicates an error with the clock.'



def test_time_monotonic():
    obj = NetworkIoProcfsSystemProvider(100, remove_virtual_interfaces=False, folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/network_io_procfs_system.log')
    obj.read_metrics()


def test_time_non_monotonic():
    obj = NetworkIoProcfsSystemProvider(1000, remove_virtual_interfaces=False, folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/network_io_procfs_system_non_monotonic.log')
    with pytest.raises(ValueError) as e:
        obj.read_metrics()

    assert str(e.value) == 'Time from metric provider network_io_procfs_system is not monotonic increasing'

def test_value_resolution_ok():
    obj = CpuEnergyRaplMsrComponentProvider(100, folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/cpu_energy_rapl_msr_component.log')
    obj.read_metrics()

def test_value_resolution_underflow():
    obj = CpuEnergyRaplMsrComponentProvider(1000, folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/cpu_energy_rapl_msr_component_underflow.log')

    with pytest.raises(ValueError) as e:
        obj.read_metrics()
    assert str(e.value) == 'Data from metric provider cpu_energy_rapl_msr_component is running into a resolution underflow. Values are <= 1 uJ'

def test_tcpdump_linux():
    obj = NetworkConnectionsTcpdumpSystemProvider(folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/network_connections_tcpdump_system_linux.log')

    data = obj.read_metrics()


    stats = generate_stats_string(data)

    # ipv6 match
    assert '''IP: 2003:fb:7f37:2900:25cf:2275:1b6a:5818 (as sender or receiver. aggregated)
  Total transmitted data: 1107261 bytes
  Ports:
    49871/TCP: 1 packets, 20 bytes
    49872/TCP: 225 packets, 1107241 bytes''' in stats

    # ipv4 match
    assert '''IP: 5.75.242.14 (as sender or receiver. aggregated)
  Total transmitted data: 2552885 bytes
  Ports:
    22/TCP: 784 packets, 355463 bytes
    0/ICMP: 1 packets, 80 bytes
    9573/ICMP: 1 packets, 80 bytes
    8568/TCP: 2 packets, 80 bytes
    5855/TCP: 2 packets, 84 bytes
    46899/UDP: 2 packets, 164 bytes
    9573/TCP: 1476 packets, 2196934 bytes''' in stats

    # many packet correct aggregation
    assert '59979/TCP: 556 packets, 326552 bytes' in stats

    # LLDP match
    assert '''IP: - (as sender or receiver. aggregated)
  Total transmitted data: 2640 bytes
  Ports:
    -/LLDP: 20 packets, 2640 bytes''' in stats

    # etherframe match
    assert '''IP: Unknown Port (as sender or receiver. aggregated)
  Total transmitted data: 51120 bytes
  Ports:
    Unknown Port/Unknown Etherframe: 852 packets, 51120 bytes''' in stats

    # ICMPv6 match
    assert '''IP: fe80::921b:eff:feff:55b4 (as sender or receiver. aggregated)
  Total transmitted data: 336 bytes
  Ports:
    0/ICMPv6: 12 packets, 336 bytes''' in stats

    # options match
    assert '''IP: fe80::921b:eff:fed8:2619 (as sender or receiver. aggregated)
  Total transmitted data: 72 bytes
  Ports:
    0/Options: 2 packets, 72 bytes''' in stats

    # IGMP match
    assert '''IP: 192.168.178.1 (as sender or receiver. aggregated)
  Total transmitted data: 260 bytes
  Ports:
    0/IGMP: 4 packets, 216 bytes
    53805/UDP: 1 packets, 44 bytes''' in stats

    # UDP broadcast match
    assert '''IP: ff0e::c (as sender or receiver. aggregated)
  Total transmitted data: 2759 bytes
  Ports:
    1900/UDP: 8 packets, 2759 bytes''' in stats

    assert DB().fetch_one('SELECT COUNT(*) FROM system_logs')[0] == 0, 'system_logs must be empty - tcpdump parser emitted unexpected errors'


def test_tcpdump_linux_vlan():
    obj = NetworkConnectionsTcpdumpSystemProvider(folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/network_connections_tcpdump_system_linux_vlan.log')

    data = obj.read_metrics()

    stats = generate_stats_string(data)

    assert DB().fetch_one('SELECT COUNT(*) FROM system_logs')[0] == 0, 'system_logs must be empty - tcpdump parser emitted unexpected errors'


    # IPv4 match
    assert '''IP: 192.168.30.17 (as sender or receiver. aggregated)
  Total transmitted data: 3005 bytes
  Ports:
    56722/TCP: 9 packets, 2585 bytes
    43387/UDP: 2 packets, 144 bytes
    40932/UDP: 2 packets, 138 bytes
    49483/UDP: 2 packets, 138 bytes''' in stats


    # IPv6 match
    assert '''IP: fe80::d2ea:11ff:fe0d:f2ae (as sender or receiver. aggregated)
  Total transmitted data: 181 bytes
  Ports:
    5678/UDP: 1 packets, 181 bytes''' in stats

def test_tcpdump_macos():
    obj = NetworkConnectionsTcpdumpSystemProvider(folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/network_connections_tcpdump_system_macos.log')

    data = obj.read_metrics()

    stats = generate_stats_string(data)

    # IP match
    assert '''IP: 192.168.178.40 (as sender or receiver. aggregated)
  Total transmitted data: 336382 bytes
  Ports:
    50417/TCP: 16 packets, 3318 bytes
    50352/TCP: 6 packets, 356 bytes
    50421/TCP: 9 packets, 492 bytes
    50080/TCP: 5 packets, 2428 bytes
    50422/TCP: 25 packets, 7309 bytes
    50423/TCP: 25 packets, 6982 bytes
    50124/TCP: 2 packets, 191 bytes
    60933/UDP: 2 packets, 130 bytes
    54453/UDP: 2 packets, 120 bytes
    62504/UDP: 2 packets, 229 bytes
    60482/UDP: 2 packets, 249 bytes
    50416/TCP: 282 packets, 314258 bytes
    59713/UDP: 4 packets, 320 bytes''' in stats

    # Etherframe match
    assert '''IP: Unknown Port (as sender or receiver. aggregated)
  Total transmitted data: 2400 bytes
  Ports:
    Unknown Port/Unknown Etherframe: 40 packets, 2400 bytes''' in stats

    # ICMPv6 match
    assert '''IP: fe80::b0de:28ff:fe27:c164 (as sender or receiver. aggregated)
  Total transmitted data: 88 bytes
  Ports:
    0/ICMPv6: 1 packets, 88 bytes''' in stats

    # UDP only match (QUIC)
    assert '''IP: 172.217.19.74 (as sender or receiver. aggregated)
  Total transmitted data: 320 bytes
  Ports:
    443/UDP: 4 packets, 320 bytes''' in stats

    assert DB().fetch_one('SELECT COUNT(*) FROM system_logs')[0] == 0, 'system_logs must be empty - tcpdump parser emitted unexpected errors'

def test_powermetrics():
    obj = PowermetricsProvider(499, folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/powermetrics.log')

    df = obj.read_metrics()

    assert list(df.metric.unique()) == ['cpu_time_powermetrics_vm', 'disk_io_bytesread_powermetrics_vm', 'disk_io_byteswritten_powermetrics_vm', 'energy_impact_powermetrics_vm', 'cores_energy_powermetrics_component', 'gpu_energy_powermetrics_component', 'ane_energy_powermetrics_component']

    assert math.isclose(df[df.metric == 'energy_impact_powermetrics_vm'].value.mean(), 430.823529, abs_tol=1e-3)

def _powermetrics_from_payload(tmp_path, payload):
    log = tmp_path / 'powermetrics.log'
    log.write_bytes(payload)
    obj = PowermetricsProvider(499, folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.fspath(log)
    return obj.read_metrics()

def test_powermetrics_truncated_final_sample_is_dropped(tmp_path):
    fragments = Path(GMT_ROOT_DIR, 'tests/data/metrics/powermetrics.log').read_bytes().split(b'\x00')
    prefix_df = _powermetrics_from_payload(tmp_path, b'\x00'.join(fragments[:-1]))
    truncated_df = _powermetrics_from_payload(tmp_path, b'\x00'.join(fragments[:-1] + [fragments[-1][:-100]]))

    assert truncated_df.equals(prefix_df)

def test_powermetrics_trailing_nul_is_ignored(tmp_path):
    payload = Path(GMT_ROOT_DIR, 'tests/data/metrics/powermetrics.log').read_bytes()
    full_df = _powermetrics_from_payload(tmp_path, payload)
    trailing_df = _powermetrics_from_payload(tmp_path, payload + b'\x00')

    assert trailing_df.equals(full_df)

def test_powermetrics_truncated_middle_sample_raises(tmp_path):
    fragments = Path(GMT_ROOT_DIR, 'tests/data/metrics/powermetrics.log').read_bytes().split(b'\x00')
    with pytest.raises(xml.parsers.expat.ExpatError):
        _powermetrics_from_payload(tmp_path, b'\x00'.join([fragments[0], fragments[1][:-100], fragments[2]]))

def test_cloud_energy():
    filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/cpu_utilization_mach_system.log')
    obj = PsuEnergyAcXgboostMachineProvider(HW_CPUFreq=4000, CPUChips=1, CPUThreads=1, TDP=160,
                 HW_MemAmountGB=4, folder=GMT_METRICS_DIR, skip_check=True, filename=filename)

    df = obj.read_metrics()

    assert df.metric.unique() == ['psu_energy_ac_xgboost_machine']

    assert math.isclose(df[df.metric == 'psu_energy_ac_xgboost_machine'].value.mean(), 7101284.928, abs_tol=1e-3)

def test_cpu_utilization_procfs_system():
    obj = CpuUtilizationProcfsSystemProvider(100, folder=GMT_METRICS_DIR, skip_check=True)
    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/cpu_utilization_procfs_system.log')

    df_utilization, df_stats = obj.read_metrics()

    assert df_utilization.metric.unique() == ['cpu_utilization_procfs_system']
    assert df_utilization.detail_name.unique() == ['[SYSTEM]']
    assert df_utilization.unit.unique() == ['Ratio']
    assert len(df_utilization) == 200
    assert math.isclose(df_utilization.value.mean(), 1107.0, abs_tol=1e-3)

    assert df_stats.metric.unique() == ['cpu_stats_procfs_system']
    assert df_stats.unit.unique() == ['Ratio']
    assert sorted(df_stats.detail_name.unique()) == sorted(['user', 'nice', 'system', 'idle', 'iowait', 'irq', 'softirq'])
    assert (df_stats.groupby('detail_name').size() == 200).all()

    per_time = df_stats.pivot(index='time', columns='detail_name', values='value')
    # fixture has exactly 10000 ticks per sample, so no rounding happens
    assert (per_time.sum(axis=1) == 10000).all()
    assert (per_time[['user', 'nice', 'system', 'irq', 'softirq']].sum(axis=1).values == df_utilization.value.values).all()

def test_cpu_utilization_procfs_system_calculation():
    df = pandas.DataFrame.from_records([
        # rounding: compute 1 of 3 ticks -> 3333
        *[(1, v, f) for f, v in zip(CPU_STATS_FIELDS, [1, 0, 0, 2, 0, 0, 0])],
        # no ticks at all must not divide by zero
        *[(2, 0, f) for f in CPU_STATS_FIELDS],
        # irq and softirq are compute time, iowait is not
        *[(3, v, f) for f, v in zip(CPU_STATS_FIELDS, [0, 0, 0, 50, 25, 15, 10])],
        # incomplete sample is dropped
        (4, 10, 'user'), (4, 10, 'nice'),
    ], columns=['time', 'value', 'detail_name'])

    utilization = calculate_cpu_utilization(df)
    assert utilization['time'].tolist() == [1, 2, 3]
    assert utilization['value'].tolist() == [3333, 0, 2500]

    stats = calculate_cpu_stats(df).pivot(index='time', columns='detail_name', values='value')
    assert stats.loc[1, 'user'] == 3333 and stats.loc[1, 'idle'] == 6666
    assert (stats.loc[2] == 0).all()
    assert stats.loc[3, 'iowait'] == 2500 and stats.loc[3, 'irq'] == 1500

    with pytest.raises(ValueError, match='unknown /proc/stat fields'):
        calculate_cpu_utilization(pandas.DataFrame.from_records([(1, 1, 'steal')], columns=['time', 'value', 'detail_name']))

def _utilization_reference_log(tmp_path):
    # the same utilization values as in cpu_utilization_procfs_system.log, but in the plain TIME VALUE format
    lines = Path(GMT_ROOT_DIR, 'tests/data/metrics/cpu_utilization_procfs_system.log').read_text(encoding='utf-8').splitlines()
    df = pandas.DataFrame([line.split(' ') for line in lines], columns=['time', 'value', 'detail_name']).astype({'time': int, 'value': int})
    utilization = calculate_cpu_utilization(df)
    reference = tmp_path / 'cpu_utilization_reference.log'
    reference.write_text(''.join(f"{row.time} {row.value}\n" for row in utilization.itertuples()), encoding='utf-8')
    return reference

def test_cloud_energy_procfs(tmp_path):
    filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/cpu_utilization_procfs_system.log')
    obj = PsuEnergyAcXgboostMachineProvider(HW_CPUFreq=4000, CPUChips=1, CPUThreads=1, TDP=160,
                 HW_MemAmountGB=4, folder=GMT_METRICS_DIR, skip_check=True, filename=filename)
    df = obj.read_metrics()

    obj_ref = PsuEnergyAcXgboostMachineProvider(HW_CPUFreq=4000, CPUChips=1, CPUThreads=1, TDP=160,
                 HW_MemAmountGB=4, folder=GMT_METRICS_DIR, skip_check=True, filename=_utilization_reference_log(tmp_path))
    df_ref = obj_ref.read_metrics()

    assert df.metric.unique() == ['psu_energy_ac_xgboost_machine']
    assert df.detail_name.unique() == ['[MACHINE]']
    assert len(df) == 199 # first value is dropped due to diff
    assert df[['time', 'value']].equals(df_ref[['time', 'value']])

def test_sdia_procfs(tmp_path):
    filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/cpu_utilization_procfs_system.log')
    obj = PsuEnergyAcSdiaMachineProvider(CPUChips=1, TDP=160, folder=GMT_METRICS_DIR, skip_check=True, filename=filename)
    df = obj.read_metrics()

    obj_ref = PsuEnergyAcSdiaMachineProvider(CPUChips=1, TDP=160, folder=GMT_METRICS_DIR, skip_check=True, filename=_utilization_reference_log(tmp_path))
    df_ref = obj_ref.read_metrics()

    assert df.metric.unique() == ['psu_energy_ac_sdia_machine']
    assert len(df) == 199 # first value is dropped due to diff
    assert df[['time', 'value']].equals(df_ref[['time', 'value']])

def test_cgroup_system():
    with patch('lib.utils.find_own_cgroup_name') as find_own_cgroup_name:
        find_own_cgroup_name.return_value = 'session-2.scope'
        obj = CpuUtilizationCgroupSystemProvider(100, folder=GMT_METRICS_DIR, skip_check=True)

    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/cpu_utilization_cgroup_system.log')

    df = obj.read_metrics()

    assert df.metric.unique() == ['cpu_utilization_cgroup_system']
    assert df.detail_name.unique() == 'GMT Overhead'
    assert math.isclose(df.value.mean(), 539.3809, abs_tol=1e-3)

def test_cgroup_container():
    obj = CpuUtilizationCgroupContainerProvider(100, folder=GMT_METRICS_DIR, skip_check=True)

    obj._filename = os.path.join(GMT_ROOT_DIR, './tests/data/metrics/cpu_utilization_cgroup_container.log')

    obj.add_containers(Tests.TEST_MEASUREMENT_CONTAINERS)
    df = obj.read_metrics()

    assert df.metric.unique() == ['cpu_utilization_cgroup_container']
    assert list(df.detail_name.unique()) == ['38d1e484f336c40a6e60e4518915a4e385f62fdddd47994d6adcb4fb294b2ec8', '939f410a21730a2275e91b8a949884f7f426b89e50e8b2ffceca271b6a4573b6']

    assert math.isclose(df.value.mean(), 289.595, abs_tol=1e-3)

class ScriptProvider(BaseMetricProvider):
    def __init__(self, script, folder, extra_switches=()):
        self._extra_switches = extra_switches
        super().__init__(
            metric_name='script_provider',
            metrics={'time': int, 'value': int},
            sampling_rate=100,
            unit='uJ',
            current_dir=script.parent.as_posix(),
            metric_provider_executable=script.name,
            skip_check=True,
            folder=folder,
        )

    def _add_extra_switches(self, cmd):
        return [*cmd, *self._extra_switches]

def _create_script(folder, content):
    folder.mkdir()
    script = folder / 'provider.sh'
    script.write_text(f"#!/bin/bash\n{content}\n", encoding='utf-8')
    script.chmod(0o755)
    return script

def _wait_for_content(filename, content):
    for _ in range(100):
        if content in Path(filename).read_text(encoding='utf-8'):
            return
        time.sleep(0.05)
    raise RuntimeError(f"{content} did not show up in {filename}")

# stop_profiling must wait for the provider itself and not only for a shell around it. Otherwise the log is read while still being written
def test_stop_profiling_waits_for_last_sample(tmp_path):
    script = _create_script(tmp_path / 'provider', 'trap "sleep 0.5; echo last; exit 0" TERM\necho first\nwhile true; do sleep 0.05; done')
    obj = ScriptProvider(script, tmp_path)
    obj.start_profiling()
    _wait_for_content(obj._filename, 'first')
    obj.stop_profiling()

    assert Path(obj._filename).read_text(encoding='utf-8') == 'first\nlast\n'
    assert obj.has_started() is False

# The log is read directly after a failed stop. So the provider must really be gone when stop_profiling raises
def test_stop_profiling_waits_for_termination_after_sigkill(tmp_path):
    script = _create_script(tmp_path / 'provider', 'trap "" TERM\necho first\nwhile true; do sleep 0.05; done')
    obj = ScriptProvider(script, tmp_path)
    obj.start_profiling()
    _wait_for_content(obj._filename, 'first')

    ps = obj._ps
    original_wait = ps.wait
    with patch.object(ps, 'wait', side_effect=lambda timeout: original_wait(timeout=min(timeout, 1))): # shorten the 10 s grace period
        with pytest.raises(RuntimeError, match='with SIGKILL'):
            obj.stop_profiling()

    assert ps.returncode == -signal.SIGKILL # only set if the process was waited for. Do not use poll() here, as it would reap the process itself

def test_start_profiling_passes_arguments_unaltered(tmp_path):
    script = _create_script(tmp_path / 'folder with spaces', 'printf "%s\\n" "$@" END\nsleep 60')
    obj = ScriptProvider(script, tmp_path, extra_switches=['-f', 'Package id 0', "$(id) > 'x'; *"])
    obj.start_profiling()
    _wait_for_content(obj._filename, 'END')
    obj.stop_profiling()

    assert Path(obj._filename).read_text(encoding='utf-8').splitlines() == ['-i', '100', '-f', 'Package id 0', "$(id) > 'x'; *", 'END']

# -p is mandatory, as _parse_metrics expects power values and not the cumulative energy counter
def test_mcp_start_command(tmp_path):
    obj = PsuEnergyAcMcpMachineProvider(99, folder=tmp_path, line_frequency=60, skip_check=True)
    with patch('metric_providers.base.subprocess.Popen') as popen, patch('metric_providers.base.host_platform.set_nonblocking'):
        obj.start_profiling()

    cmd = popen.call_args.args[0]
    binary = os.path.join(GMT_ROOT_DIR, 'metric_providers/psu/energy/ac/mcp/machine/metric-provider-binary')
    assert cmd[cmd.index(binary):] == [binary, '-i', '99', '-p', '-f', '60']

# tcpdump.sh replaces itself with tcpdump, so a running capture cannot be found through the name of the script
def test_tcpdump_detects_already_running_capture(tmp_path, monkeypatch):
    fake_tcpdump = tmp_path / 'tcpdump'
    fake_tcpdump.write_text('#!/bin/bash\necho started\nsleep 60\n', encoding='utf-8')
    fake_tcpdump.chmod(0o755)
    monkeypatch.setenv('PATH', f"{tmp_path}:{os.environ['PATH']}")

    obj = NetworkConnectionsTcpdumpSystemProvider(folder=tmp_path, skip_check=True)
    assert obj.check_system(check_command=None) is True

    obj.start_profiling()
    try:
        _wait_for_content(obj._filename, 'started')
        with pytest.raises(MetricProviderConfigurationError, match='Another instance of the network_connections_tcpdump_system'):
            obj.check_system(check_command=None)
    finally:
        obj.stop_profiling()

    assert obj.check_system(check_command=None) is True

# sudo belongs to root, so already the first signal we send to it can be denied. This must still lead to the killall fallback
def test_powermetrics_falls_back_to_killall_when_signal_is_denied():
    with patch.object(PowermetricsProvider, 'powermetrics_total_count', return_value=0):
        obj = PowermetricsProvider(100, folder=GMT_METRICS_DIR, skip_check=True)
        obj._ps = MagicMock(pid=12345)
        obj._has_started = True
        with patch('metric_providers.powermetrics.provider.os.kill', side_effect=PermissionError), \
            patch('metric_providers.powermetrics.provider.subprocess.check_output') as check_output:
            obj.stop_profiling()

    check_output.assert_called_once()
    assert check_output.call_args.args[0] == 'sudo /usr/bin/killall powermetrics'
    assert obj._ps is None
    assert obj.has_started() is False
