#!/usr/bin/env python3

import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

import re
import signal
import time
import subprocess
import json
import argparse
from pathlib import Path

from lib.job.run import RunJob
from lib.job.email_simple import EmailSimpleJob
from lib.global_config import GlobalConfig
from lib.db import DB
from lib.repo_info import get_repo_info
from lib import validate
from lib.temperature import get_temperature
from lib import error_helpers
from lib import utils
from lib.process_isolation import run_isolated
from lib.configuration_check_error import ConfigurationCheckError, Status, TemperatureException

STATUS_LIST = (
    'cooldown',
    'warmup',
    'configuration_error',
    'job_no',
    'job_start',
    'job_error',
    'job_interrupt',
    'job_end',
    'maintenance_start',
    'maintenance_end',
    'maintenance_error',
    'measurement_control_start',
    'measurement_control_end',
    'measurement_control_error',
    'reboot',
    'suspend',
    'poweroff',
)

GMT_ROOT_DIR = Path(__file__).resolve().parent.parent

class ClientEnd(Exception):
    pass

def set_status(status_code, data=None, run_id=None):
    config = GlobalConfig().config # pylint: disable=redefined-outer-name

    if not hasattr(set_status, "last_status"):
        set_status.last_status = status_code  # static variable
    elif set_status.last_status == status_code:
        return # no need to update status, if it has not changed since last time
    set_status.last_status = status_code

    if status_code not in STATUS_LIST:
        raise ValueError(f"Status code not valid: '{status_code}'. Should be in: {STATUS_LIST}")

    query = """
        INSERT INTO
            client_status (status_code, machine_id, data, run_id)
        VALUES (%s, %s, %s, %s)
    """
    params = (status_code, config['machine']['id'], data, run_id)
    DB().query(query=query, params=params)

    query = """
        UPDATE machines
        SET status_code=%s, base_temperature=%s, jobs_processing=%s, gmt_hash=%s, gmt_timestamp=%s, configuration=%s
        WHERE id = %s
    """

    gmt_hash, gmt_timestamp = get_repo_info(GMT_ROOT_DIR)

    params = (
        status_code,
        config['machine']['base_temperature_value'], config['cluster']['client']['jobs_processing'],
        gmt_hash, gmt_timestamp,
        json.dumps(utils.sanitize_config({'measurement': config['measurement'], 'machine': config['machine'], 'cluster': config['cluster']})),
        config['machine']['id'],

    )
    DB().query(query=query, params=params)

def update_current_temperature():
    config = GlobalConfig().config # pylint: disable=redefined-outer-name

    chip = config['machine'].get('base_temperature_chip')
    feature = config['machine'].get('base_temperature_feature')
    if not chip or not feature:
        return # temperature monitoring not configured for this machine — skip

    current_temperature = get_temperature(chip, feature)
    DB().query('UPDATE machines SET current_temperature=%s WHERE id = %s', params=(current_temperature, config['machine']['id']))

def reboot_if_uptime_exceeded(reboot_after_s):
    config = GlobalConfig().config # pylint: disable=redefined-outer-name

    if type(reboot_after_s) is not int: # pylint: disable=unidiomatic-typecheck - # cannot be isinstance as True is subclass
        error_helpers.log_error('Wrong type configured for reboot_after_s. Must be int', type=type(reboot_after_s), machine=config['machine']['description'])
        return

    if not reboot_after_s:
        return

    with open('/proc/uptime', encoding='UTF-8') as f:
        uptime_seconds = float(f.read().split()[0])

    if uptime_seconds > reboot_after_s:
        print(f"Uptime {uptime_seconds:.0f}s exceeds reboot_after_seconds {reboot_after_s}s. Rebooting...")
        systemctl_change_state('reboot')

def systemctl_change_state(state, wait=False):
    subprocess.check_output(['sync'], encoding='UTF-8', errors='replace')
    set_status(state)
    if wait:
        time.sleep(60)
    subprocess.check_output(['/usr/bin/sudo', '/usr/bin/systemctl', state], encoding='UTF-8', errors='replace')
    raise ClientEnd(f'Machine state change to {state} requested')


def do_maintenance(force_os_update=False):
    config = GlobalConfig().config # pylint: disable=redefined-outer-name

    set_status('maintenance_start')

    python_realpath = Path('/usr/bin/python3').resolve(strict=True) # bc typically symlinked to python3.12 or similar

    maintenance_cmd = ['/usr/bin/sudo', python_realpath.as_posix(), '-I', '-B', '-S', Path('/usr/local/bin/green-metrics-tool/maintenance.py').resolve(strict=True).as_posix()]

    # first we need to determine if an apt update is also necessary. We only want to update once a day
    now = time.time()
    if not config['cluster']['client']['update_os_packages']:
        print('Cluster OS Package updates are disabled. Skipping in maintenance ...')
    elif force_os_update:
        # A previous maintenance failed. history.log may have been touched by an aborted / incomplete update, so it cannot be trusted
        print("Previous maintenance failed. Forcing OS package update in maintenance")
        maintenance_cmd.append('--update-os-packages')
    elif (not Path('/var/log/apt/history.log').exists()) or ((now - Path('/var/log/apt/history.log').stat().st_mtime) > 86400):
        print("history.log is older than 24 hours. Updating OS packages in maintenance")
        maintenance_cmd.append('--update-os-packages')
    else:
        print("history.log is still newer than 24 hours. Skipping OS updates in maintenance ...")

    # maintenance.py runs as root, so systemd --user cannot signal it when the service is stopped and it would outlive
    # the unit. The sudo process however keeps our real uid, so we may signal it and it relays SIGTERM to maintenance.py,
    # which then aborts its current step. We must wait for that, because systemd SIGKILLs all remaining processes of
    # the unit as soon as we exit, and a SIGKILLed sudo would orphan maintenance.py.
    # Stop signals are therefore only recorded and forwarded here instead of raising. Raising would interrupt the read of
    # the maintenance output and lose what was already consumed, incl. possibly the updated apt packages markers.
    stop_signal = None
    maintenance_process = None

    def forward_stop_signal(signum, frame): # pylint: disable=unused-argument
        nonlocal stop_signal
        if stop_signal is None:
            stop_signal = signum
            print('Stop requested. Aborting maintenance ...')
        if maintenance_process is not None:
            maintenance_process.send_signal(signal.SIGTERM)

    previous_handlers = {signum: signal.signal(signum, forward_stop_signal) for signum in (signal.SIGINT, signal.SIGTERM)}
    try:
        with subprocess.Popen(
            maintenance_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, # put both in one stream
            encoding='UTF-8',
            errors='replace',
        ) as ps:
            maintenance_process = ps
            if stop_signal is not None: # arrived while the process was being started
                ps.send_signal(signal.SIGTERM)
            stdout, _ = ps.communicate()
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)

    if stop_signal is not None:
        # An OS package upgrade is never aborted halfway, so it may have completed in the meantime
        if record_updated_apt_packages(stdout):
            # The reboot that the normal path does after an upgrade cannot happen while stopping. Do it on next start
            DB().query('UPDATE machines SET needs_revalidation = true, needs_reboot = true WHERE id = %s', params=(config['machine']['id'],))
        raise ClientEnd(f"{signal.Signals(stop_signal).name} received during maintenance")

    if ps.returncode != 0:
        set_status('maintenance_error')
        error_helpers.log_error('Cluster maintenance failed', stdout=stdout, machine=config['machine']['description'])
        return False # caller handles back-off and retry

    set_status('maintenance_end', data=stdout)

    if record_updated_apt_packages(stdout):
        return True # must run validation workload again. New packages installed

    return None

def record_updated_apt_packages(maintenance_stdout):
    config = GlobalConfig().config # pylint: disable=redefined-outer-name

    if updated_apt_packages := re.findall(r'<<<< UPDATED APT PACKAGES >>>>\n(.*)\n<<<< END UPDATED APT PACKAGES >>>>', maintenance_stdout, re.DOTALL):
        updated_apt_packages_list = updated_apt_packages[0].split('\n')
        DB().query('INSERT INTO cluster_changelog (message, machine_id) VALUES (%s, %s)', params=(updated_apt_packages_list, config['machine']['id']))
        return True

    return False

def do_measurement_control():
    config = GlobalConfig().config # pylint: disable=redefined-outer-name
    cwl = config['cluster']['client']['control_workload']

    set_status('measurement_control_start')
    # run in child process so that memory used by the measurement is handed back to the OS afterwards
    # and does not inflate the GMT Overhead of all following measurements. See lib/process_isolation.py
    run_id = run_isolated(validate.run_workload, cwl['name'], cwl['uri'], cwl['filename'], cwl['branch'])
    set_status('measurement_control_end')

    try:
        # also isolated, as the statistics pull in numpy / scipy, which should not stay loaded in the client
        message = run_isolated(validate.validate_workload, cwl, config['machine']['id'], expected_run_id=run_id)
        print('validate_workload returned:\n', '\n'.join(message))
        if config['cluster']['client']['send_control_workload_status_mail'] and config['admin']['notification_email']:
            EmailSimpleJob.insert(
                user_id=0, # User 0 is the [GMT-SYSTEM] user
                email=config['admin']['notification_email'],
                name=f"{config['machine']['description']} is operating normally. Control workload within limits.",
                message='\n'.join(message)
            )

    except Exception as exc: # pylint: disable=broad-except

        set_status('measurement_control_error')
        error_helpers.log_error('Workload Validation Failed: ',
            exception=exc,
            details=f"Please check under {config['cluster']['metrics_url']}/timeline.html?uri={cwl['uri']}&branch={cwl['branch']}&filename={cwl['filename']}&machine_id={config['machine']['id']}",
            name='Measurement control Workload (on boot)',
            machine=config['machine']['description'],
        )

        if isinstance(exc, ClientEnd):
            # We want to abort processing and bubble up exception in case of restart
            raise

        # the process will now go to sleep for 'time_between_control_workload_validations''
        # This is as long as the next validation is needed and thus it will loop
        # endlessly in validation until manually handled, which is what we want.
        time.sleep(config['cluster']['client']['time_between_control_workload_validations'])

def handle_temperature_exception(exc, temperature_errors, temperature_cooldown_time): # pylint: disable=redefined-outer-name
    config = GlobalConfig().config # pylint: disable=redefined-outer-name

    if temperature_errors >= 10:
        error_helpers.log_error('Temperature could not be stabilized in time. Please check logs ...', current_temperature=exc.temperature, base_temperature=config['machine']['base_temperature_value'], machine=config['machine']['description'])
        temperature_errors = 0 # reset counter, so logs don't pollute

    if exc.direction == 'hot':
        print(f"Machine is still too hot: {exc.temperature}°. Sleeping for 1 minute")
        set_status('cooldown', data=str(exc))
        temperature_cooldown_time += 60
        temperature_errors += 1
        time.sleep(60)
    else:
        print(f"Machine is too cool: {exc.temperature}°. Warming up and retrying")
        set_status('warmup', data=str(exc))
        temperature_errors += 1
        subprocess.check_output('for i in $(seq $(nproc)); do yes > /dev/null & done', shell=True, encoding='UTF-8', errors='replace')
        time.sleep(300)
        subprocess.check_output(['killall', 'yes'], encoding='UTF-8', errors='replace')

    return temperature_errors, temperature_cooldown_time

def handle_sigterm(signum, frame): # pylint: disable=unused-argument
    # systemd sends SIGTERM on stop/restart.
    raise ClientEnd('SIGTERM received')

if __name__ == '__main__':

    parser = argparse.ArgumentParser()
    parser.add_argument('--testing', action='store_true', help='End after processing one run for testing')
    parser.add_argument('--config-override', type=str, help='Override the configuration file with the passed in yml file. Supply full path.')

    args = parser.parse_args()

    if args.config_override is not None:
        if args.config_override[-4:] != '.yml':
            parser.print_help()
            error_helpers.log_error('Config override file must be a yml file', machine=GlobalConfig().config['machine']['description'])
            sys.exit(1)
        GlobalConfig(config_location=args.config_override) # will create a singleton and subsequent calls will retrieve object with altered default config file

    config = GlobalConfig().config

    try:
        validate.check_control_workload_config(config['cluster']['client']['control_workload'])
    except validate.ValidationWorkloadConfigError as exc:
        error_helpers.log_error('Control workload config is invalid', exception=exc, machine=config['machine']['description'])
        sys.exit(1)

    needs_revalidation = False
    last_24h_maintenance = None
    maintenance_failed = False # when True next maintenance always runs in full incl. OS updates
    temperature_errors = 0
    temperature_cooldown_time = 0

    try:
        signal.signal(signal.SIGTERM, handle_sigterm)

        result = DB().fetch_one('SELECT needs_revalidation, needs_reboot FROM machines WHERE id = %s', params=(config['machine']['id'],), fetch_mode='dict')
        if result and result['needs_revalidation']:
            needs_revalidation = True

        if not args.testing and result and result['needs_reboot']:
            print('OS packages were upgraded during a stopped maintenance, but no reboot happened yet. Rebooting before validation ...')
            # reset before rebooting, as the client cannot tell afterwards whether the reboot happened
            DB().query('UPDATE machines SET needs_reboot = false WHERE id = %s', params=(config['machine']['id'],))
            systemctl_change_state('reboot')

        while True:
            if not args.testing:
                update_current_temperature()

            # run forced maintenance with maintenance every 24 hours
            if not args.testing and (last_24h_maintenance is None or (time.monotonic() - last_24h_maintenance) > 43200): # every 12 hours
                maintenance_result = do_maintenance(force_os_update=maintenance_failed)
                maintenance_failed = maintenance_result is False
                if maintenance_failed:
                    time.sleep(600)
                    continue # retry maintenance. Do not run jobs on a machine with failed maintenance
                if maintenance_result: # returns True if packages where installed and then we must do revalidation and reboot
                    DB().query('UPDATE machines SET needs_revalidation = true WHERE id = %s', params=(config['machine']['id'],))
                    systemctl_change_state('reboot')
                last_24h_maintenance = time.monotonic()

            if not args.testing and (needs_revalidation or validate.is_validation_needed(config['machine']['id'], config['cluster']['client']['time_between_control_workload_validations'])):
                try:
                    do_measurement_control()
                    DB().query('UPDATE machines SET needs_revalidation = false WHERE id = %s', params=(config['machine']['id'],))
                    needs_revalidation = False # reset as measurement control has run. even if failed
                    temperature_errors = 0
                    temperature_cooldown_time = 0
                except TemperatureException as exc:
                    temperature_errors, temperature_cooldown_time = handle_temperature_exception(exc, temperature_errors, temperature_cooldown_time)

                continue # restart loop to see if other periodic checks are now necessary

            job = RunJob.get_job() # assigned as late as possible so an interrupt during maintenance/measurement-control above isn't misattributed to a job that hasn't started yet
            if job and job.check_job_running():
                error_helpers.log_error('Job is still running. This is usually an error case! Continuing for now ...', machine=config['machine']['description'])
                if not args.testing:
                    time.sleep(config['cluster']['client']['sleep_time_no_job'])
                continue # restart loop to see if other periodic checks are now necessary

            if job:
                set_status('job_start', run_id=job._run_id)
                try:
                    try:
                        # run in child process so that memory used by the measurement, its post-processing and the
                        # optimization reporters is handed back to the OS afterwards and does not inflate the
                        # GMT Overhead of all following measurements. See lib/process_isolation.py
                        run_isolated(job.process)
                    finally:
                        job.load_run_id() # run_id was only set on the job object in the child process
                    if temperature_cooldown_time > 0:
                        DB().query('UPDATE machines SET cooldown_time_after_job=%s WHERE id = %s', params=(temperature_cooldown_time, config['machine']['id']))
                    temperature_errors = 0
                    temperature_cooldown_time = 0
                    set_status('job_end', run_id=job._run_id)
                except TemperatureException as exc:
                    temperature_errors, temperature_cooldown_time = handle_temperature_exception(exc, temperature_errors, temperature_cooldown_time)
                except ConfigurationCheckError as exc:
                    # ConfigurationChecks indicate that before the job ran, some setup with the machine was incorrect.
                    # So we soft-fail here with sleeps
                    raise exc
                except Exception as exc: # pylint: disable=broad-except
                    set_status('job_error', data=str(exc), run_id=job._run_id)
                    exc_stdout = None
                    if hasattr(exc, 'stdout'):
                        exc_stdout = exc.stdout
                    elif hasattr(exc, 'output'):
                        exc_stdout = exc.output

                    error_helpers.log_error('Job processing in cluster failed (client.py)',
                        exception_context=exc.__context__,
                        last_exception=exc,
                        stdout=exc_stdout,
                        stderr=(exc.stderr if hasattr(exc, 'stderr') else None),
                        run_id=job._run_id,
                        name=job._name,
                        url=job._url,
                        filename=job._filename,
                        usage_scenario_variables=job._usage_scenario_variables,
                        branch=job._branch,
                        machine=config['machine']['description'],
                        user_id=job._user_id,
                    )

                    # reduced error message to client, but only if no ConfigurationCheckError
                    if job._email:
                        EmailSimpleJob.insert(
                            user_id=job._user_id,
                            email=job._email,
                            name='Measurement Job on Green Metrics Tool Cluster failed',
                            message=f"Run-ID: {job._run_id}\nName: {job._name}\nMachine: {job._machine_description}\n\nDetails can also be found in the log under: {config['cluster']['metrics_url']}/stats.html?id={job._run_id}\n\nError message: {exc.__context__}\n{exc}\n\nStdout:{exc.stdout if hasattr(exc, 'stdout') else None}\nStderr:{exc.stderr if hasattr(exc, 'stderr') else None}\n"
                        )

                    if isinstance(exc, ClientEnd):
                        # We want to abort processing and bubble up exception in case of restart
                        raise

                finally:
                    # run periodic maintenance between every run, but not if we are shutting down anyway
                    if not args.testing and not isinstance(sys.exc_info()[1], (ClientEnd, KeyboardInterrupt)):
                        maintenance_result = do_maintenance(force_os_update=maintenance_failed)
                        maintenance_failed = maintenance_result is False
                        if maintenance_failed:
                            time.sleep(600) # back-off so that the retry does not hit the same transient error immediately
                            last_24h_maintenance = None # forces retry at top of the loop before next job is picked
                        else:
                            if maintenance_result: # returns True if packages where installed and then we must do revalidation and reboot
                                DB().query('UPDATE machines SET needs_revalidation = true WHERE id = %s', params=(config['machine']['id'],))
                                systemctl_change_state('reboot')
                            last_24h_maintenance = time.monotonic()

            else:
                set_status('job_no')

                if not args.testing:
                    if config['cluster']['client']['reboot_after_seconds']: # 0 will also resolve to false, which is what we want
                        reboot_if_uptime_exceeded(config['cluster']['client']['reboot_after_seconds'])

                    if config['cluster']['client']['shutdown_on_job_no']:
                        systemctl_change_state(config['cluster']['client']['shutdown_on_job_no'], wait=True) # sleep before going to suspend to allow logins to cluster when systems are fresh rebooted for maintenance

                    time.sleep(config['cluster']['client']['sleep_time_no_job'])

            if args.testing:
                print('Successfully ended testing run of client.py')
                break


    except ClientEnd:
        print('Client.py shutting down')

    except ConfigurationCheckError as exc:
        # ConfigurationChecks indicate that before the job ran, some setup with the machine was incorrect.
        # This can also happen in workload validation control and is not job related per se. So we catch here
        set_status('configuration_error', data=str(exc))

        if exc.status == Status.WARN: # Warnings is something like CPU% too high. Here short sleep
            sleep_duration=600 # seconds = 5 Min
            error_helpers.log_error('Processing in cluster failed (client.py)',
                exception_context=exc.__context__,
                last_exception=exc,
                status=exc.status,
                machine=config['machine']['description'],
                sleep_duration=sleep_duration,
            )
        else: # Hard fails won't resolve on it's own. We sleep until next cluster validation
            sleep_duration=config['cluster']['client']['time_between_control_workload_validations']
            error_helpers.log_error('Processing in cluster failed (client.py)',
                exception_context=exc.__context__,
                last_exception=exc,
                status=exc.status,
                machine=config['machine']['description'],
                sleep_duration=sleep_duration,
            )

        if not args.testing:
            time.sleep(sleep_duration)

    except BaseException as exc: # pylint: disable=broad-except
        exc_stdout = None
        if hasattr(exc, 'stdout'):
            exc_stdout = exc.stdout
        elif hasattr(exc, 'output'):
            exc_stdout = exc.output

        error_helpers.log_error(f'Processing in {__file__} failed.',
            exception_context=exc.__context__,
            last_exception=exc,
            machine=config['machine']['description'],
            stdout=exc_stdout,
            stderr=(exc.stderr if hasattr(exc, 'stderr') else None),
        )

    finally:
        DB.shutdown_if_initialized()
