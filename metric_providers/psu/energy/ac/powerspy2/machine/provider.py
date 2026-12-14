import os
from metric_providers.base import BaseMetricProvider, MetricProviderConfigurationError

class PsuEnergyAcPowerspy2MachineProvider(BaseMetricProvider):
    def __init__(self, sampling_rate, folder, skip_check=False):
        super().__init__(
            metric_name="psu_energy_ac_powerspy2_machine",
            metrics={"time": int, "value": int},
            sampling_rate=sampling_rate,
            unit="uJ",
            current_dir=os.path.dirname(os.path.abspath(__file__)),
            metric_provider_executable="metric-provider.py",
            skip_check=skip_check,
            folder=folder,
        )

    def check_system(self, check_command="default", check_error_message=None, check_parallel_provider=True):
        super().check_system(check_command=None)

        file_path = "/dev/rfcomm0"
        if os.path.exists(file_path):
            # Only check the permissions. Reading the serial device would block forever, as a tty never reaches EOF.
            # Opening it would already initiate the Bluetooth connection. The provider needs to read and write
            if not os.access(file_path, os.R_OK | os.W_OK):
                raise MetricProviderConfigurationError(f"{self._metric_name} provider could not be started.\nCannot read and write device at {file_path}.\n\nAre you running in a VM / cloud / shared hosting?\nIf so please disable the {self._metric_name} provider in the config.yml")
        else:
            raise MetricProviderConfigurationError(f"{self._metric_name} provider could not be started.\nCould not find device at {file_path}.\n\nAre you running in a VM / cloud / shared hosting? \nIf so please disable the {self._metric_name} provider in the config.yml")

    def _add_extra_switches(self, call_string):
        return f"{call_string} -u uJ"
