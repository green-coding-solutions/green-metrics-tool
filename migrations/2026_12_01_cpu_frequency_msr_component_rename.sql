-- The metric provider cpu.frequency.msr.core was renamed to cpu.frequency.msr.component.
-- The metric name changed from cpu_frequency_msr_core to cpu_frequency_msr_component and the detail_name
-- changed from the bare cpu id (e.g. '3') to 'Core_<cpu_id>' (e.g. 'Core_3'), as the provider can now also
-- report 'Uncore_Package_<package_id>' rows. The cpu id itself is unchanged.
-- Already prefixed detail_names are left untouched, so the migration is safe to run twice.

UPDATE measurement_metrics
SET
    metric = 'cpu_frequency_msr_component',
    detail_name = CASE WHEN detail_name LIKE 'Core\_%' THEN detail_name ELSE 'Core_' || detail_name END
WHERE metric = 'cpu_frequency_msr_core';

UPDATE phase_stats
SET
    metric = 'cpu_frequency_msr_component',
    detail_name = CASE WHEN detail_name LIKE 'Core\_%' THEN detail_name ELSE 'Core_' || detail_name END
WHERE metric = 'cpu_frequency_msr_core';
 