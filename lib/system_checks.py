# This file handles the checking of the system
# There is a list of checks that is made up of tuples structured the following way:
# - the function to call to check. This returns True or None for success, NOT_CONFIGURED /
#   NOT_IMPLEMENTED for a skip, and for failure either False or a string.
#   When a check fails for a reason that has a concrete offending value (e.g. a byte count,
#   a percentage, a sampling rate) it should return that value formatted as a string instead
#   of False. system_check() then appends this value inline to the pre-labeled message from
#   the tuple below, so the WARN/ERROR output and the raised ConfigurationCheckError carry the
#   actual measured value instead of just the generic static text.
#   Do NOT call error_helpers.log_error() manually from within a check for this as errors are collected
#   separately later and captured with error_helpers.log_error if they are above the thresshold.
#   Manual triggers will pollute CLI output. Howver you can save a warning instead if needed.
# - What severity the failure has. If the Status is Error we raise and exit the GMT
# - A string what is being checked
# - A string to output on WARN or INFO
# It is possible for one of the checkers or metric providers to raise an exception if something should fail specifically
# otherwise you can just return False and set the Status to ERROR for the program to abort.

import sys
import os
import re
import subprocess
import shutil
import functools
import psutil
import locale
import platform
import math
import json
from pathlib import Path

from psycopg import OperationalError as psycopg_OperationalError

from lib import utils
from lib import error_helpers
from lib import host_platform
from lib import resource_limits
from lib.db import DB
from lib.global_config import GlobalConfig
from lib.terminal_colors import TerminalColors
from lib.configuration_check_error import ConfigurationCheckError, Status, TemperatureException
from lib.temperature import get_temperature

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))

GMT_RESOURCES = {
    'min_cpus': 2,
    'free_disk': 1024 ** 3, # 1 GB in Bytes
    'free_memory': 2 * 1024**3, # 2 GB in Bytes
}

# Sentinel returned by a check when it is skipped because the relevant machine.* option
# is not set in config.yml at all. Distinct from None, which checks return when they are
# skipped for environment reasons (unsupported platform, tool unavailable, etc).
NOT_CONFIGURED = 'not_configured'

# Sentinel returned by a check when it is skipped because it is not implemented / not
# applicable on the current platform (macOS, Windows - these checks are Linux-only).
# Distinct from NOT_CONFIGURED (missing machine.* option) and from None (other
# environment-specific skips, e.g. a tool being unavailable on an otherwise-supported
# platform).
NOT_IMPLEMENTED = 'not_implemented'

######## CHECK FUNCTIONS ########
def check_db(*_, **__):
    try:
        DB().query('SELECT 1')
    except psycopg_OperationalError:
        error_helpers.log_error('DB is not available. Did you start the docker containers?')
        os._exit(1)
    return True

def check_docker_host_env(*_, **__):
    if host_platform.is_windows():
        return NOT_IMPLEMENTED
    return 'rootless' not in subprocess.check_output(['docker', 'info'], encoding='UTF-8', errors='replace') or os.getenv('DOCKER_HOST', '') != ''

def check_one_energy_and_scope_machine_provider(*_, **__):
    metric_providers = utils.get_metric_providers(GlobalConfig().config).keys()
    energy_machine_providers = [provider for provider in metric_providers if "_energy_" in provider and "_machine" in provider]
    if len(energy_machine_providers) <= 1:
        return True

    return f"energy_machine_providers={energy_machine_providers}"

RAM_BACKED_FILESYSTEMS = ('tmpfs', 'ramfs')

def get_filesystem_type(path):
    # The mount with the longest mountpoint that contains the path is the one the path lives on.
    # all=True is needed, as otherwise psutil omits virtual filesystems like tmpfs on Linux
    path = Path(path).resolve()
    matching_partitions = [partition for partition in psutil.disk_partitions(all=True) if path.is_relative_to(partition.mountpoint)]
    if not matching_partitions:
        return None
    return max(matching_partitions, key=lambda partition: len(partition.mountpoint)).fstype

def check_tmpfs_mount(*_, **__):
    if host_platform.is_windows():
        return NOT_IMPLEMENTED
    return not any(partition.mountpoint == '/tmp' and partition.fstype != 'tmpfs' for partition in psutil.disk_partitions())

def check_repo_tmp_folder_not_tmpfs(*_, **__):
    if host_platform.is_windows():
        return NOT_IMPLEMENTED

    repo_tmp_root = host_platform.get_repo_tmp_root()
    fstype = get_filesystem_type(repo_tmp_root)
    if fstype in RAM_BACKED_FILESYSTEMS:
        return f"{repo_tmp_root} is on {fstype}"
    return True

def check_ntp(*_, **__):
    if platform.system() in ('Darwin', 'Windows'): # no NTP for darwin/windows, as this is linux cluster only functionality
        return NOT_IMPLEMENTED

    ntp_status = subprocess.check_output(['timedatectl', '-a'], encoding='UTF-8', errors='replace')
    if 'NTP service: inactive' not in ntp_status: # NTP must be inactive
        return False

    return True

def check_largest_sampling_rate(*_, **__):
    metric_providers = utils.get_metric_providers(GlobalConfig().config)
    if not metric_providers: # no provider provider configured passes this check
        return True

    provider_name, provider_config = max(
        metric_providers.items(),
        key=lambda item: item[1].get('sampling_rate', 0) if item[1] else 0
    )
    sampling_rate = provider_config.get('sampling_rate', 0) if provider_config else 0

    if sampling_rate <= 1000:
        return True

    return f"provider={provider_name}, sampling_rate_ms={sampling_rate}"

def check_cpu_utilization(*_, **__):
    utilization = psutil.cpu_percent(0.1)
    if utilization < 5.0:
        return True

    return f"cpu_utilization_percent={utilization}"

def check_free_disk(*_, **__):
    free_space_bytes = psutil.disk_usage(os.path.dirname(os.path.abspath(__file__))).free
    if free_space_bytes >= GMT_RESOURCES['free_disk']:
        return True

    return f"free_disk_bytes={free_space_bytes}"

def check_available_cpus(*_, **__): # GMT min system requirement
    return os.cpu_count() >= GMT_RESOURCES['min_cpus']

def check_docker_cpu_availability(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED # no checks as Docker runs in a VM here with custom CPU configuration

    host_cpus = os.cpu_count()
    docker_cpus = resource_limits.get_docker_available_cpus()
    if host_cpus == docker_cpus:
        return True

    return f"host_cpus={host_cpus}, docker_cpus={docker_cpus}"

def check_assignable_cpus(*_, **__):
    return resource_limits.get_assignable_cpus() > 0

def check_free_memory(*_, **__):
    # Here we explicitely check on the host and not how much docker has assigned, as memory is not blocked exclusively by Docker
    available_bytes = psutil.virtual_memory().available
    if available_bytes >= GMT_RESOURCES['free_memory']:
        return True

    return f"available_memory_bytes={available_bytes}"

def check_assignable_memory(*_, **__):
    return resource_limits.get_assignable_memory() >= 0

def check_assignable_memory_oom(*_, **__):
    assignable_bytes = resource_limits.get_assignable_memory()
    available_bytes = psutil.virtual_memory().available
    if assignable_bytes <= available_bytes:
        return True

    return f"assignable_memory_bytes={assignable_bytes}, available_memory_bytes={available_bytes}"

def check_containers_running(*_, **__):
    result = subprocess.check_output(['docker', 'ps', '--format', '{{.Names}}'], encoding='UTF-8', errors='replace')
    return not bool(result.strip())

def check_gmt_dir_dirty(*_, **__):
    return subprocess.check_output(['git', 'status', '-s'], encoding='UTF-8', errors='replace') == ''

def check_docker_daemon(*_, **__):
    result = subprocess.run(['docker', 'version'],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            check=False, encoding='UTF-8',
                            errors='replace')
    return result.returncode == 0

def check_utf_encoding(*_, **__):
    if host_platform.is_windows():
        return NOT_IMPLEMENTED
    return locale.getpreferredencoding().lower() == sys.getdefaultencoding().lower() == 'utf-8'

def check_tty_attached(*_, **__):
    return not sys.stdin.isatty()


def check_ssh_session(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED

    ssh_ports = set()
    try:
        with open('/etc/ssh/sshd_config', 'r', encoding='utf-8') as f:
            for line in f:
                match = re.match(r'^\s*Port\s+(\d+)', line, re.IGNORECASE)
                if match:
                    ssh_ports.add(match.group(1))
    except FileNotFoundError:
        pass  # sshd_config not present - fall back to the default port below
    except OSError as exc:
        # e.g. PermissionError - file exists but is not readable. Silently falling back to
        # port 22 here could mask a real SSH session on a different, unreadable-config
        # port, so this must hard fail rather than degrade quietly.
        raise RuntimeError(
            "Could not read /etc/ssh/sshd_config to determine SSH configuration to guard "
            "GMT against lingering SSH connections measurement noise. If you prefer no SSH "
            "checking you can disable via --dev-no-system-checks=check_ssh_session"
        ) from exc
    if not ssh_ports:
        ssh_ports.add('22') # If no directive is found in file port 22 is standard.

    # ss -tn (without -p) reports established connections and their ports without
    # needing root - only the process-name lookup (-p) requires privileges, which we
    # don't need here. This is what lets us check non-standard SSH ports without root.
    port_filter = ' or '.join(f'sport = :{port} or dport = :{port}' for port in ssh_ports)
    ss_result = subprocess.run(
        ['ss', '-Htn', 'state', 'established', f'( {port_filter} )'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding='UTF-8', errors='replace', check=False,
    )
    if ss_result.returncode == 0 and ss_result.stdout.strip():
        return False  # established connection on an SSH port

    # Independent signal: interactive login sessions recorded via utmp, regardless of
    # which port sshd used. Catches setups ss might miss.
    who_result = subprocess.run(
        ['who'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding='UTF-8', errors='replace', check=False,
    )

    for line in who_result.stdout.splitlines():
        if 'pts/' not in line or '(' not in line:
            continue
        remote = line.rsplit('(', 1)[-1].rstrip(')\n')
        if remote and remote not in (':0', '0.0'):
            return False  # remote login session present

    return True


LOGIND_USER_SESSION_CLASSES = ('user', 'user-early', 'user-incomplete', 'user-light') # not greeter, lock-screen, background, manager
LOGIND_SESSION_CGROUP_REGEX = re.compile(r'/session-([^/\s]+)\.scope$', re.MULTILINE)

def get_logind_session_of_process(pid):
    # Every process started within a logind session lives in its cgroup session-<id>.scope. Processes started by
    # systemd services (e.g. the GMT cluster client as systemd user service) belong to no session
    try:
        with open(f"/proc/{pid}/cgroup", 'r', encoding='utf-8') as f:
            match = LOGIND_SESSION_CGROUP_REGEX.search(f.read())
    except OSError:
        return None
    return match.group(1) if match else None

def get_other_login_sessions():
    # Returns a description of every login session except the one GMT itself runs in. This includes further
    # sessions of the GMT user, e.g. a second SSH login.
    # The only exception: if machine.display is configured, GUI benchmarking needs a graphical session of the GMT user,
    # so its x11 / wayland sessions are allowed.
    # Two independent sources are combined:
    # - systemd-logind: every login (local console, graphical, SSH, ...) registers a session. Display manager login
    #   screens (class greeter), cron / at jobs (class background) and systemd --user managers (class manager)
    #   are no logins and are ignored. Closing sessions (user logged out, but processes like tmux remain)
    #   are still reported, as they keep running on the machine.
    # - utmp (what `who` shows): also covers machines without logind and logins without pam_systemd.
    #   Entries of the processes GMT was started from and stale entries of processes that no longer exist are ignored.
    # Lingering users (loginctl enable-linger) without a session are not reported, as GMT itself may need linger.
    own_uid = str(os.getuid())
    own_session = get_logind_session_of_process('self')
    own_pids = {os.getpid(), *(process.pid for process in psutil.Process().parents())}
    allow_own_graphical_sessions = bool(GlobalConfig().config.get('machine', {}).get('display'))
    other_sessions = set()
    logind_sessions = set()

    if shutil.which('loginctl'):
        sessions = subprocess.run(
            ['loginctl', 'list-sessions', '--no-legend'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding='UTF-8', errors='replace', check=False, timeout=10,
        )
        for line in sessions.stdout.splitlines() if sessions.returncode == 0 else []:
            if not (fields := line.split()):
                continue
            session_id = fields[0]
            logind_sessions.add(session_id)
            session = subprocess.run(
                ['loginctl', 'show-session', session_id, '-p', 'Name', '-p', 'User', '-p', 'Class', '-p', 'Type', '-p', 'RemoteHost'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                encoding='UTF-8', errors='replace', check=False, timeout=10,
            )
            # The UID of a session's user is the property 'User' (show-session prints its uid). 'UID' only exists for show-user
            properties = dict(prop.split('=', 1) for prop in session.stdout.splitlines() if '=' in prop)
            if properties.get('Class') not in LOGIND_USER_SESSION_CLASSES or session_id == own_session:
                continue
            if allow_own_graphical_sessions and properties.get('User') == own_uid and properties.get('Type') in ('x11', 'wayland'):
                continue
            remote_host = f" from {properties['RemoteHost']}" if properties.get('RemoteHost') else ''
            other_sessions.add(f"{properties.get('Name') or 'uid ' + str(properties.get('User'))} (session {session_id}, {properties.get('Type') or 'unknown'}{remote_host})")

    for user in psutil.users():
        if user.pid is not None:
            if user.pid in own_pids or not psutil.pid_exists(user.pid):
                continue
            session_id = get_logind_session_of_process(user.pid)
            if session_id is not None and (session_id == own_session or session_id in logind_sessions):
                continue # GMT's own session or already handled via logind
        remote_host = f" from {user.host}" if user.host else ''
        other_sessions.add(f"{user.name} ({user.terminal or 'unknown'}{remote_host})")

    return sorted(other_sessions)

def check_other_login_sessions(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    sessions = get_other_login_sessions()
    return ', '.join(sessions) if sessions else True


def check_swap_disabled(*_, **__):

    if host_platform.is_windows():
        result = subprocess.check_output(
            ['powershell', '-NonInteractive', '-NoProfile', '-Command',
             'Get-WmiObject Win32_PageFileUsage | Measure-Object | Select-Object -ExpandProperty Count'],
            encoding='utf-8', errors='replace'
        )
        return result.strip() == '0'

    if host_platform.is_macos():
        result = subprocess.check_output(['sysctl', 'vm.swapusage'], encoding='utf-8', errors='replace')
        return result.strip() == 'vm.swapusage: total = 0.00M  used = 0.00M  free = 0.00M  (encrypted)'

    result = subprocess.check_output(['free'], encoding='utf-8', errors='replace')
    for line in result.splitlines():
        # we want this output: Swap:              0           0           0
        # and condense it to Swap:000
        if line.startswith('Swap') and line.replace(' ', '') != 'Swap:000':
            return False
    return True


def check_kernel_watchdog(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    # kernel.watchdog is the master switch; nmi_watchdog / soft_watchdog are the individual
    # hard/soft lockup detectors it toggles. All three periodically fire NMIs/interrupts which
    # can create noise in measurements, so we want to confirm they are all disabled.
    watchdog_paths = (
        '/proc/sys/kernel/watchdog',
        '/proc/sys/kernel/nmi_watchdog',
        '/proc/sys/kernel/soft_watchdog',
    )
    found_any = False
    for path in watchdog_paths:
        try:
            with open(path, 'r', encoding='utf-8') as f:
                found_any = True
                if f.read().strip() != '0':
                    return False
        except OSError:
            continue  # this particular watchdog sysctl not exposed on this kernel — skip it
    return True if found_any else None


# Taint flag letters indexed by bit number. See https://docs.kernel.org/admin-guide/tainted-kernels.html
KERNEL_TAINT_FLAGS = 'PFSRMBUDAWCIOELKXTNJ'

# Only flags that point to an unexpected event or to a dangerous / out-of-spec user intervention are reported.
# Boot-static or informational flags are deliberately not listed, as they would make the check warn permanently
# without the machine being disturbed: P / O / E / C (proprietary, out-of-tree, unsigned, staging modules
# e.g. NVIDIA or ZFS), I (firmware bug workaround), X (distro specific), T (struct randomization build).
# Unknown future bits are ignored as well.
KERNEL_TAINT_RELEVANT_FLAGS = (
    'F' # module was force-loaded
    'S' # out-of-spec system: userspace MSR write via /dev/cpu/*/msr, late microcode load, unsafe CPU config
    'R' # module was force-unloaded
    'M' # machine check exception
    'B' # bad page referenced or unexpected page flags
    'U' # taint requested by userspace (e.g. a write to /proc/sys/kernel/tainted)
    'D' # kernel died recently (oops or BUG)
    'A' # ACPI table overridden by the user
    'W' # kernel issued a warning
    'L' # soft lockup
    'K' # kernel was live patched (e.g. Canonical Livepatch daemon, kpatch)
    'N' # an in-kernel test (KUnit) has been run
    'J' # userspace used a mutating debug operation in fwctl
)
KERNEL_TAINT_RELEVANT = sum(1 << KERNEL_TAINT_FLAGS.index(flag) for flag in KERNEL_TAINT_RELEVANT_FLAGS)

def _read_kernel_taint():
    try:
        with open('/proc/sys/kernel/tainted', 'r', encoding='utf-8') as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None

def _format_kernel_taint(taint):
    flags = ''.join(
        KERNEL_TAINT_FLAGS[bit] if bit < len(KERNEL_TAINT_FLAGS) else f"[bit {bit}]"
        for bit in range(taint.bit_length()) if (taint >> bit) & 1
    )
    return f"tainted={taint}, flags={flags}"

def check_kernel_tainted(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    taint = _read_kernel_taint()
    if taint is None:
        return None
    relevant_taint = taint & KERNEL_TAINT_RELEVANT
    if relevant_taint == 0:
        return True
    return _format_kernel_taint(relevant_taint)

# Rows of /proc/interrupts that must stay at 0 on an undisturbed measurement machine.
# Routinely firing rows (LOC, RES, CAL, TLB, IWI, MCP, device IRQs ...) are deliberately not included.
NOISE_INTERRUPTS = (
    'NMI', # Non-maskable interrupts (NMI watchdog, perf sampling, BMC / hardware NMIs)
    'PMI', # Performance monitoring interrupts (perf sampling)
    'SPU', # Spurious interrupts
    'TRM', # Thermal event interrupts (thermal throttling, thresholds, HWP, HFI, power limit notifications)
    'THR', # Threshold APIC interrupts (corrected hardware errors: Intel CMCI / AMD MCE threshold)
    'DFR', # Deferred error APIC interrupts (AMD)
    'MCE', # Machine check exceptions (hardware errors)
    'HYP', # Hypervisor callback interrupts
    'HRE', # Hyper-V reenlightenment interrupts
    'HVS', # Hyper-V stimer0 interrupts
    'PIN', # Posted-interrupt notification event (KVM)
    'NPI', # Nested posted-interrupt event (KVM)
    'PIW', # Posted-interrupt wakeup event (KVM)
    'ERR', # PIC/APIC error interrupts (x86)
    'Err', # Spurious / unhandled interrupts (ARM64 spells the row in mixed case)
    'MIS', # Misrouted IO/APIC interrupts
    'RTR', # APIC ICR read retries
)
# Rows that may fire a few times since boot without the machine being unfit for measurements.
# Value is the max tolerated count; anything above warns. Rows not listed here tolerate 0.
NOISE_INTERRUPTS_TOLERATED = {
    'ERR': 9, # A handful of APIC errors (e.g. during early boot / firmware handover) are seen on otherwise healthy cluster machines
    'SPU': 9, # A few spurious interrupts during boot are common on healthy hardware
    'RTR': 9, # ICR busy-wait retries (100 us each) in xAPIC mode, mostly during CPU bring-up at boot / hotplug
}
PROC_INTERRUPTS_PATH = '/proc/interrupts'
CPU_SYSFS_PATH = '/sys/devices/system/cpu'
EDAC_MC_SYSFS_PATH = '/sys/devices/system/edac/mc'
# EDAC memory controller counters that must stay at 0. Corrected errors (ce_count) are kept strict,
# as they also fire the THR interrupt which is checked strictly as well.
EDAC_COUNTERS = ('ue_count', 'ce_count')

def _read_interrupt_counts():
    # Returns {row_label: summed count over all CPUs}. Rows are either per-CPU columns or, on older
    # kernels for ERR / MIS, a single total. The trailing description text is not numeric and ends the count.
    counts = {}
    with open(PROC_INTERRUPTS_PATH, 'r', encoding='utf-8') as f:
        for line in f:
            label, sep, rest = line.partition(':')
            if not sep:
                continue # header line with the CPU names
            total = 0
            for token in rest.split():
                if not token.isdigit():
                    break
                total += int(token)
            counts[label.strip()] = total
    return counts

def check_noise_interrupts(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    try:
        counts = _read_interrupt_counts()
    except OSError as exc:
        # Must not return None here, as system_check() would print that as OK although nothing was checked
        return f"{PROC_INTERRUPTS_PATH} not readable ({exc.__class__.__name__})"

    # Newer kernels hide rows that never fired or do not apply to the hardware, so a missing row counts as 0
    offending = [
        f"{label}={counts[label]}" if label not in NOISE_INTERRUPTS_TOLERATED else f"{label}={counts[label]} (max {NOISE_INTERRUPTS_TOLERATED[label]})"
        for label in NOISE_INTERRUPTS
        if counts.get(label, 0) > NOISE_INTERRUPTS_TOLERATED.get(label, 0)
    ]
    if not offending:
        return True
    return ', '.join(offending)

def check_edac_errors(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED

    # The mc* directories only exist when an EDAC driver for the memory controller is loaded
    # (typically server boards with ECC RAM). Without them there is nothing to check, so skip.
    controllers = sorted(Path(EDAC_MC_SYSFS_PATH).glob('mc[0-9]*'))
    if not controllers:
        return None

    offending = []
    read_count = 0
    for controller in controllers:
        for counter_name in EDAC_COUNTERS:
            try:
                value = int((controller / counter_name).read_text(encoding='utf-8').strip())
            except (OSError, ValueError):
                continue
            read_count += 1
            if value != 0:
                offending.append(f"{controller.name}/{counter_name}={value}")

    if read_count == 0:
        # Must not return None here, as system_check() would print that as OK although nothing was checked
        return f"EDAC counters not readable in {EDAC_MC_SYSFS_PATH}"
    if not offending:
        return True
    return ', '.join(offending)

def _check_thermal_throttle_counter(counter_name):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED

    counter_files = sorted(Path(CPU_SYSFS_PATH).glob(f"cpu[0-9]*/thermal_throttle/{counter_name}"))
    if not counter_files:
        return f"{counter_name} not present"

    non_zero = {}
    read_count = 0
    for counter_file in counter_files:
        try:
            value = int(counter_file.read_text(encoding='utf-8').strip())
        except (OSError, ValueError):
            continue # CPU went offline while reading — skip it
        read_count += 1
        if value != 0:
            non_zero[counter_file.parent.parent.name] = value

    if read_count == 0:
        return f"{counter_name} not readable on any CPU"
    if not non_zero:
        return True
    return f"{counter_name} non-zero on {len(non_zero)}/{len(counter_files)} CPUs (max={max(non_zero.values())})"

def check_package_throttle_count(*_, **__):
    return _check_thermal_throttle_counter('package_throttle_count')

def check_package_power_limit_count(*_, **__):
    return _check_thermal_throttle_counter('package_power_limit_count')


def check_suspend(*, run_duration):
    run_duration = math.ceil(run_duration/1e6)

    if host_platform.is_windows():
        # Event ID 42 (Kernel-Power) is logged when the system enters sleep/suspend
        command = [
            'powershell', '-NoProfile', '-Command',
            f"Get-WinEvent -FilterHashtable @{{LogName='System'; Id=42; StartTime=(Get-Date).AddSeconds(-{run_duration})}} -ErrorAction SilentlyContinue | Measure-Object | Select-Object -ExpandProperty Count"
        ]
        ps = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, encoding='UTF-8', errors='replace')
        if ps.stderr:
            raise RuntimeError(f"Could not check for system suspend state: {ps.stderr}")
        return ps.stdout.strip() == '0'


    if host_platform.is_macos(): # no NTP for darwin, as this is linux cluster only functionality
        command = [f"log show --style syslog --predicate 'eventMessage contains[c] \"Entering sleep\" OR eventMessage contains[c] \"Entering Sleep\"' --last {run_duration}s --info --debug | tail -n+1 | grep -v 'log run noninteractively'"]
    else:
        command = [f"journalctl --grep='suspend' --output=short-iso --since '{run_duration} seconds ago' -q"]

    ps = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        shell=True,
        encoding='UTF-8',
        errors='replace'
    )
    if ps.stderr:
        raise RuntimeError(f"Could not check for system suspend state: {ps.stderr}")

    return 'Entering' not in ps.stdout and 'suspend' not in ps.stdout

def check_steal_time(*_, **__):
    if host_platform.is_windows():
        return NOT_IMPLEMENTED
    return math.isclose(getattr(psutil.cpu_times(), 'steal', 0.0), 0.0, abs_tol=1e-6) # safe check for float == 0.0

def check_guest_time(*_, **__):
    if host_platform.is_windows():
        return NOT_IMPLEMENTED
    cpu_times = psutil.cpu_times()
    guest_time = getattr(cpu_times, 'guest', 0.0) + getattr(cpu_times, 'guest_nice', 0.0)
    return math.isclose(guest_time, 0.0, abs_tol=1e-6) # safe check for float == 0.0


@functools.cache
def _get_sudo_check_results():
    sudo_script = Path('/usr/local/bin/green-metrics-tool/system_checks_root.py')
    if not sudo_script.exists():
        return {}

    python_realpath = Path(sys.executable).resolve()
    result = subprocess.run(
        ['sudo', python_realpath.as_posix(), '-I', '-B', '-S', sudo_script.as_posix()],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding='UTF-8', errors='replace', check=False,
    )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {}

    if '_check_error' in data:
        err = data['_check_error']
        raise ConfigurationCheckError(err['message'], Status[err['status']], err['error_key'])

    if result.returncode != 0:
        return {}

    return data


def _parse_timers(data):
    '''Parse systemctl list-timers output; returns list of found timer entries (empty = OK).'''
    if re.search(r'^0 timers listed\.$', data, re.MULTILINE):
        return []
    return [
        el.strip() for el in data.splitlines()
        if el.strip() and not el.strip().startswith('NEXT')
        and not el.strip().startswith('-') and not el.strip().endswith('timers listed.')
    ]


def check_systemd_timers(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED

    data = _get_sudo_check_results()
    if not data:
        return None  # sudo script not installed or failed — skip
    timers = data.get('check_systemd_timers', {})
    if 'error' in timers and not timers.get('system_timers'):
        return None  # systemctl unavailable — skip
    if timers.get('system_timers'):
        return False

    result = subprocess.run(
        ['systemctl', '--user', '--all', 'list-timers'],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding='UTF-8', errors='replace', check=True,
    )

    return not _parse_timers(result.stdout)


def check_snap_refresh_held(*_, **__):
    # snapd refreshes snaps on its own internal schedule (snap refresh --time), not via a systemd timer,
    # so check_systemd_timers does not see it. Passes if snap is not installed, snapd is not reachable
    # or refreshes are held indefinitely (sudo snap refresh --hold).
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    if not shutil.which('snap'):
        return True
    try:
        result = subprocess.run(
            ['snap', 'get', 'system', 'refresh.hold'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding='UTF-8', errors='replace', check=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = result.stdout.strip()
    if result.returncode == 0:
        return True if output == 'forever' else f"refresh.hold={output}"
    if 'has no "refresh.hold" configuration option' in output:
        return 'refresh.hold=unset'
    if 'cannot communicate with server' in output:
        return True # snapd service and socket are stopped / masked - no refreshes can happen
    return None


def check_cron_files(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED

    data = _get_sudo_check_results()
    if not data:
        return None  # sudo script not installed or failed — skip
    cron = data.get('check_cron_files', {})

    return not cron.get('files_found')


def _check_rapl_domain(domain_key):
    '''Shared logic for per-domain RAPL power capping checks.

    domain_key must be one of 'package', 'dram', or 'psys'.
    Checks that both the long_term and short_term power limits (whichever are present on
    the domain) are exactly equal to the configured value — this also transitively catches
    long_term/short_term disagreeing with each other, without needing a separate check.
    Returns True (all limits match), False (no matching RAPL domain could be read, e.g.
    because system_checks_root.py is not installed, or at least one domain's limit is missing
    or does not match the configured cap), NOT_CONFIGURED or NOT_IMPLEMENTED.
    '''
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    config = GlobalConfig().config
    rapl_cfg = config.get('machine', {}).get('rapl_power_capping')
    if not rapl_cfg or not isinstance(rapl_cfg, dict):
        return NOT_CONFIGURED  # rapl_power_capping not configured at all — skip
    expected_watts = rapl_cfg.get(domain_key)
    if not expected_watts:
        return NOT_CONFIGURED  # this specific domain not configured — skip
    data = _get_sudo_check_results()

    rapl_limits = data.get('read_rapl_power_limits', {})

    domain_entries = rapl_limits.get(domain_key, [])
    if not domain_entries:
        return False  # configured in config but no matching RAPL domain could be read on this machine

    expected_uw = int(expected_watts) * 1_000_000
    for entry in domain_entries:
        checked_any = False
        for limit_key in ('long_term_uw', 'short_term_uw'):
            value = entry.get(limit_key)
            if value is None:
                continue  # this constraint type not exposed on this domain — skip it
            if not str(value).isdigit() or int(value) != expected_uw:
                return False
            checked_any = True
        if not checked_any:
            return False  # domain exposes no limit we can verify the configured cap against
    return True


def check_rapl_power_capping_package(*_, **__):
    return _check_rapl_domain('package')


def check_rapl_power_capping_dram(*_, **__):
    return _check_rapl_domain('dram')


def check_rapl_power_capping_psys(*_, **__):
    return _check_rapl_domain('psys')


def check_docker_registry_url(*_, **__):
    config = GlobalConfig().config
    expected_url = config.get('machine', {}).get('docker_registry_url')
    if expected_url is None:
        return NOT_CONFIGURED
    result = subprocess.run(
        ['docker', 'info'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding='UTF-8', errors='replace', check=False,
    )
    if result.returncode != 0:
        return None  # docker not reachable — let check_docker_daemon report that
    if expected_url is False:
        return 'Registry Mirrors:' not in result.stdout  # confirmed no registry mirror is configured
    normalized = expected_url.rstrip('/')
    return normalized in result.stdout or (normalized + '/') in result.stdout


def check_cpu_cores(*_, **__):
    expected = GlobalConfig().config.get('machine', {}).get('cpu_cores')
    if not expected:
        return NOT_CONFIGURED
    return psutil.cpu_count(logical=True) == int(expected)


def check_dram(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED  # lsmem is a Linux (util-linux) only tool
    expected_gb = GlobalConfig().config.get('machine', {}).get('dram_gb')
    if not expected_gb:
        return NOT_CONFIGURED
    result = subprocess.run(
        ['lsmem', '--summary=only'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding='UTF-8', errors='replace', check=True,
    )

    # installed memory = online + offline blocks, so hot-removed/offline DIMMs are still counted
    actual_gb = 0
    found = False
    for line in result.stdout.splitlines():
        match = re.match(r'Total online memory:\s*([\d\.]+)G', line.strip())
        if match:
            actual_gb += math.ceil(float(match.group(1)))
            found = True
    if not found:
        return False  # unexpected lsmem output — This is an error

    return actual_gb == math.ceil(float(expected_gb))


def check_usb_devices(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    allowlist = GlobalConfig().config.get('machine', {}).get('usb_devices')
    if not allowlist:
        return NOT_CONFIGURED
    result = subprocess.run(
        ['lsusb'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding='UTF-8', errors='replace', check=True,
    )

    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        if not any(entry in line for entry in allowlist):
            return False  # unexpected device found
    return True


def check_pci_devices(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    allowlist = GlobalConfig().config.get('machine', {}).get('pci_devices')
    if not allowlist:
        return NOT_CONFIGURED
    result = subprocess.run(
        ['lspci'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding='UTF-8', errors='replace', check=True,
    )

    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        if not any(entry in line for entry in allowlist):
            return False  # unexpected device found
    return True


X11_SOCKET_REGEX = re.compile(r'^@?/tmp/\.X11-unix/X(\d+)$')
WAYLAND_SOCKET_REGEX = re.compile(r'/wayland-\d+$')
USER_RUNTIME_DIR_REGEX = re.compile(r'^/run/user/\d+(?=/)')

def get_available_displays():
    # Returns (displays, unverifiable_dirs): the X11 and Wayland displays that currently have a listening socket, and
    # the /run/user/<uid> directories with sockets that could not be checked for being a Wayland display.
    # Raises OSError if /proc/net/unix cannot be read.
    # /proc/net/unix lists every socket that is bound by a running process, independent of file permissions. So stale
    # socket files left in /tmp/.X11-unix by a crashed server are ignored. X servers on Linux additionally bind an
    # abstract socket (shown with a leading @), which is found even if the socket file was deleted.
    # Wayland sockets can have any name (e.g. via WAYLAND_DISPLAY) and are always path sockets, never abstract ones.
    # The name alone cannot tell a custom-named Wayland socket apart from the other sockets of a user session
    # (D-Bus, PipeWire, ...). libwayland's wl_display_add_socket() however always creates a lock file '<socket>.lock'
    # next to the socket. To see it GMT must be allowed to enter the directory of the socket, which typically is the
    # 0700 XDG_RUNTIME_DIR /run/user/<uid> of the user running the compositor. If this is not possible the directory
    # is reported as unverifiable, as it could hide a display.
    # Unreadable directories outside /run/user are deliberately not reported: system daemons keep their sockets in
    # root-only directories (e.g. Docker in /var/run/docker, /run/lvm, /run/udisks2), so the check would fail on every
    # GMT machine. A custom-named Wayland socket in such a directory (e.g. /srv/compositor) is thus not detected.
    # Note: /proc/net/unix is per network namespace, so this must run on the host and not inside a container.
    paths = set()
    with open('/proc/net/unix', 'r', encoding='utf-8') as f:
        next(f, None) # header
        for line in f:
            fields = line.split(maxsplit=7) # the path may contain spaces
            if len(fields) == 8:
                paths.add(fields[7].rstrip('\n')) # unnamed sockets have no path

    displays = set()
    unverifiable_dirs = set()
    for path in paths:
        if x11_match := X11_SOCKET_REGEX.match(path):
            displays.add(f"X11 :{x11_match.group(1)}")
        elif WAYLAND_SOCKET_REGEX.search(path):
            displays.add(f"Wayland {path}")
        elif path.startswith('@'):
            continue # abstract socket. libwayland never binds those
        else:
            try:
                os.stat(f"{path}.lock")
                displays.add(f"Wayland {path}")
            except PermissionError:
                if user_runtime_dir := USER_RUNTIME_DIR_REGEX.match(path):
                    unverifiable_dirs.add(user_runtime_dir.group(0))
            except OSError:
                pass # no lock file, so no Wayland socket
    return sorted(displays), sorted(unverifiable_dirs)

DISPLAY_NAME_REGEX = re.compile(r'^[^:]*:\d+(?:\.(\d+))?$') # [host]:display[.screen]

def check_display(*_, **__):
    # machine.display.name is the X11 display GMT opens (e.g. ':0.0'). The part after the dot is the expected
    # default screen (0 if omitted, as in Xlib). machine.display.screens must list every screen of that display
    # with its resolution. Missing, changed and unknown screens fail the check.
    # The display can only be opened if a graphical session owns it. If e.g. the automatic login failed after a
    # reboot only the login screen of the display manager runs and the display is missing.
    # Works for X.org and for Wayland through XWayland
    # machine.display: false instead asserts that no display is available at all. This must work without xdpyinfo,
    # as headless machines typically do not have x11-utils installed.
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    config = GlobalConfig().config.get('machine', {}).get('display')
    if config is False:
        try:
            displays, unverifiable_dirs = get_available_displays()
        except OSError as exc:
            return f"/proc/net/unix not readable ({exc})"
        problems = []
        if displays:
            problems.append(f"display available: {', '.join(displays)}")
        if unverifiable_dirs:
            problems.append(f"sockets in {', '.join(unverifiable_dirs)} cannot be checked for a Wayland display (permission denied)")
        return ', '.join(problems) if problems else True
    if not config:
        return NOT_CONFIGURED
    name = str(config.get('name', ''))
    name_match = DISPLAY_NAME_REGEX.match(name)
    if not name_match:
        return f"invalid machine.display.name '{name}' (expected e.g. ':0.0')"
    if not shutil.which('xdpyinfo'):
        return "xdpyinfo not installed (package x11-utils)"

    result = subprocess.run(
        ['xdpyinfo'],
        env={**os.environ, 'DISPLAY': name},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding='UTF-8', errors='replace', check=False, timeout=10,
    )
    if result.returncode != 0:
        return f"{name} not available ({result.stderr.strip()})"

    problems = []

    expected_default_screen = name_match.group(1) or '0'
    default_screen = re.search(r'^default screen number:\s+(\d+)', result.stdout, re.MULTILINE)
    if not default_screen or default_screen.group(1) != expected_default_screen:
        problems.append(f"default screen={default_screen.group(1) if default_screen else 'unknown'} (expected {expected_default_screen})")

    # xdpyinfo prints a 'screen #N:' section with its dimensions for every screen of the server
    found_screens = dict(re.findall(r'^screen #(\d+):\n\s+dimensions:\s+(\d+x\d+) pixels', result.stdout, re.MULTILINE))
    expected_screens = {str(screen): str(resolution) for screen, resolution in (config.get('screens') or {}).items()}
    for screen, resolution in expected_screens.items():
        if screen not in found_screens:
            problems.append(f"screen {screen} missing")
        elif found_screens[screen] != resolution:
            problems.append(f"screen {screen}={found_screens[screen]} (expected {resolution})")
    for screen, resolution in found_screens.items():
        if screen not in expected_screens:
            problems.append(f"unknown screen {screen}={resolution}")

    return ', '.join(problems) if problems else True


DRM_CONNECTOR_REGEX = re.compile(r'^card\d+-.+$') # e.g. card1-HDMI-A-1. Plain cardN entries are the GPUs themselves

def check_monitors(*_, **__):
    # machine.monitors lists the DRM connectors (as named in /sys/class/drm) that must have a monitor connected.
    # All other connectors must be disconnected. false asserts that no monitor is connected at all.
    # Reads the kernel connector state, so it works without X11 / Wayland and without a logged in user.
    # Only 'disconnected' counts as no monitor. 'unknown' (the driver cannot detect the state) and unreadable
    # status files fail the check, as a monitor could be connected.
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    config = GlobalConfig().config.get('machine', {}).get('monitors')
    if config is None:
        return NOT_CONFIGURED
    expected = {str(connector) for connector in (config or [])}

    connected = set()
    indeterminate = {} # connector -> problem
    drm_dir = '/sys/class/drm'
    if os.path.isdir(drm_dir):
        try:
            entries = os.listdir(drm_dir)
        except OSError as exc:
            return f"{drm_dir} not readable ({exc})"
        for entry in entries:
            if not DRM_CONNECTOR_REGEX.match(entry):
                continue
            try:
                with open(os.path.join(drm_dir, entry, 'status'), 'r', encoding='utf-8') as f:
                    status = f.read().strip()
            except OSError as exc:
                indeterminate[entry] = f"{entry} status not readable ({exc})"
                continue
            if status == 'connected':
                connected.add(entry)
            elif status != 'disconnected':
                indeterminate[entry] = f"{entry} status {status or 'empty'}"

    problems = [f"{connector} not connected" for connector in sorted(expected - connected - indeterminate.keys())]
    problems += [f"unexpected {connector} connected" for connector in sorted(connected - expected)]
    problems += [indeterminate[connector] for connector in sorted(indeterminate)]
    return ', '.join(problems) if problems else True


def check_cpu_governor(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    expected = GlobalConfig().config.get('machine', {}).get('cpu_governor')
    if expected is None:
        return NOT_CONFIGURED
    gov_dir = '/sys/devices/system/cpu'
    found_any = False
    try:
        for entry in os.listdir(gov_dir):
            gov_path = os.path.join(gov_dir, entry, 'cpufreq', 'scaling_governor')
            if not os.path.isfile(gov_path):
                continue
            found_any = True
            if expected is False:
                return False  # a scaling governor is active, but none was expected
            try:
                with open(gov_path, 'r', encoding='utf-8') as f:
                    if f.read().strip() != expected:
                        return False
            except OSError:
                continue
    except OSError:
        return None
    if expected is False:
        return True  # confirmed no scaling governor is active on any core
    return True if found_any else None


def check_cpu_smt(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    config_val = GlobalConfig().config.get('machine', {}).get('cpu_smt')
    if config_val is None:
        return NOT_CONFIGURED
    smt_path = '/sys/devices/system/cpu/smt/active'
    try:
        with open(smt_path, 'r', encoding='utf-8') as f:
            active = f.read().strip() == '1'
    except OSError:
        return False is bool(config_val)  # SMT not supported on this CPU — must be set to False then
    return active is bool(config_val)


def check_cpu_turbo_boost(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    config_val = GlobalConfig().config.get('machine', {}).get('cpu_turbo_boost')
    if config_val is None:
        return NOT_CONFIGURED
    # Intel pstate: no_turbo=0 means boost is ON
    intel_path = '/sys/devices/system/cpu/intel_pstate/no_turbo'
    try:
        with open(intel_path, 'r', encoding='utf-8') as f:
            boost_on = f.read().strip() == '0'
        return boost_on is bool(config_val)
    except OSError:
        pass
    # Generic cpufreq boost: boost=1 means boost is ON
    generic_path = '/sys/devices/system/cpu/cpufreq/boost'
    try:
        with open(generic_path, 'r', encoding='utf-8') as f:
            boost_on = f.read().strip() == '1'
        return boost_on is bool(config_val)
    except OSError:
        pass
    return bool(config_val) is False  # no turbo boost interface found - Must match expectation


def check_cpu_frequency(*_, **__):
    expected_mhz = GlobalConfig().config.get('machine', {}).get('cpu_frequency_mhz')
    if not expected_mhz:
        return NOT_CONFIGURED
    freqs = psutil.cpu_freq(percpu=True)
    if not freqs:
        return None  # not available on this platform or kernel
    tolerance_mhz = 10
    return all(abs(f.current - int(expected_mhz)) <= tolerance_mhz for f in freqs)


def check_cpu_scaling_driver(*_, **__):
    if platform.system() in ('Darwin', 'Windows'):
        return NOT_IMPLEMENTED
    expected = GlobalConfig().config.get('machine', {}).get('cpu_scaling_driver')
    if expected is None:
        return NOT_CONFIGURED
    cpu_dir = '/sys/devices/system/cpu'
    found_any = False
    try:
        for entry in os.listdir(cpu_dir):
            driver_path = os.path.join(cpu_dir, entry, 'cpufreq', 'scaling_driver')
            if not os.path.isfile(driver_path):
                continue
            found_any = True
            if expected is False:
                return False  # a scaling driver is active, but none was expected
            try:
                with open(driver_path, 'r', encoding='utf-8') as f:
                    if f.read().strip() != expected:
                        return False
            except OSError:
                continue
    except OSError:
        return None
    if expected is False:
        return True  # confirmed no scaling driver is active on any core
    return True if found_any else None


def check_temperature(*_, **__):
    config = GlobalConfig().config
    chip = config.get('machine', {}).get('base_temperature_chip')
    feature = config.get('machine', {}).get('base_temperature_feature')
    base_value = config.get('machine', {}).get('base_temperature_value')

    if not chip or not feature or not base_value:
        return NOT_CONFIGURED

    current_temp = get_temperature(chip, feature)
    DB().query('UPDATE machines SET current_temperature=%s WHERE id = %s',
               params=(current_temp, config['machine']['id']))

    if current_temp > base_value:
        raise TemperatureException(
            f"Machine too hot: {current_temp}° (base: {base_value}°)",
            direction='hot',
            temperature=current_temp,
        )

    if current_temp <= (base_value - 10):
        raise TemperatureException(
            f"Machine too cold: {current_temp}° (base: {base_value}°)",
            direction='cold',
            temperature=current_temp,
        )

    return True


######## END CHECK FUNCTIONS ########

# Shared between start_checks and end_checks
NOISE_INTERRUPTS_MESSAGE = f"At least one interrupt counter in /proc/interrupts that should be 0 on an undisturbed measurement machine has fired since boot ({', '.join(NOISE_INTERRUPTS)}; tolerated counts: {', '.join(f'{k}<={v}' for k, v in NOISE_INTERRUPTS_TOLERATED.items())}). These indicate hardware errors (MCE/THR/DFR), thermal or power events (TRM), perf sampling / NMIs (NMI/PMI), virtualization (HYP/HRE/HVS/PIN/NPI/PIW) or APIC / interrupt controller problems (SPU/ERR/Err/MIS/RTR) and can create noise in measurements. Counters only reset on reboot"
EDAC_ERRORS_MESSAGE = 'The memory controller reported ECC errors since boot (EDAC ue_count = uncorrectable, ce_count = corrected, in /sys/devices/system/edac/mc/mc*/). This hints at failing RAM, can trigger error-handling interrupts and creates noise in measurements. The machine needs attention. Counters only reset on reboot. The check is skipped if no EDAC driver is loaded'
PACKAGE_THROTTLE_COUNT_MESSAGE = 'The CPU package was thermally throttled since boot (kernel counter thermal_throttle/package_throttle_count). Measurements may be affected. If the counter is not present the kernel does not support package thermal throttle reporting on this CPU and throttling cannot be verified. Counters only reset on reboot'
PACKAGE_POWER_LIMIT_COUNT_MESSAGE = 'The CPU package hit a power limit since boot (kernel counter thermal_throttle/package_power_limit_count). Measurements may be affected. If the counter is not present boot the kernel with the int_pln_enable parameter (requires a CPU with the pln and pts flags), otherwise power limit throttling cannot be verified. Counters only reset on reboot'

start_checks = (
    (check_temperature, Status.WARN, 'base temperature', 'Machine temperature is out of range. Waiting for temperature to stabilize'),
    (check_db, Status.ERROR, 'db online', 'This text will never be triggered, please look in the function itself'),
    (check_gmt_dir_dirty, Status.WARN, 'gmt directory dirty', 'The GMT directory contains untracked or changed files - These changes will not be stored and it will be hard to understand possible changes when comparing the measurements later. We recommend only running on a clean dir'),
    (check_one_energy_and_scope_machine_provider, Status.ERROR, 'single energy scope machine provider', 'Please only select one provider with energy and scope machine'),
    (check_tmpfs_mount, Status.INFO, 'tmpfs mount', 'We recommend to mount tmp on tmpfs'),
    (check_repo_tmp_folder_not_tmpfs, Status.WARN, 'repo tmp folder not on tmpfs', 'The folder GMT checks out repositories to (/var/tmp) is RAM-backed. The checkout stays in RAM for the whole run, is accounted to the GMT cgroup (inflating the "GMT Overhead" memory) and reduces the memory available to the measured application. Please keep /var/tmp on disk'),
    (check_ntp, Status.WARN, 'ntp', 'You have NTP time syncing active. This can create noise in runs and should be deactivated'),
    (check_cpu_utilization, Status.WARN, '< 5% CPU utilization', 'Your system seems to be busy. Utilization is above 5%. Consider terminating some processes for a more stable measurement'),
    (check_largest_sampling_rate, Status.WARN, 'high sampling rate', 'You have chosen at least one provider with a sampling rate > 1000 ms. That is not recommended and might lead also to longer benchmarking times due to internal extra sleeps to adjust measurement frames'),
    (check_available_cpus, Status.ERROR, '< 2 CPUs', 'You need at least 2 CPU cores on the system (and assigned to Docker in case of macOS) to run GMT'),
    (check_docker_cpu_availability, Status.WARN, 'Docker CPU reporting', 'Docker reports a different amount of available CPUs than the host sytem itself - This is expected when Docker is running in VM. In all other cases this will lead to inaccurate cgroup metrics reported'),
    (check_assignable_cpus, Status.ERROR, 'No assignable cpus', 'GMT does not have any assignable CPUs for the docker containers available. Reserve less CPUs in the config.yml for GMT, increase the CPU count of the Docker VM (in case of macOS) or migrate to a bigger machine'),
    (check_free_disk, Status.ERROR, '1 GiB free hdd space', 'You need to free up some disk space to run GMT reliably (< 1 GiB available)'),
    (check_free_memory, Status.ERROR, '2 GiB free memory', 'No free memory! Please kill some programs (< 2 GiB available)'),
    (check_assignable_memory, Status.ERROR, 'No assignable memory', 'GMT does not have any assignable memory for the docker containers available. Reserve less memory in the config.yml for GMT, increase the memory amount of the Docker VM (in case of macOS) or migrate to a bigger machine'),
    (check_assignable_memory_oom, Status.WARN, 'OOM risk', 'Your system available memory is less than what can be assigned to the docker containers. This can lead to the system running into OOM. For development this is fine, but for reliable measurements you should reserve more memory to the host system via "host_reserved_memory" in config.yml'),
    (check_docker_daemon, Status.ERROR, 'docker daemon', 'The docker daemon could not be reached. Are you running in rootless mode or have added yourself to the docker group? See installation: [See https://docs.green-coding.io/docs/installation/]'),
    (check_docker_host_env, Status.ERROR, 'docker host env', 'You seem to be running a rootless docker and in this case you must set the DOCKER_HOST environment variable so that the docker library we use can find the docker agent. Typically this should be DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock'),
    (check_containers_running, Status.WARN, 'running containers', 'You have other containers running on the system. This is usually what you want in local development, but for undisturbed measurements consider going for a measurement cluster [See https://docs.green-coding.io/docs/cluster/installation/]'),
    (check_systemd_timers, Status.WARN, 'systemd timers', 'Unexpected systemd timers are active. These can create interference during measurements. Disable or remove them for reliable cluster benchmarks'),
    (check_snap_refresh_held, Status.WARN, 'snap refresh held', 'snapd is installed and automatic snap refreshes are not held indefinitely. snapd refreshes snaps on its own internal schedule (not a systemd timer), which can create interference during measurements. Hold them with "sudo snap refresh --hold", stop snapd ("sudo systemctl mask --now snapd.service snapd.socket") or uninstall snapd'),
    (check_cron_files, Status.WARN, 'cron files', 'Active cron files found in /var/spool/cron or /etc/cron*. These can create interference during measurements. Disable or remove them for reliable cluster benchmarks'),
    (check_rapl_power_capping_package, Status.WARN, 'rapl power capping (package)', 'RAPL package domain power limit does not match the value configured in machine.rapl_power_capping.package. Verify that the system power cap is set correctly'),
    (check_rapl_power_capping_dram, Status.WARN, 'rapl power capping (dram)', 'RAPL DRAM domain power limit does not match the value configured in machine.rapl_power_capping.dram. Verify that the system power cap is set correctly'),
    (check_rapl_power_capping_psys, Status.WARN, 'rapl power capping (psys)', 'RAPL psys domain power limit does not match the value configured in machine.rapl_power_capping.psys. Verify that the system power cap is set correctly'),
    (check_docker_registry_url, Status.WARN, 'docker registry url', 'Docker registry mirror configuration does not match machine.docker_registry_url (set to false to require that no mirror is configured). Verify the Docker daemon registry-mirrors configuration'),
    (check_cpu_cores, Status.WARN, 'cpu core count', 'CPU core count does not match machine.cpu_cores. Check for hot-plug events or unexpected SMT/HT state changes'),
    (check_dram, Status.WARN, 'dram size', 'Total RAM does not match machine.dram_gb. A DIMM may have failed or been removed/added'),
    (check_usb_devices, Status.WARN, 'usb devices', 'An unexpected USB device is connected. Review the machine.usb_devices allowlist and remove or account for the new device'),
    (check_pci_devices, Status.WARN, 'pci devices', 'An unexpected PCI device is present. Review the machine.pci_devices allowlist and remove or account for the new card'),
    (check_display, Status.WARN, 'display', 'The display in machine.display is not available, has a different default screen or its screens do not match machine.display.screens (missing, changed resolution or unknown screen). Make sure the GMT user is automatically logged into a graphical session after every reboot and check the screen settings. With machine.display set to false a running X11 or Wayland display was found instead (stop the display manager / graphical session for headless measurements), /proc/net/unix could not be read or the sockets in the /run/user/<uid> directory of another user could not be checked for a Wayland display (log out that user or run the check with access to the directory)'),
    (check_monitors, Status.WARN, 'monitors', 'The connected monitors do not match machine.monitors (set to false to require that no monitor is connected). Check which monitors are plugged in via /sys/class/drm/card*-*/status'),
    (check_cpu_governor, Status.WARN, 'cpu governor', 'At least one CPU core is not using the expected scaling governor set in machine.cpu_governor (set to false to require that no scaling governor is active). This can cause significant measurement variance'),
    (check_cpu_smt, Status.WARN, 'cpu smt', 'Hyper-Threading / SMT state does not match machine.cpu_smt. This affects core count and benchmark reproducibility'),
    (check_cpu_turbo_boost, Status.WARN, 'cpu turbo boost', 'CPU turbo boost state does not match machine.cpu_turbo_boost. Unexpected boost can cause power and timing variance in measurements'),
    (check_cpu_frequency, Status.WARN, 'cpu frequency', 'At least one CPU core is running outside ±10 MHz of the frequency set in machine.cpu_frequency_mhz. Verify that CPU frequency scaling is locked correctly'),
    (check_cpu_scaling_driver, Status.WARN, 'cpu scaling driver', 'CPU scaling driver does not match machine.cpu_scaling_driver (set to false to require that no scaling driver is active). A different driver may apply different power and frequency policies'),
    (check_utf_encoding, Status.ERROR, 'utf file encoding', 'Your system encoding is not set to utf-8. This is needed as we need to parse console output'),
    (check_swap_disabled, Status.WARN, 'swap disabled', 'Your system uses a swap filesystem. This can lead to very instable measurements. Please disable swap'),
    (check_kernel_watchdog, Status.WARN, 'kernel watchdog disabled', 'A kernel lockup watchdog (kernel.watchdog / nmi_watchdog / soft_watchdog) is active. These periodically fire NMIs/interrupts and can create noise in measurements. Disable via sysctl for reliable benchmarking'),
    (check_kernel_tainted, Status.WARN, 'kernel not tainted', 'The kernel is tainted by an unexpected event or a dangerous user intervention (only F/S/R/M/B/U/D/A/W/L/K/N/J are reported). Common causes: S = a process wrote to an MSR via /dev/cpu/*/msr or microcode was late-loaded, M = machine check, W = kernel warning, D = oops, L = soft lockup, F/R = module force-loaded/-unloaded, K = live patch applied, N = KUnit test ran. The taint persists until reboot. Check dmesg and see https://docs.kernel.org/admin-guide/tainted-kernels.html'),
    (check_noise_interrupts, Status.WARN, 'noise interrupts', NOISE_INTERRUPTS_MESSAGE),
    (check_edac_errors, Status.WARN, 'edac memory errors', EDAC_ERRORS_MESSAGE),
    (check_package_throttle_count, Status.WARN, 'package thermal throttling', PACKAGE_THROTTLE_COUNT_MESSAGE),
    (check_package_power_limit_count, Status.WARN, 'package power limit throttling', PACKAGE_POWER_LIMIT_COUNT_MESSAGE),
    (check_tty_attached, Status.WARN, 'tty attached', 'GMT runs with a TTY attached. This will create relevant overhead. This is usually what you want in local development, but for undisturbed measurements consider going for a measurement cluster [See https://docs.green-coding.io/docs/cluster/installation/]'),
    (check_ssh_session, Status.WARN, 'ssh session active', 'An active SSH session was detected on this machine. Remote sessions can add CPU/network noise and scheduler interference to measurements. This is usually fine in local development, but for undisturbed measurements consider going for a measurement cluster [See https://docs.green-coding.io/docs/cluster/installation/]'),
    (check_other_login_sessions, Status.WARN, 'other login sessions', 'There are login sessions on this machine other than the one GMT runs in (local console, graphical or remote, also of the GMT user itself). Their processes can create noise during measurements and nobody should use a measurement machine while it measures. Only if machine.display is configured, the graphical sessions of the GMT user are allowed. Check with "loginctl list-sessions" and "who" and close these sessions'),
)

end_checks = (
    (check_suspend, Status.ERROR, 'system suspend', 'System has gone into suspend during measurement. This will skew all measurement data. If GMT shall ever be able to correctly account for suspend states please note that metric providers must support CLOCK_BOOTIME. See https://github.com/green-coding-solutions/green-metrics-tool/pull/1229 for discussion'),
    (check_steal_time, Status.ERROR, 'cpu steal time', 'The CPU has accounted steal time. This means the measurement could have been interrupted and / or the VM that you are running in halted. This will lead to broken measurement data as time jumps can occur'),
    (check_guest_time, Status.ERROR, 'cpu guest time', 'The CPU has accounted guest time. This means this machine itself ran a virtual CPU for a guest OS during the measurement, which can steal CPU cycles from GMT and lead to broken measurement data as time jumps can occur'),
    (check_ssh_session, Status.WARN, 'ssh session active', 'An active SSH session was detected on this machine. Remote sessions can add CPU/network noise and scheduler interference to measurements. This is usually fine in local development, but for undisturbed measurements consider going for a measurement cluster [See https://docs.green-coding.io/docs/cluster/installation/]'),
    (check_other_login_sessions, Status.WARN, 'other login sessions', 'There are login sessions on this machine other than the one GMT runs in (local console, graphical or remote, also of the GMT user itself). Their processes can create noise during measurements and nobody should use a measurement machine while it measures. Only if machine.display is configured, the graphical sessions of the GMT user are allowed. Check with "loginctl list-sessions" and "who" and close these sessions'),
    (check_noise_interrupts, Status.WARN, 'noise interrupts', NOISE_INTERRUPTS_MESSAGE),
    (check_edac_errors, Status.WARN, 'edac memory errors', EDAC_ERRORS_MESSAGE),
    (check_package_throttle_count, Status.WARN, 'package thermal throttling', PACKAGE_THROTTLE_COUNT_MESSAGE),
    (check_package_power_limit_count, Status.WARN, 'package power limit throttling', PACKAGE_POWER_LIMIT_COUNT_MESSAGE),
) + tuple(
    # Machine state checks from the start that can silently change while the measurement runs
    # (e.g. a power cap or governor written by another process). Same severity and message as at the start.
    next(check for check in start_checks if check[0] is func) for func in (
        check_cpu_governor,
        check_cpu_scaling_driver,
        check_cpu_turbo_boost,
        check_cpu_smt,
        check_cpu_cores,
        check_rapl_power_capping_package,
        check_rapl_power_capping_dram,
        check_rapl_power_capping_psys,
        check_ntp,
        check_swap_disabled,
        check_kernel_watchdog,
        check_kernel_tainted,
        check_usb_devices,
        check_pci_devices,
        check_display,
        check_monitors,
    )
)


# Value of --dev-no-system-checks / ScenarioRunner(dev_no_system_checks=...) when the switch is
# given with no argument (argparse nargs='?' const) - means "disable every check", as opposed to a
# comma-separated string/collection of individual check names to disable just those.
ALL_CHECKS_SENTINEL = 'ALL'


def normalize_disabled_checks(value):
    # True / False: disable every check / disable nothing - the switch's original, all-or-nothing
    # behavior, kept for the CLI's no-argument form and for existing boolean callers (e.g.
    # lib/job/run.py's user._capabilities['measurement']['dev_no_system_checks']).
    if value is True or value == ALL_CHECKS_SENTINEL:
        return True
    if value is False or value is None:
        return False

    # Anything else must name specific checks to disable - either a comma-separated string (CLI)
    # or a list of names (direct ScenarioRunner(...) kwarg) - and must not be empty, since an empty
    # value here is almost certainly a mistake rather than a deliberate "disable nothing" (that's
    # what omitting the switch / passing False is for).
    if isinstance(value, str):
        if not value.strip():
            raise ValueError('--dev-no-system-checks was given an empty string. Omit the switch entirely to run every check, or pass a comma-separated list of check names to disable specific ones.')
        names = {name.strip() for name in value.split(',') if name.strip()}
        if not names:
            raise ValueError('--dev-no-system-checks must include at least one check name.')
    elif isinstance(value, list):
        if not value:
            raise ValueError('dev_no_system_checks was given an empty list. Pass False to run every check, or a non-empty list of check names to disable specific ones.')
        names = set(value)
    else:
        raise ValueError(f"dev_no_system_checks must be True, False, a comma-separated string, or a list of check names - got {type(value).__name__}: {value!r}")

    # Validated here, once, rather than in system_check() - that runs twice per measurement (once
    # for mode='start', once for mode='end'), so checking there would walk the registry twice for
    # no reason since disabled_checks never changes between those two calls.
    unknown = names - {check[0].__name__ for check in (start_checks + end_checks)}
    if unknown:
        raise ValueError(f"Unknown check name(s) passed to --dev-no-system-checks: {', '.join(sorted(unknown))}")

    return names


def system_check(mode='start', system_check_threshold=3, disabled_checks=None, run_duration=None):
    print(TerminalColors.HEADER, f"\nRunning System Checks - Mode: {mode}", TerminalColors.ENDC)
    warnings = []

    # The root script results are cached within one check pass only. The end pass must re-read
    # them, otherwise e.g. a RAPL power limit changed during the run would go unnoticed.
    _get_sudo_check_results.cache_clear()

    if mode == 'start':
        checks = start_checks
    elif mode == 'end':
        checks = end_checks
    else:
        raise ValueError('Unknown mode for system check:', mode)

    if disabled_checks:
        # Names are already validated against the full check registry by normalize_disabled_checks()
        # at ScenarioRunner construction time, so nothing here can be unknown.
        checks = tuple(check for check in checks if check[0].__name__ not in disabled_checks)

    if not checks:
        return warnings

    max_key_length = max(len(key[2]) for key in checks)

    for check in checks:
        retval = None
        try:
            retval = check[0](run_duration=run_duration)
        except ConfigurationCheckError as exp:
            raise exp
        finally:
            formatted_key = check[2].ljust(max_key_length)

            # A check fails either by returning False (no concrete offending value to report)
            # or by returning that value as a string (anything except the NOT_CONFIGURED /
            # NOT_IMPLEMENTED sentinels, which are also strings but are handled as skips below).
            failed = retval is False or (
                isinstance(retval, str) and retval not in (NOT_CONFIGURED, NOT_IMPLEMENTED)
            )
            message = f"{check[3]} (Value: {retval})" if failed and isinstance(retval, str) else check[3]

            if retval is NOT_CONFIGURED:
                output = f"{TerminalColors.OKCYAN}INFO{TerminalColors.ENDC} (Skipped: not configured in config.yml)"
            elif retval is NOT_IMPLEMENTED:
                output = f"{TerminalColors.OKCYAN}INFO{TerminalColors.ENDC} (Skipped: not implemented on this platform)"
            elif not failed:
                output = f"{TerminalColors.OKGREEN}OK{TerminalColors.ENDC}"
            else:
                if check[1] == Status.WARN:
                    output = f"{TerminalColors.WARNING}WARN{TerminalColors.ENDC} ({message})"
                    warnings.append(message)
                elif check[1] == Status.INFO:
                    output = f"{TerminalColors.OKCYAN}INFO{TerminalColors.ENDC} ({message})"
                else:
                    output = f"{TerminalColors.FAIL}ERROR{TerminalColors.ENDC}"

            exc_type, _, _ = sys.exc_info()
            if exc_type is not None:
                output = f"{TerminalColors.FAIL}EXCEPTION{TerminalColors.ENDC}"

            print(f"Checking {formatted_key} : {output}")

            if failed and check[1].value >= system_check_threshold:
                # Error needs to raise
                raise ConfigurationCheckError(message, check[1], check[0].__name__)

    return warnings
