import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

import os
os.environ.clear() # we do not want any of these values to ever be accessed or influence our scripts

import time
import signal
import subprocess

# This script already runs as root (client.py calls it via sudo), so the commands are started directly and not via sudo.
# With sudo in between, a kill on abort would only hit sudo (SIGKILL cannot be relayed and with use_pty the command lives
# in another session) and leave the command orphaned. Since os.environ is cleared, we must supply a fixed PATH ourselves,
# which shell based tools (e2scrub_all, logrotate scripts, dpkg maintainer scripts) need. Root-writeable directories only.
COMMAND_ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin'}

class MaintenanceAbort(BaseException): # BaseException so that it is not swallowed by generic exception handlers
    pass

_abort_signal = None # first stop signal received
_defer_abort = False # True while a step runs that must never be interrupted halfway

def handle_stop_signal(signum, frame): # pylint: disable=unused-argument
    # client.py relays SIGTERM via sudo when the green-coding-client service is stopped. systemd may additionally send SIGINT.
    # We only act on the first signal, so that a second one cannot interrupt the cleanup of the aborted step.
    global _abort_signal # pylint: disable=global-statement
    if _abort_signal is not None:
        return
    _abort_signal = signum
    if not _defer_abort:
        raise MaintenanceAbort(f"Signal {signal.Signals(signum).name} received")

def run_command(command, timeout=None, env=None, interruptible=True, discard_stderr=False):
    # Each command runs in its own session so that on abort / timeout we can kill it with all its children as one process group
    global _defer_abort # pylint: disable=global-statement
    # Stop signals stay deferred until the child is started and we are inside the block that cleans it up. Otherwise a
    # MaintenanceAbort raised while Popen is still constructing would skip the cleanup and leave the child running
    _defer_abort = True
    try:
        with subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=(subprocess.DEVNULL if discard_stderr else subprocess.STDOUT), # by default put both in one stream
            encoding='UTF-8',
            errors='replace',
            env=COMMAND_ENV | (env or {}),
            start_new_session=True,
        ) as ps:
            try:
                if interruptible:
                    _defer_abort = False
                    check_deferred_abort() # a stop that arrived while the child was being started
                stdout, _ = ps.communicate(timeout=timeout)
            except BaseException as exc: # timeout or MaintenanceAbort
                _defer_abort = True # a stop arriving now must not skip the SIGKILL escalation below
                os.killpg(ps.pid, signal.SIGTERM) # give the command the chance to clean up (e.g. apt partial lists)
                try:
                    stdout, _ = ps.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(ps.pid, signal.SIGKILL)
                    stdout, _ = ps.communicate()
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise RuntimeError(f"{command} timed out after {timeout}s: {stdout}") from exc
                raise
    finally:
        _defer_abort = False

    if ps.returncode != 0:
        raise RuntimeError(f"{command} failed: {stdout}")

    return stdout

def check_deferred_abort():
    if _abort_signal is not None:
        raise MaintenanceAbort(f"Signal {signal.Signals(_abort_signal).name} received")

def cleanup():
    # We can NEVER include non system packages here, as we rely on them all being writeable by root only.
    # This will only be true for non-venv pure system packages coming with the python distribution of the OS

    # always
    commands = [
        ['/usr/libexec/dpkg/dpkg-db-backup'],
        ['/sbin/e2scrub_all'],
        ['/sbin/fstrim', '--listed-in', '/etc/fstab:/proc/self/mountinfo', '--verbose', '--quiet-unsupported'],
        ['/usr/bin/systemd-tmpfiles', '--clean'],
        ['/usr/sbin/logrotate', '/etc/logrotate.conf'],
        ['/usr/bin/journalctl', '--flush']
    ]
    for command in commands:
        print('Running', command)
        run_command(command)

def sync_ntp():
    ## Update time
    # may throw exception, but we need to check if time sync calls work, as we do not know what the actual time is
    # Typically in cluster installations port 123 is blocked and a local time server is available. Thus the guard function here
    try:
        run_command(['/usr/bin/timedatectl', 'set-ntp', 'true']) # this will trigger immediate update
        time.sleep(20) # NTP daemon may need a while for DNS resolution and first poll
        ntp_status = run_command(['/usr/bin/timedatectl', '-a'])
        if 'System clock synchronized: yes' not in ntp_status or 'NTP service: active' not in ntp_status:
            raise RuntimeError('System clock could not be synchronized', ntp_status)
    finally:
        # we want NTP always off in clusters - also when sync failed or was aborted. Thus also not interruptible
        run_command(['/usr/bin/timedatectl', 'set-ntp', 'false'], interruptible=False)
    check_deferred_abort()

    time.sleep(2)
    ntp_status = run_command(['/usr/bin/timedatectl', '-a'])
    if 'System clock synchronized: yes' not in ntp_status:
        raise RuntimeError('System clock synchronization could not be synchronized', ntp_status)

    if 'NTP service: inactive' not in ntp_status:
        raise RuntimeError('System clock synchronization could not be turned off', ntp_status)

def update_os_packages():
    ## Do APT last, as we want to insert the Changelog
    apt_packages_upgrade = None

    run_command(['/usr/bin/apt', 'update'], timeout=180) # apt update must never hang indefinitely

    apt_packages_upgrade = run_command(['/usr/bin/apt', 'list', '--upgradeable'], discard_stderr=True).split('\n')[1:]

    if apt_packages_upgrade == ['']:
        apt_packages_upgrade = None
    else:
        # Never interrupted halfway: an aborted dpkg run leaves the system in a state that needs 'dpkg --configure -a'
        # and would make every following maintenance fail. A stop request is honored once the upgrade has finished.
        run_command(
            [
                '/usr/bin/apt',
                '-o', 'APT::Get::Always-Include-Phased-Updates=true',
                '-o', 'Dpkg::Options::=--force-confdef',
                '-o', 'Dpkg::Options::=--force-confold',
                '-o', 'Acquire::Retries=3',
                '-o', 'Acquire::http::ConnectTimeout=10',
                '-o', 'Acquire::https::ConnectTimeout=10',
                'full-upgrade', '-y'
            ],
            env={'DEBIAN_FRONTEND': 'noninteractive'},
            interruptible=False,
        )

    # Printed even if a stop was requested during the upgrade, so that client.py can still record the changelog and revalidation
    if apt_packages_upgrade:
        print('<<<< UPDATED APT PACKAGES >>>>')
        print(apt_packages_upgrade)
        print('<<<< END UPDATED APT PACKAGES >>>>')
    else:
        print('<<<< NO PACKAGES UPDATED - NO NEED TO RUN VALIDATION WORKLOAD >>>>')

    check_deferred_abort() # honor a stop that arrived during the non-interruptible upgrade

if __name__ == '__main__':
    signal.signal(signal.SIGTERM, handle_stop_signal)
    signal.signal(signal.SIGINT, handle_stop_signal)

    try:
        cleanup()
        sync_ntp()

        # not using argparse, which needs os.environ
        if len(sys.argv) > 1 and sys.argv[1] == '--update-os-packages':
            update_os_packages()
    except MaintenanceAbort as exc:
        print(f"Maintenance aborted: {exc}")
        sys.exit(1)
