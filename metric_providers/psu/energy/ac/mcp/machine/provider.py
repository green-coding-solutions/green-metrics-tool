import os

from metric_providers.base import BaseMetricProvider

class PsuEnergyAcMcpMachineProvider(BaseMetricProvider):
    def __init__(self, sampling_rate, folder, skip_check=False):
        super().__init__(
            metric_name='psu_energy_ac_mcp_machine',
            metrics={'time': int, 'value': int},
            sampling_rate=sampling_rate,
            unit="uJ",
            current_dir=os.path.dirname(os.path.abspath(__file__)),
            skip_check=skip_check,
            folder=folder,
        )

    def check_system(self, check_command="default", check_error_message=None, check_parallel_provider=True):
        # The binary locks every line to a step of the MCP energy counter, so the sampling rate must be a whole number of
        # computation cycles. Passing it to -c lets a wrong sampling rate fail here and not only once the run has started
        if check_command == "default" and self._sampling_rate is not None:
            call_string = self._metric_provider_executable
            if call_string[0] != '/':
                call_string = f"{self._current_dir}/{call_string}"
            check_command = [call_string, '-c', '-i', str(self._sampling_rate)]

        super().check_system(check_command=check_command, check_error_message=check_error_message, check_parallel_provider=check_parallel_provider)

    # No _parse_metrics override: every line of the binary already holds the energy in uJ of the computation cycles since
    # the previous line
