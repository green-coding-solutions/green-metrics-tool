import io
import os
import platform
import re
import shutil
import subprocess
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

from lib import system_checks

Partition = namedtuple('Partition', ['device', 'mountpoint', 'fstype', 'opts'])

def _patch(monkeypatch, tmp_root, partitions):
    # get_filesystem_type() resolves the path. On macOS /var and /tmp are symlinks to /private/..., so the mountpoints must be resolved too
    partitions = [partition._replace(mountpoint=str(Path(partition.mountpoint).resolve())) for partition in partitions]
    monkeypatch.setattr(system_checks.host_platform, 'is_windows', lambda: False)
    monkeypatch.setattr(system_checks.host_platform, 'get_repo_tmp_root', lambda: Path(tmp_root))
    monkeypatch.setattr(system_checks.psutil, 'disk_partitions', lambda all=False: partitions) # pylint: disable=redefined-builtin

def test_repo_tmp_folder_on_tmpfs_fails(monkeypatch):
    _patch(monkeypatch, '/var/tmp', [
        Partition('/dev/sda1', '/', 'ext4', 'rw'),
        Partition('tmpfs', '/var/tmp', 'tmpfs', 'rw'),
    ])
    assert system_checks.check_repo_tmp_folder_not_tmpfs() == '/var/tmp is on tmpfs'

def test_repo_tmp_folder_on_disk_passes(monkeypatch):
    # /tmp is a tmpfs, which is fine. Only /var/tmp matters
    _patch(monkeypatch, '/var/tmp', [
        Partition('/dev/sda1', '/', 'ext4', 'rw'),
        Partition('tmpfs', '/tmp', 'tmpfs', 'rw'),
    ])
    assert system_checks.check_repo_tmp_folder_not_tmpfs() is True

def test_repo_tmp_folder_uses_most_specific_mount(monkeypatch):
    # A disk mounted inside a tmpfs must win over the tmpfs it is mounted in
    _patch(monkeypatch, '/tmp/disk/gmt', [
        Partition('/dev/sda1', '/', 'ext4', 'rw'),
        Partition('tmpfs', '/tmp', 'tmpfs', 'rw'),
        Partition('/dev/sdb1', '/tmp/disk', 'xfs', 'rw'),
    ])
    assert system_checks.check_repo_tmp_folder_not_tmpfs() is True

def test_repo_tmp_folder_prefix_is_not_a_mount_match(monkeypatch):
    # /tmpfoo is not inside /tmp although the string starts with it
    _patch(monkeypatch, '/tmpfoo', [
        Partition('/dev/sda1', '/', 'ext4', 'rw'),
        Partition('tmpfs', '/tmp', 'tmpfs', 'rw'),
    ])
    assert system_checks.check_repo_tmp_folder_not_tmpfs() is True

def _patch_taint(monkeypatch, taint):
    monkeypatch.setattr(system_checks.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(system_checks, '_read_kernel_taint', lambda: taint)

def test_kernel_tainted_ignores_module_flags(monkeypatch):
    # P + O + E (e.g. NVIDIA driver) = 1 + 4096 + 8192
    _patch_taint(monkeypatch, 12289)
    assert system_checks.check_kernel_tainted() is True

def test_kernel_tainted_ignores_boot_static_flags(monkeypatch):
    # P/O/E modules + C (staging, 1024) + I (firmware workaround, 2048) + X (distro, 65536) + T (randstruct, 131072) + unknown bit 25
    _patch_taint(monkeypatch, 12289 + 1024 + 2048 + 65536 + 131072 + (1 << 25))
    assert system_checks.check_kernel_tainted() is True

def test_kernel_tainted_reports_live_patch_and_kunit(monkeypatch):
    # K (live patch, 32768) and N (KUnit, 262144) on top of the module flags
    _patch_taint(monkeypatch, 12289 + 32768 + 262144)
    assert system_checks.check_kernel_tainted() == 'tainted=294912, flags=KN'

def test_kernel_tainted_reports_only_relevant_flags(monkeypatch):
    # I (firmware workaround) is dropped, W (512) and L (16384) are reported
    _patch_taint(monkeypatch, 2048 + 512 + 16384)
    assert system_checks.check_kernel_tainted() == 'tainted=16896, flags=WL'

def test_kernel_tainted_reports_msr_write(monkeypatch):
    # S (bit 2) on top of the module flags
    _patch_taint(monkeypatch, 12289 + 4)
    assert system_checks.check_kernel_tainted() == 'tainted=4, flags=S'

def test_kernel_tainted_unreadable_is_skipped(monkeypatch):
    _patch_taint(monkeypatch, None)
    assert system_checks.check_kernel_tainted() is None

def test_kernel_taint_unknown_bit_is_formatted():
    assert system_checks._format_kernel_taint((1 << 25) | 4) == 'tainted=33554436, flags=S[bit 25]' # pylint: disable=protected-access

def test_system_check_end_reports_kernel_taint(monkeypatch):
    _patch_taint(monkeypatch, 4)
    monkeypatch.setattr(system_checks, 'end_checks', tuple(c for c in system_checks.end_checks if c[0] is system_checks.check_kernel_tainted))

    warnings = system_checks.system_check(mode='end')
    assert len(warnings) == 1
    assert warnings[0].endswith('(Value: tainted=4, flags=S)')

def _patch_snap(monkeypatch, returncode, output, installed=True):
    # Replace the module references inside system_checks only, instead of patching attributes on the shared
    # subprocess / shutil / platform modules. Those patches would be process wide and the conftest autouse fixture
    # shares this monkeypatch, so they would still be active when Tests.reset_db() runs psql in teardown
    monkeypatch.setattr(system_checks, 'platform', SimpleNamespace(**{**vars(platform), 'system': lambda: 'Linux'}))
    monkeypatch.setattr(system_checks, 'shutil', SimpleNamespace(**{**vars(shutil), 'which': lambda _: '/usr/bin/snap' if installed else None}))
    monkeypatch.setattr(system_checks, 'subprocess', SimpleNamespace(**{**vars(subprocess), 'run': lambda *_, **__: subprocess.CompletedProcess([], returncode, stdout=output)}))

def test_snap_not_installed_passes(monkeypatch):
    _patch_snap(monkeypatch, 0, '', installed=False)
    assert system_checks.check_snap_refresh_held() is True

def test_snap_refresh_held_forever_passes(monkeypatch):
    _patch_snap(monkeypatch, 0, 'forever\n')
    assert system_checks.check_snap_refresh_held() is True

def test_snap_refresh_hold_unset_warns(monkeypatch):
    _patch_snap(monkeypatch, 1, 'error: snap "core" has no "refresh.hold" configuration option\n')
    assert system_checks.check_snap_refresh_held() == 'refresh.hold=unset'

def test_snap_refresh_hold_temporary_warns(monkeypatch):
    _patch_snap(monkeypatch, 0, '2026-12-31T00:00:00Z\n')
    assert system_checks.check_snap_refresh_held() == 'refresh.hold=2026-12-31T00:00:00Z'

def test_snapd_not_running_passes(monkeypatch):
    _patch_snap(monkeypatch, 1, 'error: cannot communicate with server: Get "http://localhost/v2/snaps/system/conf": dial unix /run/snapd.socket: connect: no such file or directory\n')
    assert system_checks.check_snap_refresh_held() is True

def test_snap_unknown_error_is_skipped(monkeypatch):
    _patch_snap(monkeypatch, 1, 'error: something unexpected\n')
    assert system_checks.check_snap_refresh_held() is None

PROC_INTERRUPTS_CLEAN = """            CPU0       CPU1
   0:         36          0   IO-APIC   2-edge      timer
 NMI:          0          0   Non-maskable interrupts
 LOC:     123456     654321   Local timer interrupts
 IWI:         17          4   IRQ work interrupts
 TRM:          0          0   Thermal event interrupts
 MCP:         12         12   Machine check polls
 ERR:          0
 MIS:          0
"""

def _patch_interrupts(monkeypatch, tmp_path, content):
    path = tmp_path / 'interrupts'
    path.write_text(content, encoding='utf-8')
    monkeypatch.setattr(system_checks.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(system_checks, 'PROC_INTERRUPTS_PATH', str(path))

def test_read_interrupt_counts_sums_cpus_and_single_column_rows(monkeypatch, tmp_path):
    _patch_interrupts(monkeypatch, tmp_path, PROC_INTERRUPTS_CLEAN.replace(' MIS:          0', ' MIS:          3'))
    counts = system_checks._read_interrupt_counts() # pylint: disable=protected-access
    assert counts['LOC'] == 777777
    assert counts['TRM'] == 0
    assert counts['0'] == 36
    assert counts['MIS'] == 3

def test_noise_interrupts_clean_passes(monkeypatch, tmp_path):
    # LOC, IWI and MCP fire routinely and must not trigger the check
    _patch_interrupts(monkeypatch, tmp_path, PROC_INTERRUPTS_CLEAN)
    assert system_checks.check_noise_interrupts() is True

def test_noise_interrupts_missing_rows_count_as_zero(monkeypatch, tmp_path):
    # Newer kernels hide rows that never fired (e.g. MCE, SPU) or do not apply (DFR on Intel)
    _patch_interrupts(monkeypatch, tmp_path, '            CPU0\n LOC:     100   Local timer interrupts\n')
    assert system_checks.check_noise_interrupts() is True

def test_noise_interrupts_fired_warns_with_values(monkeypatch, tmp_path):
    content = PROC_INTERRUPTS_CLEAN.replace(' TRM:          0          0', ' TRM:          2          5') + ' MCE:          0          1   Machine check exceptions\n'
    _patch_interrupts(monkeypatch, tmp_path, content)
    assert system_checks.check_noise_interrupts() == 'TRM=7, MCE=1'

def test_noise_interrupts_err_below_tolerance_passes(monkeypatch, tmp_path):
    _patch_interrupts(monkeypatch, tmp_path, PROC_INTERRUPTS_CLEAN.replace(' ERR:          0', ' ERR:          9'))
    assert system_checks.check_noise_interrupts() is True

def test_noise_interrupts_err_above_tolerance_warns(monkeypatch, tmp_path):
    _patch_interrupts(monkeypatch, tmp_path, PROC_INTERRUPTS_CLEAN.replace(' ERR:          0', ' ERR:         10'))
    assert system_checks.check_noise_interrupts() == 'ERR=10 (max 9)'

def test_noise_interrupts_spu_below_tolerance_passes(monkeypatch, tmp_path):
    _patch_interrupts(monkeypatch, tmp_path, PROC_INTERRUPTS_CLEAN + ' SPU:          4          5   Spurious interrupts\n')
    assert system_checks.check_noise_interrupts() is True

def test_noise_interrupts_new_rows_warn(monkeypatch, tmp_path):
    # ARM64 spells the error row 'Err', which must be matched in addition to the x86 'ERR'
    content = PROC_INTERRUPTS_CLEAN + ' RTR:          6          4   APIC ICR read retries\nErr:          2\n'
    _patch_interrupts(monkeypatch, tmp_path, content)
    assert system_checks.check_noise_interrupts() == 'Err=2, RTR=10 (max 9)'

def test_noise_interrupts_rtr_below_tolerance_passes(monkeypatch, tmp_path):
    _patch_interrupts(monkeypatch, tmp_path, PROC_INTERRUPTS_CLEAN + ' RTR:          3          0   APIC ICR read retries\n')
    assert system_checks.check_noise_interrupts() is True

def _write_edac_counters(tmp_path, controllers):
    for name, counters in controllers.items():
        mc_dir = tmp_path / name
        mc_dir.mkdir(parents=True)
        for counter_name, value in counters.items():
            (mc_dir / counter_name).write_text(f"{value}\n", encoding='utf-8')

def _patch_edac_sysfs(monkeypatch, tmp_path):
    monkeypatch.setattr(system_checks.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(system_checks, 'EDAC_MC_SYSFS_PATH', str(tmp_path))

def test_edac_missing_is_skipped(monkeypatch, tmp_path):
    # No EDAC driver loaded (no ECC RAM, VM, consumer board) -> nothing to check
    _patch_edac_sysfs(monkeypatch, tmp_path / 'does_not_exist')
    assert system_checks.check_edac_errors() is None

def test_edac_clean_passes(monkeypatch, tmp_path):
    _write_edac_counters(tmp_path, {'mc0': {'ue_count': 0, 'ce_count': 0}, 'mc1': {'ue_count': 0, 'ce_count': 0}})
    _patch_edac_sysfs(monkeypatch, tmp_path)
    assert system_checks.check_edac_errors() is True

def test_edac_errors_warn_with_values(monkeypatch, tmp_path):
    _write_edac_counters(tmp_path, {'mc0': {'ue_count': 0, 'ce_count': 3}, 'mc1': {'ue_count': 1, 'ce_count': 0}})
    _patch_edac_sysfs(monkeypatch, tmp_path)
    assert system_checks.check_edac_errors() == 'mc0/ce_count=3, mc1/ue_count=1'

def test_edac_unreadable_warns(monkeypatch, tmp_path):
    _write_edac_counters(tmp_path, {'mc0': {'ue_count': 'garbage'}})
    _patch_edac_sysfs(monkeypatch, tmp_path)
    assert system_checks.check_edac_errors() == f"EDAC counters not readable in {tmp_path}"

def _write_throttle_counters(tmp_path, counter_name, values):
    for cpu, value in enumerate(values):
        counter_dir = tmp_path / f"cpu{cpu}" / 'thermal_throttle'
        counter_dir.mkdir(parents=True)
        (counter_dir / counter_name).write_text(f"{value}\n", encoding='utf-8')

def _patch_cpu_sysfs(monkeypatch, tmp_path):
    monkeypatch.setattr(system_checks.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(system_checks, 'CPU_SYSFS_PATH', str(tmp_path))

def test_package_throttle_count_zero_passes(monkeypatch, tmp_path):
    _write_throttle_counters(tmp_path, 'package_throttle_count', [0, 0])
    _patch_cpu_sysfs(monkeypatch, tmp_path)
    assert system_checks.check_package_throttle_count() is True

def test_package_throttle_count_non_zero_warns(monkeypatch, tmp_path):
    _write_throttle_counters(tmp_path, 'package_throttle_count', [0, 3, 1])
    _patch_cpu_sysfs(monkeypatch, tmp_path)
    assert system_checks.check_package_throttle_count() == 'package_throttle_count non-zero on 2/3 CPUs (max=3)'

def test_package_power_limit_count_missing_warns(monkeypatch, tmp_path):
    # Without int_pln_enable the kernel does not create package_power_limit_count
    _write_throttle_counters(tmp_path, 'package_throttle_count', [0, 0])
    _patch_cpu_sysfs(monkeypatch, tmp_path)
    assert system_checks.check_package_power_limit_count() == 'package_power_limit_count not present'

def test_package_power_limit_count_non_zero_warns(monkeypatch, tmp_path):
    _write_throttle_counters(tmp_path, 'package_power_limit_count', [4, 4])
    _patch_cpu_sysfs(monkeypatch, tmp_path)
    assert system_checks.check_package_power_limit_count() == 'package_power_limit_count non-zero on 2/2 CPUs (max=4)'

def test_interrupt_and_throttle_checks_not_implemented_on_macos(monkeypatch):
    monkeypatch.setattr(system_checks.platform, 'system', lambda: 'Darwin')
    assert system_checks.check_noise_interrupts() == system_checks.NOT_IMPLEMENTED
    assert system_checks.check_edac_errors() == system_checks.NOT_IMPLEMENTED
    assert system_checks.check_package_throttle_count() == system_checks.NOT_IMPLEMENTED
    assert system_checks.check_package_power_limit_count() == system_checks.NOT_IMPLEMENTED

def test_noise_interrupts_unreadable_warns(monkeypatch, tmp_path):
    # An unreadable file must not be reported as OK (None would be printed as OK by system_check())
    monkeypatch.setattr(system_checks.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(system_checks, 'PROC_INTERRUPTS_PATH', str(tmp_path / 'missing'))
    assert system_checks.check_noise_interrupts() == f"{tmp_path / 'missing'} not readable (FileNotFoundError)"

def test_package_throttle_count_no_successful_read_warns(monkeypatch, tmp_path):
    # Files exist but none can be parsed - must not be reported as OK
    _write_throttle_counters(tmp_path, 'package_throttle_count', ['garbage', ''])
    _patch_cpu_sysfs(monkeypatch, tmp_path)
    assert system_checks.check_package_throttle_count() == 'package_throttle_count not readable on any CPU'

def test_package_throttle_count_partial_read_still_checks_rest(monkeypatch, tmp_path):
    _write_throttle_counters(tmp_path, 'package_throttle_count', ['garbage', 0])
    _patch_cpu_sysfs(monkeypatch, tmp_path)
    assert system_checks.check_package_throttle_count() is True

def _patch_display(monkeypatch, display_config, xdpyinfo_result=None, installed=True):
    # xdpyinfo_result is (returncode, stdout, stderr)
    calls = []
    def fake_run(*_, env=None, **__):
        calls.append(env)
        returncode, stdout, stderr = xdpyinfo_result
        return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)
    monkeypatch.setattr(system_checks, 'platform', SimpleNamespace(**{**vars(platform), 'system': lambda: 'Linux'}))
    monkeypatch.setattr(system_checks, 'shutil', SimpleNamespace(**{**vars(shutil), 'which': lambda _: '/usr/bin/xdpyinfo' if installed else None}))
    monkeypatch.setattr(system_checks, 'subprocess', SimpleNamespace(**{**vars(subprocess), 'run': fake_run}))
    monkeypatch.setattr(system_checks, 'GlobalConfig', lambda: SimpleNamespace(config={'machine': {'display': display_config}}))
    return calls

def _xdpyinfo(default_screen, screens):
    # Shortened xdpyinfo output. screens is a list of resolutions, index = screen number
    output = f"name of display:    :0.{default_screen}\nversion number:    11.0\ndefault screen number:    {default_screen}\nnumber of screens:    {len(screens)}\n"
    for number, resolution in enumerate(screens):
        output += f"\nscreen #{number}:\n  dimensions:    {resolution} pixels (270x203 millimeters)\n  resolution:    96x96 dots per inch\n  depth of root window:    24 planes\n"
    return output

def test_display_not_configured(monkeypatch):
    _patch_display(monkeypatch, None)
    assert system_checks.check_display() == system_checks.NOT_CONFIGURED

def test_display_matches_passes(monkeypatch):
    calls = _patch_display(monkeypatch, {'name': ':0.0', 'screens': {0: '1024x768'}}, (0, _xdpyinfo(0, ['1024x768']), ''))
    assert system_checks.check_display() is True
    assert calls[0]['DISPLAY'] == ':0.0'

def test_display_without_screen_number_expects_screen_0(monkeypatch):
    _patch_display(monkeypatch, {'name': ':0', 'screens': {0: '1024x768'}}, (0, _xdpyinfo(0, ['1024x768']), ''))
    assert system_checks.check_display() is True

def test_display_multiple_screens_passes(monkeypatch):
    _patch_display(monkeypatch, {'name': ':0.1', 'screens': {0: '1024x768', '1': '1920x1080'}}, (0, _xdpyinfo(1, ['1024x768', '1920x1080']), ''))
    assert system_checks.check_display() is True

def test_display_wrong_default_screen_fails(monkeypatch):
    _patch_display(monkeypatch, {'name': ':0.1', 'screens': {0: '1024x768', 1: '1920x1080'}}, (0, _xdpyinfo(0, ['1024x768', '1920x1080']), ''))
    assert system_checks.check_display() == 'default screen=0 (expected 1)'

def test_display_changed_resolution_fails(monkeypatch):
    _patch_display(monkeypatch, {'name': ':0.0', 'screens': {0: '1920x1080'}}, (0, _xdpyinfo(0, ['1024x768']), ''))
    assert system_checks.check_display() == 'screen 0=1024x768 (expected 1920x1080)'

def test_display_missing_screen_fails(monkeypatch):
    _patch_display(monkeypatch, {'name': ':0.0', 'screens': {0: '1024x768', 1: '1920x1080'}}, (0, _xdpyinfo(0, ['1024x768']), ''))
    assert system_checks.check_display() == 'screen 1 missing'

def test_display_unknown_screen_fails(monkeypatch):
    _patch_display(monkeypatch, {'name': ':0.0', 'screens': {0: '1024x768'}}, (0, _xdpyinfo(0, ['1024x768', '1920x1080']), ''))
    assert system_checks.check_display() == 'unknown screen 1=1920x1080'

def test_display_not_available_fails(monkeypatch):
    # e.g. automatic login failed after reboot and only the display manager login screen owns the X server
    _patch_display(monkeypatch, {'name': ':0.0', 'screens': {0: '1024x768'}}, (1, '', 'xdpyinfo:  unable to open display ":0.0".'))
    assert system_checks.check_display() == ':0.0 not available (xdpyinfo:  unable to open display ":0.0".)'

def test_display_invalid_name_fails(monkeypatch):
    _patch_display(monkeypatch, {'name': '0', 'screens': {0: '1024x768'}})
    assert system_checks.check_display() == "invalid machine.display.name '0' (expected e.g. ':0.0')"

def test_display_xdpyinfo_missing_fails(monkeypatch):
    _patch_display(monkeypatch, {'name': ':0.0', 'screens': {0: '1024x768'}}, installed=False)
    assert system_checks.check_display() == 'xdpyinfo not installed (package x11-utils)'

def test_display_check_runs_at_end():
    assert system_checks.check_display in [check[0] for check in system_checks.end_checks]

def _patch_proc_net_unix(monkeypatch, display_config, socket_paths, unreadable_dirs=(), real_dirs=()):
    # Writes a fake /proc/net/unix with one bound socket per path (None = unnamed socket).
    # socket_paths=None makes /proc/net/unix unreadable. Files below unreadable_dirs raise PermissionError on stat.
    # stat only touches the real filesystem below real_dirs (temporary dirs of a test). All other paths are synthetic
    # and do not exist, so the result does not depend on the host (e.g. a real but unreadable /run/user/1000)
    lines = ['Num       RefCount Protocol Flags    Type St Inode Path']
    for inode, path in enumerate(socket_paths or []):
        lines.append(f"0000000000000000: 00000002 00000000 00010000 0001 01 {inode}{' ' + path if path else ''}")
    real_open = open
    def fake_open(file, *args, **kwargs):
        if file == '/proc/net/unix':
            if socket_paths is None:
                raise PermissionError(13, 'Permission denied', file)
            return io.StringIO('\n'.join(lines) + '\n')
        return real_open(file, *args, **kwargs)
    def fake_stat(path, *args, **kwargs):
        if any(str(path).startswith(f"{directory}/") for directory in unreadable_dirs):
            raise PermissionError(13, 'Permission denied', path)
        if any(str(path).startswith(f"{directory}/") for directory in real_dirs):
            return os.stat(path, *args, **kwargs)
        raise FileNotFoundError(2, 'No such file or directory', path)
    monkeypatch.setattr(system_checks, 'os', SimpleNamespace(**{**vars(os), 'stat': fake_stat}))
    monkeypatch.setattr(system_checks, 'open', fake_open, raising=False)
    _patch_display(monkeypatch, display_config, installed=False) # display: false must not need xdpyinfo

def test_display_false_no_display_passes(monkeypatch):
    _patch_proc_net_unix(monkeypatch, False, [None, '/var/run/docker.sock', '/run/user/1000/bus'])
    assert system_checks.check_display() is True

def test_display_false_x11_running_fails(monkeypatch):
    _patch_proc_net_unix(monkeypatch, False, ['@/tmp/.X11-unix/X0', '/tmp/.X11-unix/X0', '/tmp/.X11-unix/X0'])
    assert system_checks.check_display() == 'display available: X11 :0'

def test_display_false_wayland_running_fails(monkeypatch):
    _patch_proc_net_unix(monkeypatch, False, ['/run/user/1000/wayland-0', '/tmp/.X11-unix/X1'])
    assert system_checks.check_display() == 'display available: Wayland /run/user/1000/wayland-0, X11 :1'

def test_display_false_custom_named_wayland_running_fails(monkeypatch, tmp_path):
    # Wayland sockets can have any name. libwayland always creates '<socket>.lock' next to the socket
    (tmp_path / 'benchmark-display.lock').touch()
    _patch_proc_net_unix(monkeypatch, False, [str(tmp_path / 'benchmark-display'), str(tmp_path / 'bus')], real_dirs=[tmp_path])
    assert system_checks.check_display() == f"display available: Wayland {tmp_path / 'benchmark-display'}"

def test_display_false_ignores_wayland_lock_files(monkeypatch):
    _patch_proc_net_unix(monkeypatch, False, ['/run/user/1000/wayland-0.lock', '/tmp/.X11-unix/X0-lock'])
    assert system_checks.check_display() is True

def test_display_false_socket_path_with_spaces(monkeypatch, tmp_path):
    socket_dir = tmp_path / 'my compositor'
    socket_dir.mkdir()
    (socket_dir / 'benchmark display.lock').touch()
    _patch_proc_net_unix(monkeypatch, False, [str(socket_dir / 'benchmark display')], real_dirs=[tmp_path])
    assert system_checks.check_display() == f"display available: Wayland {socket_dir / 'benchmark display'}"

def test_display_false_proc_net_unix_unreadable_fails(monkeypatch):
    _patch_proc_net_unix(monkeypatch, False, None)
    assert system_checks.check_display() == "/proc/net/unix not readable ([Errno 13] Permission denied: '/proc/net/unix')"

def test_display_false_unreadable_user_runtime_dir_fails(monkeypatch):
    # Another user's session: its sockets are listed, but the 0700 runtime dir hides a possible Wayland lock file
    _patch_proc_net_unix(monkeypatch, False, ['/run/user/1001/bus', '/run/user/1001/pulse/native', '/run/user/1002/bus'], unreadable_dirs=['/run/user/1001', '/run/user/1002'])
    assert system_checks.check_display() == 'sockets in /run/user/1001, /run/user/1002 cannot be checked for a Wayland display (permission denied)'

def test_display_false_unreadable_dir_outside_run_user_passes(monkeypatch):
    _patch_proc_net_unix(monkeypatch, False, ['/run/containerd/containerd.sock'], unreadable_dirs=['/run/containerd'])
    assert system_checks.check_display() is True

def test_display_false_reports_display_and_unreadable_user_runtime_dir(monkeypatch):
    _patch_proc_net_unix(monkeypatch, False, ['@/tmp/.X11-unix/X0', '/run/user/1001/bus'], unreadable_dirs=['/run/user/1001'])
    assert system_checks.check_display() == 'display available: X11 :0, sockets in /run/user/1001 cannot be checked for a Wayland display (permission denied)'

def _patch_monitors(monkeypatch, tmp_path, monitors_config, connectors):
    # connectors maps sysfs entry name -> status (None = entry without status file, e.g. the GPU itself)
    drm_dir = tmp_path / 'drm'
    drm_dir.mkdir()
    for name, status in connectors.items():
        (drm_dir / name).mkdir()
        if status is not None:
            (drm_dir / name / 'status').write_text(f"{status}\n", encoding='utf-8')
    real_join = os.path.join
    fake_os_path = SimpleNamespace(**{**vars(os.path),
        'isdir': lambda p: os.path.isdir(drm_dir if p == '/sys/class/drm' else p),
        'join': lambda a, *p: real_join(drm_dir if a == '/sys/class/drm' else a, *p),
    })
    fake_os = SimpleNamespace(**{**vars(os), 'path': fake_os_path,
        'listdir': lambda p: os.listdir(drm_dir if p == '/sys/class/drm' else p)})
    monkeypatch.setattr(system_checks, 'os', fake_os)
    monkeypatch.setattr(system_checks, 'platform', SimpleNamespace(**{**vars(platform), 'system': lambda: 'Linux'}))
    monkeypatch.setattr(system_checks, 'GlobalConfig', lambda: SimpleNamespace(config={'machine': {'monitors': monitors_config}}))

def test_monitors_not_configured(monkeypatch, tmp_path):
    _patch_monitors(monkeypatch, tmp_path, None, {'card1-HDMI-A-1': 'connected'})
    assert system_checks.check_monitors() == system_checks.NOT_CONFIGURED

def test_monitors_false_none_connected_passes(monkeypatch, tmp_path):
    _patch_monitors(monkeypatch, tmp_path, False, {'card1': None, 'card1-HDMI-A-1': 'disconnected', 'card1-DP-1': 'disconnected'})
    assert system_checks.check_monitors() is True

def test_monitors_false_unknown_status_fails(monkeypatch, tmp_path):
    # unknown means the driver cannot detect the state, so a monitor could be connected
    _patch_monitors(monkeypatch, tmp_path, False, {'card1-HDMI-A-1': 'disconnected', 'card1-DP-1': 'unknown', 'card1-DP-2': ''})
    assert system_checks.check_monitors() == 'card1-DP-1 status unknown, card1-DP-2 status empty'

def test_monitors_list_unknown_status_fails(monkeypatch, tmp_path):
    _patch_monitors(monkeypatch, tmp_path, ['card1-HDMI-A-1', 'card1-DP-1'], {'card1-HDMI-A-1': 'connected', 'card1-DP-1': 'unknown'})
    assert system_checks.check_monitors() == 'card1-DP-1 status unknown'

def test_monitors_unreadable_status_fails(monkeypatch, tmp_path):
    # A connector entry without status file stands in for any OSError on reading it
    _patch_monitors(monkeypatch, tmp_path, False, {'card1-HDMI-A-1': None})
    assert system_checks.check_monitors().startswith('card1-HDMI-A-1 status not readable ([Errno 2] No such file or directory')

def test_monitors_unreadable_drm_dir_fails(monkeypatch, tmp_path):
    _patch_monitors(monkeypatch, tmp_path, False, {})
    def raise_permission_error(_):
        raise PermissionError(13, 'Permission denied', '/sys/class/drm')
    monkeypatch.setattr(system_checks.os, 'listdir', raise_permission_error)
    assert system_checks.check_monitors() == "/sys/class/drm not readable ([Errno 13] Permission denied: '/sys/class/drm')"

def test_monitors_false_without_drm_passes(monkeypatch, tmp_path):
    _patch_monitors(monkeypatch, tmp_path, False, {})
    assert system_checks.check_monitors() is True

def test_monitors_false_connected_fails(monkeypatch, tmp_path):
    _patch_monitors(monkeypatch, tmp_path, False, {'card1': None, 'card1-HDMI-A-1': 'connected', 'card1-DP-1': 'disconnected'})
    assert system_checks.check_monitors() == 'unexpected card1-HDMI-A-1 connected'

def test_monitors_list_matches_passes(monkeypatch, tmp_path):
    _patch_monitors(monkeypatch, tmp_path, ['card1-HDMI-A-1', 'card1-DP-1'], {'card1-HDMI-A-1': 'connected', 'card1-DP-1': 'connected', 'card1-DP-2': 'disconnected'})
    assert system_checks.check_monitors() is True

def test_monitors_list_mismatch_fails(monkeypatch, tmp_path):
    _patch_monitors(monkeypatch, tmp_path, ['card1-HDMI-A-1', 'card1-DP-1'], {'card1-HDMI-A-1': 'connected', 'card1-DP-1': 'disconnected', 'card1-DP-2': 'connected'})
    assert system_checks.check_monitors() == 'card1-DP-1 not connected, unexpected card1-DP-2 connected'

def test_monitors_check_runs_at_end():
    assert system_checks.check_monitors in [check[0] for check in system_checks.end_checks]

def _patch_login_sessions(monkeypatch, sessions, utmp=(), own_session='2', process_sessions=None, display_config=None,
                          own_uid=1000, own_pids=(4000, 3999, 1), dead_pids=(), loginctl_installed=True, loginctl_returncode=0):
    # sessions maps logind session id -> (Name, User (the uid), Class, Type, RemoteHost)
    # utmp is a list of (name, terminal, host, pid) as psutil.users() returns them
    # process_sessions maps pid -> logind session id read from /proc/<pid>/cgroup. own_session is the one of GMT
    process_sessions = {'self': own_session, **(process_sessions or {})}
    def fake_run(cmd, *_, **__):
        if cmd[:2] == ['loginctl', 'list-sessions']:
            stdout = ''.join(f"{session_id} {uid} {name} seat0 tty2\n" for session_id, (name, uid, *_) in sessions.items())
            return subprocess.CompletedProcess(cmd, loginctl_returncode, stdout=stdout, stderr='')
        if cmd[:2] == ['loginctl', 'show-session']:
            name, uid, session_class, session_type, remote_host = sessions[cmd[2]]
            return subprocess.CompletedProcess(cmd, 0, stdout=f"Name={name}\nUser={uid}\nClass={session_class}\nType={session_type}\nRemoteHost={remote_host}\n", stderr='')
        raise AssertionError(f"unexpected command {cmd}")
    real_open = open
    def fake_open(file, *args, **kwargs):
        if match := re.fullmatch(r'/proc/(.+)/cgroup', str(file)):
            if (session_id := process_sessions.get(match.group(1) if match.group(1) == 'self' else int(match.group(1)))) is None:
                return io.StringIO('0::/user.slice/user-1000.slice/user@1000.service/app.slice/green-coding-client.service\n')
            return io.StringIO(f"0::/user.slice/user-1000.slice/session-{session_id}.scope\n")
        return real_open(file, *args, **kwargs)
    monkeypatch.setattr(system_checks, 'open', fake_open, raising=False)
    monkeypatch.setattr(system_checks, 'platform', SimpleNamespace(**{**vars(platform), 'system': lambda: 'Linux'}))
    monkeypatch.setattr(system_checks, 'shutil', SimpleNamespace(**{**vars(shutil), 'which': lambda _: '/usr/bin/loginctl' if loginctl_installed else None}))
    monkeypatch.setattr(system_checks, 'subprocess', SimpleNamespace(**{**vars(subprocess), 'run': fake_run}))
    monkeypatch.setattr(system_checks, 'os', SimpleNamespace(**{**vars(os), 'getuid': lambda: own_uid, 'getpid': lambda: own_pids[0]}))
    monkeypatch.setattr(system_checks, 'psutil', SimpleNamespace(**{**vars(system_checks.psutil),
        'users': lambda: [SimpleNamespace(name=name, terminal=terminal, host=host, pid=pid) for name, terminal, host, pid in utmp],
        'Process': lambda: SimpleNamespace(parents=lambda: [SimpleNamespace(pid=pid) for pid in own_pids[1:]]),
        'pid_exists': lambda pid: pid not in dead_pids,
    }))
    monkeypatch.setattr(system_checks, 'GlobalConfig', lambda: SimpleNamespace(config={'machine': {'display': display_config}}))

def test_login_sessions_only_own_session_passes(monkeypatch):
    # GMT started from SSH session 2. Its utmp entry belongs to the sshd process GMT descends from
    _patch_login_sessions(monkeypatch, {'2': ('gmt', 1000, 'user', 'tty', '10.0.0.5'), '3': ('gmt', 1000, 'manager', 'unspecified', '')},
                          utmp=[('gmt', 'pts/0', '10.0.0.5', 3999)])
    assert system_checks.check_other_login_sessions() is True

def test_login_sessions_ignores_greeter_and_background(monkeypatch):
    _patch_login_sessions(monkeypatch, {'c1': ('gdm', 120, 'greeter', 'wayland', ''), '4': ('root', 0, 'background', 'unspecified', '')}, own_session=None)
    assert system_checks.check_other_login_sessions() is True

def test_login_sessions_second_session_of_gmt_user_fails(monkeypatch):
    _patch_login_sessions(monkeypatch, {'2': ('gmt', 1000, 'user', 'tty', '10.0.0.5'), '5': ('gmt', 1000, 'user', 'tty', '10.0.0.9')})
    assert system_checks.check_other_login_sessions() == 'gmt (session 5, tty from 10.0.0.9)'

def test_login_sessions_other_users_fail(monkeypatch):
    _patch_login_sessions(monkeypatch, {'2': ('gmt', 1000, 'user', 'tty', ''), '7': ('bob', 1001, 'user', 'tty', ''), '8': ('root', 0, 'user-early', 'unspecified', '')})
    assert system_checks.check_other_login_sessions() == 'bob (session 7, tty), root (session 8, unspecified)'

def test_login_sessions_cluster_client_without_session_fails_on_any_login(monkeypatch):
    # The cluster client runs as systemd user service and belongs to no session, so every login is an other one
    _patch_login_sessions(monkeypatch, {'2': ('gmt', 1000, 'user', 'tty', '')}, own_session=None)
    assert system_checks.check_other_login_sessions() == 'gmt (session 2, tty)'

def test_login_sessions_graphical_session_of_gmt_user_allowed_with_display(monkeypatch):
    sessions = {'2': ('gmt', 1000, 'user', 'wayland', ''), '3': ('gmt', 1000, 'user', 'x11', ''), '4': ('bob', 1001, 'user', 'x11', '')}
    _patch_login_sessions(monkeypatch, sessions, own_session=None, display_config={'name': ':0.0', 'screens': {0: '1024x768'}})
    assert system_checks.check_other_login_sessions() == 'bob (session 4, x11)'

def test_login_sessions_graphical_session_of_gmt_user_fails_without_display(monkeypatch):
    for display_config in (None, False):
        _patch_login_sessions(monkeypatch, {'2': ('gmt', 1000, 'user', 'wayland', '')}, own_session=None, display_config=display_config)
        assert system_checks.check_other_login_sessions() == 'gmt (session 2, wayland)'

def test_login_sessions_utmp_without_logind_fails(monkeypatch):
    _patch_login_sessions(monkeypatch, {}, utmp=[('gmt', 'pts/0', '10.0.0.5', 3999), ('gmt', 'pts/1', '10.0.0.9', 5000), ('alice', 'tty1', '', 5001)],
                          own_session=None, loginctl_installed=False)
    assert system_checks.check_other_login_sessions() == 'alice (tty1), gmt (pts/1 from 10.0.0.9)'

def test_login_sessions_utmp_deduplicated_with_logind_and_own_session(monkeypatch):
    # utmp entries of sessions already known to logind and of GMT's own session are not reported a second time
    _patch_login_sessions(monkeypatch, {'2': ('gmt', 1000, 'user', 'tty', ''), '7': ('bob', 1001, 'user', 'tty', '')},
                          utmp=[('bob', 'pts/1', '', 5000), ('gmt', 'pts/0', '', 5001)], process_sessions={5000: '7', 5001: '2'})
    assert system_checks.check_other_login_sessions() == 'bob (session 7, tty)'

def test_login_sessions_stale_utmp_entry_ignored(monkeypatch):
    _patch_login_sessions(monkeypatch, {}, utmp=[('bob', 'pts/1', '', 5000)], dead_pids=(5000,), loginctl_returncode=1)
    assert system_checks.check_other_login_sessions() is True

def test_login_sessions_check_runs_at_start_and_end():
    assert system_checks.check_other_login_sessions in [check[0] for check in system_checks.start_checks]
    assert system_checks.check_other_login_sessions in [check[0] for check in system_checks.end_checks]
