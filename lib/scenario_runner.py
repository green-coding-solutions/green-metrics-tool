#!/usr/bin/env python3

import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

from lib.secure_variable import SecureVariable

import uuid
import shlex
import requests
import base64
import subprocess
import json
import os
import time
import importlib
import re
import random
import pandas
import shutil
import math
import yaml
import platform
import psutil
import stat

from pathlib import Path
from urllib.parse import urlparse
from copy import deepcopy
from collections import OrderedDict
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

CURRENT_DIR = os.path.dirname(os.path.realpath(__file__))
GMT_ROOT_DIR = Path(__file__).resolve().parent.parent

from lib import utils
from lib import process_helpers
from lib import host_platform
from lib import hardware_info
from lib import hardware_info_root_original as hardware_info_root
from lib import error_helpers
from lib import resource_limits
from lib import system_checks
from lib import metric_importer
from lib import container_compatibility

from lib.repo_info import get_repo_info
from lib.debug_helper import DebugHelper
from lib.terminal_colors import TerminalColors
from lib.schema_checker import SchemaChecker, flow_runs_on_host
from lib.db import DB
from lib.global_config import GlobalConfig, freeze_dict, FrozenDict
from lib.notes import Notes
from lib.machine import Machine
from lib.container_compatibility import CompatibilityStatus
from lib.log_types import LogType
from lib.user import User
from lib.encryption import EncryptionConfigurationError
from metric_providers.base import MetricProviderConfigurationError
from metric_providers.container import ContainerMetricProvider

from energy_dependency_inspector import resolve_docker_dependencies_as_dict

# Reported as the state of a depends_on dependency whose container 'docker container inspect' cannot
# find at all. Deliberately not a real docker state ('created', 'running', 'exited', ...) so it can
# never be mistaken for one, and phrased to read naturally in the 'is not running but <state>'
# RuntimeError _setup_services() raises when a dependency never comes up.
MISSING_CONTAINER_STATE = 'missing (container not found)'

def arrows(text):
    return f"\n\n>>>> {text} <<<<\n\n"

HOST_EXECUTION_DETAIL_NAME = '[HOST]'

# Max size in bytes of a KEY=value environment string. Linux limits it to 128 KiB including the terminating NUL byte (MAX_ARG_STRLEN)
MAX_ENV_VAR_SIZE = 128 * 1024 - 1

def validate_usage_scenario_variables(usage_scenario_variables):
    for key, _ in usage_scenario_variables.items():
        if not re.fullmatch(r'__GMT_VAR_[\w]+__', key):
            raise ValueError(f"Usage Scenario variable ({key}) has invalid name. Format must be __GMT_VAR_[\\w]+__ - Example: __GMT_VAR_EXAMPLE__")
    return usage_scenario_variables

def to_storable_usage_scenario_variables(usage_scenario_variables):
    """
    Bring the usage scenario variables into the form that may be persisted and displayed: secret
    variables (__GMT_VAR_SECRET_*__) encrypted, everything else untouched.
    """
    try:
        return utils.encrypt_secret_usage_scenario_variables(usage_scenario_variables)
    except EncryptionConfigurationError:
        # Typical for local CLI runs on machines that have no encryption key configured. We still
        # must never persist the plaintext, so the secret is stored redacted instead of encrypted.
        print(TerminalColors.WARNING, 'Warning: Secret usage scenario variables cannot be encrypted as no encryption key is configured. They will be stored redacted.', TerminalColors.ENDC)
        return utils.redact_secret_usage_scenario_variables(usage_scenario_variables)

class ScenarioRunner:
    def __init__(self,
        *, uri, uri_type, name=None, filename='usage_scenario.yml', branch=None,
        debug_mode=False, allow_unsafe=False,
        verbose_provider_boot=False, full_docker_prune=False, commit_hash_folder=None,
        commit_hash=None,
        ssh_private_key=None,
        docker_credentials=None,
        docker_prune=False, job_id=None, user_id=1,
        disabled_metric_providers=None, allowed_run_args=None, allowed_volume_mounts=None,
        usage_scenario_variables=None, carbon_simulation=None,
        category_ids=None,
        measurement_system_check_threshold=3, measurement_pre_test_sleep=5, measurement_idle_duration=60,
        measurement_baseline_duration=60, measurement_post_test_sleep=5, measurement_phase_transition_time=1,
        measurement_wait_time_dependencies=60, measurement_flow_process_duration=None, measurement_total_duration=None,

        # These switches may break or skew proper measurements or make them uncomparable due to missing info
        dev_no_save=False, dev_no_sleeps=False, dev_cache_build=False, dev_no_metrics=False, dev_no_system_checks=False,
        dev_flow_timetravel=False, dev_stream_outputs=False, dev_cache_repos=False, dev_no_phase_stats=False,
        dev_no_container_dependency_collection=False, dev_no_resource_limits=False,

        # These switches do not alter proper measurements, but might result in data not being generated
        skip_mount_inspect=False, skip_download_dependencies=False, skip_unsafe=False,
        optimizations=False,
        ):

        self._arguments = locals() # safe the argument as first step before anything else to not expose local created variables

        config = GlobalConfig().config

        # sanity checks
        if skip_unsafe is True and allow_unsafe is True:
            raise ValueError('Cannot specify both --skip-unsafe and --allow-unsafe')

        if dev_cache_build and (docker_prune or full_docker_prune):
            raise ValueError('--dev-cache-build blocks pruning docker images. Combination is not allowed')

        if utils.is_test_run() and (docker_prune or full_docker_prune):
            raise ValueError('Docker pruning must be disabled during test runs because docker system prune is host-global')

        if full_docker_prune and \
            config['postgresql']['host'] in ('green-coding-postgres-container', 'test-green-coding-postgres-container') :
            raise ValueError('--full-docker-prune is set while your database host is "(test)-green-coding-postgres-container".\nThe switch is only for remote measuring machines. It would stop the GMT images itself when running locally')

        # variables that should not change if you call run multiple times
        if name:
            self._name = name
        else:
            self._name = f"Run {datetime.now()}"
        self._debugger = DebugHelper(debug_mode)
        self._allow_unsafe = allow_unsafe
        self._verbose_provider_boot = verbose_provider_boot
        self._full_docker_prune = full_docker_prune
        self._docker_prune = docker_prune

        self._skip_unsafe = skip_unsafe
        self._skip_mount_inspect = skip_mount_inspect
        self._skip_download_dependencies = skip_download_dependencies
        self._optimizations = optimizations
        self._dev_no_container_dependency_collection = dev_no_container_dependency_collection

        self._dev_no_sleeps = dev_no_sleeps
        self._dev_cache_build = dev_cache_build
        self._dev_no_metrics = dev_no_metrics
        self._dev_flow_timetravel = dev_flow_timetravel
        self._dev_no_phase_stats = dev_no_phase_stats
        self._dev_no_save = dev_no_save
        self._dev_stream_outputs = dev_stream_outputs
        self._dev_cache_repos = dev_cache_repos
        # Normalizes True/False (disable all/nothing) as well as a comma-separated string (CLI) or
        # an iterable of check names (direct kwarg) into True/False/a set of names - see
        # lib/system_checks.py::normalize_disabled_checks(). self._arguments (above) already
        # captured the raw, unnormalized value for run-invalidation/logging purposes.
        self._dev_no_system_checks = system_checks.normalize_disabled_checks(dev_no_system_checks)
        self._dev_no_resource_limits = dev_no_resource_limits

        if uri_type == 'URL':
            # URLs are normalized (e.g. trailing .git / slash removed) so that the same repository is
            # always stored under the same runs.uri - see utils.normalize_repo_url()
            self._uri = utils.normalize_repo_url(uri)
        else:
            # Normalize local folders so that e.g. /path/to/repo/, /path/./to/repo or a symlink to it
            # are all stored as the same uri.
            self._uri = Path(uri).resolve()
        self._uri_type = uri_type
        self._original_filename = Path(filename)
        self._branch = branch
        self._original_branch = branch  # Track original branch value to distinguish user-specified from auto-detected
        self._requested_commit_hash = commit_hash

        # Suffixed with the pytest-xdist worker id (when running under -n) so parallel test
        # workers never share the same working directory. Empty outside of pytest-xdist.
        worker_id = utils.get_test_worker_id()
        tmp_folder_name = f'green-metrics-tool-{worker_id}' if worker_id else 'green-metrics-tool'
        self._tmp_folder = host_platform.get_tmp_root().joinpath(tmp_folder_name)
        # Repository and relation checkouts can be hundreds of MB. They live in the disk-backed temporary folder of the
        # OS, as /tmp is typically a tmpfs and they would otherwise stay in RAM for the whole run - see host_platform.get_repo_tmp_root()
        self._repo_tmp_folder = host_platform.get_repo_tmp_root().joinpath(tmp_folder_name)

        if isinstance(ssh_private_key, SecureVariable):
            self._ssh_private_key = ssh_private_key
        elif ssh_private_key is None:
            self._ssh_private_key = None
        else:
            raise ValueError('ssh_private_key must be of type SecureVariable')

        if docker_credentials is None:
            self._docker_credentials = None
        elif isinstance(docker_credentials, list):
            for cred in docker_credentials:
                if not isinstance(cred.get('password'), SecureVariable):
                    raise ValueError('docker_credentials passwords must be of type SecureVariable')
            self._docker_credentials = docker_credentials
        else:
            raise ValueError('docker_credentials must be a list or None')

        self._relations_folder = self._repo_tmp_folder.joinpath('relations')
        self._repo_folder = self._repo_tmp_folder.joinpath('repo') # default if not changed in checkout_repository
        self._metrics_folder = self._tmp_folder.joinpath('metrics')
        self._build_dir = self._tmp_folder.joinpath('docker_images')
        self._ssh_private_key_file = self._tmp_folder.joinpath('user_ssh_key')
        self._git_askpass_file = self._tmp_folder.joinpath('git_askpass.sh')
        self._docker_config_dir = self._tmp_folder.joinpath('docker_client_config')

        self._usage_scenario_original = FrozenDict() # exposed to outside to read from only though


        # We clear any values left registered by a previous ScenarioRunner before registering new ones for this run. This is far easier than clearing them after a run,
        # because subsequent actions like optimizations and error handling in client.py / jobs.py may still write error logs or echo stuff which might need redacton
        utils.clear_sensitive_values()


        # Secret variables must never leave this process in plaintext. self._usage_scenario_variables
        # holds the storable form (secrets encrypted) and is what ends up in the DB, while the
        # resolved dict below carries the real values and is used for the usage_scenario replacement
        # only. Registering the plaintexts makes filter_sensitive_data() scrub them from everything
        # we log or persist, should the usage_scenario echo them back to us.
        validated_usage_scenario_variables = validate_usage_scenario_variables(usage_scenario_variables) if usage_scenario_variables else {}
        self._usage_scenario_variables = to_storable_usage_scenario_variables(validated_usage_scenario_variables)
        self.__usage_scenario_variables_resolved = utils.decrypt_secret_usage_scenario_variables(validated_usage_scenario_variables)
        sensitive_values = []
        for key, value in self.__usage_scenario_variables_resolved.items():
            if not utils.is_secret_usage_scenario_variable(key):
                continue
            sensitive_values.append(value)
        utils.register_sensitive_values(sensitive_values)
        self._carbon_simulation = carbon_simulation
        self._category_ids = set(category_ids) if category_ids else None # deduplicate
        self._architecture = utils.get_architecture()

        self._sci = config.get('sci', {})

        self._job_id = job_id
        self._run_id = None
        self._commit_hash = None
        self._commit_timestamp = None

        self._commit_hash_folder = commit_hash_folder if commit_hash_folder else ''
        self._user_id = user_id
        self._measurement_flow_process_duration = measurement_flow_process_duration
        self._measurement_total_duration = measurement_total_duration
        self._disabled_metric_providers = [] if disabled_metric_providers is None else disabled_metric_providers
        self._allowed_run_args = [] if allowed_run_args is None else allowed_run_args # They are specific to the orchestrator. However currently we only have one. As soon as we support more orchestrators we will sub-class Runner with dedicated child classes (DockerRunner, PodmanRunner etc.)
        self._allowed_volume_mounts = [] if allowed_volume_mounts is None else allowed_volume_mounts
        self._measurement_system_check_threshold = measurement_system_check_threshold
        self._measurement_pre_test_sleep = measurement_pre_test_sleep
        self._measurement_idle_duration = measurement_idle_duration
        self._measurement_baseline_duration = measurement_baseline_duration
        self._measurement_post_test_sleep = measurement_post_test_sleep
        self._measurement_phase_transition_time = measurement_phase_transition_time
        self._measurement_wait_time_dependencies = measurement_wait_time_dependencies
        self._last_measurement_duration = 0

        configured_metric_providers = utils.get_metric_providers(config, self._disabled_metric_providers)
        self._phase_padding_ms = 0
        if configured_metric_providers:
            self._phase_padding_ms = max(
                configured_metric_providers.values(),
                key=lambda x: x.get('sampling_rate', 0) if x else 0
            ).get('sampling_rate', 0)

        del self._arguments['self'] # self is not needed and also cannot be serialzed. We remove it

        # security related keys we never want to log
        del self._arguments['ssh_private_key']
        del self._arguments['docker_credentials']
        self._arguments['usage_scenario_variables'] = self._usage_scenario_variables # secrets only in their storable (encrypted) form

        self._safe_post_processing_steps = (
                ('_end_measurement',  {'skip_on_already_ended': True}),
                ('_patch_phases', {}),
                ('_read_container_logs', {}),
                ('_stop_metric_providers', {}),
                ('_read_and_cleanup_processes', {}),
                ('_store_custom_metrics', {}),
                ('_store_phases', {}),
                ('_save_notes_runner', {}),
                ('_save_run_logs', {}),
                ('_save_warnings', {}),
                ('_process_phase_stats', {}),
                ('_store_cumulative_run_logs', {}),
            )

        # transient variables that are created by the runner itself
        # these are accessed and processed on cleanup and then reset
        # They are __ as they should not be changed because this could break the state of the runner
        self.__current_run_logs = {}  # Dict with container names as keys, lists of log entries as values
        self.__all_runs_logs = []  # List of runs, each containing iteration, filename, and containers with their logs
        self.__containers = {}
        self.__networks = []
        self.__network_name_map = {} # raw YAML network name -> actual (worker-suffixed) docker network name
        self.__volumes = [] # ephemeral docker volumes created by GMT for this run. Removed in cleanup()
        self.__volume_name_map = {} # raw YAML volume name -> actual unique docker volume name (ephemeral volumes only)
        self.__ps_to_kill = []
        self.__ps_to_read = []
        self.__metric_providers = []
        self.__notes_helper = Notes()
        self.__phases = OrderedDict()
        self.__start_measurement_seconds = None
        self.__start_measurement = None
        self.__end_measurement = None
        self.__services_to_pause_phase = {}
        self.__join_default_network = False
        self.__docker_params = []
        self.__working_folder = self._repo_folder
        self.__working_folder_rel = Path('')
        self.__service_image_sizes = {} # service name -> image size in bytes. Attached to the container data in [BOOT]
        self.__service_mounts = {} # service name -> list of mounts incl. sizes. Attached to the container data in [BOOT]
        self.__service_mount_args = {} # service name -> docker run arguments of the volumes / bind mounts. Used in [BOOT]
        self.__warnings = []
        self.__container_dependencies = None
        self.__usage_scenario = OrderedDict()
        self.__usage_scenario_variables_used_buffer = set(self._usage_scenario_variables.keys())
        self.__include_playwright_ipc = False
        self.__relations = {}
        self.__carbon_simulation_uuid = None
        self.__custom_metrics = {}
        self.__sci_metrics = []
        self.__uri_userinfo = None
        self.__clean_uri = None

        self._check_all_durations()

    def _check_all_durations(self):
        if self._measurement_total_duration is None: # exit early if no max timeout specififed
            return

        durations = {
            'measurement_flow_process_duration': self._measurement_flow_process_duration,
            'pre_test_sleep': self._measurement_pre_test_sleep,
            'post_test_sleep': self._measurement_post_test_sleep,
            'idle_duration': self._measurement_idle_duration,
            'baseline_duration': self._measurement_baseline_duration,
            'phase_transition_time': self._measurement_phase_transition_time,
            'wait_time_dependencies': self._measurement_wait_time_dependencies,
        }

        for key, value in durations.items():
            if value is not None and value > self._measurement_total_duration:
                raise ValueError(f"Cannot run flows due to configuration error. Measurement_total_duration must be >= {key}, otherwise the flow will run into a timeout in every case. Values are: {key}: {value} and measurement_total_duration: {self._measurement_total_duration}")

    def _append_and_print_warning(self, warning):
        warning = utils.filter_sensitive_data(warning) # warnings quote usage_scenario content, which may carry secret variables
        print(TerminalColors.WARNING, '\n', warning, TerminalColors.ENDC, sep='')
        self.__warnings.append(warning)

    def _custom_sleep(self, sleep_time):
        if not self._dev_no_sleeps:
            print(TerminalColors.HEADER, '\nSleeping for : ', sleep_time, TerminalColors.ENDC)
            time.sleep(sleep_time)

    def _initialize_folder(self, path: Path):
        # Ensures the folder exists and is empty for a new run. When it already exists
        # we wipe its contents in place rather than rmtree+mkdir so the directory's
        # inode (and the inodes of subdirs like repo/) stays stable across runs.
        # Docker Desktop on macOS caches inode<->path mappings in its virtiofs layer;
        # if a bind-mount source is deleted and recreated between runs, subsequent
        # containers can see a stale/empty view of the directory until Docker Desktop
        # is restarted. The mkdir only runs when the folder is missing, where there is
        # no existing inode to preserve.
        if not path.exists():
            path.mkdir(parents=False, exist_ok=False)
            return

        for child in path.iterdir():
            if child.is_symlink() or not child.is_dir():
                child.unlink()
            else:
                shutil.rmtree(child, ignore_errors=False)


    # Writes a secret to a predictable path under the (world-traversable) tmp dir without ever
    # exposing it at default (world-readable) permissions or through a pre-planted symlink: the
    # file is created and chmod'd atomically by os.open() itself, instead of create-then-chmod,
    # which leaves a window where another local user can hold a read fd on the file, or swap the
    # path for a symlink, before the secret is written.
    def _write_secret_file(self, path, content, mode=0o600):
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, 'O_NOFOLLOW'):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, mode)
        if hasattr(os, 'fchmod'):
            # O_CREAT's mode argument is only applied when the file is newly created; if a file
            # already sat at this predictable path (e.g. pre-planted by another local user) its
            # existing permissions would otherwise survive. fchmod acts on the fd we already hold
            # open, so - unlike os.chmod(path, ...) - it can't be raced onto a different file.
            os.fchmod(fd, mode)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)

    def _ensure_ssh_private_key_file(self):
        if self._ssh_private_key is None:
            return None
        ssh_private_key = self._ssh_private_key.get_value()
        if not ssh_private_key:
            return None

        self._write_secret_file(self._ssh_private_key_file, ssh_private_key)

        return self._ssh_private_key_file

    def _delete_ssh_private_key_file(self):
        if self._ssh_private_key_file.exists():
            self._ssh_private_key_file.unlink()

    # Relays HTTP basic-auth credentials to git via env vars instead of embedding them in the
    # clone URL argv, where they would be readable by any local user via `ps` / /proc/<pid>/cmdline.
    # Contains no secret itself - credentials are passed through GMT_GIT_USERNAME/GMT_GIT_PASSWORD.
    _GIT_ASKPASS_SCRIPT = (
        '#!/bin/sh\n'
        'case "$1" in\n'
        '    *sername*) printf %s "$GMT_GIT_USERNAME" ;;\n'
        '    *) printf %s "$GMT_GIT_PASSWORD" ;;\n'
        'esac\n'
    )

    def _ensure_git_askpass_file(self):
        # Always (re)written, not just created if missing: git will exec this path with the
        # actual credentials in its environment, so a stale or pre-planted file at this
        # predictable path must never be trusted/reused as-is - only content we just wrote
        # ourselves, atomically, is safe to execute.
        self._write_secret_file(self._git_askpass_file, self._GIT_ASKPASS_SCRIPT, mode=0o700)
        return self._git_askpass_file

    def _prepare_docker_credentials(self):
        if not self._docker_credentials:
            return

        self._docker_config_dir.mkdir(exist_ok=True)
        auths = {}
        for cred in self._docker_credentials:
            token = base64.b64encode(
                f"{cred['username']}:{cred['password'].get_value()}".encode()
            ).decode()
            auths[cred['registry']] = {'auth': token}

        # Kaniko executes the user supplied Dockerfile in the same container where the config is mounted. RUN steps can thus read it.
        # Therefore it must only ever contain the credentials of this run and never the ones from the host docker config
        self._write_secret_file(self._docker_config_dir / 'kaniko_config.json', json.dumps({'auths': auths}, separators=(',', ':')))

        # The docker CLI is pointed to our config dir via DOCKER_CONFIG. To not lose the other settings of the host config
        # like currentContext, proxies or auths for other registries we load it and only replace the auth entries we bring
        host_docker_config_dir = Path(os.environ.get('DOCKER_CONFIG', Path.home() / '.docker'))
        docker_config = {}
        host_docker_config_file = host_docker_config_dir / 'config.json'
        if host_docker_config_file.is_file():
            try:
                docker_config = json.loads(host_docker_config_file.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError) as exc:
                print(TerminalColors.WARNING, f"Could not parse docker config {host_docker_config_file}. Using only the supplied docker credentials. Error: {exc}", TerminalColors.ENDC)
            if not isinstance(docker_config, dict):
                docker_config = {}

        if not isinstance(docker_config.get('auths'), dict):
            docker_config['auths'] = {}
        docker_config['auths'].update(auths)

        # A credential helper / store takes precedence over the inline auths. So we must remove it for the registries we supply,
        # as otherwise our credentials would be silently ignored. credsStore applies to all registries and thus has to go completely
        docker_config.pop('credsStore', None)
        if isinstance(docker_config.get('credHelpers'), dict):
            for registry in auths:
                docker_config['credHelpers'].pop(registry, None)
                docker_config['credHelpers'].pop(urlparse(registry).netloc, None) # helpers are keyed by hostname, while registry might be supplied as URL

        self._write_secret_file(self._docker_config_dir / 'config.json', json.dumps(docker_config, separators=(',', ':')))

        # currentContext only references a context. The metadata itself lives in the contexts folder of the config dir
        host_contexts_dir = host_docker_config_dir / 'contexts'
        contexts_link = self._docker_config_dir / 'contexts'
        if host_contexts_dir.is_dir() and not contexts_link.exists():
            contexts_link.symlink_to(host_contexts_dir.resolve(), target_is_directory=True)

    def _delete_docker_config_dir(self):
        if self._docker_config_dir.exists():
            shutil.rmtree(self._docker_config_dir, ignore_errors=True)

    def _get_git_environment(self, uri_userinfo=None):
        env = os.environ.copy()
        env['GIT_TERMINAL_PROMPT'] = '0'

        if uri_userinfo:
            username, password = utils.split_userinfo(utils.decrypt_userinfo(uri_userinfo))
            env['GIT_ASKPASS'] = self._ensure_git_askpass_file().as_posix()
            env['GMT_GIT_USERNAME'] = username
            env['GMT_GIT_PASSWORD'] = password

        ssh_private_key_file = self._ensure_ssh_private_key_file()
        if ssh_private_key_file is None:
            return env

        ssh_command = [
            'ssh',
            '-F',
            os.devnull,
            '-i',
            ssh_private_key_file.as_posix(),
            '-o',
            'IdentitiesOnly=yes',
            '-o',
            'StrictHostKeyChecking=accept-new',
        ]
        env['GIT_SSH_COMMAND'] = shlex.join(ssh_command)
        return env


    def get_optimizations_ignore(self):
        return self.__usage_scenario.get('optimizations_ignore', [])

    # This function takes a path and a file and joins them while making sure that no one is trying to escape the
    # path with `..`, symbolic links or similar.
    # We always return the same error message including the path and file parameter, never `filename` as
    # otherwise we might disclose if certain files exist or not.
    def _join_paths(self, path, path2, force_path_as_root=False, force_path_in_repo=True):
        child = Path(path, path2).resolve() # no strict as we do not want to print out path due to filesystem discovery attacks

        # If the original path is a symlink we need to resolve it.
        parent = Path(path).resolve(strict=True)

        # This is a special case in which the file is '.' or empty
        if parent == child:
            return child

        if force_path_in_repo and not child.is_relative_to(self._repo_folder):
            raise ValueError(f"{path2} must not be in folder above root repo folder {self._repo_folder.as_posix()}")

        if force_path_as_root and not child.is_relative_to(parent):
            raise ValueError(f"{path2} must not be in folder above {path}")

        if child.exists():
            return child

        raise FileNotFoundError(f"{path2} in {path} not found") # again no printing of child / parent only input variables

    def _find_outside_symlinks(self, base_dir: Path):
        real_base_dir = base_dir.resolve(strict=True)
        for item in real_base_dir.rglob("*"):
            if not item.resolve().is_relative_to(real_base_dir):
                # again no resolve(strict=True) as we do not want to expose possible paths in our system
                return f"{item}"
        return None

    def _save_notes_runner(self):
        print(TerminalColors.HEADER, '\nSaving notes: ', TerminalColors.ENDC, self.__notes_helper.get_notes())

        if not self._run_id or self._dev_no_save:
            print('Skipping saving notes due to missing run_id or --dev-no-save')
            return # Nothing to do, but also no hard error needed

        self.__notes_helper.save_to_db(self._run_id)

    def _log_free_memory(self):
        print(TerminalColors.HEADER, f"\nFree memory at run start: {round(psutil.virtual_memory().available / 1024 / 1024,2)} MB", TerminalColors.ENDC)

    def _clear_caches(self):
        host_platform.clear_file_system_caches()

    def _check_system(self, mode='start'):
        print(TerminalColors.HEADER, '\nChecking system', TerminalColors.ENDC)
        if self._dev_no_system_checks is True:
            print('Skipping all system checks due to --dev-no-system-checks')
            return

        if self._dev_no_system_checks:
            print(f"Skipping system checks due to --dev-no-system-checks: {', '.join(sorted(self._dev_no_system_checks))}")

        warnings = system_checks.system_check(
            mode, self._measurement_system_check_threshold,
            disabled_checks=self._dev_no_system_checks or None,
            run_duration=self._last_measurement_duration,
        )
        for warn in warnings:
            self.__warnings.append(warn) # are already printed via system_checks


    def _checkout_repository(self):
        print(TerminalColors.HEADER, '\nChecking out repository', TerminalColors.ENDC)

        if self._uri_type == 'URL':
            # Strip HTTP basic auth credentials from URI; keep clean version for logging and DB storage
            self.__clean_uri, self.__uri_userinfo = utils.strip_uri_userinfo(self._uri)

            if self._dev_cache_repos and self._repo_folder.exists() and self._repo_folder.is_dir() and any(self._repo_folder.iterdir()):
                print('Skipping clone of ', self.__clean_uri, 'as it was already present on disk and --dev-cache-repos was set')
            else:
                self._initialize_folder(self._repo_folder) # should be cleared for a new run, bc we otherwise do not understand which files are new

                # always remove the folder if URL provided, cause -v directory binding always creates it
                # no check cause might fail when directory might be missing due to manual delete
                command = ['git', 'clone', '--depth', '1']

                if self._branch:
                    print(f"Branch specified: {self._branch}")
                    command.append('-b')
                    command.append(self._branch)

                command.append('--single-branch')
                command.append('--recurse-submodules')
                command.append('--shallow-submodules')

                # Credentials are passed via GIT_ASKPASS (see _get_git_environment), not embedded
                # in the URL: an inline user:pass@ URL would land in this process's argv, which is
                # readable by any local user via `ps` / /proc/<pid>/cmdline - undoing the at-rest
                # encryption of these credentials.
                command.append(self.__clean_uri)
                command.append(self._repo_folder.as_posix())

                print('Cloning ', self.__clean_uri)
                subprocess.run(
                    command,
                    check=True,
                    capture_output=True,
                    encoding='UTF-8',
                    errors='replace',
                    env=self._get_git_environment(self.__uri_userinfo),
                )

            if self._requested_commit_hash:
                self._checkout_commit_hash(self._repo_folder, self._requested_commit_hash, context='repository', uri_userinfo=self.__uri_userinfo)

            if problematic_symlink := self._find_outside_symlinks(self._repo_folder):
                raise RuntimeError(f"Repository contained outside symlink: {problematic_symlink}\nGMT cannot handle this in URL or Cluster mode due to security concerns. Please change or remove the symlink or run GMT locally.")
        else:
            if self._original_branch is not None:
                # we never want to checkout a local directory to a different branch as this might also be the GMT directory itself and might confuse the tool
                raise RuntimeError('Specified --branch but using local URI. Did you mean to specify a github url?')
            if self._requested_commit_hash is not None:
                raise RuntimeError('Specified --commit-hash but using local URI. Did you mean to specify a github url?')
            self.__working_folder = self._repo_folder = self._uri.resolve(strict=True)
            self.__clean_uri = str(self._repo_folder)

        if self._dev_no_save:
            return

        git_repo_root = subprocess.check_output(['git', 'rev-parse', '--show-toplevel'], cwd=self._repo_folder, encoding='UTF-8', errors='replace').strip()
        if Path(git_repo_root).resolve(strict=True) != self._repo_folder:
            raise RuntimeError(f"Supplied folder through --uri is not the root of the git repository. Please only supply the root folder and then the target directory through --filename. Real repo root is {git_repo_root}")

        # we can safely do this, even with problematic folders, as the folder can only be a local unsafe one when
        # running in CLI mode
        self._commit_hash, self._commit_timestamp = get_repo_info(self._join_paths(self._repo_folder, self._commit_hash_folder))

        checked_out_branch = subprocess.check_output(['git', 'branch', '--show-current'], cwd=self._repo_folder, encoding='UTF-8', errors='replace').strip()
        if checked_out_branch != '':
            self._branch = checked_out_branch
        else:
            self._branch = f"(HEAD detached at {self._commit_hash})"

    def _checkout_relations(self):
        print(TerminalColors.HEADER, '\nChecking out relations', TerminalColors.ENDC)

        if 'relations' not in self.__usage_scenario:
            print('No relations found. Skipping ...')
            return

        if not self._dev_cache_repos:
            self._empty_relations_folder()

        git_env_vars = self._get_git_environment()

        for relation_key, relation in self.__usage_scenario['relations'].items():
            relation_path = self._relations_folder.joinpath(relation_key).resolve() # relation_key already checked in schema_checker

            self.__relations[relation_key] = {
                'url': relation['url'],
                'mount_path': relation_path.as_posix(),
            }

            command = ['git', 'clone', '--depth', '1']

            if 'branch' in relation:
                self.__relations[relation_key]['branch'] = relation['branch']
                command.append('-b')
                command.append(relation['branch'])

            command.append('--single-branch')
            command.append('--recurse-submodules')
            command.append('--shallow-submodules')
            command.append(relation['url'])
            command.append(relation_path.as_posix())

            # only skip checkout if switch active and files in dir present
            if self._dev_cache_repos and relation_path.exists() and relation_path.is_dir() and any(relation_path.iterdir()):
                print('Skipping clone of ', utils.filter_sensitive_data(relation['url']), 'as it was already present on disk and --dev-cache-repos was set')
            else:
                print('Cloning ', utils.filter_sensitive_data(relation['url']))
                subprocess.run(
                    command,
                    check=True,
                    capture_output=True,
                    encoding='UTF-8',
                    errors='replace',
                    env=git_env_vars,
                )

            if 'commit_hash' in relation:
                self._checkout_commit_hash(relation_path, relation['commit_hash'], context=f"relation '{relation_key}'")

            if problematic_symlink := self._find_outside_symlinks(relation_path):
                raise RuntimeError(f"Relation {relation_key} contained outside symlink: {problematic_symlink}\nGMT cannot handle this in URL or Cluster mode due to security concerns. Please change or remove the symlink or run GMT locally.")


            self.__relations[relation_key]['commit_hash'], self.__relations[relation_key]['commit_timestamp'] = get_repo_info(relation_path)
            self.__relations[relation_key]['commit_timestamp'] = str(self.__relations[relation_key]['commit_timestamp'])

    def _checkout_commit_hash(self, repo_path: Path, commit_hash: str, *, context='repository', uri_userinfo=None):
        print(f"Checking out commit {commit_hash} for {context}")

        # Branch, tag, or remote branch (e.g., main, feature/login, origin/main)
        # or Commit hash (short or full)
        pattern = r'^([a-zA-Z][a-zA-Z0-9_\-\./]*|[0-9a-f]{7,40})$'

        if not bool(re.fullmatch(pattern, commit_hash)):
            raise ValueError('Commit hash provided can only be branch, tag or SHA-1 Hash')

        command_opts = {
            'check': True,
            'capture_output': True,
            'encoding': 'UTF-8',
            'errors': 'replace',
            'cwd': repo_path,
            'env': self._get_git_environment(uri_userinfo),
        }

        try:
            subprocess.run(['git', 'checkout', commit_hash], **command_opts) # pylint: disable=subprocess-run-check

            return
        except subprocess.CalledProcessError:
            print(f"Commit {commit_hash} not available in shallow history for {context}. Fetching commit ...")

        subprocess.run(['git', 'fetch', '--depth', '1', 'origin', commit_hash], **command_opts) # pylint: disable=subprocess-run-check
        subprocess.run(['git', 'checkout', 'FETCH_HEAD'], **command_opts) # pylint: disable=subprocess-run-check

    # This method loads the yml file and takes care that the includes work and are secure.
    # It uses the tagging infrastructure provided by https://pyyaml.org/wiki/PyYAMLDocumentation
    # Inspiration from https://github.com/tanbro/pyyaml-include which we can't use as it doesn't
    # do security checking and has no option to select when imported
    def _load_yml_file(self):
        #pylint: disable=too-many-ancestors
        runner_join_paths = self._join_paths
        usage_scenario_file = self._join_paths(self._repo_folder, self._original_filename)

        # Usage scenario variables are replaced in the scalars of the parsed yml and not in the raw file text.
        # So a value can contain newlines, quotes, : or # without breaking the YAML, and it is never parsed as YAML.
        usage_scenario_variables = self.__usage_scenario_variables_resolved
        # Longest names first, so that a variable whose name is a prefix of another one cannot take its match
        variables_regex = re.compile(
            '|'.join(re.escape(key) for key in sorted(usage_scenario_variables, key=len, reverse=True))
        ) if usage_scenario_variables else None
        leftover_variables = set()
        removed_quote_modifiers = set()

        def replace_variable(match):
            key = match.group(0)
            self.__usage_scenario_variables_used_buffer.discard(key)
            return usage_scenario_variables[key]

        def replace_usage_scenario_variables(value):
            if '__GMT_VAR_' not in value:
                return value
            # The |quote modifier was removed. Without this check it would silently end up in the command as text
            removed_quote_modifiers.update(re.findall(r'__GMT_VAR_\w+__\|quote', value))
            text_outside_variables = value
            if variables_regex:
                text_outside_variables = variables_regex.sub('', value)
                value = variables_regex.sub(replace_variable, value)
            # Only the text outside of the given variables is checked, as their values may contain __GMT_VAR_ themselves
            leftover_variables.update(re.findall(r'__GMT_VAR_\w+__', text_outside_variables))
            return value

        def make_loader(replacer, usage_scenario_file, on_playwright_helper_include):
            class Loader(yaml.SafeLoader):
                # Every scalar is constructed through this method: keys, values and the arguments of !include.
                # This also applies to included files, as they are loaded with this Loader as well.
                # The variables are always replaced in the raw node value, so a replaced value is never replaced again.
                def construct_scalar(self, node):
                    value = super().construct_scalar(node)
                    # SafeLoader also passes MappingNodes here and then calls construct_scalar for one of their
                    # values again. That inner call already replaced the variables.
                    if isinstance(node, yaml.nodes.ScalarNode):
                        return replacer(value)
                    return value

                def get_constructed_nodes(self, node):
                    # We allow two types of includes
                    # !include <filename> => ScalarNode
                    # and
                    # !include <filename> <selector> => SequenceNode
                    if isinstance(node, yaml.nodes.ScalarNode):
                        nodes = [self.construct_scalar(node)]
                    elif isinstance(node, yaml.nodes.SequenceNode):
                        nodes = self.construct_sequence(node)
                    else:
                        raise ValueError("We don't support Mapping Nodes to date")

                    return nodes

                def process_include(self, filename, nodes):
                    with open(filename, 'r', encoding='UTF-8') as f:
                        usage_scenario = f.read()

                    # We want to enable a deep search for keys
                    def recursive_lookup(k, d):
                        if k in d:
                            return d[k]
                        for v in d.values():
                            if isinstance(v, dict):
                                return recursive_lookup(k, v)
                        return None

                    # We can use load here as the Loader extends SafeLoader
                    if len(nodes) == 1:
                        # There is no selector specified
                        return yaml.load(usage_scenario, Loader)

                    return recursive_lookup(nodes[1], yaml.load(usage_scenario, Loader))

            def include_gmt_helper(loader: Loader, node):
                nodes = loader.get_constructed_nodes(node)

                if not re.fullmatch(r'gmt-playwright(?:-headful)?(?:-with-cache)?\.yml', nodes[0]):
                    raise ValueError(f"You tried include unallowed files with !include-gmt-helper function. Included files must conform to regex gmt-playwright(?:-headful)?(?:-with-cache)?\\.yml but actually is {nodes[0]}")

                filename = runner_join_paths(f"{GMT_ROOT_DIR}/templates/partials/", nodes[0], force_path_as_root=True, force_path_in_repo=False)

                # Signalled here and not by searching the file text, as the filename may come from a usage scenario
                # variable and is only known after the replacement
                on_playwright_helper_include()

                return loader.process_include(filename, nodes)

            def include(loader: Loader, node):
                nodes = loader.get_constructed_nodes(node)

                try:
                    usage_scenario_dir = usage_scenario_file.parent
                    filename = runner_join_paths(usage_scenario_dir, nodes[0], force_path_as_root=True)
                except ValueError as exc:
                    raise ValueError(f"Included compose file \"{nodes[0]}\" may only be in the same directory as the usage_scenario file as otherwise relative context_paths and volume_paths cannot be mapped anymore") from exc

                return loader.process_include(filename, nodes)

            Loader.add_constructor('!include', include)
            Loader.add_constructor('!include-gmt-helper', include_gmt_helper)
            return Loader


        # We set the working folder now to the actual location of the usage_scenario
        if '/' in self._original_filename.as_posix():
            self.__working_folder_rel = self._original_filename.parent
            self.__working_folder = usage_scenario_file.parent
            print("Working folder changed to ", self.__working_folder.as_posix())


        def enable_playwright_ipc():
            self.__include_playwright_ipc = True

        with open(usage_scenario_file, 'r', encoding='utf-8') as f:
            usage_scenario = f.read()

            Loader = make_loader(
                replacer=replace_usage_scenario_variables,
                usage_scenario_file=usage_scenario_file,
                on_playwright_helper_include=enable_playwright_ipc,
            )

            # We can use load here as the Loader extends SafeLoader
            yml_obj = yaml.load(usage_scenario, Loader)

            #Check that all variables have been replaced. Comments are not checked, as they are not part of the parsed yml
            if leftover_variables:
                raise ValueError(f"Unreplaced leftover variables are still in usage_scenario: {sorted(leftover_variables)}. Please add variables when submitting run.")

            if removed_quote_modifiers:
                raise ValueError(f"The |quote modifier is not supported anymore: {sorted(removed_quote_modifiers)}. Put the variable into the environment of the service and use it as \"$NAME\" in a command with a shell instead.")

            if len(self.__usage_scenario_variables_used_buffer) > 0:
                raise ValueError(f"Usage Scenario Variables '{self.__usage_scenario_variables_used_buffer}' was not used in usage scenario. Please remove it or add it to the usage scenario.")

            # Now that we have parsed the yml file we need to check for the special case in which we have a
            # compose-file key. In this case we merge the data we find under this key but overwrite it with
            # the data from the including file.

            # We need to write our own merge method as dict.update doesn't do a "deep" merge
            def merge_dicts(dict1, dict2):
                if isinstance(dict1, dict):
                    for k, v in dict2.items():
                        if k in dict1 and isinstance(v, dict) and isinstance(dict1[k], dict):
                            merge_dicts(dict1[k], v)
                        else:
                            dict1[k] = v
                    return dict1
                return dict2

            new_dict = {}

            if 'compose-file' in yml_obj.keys():
                if not isinstance(yml_obj['compose-file'], dict):
                    raise ValueError('magic key "compose-file" did not resolve correctly. Did you use the correcty syntax (without any quotes): !include FILENAME.yml  ?')
                for k,v in yml_obj['compose-file'].items():
                    if k in yml_obj:
                        new_dict[k] = merge_dicts(v,yml_obj[k])
                    else: # just copy over if no key exists in usage_scenario
                        yml_obj[k] = v
                del yml_obj['compose-file']

            yml_obj.update(new_dict)

            if 'flow-prepend' in yml_obj.keys():
                if not isinstance(yml_obj['flow-prepend'], list):
                    raise ValueError('magic key "flow-prepend" must be a list to be able to be processed as include')
                if 'flow' not in yml_obj:
                    yml_obj['flow'] = {} # flow might still be empty here. Only in syntax check after it must be non empty
                yml_obj['flow-prepend'].extend(yml_obj['flow'])
                yml_obj['flow'] = yml_obj['flow-prepend']
                del yml_obj['flow-prepend']


            # If a service is defined as None we remove it. This is so we can have a compose file that starts
            # all the various services but we can disable them in the usage_scenario. This is quite useful when
            # creating benchmarking scripts and you want to have all options in the compose but not in each benchmark.
            # The cleaner way would be to handle an empty service key throughout the code but would make it quite messy
            # so we chose to remove it right at the start.
            for key in [sname for sname, content in yml_obj.get('services', {}).items() if content is None]:
                del yml_obj['services'][key]

            self.__usage_scenario = yml_obj
            self._usage_scenario_original = deepcopy(yml_obj) # not able to freeze dict here already .see comment in _inital_parse


    def _initial_parse(self):

        schema_checker = SchemaChecker(validate_compose_flag=True)
        # schema checker alters the dict as it uses type(old_dict) to create internal copies ... sadly no way around
        # this than to freeze the dict after checking at this stage
        schema_checker.check_usage_scenario(self._usage_scenario_original)
        self._usage_scenario_original = freeze_dict(self._usage_scenario_original)

        print(TerminalColors.HEADER, '\nHaving Usage Scenario ', self.__usage_scenario['name'], TerminalColors.ENDC)
        print('From: ', self.__usage_scenario['author'])
        print('Description: ', self.__usage_scenario['description'], '\n')

        if self._allow_unsafe:
            print(TerminalColors.WARNING, arrows('Warning: Runner is running in unsafe mode'), TerminalColors.ENDC)

        has_host_flows = any(flow_runs_on_host(flow) for flow in self.__usage_scenario.get('flow', []))
        if has_host_flows and not User(self._user_id).can_use_orchestrator('host'):
            raise PermissionError(f"The usage scenario contains flows that are configured to run directly on the host (container: null), but host execution is not permitted for your user (id: {self._user_id}). The user needs the 'host' orchestrator capability (measurement.orchestrators.host).")
        if has_host_flows:
            self._append_and_print_warning('Some flows will execute directly on the host system (container: null) instead of inside a container. These commands are not sandboxed and the measurement data is not directly comparable to fully containerized runs.')

        if self.__usage_scenario.get('architecture') is not None and self._architecture != self.__usage_scenario['architecture'].lower():
            raise RuntimeError(f"Specified architecture does not match system architecture: system ({self._architecture}) != specified ({self.__usage_scenario.get('architecture')})")

        for key, custom_metric in self.__usage_scenario.get('custom_metrics', {}).items():
            safe_key = f"custom_{key}"
            if custom_metric.get('regex', '').strip() == '':
                # Important: Before we had here a 10,19 timestamp and where upgrading it from second to
                # microsecond precision. This lead to errors in correct phase attribution by ghosting into previous phases
                # Timing must be at least microsecond precision
                custom_metric['regex'] = rf"^(\d{{16,19}}) {key}=(\d+)$" # default fallback regex
            self.__custom_metrics[safe_key] = custom_metric
            if custom_metric.get('sci', False):
                self.__sci_metrics.append(safe_key)

    def _prepare_docker(self):
        # Disable Docker CLI hints (e.g. "What's Next? ...")
        os.environ['DOCKER_CLI_HINTS'] = 'false'

    def _resolve_container_name(self, service_name, service_config):
        base_name = service_config.get('container_name', service_name)
        return utils.container_name(base_name), base_name

    def _check_running_containers_before_start(self):
        result = subprocess.run(['docker', 'ps' ,'--format', '{{.Names}}'],
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                check=True, encoding='UTF-8', errors='replace')
        for line in result.stdout.splitlines():
            for running_container in line.split(','): # if docker container has multiple tags, they will be split by comma, so we only want to
                for service_name in self.__usage_scenario.get('services', {}):
                    container_name, _ = self._resolve_container_name(service_name, self.__usage_scenario['services'][service_name])

                    if running_container == container_name:
                        raise PermissionError(f"Container '{container_name}' is already running on system. Please close it before running the tool.")

    def _check_container_is_running(self, container_name: str, step_description: str, image_name: str | None = None):
        check_ps = subprocess.run(['docker', 'ps', '-q', '-f', f'name={container_name}'],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,
                                  check=False, encoding='UTF-8', errors='replace')
        if not check_ps.stdout.strip():
            # Container not running - this is an error condition that requires raising an exception
            logs_ps = subprocess.run(
                ['docker', 'logs', container_name],
                check=False,
                capture_output=True,
                encoding='UTF-8',
                errors='replace',
            )
            inspect_ps = subprocess.run(
                ['docker', 'inspect', '--format={{.State.ExitCode}}', container_name],
                check=False,
                capture_output=True,
                encoding='UTF-8',
                errors='replace',
            )
            exit_code = inspect_ps.stdout.strip() if inspect_ps.returncode == 0 else "unknown"

            if exit_code == "0":  # string check cause we get exit code from Docker API
                # Container exited with a successful exit code
                raise RuntimeError(f"Container '{container_name}' exited during {step_description} (exit code: {exit_code}). This indicates the container completed execution immediately (e.g., hello-world commands) or has configuration issues (invalid entrypoint, missing command).\nContainer logs:\n\n========== Stdout ==========\n{logs_ps.stdout}\n\n========== Stderr ==========\n{logs_ps.stderr}")
            elif exit_code == "137": # string check cause we get exit code from Docker API
                raise MemoryError(f"Container '{container_name}' failed during {step_description} with exit code 137. This is likely due to an Out-of-Memory Error or because the runtime force-stopped the container. Please check if you can instruct the startup process to use less memory or higher resource limits on the container or if you are accessing security kernel features in your container. The set memory for the container is exposed in the ENV var: GMT_CONTAINER_MEMORY_LIMIT\nContainer logs:\n\n========== Stdout ==========\n{logs_ps.stdout}\n\n========== Stderr ==========\n{logs_ps.stderr}")
            else:
                # Container failed with non-zero or unknown exit code
                if not image_name:
                    image_ps = subprocess.run(
                        ['docker', 'inspect', '--format={{.Config.Image}}', container_name],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='UTF-8', errors='replace', check=False
                        )
                    if image_ps.returncode != 0:
                        raise RuntimeError(f"Container '{container_name}' failed during {step_description} but could not retrieve image information for architecture compatibility check. Docker inspect error: {image_ps.stderr.strip()}")
                    image_name = image_ps.stdout.strip()

                compatibility_info = container_compatibility.check_image_architecture_compatibility(image_name)
                compatibility_status = compatibility_info['status']

                if compatibility_status == CompatibilityStatus.INCOMPATIBLE:
                    raise RuntimeError(f"Container '{container_name}' failed during {step_description} due to architecture incompatibility (exit code: {exit_code}). Image architecture is '{compatibility_info['image_arch']}' but host architecture is '{compatibility_info['host_arch']}' and emulation is not available.\nContainer logs:\n\n========== Stdout ==========\n{logs_ps.stdout}\n\n========== Stderr ==========\n{logs_ps.stderr}")
                elif compatibility_status == CompatibilityStatus.EMULATED:
                    raise RuntimeError(f"Container '{container_name}' failed during {step_description}, possibly due to emulation issues (exit code: {exit_code}). Image architecture is '{compatibility_info['image_arch']}' but host architecture is '{compatibility_info['host_arch']}'. Container was running via emulation.\nContainer logs:\n\n========== Stdout ==========\n{logs_ps.stdout}\n\n========== Stderr ==========\n{logs_ps.stderr}")
                else:
                    raise RuntimeError(f"Container '{container_name}' failed during {step_description} (exit code: {exit_code}). This indicates startup issues such as missing dependencies, invalid entrypoints, or configuration problems.\nContainer logs:\n\n========== Stdout ==========\n{logs_ps.stdout}\n\n========== Stderr ==========\n{logs_ps.stderr}")

    def _store_active_containers(self):
        containers = { ctr['name'] : {'id': cid, 'mem_limit': ctr['mem_limit'], 'cpus': ctr['cpus'], 'cpuset': ctr['cpuset'], 'memory_swap': ctr['memory_swap'], 'oom_score_adj': ctr['oom_score_adj'], 'image': ctr['image'], 'image_size': ctr['image_size'], 'mounts': ctr['mounts']} for cid, ctr in self.__containers.items()}

        DB().query("""
            UPDATE runs
            SET containers = %s
            WHERE id = %s
            """, params=(json.dumps(utils.filter_sensitive_data_structure(containers)), self._run_id))

    def _check_running_containers(self, step_description: str):
        for container_info in self.__containers.values():
            self._check_container_is_running(container_info['name'], step_description)

    def _populate_image_names(self):
        for service_name, service in self.__usage_scenario.get('services', {}).items():
            if not service.get('image', None): # image is a non-mandatory field. But we need it, so we tmp it
                if self._dev_cache_build:
                    service['image'] = f"{service_name}"
                else:
                    service['image'] = f"{service_name}_{random.randint(500000,10000000)}"

    def _populate_cpu_and_memory_limits(self):
        if self._dev_no_resource_limits:
            print("Skipping detection of resource limit for container due to --dev-no-resource-limits")
            return

        services = self.__usage_scenario.get('services', {})

        assignable_memory = resource_limits.get_assignable_memory()
        ASSIGNABLE_CPUS = resource_limits.get_assignable_cpus()

        to_be_assigned_services = []
        for service_name, service in services.items():
            # wildly the docker compose spec allows deploy to be None
            # ... thus we need to check and cannot .get()
            if 'deploy' in service and service['deploy'] is not None and (memory := service['deploy'].get('resources', {}).get('limits', {}).get('memory', None)) is not None:
                del service['deploy']['resources']['limits']['memory']
                service['mem_limit'] = memory
            if service.get('mem_limit') is None:
                to_be_assigned_services.append(service_name)
            else:
                service['mem_limit'] = resource_limits.docker_memory_to_bytes(service['mem_limit']) # always translate stuff like "4G" to pure numeric value
                if service['mem_limit'] > assignable_memory:
                    raise ValueError(f"You are trying to assign more memory to service {service_name} than is left available on host system and already assigned containers. Requested memory: {service['mem_limit']} Bytes. Left unassigned memory: {assignable_memory} Bytes")
                assignable_memory -= service['mem_limit']

            if 'deploy' in service and service['deploy'] is not None and (cpus := service['deploy'].get('resources', {}).get('limits', {}).get('cpus', None)) is not None:
                del service['deploy']['resources']['limits']['cpus']
                service['cpus'] = cpus
            requested_cpus = float(service.get('cpus', 0))
            if requested_cpus == 0:
                # we do not want to auto enforce CPU limits. So we re-map the limit spec here to the host system for transparency and for comparing with other runs
                service['cpus'] = ASSIGNABLE_CPUS
            elif requested_cpus > ASSIGNABLE_CPUS:
                raise ValueError(f"You are trying to assign more cpus to service {service_name} than is available host system. Requested CPUs: {requested_cpus}. Available CPUs: {ASSIGNABLE_CPUS}")



        service_count = len(to_be_assigned_services)
        if service_count > 0:
            memory_per_service = math.floor(assignable_memory/service_count)
            if memory_per_service < 1024**3:
                self._append_and_print_warning('Auto-assigned memory for containers was less than 1 GB per container because no more memory was available to the host. If you feel that this is too low please set memory limits manually or upgrade to a bigger host.')
            for service_name in to_be_assigned_services:
                services[service_name]['mem_limit'] = memory_per_service


    def _remove_docker_images(self):
        print(TerminalColors.HEADER, '\nRemoving all temporary GMT images', TerminalColors.ENDC)

        config = GlobalConfig().config

        if self._dev_cache_build:
            print('Skipping removing of all temporary GMT images skipped due to --dev-cache-build')
            return

        host_platform.remove_gmt_tmp_images()

        if self._full_docker_prune:
            print(TerminalColors.HEADER, '\nStopping and removing all containers, build caches, volumes and images on the system', TerminalColors.ENDC)
            host_platform.stop_all_docker_containers()
            host_platform.remove_docker_images_except(config['measurement']['full_docker_prune_whitelist'])

            subprocess.run(['docker', 'system', 'prune' ,'--force', '--volumes'], check=True)
        elif self._docker_prune:
            print(TerminalColors.HEADER, '\nRemoving all unassociated build caches, networks volumes and stopped containers on the system', TerminalColors.ENDC)
            subprocess.run(['docker', 'system', 'prune' ,'--force', '--volumes'], check=True)
        else:
            print(TerminalColors.WARNING, arrows('Warning: GMT is not instructed to prune docker images and build caches. \nWe recommend to set --docker-prune to remove build caches and anonymous volumes, because otherwise your disk will get full very quickly. If you want to measure also network I/O delay for pulling images and have a dedicated measurement machine please set --full-docker-prune'), TerminalColors.ENDC)

    '''
        A machine will always register in the database on run.
        This means that it will write its machine_id and machine_descroption to the machines table
        and then link itself in the runs table accordingly.
    '''
    def _register_machine_id(self):

        if self._dev_no_save:
            return

        config = GlobalConfig().config
        if config['machine'].get('id') is None \
            or not isinstance(config['machine']['id'], int) \
            or config['machine'].get('description') is None \
            or config['machine']['description'] == '':
            raise RuntimeError('You must set machine id and machine description')

        machine = Machine(machine_id=config['machine'].get('id'), description=config['machine'].get('description'))
        machine.register()


    def _setup_carbon_simulator(self):
        print(TerminalColors.HEADER, '\nSetting up carbon simulator', TerminalColors.ENDC)

        # We need to do this as when common is present but has no entries it is parsed as None so the old implementation would fail
        config = (GlobalConfig().config.get('measurement') or {}).get('metric_providers') or {}
        config = (config.get('common') or {}).get('carbon_intensity_elephant_machine') or {}
        if config == {}:
            raise MetricProviderConfigurationError('Carbon simulation was requested, but no carbon_intensity_elephant_machine provider config was found in config.yml')

        if not config.get('region') or not isinstance(config.get('elephant'), dict):
            raise MetricProviderConfigurationError('Please set the location config option for CarbonIntensityElephantMachineProvider in the config.yml')


        host = config['elephant'].get('host', 'localhost')
        port = config['elephant'].get('port', '8085')
        protocol = config['elephant'].get('protocol', 'http')

        base_url = f"{protocol}://{host}:{port}"

        try:
            self.__carbon_simulation_uuid = uuid.UUID(str(self._carbon_simulation), version=4)
        except ValueError:
            response = requests.post(
                f"{base_url}/simulation",
                json={'carbon_values': self._carbon_simulation,},
                timeout=30
            )
            response.raise_for_status()
            self.__carbon_simulation_uuid = uuid.UUID(response.json().get('simulationId'))

    def _initialize_run(self):
        print(TerminalColors.HEADER, '\nInitializing run', TerminalColors.ENDC)

        if self._dev_no_save:
            self._run_id = None
            print('Skipping initialization of run due to --dev-no-save')
            return self._run_id

        config = GlobalConfig().config

        gmt_hash, _ = get_repo_info(GMT_ROOT_DIR)

        # There are two ways we get hardware info. First things we don't need to be root to do which we get through
        # a method call. And then things we need root privilege which we need to call as a subprocess with sudo. The
        # install.sh script should have added the script to the sudoes file.
        machine_specs = hardware_info.get_default_values()

        if len(hardware_info_root.get_root_list()) > 0:
            python_realpath = Path('/usr/bin/python3').resolve(strict=True) # bc typically symlinked to python3.12 or similar
            ps = subprocess.run(['sudo', python_realpath.as_posix(), '-I', '-B', '-S', Path('/usr/local/bin/green-metrics-tool/hardware_info_root.py').resolve(strict=True)], stdout=subprocess.PIPE, cwd=GMT_ROOT_DIR, check=True, encoding='UTF-8', errors='replace')
            machine_specs_root = json.loads(ps.stdout)
            machine_specs.update(machine_specs_root)

        measurement_config = {}

        measurement_config['measurement_settings'] = utils.sanitize_config({k: v for k, v in config['measurement'].items() if k != 'metric_providers'}) # filter out static metric providers which might not be relevant for platform we are running on
        measurement_config['configured_metric_providers'] = utils.sanitize_config(utils.get_metric_providers(config, self._disabled_metric_providers)) # get only the providers relevant to our platform
        measurement_config['cluster_settings'] = utils.sanitize_config(config.get('cluster', {})) # untypical that it is empty, but it does not necessarily need to exist
        measurement_config['machine_settings'] = config['machine']
        measurement_config['allowed_run_args'] = self._allowed_run_args
        measurement_config['sci'] = self._sci
        measurement_config['disabled_metric_providers'] = self._disabled_metric_providers
        measurement_config['custom_metrics'] = self.__custom_metrics
        measurement_config['phase_padding'] = self._phase_padding_ms

        params=(self._job_id, self._name, self.__clean_uri, self._branch, self._original_filename.as_posix(), json.dumps(self.__relations),
                self._commit_hash, self._commit_timestamp, json.dumps(self._arguments),
                json.dumps(machine_specs), json.dumps(measurement_config),
                json.dumps(utils.filter_sensitive_data_structure(self._usage_scenario_original)), json.dumps(self._usage_scenario_variables), list(self._category_ids) if self._category_ids else None,
                gmt_hash,
                GlobalConfig().config['machine']['id'], self._user_id,
        )

        # general approach as it is better to maintain when we add new items
        params = [
            utils.filter_sensitive_data(item) if isinstance(item, str) else item
            for item in params
        ]

        # We issue a fetch_one() instead of a query() here, cause we want to get the RUN_ID
        self._run_id = DB().fetch_one("""
                INSERT INTO runs (
                    job_id, name, uri, branch, filename, relations,
                    commit_hash, commit_timestamp, runner_arguments,
                    machine_specs, measurement_config,
                    usage_scenario, usage_scenario_variables, category_ids, gmt_hash,
                    machine_id, user_id, created_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, NOW()
                )
                RETURNING id
                """, params=params)[0]
        return self._run_id

    def _import_metric_providers(self):
        print(TerminalColors.HEADER, '\nImporting metric providers', TerminalColors.ENDC)

        if self._dev_no_metrics:
            print('Skipping import of metric providers due to --dev-no-metrics')
            return

        metric_providers = utils.get_metric_providers(GlobalConfig().config)

        if not metric_providers:
            print(TerminalColors.WARNING, arrows('No metric providers were configured in config.yml. Was this intentional?'), TerminalColors.ENDC)
            return

        # A usage scenario without services will never have containers. Instead of guarding all
        # call sites we move the container bound metric providers to the disabled providers.
        if not self.__usage_scenario.get('services'):
            for metric_provider in metric_providers:
                if metric_provider.endswith('_container') and metric_provider not in self._disabled_metric_providers:
                    self._append_and_print_warning(f"Disabling {metric_provider} as it needs containers and no containers are part of this run")
                    self._disabled_metric_providers.append(metric_provider)

        self._initialize_folder(self._metrics_folder) # should be cleared for a new run, bc we otherwise do not understand which files are new

        for metric_provider in metric_providers: # will iterate over keys
            module_path = f"metric_providers.{metric_provider.replace('_', '.')}.provider"
            class_name = "".join([token.capitalize() for token in metric_provider.split('_')]) + "Provider"
            conf = metric_providers[metric_provider] or {}

            if metric_provider in self._disabled_metric_providers:
                print(TerminalColors.WARNING, arrows(f"Not importing {metric_provider} as disabled per user settings"), TerminalColors.ENDC)
                continue

            optional_conf = {}

            if self.__carbon_simulation_uuid is not None:
                if metric_provider == 'carbon_intensity_elephant_machine':
                    optional_conf['simulation_uuid'] = str(self.__carbon_simulation_uuid)

            # To be Implemented: Currently there is no way of disabling metric provider checks separately with --dev-no-system-checks arguments
            # Currently I believe there is no valid use case. Implement this once we have one. Otherwise using the full switch seems sufficient for now
            if self._dev_no_system_checks is True:
                optional_conf['skip_check'] = True

            print(f"Importing {class_name} from {module_path}")
            module = importlib.import_module(module_path)

            merged_conf = {**conf, **optional_conf, 'folder': self._metrics_folder}

            metric_provider_obj = getattr(module, class_name)(**merged_conf)
            print(f"Configuration is {utils.sanitize_config(merged_conf)}")

            self.__metric_providers.append(metric_provider_obj)

            if hasattr(metric_provider_obj, 'get_docker_params'):
                services_list = ",".join(list(self.__usage_scenario.get('services', {}).keys()))
                self.__docker_params += metric_provider_obj.get_docker_params(no_proxy_list=services_list)


        self.__metric_providers.sort(key=lambda item: 'rapl' not in item.__class__.__name__.lower())

    def _download_dependencies(self):
        print(TerminalColors.HEADER, '\nDownloading dependencies', TerminalColors.ENDC)

        if self._skip_download_dependencies:
            print('Skipping downloading dependencies due to --skip-download-dependencies')
            return

        subprocess.run(['docker', 'pull', 'martizih/kaniko:slim'], check=True)

    def _get_build_info(self, service):
        if isinstance(service['build'], str):
            # If build is a string we can assume the short form
            context = service['build']
            dockerfile = 'Dockerfile'
            args = {}
            target = None
        else:
            context =  service['build'].get('context', '.')
            dockerfile = service['build'].get('dockerfile', 'Dockerfile')
            args = service['build'].get('args', {})
            target = service['build'].get('target', None)

        return context, dockerfile, args, target

    def _remove_kaniko_build_cache_volume(self):
        if self._dev_cache_build:
            print('Skipping removing of kaniko build cache volume due to --dev-cache-build')
            return

        print('Removing kaniko build cache volume')
        # no check=True, as the volume might not exist. We do not want to fail here
        subprocess.run(['docker', 'volume', 'rm', '-f', utils.kaniko_build_cache_volume_name()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    def _clean_image_name(self, name):
        # clean up image name for problematic characters
        name = re.sub(r'[^A-Za-z0-9_]', '_', name)
        # only lowercase letters are allowed for tags
        name = name.lower()
        # utils.gmt_tmp_image_name() appends the pytest-xdist worker suffix (see its own docstring
        # for why this machine-wide, cross-run cache tag needs one) - the same helper is used by
        # host_platform.remove_gmt_tmp_images() and by test assertions, so all three stay in sync.
        return utils.gmt_tmp_image_name(name)

    def _build_docker_images(self):
        print(TerminalColors.HEADER, '\nBuilding Docker images', TerminalColors.ENDC)

        # technically the usage_scenario needs no services and can also operate on an empty list
        # This use case is when you have running containers on your host and want to benchmark some code running in them
        for _, service in self.__usage_scenario.get('services', {}).items():
            # minimal protection from possible shell escapes.
            # since we use subprocess without shell we should be safe though
            if re.findall(r'(\.\.|\$|\'|"|`|!)', service['image']):
                raise ValueError(f"In scenario file the builds contains an invalid image name: {service['image']}")

            tmp_img_name = self._clean_image_name(service['image'])

            # If we are in developer repeat runs check if the docker image has already been built
            try:
                subprocess.run(['docker', 'inspect', '--type=image', tmp_img_name],
                                         stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE,
                                         encoding='UTF-8',
                                         errors='replace',
                                         check=True)
                # The image exists so exit and don't build
                print(f"Image {service['image']} exists in build cache. Skipping build ...")
                continue
            except subprocess.CalledProcessError:
                pass

            if 'build' in service:
                context, dockerfile, args, target = self._get_build_info(service)
                print(f"Building {service['image']}")
                self.__notes_helper.add_note( note=f"Building {service['image']}", detail_name='[NOTES]', timestamp=int(time.time_ns() / 1_000))

                # Make sure the context docker file exists and is not trying to escape some root. We don't need the returns
                context_path = self._join_paths(self.__working_folder, context) # context is currently where the filename is. but it can be moved to a lower level if it does not exit the repo dir
                self._join_paths(context_path, dockerfile)

                repo_mount_path = service.get('folder-destination', '/tmp/repo')
                if ',' in repo_mount_path: # when supplying a comma a user can repeat the ,src= directive effectively altering the source to be mounted
                    raise ValueError(f"Repo mount path may not contain commas (,) in the name: {repo_mount_path}")

                # NEVER mount the repository or relations writeable. They are bind mounted into every container, so writes of one
                # container are seen by all others (and change the host checkout). They must be mounted readonly or copied.
                docker_build_command = ['docker', 'run', '--rm']

                docker_build_command.extend(
                    ['--mount', 'type=volume,dst=/workspace',
                    # named volume shared by all builds of this run, so multi-stage builds and services sharing base layers can re-use cached layers
                    # It is removed in cleanup() to not leak cached state into subsequent runs
                    '--mount', f"type=volume,source={utils.kaniko_build_cache_volume_name()},target=/cache",
                    # if we ever decide here to copy and not link in read-only we must NOT copy resolved symlinks, as they can be malicious
                    '--mount', f"type=bind,source={self._repo_folder.as_posix()},target={repo_mount_path},readonly", # this is the folder where the usage_scenario is!
                    '--mount', f"type=bind,source={self._build_dir.as_posix()},target=/output"]
                )

                if self._docker_credentials:
                    docker_build_command.extend([
                        '--mount',
                        f"type=bind,source={self._docker_config_dir.joinpath('kaniko_config.json').as_posix()},target=/kaniko/.docker/config.json,readonly",
                    ])

                for relation_key, relation in self.__relations.items():
                    # still check for , although checked in schema checker to not de-sync when we ever allow commas
                    if ',' in relation['mount_path']:
                        raise ValueError(f"Relation mount path may not contain commas (,) in the name: {relation['mount_path']}")
                    docker_build_command.append('--mount')
                    docker_build_command.append(f"type=bind,source={relation['mount_path']},target=/tmp/relations/{relation_key},readonly") # relation_key already checked in schema_checker

                docker_build_command.append('martizih/kaniko:slim')

                # from here args for kaniko directly
                docker_build_command.extend(

                    [f"--dockerfile={repo_mount_path}/{self.__working_folder_rel.as_posix()}/{context}/{dockerfile}",
                    '--context', f'dir://{repo_mount_path}/{self.__working_folder_rel.as_posix()}/{context}',
                    f"--destination={tmp_img_name}",
                    f"--tar-path=/output/{tmp_img_name}.tar",
                    '--cleanup=true',
                    '--cache=true',
                    '--cache-dir=/cache/base-images',
                    '--cache-repo=oci:/cache/layers',
                    '--no-push']
                )

                if target:
                    docker_build_command.append(f"--target={target}")

                for arg_dict in args:
                    for arg_key, arg_value in arg_dict.items():
                        docker_build_command.append(f"--build-arg={arg_key}={arg_value}")

                # docker agent might be configured to pull from a different, maybe even insecure registry
                # We want to mirror that behaviour in GMT as we see it used in specially configured environments
                # where custom docker registries are used
                docker_info = subprocess.check_output(['docker', 'info', '--format', '{{ json .RegistryConfig.Mirrors }}'], encoding='UTF-8', errors='replace')
                if docker_info and (mirrors := json.loads(docker_info)):
                    for mirror in mirrors:
                        if 'http://' in mirror:
                            mirror = mirror[7:]
                            docker_build_command.append('--registry-mirror')
                            docker_build_command.append(mirror)
                            docker_build_command.append('--insecure-pull')
                            docker_build_command.append('--insecure-registry')
                            docker_build_command.append(mirror)
                        else: # https
                            mirror = mirror[8:]
                            docker_build_command.append('--registry-mirror')
                            docker_build_command.append(mirror)

                if self.__docker_params:
                    docker_build_command[2:2] = self.__docker_params

                print(' '.join(docker_build_command))

                if self._dev_stream_outputs:
                    output_behaviour = None
                    print(TerminalColors.WARNING, arrows('Container Build output is streamed. Please note that this disallows capturing of errors and build outputs in logs and error messages.'), TerminalColors.ENDC)
                else:
                    output_behaviour = subprocess.PIPE

                if self._measurement_total_duration:
                    ps = subprocess.run(docker_build_command, stdout=output_behaviour, stderr=output_behaviour, encoding='UTF-8', errors='replace', timeout=self._measurement_total_duration, check=False)
                else:
                    ps = subprocess.run(docker_build_command, stdout=output_behaviour, stderr=output_behaviour, encoding='UTF-8', errors='replace', check=False)

                if ps.returncode != 0:
                    raise subprocess.CalledProcessError(ps.returncode, 'Docker build failed', output=ps.stdout, stderr=ps.stderr)

                # import the docker image locally
                image_import_command = ['docker', 'load', '-q', '-i', self._build_dir.joinpath(f"{tmp_img_name}.tar").as_posix()]
                print(' '.join(image_import_command))
                ps = subprocess.run(image_import_command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='UTF-8', errors='replace', check=False)

                if ps.returncode != 0 or ps.stderr != "":
                    raise subprocess.CalledProcessError(ps.returncode, 'Docker image import failed', output=ps.stdout, stderr=ps.stderr)

            else:
                print(f"Pulling {service['image']}")
                self.__notes_helper.add_note( note=f"Pulling {service['image']}" , detail_name='[NOTES]', timestamp=int(time.time_ns() / 1_000))

                # We decided here against an implementation with subprocess.Popen and then iterative calling process.stdout.readline to stream the output
                # bc the docker pull command does not stream the interactive progress bar. Only the lines when a layer finished with downloading
                # Since this information does not provide info how long the image download still will take we opted for keeping this pull call less complex
                # So you have to stare at the "Pulling XYZ" command until it is finished :)
                pull_env = os.environ.copy()
                if self._docker_credentials and self._docker_config_dir.exists():
                    pull_env['DOCKER_CONFIG'] = self._docker_config_dir.as_posix()
                ps_pull = subprocess.run(['docker', 'pull', service['image']], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='UTF-8', errors='replace', check=False, env=pull_env)

                if ps_pull.returncode != 0:
                    print(f"Error: {ps_pull.stderr} \n {ps_pull.stdout}")

                    # Check if it's an architecture mismatch error
                    stderr_lower = ps_pull.stderr.lower()
                    if "no matching manifest" in stderr_lower:
                        # This is definitely an architecture mismatch - create appropriate error
                        host_arch = container_compatibility.get_native_architecture()
                        raise RuntimeError(f"Architecture incompatibility detected: Docker image '{service['image']}' is not available for host architecture '{host_arch}'")

                    # Handle other Docker pull failures
                    if not sys.stdin.isatty():
                        raise subprocess.CalledProcessError(
                            ps_pull.returncode,
                            f"Docker pull failed. Is your image name correct and are you connected to the internet: {service['image']}",
                            output=ps_pull.stdout,
                            stderr=ps_pull.stderr
                        )
                    print(TerminalColors.OKCYAN, '\nThe docker image could not be pulled. Since you are working locally we can try looking in your local images. Do you want that? (y/N).', TerminalColors.ENDC)
                    if sys.stdin.readline().strip().lower() != 'y':
                        raise subprocess.CalledProcessError(
                            ps_pull.returncode,
                            f"Docker pull failed. Is your image name correct and are you connected to the internet: {service['image']}",
                            output=ps_pull.stdout,
                            stderr=ps_pull.stderr
                        )
                    ps_inpsect = subprocess.run(['docker', 'inspect', '--type=image', service['image']],
                         stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE,
                         encoding='UTF-8',
                         errors='replace',
                         check=False)

                    if ps_inpsect.returncode != 0:
                        raise subprocess.CalledProcessError(
                            ps_pull.returncode, # still using original ps
                            f"Docker pull failed and image does not exist locally. Is your image name correct and are you connected to the internet: {service['image']}",
                            output=ps_pull.stdout,  # still using original ps
                            stderr=ps_pull.stderr) # still using original ps

                    print('Docker image found locally. Tagging now for use in cached runs ...')


                # tagging must be done in pull and local case, so we can get the correct container later
                subprocess.run(['docker', 'tag', service['image'], tmp_img_name], check=True)


        # Delete the directory /tmp/gmt_docker_images as we do not want to keep the tar and the loaded image
        # maybe create a switch here later to keep this artifact if we have a use case ...
        # On macOS we wipe contents in place to keep the inode stable: this dir is bind-mounted
        # into kaniko as /output, and Docker Desktop's virtiofs caches inode<->path mappings.
        self._initialize_folder(self._build_dir)

    def _collect_image_sizes(self):
        # Attached to the container data in [BOOT] and stored with the containers.
        # Determined here already, as inspecting them in [BOOT] would distort the measurement of that phase.
        # docker history only queries the daemon metadata and does not touch the file system caches of repository or mounts
        print(TerminalColors.HEADER, '\nCollecting image sizes', TerminalColors.ENDC)

        for service_name, service in self.__usage_scenario.get('services', {}).items():
            tmp_img_name = self._clean_image_name(service['image'])

            # Sum of all uncompressed layers. Do not use .Size of docker image inspect: Depending on docker version and image store
            # (classic / containerd) it is the uncompressed size, the compressed size or the sum of both.
            output = subprocess.check_output(
                ['docker', 'history', '--human=false', '--format={{.Size}}', tmp_img_name],
                encoding='UTF-8',
                errors='replace',
            )
            image_size = sum(int(size) for size in output.split())
            if image_size == 0:
                # docker reports 0 for layers that are not unpacked in the containerd image store
                # or for images where the history array was not added (OCI container images without docker client)
                # Since the value is non critical we do not fail but warn
                self._append_and_print_warning(f"Size of image {tmp_img_name} could not be determined. docker history reported no layer sizes.")
            self.__service_image_sizes[service_name] = image_size

    def _collect_mounts(self):
        # Must run before _clear_caches(): walking repository and host folders fills the dentry / inode caches.
        # Running it afterwards would let these caches influence [BASELINE] and all following phases.
        # The mounts are attached to the container data in [BOOT] and stored with the containers.
        # This is also the only place where services.*.volumes are parsed. _setup_services reuses the docker arguments
        print(TerminalColors.HEADER, '\nCollecting mounts', TerminalColors.ENDC)

        # Only mounts that are used in the run are looked at. Which other volumes or folders exist on the host is never logged.
        #
        # size is None if not determined:
        # - ephemeral and anonymous volumes: created empty by GMT / docker in [BOOT]. Written data is in the container disk I/O
        # - bind mounts inside the repository: already part of the repository size
        # - --skip-mount-inspect: no mount is inspected (repository, relations, volumes and bind mounts). The mounts are still logged

        host_sizes = {} # host path -> size. Repository and relations are mounted into every container, so walk them only once

        def host_size(path):
            if self._skip_mount_inspect:
                return None
            if path not in host_sizes:
                try:
                    host_sizes[path] = self._get_folder_size(path)
                except OSError as exc:
                    raise RuntimeError(f"Size of mount {path} could not be determined. Consider running with --skip-mount-inspect.") from exc
            return host_sizes[path]

        self._name_ephemeral_volumes() # the docker arguments need the final volume names. The volumes are created in [BOOT]

        for service_name, service in self.__usage_scenario.get('services', {}).items():
            mounts = [{
                'type': 'repository',
                'source': self._repo_folder.as_posix(),
                'target': service.get('folder-destination', '/tmp/repo'),
                'readonly': True,
                'size': host_size(self._repo_folder.as_posix()),
            }]
            for relation_key, relation in self.__relations.items():
                mounts.append({
                    'type': 'relation',
                    'name': relation_key,
                    'source': relation['mount_path'],
                    'target': f"/tmp/relations/{relation_key}",
                    'readonly': True,
                    'size': host_size(relation['mount_path']),
                })

            self.__service_mount_args[service_name] = []
            for docker_args, mount in self._get_service_volume_mounts(service_name, service):
                if mount['type'] == 'bind' and not mount['in_repository']:
                    mount['size'] = host_size(mount['source'])
                mounts.append(mount)
                self.__service_mount_args[service_name].extend(docker_args)

            self.__service_mounts[service_name] = mounts

        external_volumes = [
            mount for mounts in self.__service_mounts.values() for mount in mounts
            if mount['type'] == 'volume' and not mount['ephemeral']
        ]
        if external_volumes and not self._skip_mount_inspect:
            volume_sizes = self._get_docker_volume_sizes({mount['source'] for mount in external_volumes})
            for mount in external_volumes:
                mount['size'] = volume_sizes.get(mount['source'])

    @staticmethod
    def _get_docker_volume_sizes(volume_names):
        # The docker daemon determines the sizes. du on the volume mountpoints would need root on non-rootless hosts.
        # docker system df lists all volumes of the host. Only the requested ones are returned and thus logged.
        # The CLI only reports human readable sizes with 4 significant digits (e.g. 1.235GB), so we parse them back to bytes
        output = subprocess.check_output(['docker', 'system', 'df', '-v', '--format', '{{json .Volumes}}'], encoding='UTF-8', errors='replace')
        units = {'B': 1, 'kB': 1e3, 'MB': 1e6, 'GB': 1e9, 'TB': 1e12, 'PB': 1e15}
        sizes = {}
        for volume in json.loads(output) or []:
            if volume['Name'] not in volume_names:
                continue
            match = re.fullmatch(r"([0-9.]+)\s*([kMGTP]?B)", volume['Size'])
            if not match:
                raise RuntimeError(f"Could not parse size {volume['Size']} of volume {volume['Name']} from docker system df")
            sizes[volume['Name']] = round(float(match[1]) * units[match[2]])
        return sizes

    @staticmethod
    def _get_folder_size(path):
        # Apparent size in bytes of all files and symlinks below path. Same unit as the image sizes from docker history.
        # Identical to GNU du -s -b (coreutils >= 9), but works the same on Linux, macOS and Windows.
        # Directories count 0, as their own size is file system specific (e.g. 4096 on ext4, 0 on NTFS).
        # Symlinks are not followed, except for path itself, as docker also mounts its target. Hard links are counted once
        top = os.stat(path)
        if not stat.S_ISDIR(top.st_mode):
            return top.st_size

        seen_inodes = set()
        total = 0
        folders = [path]
        while folders:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.path)
                        continue
                    entry_stat = entry.stat(follow_symlinks=False)
                    if entry_stat.st_nlink > 1:
                        if (entry_stat.st_dev, entry_stat.st_ino) in seen_inodes:
                            continue
                        seen_inodes.add((entry_stat.st_dev, entry_stat.st_ino))
                    total += entry_stat.st_size
        return total

    def _setup_networks(self):
        # for some rare containers there is no network, like machine learning for example
        if 'networks' in self.__usage_scenario:
            print(TerminalColors.HEADER, '\nSetting up networks', TerminalColors.ENDC)
            for network in self.__usage_scenario['networks']:
                if network in ('host', 'bridge', 'none'):
                    raise ValueError('Pre-defined networks like host, none and bridge cannot be created with Docker orchestrator. They already exist and can only be joined.')
                # utils.container_name() is generic worker-id suffixing, not container-specific;
                # reused as-is here for network names.
                resolved_network = utils.container_name(network)
                print('Creating network: ', resolved_network)
                # remove first if present to not get error, but do not make check=True, as this would lead to inf. loop
                subprocess.run(['docker', 'network', 'rm', resolved_network], stderr=subprocess.DEVNULL, check=False)

                if self.__usage_scenario['networks'][network] and self.__usage_scenario['networks'][network].get('internal', False):
                    subprocess.check_output(['docker', 'network', 'create', '--internal', resolved_network], encoding='UTF-8', errors='replace')
                else:
                    subprocess.check_output(['docker', 'network', 'create', resolved_network], encoding='UTF-8', errors='replace')

                self.__networks.append(resolved_network)
                self.__network_name_map[network] = resolved_network
        else:
            print(TerminalColors.HEADER, '\nNo network found. Creating default network', TerminalColors.ENDC)
            # utils.container_name() appends the pytest-xdist worker id under test runs (same as the
            # explicit-networks branch above). Without it, two concurrent runs could roll the same
            # random int and collide - the second run's "remove first if present" rm below would then
            # delete the first run's live network out from under it, right before its containers
            # attach, surfacing as a spurious "network ... not found" on docker run.
            network = utils.container_name(f"GMT_default_tmp_network_{random.randint(500000,10000000)}")
            print('Creating network: ', network)
            # remove first if present to not get error, but do not make check=True, as this would lead to inf. loop
            subprocess.run(['docker', 'network', 'rm', network], stderr=subprocess.DEVNULL, check=False)
            subprocess.run(['docker', 'network', 'create', network], check=True)
            self.__networks.append(network)
            self.__join_default_network = True

    def _get_declared_volumes(self):
        # Top-level 'volumes' can either be a dict of volume names or a single volume name as string
        volumes = self.__usage_scenario.get('volumes', {})
        if isinstance(volumes, str):
            return {volumes: None}
        return volumes or {}

    def _is_allow_listed_volume(self, volume):
        return volume in self._allowed_volume_mounts or f"{volume},readonly" in self._allowed_volume_mounts

    def _get_ephemeral_volume_names(self):
        # A named volume is ephemeral if it is declared in the top-level 'volumes' key, not marked as external
        # and not allow-listed for the user. GMT creates it under a unique name at the start of the run and removes it in cleanup().
        # Allow-listed and external volumes must already exist on the machine and are never created or removed by GMT.
        ephemeral = []
        for volume, volume_config in self._get_declared_volumes().items():
            if isinstance(volume_config, dict) and volume_config.get('external', False) is True:
                continue
            if self._is_allow_listed_volume(volume):
                continue
            ephemeral.append(volume)
        return ephemeral

    def _resolve_volume_name(self, volume):
        # Single source of truth to translate a raw YAML volume name into the actual docker volume name.
        # Every place that hands a volume name to docker must go through this function.
        return self.__volume_name_map.get(volume, volume)

    def _check_named_volume_exists(self, volume, service_name):
        # Pre-existing volumes (allow-listed or external) must exist. docker would otherwise silently create
        # a volume that lingers on the system
        ps = subprocess.run(
            ["docker", "volume", "inspect", volume],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            encoding='UTF-8',
            errors='replace'
        )
        if ps.returncode != 0:
            raise RuntimeError(f"Could not find volume '{volume}' locally from service: {service_name}. The volume must be created manually before it can be loaded. GMT does not create named volumes. - Error from Docker: {ps.stderr}")

    def _name_ephemeral_volumes(self):
        # Docker volumes can neither be renamed nor aliased. Containers only see the mount target though,
        # so we create the volume under a unique name per run to never collide with volumes already present
        # on the machine or with volumes of concurrent runs. Same approach as docker compose (<project>_<volume>).
        # Only the names are determined here, so the mounts can be parsed once before [BASELINE]. _setup_volumes creates them in [BOOT]
        run_marker = uuid.uuid4().hex[:12]
        for volume in self._get_ephemeral_volume_names():
            self.__volume_name_map[volume] = utils.container_name(f"gmt_{run_marker}_{volume}")

    def _setup_volumes(self):
        if not self.__volume_name_map:
            return

        print(TerminalColors.HEADER, '\nSetting up ephemeral volumes', TerminalColors.ENDC)

        for volume, resolved_volume in self.__volume_name_map.items():
            print('Creating volume: ', resolved_volume)
            # remove first if present to not get error, but do not make check=True
            subprocess.run(['docker', 'volume', 'rm', '-f', resolved_volume], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            subprocess.check_output(
                ['docker', 'volume', 'create',
                    '--label', 'gmt.ephemeral=true',
                    '--label', f"gmt.run_id={self._run_id}",
                    '--label', f"gmt.volume={volume}",
                    resolved_volume],
                encoding='UTF-8', errors='replace'
            )
            self.__volumes.append(resolved_volume)

    def _order_services(self, services):
        names_ordered = []
        def order_service_names(service_name, visited=None):
            if visited is None:
                visited = set()
            if service_name in visited:
                raise RuntimeError(f"Cycle found in depends_on definition with service '{service_name}'!")
            visited.add(service_name)

            if service_name not in services:
                raise RuntimeError(f"Dependent service '{service_name}' defined in 'depends_on' does not exist in usage_scenario!")

            service = services[service_name]
            if 'depends_on' in service:
                for dep in service['depends_on']:
                    if dep not in names_ordered:
                        order_service_names(dep, visited)

            if service_name not in names_ordered:
                names_ordered.append(service_name)

        # Iterate over all services and sort them with the recursive function 'order_service_names'
        for service_name in services.keys():
            order_service_names(service_name)
        print("Startup order: ", names_ordered)
        return OrderedDict((key, services[key]) for key in names_ordered)

    def _get_service_volume_mounts(self, service_name, service):
        # Translates services.*.volumes into docker arguments and a description of the mount for logging.
        # Called once in _collect_mounts. Needs the ephemeral volume names from _name_ephemeral_volumes.
        # Returns a list of (docker_args, mount)
        ephemeral_volumes = self._get_ephemeral_volume_names()
        mounts = []

        if self._allow_unsafe:
            for volume in service.get('volumes', []):
                vol = host_platform.split_volume_spec(volume, 1) # there might be an :ro etc at the end, so only split once
                # -v options are comma separated after the target, e.g. /data:/data:ro,z
                options = vol[1].split(':', maxsplit=1)[1].split(',') if len(vol) > 1 and ':' in vol[1] else []
                readonly = 'ro' in options or 'readonly' in options
                # since the volume can be bind or anonymous we use the more flexible -v syntax here
                if vol[0] in self._get_declared_volumes(): # named volume declared in the top-level volumes key
                    if vol[0] not in ephemeral_volumes: # external volume. Ephemeral ones are created by GMT
                        self._check_named_volume_exists(vol[0], service_name)
                    mounts.append((['-v', f"{self._resolve_volume_name(vol[0])}:{vol[1]}"], {
                        'type': 'volume', 'name': vol[0], 'source': vol[0], 'target': vol[1].split(':')[0], 'readonly': readonly,
                        'ephemeral': vol[0] in ephemeral_volumes, 'size': None,
                    }))
                elif not Path(vol[0]).is_absolute(): # we have a bind-mount with relative path
                    path = Path(self.__working_folder, vol[0]).resolve()
                    if not path.exists():
                        raise RuntimeError(f"Service '{service_name}' volume path does not exist: {path}")
                    mounts.append((['-v', f"{path.as_posix()}:{vol[1]}"], {
                        'type': 'bind', 'source': path.as_posix(), 'target': vol[1].split(':')[0], 'readonly': readonly,
                        'in_repository': path.is_relative_to(self._repo_folder), 'size': None,
                    }))
                elif len(vol) == 1: # anonymous volume. Created empty by docker
                    mounts.append((['-v', f"{volume}"], {
                        'type': 'volume', 'name': None, 'source': None, 'target': vol[0], 'readonly': False,
                        'ephemeral': True, 'size': None,
                    }))
                else: # absolute host path
                    mounts.append((['-v', f"{volume}"], {
                        'type': 'bind', 'source': vol[0], 'target': vol[1].split(':')[0], 'readonly': readonly,
                        'in_repository': Path(vol[0]).resolve().is_relative_to(self._repo_folder), 'size': None,
                    }))
            return mounts

        for volume in service.get('volumes', []):
            vol = host_platform.split_volume_spec(volume)

            vol_len = len(vol)
            # We always assume the format to be ./dir:dir:[flag] as when we would
            # allow None bind mounts then people
            # could create volumes that would linger on our system.

            if vol_len < 2 or vol_len > 3:
                raise ValueError(f"Volume mount path '{volume}' is malformed should be source:target:MOUNT_OPTION")

            mount_src = vol[0]
            mount_target = vol[1]
            mount_option = '' # read-write by default. But will work only with allow list

            if vol_len == 3:
                if vol[2] == 'ro' or vol[2] == 'readonly':
                    mount_option = ',readonly'
                else:
                    raise ValueError(f"Service '{service_name}': We only allow readonly (ro) or no parameter (writeable) for volume mounts. Volume: {volume}")

            mount = {'source': mount_src, 'target': mount_target, 'readonly': mount_option == ',readonly', 'size': None}
            try: # Path.resolve and _join_paths can error

                mount_string = f"{mount_src}{mount_option}"
                if mount_string in self._allowed_volume_mounts:
                    if not Path(mount_src).is_absolute() and not mount_src.startswith(('.', '..')): # volume case. should exist
                        mount_type = 'volume'
                        self._check_named_volume_exists(mount_src, service_name)
                        mount.update({'type': 'volume', 'name': mount_src, 'ephemeral': False})

                    else: # path case. Check path if on machine as -v will create folder otherwise
                        mount_type = 'bind'
                        if not Path(mount_src).is_absolute():
                            raise ValueError(f"Mount path in allow listed volume mounts must be absolute. Value was: {mount_src}")
                        mount_src = Path(mount_src).resolve(strict=True).as_posix()
                        mount.update({'type': 'bind', 'source': mount_src, 'in_repository': Path(mount_src).is_relative_to(self._repo_folder)})

                elif mount_src in ephemeral_volumes: # ephemeral named volume created by GMT for this run. read-write is allowed
                    mount_type = 'volume'
                    mount.update({'type': 'volume', 'name': mount_src, 'ephemeral': True})
                    mount_src = self._resolve_volume_name(mount_src)

                else:
                    mount_type = 'bind'
                    if mount_option != ',readonly':
                        raise RuntimeError(f"Service '{service_name}': We only allow readonly (ro) as parameter in volume mounts in safe mode. Volume: {volume} - Try --allow-unsafe if you are running locally")
                    mount_src = self._join_paths(self.__working_folder, mount_src).as_posix()
                    mount.update({'type': 'bind', 'source': mount_src, 'in_repository': True}) # _join_paths does not allow leaving the repository
            except FileNotFoundError as exc:
                raise RuntimeError(f"The mount path {mount_src} could not be loaded or found at the specified path.") from exc


            if ',' in mount_src: # when supplying a comma a user can repeat the ,src= directive effectively altering the source to be mounted
                raise ValueError(f"Mount source path may not contain commas (,) in the name: {mount_src}")
            if ',' in mount_target: # when supplying a comma a user can repeat the ,src= directive effectively altering the source to be mounted
                raise ValueError(f"Mount target path may not contain commas (,) in the name: {mount_target}")

            mounts.append((['--mount', f"type={mount_type},source={mount_src},target={mount_target}{mount_option}"], mount))

        return mounts

    def _setup_services(self):
        print(TerminalColors.HEADER, '\nSetting up services', TerminalColors.ENDC)
        # technically the usage_scenario needs no services and can also operate on an empty list
        # This use case is when you have running containers on your host and want to benchmark some code running in them
        services = self.__usage_scenario.get('services', {})

        # Check if there are service dependencies defined with 'depends_on'.
        # If so, change the order of the services accordingly.
        services_ordered = self._order_services(services)
        for service_name, service in services_ordered.items():

            container_name, base_container_name = self._resolve_container_name(service_name, service)

            container_data = {
                'name': container_name,
                'log-stdout': service.get('log-stdout', True),
                'log-stderr': service.get('log-stderr', True),
                'read-notes-stdout': service.get('read-notes-stdout', False),
                'image': service['image'],
                'image_size': self.__service_image_sizes.get(service_name), # collected after [INSTALLATION] in _collect_image_sizes
                'mounts': self.__service_mounts.get(service_name, []), # collected before the cache clearing in _collect_mounts
            }

            print(TerminalColors.HEADER, '\nSetting up container for service:', service_name, TerminalColors.ENDC)
            print('Container name:', container_name)

            print('Resetting container')
            # By using the -f we return with 0 if no container is found
            # we always reset container without checking if something is running, as we expect that a user understands
            # this mechanic when using docker based tools. A container with the same name may not run twice
            subprocess.run(['docker', 'rm', '-f', container_name], stderr=subprocess.DEVNULL, check=True)

            print('Creating container')

            # docker_run_string must stay as list, cause this forces items to be quoted and escaped and prevents
            # injection of unwawnted params
            docker_run_string = ['docker', 'run', '-d', '--name', container_name, *utils.container_labels()]


            # NEVER mount the repository or relations writeable. They are bind mounted into every container, so writes of one
            # container are seen by all others (and change the host checkout). They must be mounted readonly or copied.
            repo_mount_path = service.get('folder-destination', '/tmp/repo')
            if ',' in repo_mount_path: # when supplying a comma a user can repeat the ,src= directive effectively altering the source to be mounted
                raise ValueError(f"Repo mount path may not contain commas (,) in the name: {repo_mount_path}")
            # if we ever decide here to copy and not link in read-only we must NOT copy resolved symlinks, as they can be malicious
            docker_run_string.append('--mount')
            docker_run_string.append(f"type=bind,source={self._repo_folder.as_posix()},target={repo_mount_path},readonly")

            for relation_key, relation in self.__relations.items():
                # still check for , although checked in schema checker to not de-sync when we ever allow commas
                if ',' in relation['mount_path']:
                    raise ValueError(f"Relation mount path may not contain commas (,) in the name: {relation['mount_path']}")
                docker_run_string.append('--mount')
                docker_run_string.append(f"type=bind,source={relation['mount_path']},target=/tmp/relations/{relation_key},readonly")

            # this is a special feature container with a reserved name.
            # we only want to do the replacement when a magic include code was set, which is guaranteed via self.__include_playwright_ipc == True
            if self.__include_playwright_ipc and base_container_name == 'gmt-playwright-nodejs':
                docker_run_string.append('--mount')
                docker_run_string.append(f"type=bind,source={GMT_ROOT_DIR}/templates/partials/gmt-playwright-ipc.js,target=/tmp/gmt-utils/gmt-playwright-ipc.js,readonly")

            if self.__docker_params:
                docker_run_string[2:2] = self.__docker_params


            docker_run_string.extend(self.__service_mount_args[service_name]) # parsed once in _collect_mounts

            if service.get('init', False):
                docker_run_string.append('--init')

            if shm_size := service.get('shm_size', False):
                docker_run_string.append('--shm-size')
                docker_run_string.append(str(shm_size))

            if 'ports' in service:
                if self._allow_unsafe:
                    if not isinstance(service['ports'], list):
                        raise RuntimeError(f"ports must be a list but is: {type(service['ports'])}")
                    for ports in service['ports']:
                        print('Setting ports: ', service['ports'])
                        docker_run_string.append('-p')
                        docker_run_string.append(str(ports)) # Ports can also be an int according to schema checker, but needs to be a string when we use subprocess
                elif self._skip_unsafe:
                    print(TerminalColors.WARNING, arrows('Found ports entry but not running in unsafe mode. Skipping'), TerminalColors.ENDC)
                else:
                    raise RuntimeError('Found "ports" but neither --skip-unsafe nor --allow-unsafe is set')

            if 'docker-run-args' in service:
                for arg in service['docker-run-args']:
                    # Volumes must always go through the service 'volumes' key, as only there names are mapped to ephemeral volumes
                    # and checked against the allow list. Otherwise docker would create volumes that linger on the system.
                    if any(re.fullmatch(r'(-v|--volume|--mount)(=.*)?|-v.+', part, re.DOTALL) for part in shlex.split(arg)):
                        raise RuntimeError(f"Argument '{arg}' is not allowed in the docker-run-args list. Volume mounts (-v, --volume, --mount) are never allowed here. Please use the 'volumes' key of the service instead.")
                    if self._allow_unsafe or any(re.fullmatch(allow_item, arg) for allow_item in self._allowed_run_args):
                        docker_run_string.extend(shlex.split(arg))
                    else:
                        raise RuntimeError(f"Argument '{arg}' is not allowed in the docker-run-args list. Please check the capabilities of the user or if running locally consider --allow-unsafe")


            if 'environment' in service:
                env_var_check_errors = []
                for docker_env_var in service['environment']:
                    # In a compose file env vars can be defined with a "=" and as a dict.
                    # We make sure that:
                    # environment:
                    #   - DEBUG
                    # or
                    # environment:
                    #   - image: "postgres: ${POSTGRES_VERSION}"
                    # will fail as this could expose env vars from the host system.
                    if isinstance(docker_env_var, str) and '=' in docker_env_var:
                        env_key, env_value = docker_env_var.split('=', maxsplit=1)
                    elif isinstance(service['environment'], dict):
                        env_key, env_value = str(docker_env_var), str(service['environment'][docker_env_var])
                    else:
                        raise RuntimeError('Environment variable needs to be a string with = or dict and non-empty. We do not allow the feature of forwarding variables from the host OS!')

                    # Check the key of the environment var
                    if not self._allow_unsafe and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', env_key) is None:
                        if self._skip_unsafe:
                            warn_message= arrows(f"Found environment var key with wrong format. Only ^[A-Za-z_][A-Za-z0-9_.-]*$ allowed: {env_key} - Skipping")
                            print(TerminalColors.WARNING, warn_message, TerminalColors.ENDC)
                            continue
                        env_var_check_errors.append(f"- key '{env_key}' has wrong format. Only ^[A-Za-z_][A-Za-z0-9_.-]*$ is allowed - Maybe consider using --allow-unsafe or --skip-unsafe")
                        continue # do not add to append string if not conformant

                    # Check the value of the environment var
                    # Every character is allowed. The value is directly passed to the container and is not evaluated on the host system, so there is no security related reason to forbid special characters.
                    # Linux limits a single argument or environment string (KEY=value) to 128 KiB including the terminating NUL byte (MAX_ARG_STRLEN).
                    # A longer one can neither be passed to docker run nor to the processes in the container. This is thus always an error, also with
                    # --allow-unsafe or --skip-unsafe, as skipping the variable would silently measure something else than intended.
                    env_var_size = len(f"{env_key}={env_value}".encode('UTF-8'))
                    if env_var_size > MAX_ENV_VAR_SIZE:
                        env_var_check_errors.append(f"- environment var '{env_key}' is too large: {env_var_size} bytes as {env_key}=<value> (max allowed size is {MAX_ENV_VAR_SIZE} bytes, which is 128 KiB minus the terminating NUL byte). This is a limit of Linux and cannot be lifted with --allow-unsafe or --skip-unsafe")
                        continue # do not add to append string if not conformant

                    docker_run_string.append('-e')
                    docker_run_string.append(f"{env_key}={env_value}")

                if env_var_check_errors:
                    raise RuntimeError('Docker container environment setup has problems:\n\n'.join(env_var_check_errors))

            if 'labels' in service:
                labels_check_errors = []
                for docker_label_var in service['labels']:
                    # https://docs.docker.com/reference/compose-file/services/#labels
                    if isinstance(docker_label_var, str) and '=' in docker_label_var:
                        label_key, label_value = docker_label_var.split('=', maxsplit=1)
                    elif isinstance(service['labels'], dict):
                        label_key, label_value = str(docker_label_var), str(service['labels'][docker_label_var])
                    else:
                        raise RuntimeError('Label needs to be a string with = or dict and non-empty. We do not allow the feature of forwarding variables from the host OS!')

                    # Check the key of the environment var
                    if not self._allow_unsafe and re.fullmatch(r'[A-Za-z_]+[A-Za-z0-9_.]*', label_key) is None:
                        if self._skip_unsafe:
                            warn_message= arrows(f"Found label key with wrong format. Only ^[A-Za-z_]+[A-Za-z0-9_.]*$ allowed: {label_key} - Skipping")
                            print(TerminalColors.WARNING, warn_message, TerminalColors.ENDC)
                            continue
                        labels_check_errors.append(f"- key '{label_key}' has wrong format. Only ^[A-Za-z_]+[A-Za-z0-9_.]*$ is allowed - Maybe consider using --allow-unsafe or --skip-unsafe")
                        continue # do not add to append string if not conformant

                    # Check the value of the environment var
                    # We only forbid long values (>1024), every character is allowed.
                    # The value is directly passed to the container and is not evaluated on the host system, so there is no security related reason to forbid special characters.
                    if not self._allow_unsafe and len(label_value) > 1024:
                        if self._skip_unsafe:
                            warn_message= arrows(f"Found label length > 1024: {label_key} - Skipping")
                            print(TerminalColors.WARNING, warn_message, TerminalColors.ENDC)
                            continue
                        labels_check_errors.append(f"- value of label '{label_key}' is too long {len(label_value)} (max allowed length is 1024) - Maybe consider using --allow-unsafe or --skip-unsafe")
                        continue # do not add to append string if not conformant

                    docker_run_string.append('-l')
                    docker_run_string.append(f"{label_key}={label_value}")

                if labels_check_errors:
                    raise RuntimeError('Docker container labels that have problems:\n\n'.join(labels_check_errors))

            # Always alias the container under its plain, unsuffixed service name (base_container_name),
            # in addition to its real worker-suffixed name (container_name) - this matches normal
            # docker-compose semantics, where the service name is itself the resolvable hostname on the
            # compose network. Without this, any scenario where one service hardcodes another's service
            # name (e.g. a Django app configured with DB HOST="db") breaks under -n, since the real
            # container is actually named e.g. 'db-gw000' and the plain 'db' hostname would otherwise
            # never resolve.
            if 'networks' in service:
                for network in service['networks']:
                    if network == 'host' and not self._allow_unsafe:
                        raise ValueError('Docker network host is restricted in GMT and cannot be joined. If running in CLI mode or if you have cluster capabilities try again with --allow-unsafe.')
                    docker_run_string.append('--net')
                    docker_run_string.append(self.__network_name_map.get(network, network))
                    docker_run_string.append('--network-alias')
                    docker_run_string.append(base_container_name)
                    if isinstance(service['networks'], dict) and service['networks'][network]:
                        if service['networks'][network].get('aliases', None):
                            for alias in service['networks'][network]['aliases']:
                                if alias == 'host' and not self._allow_unsafe:
                                    raise ValueError('Docker network host is restricted in GMT and cannot be aliased. If running in CLI mode or if you have cluster capabilities try again with --allow-unsafe.')
                                docker_run_string.append('--network-alias')
                                docker_run_string.append(alias)
                                print(f"Adding network alias {alias} for network {network} in service {service_name}")

            elif self.__join_default_network:
                # only join default network if no other networks provided
                # if this is true only one entry is in self.__networks
                docker_run_string.append('--net')
                docker_run_string.append(self.__networks[0])
                docker_run_string.append('--network-alias')
                docker_run_string.append(base_container_name)


            if 'pause-after-phase' in service:
                self.__services_to_pause_phase[service['pause-after-phase']] = self.__services_to_pause_phase.get(service['pause-after-phase'], []) + [container_name]

            if self._dev_no_resource_limits:
                print("Skipping setting of resource limit for container due to --dev-no-resource-limits")
                container_data['cpus'] = container_data['cpuset'] = container_data['mem_limit'] = container_data['memory_swap'] = container_data['oom_score_adj'] = None
            else:
                # GMT core requirement is that the host has 2 CPUs so metric providers and user containers do never run on the same core
                # get_assignable_cpus will thus always result in one core less than on the system
                cpuset = ','.join(map(str, range(1,resource_limits.get_assignable_cpus()+1)))

                container_data['cpus'] = service['cpus']
                container_data['cpuset'] = cpuset
                container_data['mem_limit'] = service['mem_limit']
                container_data['memory_swap'] = service['mem_limit']
                container_data['oom_score_adj'] = 1000

                docker_run_string.append('--cpuset-cpus')
                docker_run_string.append(container_data['cpuset']) # range is already exclusive, so no need to subtract 1
                docker_run_string.append(f"--cpus={container_data['cpus']}")
                docker_run_string.append(f"--oom-score-adj={container_data['oom_score_adj']}") # containers will be killed first so host does not OOM
                docker_run_string.append(f"--memory={container_data['mem_limit']}")
                docker_run_string.append(f"--env=GMT_CONTAINER_MEMORY_LIMIT={container_data['mem_limit']}")
                docker_run_string.append(f"--memory-swap={container_data['mem_limit']}") # effectively disable swap


            if 'healthcheck' in service:  # must come last
                if 'disable' in service['healthcheck'] and service['healthcheck']['disable'] is True:
                    docker_run_string.append('--no-healthcheck')
                else:
                    if 'test' in service['healthcheck']:
                        docker_run_string.append('--health-cmd')
                        health_string = service['healthcheck']['test']
                        if isinstance(service['healthcheck']['test'], list):
                            health_string_copy = service['healthcheck']['test'].copy()
                            health_string_command = health_string_copy.pop(0)
                            if health_string_command not in ['CMD', 'CMD-SHELL']:
                                raise RuntimeError(f"Healthcheck starts with {health_string_command}. Please use 'CMD' or 'CMD-SHELL' when supplying as list. For disabling do not use 'NONE' but the disable argument.")
                            # --health-cmd is always executed through a shell. For the exec form (CMD) we
                            # quote every argument so the shell splits it back into exactly the given argv
                            if health_string_command == 'CMD':
                                health_string = shlex.join(health_string_copy)
                            else:
                                health_string = ' '.join(health_string_copy)
                        docker_run_string.append(health_string)
                    if 'interval' in service['healthcheck']:
                        docker_run_string.append('--health-interval')
                        docker_run_string.append(service['healthcheck']['interval'])
                    if 'timeout' in service['healthcheck']:
                        docker_run_string.append('--health-timeout')
                        docker_run_string.append(service['healthcheck']['timeout'])
                    if 'retries' in service['healthcheck']:
                        docker_run_string.append('--health-retries')
                        docker_run_string.append(str(service['healthcheck']['retries'])) # we need a str to pass to subprocess
                    if 'start_period' in service['healthcheck']:
                        docker_run_string.append('--health-start-period')
                        docker_run_string.append(service['healthcheck']['start_period'])
                    if 'start_interval' in service['healthcheck']:
                        docker_run_string.append('--health-start-interval')
                        docker_run_string.append(service['healthcheck']['start_interval'])

            command_prepend = []

            if 'entrypoint' in service:
                if service['entrypoint']:
                    # If `entrypoint` is present and `command` we need to only supply the entrypoint as one long arg list
                    # please check https://github.com/green-coding-solutions/green-metrics-tool/issues/1100
                    # for a detailed discussion
                    docker_run_string.append('--entrypoint')

                    if isinstance(service['entrypoint'], list):
                        docker_run_string.append(service['entrypoint'][0])
                        command_prepend = service['entrypoint'][1:]

                    elif isinstance(service['entrypoint'], str):
                        entrypoint_list = shlex.split(service['entrypoint'])
                        docker_run_string.append(entrypoint_list[0])
                        command_prepend = entrypoint_list[1:]

                    else:
                        raise RuntimeError(f"Entrypoint in service '{service_name}' must be a string or a list but is: {type(service['entrypoint'])}")
                else:
                    # empty entrypoint -> default entrypoint will be ignored
                    docker_run_string.append('--entrypoint=')

            clean_image_name = self._clean_image_name(service['image'])

            # Architecture compatibility must be checked before docker run execution.
            # While docker pull has an architecture check, it only catches images with no
            # compatible manifest at all - the architecture of the used tag or hash digest
            # may still be incompatible.
            # Docker run exits with 0 even on incompatible architectures without '--platform',
            # requiring post-run checks with pauses to detect failures. Using '--platform'
            # prevents Docker emulation support, so we check compatibility upfront to fail
            # fast on incompatible images while allowing emulated execution when supported.
            print('Checking image architecture compatibility...')
            compatibility_info = container_compatibility.check_image_architecture_compatibility(clean_image_name)
            compatibility_status = compatibility_info['status']
            image_arch = compatibility_info['image_arch']
            host_arch = compatibility_info['host_arch']

            if compatibility_status == CompatibilityStatus.INCOMPATIBLE:
                # Image cannot run at all - fail immediately with clear error
                raise RuntimeError(f"Container '{container_name}' cannot run due to architecture incompatibility. Image architecture is '{image_arch}' but host architecture is '{host_arch}' and emulation is not available.")
            elif compatibility_status == CompatibilityStatus.EMULATED:
                # Image can run via emulation - add warning but allow Docker to handle it
                self._append_and_print_warning(f"Container '{container_name}' will run with architecture emulation. Image architecture is '{image_arch}' but host architecture is '{host_arch}'. This may impact performance.")
            elif compatibility_status == CompatibilityStatus.NATIVE:
                # Native compatibility - no action needed
                print(f"Architecture compatible: {image_arch} (native)")
            else:
                print('Architecture compatibility unknown. Trying run')

            docker_run_string.append(clean_image_name)

            # This is because only the first argument in the list is the command, the rest are arguments which need to come after
            # the service name but before the commands
            docker_run_string.extend(command_prepend)

            # Before finally starting the container for the current service, check if the dependent services are ready.
            # If not, wait for some time. If a dependent service is not ready after a certain time, throw an error.
            # If a healthcheck is defined, the container of the dependent service must become "healthy".
            # If no healthcheck is defined, the container state "running" is sufficient.
            if 'depends_on' in service:
                for dependent_service in service['depends_on']:
                    dependent_container_name, _ = self._resolve_container_name(dependent_service, services[dependent_service])

                    time_waited = 0
                    state = ''
                    health = 'healthy' # default because some containers have no health
                    max_waiting_time = self._measurement_wait_time_dependencies
                    while time_waited < max_waiting_time:
                        # check=False rather than check_output(): a container that is not there at all
                        # makes 'docker container inspect' exit non-zero, and letting that surface as a
                        # bare CalledProcessError buries the actual problem under a stack trace about
                        # subprocess internals. The dependency genuinely being gone is a legitimate
                        # state to report - _order_services() guarantees it was started before we get
                        # here, so it either died and was removed, or something outside this run removed
                        # it - and reporting it as the state lets the 'state != running' check below
                        # raise the same descriptive RuntimeError every other failed dependency gets.
                        status_ps = subprocess.run(
                            ["docker", "container", "inspect", "-f", "{{.State.Status}}", dependent_container_name],
                            check=False,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, # put both in one stream
                            encoding='UTF-8',
                            errors='replace'
                        )
                        if status_ps.returncode == 0:
                            state = status_ps.stdout.strip()
                        else:
                            state = MISSING_CONTAINER_STATE
                            if time_waited == 0: # only once, the loop below already reports the state every iteration
                                print(f"Could not inspect dependent service '{dependent_service}': {status_ps.stdout.strip()}")
                        if time_waited == 0 or state != "running":
                            print(f"Container state of dependent service '{dependent_service}': {state}")

                        if isinstance(service['depends_on'], dict) \
                            and 'condition' in service['depends_on'][dependent_service]:

                            condition = service['depends_on'][dependent_service]['condition']
                            if condition == 'service_healthy':
                                ps = subprocess.run(
                                    ["docker", "container", "inspect", "-f", "{{.State.Health.Status}}", dependent_container_name],
                                    check=False,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, # put both in one stream
                                    encoding='UTF-8',
                                    errors='replace'
                                )
                                health = ps.stdout.strip()
                                print(f"Container health of dependent service '{dependent_service}': {health}")

                                if ps.returncode != 0 or health == '<nil>':
                                    raise RuntimeError(f"Health check for service '{dependent_service}' was requested by '{service_name}', but service has no healthcheck implemented! (Output was: {health})")
                                if health == 'unhealthy':
                                    healthcheck_errors = subprocess.check_output(['docker', 'inspect', "--format={{json .State.Health}}", dependent_container_name], encoding='UTF-8', errors='replace')
                                    raise RuntimeError(f'Health check of container "{dependent_container_name}" failed terminally with status "unhealthy" after {time_waited}s. Health check errors: {healthcheck_errors}')
                            elif condition == 'service_started':
                                pass
                            else:
                                raise RuntimeError(f"Unsupported condition in healthcheck for service '{service_name}': {condition}")

                        if state == 'running' and health == 'healthy':
                            break

                        time.sleep(1)
                        time_waited += 1

                    if state != 'running':
                        raise RuntimeError(f"State check of dependent services of '{service_name}' failed! Container '{dependent_container_name}' is not running but '{state}' after waiting for {time_waited} sec! Consider checking your service configuration, the entrypoint of the container or the logs of the container.")
                    if health != 'healthy':
                        healthcheck_errors = subprocess.check_output(['docker', 'inspect', "--format={{json .State.Health}}", dependent_container_name], encoding='UTF-8', errors='replace')
                        raise RuntimeError(f"Health check of dependent services of '{service_name}' failed! Container '{dependent_container_name}' is not healthy but '{health}' after waiting for {time_waited} sec!\nHealth check errors: {healthcheck_errors}")



            if 'command' in service:  # must come last
                if isinstance(service['command'], str):
                    docker_run_string.extend(shlex.split(service['command'], posix=False))
                elif isinstance(service['command'], list):
                    docker_run_string.extend(service['command'])
                else:
                    raise RuntimeError(f"Command in service '{service_name}' must be a string or a list but is: {type(service['command'])}")

            container_data['docker_run_cmd'] = docker_run_string
            print(f"Calling docker with these parameters: {utils.filter_sensitive_data_structure(docker_run_string)}")

            # docker_run_string must stay as list, cause this forces items to be quoted and escaped and prevents
            # injection of unwanted params

            ps = subprocess.run(
                docker_run_string,
                check=False, # We want to throw custom error with stderr attached
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding='UTF-8',
                errors='replace'
            )

            if ps.returncode != 0:
                # CalledProcessError only stringifies the command and the returncode, so the reason docker
                # refused the container would never show up in the logs. We print it separately.
                print(TerminalColors.FAIL, f"\nCould not start container '{container_name}'\n\n========== Stdout ==========\n{utils.filter_sensitive_data(ps.stdout)}\n\n========== Stderr ==========\n{utils.filter_sensitive_data(ps.stderr)}", TerminalColors.ENDC, file=sys.stderr)
                # The argv carries the replaced usage scenario variables, secrets included. str() of the exception
                # repr()-escapes the list elements (e.g. a newline becomes \n), so a secret could no longer be
                # matched once the exception is formatted. Hence the structure is filtered before it goes in.
                raise subprocess.CalledProcessError(
                            ps.returncode,
                            utils.filter_sensitive_data_structure(docker_run_string),
                            output=utils.filter_sensitive_data(ps.stdout),
                            stderr=utils.filter_sensitive_data(ps.stderr)
                        )

            container_id = ps.stdout.strip()
            print('Stdout:', container_id)
            self.__containers[container_id] = container_data

            print('Checking stderr ...')
            docker_run_stderr = ps.stderr.strip()
            if docker_run_stderr != '':
                raise RuntimeError(f"Docker run command had non empty stderr: {docker_run_stderr}.\nCommand: {utils.filter_sensitive_data_structure(docker_run_string)}")


            print('Running commands')
            for cmd_obj in service.get('setup-commands', []):
                if shell := cmd_obj.get('shell', False):
                    d_command = ['docker', 'exec', container_name, shell, *process_helpers.get_shell_options(cmd_obj), '-c', cmd_obj['command']] # This must be a list!
                else:
                    d_command = ['docker', 'exec', container_name, *shlex.split(cmd_obj['command'], posix=False)] # This must be a list!

                print('Running command: ', utils.filter_sensitive_data(' '.join(d_command)))

                if cmd_obj.get('detach', False) is True:
                    print('Executing setup-commands process asynchronously and detaching ...')
                    #pylint: disable=consider-using-with,subprocess-popen-preexec-fn
                    # docker exec must stay as list, cause this forces items to be quoted and escaped and prevents
                    # injection of unwawnted params

                    ps = subprocess.Popen(
                        d_command,
                        stderr=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        encoding='UTF-8',
                        errors='replace',
                        **host_platform.popen_process_group_kwargs(),
                    )

                    self.__ps_to_kill.append({'ps': ps, 'cmd': cmd_obj['command'], 'ps_group': False})

                else:
                    output_behaviour = subprocess.PIPE
                    if self._dev_stream_outputs: # overwrite all previous if set
                        output_behaviour = None
                        print(TerminalColors.WARNING, arrows('Process output is streamed. Please note that this disallows capturing of errors and build outputs in logs and error messages.'), TerminalColors.ENDC)
                    # docker exec must stay as list, cause this forces items to be quoted and escaped and prevents
                    # injection of unwawnted params
                    ps = subprocess.run(
                        d_command,
                        check=False,
                        stderr=output_behaviour,
                        stdout=output_behaviour,
                        encoding='UTF-8',
                        errors='replace',
                    )

                    if ps.returncode == 137:
                        raise MemoryError(f"Your process {utils.filter_sensitive_data_structure(d_command)} failed with exit code 137. This is likely due to an Out-of-Memory Error or because the runtime force-stopped the container. Please check if you can instruct the startup process to use less memory or higher resource limits on the container or if you are accessing security kernel features in your container. The set memory for the container is exposed in the ENV var: GMT_CONTAINER_MEMORY_LIMIT\n\n========== Stdout ==========\n{ps.stdout}\n\n========== Stderr ==========\n{ps.stderr}")
                    elif shell_options_error := process_helpers.get_shell_options_error(d_command, ps.stderr):
                        raise RuntimeError(f"Process {utils.filter_sensitive_data_structure(d_command)} could not be run. {shell_options_error}\n\n========== Stdout ==========\n{ps.stdout}\n\n========== Stderr ==========\n{ps.stderr}")
                    elif ps.returncode != 0:
                        raise RuntimeError(f"Process {utils.filter_sensitive_data_structure(d_command)} failed with return code {ps.returncode}.\n\n========== Stdout ==========\n{ps.stdout}\n\n========== Stderr ==========\n{ps.stderr}")

                self.__ps_to_read.append({
                    'cmd': d_command,
                    'ps': ps,
                    'container_name': container_name,
                    'read-notes-stdout': cmd_obj.get('read-notes-stdout', False),
                    'ignore-errors': cmd_obj.get('ignore-errors', False),
                    'detail_name': container_name,
                    'detach': cmd_obj.get('detach', False),
                })

        container_names = [container_info['name'] for container_info in self.__containers.values()]
        print(TerminalColors.HEADER, '\nStarted containers: ', container_names, TerminalColors.ENDC)


    def _add_to_current_run_log(self, container_name, log_type, log_id, cmd, phase, stdout=None, stderr=None, flow=None, exception_class=None):
        if container_name not in self.__current_run_logs:
            self.__current_run_logs[container_name] = []

        command_string = ' '.join(cmd) if isinstance(cmd, list) else str(cmd)

        log_entry = {
            'type': log_type.value,
            'id': str(log_id),
            'cmd': utils.filter_sensitive_data(command_string),
            'phase': phase
        }

        if stdout is not None:
            if isinstance(stdout, str):
                log_entry['stdout'] = stdout.replace('\x00', '0x00') # Postgres cannot handle null bytes (\x00) in text fields or \u0000 in JSONB columns
            elif hasattr(stdout, 'decode') and callable(getattr(stdout, 'decode')): # can happen if a timeout error has occured and stdout was thus not converted yet
                log_entry['stdout'] = stdout.decode('UTF-8', errors='replace').replace('\x00', '0x00')
            else:
                log_entry['stdout'] = str(stdout).replace('\x00', '0x00') # we just force it to a string. This can garble output a bit though
            log_entry['stdout'] = utils.filter_sensitive_data(log_entry['stdout'])
        if stderr is not None:
            if isinstance(stderr, str):
                log_entry['stderr'] = stderr.replace('\x00', '0x00') # Postgres cannot handle null bytes (\x00) in text fields or \u0000 in JSONB columns
            elif hasattr(stderr, 'decode') and callable(getattr(stderr, 'decode')): # can happen if a timeout error has occured and stderr was thus not converted yet
                log_entry['stderr'] = stderr.decode('UTF-8', errors='replace').replace('\x00', '0x00')
            else:
                log_entry['stderr'] = str(stderr).replace('\x00', '0x00') # we just force it to a string. This can garble output a bit though
            log_entry['stderr'] = utils.filter_sensitive_data(log_entry['stderr'])
        if flow is not None:
            log_entry['flow'] = flow
        if exception_class is not None:
            log_entry['exception_class'] = exception_class

        self.__current_run_logs[container_name].append(log_entry)


    '''
        Returns accumulated logs from all runs in the current session.

        This method provides read-only access to logs collected across multiple runs
        when using --iterations > 1 or multiple filenames. Each run's logs are preserved
        and accumulated to support the --print-logs functionality.

        Returns:
            list: All log entries from current session in enhanced structure.
                  Each list item is a run object containing:
                    - 'iteration': iteration number for this filename
                    - 'filename': the scenario filename that was executed
                    - 'containers': dict with container names as keys and log lists as values
    '''
    def _get_all_run_logs(self):
        return self.__all_runs_logs

    def _save_warnings(self):
        if not self._run_id or self._dev_no_save:
            print("Skipping saving warning due to missing run id or --dev-no-save")
            return
        for message in self.__warnings:
            DB().query("INSERT INTO warnings (run_id, message) VALUES (%s, %s)", (self._run_id, message))


    def _execute_dependency_resolving_for_container(self, container_name):
        try:
            start_time = time.perf_counter()

            result = resolve_docker_dependencies_as_dict(
                container_identifier=container_name
            )

            duration = time.perf_counter() - start_time

            # Count total packages found across all package managers
            total_packages = 0
            if result:
                for key, value in result.items():
                    if key != 'source' and isinstance(value, dict):
                        if 'dependencies' in value:
                            total_packages += len(value['dependencies'])
                        elif 'locations' in value:
                            # Handle mixed-scope with multiple locations (e.g., pip)
                            for location_data in value['locations'].values():
                                if 'dependencies' in location_data:
                                    total_packages += len(location_data['dependencies'])

            print(f"Dependency resolution for container '{container_name}' found {total_packages} packages in {duration:.2f} s")

            # Remove the 'name' field from source as we use container name as key
            if result and 'name' in result.get('source', {}):
                del result['source']['name']

            return container_name, result if result else None

        except Exception as exc:  # pylint: disable=broad-exception-caught
            error_helpers.log_error('Error executing energy-dependency-inspector', container=container_name, exception=exc)
            return container_name, None

    def _collect_container_dependencies(self):
        """Wrapper method to collect container dependencies."""
        print(TerminalColors.HEADER, '\nCollecting dependency information', TerminalColors.ENDC)

        if self._dev_no_container_dependency_collection:
            print('Skipping container dependency collection due to --dev-no-container-dependency-collection')
            return

        self._collect_dependency_info()

        if self._run_id:
            DB().query("""
                UPDATE runs
                SET container_dependencies = %s
                WHERE id = %s
                """, params=(json.dumps(self.__container_dependencies) if self.__container_dependencies is not None else None, self._run_id))

    def _collect_dependency_info(self):
        """Collect dependency information for all containers."""
        if not self.__containers:
            print("No containers available for dependency resolution")
            return

        container_names = [container_info['name'] for container_info in self.__containers.values()]

        # Execute energy-dependency-inspector for all containers in parallel using ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(len(container_names), 4)) as executor:
            results = list(executor.map(self._execute_dependency_resolving_for_container, container_names))

        # Process results - abort on any failure
        # Each result is either: (container_name, container_info), (container_name, None), or Exception
        container_dependencies = {}
        for result in results:
            if isinstance(result, tuple) and result[1] is not None:
                container_name, container_info = result
                container_dependencies[container_name] = container_info
            elif isinstance(result, Exception):
                raise RuntimeError(f"Dependency resolution failed: {result}. Aborting GMT run.")
            else:
                # Dependency resolution failed for this container
                container_name = result[0] if isinstance(result, tuple) else "unknown"
                raise RuntimeError(f"Dependency resolution failed for container '{container_name}'. Aborting GMT run.")

        if container_dependencies:
            self.__container_dependencies = container_dependencies
        else:
            raise RuntimeError("No dependency information collected. This indicates no containers were processed or all dependency resolution attempts failed.")

    def _add_containers_to_metric_providers(self):
        for metric_provider in self.__metric_providers:
            if isinstance(metric_provider, ContainerMetricProvider):
                metric_provider.add_containers(self.__containers)

    def _start_metric_providers(self, allow_container=True, allow_other=True):
        print(TerminalColors.HEADER, '\nStarting metric providers', TerminalColors.ENDC)

        if self._dev_no_metrics:
            print('Skipping start of metric providers due to --dev-no-metrics')
            return


        # Here we start all container related providers
        # This includes tcpdump, which is only for debugging of the containers itself
        # If debugging of the tool itself is wanted tcpdump should be started adjacent to the tool and not inline
        for metric_provider in self.__metric_providers:
            if not metric_provider.starts_before_containers and not allow_container:
                continue

            if metric_provider.starts_before_containers and not allow_other:
                continue

            if metric_provider.has_started():
                raise RuntimeError(f"Metric provider {metric_provider.__class__.__name__} was already started!")

            message = f"Booting {metric_provider.__class__.__name__}"
            metric_provider.start_profiling()

            if self._verbose_provider_boot:
                self.__notes_helper.add_note( note=message, detail_name='[NOTES]', timestamp=int(time.time_ns() / 1_000))
                self._custom_sleep(10)

        print(TerminalColors.HEADER, '\nWaiting for Metric Providers to boot ...', TerminalColors.ENDC)
        # if this is omitted the stderr can be empty even if the process is not found by the OS ... python process spawning is slow ...
        self._custom_sleep(2)

        for metric_provider in self.__metric_providers:
            if not metric_provider.starts_before_containers and not allow_container:
                continue

            if metric_provider.starts_before_containers and not allow_other:
                continue

            stderr_read = metric_provider.get_stderr()
            print(f"Stderr check on {metric_provider.__class__.__name__}")

            if stderr_read:
                raise RuntimeError(f"Stderr on {metric_provider.__class__.__name__} was NOT empty: {stderr_read}")

    def _check_total_runtime_exceeded(self):
        if self._measurement_total_duration and (time.time() - self.__start_measurement_seconds) > self._measurement_total_duration:
            raise TimeoutError(f"Timeout of {self._measurement_total_duration} s was exceeded. This can be configured in the user authentication for 'total_duration'.")

    def _start_phase(self, phase, *, hidden=False, transition=True):
        print(TerminalColors.HEADER, f"\nStarting phase {phase}.", TerminalColors.ENDC)

        self._check_total_runtime_exceeded()

        if transition:
            # The force-sleep must go and we must actually check for the temperature baseline
            print(f"\nForce-sleeping for {self._measurement_phase_transition_time}s")
            self._custom_sleep(self._measurement_phase_transition_time)
            #print(TerminalColors.HEADER, '\nChecking if temperature is back to baseline ...', TerminalColors.ENDC)

        phase_time = int(time.time_ns() / 1_000)
        self.__notes_helper.add_note( note=f"Starting phase {phase}", detail_name='[NOTES]', timestamp=phase_time)

        self.__phases[phase] = {'start': phase_time, 'name': phase, 'hidden': hidden}

    def _end_phase(self, phase):

        self._check_total_runtime_exceeded()

        phase_time = int(time.time_ns() / 1_000)
        time.sleep(self._phase_padding_ms/1000) # no custom sleep here as even with dev_no_sleeps we must ensure phases don't overlap

        if phase not in self.__phases:
            raise RuntimeError(f'Phase "{phase}" not found in known phases: "{list(self.__phases.keys())}". '
                              f'This could indicate calling end_phase before start_phase or an invalid phase name. '
                              f'This is a developer error!')

        if phase in self.__services_to_pause_phase:
            for container_to_pause in self.__services_to_pause_phase[phase]:
                info_text = f"Pausing {container_to_pause} after phase: {phase}."
                print(info_text)
                self.__notes_helper.add_note( note= info_text, detail_name='[NOTES]', timestamp=phase_time)

                subprocess.run(['docker', 'pause', container_to_pause], check=True, stdout=subprocess.DEVNULL)

        self.__phases[phase]['end'] = phase_time

        self.__notes_helper.add_note( note=f"Ending phase {phase} [includes next tick]", detail_name='[NOTES]', timestamp=phase_time)

    def _run_flows(self):
        ps_to_kill_tmp = []
        ps_to_read_tmp = []
        flow_id = 0
        flows_len = len(self.__usage_scenario['flow'])

        while flow_id < flows_len:
            flow = self.__usage_scenario['flow'][flow_id]
            ps_to_kill_tmp.clear()
            ps_to_read_tmp.clear()

            print(TerminalColors.HEADER, '\nRunning flow: ', flow['name'], TerminalColors.ENDC)

            # utils.container_name() appends this worker's xdist suffix under test runs, exactly as
            # _setup_services() did when it created the container. Every docker command below must
            # target that same suffixed name, or it 404s the moment a worker suffix is in play.
            runs_on_host = flow_runs_on_host(flow)
            resolved_flow_container = HOST_EXECUTION_DETAIL_NAME if runs_on_host else utils.container_name(flow['container'])

            try:
                self._start_phase(flow['name'], hidden=flow.get('hidden', False), transition=False)

                for cmd_obj in flow['commands']:
                    self._check_total_runtime_exceeded()

                    if 'note' in cmd_obj:
                        self.__notes_helper.add_note( note=cmd_obj['note'], detail_name=resolved_flow_container, timestamp=int(time.time_ns() / 1_000))

                    print(TerminalColors.HEADER, '\nExecuting ', cmd_obj['type'], 'command on', resolved_flow_container, TerminalColors.ENDC)
                    print(utils.filter_sensitive_data(cmd_obj['command']))

                    if runs_on_host:
                        exec_command = []
                    else:
                        exec_command = ['docker', 'exec', resolved_flow_container]

                    stderr_behaviour = stdout_behaviour = subprocess.DEVNULL

                    if cmd_obj.get('log-stdout', True):
                        stdout_behaviour = subprocess.PIPE
                    if cmd_obj.get('log-stderr', True):
                        stderr_behaviour = subprocess.PIPE

                    if self._dev_stream_outputs: # overwrite all previous if set
                        stdout_behaviour = None
                        stderr_behaviour = None
                        print(TerminalColors.WARNING, arrows('Process output is streamed. Please note that this disallows capturing of errors and build outputs in logs and error messages.'), TerminalColors.ENDC)

                    if cmd_obj['type'] == 'playwright':
                        exec_command.append(cmd_obj.get('shell', 'sh'))
                        exec_command.append('-ec')
                        escaped_command = cmd_obj['command'].replace("'", "\\'")
                        exec_command.append(f"echo '{escaped_command}' > /tmp/playwright-ipc-commands")

                    elif cmd_obj['type'] == 'console':

                        if shell := cmd_obj.get('shell', False):
                            if runs_on_host:
                                exec_command.extend(host_platform.shell_command_argv(shell, cmd_obj['command'], process_helpers.get_shell_options(cmd_obj, shell)))
                            else:
                                exec_command.append(shell)
                                exec_command.extend(process_helpers.get_shell_options(cmd_obj))
                                exec_command.append('-c')
                                exec_command.append(cmd_obj['command'])
                        elif runs_on_host:
                            # posix=False would keep quote characters on POSIX systems; on Windows path syntax (backslashes) demands posix=False
                            exec_command.extend(shlex.split(cmd_obj['command'], posix=not host_platform.is_windows()))
                        else:
                            exec_command.extend(shlex.split(cmd_obj['command'], posix=False))
                    else:
                        raise RuntimeError('Unknown command type in flow: ', cmd_obj['type'])


                    if cmd_obj.get('detach', False) is True and cmd_obj['type'] == 'playwright':
                        raise ValueError('Playwright commands cannot be executed detached, as they must be awaited')
                    elif cmd_obj.get('detach', False) is True:
                        print('Executing process asynchronously and detaching ...')
                        # Note: In case of a detach wish in the usage_scenario.yml:
                        # We are NOT using the -d flag from docker exec, as this prohibits getting the stdout.
                        # Since Popen always make the process asynchronous we can leverage this to emulate a detached behavior

                        #pylint: disable=consider-using-with,subprocess-popen-preexec-fn
                        ps = subprocess.Popen(
                            exec_command,
                            stderr=stderr_behaviour,
                            stdout=stdout_behaviour,
                            encoding='UTF-8',
                            errors='replace',
                            **host_platform.popen_process_group_kwargs(),
                        )
                        if stderr_behaviour == subprocess.PIPE:
                            host_platform.set_nonblocking(ps.stderr)
                        if  stdout_behaviour == subprocess.PIPE:
                            host_platform.set_nonblocking(ps.stdout)

                        ps_to_kill_tmp.append({'ps': ps, 'cmd': cmd_obj['command'], 'ps_group': False})
                    else:
                        print('Executing process synchronously.')
                        if self._measurement_flow_process_duration:
                            print(f"Alloting {self._measurement_flow_process_duration}s runtime ...")

                        ps = subprocess.run(
                            exec_command,
                            stderr=stderr_behaviour,
                            stdout=stdout_behaviour,
                            encoding='UTF-8',
                            errors='replace',
                            check=False, # cause it will be checked later and also ignore-errors checked
                            timeout=self._measurement_flow_process_duration,
                        )

                    ps_to_read_tmp.append({
                        'cmd': exec_command,
                        'ps': ps,
                        'container_name': resolved_flow_container,
                        'read-notes-stdout': cmd_obj.get('read-notes-stdout', False),
                        'ignore-errors': cmd_obj.get('ignore-errors', False),
                        'detail_name': resolved_flow_container,
                        'detach': cmd_obj.get('detach', False),
                        'flow_name': flow['name'],
                    })

                    # we need to check the ready IPC endpoint to find out if the process is done
                    # this command will block until something is received
                    if cmd_obj['type'] == 'playwright':
                        print("Awaiting Playwright function return")
                        if self._measurement_flow_process_duration:
                            print(f"Alloting {self._measurement_flow_process_duration}s runtime ...")
                        try:
                            # /tmp/playwright-ipc-status is a blocking FIFO
                            ps = subprocess.run(
                                ['docker', 'exec', resolved_flow_container, 'cat', '/tmp/playwright-ipc-status'],
                                check=True,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                encoding='UTF-8',
                                errors='replace',
                                timeout=self._measurement_flow_process_duration
                            )
                            status = ps.stdout.strip()
                            if status != 'ok':
                                if status.startswith('error:'):
                                    error_message = status[len('error:'):].strip()
                                else:
                                    error_message = 'Playwright IPC did not report a status (process likely crashed)'
                                raise RuntimeError(
                                    f"Error: {error_message}.\n"
                                    f"Executed command that produced error: {cmd_obj['command']}"
                                )
                        except subprocess.TimeoutExpired as exc:
                            raise RuntimeError(
                                f"Error: Playwright command did not return a status within "
                                f"{self._measurement_flow_process_duration}s.\n"
                                f"Executed command that produced error: {cmd_obj['command']}"
                            ) from exc


                    if self._debugger.active:
                        self._debugger.pause('Waiting to start next command in flow')

                self._end_phase(flow['name'])
                self.__ps_to_kill += ps_to_kill_tmp
                self.__ps_to_read += ps_to_read_tmp # will otherwise be discarded, bc they confuse execption handling
                self._check_process_returncodes()

            except BaseException as flow_exc: # pylint: disable=broad-exception-caught
                if not self._dev_flow_timetravel: # Exception handling only if explicitely wanted
                    raise flow_exc
                if self.__phases[flow['name']].get('end', None) is None:
                    self._end_phase(flow['name']) # force end phase if exception happened before ending phase
                print('Exception occured: ', flow_exc)
            finally:
                flow_id += 1 # advance flow counter in any case

            if not self._dev_flow_timetravel: # Timetravel only if active
                continue

            print(TerminalColors.OKCYAN, '\nTime Travel mode is active!\nWhat do you want to do?\n')
            print('0 -- Continue\n1 -- Restart current flow\n2 -- Restart all flows\n')
            print('Note: Process logging, SCI calculations, and notes extraction may be incomplete in timetravel mode\n')
            print('9 / CTRL+C -- Abort', TerminalColors.ENDC)

            def cleanup_processes():
                self.__ps_to_read.clear() # clear old processes - may cause incomplete logging, SCI, and notes results
                for ps in ps_to_kill_tmp:
                    print(f"Trying to kill detached process '{ps['cmd']}'' of current flow")
                    try:
                        process_helpers.kill_pg(ps['ps'], ps['cmd'])
                    except ProcessLookupError as process_exc: # Process might have done expected exit already. However all other errors shall bubble
                        print(f"Could not kill {ps['cmd']}. Exception: {process_exc}")

            while True:
                value = sys.stdin.readline().strip()

                if value == '0':
                    break
                elif value == '1':
                    cleanup_processes()
                    self.__phases.popitem(last=True)
                    flow_id -= 1
                    break
                elif value == '2':
                    cleanup_processes()
                    for _ in range(0,flow_id):
                        self.__phases.popitem(last=True)
                    flow_id = 0
                    break
                elif value == '9':
                    raise KeyboardInterrupt("Manual abort")
                else:
                    print(TerminalColors.OKCYAN, 'Did not understand input. Please type a valid number ...', TerminalColors.ENDC)

    # this method should never be called twice to avoid double logging of metrics
    def _stop_metric_providers(self):
        print(TerminalColors.HEADER, '\nStopping metric providers and parsing measurements', TerminalColors.ENDC)

        if self._dev_no_metrics:
            print('Skipping stop of metric providers due to --dev-no-metrics')
            return

        errors = []
        for metric_provider in self.__metric_providers:
            if not metric_provider.has_started():
                continue

            stderr_read = metric_provider.get_stderr()
            if stderr_read:
                errors.append(f"Stderr on {metric_provider.__class__.__name__} was NOT empty: {stderr_read}")

            # pylint: disable=broad-exception-caught
            # we definitely want to first try to stop all providers and then fail
            try:
                metric_provider.stop_profiling()
            except Exception as exc:
                errors.append(f"Could not stop profiling on {metric_provider.__class__.__name__}: {str(exc)}")

            try:
                df = metric_provider.read_metrics()
            except (RuntimeError, ValueError) as exc: # ValueError is raised on malformed data. The other providers must still be stopped and imported
                errors.append(f"{metric_provider.__class__.__name__} returned error message: {str(exc)}")
                continue

            if self._dev_no_save:
                print('Skipping import of metrics from provider due to --dev-no-save')
                continue

            if isinstance(df, list):
                for i, dfi in enumerate(df):
                    metric_importer.import_measurements(dfi, metric_provider._sub_metrics_name[i], self._run_id)
                imported_count = sum(len(dfi) for dfi in df)
            else:
                metric_importer.import_measurements(df, metric_provider._metric_name, self._run_id)
                imported_count = len(df)

            print('Imported', TerminalColors.HEADER, imported_count, TerminalColors.ENDC, 'metrics from ', metric_provider.__class__.__name__)

        self.__metric_providers.clear()
        if errors:
            raise RuntimeError("\n".join(errors))

    def _handle_process_output(self, stdout, stderr, container_name, log_type,
                              log_id, cmd, phase, flow=None,
                              read_notes_stdout=False, detail_name=None):
        # Only create log entries if there's actual content
        has_stdout = stdout is not None and stdout.strip()
        has_stderr = stderr is not None and stderr.strip()

        if has_stdout or has_stderr:
            if has_stdout and log_type != LogType.CONTAINER_EXECUTION:
                print('stdout from process:', cmd, stdout)
            if has_stderr and log_type != LogType.CONTAINER_EXECUTION:
                print('stderr from process:', cmd, stderr)

            self._add_to_current_run_log(
                container_name=container_name,
                log_type=log_type,
                log_id=log_id,
                cmd=cmd,
                phase=phase,
                stdout=stdout if has_stdout else None,
                stderr=stderr if has_stderr else None,
                flow=flow
            )

            if not has_stdout:
                return

            if has_stdout and read_notes_stdout:
                self.__notes_helper.parse_and_add_notes(detail_name or container_name, stdout)

            for key, custom_metric in self.__custom_metrics.items():
                matches = re.findall(custom_metric['regex'], stdout, re.MULTILINE)
                if not matches:
                    continue
                if not isinstance(matches[0], tuple) or len(matches[0]) != 2:
                    self._append_and_print_warning(f"Capturing regex for custom metric {key} did not result in two capture groups. Must be a timestamp and value pair. Resulting capture groups are: {matches}. Regex was: {custom_metric['regex']}")
                    continue # other custom metrics in the same stdout must still be parsed

                try:
                    df = pandas.DataFrame(matches, columns=['time', 'value'])
                    df['time'] = df['time'].apply(utils.normalize_timestamp).astype('int64')
                    df['value'] = df['value'].astype('int64') # guards from regexes that try to match string or similar
                except ValueError as exc:
                    self._append_and_print_warning(f"Parsing time / value for custom metric from stdout failed: {exc}")
                    continue # other custom metrics in the same stdout must still be parsed

                df['metric'] = key
                df['detail_name'] = container_name
                df['unit'] = self.__custom_metrics[key].get('unit', 'Unknown')
                if self.__custom_metrics[key].get('data', pandas.DataFrame()).empty:
                    self.__custom_metrics[key]['data'] = df
                else:
                    self.__custom_metrics[key]['data'] = pandas.concat([self.__custom_metrics[key]['data'], df], ignore_index=True)

    def _read_and_cleanup_processes(self):
        print(TerminalColors.HEADER, '\nReading process stdout/stderr (if selected) and cleaning them up', TerminalColors.ENDC)

        for ps in self.__ps_to_kill:
            try:
                # we never need to kill a process group here, even if started in shell mode, as we funnel through docker exec
                process_helpers.kill_pg(ps['ps'], ps['cmd'])
            except ProcessLookupError as exc: # Process might have done expected exit already.
                print(f"Could not kill {ps['cmd']}. Exception: {exc}")
        self.__ps_to_kill.clear() # we need to clear, so we do not kill twice later

        for ps in self.__ps_to_read:
            if ps['detach']:
                # communicate will only really work to our experience if the process is killed before
                stdout, stderr = ps['ps'].communicate(timeout=5)
            else:
                stdout = ps['ps'].stdout
                stderr = ps['ps'].stderr

            log_type = LogType.FLOW_COMMAND if ps.get('flow_name') else LogType.SETUP_COMMAND
            match log_type:
                case LogType.FLOW_COMMAND:
                    phase = '[RUNTIME]'
                case LogType.SETUP_COMMAND:
                    phase = '[BOOT]'
                case _:
                    phase = '[UNKNOWN]'

            self._handle_process_output(
                stdout=stdout,
                stderr=stderr,
                container_name=ps['container_name'],
                log_type=log_type,
                log_id=id(ps['ps']),
                cmd=ps['cmd'],
                phase=phase,
                flow=ps.get('flow_name'),
                read_notes_stdout=ps['read-notes-stdout'],
                detail_name=ps['detail_name']
            )

    def _check_process_returncodes(self):
        print(TerminalColors.HEADER, '\nChecking process return codes', TerminalColors.ENDC)
        for ps in self.__ps_to_read:
            if not ps['ignore-errors']:
                # This block will read from a detached process via communicate
                # If the process is detached the returncode is only set after communicate has been called, even if it failed
                # If the process is still running the returncode will be None and it still runs
                try:
                    if ps['detach']:
                        _, stderr = ps['ps'].communicate(timeout=1)
                    else:
                        stderr = ps['ps'].stderr
                except subprocess.TimeoutExpired:
                    stderr = 'Could not read due to timeout'

                if shell_options_error := process_helpers.get_shell_options_error(ps['cmd'], stderr):
                    raise RuntimeError(f"Process '{ps['cmd']}' could not be run. {shell_options_error}\n\n========== Stderr ==========\n{stderr}")

                if process_helpers.check_process_failed(ps['ps'], ps['detach']):
                    if ps['ps'].returncode == 137:
                        raise MemoryError(f"Your process {ps['cmd']} failed with exit code 137. This is likely due to an Out-of-Memory Error or because the runtime force-stopped the container. Please check if you can instruct the startup process to use less memory or higher resource limits on the container or if you are accessing security kernel features in your container. The set memory for the container is exposed in the ENV var: GMT_CONTAINER_MEMORY_LIMIT\n\nDetached process: {ps['detach']}\n\n========== Stderr ==========\n{stderr}")
                    else:
                        raise RuntimeError(f"Process '{ps['cmd']}' had bad returncode: {ps['ps'].returncode}. Stderr: {stderr}; Detached process: {ps['detach']}. Please also check the stdout in the logs and / or enable stdout logging to debug further.")

    def _store_custom_metrics(self):
        print(TerminalColors.HEADER, '\nImporting custom metrics', TerminalColors.ENDC)

        if not self._run_id or self._dev_no_save:
            print('Skipping import of custom metrics due to missing run id or --dev-no-save')
            return

        for metric_name, custom_metric in self.__custom_metrics.items():
            if custom_metric.get('data', pandas.DataFrame()).empty:
                metric_original_name = metric_name[7:]
                if custom_metric.get('default') is not None:
                    # no warning on purpose: phase_stats fills in the default value for every phase without data
                    print(f"Custom metric '{metric_original_name}' yielded no results to import. Default value {custom_metric['default']} will be used in all phases")
                    continue
                self._append_and_print_warning(f"Custom metric '{metric_original_name}' yielded no results to import. Please check your regex and / or check if you turned of log_stdout in the usage_scenario.yml")
                continue

            metric_importer.import_measurements(custom_metric['data'], metric_name, self._run_id)
            print('Imported', TerminalColors.HEADER, len(custom_metric['data']), TerminalColors.ENDC, f"metrics from {metric_name}")


    def _check_private_folder(self, folder: Path):
        # Check only, creates nothing. The tmp folders sit in world-writable locations. We refuse to work in them if they
        # were pre-planted by another user or are symlinks, as they hold secrets (ssh key, docker credentials) and the checked out code
        folder_stat = os.lstat(folder)
        if stat.S_ISLNK(folder_stat.st_mode) or not stat.S_ISDIR(folder_stat.st_mode):
            raise RuntimeError(f"GMT temporary folder {folder} is a symlink or not a directory. Please remove it.")
        if hasattr(os, 'getuid') and folder_stat.st_uid != os.getuid():
            raise RuntimeError(f"GMT temporary folder {folder} is owned by another user (uid {folder_stat.st_uid}). Please remove it.")

    def _empty_repo_folder(self):
        # repo/ is a bind mount source and must thus never be deleted, only emptied - see _initialize_folder()
        # We deliberately do not use self._repo_folder, as it points to the folder of the user for local folder runs
        repo_folder = self._repo_tmp_folder.joinpath('repo')
        if repo_folder.exists():
            self._initialize_folder(repo_folder)

    def _empty_relations_folder(self):
        # The checkouts in relations/ are bind mount sources. They are emptied in place, but the folders themselves are kept - see _initialize_folder()
        relations_folder = self._repo_tmp_folder.joinpath('relations')
        if not relations_folder.exists():
            return
        for child in relations_folder.iterdir():
            # same as in _initialize_folder(): a symlink is removed itself and its target is never touched
            if child.is_symlink() or not child.is_dir():
                child.unlink()
            else:
                self._initialize_folder(child)

    def _create_folders(self):
        ''' Must be here and not in init, as it must be created for every iteration'''
        self._tmp_folder.mkdir(parents=False, exist_ok=True)
        self._repo_tmp_folder.mkdir(parents=False, exist_ok=True)
        self._check_private_folder(self._tmp_folder)
        self._check_private_folder(self._repo_tmp_folder)

        self._relations_folder.mkdir(parents=False, exist_ok=True)
        self._repo_folder.mkdir(parents=False, exist_ok=True)
        self._metrics_folder.mkdir(parents=False, exist_ok=True)
        self._build_dir.mkdir(parents=False, exist_ok=True)

    def _start_measurement(self):
        self.__start_measurement = int(time.time_ns() / 1_000)
        self.__start_measurement_seconds = time.time()

        self.__notes_helper.add_note( note='Start of measurement', detail_name='[NOTES]', timestamp=self.__start_measurement)

    def _end_measurement(self, skip_on_already_ended=False):
        if self.__end_measurement:
            if skip_on_already_ended:
                return
            raise RuntimeError('end_measurement was requested although value as already set!')

        self.__end_measurement = int(time.time_ns() / 1_000)
        self.__notes_helper.add_note( note='End of measurement', detail_name='[NOTES]', timestamp=self.__end_measurement)

        self._update_start_and_end_times()

    def _update_start_and_end_times(self):
        print(TerminalColors.HEADER, '\nUpdating start and end measurement times', TerminalColors.ENDC)

        self._last_measurement_duration = self.__end_measurement - self.__start_measurement # must happen still as we need _last_measurement_duration

        if not self._run_id or self._dev_no_save:
            print('Skipping update of start and end times due to missing run id or --dev-no-save')
            return # Nothing to do, but also no hard error needed

        DB().query("""
            UPDATE runs
            SET start_measurement=%s, end_measurement=%s
            WHERE id = %s
            """, params=(self.__start_measurement, self.__end_measurement, self._run_id))


    def _set_run_failed(self):
        print(TerminalColors.HEADER, '\nMarking run as failed', TerminalColors.ENDC)

        if not self._run_id or self._dev_no_save:
            print('Skipping marking run to failed due to missing run id or --dev-no-save')
            return # Nothing to do, but also no hard error needed

        DB().query("""
            UPDATE runs
            SET failed = TRUE
            WHERE id = %s
            """, params=(self._run_id, ))


    def _store_phases(self):
        print(TerminalColors.HEADER, '\nUpdating phases in DB', TerminalColors.ENDC)

        if not self._run_id or self._dev_no_save:
            print('Skipping updating phases in DB due to missing run id or --dev-no-save')
            return # Nothing to do, but also no hard error needed

        # internally PostgreSQL stores JSON ordered. This means our name-indexed dict will get
        # re-ordered. Therefore we change the structure and make it a list now.
        # We did not make this before, as we needed the duplicate checking of dicts
        phases = list(self.__phases.values())
        DB().query("""
            UPDATE runs
            SET phases=%s
            WHERE id = %s
            """, params=(json.dumps(phases), self._run_id))

    def _read_container_logs(self):
        print(TerminalColors.HEADER, '\nCapturing container logs', TerminalColors.ENDC)
        for container_id, container_info in self.__containers.items():

            stderr_behaviour = stdout_behaviour = subprocess.DEVNULL
            if container_info['log-stdout'] is True:
                stdout_behaviour = subprocess.PIPE
            if container_info['log-stderr'] is True:
                stderr_behaviour = subprocess.PIPE

            log = subprocess.run(
                ['docker', 'logs', container_id],
                check=True,
                encoding='UTF-8',
                errors='replace',
                stdout=stdout_behaviour,
                stderr=stderr_behaviour,
            )

            self._handle_process_output(
                stdout=log.stdout,
                stderr=log.stderr,
                container_name=container_info['name'],
                log_type=LogType.CONTAINER_EXECUTION,
                log_id=id(log),
                cmd=container_info['docker_run_cmd'],
                phase='[MULTIPLE]', # the container logs were collected usually over multiple phases: [BOOT], [IDLE], [RUNTIME]
                read_notes_stdout=container_info['read-notes-stdout']
            )

    def _save_run_logs(self):
        print(TerminalColors.HEADER, '\nSaving logs to DB', TerminalColors.ENDC)

        if not self._run_id or self._dev_no_save:
            print('Skipping savings logs to DB due to missing run id or --dev-no-save')
            return # Nothing to do, but also no hard error needed

        if self.__current_run_logs:
            logs_as_json = json.dumps(self.__current_run_logs, separators=(',', ':'))  # Compact JSON for efficient storage
            DB().query("""
                UPDATE runs
                SET logs = COALESCE(logs, '{}'::jsonb) || %s::jsonb
                WHERE id = %s
                """, params=(logs_as_json, self._run_id))


    # This function will be extended in the future to have more conditions
    # Possible could be:
    #    - Temperature has gotten too high
    #    - Turbo Boost became active during run
    #    - etc.
    def _identify_invalid_run(self):
        print(TerminalColors.HEADER, '\nTrying to identify if run is invalid', TerminalColors.ENDC)

        # on macOS we run our tests inside the VM. Thus measurements are not reliable as they contain the overhead and reproducability is quite bad.
        if platform.system() == 'Darwin':
            self._append_and_print_warning('Measurements are not reliable as they are done on a Mac in a virtualized docker environment with high overhead and low reproducability.')

            if not self._run_id or self._dev_no_save:
                print(TerminalColors.WARNING, '\nSkipping saving identification if run is invalid due to missing run id or --dev-no-save', TerminalColors.ENDC)

        if platform.system() == 'Windows':
            self._append_and_print_warning('Measurements are not directly comparable to Linux bare-metal runs because Docker Desktop runs Linux containers in a virtualized environment on Windows.')

            if not self._run_id or self._dev_no_save:
                print(TerminalColors.WARNING, '\nSkipping saving identification if run is invalid due to missing run id or --dev-no-save', TerminalColors.ENDC)

        for argument in self._arguments:
            # dev no optimizations does not make the run invalid ... all others do
            if argument.startswith('dev_') and self._arguments[argument] not in (False, None):
                self._append_and_print_warning('Development switches (--dev-*) were active for this run. This will likely produce skewed measurement data and should only be used in local development.')

                if not self._run_id or self._dev_no_save:
                    print(TerminalColors.WARNING, '\nSkipping saving identification if run is invalid due to missing run id or --dev-no-save', TerminalColors.ENDC)
                break # one is enough

    def _patch_phases(self):
        if self.__phases:
            last_phase_name, _ = next(reversed(self.__phases.items()))
            if self.__phases[last_phase_name].get('end', None) is None:
                self.__phases[last_phase_name]['end'] = int(time.time_ns() / 1_000)

            # Also patch Runtime phase separately, which we need as this will only get set after all child runtime phases
            if self.__phases.get('[RUNTIME]', None) is not None and self.__phases['[RUNTIME]'].get('end', None) is None:
                self.__phases['[RUNTIME]']['end'] = int(time.time_ns() / 1_000)

    def _process_phase_stats(self):
        if not self._run_id or self._dev_no_phase_stats or self._dev_no_metrics or self._dev_no_save:
            return

        # After every run, even if it failed, we want to generate phase stats.
        # They will not show the accurate data, but they are still neded to understand how
        # much a failed run has accrued in total energy and carbon costs
        print(TerminalColors.HEADER, '\nCalculating and storing phases data. This can take a couple of seconds ...', TerminalColors.ENDC)

        # We need to calculate the CO2 intensity first as phase stats needs to calculate the averages etc ...
        from lib.post_metric_providers.calculate_co2_intensity import calculate_co2_intensity # pylint: disable=import-outside-toplevel
        calculate_co2_intensity(self._run_id)

        # get all the metrics from the measurements table grouped by metric
        # loop over them issuing separate queries to the DB
        from tools.phase_stats import build_and_store_phase_stats # pylint: disable=import-outside-toplevel
        custom_metric_defaults = {
            key: {'value': custom_metric['default'], 'unit': custom_metric['unit']}
            for key, custom_metric in self.__custom_metrics.items() if custom_metric.get('default') is not None
        }
        custom_metric_types = {key: custom_metric.get('type', 'TOTAL') for key, custom_metric in self.__custom_metrics.items()}
        build_and_store_phase_stats(self._run_id, self._sci, self.__sci_metrics.copy(), custom_metric_defaults, custom_metric_types)

    def _store_cumulative_run_logs(self):
        """
           Store current run in cumulative logs with iteration and filename tracking
           All runs are tracked regardless of log generation for consistent --print-logs output
        """
        iteration = 1
        for existing_run in self.__all_runs_logs:
            if existing_run['filename'] == self._original_filename.as_posix():
                iteration = max(iteration, existing_run['iteration'] + 1)

        run_entry = {
            'iteration': iteration,
            'filename': self._original_filename.as_posix(),
            'containers': {}
        }

        for container_name, logs in self.__current_run_logs.items():
            run_entry['containers'][container_name] = logs.copy()
        self.__all_runs_logs.append(run_entry)

    def _post_process(self, index):
        try:
            for step in self._safe_post_processing_steps[index:]:
                method_name, args = step
                getattr(self, method_name)(**args)
                index += 1
        except BaseException as exc:
            self._add_to_current_run_log(
                container_name='[SYSTEM]',
                log_type=LogType.EXCEPTION,
                log_id=id(exc),
                cmd='post_process',
                phase='[CLEANUP]',
                stderr=f"{str(exc)}\n\n{exc.stderr}" if hasattr(exc, 'stderr') else str(exc),
                stdout=exc.stdout if hasattr(exc, 'stdout') else None,
                exception_class=exc.__class__.__name__
            )
            self._set_run_failed()
            self._post_process(index+1)
            raise exc

    def _reap_gmt_containers(self):
        # Removes all containers started by GMT, including containers that failed to start and are thus
        # not tracked in self.__containers. Containers not started by GMT (e.g. dev containers) are never touched.
        # Under pytest-xdist only the containers of the own worker are reaped. Otherwise all GMT containers
        # that do NOT carry a run marker, so that containers of xdist test workers are left alone.
        if worker_id := utils.get_test_worker_id():
            ps = subprocess.run(
                ['docker', 'ps', '-aq', '--filter', f"label={utils.GMT_RUN_MARKER_LABEL}={worker_id}"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='UTF-8', errors='replace', check=True
            )
            container_ids = ps.stdout.split()
        else:
            ps = subprocess.run(
                ['docker', 'ps', '-a', '--filter', f"label={utils.GMT_CONTAINER_LABEL}",
                    '--format', f"{{{{.ID}}}}\t{{{{.Label \"{utils.GMT_RUN_MARKER_LABEL}\"}}}}"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='UTF-8', errors='replace', check=True
            )
            # docker filters cannot express "label is absent", so we filter on the run marker here
            container_ids = []
            for line in ps.stdout.splitlines():
                container_id, _, run_marker = line.partition('\t')
                if container_id and not run_marker.strip():
                    container_ids.append(container_id)

        for container_id in container_ids:
            subprocess.run(['docker', 'rm', '-f', container_id], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, encoding='UTF-8', errors='replace', check=True)

    def cleanup(self):
        """Clean up all resources including containers, networks, processes, and metric providers."""
        print(TerminalColors.OKCYAN, '\nStarting cleanup routine', TerminalColors.ENDC)

        self._delete_ssh_private_key_file()
        self._delete_docker_config_dir()

        print('Stopping metric providers')
        for metric_provider in self.__metric_providers:
            try:
                metric_provider.stop_profiling()
            except Exception as exc: # pylint: disable=broad-exception-caught
                error_helpers.log_error(f"Could not stop profiling on {metric_provider.__class__.__name__}", exception=exc)
        self.__metric_providers.clear()

        print('Stopping containers')
        for container_id in self.__containers:
            subprocess.run(['docker', 'rm', '-f', container_id], check=True, stderr=subprocess.DEVNULL)
        self.__containers.clear()
        self._reap_gmt_containers()

        print('Removing network')
        for network in self.__networks:
            # no check=True, as the network might already be gone. We do not want to fail here
            subprocess.run(['docker', 'network', 'rm', network], stderr=subprocess.DEVNULL, check=False)
        self.__networks.clear()
        self.__network_name_map.clear()

        print('Removing ephemeral volumes')
        # An ephemeral volume that cannot be removed would linger on the system, so this fails the cleanup.
        # We only raise at the end though, so that all other volumes and resources are still cleaned up.
        volume_errors = []
        for volume in self.__volumes:
            ps = subprocess.run(['docker', 'volume', 'rm', volume], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, encoding='UTF-8', errors='replace', check=False)
            if ps.returncode != 0:
                volume_errors.append(f"- {volume}: {ps.stderr.strip()}")
        self.__volumes.clear()
        self.__volume_name_map.clear()

        self._remove_docker_images()

        self._remove_kaniko_build_cache_volume()

        for ps in self.__ps_to_kill:
            try:
                process_helpers.kill_pg(ps['ps'], ps['cmd'])
            except ProcessLookupError as exc: # Process might have done expected exit already. However all other errors shall bubble
                print(f"Could not kill {ps['cmd']}. Exception: {exc}")

        self.__ps_to_kill.clear()
        self.__ps_to_read.clear()

        self.__start_measurement = None
        self.__start_measurement_seconds = None
        self.__notes_helper = Notes()

        self.__current_run_logs.clear()
        self.__phases.clear()
        self.__end_measurement = None
        self.__services_to_pause_phase.clear()
        self.__join_default_network = False
        self.__docker_params.clear()
        self.__working_folder = self._repo_folder
        self.__working_folder_rel = Path('')
        self.__service_image_sizes.clear()
        self.__service_mounts.clear()
        self.__service_mount_args.clear()
        self.__warnings.clear()
        self.__usage_scenario.clear()
        self.__usage_scenario_variables_used_buffer.clear()
        self.__include_playwright_ipc = False
        self.__relations.clear()
        self.__custom_metrics.clear()
        self.__sci_metrics.clear()
        self.__uri_userinfo = None
        self.__clean_uri = None

        if volume_errors:
            raise RuntimeError('Could not remove ephemeral volumes:\n' + '\n'.join(volume_errors))

        print(TerminalColors.OKBLUE, '-Cleanup gracefully completed', TerminalColors.ENDC)


    # Marker file that exists only while a measurement is actually running (not while e.g. client.py idles).
    # It is picked up by the login warning in tools/gmt-measurement-running-warning.sh
    # The file contains the PID and the process start time (field 22 of /proc/<pid>/stat) so that stale markers
    # from killed runs can be detected even if the PID gets reused by another process
    def _get_measurement_running_marker(self):
        return host_platform.get_tmp_root().joinpath(f"gmt-measurement-running.{os.getpid()}")

    def _create_measurement_running_marker(self):
        try:
            marker = self._get_measurement_running_marker()
            process_start = ''
            if platform.system() == 'Linux':
                with open('/proc/self/stat', 'r', encoding='utf-8') as stat_file:
                    # comm (field 2) can contain spaces and parentheses, so split after its closing parenthesis
                    process_start = stat_file.read().rsplit(')', 1)[1].split()[19]

            # The marker lives at a predictable path in a world-writable directory. Thus we must never follow a
            # pre-planted symlink. unlink() only removes the link itself and O_CREAT|O_EXCL refuses to follow symlinks
            marker.unlink(missing_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(marker, flags, 0o644)
            with os.fdopen(fd, 'w', encoding='utf-8') as marker_file:
                if hasattr(os, 'fchmod'):
                    os.fchmod(marker_file.fileno(), 0o644) # independent of umask
                marker_file.write(f"{os.getpid()}\n{int(time.time())}\n{process_start}\n")
        except (OSError, IndexError) as exc: # the marker is only informational and must never break a measurement
            print(TerminalColors.WARNING, f"Could not create measurement running marker: {exc}", TerminalColors.ENDC)

    def _remove_measurement_running_marker(self):
        try:
            self._get_measurement_running_marker().unlink(missing_ok=True)
        except OSError as exc:
            print(TerminalColors.WARNING, f"Could not remove measurement running marker: {exc}", TerminalColors.ENDC)

    def set_filename(self, filename):
        """Update filename for reusing ScenarioRunner with different files"""
        self._original_filename = Path(filename)

    def run(self):
        '''
            The run method is just a wrapper for the intended sequential flow of a GMT run.
            Mainly designed to call the methods individually for testing, but also
            if the flow ever needs to repeat certain blocks.

            The runner is to be thought of as a state machine.

            Methods thus will behave differently given the runner was instantiated with different arguments.

        '''
        self._create_measurement_running_marker()
        try:
            self._run_id = None  # Reset run ID for new run
            # Remove any stale config left by a previously crashed run
            self._delete_docker_config_dir()
            self._delete_ssh_private_key_file()
            self._remove_kaniko_build_cache_volume()

            self._log_free_memory()
            self._create_folders()
            self._start_measurement() # we start as early as possible to include initialization overhead
            self._check_system('start')
            self._checkout_repository()
            self._load_yml_file()
            self._initial_parse()
            self._checkout_relations()
            self._register_machine_id()
            if self._carbon_simulation:
                self._setup_carbon_simulator()

            self._import_metric_providers()
            self._populate_image_names()
            self._populate_cpu_and_memory_limits()
            self._prepare_docker()
            self._check_running_containers_before_start()
            self._remove_docker_images()
            self._prepare_docker_credentials()
            self._download_dependencies()
            self._collect_mounts() # before clearing the caches, so the file system walk does not influence any phase
            self._clear_caches() # so the machine specs (e.g. Available Memory) are logged without caches
            self._initialize_run() # have this as close to the start of measurement
            if self._debugger.active:
                self._debugger.pause('Initial load complete. Waiting to start metric providers')

            self._clear_caches() # _initialize_run reads many files (hardware info, pip freeze, git). They must not be cached in [BASELINE]

            self._start_metric_providers(allow_other=True, allow_container=False)
            if self._debugger.active:
                self._debugger.pause('metric-providers (non-container) start complete. Waiting to start measurement')

            self._custom_sleep(self._measurement_pre_test_sleep)

            self._start_phase('[BASELINE]')
            self._custom_sleep(self._measurement_baseline_duration)
            self._end_phase('[BASELINE]')

            if self._debugger.active:
                self._debugger.pause('Measurements started. Waiting to start container build')

            self._start_phase('[INSTALLATION]')
            self._build_docker_images()
            self._end_phase('[INSTALLATION]')

            self._collect_image_sizes()

            if self._debugger.active:
                self._debugger.pause('Container build complete. Waiting to start container boot')

            self._start_phase('[BOOT]')
            self._setup_networks()
            self._setup_volumes()
            self._setup_services()
            self._end_phase('[BOOT]')

            self._check_running_containers('[BOOT]')
            self._store_active_containers() # should be separated from setup services to keep network delay out of the step

            self._check_process_returncodes()

            if self._debugger.active:
                self._debugger.pause('Container setup complete. Waiting to start container providers')

            self._add_containers_to_metric_providers()
            self._start_metric_providers(allow_container=True, allow_other=False)

            if self._debugger.active:
                self._debugger.pause('Container providers started. Waiting to collect dependency information')

            self._collect_container_dependencies()

            if self._debugger.active:
                self._debugger.pause('Dependency collection complete. Waiting to start idle phase')

            self._start_phase('[IDLE]')
            self._custom_sleep(self._measurement_idle_duration)
            self._end_phase('[IDLE]')

            if self._debugger.active:
                self._debugger.pause('Container idle phase complete. Waiting to start flows')

            self._start_phase('[RUNTIME]')
            self._run_flows() # can trigger debug breakpoints;
            self._end_phase('[RUNTIME]')

            self._check_running_containers('[RUNTIME]')

            if self._debugger.active:
                self._debugger.pause('Container flows complete. Waiting to start remove phase')

            self._start_phase('[REMOVE]')
            self._custom_sleep(1)
            self._end_phase('[REMOVE]')

            if self._debugger.active:
                self._debugger.pause('Remove phase complete. Waiting to stop and cleanup')

            self._end_measurement()
            self._check_process_returncodes()
            self._check_system('end')
            self._custom_sleep(self._measurement_post_test_sleep)
            self._identify_invalid_run()

        except BaseException as exc:
            self._add_to_current_run_log(
                container_name='[SYSTEM]',
                log_type=LogType.EXCEPTION,
                log_id=id(exc),
                cmd='run_scenario',
                phase='[RUNTIME]',
                stderr=f"{str(exc)}\n\n{exc.stderr}" if hasattr(exc, 'stderr') else str(exc),
                stdout=exc.stdout if hasattr(exc, 'stdout') else None,
                exception_class=exc.__class__.__name__
            )
            self._set_run_failed()
            raise exc
        finally:
            try:
                self._post_process(0)
            finally:
                try:
                    self.cleanup()
                finally:
                    self._remove_measurement_running_marker()


        print(TerminalColors.OKGREEN, arrows('MEASUREMENT SUCCESSFULLY COMPLETED'), TerminalColors.ENDC)

        return self._run_id
