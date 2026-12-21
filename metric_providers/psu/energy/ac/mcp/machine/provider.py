import os

from metric_providers.base import BaseMetricProvider

class PsuEnergyAcMcpMachineProvider(BaseMetricProvider):
    def __init__(self, sampling_rate, folder, line_frequency=50, skip_check=False):
        self._line_frequency = line_frequency

        super().__init__(
            metric_name='psu_energy_ac_mcp_machine',
            metrics={'time': int, 'value': int},
            sampling_rate=sampling_rate,
            unit="uJ",
            current_dir=os.path.dirname(os.path.abspath(__file__)),
            skip_check=skip_check,
            folder=folder,
        )

    def _add_extra_switches(self, call_string):
        # The binary outputs the cumulative energy counter by default. -p gives the average power of every interval instead
        # The scale of the energy counter depends on the line frequency
        return f"{call_string} -p -f {self._line_frequency}"

    def _parse_metrics(self, df):
        df = super()._parse_metrics(df) # sets detail_name

        '''
        Conversion to Joules

        If ever in need to convert the database from Joules back to a power format:

        WITH times as (
                    SELECT id, value, detail_name, time, (time - LAG(time) OVER (ORDER BY detail_name ASC, time ASC)) AS diff, unit
                    FROM measurements
                    WHERE run_id = RUN_ID AND metric = 'psu_energy_ac_ipmi_machine'

                    ORDER BY detail_name ASC, time ASC)
                    SELECT *, value / (diff / 1000) as power FROM times;

        One can see that the value only changes once per second
        '''

        intervals = df['time'].diff()
        intervals[0] = intervals.mean()  # approximate first interval as we can safely assume that the unloaded power was the same in the step before

        # we checked at ingest if it contains NA values. So NA can only occur if group diff resulted in only one value.
        # Since one value is useless for us we drop the row
        df = df.dropna()

        df['interval'] = intervals  # in microseconds
        df['value'] = df.apply(lambda x: x['value'] * x['interval'] / 1_000_000, axis=1) # value is in micro-Watts, so divide by 1_000_000 to get micro-Joules
        df['value'] = df.value.astype('int64')

        df = df.drop(columns='interval')  # clean up

        return df
