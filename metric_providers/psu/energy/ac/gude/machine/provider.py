import os
import shlex

from metric_providers.base import BaseMetricProvider


class PsuEnergyAcGudeMachineProvider(BaseMetricProvider):
    def __init__(self, sampling_rate, folder, ip='192.168.178.32', skip_check=False):
        self._ip = ip # must be set before super().__init__() as it calls check_system()
        super().__init__(
            metric_name='psu_energy_ac_gude_machine',
            metrics={'time': int, 'value': int},
            sampling_rate=sampling_rate,
            unit='uJ',
            current_dir=os.path.dirname(os.path.abspath(__file__)),
            metric_provider_executable='check_gude_modified.py',
            skip_check=skip_check,
            folder=folder,
        )

    def check_system(self, check_command="default", check_error_message=None, check_parallel_provider=True):
        super().check_system(check_command=[f"{self._current_dir}/{self._metric_provider_executable}", '-c', '--ip', self._ip])

    def _add_extra_switches(self, call_string):
        return f"{call_string} --ip {shlex.quote(self._ip)}"
