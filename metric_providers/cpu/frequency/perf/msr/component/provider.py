import os

from metric_providers.base import BaseMetricProvider, MetricProviderConfigurationError

# Nominal (non-turbo) clock in kHz. Exposed by intel_pstate, but not by every cpufreq driver (e.g. acpi-cpufreq)
BASE_FREQUENCY_PATH = '/sys/devices/system/cpu/cpu0/cpufreq/base_frequency'

class CpuFrequencyPerfMsrComponentProvider(BaseMetricProvider):
    def __init__(self, sampling_rate, folder, base_ghz=None, uncore=False, skip_check=False):
        self._base_ghz = base_ghz if base_ghz is not None else self._detect_base_ghz()
        self._uncore = uncore

        super().__init__(
            metric_name='cpu_frequency_perf_msr_component',
            metrics={'time': int, 'value': int, 'detail_name': str},
            sampling_rate=sampling_rate,
            unit='Hz',
            current_dir=os.path.dirname(os.path.abspath(__file__)),
            skip_check=skip_check,
            folder=folder,
        )

    # A fixed fallback would silently scale all core frequencies by the wrong factor, so we rather fail
    @staticmethod
    def _detect_base_ghz():
        try:
            with open(BASE_FREQUENCY_PATH, 'r', encoding='utf-8') as f:
                return int(f.read().strip()) / 1_000_000
        except (OSError, ValueError) as exc:
            raise MetricProviderConfigurationError(f"cpu_frequency_perf_msr_component could not detect the nominal base clock of the CPU from {BASE_FREQUENCY_PATH}.\nPlease set base_ghz for the provider in the config.yml to the nominal (non-turbo) base clock of your CPU in GHz") from exc

    def check_system(self, check_command="default", check_error_message=None, check_parallel_provider=True):
        if check_command == "default" and self._uncore:
            check_command = [f"{self._current_dir}/{self._metric_provider_executable}", '-c', '-u']
        return super().check_system(check_command=check_command, check_error_message=check_error_message, check_parallel_provider=check_parallel_provider)

    def _add_extra_switches(self, call_string):
        call_string = f"{call_string} -f {self._base_ghz}"
        if self._uncore:
            call_string = f"{call_string} -u"
        return call_string

    # The binary already emits the detail_name per row: Core_<cpu_id> or Uncore_Package_<id>[_Die_<id>] (die only on multi die packages)
    def _parse_metrics(self, df):
        return df
