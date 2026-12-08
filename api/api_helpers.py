import sys
import faulthandler
faulthandler.enable(file=sys.__stderr__)  # will catch segfaults and write to stderr

from collections import OrderedDict
from functools import cache
import typing
import uuid
import math
import orjson

from starlette.background import BackgroundTask
from fastapi import Depends, Request, HTTPException, Response
from fastapi.security import APIKeyHeader
import numpy as np
import scipy.stats

from psycopg import sql

from lib.global_config import GlobalConfig
from lib.db import DB
from lib import error_helpers
from lib.user import User, UserAuthenticationError
from lib.secure_variable import SecureVariable

import redis
from enum import Enum

FUTURE_TIMESTAMP_TOLERANCE_S = 1 # Clients with NTP-synced clocks are within milliseconds of the API. This only absorbs that small skew; unsynced clients are still rejected
MAX_LOG_CHARS = 1_000_000 # Roughly 10k lines at 100 chars per line. Larger system log messages slow down the frontend too much. Also adapt the "clipped" message in the frontend when changing

def get_artifact(artifact_type: Enum, key: str, decode_responses=True):
    host = GlobalConfig().config['redis']['host']
    port = GlobalConfig().config['redis']['port']
    if not host:
        return None

    data = None
    try:
        r = redis.Redis(host=host, port=port, db=artifact_type.value, protocol=3, decode_responses=decode_responses)

        data = r.get(key)
    except redis.RedisError as e:
        error_helpers.log_error('Redis get_artifact failed', exception=e)

    return None if data is None or data == [] else data

def store_artifact(artifact_type: Enum, key:str, data, ex=2592000):
    host = GlobalConfig().config['redis']['host']
    port = GlobalConfig().config['redis']['port']
    if not host:
        return

    try:
        r = redis.Redis(host=host, port=port, db=artifact_type.value, protocol=3)
        r.set(key, data, ex=ex) # Expiration => 2592000 = 30 days
    except redis.RedisError as e:
        error_helpers.log_error('Redis store_artifact failed', exception=e)


# Note
# ---------------
# we do not allow a dynamic rescaling here, as we need all the units we feed into
# to be on the same order of magnitude for comparisons and calcuations
#
# Function furthemore uses .substr instead of just replacing the unit, as some units have demominators like Bytes/s or
# ugCO2e/ page request which we want to retain
#
def convert_value(value, unit, display_in_joules=False):
    compare_unit = unit.split('/', 1)[0]

    if compare_unit in ('ug', 'ugCO2e'):
        return [value / 1_000_000, unit[1:]]
    elif compare_unit == 'mJ':
        if display_in_joules:
            return [value / 1_000, unit[1:]]
        else:
            return [value / (3_600) , f"mWh{unit[2:]}"]
    elif compare_unit == 'uJ':
        if display_in_joules:
            return [value / 1_000_000, unit[1:]]
        else:
            return [value / (1_000 * 3_600), f"mWh{unit[2:]}"]
    elif compare_unit == 'mW':
        return [value / 1_000, unit[1:]]
    elif compare_unit == 'Ratio':
        return [value / 100, f"%{unit[5:]}"]
    elif compare_unit == 'centi°C':
        return [value / 100, unit[5:]]
    elif compare_unit == 'Hz':
        return [value / 1_000_000_000, f"G{unit}"]
    elif compare_unit == 'ns':
        return [value / 1_000_000_000, unit[1:]]
    elif compare_unit == 'us':
        return [value / 1_000_000, unit[1:]]
    elif compare_unit == 'Bytes':
        return [value / 1_000_000, f"MB{unit[5:]}"]
    else:
        return [value, unit]

def is_valid_uuid(val):
    try:
        uuid.UUID(str(val))
        return True
    except ValueError:
        return False

def get_machine_list():
    query = """
        WITH timings as (
            SELECT
                machine_id,
                AVG(end_measurement - start_measurement)/1000000 as avg_duration
            FROM runs
            WHERE
                end_measurement IS NOT NULL
                AND created_at > NOW() - INTERVAL '30 DAY'
            GROUP BY machine_id
        ) SELECT
                m.id, m.description, m.available,
                m.status_code, m.updated_at, m.jobs_processing,
                m.gmt_hash, m.gmt_timestamp,
                m.base_temperature, m.current_temperature, m.cooldown_time_after_job,
                (SELECT COUNT(id) FROM jobs as j WHERE j.machine_id = m.id AND j.state = 'WAITING') as job_amount,
                (SELECT avg_duration FROM timings WHERE timings.machine_id = m.id )::int as avg_duration_seconds,
                m.configuration

            FROM machines as m
            ORDER BY m.available DESC, m.id ASC
            """

    return DB().fetch_all(query)

def get_run_info(user, run_id):

    run_exists = DB().fetch_one(
        "SELECT 1 FROM runs WHERE id = %s",
        params=(run_id,)
    )
    if not run_exists:
        raise HTTPException(status_code=404, detail="Run not found")

    query = """
            SELECT
                id, name, uri, branch, commit_hash,
                (SELECT STRING_AGG(t.name, ', ' ) FROM unnest(runs.category_ids) as elements
                    LEFT JOIN categories as t on t.id = elements) as categories,
                filename, relations, start_measurement, end_measurement,
                measurement_config, machine_specs, machine_id, usage_scenario, usage_scenario_variables,
                containers, container_dependencies, user_id,
                (SELECT name FROM users WHERE runs.user_id = users.id) as user_name,
                created_at,
                (SELECT COUNT(id) FROM warnings as w WHERE w.run_id = runs.id) as warnings,
                phases, failed, gmt_hash, runner_arguments, archived, note, public
            FROM runs
            WHERE
                (TRUE = %s OR user_id = ANY(%s::int[]) OR public = TRUE)
                AND id = %s
        """
    params = (user.is_super_user(), user.visible_users(), run_id)
    run = DB().fetch_one(query, params=params, fetch_mode='dict')

    if not run:
        raise HTTPException(status_code=403, detail="You do not have access to this run")

    return run


def get_timeline_query(user, uri, filename, usage_scenario_variables, machine_id, branch, metric, phase, start_date=None, end_date=None, detail_name=None, sorting='run', show_archived=None, include_usage_scenario_variables=False):

    if filename is None or filename.strip() == '':
        filename =  'usage_scenario.yml'

    if branch is None or branch.strip() == '':
        branch = 'main'

    params = [user.is_super_user(), user.visible_users(), uri, branch, filename, f"%{phase}"]

    metric_condition = ''
    if metric is None or metric.strip() == '' or metric.strip() == 'key':
        metric_condition =  "AND (p.metric LIKE '%%_energy_%%' OR p.metric LIKE '%%_power_%%' OR p.metric = 'software_carbon_intensity_global' OR p.metric = 'phase_time_syscall_system') AND p.metric NOT LIKE '%%_container' AND p.metric NOT LIKE '%%_slice' "
    elif metric.strip() != 'all':
        metric_condition =  "AND p.metric = %s"
        params.append(metric)

    start_date_condition = ''
    if start_date is not None:
        start_date_condition =  "AND DATE(r.created_at) >= %s"
        params.append(start_date)

    end_date_condition = ''
    if end_date is not None:
        end_date_condition =  "AND DATE(r.created_at) <= %s"
        params.append(end_date)

    detail_name_condition = ''
    if detail_name is not None and detail_name.strip() != '':
        detail_name_condition =  "AND p.detail_name = %s"
        params.append(detail_name)

    machine_id_condition = ''
    if machine_id is not None:
        check_int_field_api(machine_id, 'machine_id', 1024) # can cause exception
        machine_id_condition =  "AND r.machine_id = %s"
        params.append(machine_id)

    usage_scenario_variables_condition = ''
    if usage_scenario_variables is not None:
        if isinstance(usage_scenario_variables, str) and usage_scenario_variables.strip() == 'false':
            usage_scenario_variables_condition = "AND (r.usage_scenario_variables IS NULL OR r.usage_scenario_variables = '{}'::jsonb)"
        elif isinstance(usage_scenario_variables, dict):
            for key, value in usage_scenario_variables.items():
                if key is None or str(key).strip() == '':
                    raise HTTPException(status_code=422, detail='Usage Scenario Variables keys must not be empty')
                usage_scenario_variables_condition += 'AND r.usage_scenario_variables ->> %s = %s\n'
                params.extend([str(key), str(value)])
        else:
            raise HTTPException(status_code=422, detail='Usage Scenario Variables must be a JSON object or "false"')

    sorting_condition = 'r.commit_timestamp ASC, r.created_at ASC'
    if sorting is not None and sorting.strip() == 'run':
        sorting_condition = 'r.created_at ASC, r.commit_timestamp ASC'

    archived_condition = ''
    if show_archived is not True:
        archived_condition = 'AND r.archived = FALSE'

    if include_usage_scenario_variables:
        usage_scenario_variables_selector = 'r.usage_scenario_variables, '
    else:
        usage_scenario_variables_selector = ''

    query = f"""
            SELECT
                r.id, r.name,
                {usage_scenario_variables_selector}
                r.created_at, p.metric, p.detail_name, p.phase,
                p.value, p.unit, r.commit_hash, r.commit_timestamp, r.gmt_hash, r.archived,
                row_number() OVER () AS row_num
            FROM runs as r
            LEFT JOIN phase_stats as p ON
                r.id = p.run_id
            WHERE
                (TRUE = %s OR r.user_id = ANY(%s::int[]) OR r.public = TRUE)
                AND r.uri = %s
                AND r.branch = %s
                AND r.filename = %s
                AND r.end_measurement IS NOT NULL
                AND r.failed != TRUE
                AND p.phase LIKE %s
                {metric_condition}
                {start_date_condition}
                {end_date_condition}
                {detail_name_condition}
                {machine_id_condition}
                {usage_scenario_variables_condition}
                {archived_condition}
                AND r.commit_timestamp IS NOT NULL
                AND r.failed IS FALSE
            ORDER BY
                p.metric ASC, p.detail_name ASC,
                p.phase ASC, {sorting_condition}

            """

    return (query, params)

# Attributes that are displayed as common info for each comparison case
COMMON_INFO_KEYS_PER_CASE = {
    'Repeated Run on same Commit Hash': ['Repository', 'Filename', 'Usage Scenario', 'Machine', 'Branch', 'Commit'],
    'Repeated Run (Two only) on same Commit Hash': ['Repository', 'Filename', 'Usage Scenario', 'Machine', 'Branch', 'Commit'],
    'Usage Scenario': ['Repository', 'Machine', 'Branch', 'Commit'],
    'Machine': ['Repository', 'Filename', 'Usage Scenario', 'Branch', 'Commit'],
    'Commit': ['Repository', 'Filename', 'Usage Scenario', 'Machine'],
    'Repository': ['Machine', 'Branch'],
    'Branch': ['Repository', 'Filename', 'Usage Scenario', 'Machine'],
}

def get_common_info(user, ids, case):
    # The case only decides which attributes are displayed. Whether they are actually identical for all compared runs
    # must be checked on the data, as force_mode skips all checks in determine_comparison_case() and e.g.
    # Repository mode allows a different branch per repo
    # ARRAY_AGG(DISTINCT) is used instead of COUNT(DISTINCT), as COUNT ignores NULL values
    query = """
            SELECT
                ARRAY_AGG(DISTINCT r.uri), ARRAY_AGG(DISTINCT r.filename), ARRAY_AGG(DISTINCT r.usage_scenario->>'name'),
                ARRAY_AGG(DISTINCT m.description), ARRAY_AGG(DISTINCT r.branch), ARRAY_AGG(DISTINCT r.commit_hash)
            FROM runs as r
            LEFT JOIN machines as m ON m.id = r.machine_id
            WHERE
                (TRUE = %s OR r.user_id = ANY(%s::int[]) OR r.public = TRUE)
                AND r.id = ANY(%s::uuid[])
        """
    params = (user.is_super_user(), user.visible_users(), ids)
    data = DB().fetch_one(query, params=params)

    common_info = {}
    if data is None:
        return common_info

    values_per_key = dict(zip(['Repository', 'Filename', 'Usage Scenario', 'Machine', 'Branch', 'Commit'], data))
    for key in COMMON_INFO_KEYS_PER_CASE.get(case, []):
        values = values_per_key[key]
        if values is not None and len(values) == 1 and values[0] is not None:
            common_info[key] = values[0]

    return common_info

def get_comparison_details(user, ids, comparison_db_key):

    query = sql.SQL('''
        SELECT
            id, name, created_at, uri, commit_hash, commit_timestamp, gmt_hash, usage_scenario_variables, {}
        FROM runs
        WHERE
            (TRUE = %s OR user_id = ANY(%s::int[]) OR public = TRUE)
            AND id = ANY(%s::uuid[])
        ORDER BY created_at ASC -- must be same order as get_phase_stats so that the order in the comparison bar charts aligns with the comparsion_details array
    ''').format(sql.Identifier(comparison_db_key))

    params = (user.is_super_user(), user.visible_users(), ids)
    data = DB().fetch_all(query, params=params)
    if data is None or data == []:
        raise RuntimeError('Could not get comparison details')

    comparison_details = OrderedDict()

    for row in data:
        comparison_key = str(row[8])
        run_id = str(row[0]) # UUID must be converted
        if comparison_key not in comparison_details:
            comparison_details[comparison_key] = OrderedDict()
        comparison_details[comparison_key][run_id] = {
            'run_id': run_id,
            'name': row[1],
            'created_at': row[2],
            'repo': row[3],
            'commit_hash': row[4],
            'commit_timestamp': row[5],
            'gmt_hash': row[6],
            'usage_scenario_variables': row[7]
        }

    # to back-fill None values later we need to index every element
    for item in comparison_details.values():
        for index, inner_item in enumerate(item.values()):
            inner_item['index'] = index

    return comparison_details

def determine_comparison_case(user, ids, force_mode=None):

    query = '''
            WITH visible_runs as (
                SELECT id, uri, filename, machine_id, commit_hash, branch, usage_scenario_variables
                FROM runs
                WHERE
                    (TRUE = %s OR user_id = ANY(%s::int[]) OR public = TRUE)
                    AND id = ANY(%s::uuid[])
            ), uniques as (
                SELECT uri, filename, machine_id, commit_hash, branch, usage_scenario_variables
                FROM visible_runs
                GROUP BY uri, filename, usage_scenario_variables, machine_id, commit_hash, branch
            ), per_repo as (
                SELECT
                    COUNT(DISTINCT filename) as usage_scenarios, COUNT(DISTINCT commit_hash) as commit_hashes,
                    COUNT(DISTINCT branch) as branches, COUNT(DISTINCT usage_scenario_variables) as usage_scenario_variables
                FROM uniques
                GROUP BY uri
            ), per_branch as (
                SELECT COUNT(DISTINCT commit_hash) as commit_hashes
                FROM uniques
                GROUP BY uri, branch
            )
            SELECT
                COUNT(DISTINCT uri ), COUNT(DISTINCT filename), COUNT(DISTINCT machine_id),
                COUNT(DISTINCT commit_hash ), COUNT(DISTINCT branch), COUNT(DISTINCT usage_scenario_variables),
                (SELECT MAX(usage_scenarios) FROM per_repo), (SELECT MAX(commit_hashes) FROM per_repo),
                (SELECT MAX(branches) FROM per_repo), (SELECT MAX(usage_scenario_variables) FROM per_repo),
                (SELECT MAX(commit_hashes) FROM per_branch),
                (SELECT COUNT(*) FROM visible_runs)
            FROM uniques
    '''
    params = (user.is_super_user(), user.visible_users(), ids)
    data = DB().fetch_one(query, params=params)
    if data is None or data == []:
        raise RuntimeError('Could not determine compare case')

    [repos, usage_scenarios, machine_ids, commit_hashes, branches, usage_scenario_variables,
     max_usage_scenarios_per_repo, max_commit_hashes_per_repo, max_branches_per_repo, max_usage_scenario_variables_per_repo,
     max_commit_hashes_per_branch, run_count] = data
    # run_count must be used instead of len(ids), as ids can contain duplicates as well as runs that do not exist or are
    # not visible to the user. These are not part of the comparison

    # The aggregate query always returns one row. If no requested run exists or is visible, all COUNTs are 0
    # (uri is NOT NULL, so repos == 0 means no rows at all). Without this check auto mode would fall through to the
    # IDs / Table fallback and fail later on with a 500 in get_comparison_details()
    if repos == 0:
        raise HTTPException(status_code=404, detail='None of the requested runs exist or you do not have access to them')

    # If we have one or more measurement in a phase_stat it will currently just be averaged
    # however, when we allow comparing runs we will get same phase_stats but with different repo etc.
    # these cannot be just averaged. But they have to be split and then compared via t-test
    # For the moment I think it makes sense to restrict to two repositories. Comparing three is too much to handle I believe if we do not want to drill down to one specific metric

    # Currently we support six cases:
    # case = 'Repository' # Case D : RequirementsEngineering Case
    # case = 'Branch' # Case C_3 : SoftwareDeveloper Case
    # case = 'Usage Scenario' # Case C_2 : SoftwareDeveloper Case
    # case = 'Machine' # Case C_1 : DataCenter Case
    # case = 'Commit' # Case B: DevOps Case
    # case = 'Repeated Run on same Commit Hash' # Case A: Blue Angel
    # case = 'Usage Scenario Variables' # Case E - Quick Development Case

    if force_mode:
        match force_mode:
            case 'repos':
                return_case = ('Repository', 'uri') # Case D
            case 'usage_scenarios':
                return_case = ('Usage Scenario', 'filename') # Case C_2
            case 'machine_ids':
                return_case =  ('Machine', 'machine_id') # Case C_1
            case 'branches':
                return_case = ('Branch', 'branch') # Case C_3
            case 'commit_hashes':
                return_case = ('Commit', 'commit_hash') # Case B
            case 'usage_scenario_variables':
                return_case = ('Usage Scenario Variables', 'usage_scenario_variables') # Case E
            case _:
                raise ValueError('Forcing a comparison mode for unknown mode')

        comparison_identifiers_amount = locals()[force_mode]
        if comparison_identifiers_amount not in (1,2):
            raise RuntimeError(f"You are trying to force {force_mode} mode, but you have {comparison_identifiers_amount} comparison options. Must be 1 or 2.")

        return return_case

    ### AUTO MODE ####

    # The RuntimeErrors in this block are only control flow and their messages are internal. They are never shown to
    # the user, as every RuntimeError is caught below and turned into the IDs or Table fallback
    try:

        #pylint: disable=no-else-raise,no-else-return
        if repos == 2:
            # usage scenario, branch, commit and variables may differ between the two repos, but must be identical within
            # each repo. Otherwise the runs of one repo would be averaged over e.g. different usage scenarios.
            # Checking the total amount (<= 2) is not enough: repo A with variables X and Y vs. repo B with X would pass
            if machine_ids > 1:
                raise RuntimeError('Different repos & machines not supported')
            if max_usage_scenarios_per_repo > 1:
                raise RuntimeError('Different repos & more than 1 usage scenario per repo not supported')
            if max_branches_per_repo > 1:
                raise RuntimeError('Different repos & more than 1 branch per repo not supported')
            if max_commit_hashes_per_repo > 1:
                raise RuntimeError('Different repos & more than 1 commit per repo not supported')
            if max_usage_scenario_variables_per_repo > 1:
                raise RuntimeError('Different repos & more than 1 set of usage scenario variables per repo not supported')

            return ('Repository', 'uri')  # Case D

        if repos != 1:
            raise RuntimeError('Less than 1 or more than 2 repos not supported.')

        # repos == 1
        if usage_scenarios == 2:
            if machine_ids > 1:
                raise RuntimeError('Different usage scenarios & machines not supported')
            if branches > 1:
                raise RuntimeError('Different usage scenarios & branches not supported')
            if commit_hashes > 1:
                raise RuntimeError('Different usage scenarios & commits not supported')
            if usage_scenario_variables > 1:
                raise RuntimeError('Different usage scenarios & usage scenario variables not supported')

            return ('Usage Scenario', 'filename')  # Case C_2

        if usage_scenarios != 1:
            raise RuntimeError('Less than 1 or more than 2 usage scenarios per repo not supported.')

        if machine_ids == 2:
            if branches > 1:
                raise RuntimeError('Different machines & branches not supported')
            if commit_hashes > 1:
                raise RuntimeError('Different machines & commits not supported')
            if usage_scenario_variables > 1:
                raise RuntimeError('Different machines & usage scenario variables not supported')

            return ('Machine', 'machine_id')  # Case C_1

        if machine_ids != 1:
            raise RuntimeError('Less than 1 or more than 2 Machines per repo not supported.')

        if branches == 2:
            # the commit may differ between the two branches, but must be identical within each branch (see Repository case)
            if max_commit_hashes_per_branch > 1:
                raise RuntimeError('Different branches & more than 1 commit per branch not supported')
            if usage_scenario_variables > 1:
                raise RuntimeError('Different branches & usage scenario variables not supported')

            return ('Branch', 'branch')  # Case C_3

        if branches != 1:
            raise RuntimeError('Less than 1 or more than 2 branches per repo not supported.')

        if commit_hashes == 2:
            if usage_scenario_variables > 1:
                raise RuntimeError('Different commit hashes & usage scenario variables not supported')
            return ('Commit', 'commit_hash')  # Case B

        if commit_hashes > 2:
            raise RuntimeError('Multiple commits comparison not supported. Please switch to Timeline view')

        if commit_hashes != 1:
            raise RuntimeError('Less than 1 or more than 2 commit hashes per repo not supported.')

        if usage_scenario_variables == 2:
            return ('Usage Scenario Variables', 'usage_scenario_variables')  # Case E

        if usage_scenario_variables > 2:
            raise RuntimeError('Multiple usage scenario variables comparison not supported.')

        # important to check this case before checking repeated runs
        # reason being is that two runs will shown with rel stddev of the population
        # which is not what we want.
        # we want actual difference in A vs. B
        if run_count == 2:
            return ('Repeated Run (Two only) on same Commit Hash', 'id')

        if usage_scenario_variables == 1:
            return ('Repeated Run on same Commit Hash', 'commit_hash')  # Case A - Everything is identical and just repeating runs

        raise RuntimeError('Could not determine comparison case after checking all conditions')

    except RuntimeError: # message intentionally discarded, see comment at start of AUTO MODE
        # Although the check appears also couple of lines above we need it here again
        # Reason being is that two scenarios with two repos and two machines for instance will get into here
        # We then want to show this fallback
        if run_count == 2:
            ### DUO Case ####
            # In case we only encounter two IDs we can try to short circuit.
            # Before we would fail here. However for two scenarios we can ALWAYS
            # show a comparison case as it is guaranteed that we will encounter only two different cases somewhere.
            return ('IDs', 'id')

        ### TABLE / IDs Case ####
        # If auto mode cannot find a single differing attribute to compare on we fall back to
        # a generic per-run table view. This always works, as every run has a unique id.
        return ('Table', 'simple_table')

def check_run_failed(user, ids):
    query = """
            SELECT
               COUNT(failed)
            FROM runs
            WHERE
                (TRUE = %s OR user_id = ANY(%s::int[]) OR public = TRUE)
                AND id = ANY(%s::uuid[])
                AND failed IS TRUE
            """
    params = (user.is_super_user(), user.visible_users(), ids)
    return DB().fetch_one(query, params=params)[0]

def get_phase_stats(user, ids):
    query = """
            SELECT
                a.phase, a.metric, a.detail_name, a.value, a.type, a.max_value, a.min_value,
                a.sampling_rate_avg, a.sampling_rate_max, a.sampling_rate_95p, a.unit, a.hidden,
                a.run_id
            FROM phase_stats as a
            LEFT JOIN runs as b on b.id = a.run_id

            WHERE
                (TRUE = %s OR b.user_id = ANY(%s::int[]) OR b.public = TRUE)
                AND a.run_id = ANY(%s::uuid[])
            ORDER BY
                b.created_at ASC, -- at least the first sorting key which determinse the order of run_ids must be same order as get_comparison_details so that the order in the comparison bar charts aligns with the comparsion_details array
                a.phase ASC,
                a.id ASC
            """
    params = (user.is_super_user(), user.visible_users(), ids)
    return DB().fetch_all(query, params=params)

# Would be interesting to know if in an application server like gunicor @cache
# Will also work for subsequent requests ...?
# Update: It does, but only for the same worker. We are caching this request anyway now in Redis
'''  Object structure
    comparison_case: str
    statistics: dict
                                        // MEAN of the detailed-metric over all repos -> non-sense
                                        // MEAN of the detailed-metric over all usage_scenarios -> debateable
                                        // MEAN of the detailed-metric per machines  -> interesting
                                        // MEAN of the detailed-metric per commits -> debateable

                                        // Case A: No T-Test necessary, as only repetition. STDDEV only important
                                        // Case B: comparison as T-test betweeen every commit ???
                                        // => Technically possible, but we will most likely only have 1 commit.
                                        // => So maybe only compare last commit against all before?
                                        // => Yes, that sounds best! Still
                                        // Case C_1: comparison as T-test betweeen the two machines
                                        // => Impossible if we have only one sample
                                        // => Problematic if samples are < 20
                                        // Case C_2: comparison as T-test betweeen the two usage scenarios
                                        // => Impossible if we have only one sample
                                        // => Problematic if samples are < 20
                                        // Case C_3: comparison as T-test betweeen the two usage scenarios
                                        // => Impossible if we have only one sample
                                        // => Problematic if samples are < 20
                                        // Case D: comparison as T-test betweeen the two repos
                                        // => Impossible if we have only one sample
                                        // => Problematic if samples are < 20

                                        // although we can have 2 commits on 2 repos, we do not keep
                                        // track of the multiple commits here as key
                                        // currently the system is limited to compare only two runs until we have
                                        // figured out how big our StdDev is and how many runs we can run per day
                                        // at all (and how many repetitions are needed and possbile time-wise)
                                        repo/usage_scenarios/machine/commit/:
                                            mean: // mean per commit/repo etc.
                                            stddev:
                                            ci:
                                            p_value: // newest value vs. the previous values of this key. two-sided prediction-interval t-test (needs 3+ values)
                                            is_significant: // see p_value
                                            values: [] // 1 for stats.html. 1+ for cases
                                            max_values: []


    data: dict -> key: repo/usage_scenarios/machine/commit/branch
        run_1: dict
        run_2: dict
        ...
        run_x : dict  -> key: phase_name
            [BASELINE]: dict
            [INSTALLATION]: dict
            ....
            [PHASE]: dict:
               hidden: bool
               data : dict:
                 metric_name:dict
                    -mean: - // will NOT be implemented. See explanation
                        // mean of the phase for all the metrics and their details
                        // this really only makes sense for all the energy values, and then only for selected ones ...
                        // actually only really helpful if we have multiple metrics that report the same value
                        // this shall NOT be supported
                    // we reserve this level for phase-level data
                    // atm there is only the data key
                    core_energy_powermetrics_component: dict
                    ...
                    ane_energy_powermetrics_component: dict
                        clean_name: str
                        explanation: str
                        source: str
                        ....
                        mean: float
                            // mean of the metric over all details per per repo / usage_scenario etc.
                            // => Interesting for multiple docker containers
                            repo/usage_scenarios/machine/commit/: number
                            repo/usage_scenarios/machine/commit/: number
                            ...
                        stddev: float
                        p-value: float

                        data: dict -> key: detail_name
                            [COMPONENT]: dict
                            [SYSTEM]: dict
                            ...
                            [MACHINE]:
                                    mean: float // mean of the metric for this detail for this phase
                                    stddev: float
                                    ci: float
                                    max: float
                                    values: list // the actual values
            ...
'''
def get_phase_stats_object(phase_stats, case=None, comparison_details=None):

    # Runs are only grouped into comparison keys through comparison_details. A case without them would label per-run
    # data as grouped, and comparison_details without a case would be an unlabeled comparison.
    # RuntimeError and not ValueError, as this is a programming error and the routes turn ValueError into a 422
    if bool(case) != bool(comparison_details):
        raise RuntimeError(f"case and comparison_details must be given together or not at all. Got case {case!r} and {'no ' if not comparison_details else ''}comparison_details")

    phase_stats_object = {
        'comparison_case': case,
        'comparison_details': None,
        'comparison_identifiers': None,
        'data': OrderedDict()
    }

    if comparison_details: # override with parsed data
        phase_stats_object['comparison_details'] = transform_dict_to_list_two_level(comparison_details) # list, becase better parseable in echarts and lower overhead in JSON
        phase_stats_object['comparison_identifiers'] = list(comparison_details.keys())

        # The comparison key of every run is determined only once, in get_comparison_details(). It must not be derived
        # again from the run columns here, as a second derivation can disagree with it and then fails the lookup into
        # comparison_details (e.g. a NULL commit_hash is the key 'None' there, but would be None here)
        key_per_run = {run_id: key for key, runs in comparison_details.items() for run_id in runs}

    seen_phase_stats = set()
    seen_keys = OrderedDict() # used as ordered set

    # Phases are inserted in the order of their first occurrence. A phase that only exists in a later run (e.g. an
    # additional runtime sub phase) would otherwise be appended after [REMOVE] of the earlier runs. So it is inserted
    # right after the phase that precedes it in its own run
    phase_order = []
    last_phase_per_run = {}

    for phase_stat in phase_stats:
        [
            phase, metric_name, detail_name, value, metric_type, max_value, min_value,
            sampling_rate_avg, sampling_rate_max, sampling_rate_95p, unit, hidden,
            run_id
        ] = phase_stat

        run_id = str(run_id)

        # phase_stats has no unique constraint. A second row for the same run, phase, metric and detail would silently
        # overwrite the value in comparison mode, be dropped in single mode and still be merged into max and min
        if (run_id, phase, metric_name, detail_name) in seen_phase_stats:
            raise ValueError(f"Run {run_id} contains duplicate phase stats for {metric_name} [{detail_name}] in phase {phase}. Please rebuild them with tools/phase_stats.py")
        seen_phase_stats.add((run_id, phase, metric_name, detail_name))

        phase = phase.split('_', maxsplit=1)[-1] # remove the 001_ prepended stuff again, which is only for ordering. [-1] keeps the name intact if no prefix is present

        if comparison_details:
            if run_id not in key_per_run: # get_comparison_details() and get_phase_stats() must select the same runs
                raise RuntimeError(f"Run {run_id} has phase stats but is missing in the comparison details")
            key = key_per_run[run_id]
        else:
            key = run_id # Single view: every run is its own key

        seen_keys[key] = None

        if phase not in phase_stats_object['data']:
            phase_stats_object['data'][phase] = OrderedDict({'hidden': hidden, 'data': {}})
            previous_phase = last_phase_per_run.get(run_id)
            phase_order.insert(phase_order.index(previous_phase) + 1 if previous_phase is not None else 0, phase)
        elif not hidden: # a phase is only hidden if it is hidden in all runs
            phase_stats_object['data'][phase]['hidden'] = False
        last_phase_per_run[run_id] = phase

        if metric_name not in phase_stats_object['data'][phase]['data']:
            phase_stats_object['data'][phase]['data'][metric_name] = {
                'type': metric_type,
                'unit': unit,
                #'mean': None, # currently no use for that
                #'stddev': None,  # currently no use for that
                #'ci': None,  # currently no use for that
                #'p_value': None,  # currently no use for that
                #'is_significant': None,  # currently no use for that
                'data': OrderedDict(),
            }
        elif phase_stats_object['data'][phase]['data'][metric_name]['unit'] != unit:
            raise ValueError(f"Metric cannot be compared as units have changed: {unit} vs. {phase_stats_object['data'][phase]['data'][metric_name]['unit']}")
        elif phase_stats_object['data'][phase]['data'][metric_name]['type'] != metric_type:
            # a MEAN and a TOTAL value cannot be compared, even if the unit is the same
            raise ValueError(f"Metric {metric_name} cannot be compared as types have changed: {metric_type} vs. {phase_stats_object['data'][phase]['data'][metric_name]['type']}")


        if detail_name not in phase_stats_object['data'][phase]['data'][metric_name]['data']:
            phase_stats_object['data'][phase]['data'][metric_name]['data'][detail_name] = {
                'name': detail_name,
                # 'mean': None, # mean for a detail over multiple machines / branches makes no sense
                # 'max': max_value, # max for a detail over multiple machines / branches makes no sense
                # 'min': min_value, # min for a detail over multiple machines / branches makes no sense
                # 'stddev': None, # stddev for a detail over multiple machines / branches makes no sense
                # 'ci': None, # since we only compare two keys atm this  could no be calculated.
                'p_value': None, # comparing the means of two machines, branches etc. Both cases must have multiple values for this to get populated
                'is_significant': None, # comparing the means of two machines, branches etc. Both cases must have multiple values for this to get populated
                'data': OrderedDict(),
            }

        detail_data = phase_stats_object['data'][phase]['data'][metric_name]['data'][detail_name]['data']
        if key not in detail_data:
            detail_data[key] = {
                'mean': value, # this is the mean over all repetitions of the detail_name for the key
                'max': max_value,
                'min': min_value,
                'max_mean': value, # will be overwritten in add_phase_stats_statistics() if multiple values exist
                'min_mean': value, # will be overwritten in add_phase_stats_statistics() if multiple values exist
                'stddev': None,
                'sr_avg_avg': sampling_rate_avg,
                'sr_max_max': sampling_rate_max,
                'sr_95p_max': sampling_rate_95p,
                'sr_avg_values': [sampling_rate_avg], # temporary, we will delete this later
                'sr_max_values': [sampling_rate_max], # temporary, we will delete this later
                'sr_95p_values': [sampling_rate_95p], # temporary, we will delete this later
                'ci': None,
                'p_value': None, # newest value vs. the previous values of this key. two-sided prediction-interval t-test (needs 3+ values)
                'is_significant': None, # see p_value
                'values': [value],
            }
            if comparison_details: # create None filled lists in comparison casese so that we can later understand which values are missing when parsing in JS for example
                detail_data[key]['values'] = [None for _ in comparison_details[key]] # Debug: if this line errors it means we have not inserted a new key into comparison_details in get_comparison_details()
                detail_data[key]['sr_avg_values'] = [None for _ in comparison_details[key]]
                detail_data[key]['sr_max_values'] = [None for _ in comparison_details[key]]
                detail_data[key]['sr_95p_values'] = [None for _ in comparison_details[key]]

        # we replace None where we can with actual values
        if comparison_details:
            detail_data[key]['values'][comparison_details[key][run_id]['index']] = value
            detail_data[key]['sr_avg_values'][comparison_details[key][run_id]['index']] = sampling_rate_avg
            detail_data[key]['sr_max_values'][comparison_details[key][run_id]['index']] = sampling_rate_max
            detail_data[key]['sr_95p_values'][comparison_details[key][run_id]['index']] = sampling_rate_95p

        # since we do not save the min/max values we need to to the comparison here in every loop again
        # all other statistics are derived later in add_phase_stats_statistics()
        detail_data[key]['max'] = max((x for x in [max_value, detail_data[key]['max']] if x is not None), default=max_value)
        detail_data[key]['min'] = min((x for x in [min_value, detail_data[key]['min']] if x is not None), default=min_value)

    phase_stats_object['data'] = OrderedDict((phase, phase_stats_object['data'][phase]) for phase in phase_order)

    # Without comparison_details the identifiers are the keys that actually occur in the data. They must never be
    # supplied by the caller, as a caller-supplied identifier that matches no key makes the frontend find no data at all
    if phase_stats_object['comparison_identifiers'] is None:
        phase_stats_object['comparison_identifiers'] = list(seen_keys)

    return phase_stats_object

def transform_dict_to_list_two_level(my_dict):
    my_list = [[] for _ in range(len(my_dict))]
    for index, item in enumerate(my_dict.values()):
        my_list[index] = list(item.values())
    return list(my_list)


'''
    Here we need to traverse the object again and calculate all the averages we need
    This could have also been done while constructing the object through checking when a change
    in phase / detail_name etc. occurs., however this is more efficient
'''
def add_phase_stats_statistics(phase_stats_object):

    for _, phase_data in phase_stats_object['data'].items():
        for _, metric in phase_data['data'].items():
            for _, detail in metric['data'].items():
                for _, key_obj in detail['data'].items():

                    # if a detail has multiple values we calculate a std.dev and test if the newest value is consistent with the previous ones

                    values_none_filtered = [item for item in key_obj['values'] if item is not None]
                    sr_avg_values_none_filtered = [item for item in key_obj['sr_avg_values'] if item is not None]
                    sr_max_values_none_filtered = [item for item in key_obj['sr_max_values'] if item is not None]
                    sr_95p_values_none_filtered = [item for item in key_obj['sr_95p_values'] if item is not None]

                    if len(values_none_filtered) > 1:

                        t_stat = get_t_stat(len(values_none_filtered))

                        # JSON does not recognize the numpy data types. Sometimes int64 is returned
                        key_obj['mean'] = np.mean(values_none_filtered).item()

                        key_obj['stddev'] = np.std(values_none_filtered, ddof=1).item()
                        # We are using now the STDDEV of the sample for two reasons:
                        # It is required by the Blue Angel for Software
                        # We got many debates that in cases where the average is only estimated through measurements and is not absolute
                        # one MUST use the sample STDDEV.
                        # Still one could argue that one does not want to characterize the measured software but rather the measurement setup
                        # it is safer to use the sample STDDEV as it is always higher

                        key_obj['max_mean'] = np.max(values_none_filtered).item()
                        key_obj['min_mean'] = np.min(values_none_filtered).item()

                        if sr_avg_values_none_filtered:
                            key_obj['sr_avg_avg'] = np.mean(sr_avg_values_none_filtered).item()
                        if sr_max_values_none_filtered:
                            key_obj['sr_max_max'] = np.max(sr_max_values_none_filtered).item()
                        if sr_95p_values_none_filtered:
                            key_obj['sr_95p_max'] = np.max(sr_95p_values_none_filtered).item()

                        # rounded because scipy's t.ppf() used in get_t_stat() returns values that
                        # differ in the ~10th significant digit across scipy versions, which broke
                        # exact-equality fixture comparisons in tests on scipy upgrades
                        key_obj['ci'] = round((key_obj['stddev']*t_stat).item(), 2)

                        if len(values_none_filtered) > 2:
                            # Is the newest value (last, as values are ordered by created_at) consistent with the previous ones?
                            # This is a two-sided prediction-interval t-test for a single new observation:
                            #   t = (x_new - mean_prev) / (stddev_prev * sqrt(1 + 1/n_prev)), dof = n_prev - 1
                            # scipy.stats.ttest_1samp(previous, x_new) must NOT be used here: it treats x_new as a known
                            # population mean and uses stddev_prev / sqrt(n_prev), which inflates t by sqrt(n_prev + 1)
                            # and flags ~50% of unchanged runs as significant already for n_prev = 9
                            previous_values = values_none_filtered[:-1]
                            n_prev = len(previous_values)
                            stddev_prev = np.std(previous_values, ddof=1).item()
                            diff = values_none_filtered[-1] - np.mean(previous_values).item()

                            if stddev_prev > 0:
                                t_value = diff / (stddev_prev * math.sqrt(1 + 1/n_prev))
                                p_value = scipy.stats.t.sf(abs(t_value), n_prev - 1).item() * 2
                            elif diff != 0:
                                p_value = 0.0 # previous values have no spread at all, so any deviation is significant
                            else:
                                p_value = None # all values identical: test is undefined

                            if p_value is not None:
                                key_obj['p_value'] = p_value
                                if key_obj['p_value'] > 0.05:
                                    key_obj['is_significant'] = False
                                else:
                                    key_obj['is_significant'] = True

                    # remove temporary keys only needed for mean/max/min calculations
                    del key_obj['sr_avg_values']
                    del key_obj['sr_max_values']
                    del key_obj['sr_95p_values']



    ## builds stats between the keys
    if len(phase_stats_object['comparison_identifiers']) == 2:
        # since we currently allow only two comparisons we hardcode this here
        # this is then needed to rebuild if we would allow more !IMPROVEMENT
        key1 = phase_stats_object['comparison_identifiers'][0]
        key2 = phase_stats_object['comparison_identifiers'][1]

        # we need to traverse only one branch of the tree like structure, as we only need to compare matching metrics
        for _, phase_data in phase_stats_object['data'].items():
            for _, metric in phase_data['data'].items():
                for _, detail in metric['data'].items():
                    if key1 not in detail['data'] or key2 not in detail['data']:
                        continue

                    # Welch-Test because we cannot assume equal variances
                    values_none_filtered_1 = [item for item in detail['data'][key1]['values'] if item is not None]
                    values_none_filtered_2 = [item for item in detail['data'][key2]['values'] if item is not None]

                    if len(values_none_filtered_1) < 2 or len(values_none_filtered_2) < 2:
                        continue # t-test is undefined for a single sample per side and would only return NaN with a warning

                    _, p_value = scipy.stats.ttest_ind(values_none_filtered_1, values_none_filtered_2, equal_var=False)

                    if not np.isnan(p_value):
                        detail['p_value'] = p_value.item()
                        if detail['p_value'] > 0.05:
                            detail['is_significant'] = False
                        else:
                            detail['is_significant'] = True

    return phase_stats_object



@cache
def get_t_stat(length):
    #alpha = .05
    if length <= 1: return None
    dof = length-1
    t_crit = np.abs(scipy.stats.t.ppf((.05)/2,dof)) # for two sided!
    return t_crit/np.sqrt(length)

# since FastAPI deprecates the normal JSONResponse we need to create a custom class to mitigate the deprecation error
# We do not want to move to pydantic as this cannot natively serialize datetime from the DB.
# We would then have to call jsonable_encoder everytime ... this solution here seems cleaner and likely faster
class CustomORJSONResponse(Response):
    media_type = "application/json"

    def render(self, content) -> bytes:
        return orjson.dumps(content) # pylint: disable=no-member

# As the ORJSONResponse renders the object on init we need to keep the original around as otherwise we need to reparse
# it when we use these functions in our code. The header is a copy from starlette/responses.py JSONResponse
class ORJSONResponseObjKeep(CustomORJSONResponse):
    def __init__(
        self,
        content: typing.Any,
        status_code: int = 200,
        headers: typing.Optional[typing.Dict[str, str]] = None,
        media_type: typing.Optional[str] = None,
        background: typing.Optional[BackgroundTask] = None,
    ) -> None:
        self.content = content
        super().__init__(content, status_code, headers, media_type, background)


header_scheme = APIKeyHeader(
    name='X-Authentication',
    scheme_name='Header',
    description='Authentication key',
    auto_error=False
)

def authenticate(authentication_token=Depends(header_scheme), request: Request = None):

    try:
        if not authentication_token or authentication_token.strip() == '': # Note that if no token is supplied this will authenticate as the DEFAULT user, which in FOSS systems has full capabilities
            authentication_token = 'DEFAULT'

        user = User.authenticate(SecureVariable(authentication_token))

        if not user.can_use_route(request.scope["route"].path):
            raise HTTPException(status_code=401, detail=f"Route not allowed for user {user._name}") from UserAuthenticationError

        if not user.has_api_quota(request.scope["route"].path):
            raise HTTPException(status_code=401, detail=f"Quota exceeded for user {user._name}") from UserAuthenticationError

        user.deduct_api_quota(request.scope["route"].path, 1)

    except UserAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from UserAuthenticationError
    return user

def get_connecting_ip(request):
    connecting_ip = request.headers.get("x-forwarded-for")

    if connecting_ip:
        return connecting_ip.split(",")[0]

    return request.client.host

def check_int_field_api(field, name, max_value):
    if not isinstance(field, int):
        raise HTTPException(status_code=422, detail=f'{name} must be integer')

    if field <= 0:
        raise HTTPException(status_code=422, detail=f'{name} must be > 0')

    if field > max_value:
        raise HTTPException(status_code=422, detail=f'{name} must be <= {max_value}')

    return True

def replace_nan_with_zero(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                replace_nan_with_zero(v)
            elif isinstance(v, float) and math.isnan(v):
                obj[k] = 0
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            if isinstance(item, (dict, list)):
                replace_nan_with_zero(item)
            elif isinstance(item, float) and math.isnan(item):
                obj[i] = 0
    return obj

# Refactor have this in the Pydantic model?
# https://github.com/green-coding-solutions/green-metrics-tool/issues/907
def validate_hog_measurement_data(data):
    required_top_level_fields = [
        'coalitions', 'all_tasks', 'elapsed_ns', 'processor', 'thermal_pressure'
    ]
    for field in required_top_level_fields:
        if field not in data:
            raise ValueError(f"Missing required field: {field}")

    # Validate 'coalitions' structure
    if not isinstance(data['coalitions'], list):
        raise ValueError("Expected 'coalitions' to be a list")

    for coalition in data['coalitions']:
        required_coalition_fields = [
            'name', 'tasks', 'energy_impact_per_s', 'cputime_ms_per_s',
            'diskio_bytesread', 'diskio_byteswritten', 'intr_wakeups', 'idle_wakeups'
        ]
        for field in required_coalition_fields:
            if field not in coalition:
                raise ValueError(f"Missing required coalition field: {field}")
            if field == 'tasks' and not isinstance(coalition['tasks'], list):
                raise ValueError(f"Expected 'tasks' to be a list in coalition: {coalition['name']}")

    # Validate 'all_tasks' structure
    if 'energy_impact_per_s' not in data['all_tasks']:
        raise ValueError("Missing 'energy_impact_per_s' in 'all_tasks'")

    # Validate 'processor' structure based on the processor type
    processor_fields = data['processor'].keys()
    if 'ane_energy' in processor_fields:
        required_processor_fields = ['combined_power', 'cpu_energy', 'gpu_energy', 'ane_energy']
    elif 'package_joules' in processor_fields:
        required_processor_fields = ['package_joules', 'cpu_joules', 'igpu_watts']
    else:
        raise ValueError("Unknown processor type")

    for field in required_processor_fields:
        if field not in processor_fields:
            raise ValueError(f"Missing required processor field: {field}")

    # All checks passed
    return True
