# cpu_frequency_perf_msr_component

Reports CPU frequencies in Hz.

| detail_name | Source | Semantics | Enabled |
|---|---|---|---|
| `Core_<cpu_id>` | perf `msr` PMU: `aperf` / `mperf` × `base_ghz` | Average over the sampling interval (busy time only) | Always |
| `Uncore_Package_<id>[_Die_<id>]` | `MSR_UNCORE_PERF_STATUS` (0x621) via `/dev/cpu/*/msr`, ratio × 100 MHz | Instantaneous snapshot at read time | `uncore: true` (binary switch `-u`) |

- Set `base_ghz` to the nominal (non-turbo) base clock of your CPU.
- The `msr` PMU counters are free running: they work on Intel and AMD and do not occupy
  general purpose PMU counters. No `msr` kernel module needed for the core frequencies.
- `aperf` and `mperf` are opened as one perf event group and read together, so the kernel reads both
  MSRs back to back on the target CPU. Reading them separately (e.g. two `pread()` calls on
  `/dev/cpu/*/msr`) offsets the two windows by microseconds, which on mostly idle cores yields values
  above the maximum clock.
- Core values of mostly idle cores still dip below the real clock: the average only covers the few
  microseconds the core is busy, which are dominated by wake-ups from idle states.

## Uncore

- Intel only (Haswell and newer). Needs the `msr` kernel module (`sudo modprobe msr`).
  The provider check fails if `uncore: true` is set on an unsupported CPU.
- The MSR is read on the first CPU of each package / die (CPU 0 for package 0).
- The value is the uncore clock *while the uncore is awake*. Reading the MSR runs on a CPU of that package
  and thus wakes it, so time the uncore spends clock gated in package C-states is not visible.
  On a mostly idle machine the value therefore shows the clock the uncore runs at when woken, not an average.
- Uncore PMU clockticks are deliberately not used: on Coffee Lake client the fixed counter behind
  `uncore_cbox_0/clockticks` does not count uncore clock cycles (it drops under full core load).

```yaml
cpu_frequency_perf_msr_component:
  sampling_rate: 99
  base_ghz: 2.4
  uncore: true
```

## Requirements

- Bare metal. VMs usually expose neither the `msr` PMU nor the MSRs.
- The binary is installed setuid root. Without it the core frequencies need `CAP_PERFMON` or
  `/proc/sys/kernel/perf_event_paranoid <= 0`, and uncore reporting does not work.
