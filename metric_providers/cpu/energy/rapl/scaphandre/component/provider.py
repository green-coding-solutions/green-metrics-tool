import os

from metric_providers.base import BaseMetricProvider, MetricProviderConfigurationError


class CpuEnergyRaplScaphandreComponentProvider(BaseMetricProvider):

    def __init__(self, sampling_rate, folder, skip_check=False, domains=None):
        allowed_domains = {"cpu_package", "cpu_cores", "cpu_gpu", "dram", "psys"}
        self._disabled_domains = []

        if domains:
            for domain, enabled in domains.items():
                if domain not in allowed_domains:
                    raise MetricProviderConfigurationError(
                        f"Unknown RAPL domain '{domain}'. "
                        f"Valid domains: {', '.join(sorted(allowed_domains))}"
                    )
                if not enabled:
                    self._disabled_domains.append(domain)

        super().__init__(
            metric_name='cpu_energy_rapl_scaphandre_component',
            metrics={'time': int, 'value': int, 'detail_name': str},
            sampling_rate=sampling_rate,
            unit='uJ',
            current_dir=os.path.dirname(os.path.abspath(__file__)),
            metric_provider_executable='metric-provider-binary.exe',
            skip_check=skip_check,
            folder=folder,
        )

    def check_system(self, check_command="default", check_error_message=None,
                     check_parallel_provider=False):
        call_string = os.path.join(self._current_dir, self._metric_provider_executable)
        return super().check_system(
            check_command=[call_string, '-c'],
            check_error_message=(
                "Make sure metric-provider-binary.exe exists in the provider folder "
                "and that the ScaphandreDrv driver is installed and running."
            ),
            check_parallel_provider=False,
        )

    def _add_extra_switches(self, cmd):
        if self._disabled_domains:
            return [*cmd, '-x', ','.join(self._disabled_domains)]
        return cmd

    def _parse_metrics(self, df):
        return df
