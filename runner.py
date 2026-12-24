#!/usr/bin/env python3

import glob
import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

from lib.venv_checker import check_venv
check_venv() # this check must even run before __main__ as imports might not get resolved

import os
import re
import subprocess
import json
import uuid
from pathlib import Path

GMT_ROOT_DIR = os.path.dirname(os.path.abspath(__file__))

from lib.scenario_runner import ScenarioRunner
from lib import error_helpers
from lib import utils
from lib import system_checks
from lib.terminal_colors import TerminalColors
from lib.db import DB
from lib.global_config import GlobalConfig
from lib.secure_variable import SecureVariable

if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()

    parser.add_argument('--name', type=str, help='A name which will be stored to the database to discern this run from others')
    parser.add_argument('--uri', type=str, help='The URI to get the usage_scenario.yml from. Can be either a local directory or a remote git repository starting with http(s)://')
    parser.add_argument('--branch', type=str, help='Optionally specify the git branch when targeting a git repository')
    parser.add_argument('--commit-hash', type=str, help='Optionally specify a git commit hash to check out when using a remote repository to clone from')
    parser.add_argument('--filename', type=str, action='append', help='An optional alternative filename if you do not want to use "usage_scenario.yml". Multiple filenames can be provided (e.g. "--filename usage_scenario_1.yml --filename usage_scenario_2.yml"). Paths like ../usage_scenario.yml and wildcards like *.yml are supported. Duplicate filenames are allowed and will be processed multiple times.')
    parser.add_argument('--variable', action='append', help='Variable that will be replaced into the usage_scenario.yml file. Use multiple times for multiple variables. Variables named __GMT_VAR_SECRET_*__ are treated as secrets and are never stored or displayed in plaintext.')
    parser.add_argument('--carbon-simulation', type=str, help='The grid intensity when running the job. Can be an int which will be applied to the whole run, a list which will be sent to elephant or a uuid which will be used as simulation id for elephant.')
    parser.add_argument('--category', action='append', type=int, help='Category to store for this run. Use multiple times for multiple categories.')
    parser.add_argument('--commit-hash-folder', help='Use a different folder than the repository root to determine the commit hash for the run')
    parser.add_argument('--user-id', type=int, default=1, help='A user-ID the run shall be mapped to. Defaults to 1 (the default user)')
    parser.add_argument('--ssh-private-key', type=str, help='A filename path on your system that holds an SSH private key')
    parser.add_argument('--docker-credentials', type=str, help='Path to a JSON file with docker registry credentials: [{"registry":"...","username":"...","password":"..."}]')
    parser.add_argument('--config-override', type=str, help='Override the configuration file with the passed in yml file. Supply full path.')
    parser.add_argument('--file-cleanup', action='store_true', help='Delete all temporary files that the runner produced')
    parser.add_argument('--debug', action='store_true', help='Activate steppable debug mode')
    parser.add_argument('--allow-unsafe', action='store_true', help='Activate unsafe volume bindings, ports and complex environment vars')
    parser.add_argument('--verbose-provider-boot', action='store_true', help='Boot metric providers gradually')
    parser.add_argument('--full-docker-prune', action='store_true', help='Stop and remove all containers, build caches, volumes and images on the system')
    parser.add_argument('--docker-prune', action='store_true', help='Prune all unassociated build caches, networks volumes and stopped containers on the system')
    parser.add_argument('--iterations', type=int, default=1, help='Specify how many times each scenario should be run. Default is 1. With multiple files, all files are processed sequentially, then the entire sequence is repeated N times. Example: with files A.yml, B.yml and --iterations 2, the execution order is A, B, A, B.')

    # These switches do not alter proper measurements, but might result in data not being generated
    parser.add_argument('--skip-unsafe', action='store_true', help='Skip unsafe volume bindings, ports and complex environment vars')
    parser.add_argument('--skip-download-dependencies', action='store_true', help='Skip downloading GMT dependencies like Kaniko etc. Useful to speed up runs if your dependencies are up to date')
    parser.add_argument('--skip-mount-inspect', action='store_true', help='Do not determine the sizes of mounts (repository, relations, volumes and bind mounts). The mounts are still logged.')
    parser.add_argument('--optimizations', action='store_true', help='Run analysis after run to find possible optimizations.')

    # These switches may break or skew proper measurements or make them uncomparable due to missing info
    parser.add_argument('--dev-no-system-checks', nargs='?', const=system_checks.ALL_CHECKS_SENTINEL, default=False, help='Do not check the system if the GMT can run properly. Pass no argument to disable ALL checks, or a comma-separated list of check names (e.g. check_steal_time,check_utf_encoding) to disable only those.')
    parser.add_argument('--dev-flow-timetravel', action='store_true', help='Allows to repeat a failed flow or timetravel to beginning of flows or restart services.')
    parser.add_argument('--dev-no-metrics', action='store_true', help='Skips loading the metric providers. Runs will be faster, but you will have no metric')
    parser.add_argument('--dev-no-sleeps', action='store_true', help='Removes all sleeps. Resulting measurement data will be skewed.')
    parser.add_argument('--dev-no-phase-stats', action='store_true', help='Do not calculate phase stats.')
    parser.add_argument('--dev-cache-build', action='store_true', help='Checks if a container image is already in the local cache and will then not build it. Also doesn\'t clear the images after a run. Please note that skipping builds only works the second time you make a run since the image has to be built at least initially to work.')
    parser.add_argument('--dev-no-save', action='store_true', help='Will save no data to the DB. This implicitly activates --dev-no-phase-stats, --dev-no-metrics and disables --optimizations')
    parser.add_argument('--dev-stream-outputs', action='store_true', help='Stream the output of the container build and the called processes in flows and setup-commands to the terminal. Note that this disallows capturing of errors and build outputs in logs and error messages.')
    parser.add_argument('--dev-cache-repos', action='store_true', help='Do not clone repository and relations again but use the one already present on disk.')
    parser.add_argument('--dev-no-container-dependency-collection', action='store_true', help='Do not collect dependency information of started containers')
    parser.add_argument('--dev-no-resource-limits', action='store_true', help='Disable setting of resource limits per container')

    # Output settings
    parser.add_argument('--print-phase-stats', type=str, help='Prints the stats for the given phase to the CLI for quick verification without the Dashboard. Try "[RUNTIME]" as argument.')
    parser.add_argument('--print-phase-stats-table', type=str, nargs='?', const='[RUNTIME]', help='Same as --print-phase-stats, but renders the stats as an aligned table including max and min values. Defaults to the "[RUNTIME]" phase when supplied without a value. Pass an empty string to print all phases.')
    parser.add_argument('--print-logs', action='store_true', help='Prints the container and process logs to stdout')

    # Measurement settings
    parser.add_argument('--measurement-system-check-threshold', type=int, default=3, help='System check threshold when to issue warning and when to fail. When set on 3 runs will fail only on erros, when 2 then also on warnings and 1 also on pure info statements. Can be 1=INFO, 2=WARN or 3=ERROR')
    parser.add_argument('--measurement-pre-test-sleep', type=int, default=5, help='Override measurement pre-test sleep')
    parser.add_argument('--measurement-idle-duration', type=int, default=60, help='Override measurement idle duration')
    parser.add_argument('--measurement-baseline-duration', type=int, default=60, help='Override measurement baseline duration')
    parser.add_argument('--measurement-post-test-sleep', type=int, default=5, help='Override measurement post-test sleep')
    parser.add_argument('--measurement-phase-transition-time', type=int, default=1, help='Override measurement phase transition time')
    parser.add_argument('--measurement-wait-time-dependencies', type=int, default=60, help='Override measurement wait time for dependencies')
    parser.add_argument('--measurement-flow-process-duration', type=int, default=86400, help='Override measurement flow process duration')
    parser.add_argument('--measurement-total-duration', type=int, default=86400, help='Override measurement total duration')

    # intentionally not supported
    # parser.add_argument('--disabled-metric-providers', nargs='+', help='Override disabled metric providers') # user can just edit the config in CLI mode and using another args="+" for parsing CLI is flaky
    # parser.add_argument('--allowed-run-args', nargs='+', help='Override allowed run arguments to be passed to the docker container') # user can just go into --allow-unsafe and using another args="+" for parsing CLI is flaky

    runner = None
    args = None
    exit_code = 0

    args = parser.parse_args()

    if args.uri is None:
        parser.print_help()
        raise ValueError('Please supply --uri to get usage_scenario.yml from')

    if args.uri[0:8] == 'https://' or args.uri[0:7] == 'http://' or args.uri[0:6] == 'ssh://' or args.uri[0:4] == 'git@':
        print(TerminalColors.OKBLUE, '\nDetected supplied URL: ', utils.filter_sensitive_data(args.uri), TerminalColors.ENDC)
        run_type = 'URL'
    elif Path(args.uri).is_dir():
        print(TerminalColors.OKBLUE, '\nDetected supplied folder: ', args.uri, TerminalColors.ENDC)
        run_type = 'folder'
    else:
        parser.print_help()
        raise ValueError(f"Could not detect correct URI. Please use a local folder path or URL http(s):// : ; URI: {args.uri}")

    variables_dict = {}
    if args.variable:
        for var in args.variable:
            if not re.fullmatch(r'__GMT_VAR_[\w]+__=.*', var):
                raise ValueError(f"Usage Scenario variable ({var}) has invalid name. Format must be __GMT_VAR_[\\w]+__. Example: __GMT_VAR_EXAMPLE__")
            key, value = var.split('=', maxsplit=1)
            variables_dict[key] = value

    if args.config_override is not None:
        if args.config_override[-4:] != '.yml':
            parser.print_help()
            raise ValueError('Config override file must be a yml file')
        GlobalConfig(config_location=args.config_override)

    carbon_simulation_to_pass = None
    if args.carbon_simulation is not None:
        try:
            carbon_simulation_value = json.loads(args.carbon_simulation) # this will catch number and [...] lists
            if isinstance(carbon_simulation_value, int) and not isinstance(carbon_simulation_value, bool):
                carbon_simulation_value = [carbon_simulation_value]
            elif not (
                isinstance(carbon_simulation_value, list)
                and all(isinstance(v, int) and not isinstance(v, bool) for v in carbon_simulation_value)
            ):
                raise TypeError
            carbon_simulation_to_pass = carbon_simulation_value
        except (json.JSONDecodeError, TypeError):
            try:
                carbon_simulation_to_pass = str(uuid.UUID(args.carbon_simulation))
            except ValueError as exc:  # not a valid uuid
                raise ValueError('Could not parse --carbon-simulation value. Please provide either an integer, a list of integers or a uuid string.') from exc

    if args.dev_cache_repos and args.file_cleanup:
        raise ValueError('Cannot set both --dev-cache-repos and --file-cleanup as the latter will delete the cached file. Please choose one option.')

    # Use default filename if none provided
    filename_patterns = args.filename if args.filename else ['usage_scenario.yml']
    using_default_filename = not args.filename

    filenames = []
    for pattern in filename_patterns:
        if run_type == 'folder':
            # For local directories, look for files relative to the URI path
            search_pattern = os.path.join(args.uri, pattern)
            matches = glob.glob(search_pattern)
            # Convert absolute paths back to relative paths for ScenarioRunner
            valid_files = []
            for match in matches:
                if os.path.isfile(match):
                    # Convert absolute path back to relative path
                    relative_path = os.path.relpath(match, args.uri)
                    valid_files.append(relative_path)

            if not valid_files:
                if using_default_filename:
                    raise ValueError(f"Error: Default file not found: {pattern}. Search pattern: {search_pattern}\nPlease create the file or specify a different file with --filename")
                else:
                    raise ValueError(f"Error: No valid files found for --filename pattern: {pattern}. Search pattern: {search_pattern}")

            filenames.extend(valid_files)
        else:
            # For URLs, file validation will happen after checkout in ScenarioRunner
            # Just pass the pattern as-is since we can't validate files that don't exist locally yet
            filenames.append(pattern)

    # Execute the given usage scenarios multiple times (if iterations > 1)
    filenames = filenames * args.iterations

    if args.ssh_private_key:
        with open(args.ssh_private_key, 'r', encoding='UTF-8') as f:
            ssh_private_key_contents = SecureVariable(f.read())
    else:
        ssh_private_key_contents = None

    if args.docker_credentials:
        with open(args.docker_credentials, 'r', encoding='UTF-8') as f:
            raw_creds = json.load(f)
        if not isinstance(raw_creds, list):
            raise ValueError('--docker-credentials file must contain a JSON array of credential objects')
        docker_credentials_to_pass = [
            {'registry': c['registry'], 'username': c['username'], 'password': SecureVariable(c['password'])}
            for c in raw_creds
        ]
    else:
        docker_credentials_to_pass = None

    # Load outside the try block so a broken YAML raises visibly. Inside the try, error_helpers.log_error
    # would call GlobalConfig() again, fail again, and the sys.exit() in finally would swallow the exception.
    config = GlobalConfig().config

    try:
        # Create ScenarioRunner once and reuse it for all files
        runner = ScenarioRunner(name=args.name, uri=args.uri, uri_type=run_type, filename=filenames[0],
                        branch=args.branch, commit_hash=args.commit_hash, debug_mode=args.debug, allow_unsafe=args.allow_unsafe,
                        full_docker_prune=args.full_docker_prune, docker_prune=args.docker_prune,
                        verbose_provider_boot=args.verbose_provider_boot,
                        user_id=args.user_id, ssh_private_key=ssh_private_key_contents,
                        docker_credentials=docker_credentials_to_pass,
                        commit_hash_folder=args.commit_hash_folder,
                        usage_scenario_variables=variables_dict, category_ids=args.category,
                        carbon_simulation=carbon_simulation_to_pass,

                        measurement_system_check_threshold=args.measurement_system_check_threshold,
                        measurement_pre_test_sleep=args.measurement_pre_test_sleep,
                        measurement_idle_duration=args.measurement_idle_duration,
                        measurement_baseline_duration=args.measurement_baseline_duration,
                        measurement_post_test_sleep=args.measurement_post_test_sleep,
                        measurement_phase_transition_time=args.measurement_phase_transition_time,
                        measurement_wait_time_dependencies=args.measurement_wait_time_dependencies,
                        measurement_flow_process_duration=args.measurement_flow_process_duration,
                        measurement_total_duration=args.measurement_total_duration,

                        # These switches do not alter proper measurements, but might result in data not being generated
                        skip_download_dependencies=args.skip_download_dependencies, optimizations=args.optimizations,
                        skip_unsafe=args.skip_unsafe, skip_mount_inspect=args.skip_mount_inspect,

                        # These switches may break or skew proper measurements if set
                        dev_no_sleeps=args.dev_no_sleeps, dev_stream_outputs=args.dev_stream_outputs, dev_cache_repos=args.dev_cache_repos,
                        dev_cache_build=args.dev_cache_build, dev_no_metrics=args.dev_no_metrics, dev_no_save=args.dev_no_save,
                        dev_flow_timetravel=args.dev_flow_timetravel, dev_no_system_checks=args.dev_no_system_checks,
                        dev_no_phase_stats=args.dev_no_phase_stats, dev_no_container_dependency_collection=args.dev_no_container_dependency_collection,
                        dev_no_resource_limits=args.dev_no_resource_limits,

                        #disabled_metric_providers # this is intentionally not supported as the user can just edit the config in CLI mode and using another args="+" for parsing CLI is flaky
                        #allowed_run_args=user._capabilities['measurement']['orchestrators']['docker']['allowed_run_args'] # this is intentionally not supported as the user can just enter --allow-unsafe in CLI mode and using another args="+" for parsing CLI is flaky
                        )
        if runner._optimizations and not runner._dev_no_save and not runner._dev_no_metrics:
            # We cannot import this at the top of the as we need the correct config file
            # Config file is replaced through args.config_override sometimes
            import optimization_providers.base
            print(TerminalColors.HEADER, '\nImporting optimization reporters ...', TerminalColors.ENDC)
            optimization_providers.base.import_reporters()

        for filename in filenames:
            print(TerminalColors.OKBLUE, '\nRunning: ', filename, TerminalColors.ENDC)

            # Update filename for reused runner (no-op for first file)
            runner.set_filename(filename)

            if len(filenames) > 1:
                # All runs share this one Python process. Memory used by post-processing of previous runs (e.g. phase_stats
                # of long runs) is not fully handed back to the OS and stays in the GMT cgroup.
                # Warnings are reset after every run, thus we must add it for every run again
                runner._append_and_print_warning('Multiple runs were executed in one GMT process (--iterations or multiple files). Memory retained from post-processing previous runs may inflate the "GMT Overhead" memory metrics and other memory metrics of the machine. For comparable memory values start every run as a separate runner.py call.')

            run_id = runner.run()  # Start main code

            # this code can live at a different position.
            # From a user perspective it makes perfect sense to run both jobs directly after each other
            # In a cloud setup it however makes sense to free the measurement machine as soon as possible
            # So this code should be individually callable, separate from the runner
            if runner._optimizations and not runner._dev_no_save and not runner._dev_no_metrics:
                print(TerminalColors.HEADER, '\nRunning optimization reporters ...', TerminalColors.ENDC)
                optimization_providers.base.run_reporters(runner._user_id, runner._run_id, runner._tmp_folder, runner.get_optimizations_ignore())

            if args.file_cleanup:
                # Empty the folder in place rather than removing it (see
                # ScenarioRunner._initialize_folder) so the directory inode stays stable
                # for Docker Desktop's virtiofs cache on macOS.
                runner._initialize_folder(runner._tmp_folder)
                runner._empty_repo_folder()
                runner._empty_relations_folder()

            if not runner._dev_no_save:
                print(TerminalColors.OKGREEN,'\n\n####################################################################################')
                print(f"Please access your report on the URL {config['cluster']['metrics_url']}/stats.html?id={runner._run_id}")
                print('####################################################################################\n\n', TerminalColors.ENDC)

                if args.print_phase_stats:
                    phase_stats = DB().fetch_all('SELECT metric, detail_name, value, type, unit FROM phase_stats WHERE run_id = %s and phase LIKE %s ', params=(runner._run_id, f"%{args.print_phase_stats}"))
                    print(f"Data for phase {args.print_phase_stats}")
                    for el in phase_stats:
                        print(el)
                    print('')

                if args.print_phase_stats_table is not None:
                    phase_stats = DB().fetch_all('SELECT metric, detail_name, type, value, unit, max_value, min_value FROM phase_stats WHERE run_id = %s and phase LIKE %s ORDER BY metric ASC, detail_name ASC, type ASC', params=(runner._run_id, f"%{args.print_phase_stats_table}"))
                    print(f"Data for phase {args.print_phase_stats_table}")
                    utils.print_simple_table(['metric', 'detail', 'type', 'value', 'unit', 'max', 'min'], phase_stats)
                    print('')
            else:
                print(TerminalColors.OKGREEN,'\n\n####################################################################################')
                print('Run finished | --dev-no-save was active and nothing was written to DB')
                print('####################################################################################\n\n', TerminalColors.ENDC)

    except KeyboardInterrupt:
        exit_code = 1
    except FileNotFoundError as e:
        exit_code = 1
        error_helpers.log_error('File or executable not found', exception_context=e.__context__, final_exception=e, run_id=runner._run_id if runner else None)
    except subprocess.CalledProcessError as e:
        exit_code = 1
        error_helpers.log_error(str(e), stdout=e.stdout, stderr=e.stderr, exception_context=e.__context__, run_id=runner._run_id if runner else None)
    except RuntimeError as e:
        exit_code = 1
        error_helpers.log_error('RuntimeError occured in runner.py', exception_context=e.__context__, final_exception=e, run_id=runner._run_id if runner else None)
    except BaseException as e: #pylint: disable=broad-except
        # Using a very broad exception makes sense in this case as we have excepted all the specific ones before
        exit_code = 1
        error_helpers.log_error('Base exception occured in runner.py', exception_context=e.__context__, final_exception=e, run_id=runner._run_id if runner else None)
    finally:
        if args and args.print_logs and runner:
            logs = runner._get_all_run_logs()
            if logs:
                print("Container logs:")
                for run_index, run_data in enumerate(logs):
                    iteration = run_data.get('iteration', 'unknown')
                    filename = run_data.get('filename', 'unknown')
                    containers = run_data.get('containers', {})

                    print(f"=== Run {run_index + 1}: {filename} (iteration {iteration}) ===")

                    for container_name, log_entries in containers.items():
                        print(f"--- Container: {container_name} ---")
                        for log_entry in log_entries:
                            log_type = log_entry.get('type', 'unknown')
                            if "stdout" in log_entry:
                                print(f"STDOUT ({log_type}):\n{log_entry['stdout']}")
                            if "stderr" in log_entry:
                                print(f"STDERR ({log_type}):\n{log_entry['stderr']}")
                    print('-----------------------------')
                print()

        # Last thing before we exit is to shutdown the DB Pool
        DB.shutdown_if_initialized()
        sys.exit(exit_code)
