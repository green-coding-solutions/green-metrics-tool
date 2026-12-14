import os

from metric_providers.base import BaseMetricProvider, MetricProviderConfigurationError
from metric_providers.cpu.utilization.procfs.system.provider import calculate_cpu_utilization
from lib.global_config import GlobalConfig
from lib.utils import get_metric_providers

class PsuEnergyAcSdiaMachineProvider(BaseMetricProvider):
    def __init__(self, *, folder, CPUChips, TDP, skip_check=False, filename=None):
        super().__init__(
            metric_name='psu_energy_ac_sdia_machine',
            metrics={'time': int, 'value': int},
            sampling_rate=-1,
            unit='uJ',
            current_dir=os.path.dirname(os.path.abspath(__file__)),
            skip_check=skip_check,
            folder=folder,
        )
        self.cpu_chips = CPUChips
        self.tdp = TDP

        if not self.cpu_chips:
            raise MetricProviderConfigurationError(
                'Please set the CPUChips config option for PsuEnergyAcSdiaMachineProvider in the config.yml')
        if not self.tdp:
            raise MetricProviderConfigurationError('Please set the TDP config option for PsuEnergyAcSdiaMachineProvider in the config.yml')

         # we overwrite the parent class set default, bc this provider has not source file it writes on its own
         # It must be either supplied in the constructor or will be set None for auto detect later
        self._filename = filename


    # Since no process is ever started we just return None
    def get_stderr(self):
        return None

    # All work is done by reading system cpu utilization file
    def start_profiling(self, _=None):
        self._has_started = True


    def check_system(self, check_command="default", check_error_message=None, check_parallel_provider=True):
        # We want to skip both the normal binary check, as well as the parallel provider check
        # as there is no metric_provider_executable to check
        super().check_system(check_command=None, check_parallel_provider=False)

        configured_providers = get_metric_providers(GlobalConfig().config)

        if not configured_providers['psu_energy_ac_sdia_machine']['CPUChips']:
            raise MetricProviderConfigurationError(f"{self._metric_name} provider could not be started.\nPlease set the CPUChips config option for PsuEnergyAcSdiaMachineProvider in the config.yml")
        if not configured_providers['psu_energy_ac_sdia_machine']['TDP']:
            raise MetricProviderConfigurationError(f"{self._metric_name} provider could not be started.\nPlease set the TDP config option for PsuEnergyAcSdiaMachineProvider in the config.yml")

        if 'cpu_utilization_mach_system' not in configured_providers and 'cpu_utilization_procfs_system' not in configured_providers and 'cpu_utilization_win32_system' not in configured_providers:
            raise MetricProviderConfigurationError(f"{self._metric_name} provider could not be started.\nPlease activate a CPU Utilization provider (cpu_utilization_mach_system / cpu_utilization_procfs_system / cpu_utilization_win32_system) in the config.yml\n \
                This is required to run PsuEnergyAcSdiaMachineProvider")

    def _read_metrics(self):

        if not self._filename:
            if self._folder.joinpath('cpu_utilization_procfs_system.log').exists():
                self._filename = self._folder.joinpath('cpu_utilization_procfs_system.log')
            elif self._folder.joinpath('cpu_utilization_mach_system.log').exists():
                self._filename = self._folder.joinpath('cpu_utilization_mach_system.log')
            elif self._folder.joinpath('cpu_utilization_win32_system.log').exists():
                self._filename = self._folder.joinpath('cpu_utilization_win32_system.log')
            else:
                raise RuntimeError(f"could not find the cpu_utilization_procfs_system.log, cpu_utilization_mach_system.log or cpu_utilization_win32_system.log file in {self._folder}. \
                    Did you activate the cpu_utilization_mach_system, cpu_utilization_procfs_system or cpu_utilization_win32_system in the config.yml too? \
                    This is required to run PsuEnergyAcSdiaMachineProvider")

        # cpu_utilization_procfs_system reports the raw /proc/stat fields with a detail_name column and the
        # utilization must be derived from them. cpu_utilization_mach_system directly reports the utilization.
        with open(self._filename, 'r', encoding='utf-8') as file:
            has_detail_name = len(file.readline().split()) == 3
        self._metrics = {'time': int, 'value': int, 'detail_name': str} if has_detail_name else {'time': int, 'value': int}

        df = super()._read_metrics()

        if has_detail_name:
            df = calculate_cpu_utilization(df)

        return df

    # SDIA Provider does only use CPU utilization as an input metric and thus cannot actually suffer from an underflow
    def _check_resolution_underflow(self, df):
        pass

    # Provider does not sample on it's own and thus does not have to be checked
    def _add_and_validate_sampling_rate_and_jitter(self, df):
        return df

    def _parse_metrics(self, df):
        df = super()._parse_metrics(df)

        # since the CPU-Utilization is a ratio, we technically have to divide by 10,000 to get a 0...1 range.
        # And then again at the end multiply with 1000 to get mW. We take the
        # shortcut and just mutiply the 0.65 ratio from the SDIA by 10 -> 6.5
        df.value = ((df.value * self.tdp) / 6.5) * self.cpu_chips # will result in mW
        df.value = (df.value * df.time.diff()) / 1_000 # mW * us / 1_000 will result in uJ

        # we checked at ingest if it contains NA values. So NA can only occur if group diff resulted in only one value.
        # Since one value is useless for us we drop the row
        df = df.dropna()

        df.value = df.value.astype('int64')

        return df
