import os
from metric_providers.base import BaseMetricProvider


class CpuUtilizationWin32SystemProvider(BaseMetricProvider):
    def __init__(self, sampling_rate, folder, skip_check=False):
        super().__init__(
            metric_name='cpu_utilization_win32_system',
            metrics={'time': int, 'value': int},
            sampling_rate=sampling_rate,
            unit='Ratio',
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
                "Make sure metric-provider-binary.exe exists in the provider folder."
            ),
            check_parallel_provider=False,
        )
