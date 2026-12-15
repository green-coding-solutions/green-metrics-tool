-- The metric provider cpu.frequency.perf.component was renamed to cpu.frequency.perf.msr.component,
-- as it reads the core frequency via the perf msr PMU and the uncore frequency via MSR_UNCORE_PERF_STATUS.
-- The metric name changed from cpu_frequency_perf_component to cpu_frequency_perf_msr_component. detail_names are unchanged.
-- Safe to run twice.

UPDATE measurement_metrics
SET metric = 'cpu_frequency_perf_msr_component'
WHERE metric = 'cpu_frequency_perf_component';

UPDATE phase_stats
SET metric = 'cpu_frequency_perf_msr_component'
WHERE metric = 'cpu_frequency_perf_component';
