# Metric Providers Agent Guide

This directory contains measurement providers that collect raw metrics for ScenarioRunner.

## Layout

Most providers follow this pattern:

- a source file or script that captures raw metrics
- a `Makefile` if compilation is required
- a `provider.py` that subclasses `BaseMetricProvider` or a specialized provider base

Representative shared files:

- `base.py`
  - Provider lifecycle, health checks, process control, CSV loading, sampling-rate validation, and dataframe validation
- `container.py`, `cgroup.py`
  - Specialized provider bases for container and cgroup providers

## Working rules

- Keep provider contracts compatible with `BaseMetricProvider`: timestamps must be monotonic, values must parse cleanly, and per-series timestamps must be unique.
- `provider.py` is the ingestion boundary. Raw scripts or binaries should emit predictable output that the provider can validate.
- If you add a provider, also check config wiring in `config.yml.example` and any tests or fixtures that enumerate providers.
- Many providers are platform-specific. Preserve existing Linux vs macOS assumptions and skip checks unless you are intentionally broadening support.
- Avoid touching large embedded model or data assets in the XGBoost PSU subtree unless the task is specifically about that model.
- Providers are started directly by `base.py::start_profiling` without a shell, so that `stop_profiling` waits for the provider itself.
  `_add_extra_switches(cmd)` receives and returns a list: one element per switch and per value, no quoting. Do not override
  `start_profiling` just to add switches.
- Wrapper scripts that end in one long running command should `exec` it, otherwise GMT only waits for the shell (see `tcpdump.sh`).
  The script name is then gone from the process list, so also pass `parallel_provider_pattern` matching the exec'd command to
  `BaseMetricProvider`. Otherwise the check for an already running instance never finds it.
- Output contract for C providers: fully buffer stdout (`setvbuf(stdout, buf, _IOFBF, 64 KiB)`) and `fflush(stdout)` once at the
  end of each sample, so a sample is written in one `write()`. Do not use `_IONBF` or `stdbuf -o0` (one syscall per line,
  and `stdbuf` has no effect under sudo / on setuid binaries).
- Never `fflush()` (or do any stdio) inside a signal handler: not async-signal-safe and it would write incomplete samples.
  If graceful shutdown is wanted, only set a `volatile sig_atomic_t` flag and let the loop finish the sample (see lmsensors).
- Keep the trailing-incomplete-line strip in `base.py::_read_metrics`: SIGKILL, or SIGTERM arriving mid-`write()` at a
  page boundary, can still leave a cut-off line, and a truncated number can parse as a valid but wrong value.
