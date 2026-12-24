import importlib
from enum import Enum
from lib.db import DB
from pathlib import Path
import asyncio
from fastapi import Response

from lib.global_config import GlobalConfig
from lib import utils
from lib import error_helpers
from lib.user import User
from api.scenario_runner import get_run, get_measurements_single, get_network, get_notes, get_phase_stats_single

class Criticality(Enum):
    HIGH = 'red'
    MEDIUM = 'orange'
    LOW = 'yellow'
    GOOD = 'green'
    INFO = 'blue'

reporters = []

class Reporter:
    def __init__(self, func, tag, criticality, name, icon):
        self.function = func
        self.tag = tag
        self.criticality = criticality
        self.name = name
        self.icon = icon
        self.run_id = None

    def add_optimization(self, title, description, link=None, criticality=None):

        if not criticality:
            criticality =  self.criticality

        return DB().fetch_one("""
            INSERT INTO optimizations
                        (run_id, title, label, criticality, reporter, icon, description, link)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """, params=(self.run_id, title, self.tag, criticality.value, self.name, self.icon, description, link))[0]

    def run(self, *args, **kwargs):
        self.function(self, *args, **kwargs)

METRIC_PROVIDERS_DIR = Path(__file__).resolve().parent.parent / 'metric_providers'

def _is_known_metric_provider(name):
    # Same mapping as ScenarioRunner._import_metric_providers: cpu_utilization_procfs_system -> metric_providers/cpu/utilization/procfs/system/provider.py
    # Checked against the folder and not the config, as providers of other platforms are not in the config (e.g. mach on Linux)
    return isinstance(name, str) and name != '' and (METRIC_PROVIDERS_DIR / name.replace('_', '/') / 'provider.py').is_file()

def _normalize_req_providers(tag, req_providers):
    # req_providers is a list of requirements that must ALL be met (AND).
    # A requirement is either a provider name or a tuple of provider names of which at least ONE must be configured (OR).
    # Example: ['cpu_utilization_cgroup_container', ('cpu_utilization_procfs_system', 'cpu_utilization_mach_system')]
    if not isinstance(req_providers, list):
        raise ValueError(f"req_providers of optimization reporter {tag} must be a list, but is: {req_providers!r}")

    normalized = []
    for requirement in req_providers:
        alternatives = requirement if isinstance(requirement, tuple) else (requirement, )
        if not alternatives:
            raise ValueError(f"req_providers of optimization reporter {tag} contains an empty OR tuple")
        for name in alternatives:
            if not _is_known_metric_provider(name):
                raise ValueError(f"req_providers of optimization reporter {tag} contains unknown metric provider: {name!r}")
        normalized.append(alternatives)
    return normalized

def _req_providers_met(req_providers, providers):
    return all(any(name in providers for name in alternatives) for alternatives in req_providers)

def register_reporter(tag, criticality, name, icon, req_providers=None):
    req_providers = _normalize_req_providers(tag, [] if req_providers is None else req_providers)
    def decorator(func):
        reporter = Reporter(func, tag, criticality, name, icon)

        providers = utils.get_metric_providers_names(GlobalConfig().config)

        if reporter.tag not in ignore_tags and _req_providers_met(req_providers, providers):
            reporters.append(reporter)

        return reporter
    return decorator

ignore_tags = GlobalConfig().config.get('optimization', {}).get('ignore', [])

if ignore_tags is None: # this is a yml issue when no entry is given but key present
    ignore_tags = []

class RunData:
    # Lazily fetches the data of one run for the reporters. Every source is only queried when a reporter first asks
    # for it and then cached for the following reporters. Failed fetches are cached too, so a broken route is not hit
    # by every reporter again. Create one instance per run_reporters() call so nothing is kept across runs.
    #
    # We use the API route functions here, but never transmit the data via HTTP:
    # - All logic stays in one place
    # - Detaches the code more so we can split this into a separate module in the future
    def __init__(self, user_id, run_id):
        self._user = User(user_id)
        self._run_id = run_id
        self._cache = {}

    def _fetch(self, key, func, *args, allow_empty=False, **kwargs):
        if key not in self._cache:
            try:
                result = asyncio.run(func(self._run_id, self._user, *args, **kwargs))
                # The route functions return the plain dict on success and a Response object for 204 / errors
                if isinstance(result, Response):
                    if not allow_empty:
                        raise RuntimeError(f"Could not query {key} data for optimizations. API route returned status {result.status_code}: {result.body}")
                    result = None
                else:
                    result = result['data']
                self._cache[key] = (True, result)
            except Exception as exc: # pylint: disable=broad-exception-caught
                self._cache[key] = (False, exc)

        success, value = self._cache[key]
        if not success:
            raise RuntimeError(f"Fetching {key} data for optimizations failed") from value
        return value

    @property
    def run(self):
        return self._fetch('run', get_run)

    @property
    def network(self):
        # can be 204 (empty) or 422 (provider not active)
        return self._fetch('network', get_network, allow_empty=True)

    @property
    def notes(self):
        return self._fetch('notes', get_notes)

    @property
    def phase_stats(self):
        return self._fetch('phase_stats', get_phase_stats_single)

    @property
    def providers(self):
        # Names of the metric providers configured for the current platform (same source as the req_providers check)
        return utils.get_metric_providers_names(GlobalConfig().config)

    def first_provider(self, *names):
        # For reporters with an OR requirement: returns the first of the given providers that is configured, else None
        providers = self.providers
        return next((name for name in names if name in providers), None)

    def measurements(self, metric):
        # metric is required here on purpose: fetching all metrics of a run at once is a huge query
        if not metric:
            raise ValueError('measurements() needs a metric name')
        return self._fetch(f"measurements/{metric}", get_measurements_single, metric=metric)


def run_reporters(user_id, run_id, repo_path, optimizations_ignore=None):

    if not optimizations_ignore:
        optimizations_ignore = []

    data = RunData(user_id, run_id)

    for r in reporters:
        if r.tag not in optimizations_ignore:
            print(f"Running {r.tag}")
            r.run_id = run_id
            try:
                r.run(data, repo_path)
            except Exception as exc: # pylint: disable=broad-exception-caught
                # A failing reporter must not stop the others, as they might rely on different data
                error_helpers.log_error(f"Optimization reporter {r.tag} failed", exception=exc, run_id=run_id)

def import_reporters():
    # We currently assume that everything is in subdirs. This can be changed later on if we remove the DB() import
    script_dir = Path(__file__).resolve().parent
    for py_file in script_dir.rglob('*.py'):
        if py_file.name == 'base.py':
            continue

        relative_path = py_file.relative_to(script_dir).with_suffix('')
        module_path = f"optimization_providers.{'.'.join(relative_path.parts)}"

        importlib.import_module(module_path)

    print(f"Imported {len(reporters)} optimization reporters")
