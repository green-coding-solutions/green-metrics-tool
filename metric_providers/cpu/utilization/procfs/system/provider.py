import os

import pandas

from metric_providers.base import BaseMetricProvider

# All fields that the binary reports from /proc/stat. Each line of the log is: TIME DELTA_IN_TICKS FIELD
CPU_STATS_FIELDS = ['user', 'nice', 'system', 'idle', 'iowait', 'irq', 'softirq']

# user, nice, system, irq and softirq are compute time. The CPU does work when handling interrupts (same as psutil, htop and top)
# idle and iowait are non compute time. During iowait the CPU does nothing but wait for IO to complete (same as psutil and htop)
# in /proc/stat nice time is NOT included in the user time! (it is in cgroups however though)
CPU_COMPUTE_FIELDS = ['user', 'nice', 'system', 'irq', 'softirq']

def _ratio(part, total):
    # Ratio * 10000. Deliberate integer conversion. Precision with 0.01% is good enough
    return (part * 10000).floordiv(total.where(total != 0)).fillna(0).astype('int64')

def _cpu_stats_wide(df):
    unknown_fields = set(df['detail_name'].unique()) - set(CPU_STATS_FIELDS)
    if unknown_fields:
        raise ValueError(f"CPU utilization procfs log contained unknown /proc/stat fields: {unknown_fields}")

    wide = df.pivot(index='time', columns='detail_name', values='value').reindex(columns=CPU_STATS_FIELDS)

    # A sample is only usable if all fields of it are present, as the total time is derived from all of them.
    # This can for instance happen if the last sample was only partially written when the provider was stopped
    return wide.dropna().astype('int64')

def calculate_cpu_utilization(df):
    ''' Takes the raw dataframe (time, value, detail_name) and returns the cumulative utilization (time, value) '''
    wide = _cpu_stats_wide(df)
    utilization = _ratio(wide[CPU_COMPUTE_FIELDS].sum(axis=1), wide.sum(axis=1))
    return utilization.rename('value').reset_index()

def calculate_cpu_stats(df):
    ''' Takes the raw dataframe (time, value, detail_name) and returns the share of the total time per field (time, value, detail_name) '''
    wide = _cpu_stats_wide(df)
    total = wide.sum(axis=1)
    stats = pandas.DataFrame({field: _ratio(wide[field], total) for field in CPU_STATS_FIELDS}, index=wide.index)
    return (
        stats.reset_index()
        .melt(id_vars='time', var_name='detail_name', value_name='value')
        .sort_values(by=['detail_name', 'time'])
        .reset_index(drop=True)
        [['time', 'value', 'detail_name']]
    )

class CpuUtilizationProcfsSystemProvider(BaseMetricProvider):
    def __init__(self, sampling_rate, folder, skip_check=False):
        super().__init__(
            metric_name='cpu_utilization_procfs_system',
            metrics={'time': int, 'value': int, 'detail_name': str},
            sampling_rate=sampling_rate,
            unit='Ratio',
            current_dir=os.path.dirname(os.path.abspath(__file__)),
            skip_check = skip_check,
            folder=folder,
        )
        # The binary reports the raw delta in ticks of every /proc/stat field. From these we derive two metrics:
        # - cpu_utilization_procfs_system: the cumulative utilization of the system with the single detail_name [SYSTEM]
        # - cpu_stats_procfs_system: the share of the total time for every field (user, nice, system, idle, iowait, irq, softirq)
        self._sub_metrics_name = ['cpu_utilization_procfs_system', 'cpu_stats_procfs_system']

    def _parse_metrics(self, df):
        df_utilization = calculate_cpu_utilization(df)
        df_utilization['detail_name'] = '[SYSTEM]'
        df_utilization['unit'] = self._unit
        df_utilization['metric'] = self._sub_metrics_name[0]

        df_stats = calculate_cpu_stats(df)
        df_stats['unit'] = self._unit
        df_stats['metric'] = self._sub_metrics_name[1]

        return [df_utilization, df_stats]
