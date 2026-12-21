from contextlib import nullcontext as does_not_raise

import io
import json
import pytest
import re
import os
import platform
import stat
import subprocess
import sys
import yaml

from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import MagicMock

from lib.encryption import ENCRYPTED_VALUE_PREFIX, decrypt_data, encrypt_data
from lib.log_types import LogType
from lib.scenario_runner import ScenarioRunner
from lib.secure_variable import SecureVariable, SecureVariableEncoder
from lib.global_config import GlobalConfig
from lib.db import DB
from lib import utils
from lib.system_checks import ConfigurationCheckError
from lib import container_compatibility
from lib.utils import container_name
from tests import test_functions as Tests

GMT_DIR = Path(__file__).parent.parent.as_posix()

### Tests for the runner options/flags

## --uri URI
#   The URI to get the usage_scenario.yml from. Can be either a local directory starting with
#     / or a remote git repository starting with http(s)://
def test_uri_local_dir():

    tmp_folder = Tests.get_tmp_folder().resolve()
    tmp_folder.mkdir(exist_ok=True)

    run_name = 'test_' + utils.randomword(12)
    filename = 'tests/data/stress-application/usage_scenario.yml'
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--name', run_name, '--uri', GMT_DIR,'--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
        '--filename', filename,
        '--dev-no-system-checks', '--dev-no-sleeps', '--dev-cache-build', '--dev-no-metrics', '--dev-no-phase-stats', '--dev-no-container-dependency-collection',
        '--skip-download-dependencies'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    filename_in_db = utils.get_run_data(run_name)['filename']
    assert filename_in_db == filename, Tests.assertion_info(f"filename: {filename}", filename_in_db)
    uri_in_db = utils.get_run_data(run_name)['uri']
    expected_uri = str(Path(GMT_DIR).resolve(strict=True))
    assert uri_in_db == expected_uri, Tests.assertion_info(f"uri: {expected_uri}", uri_in_db)
    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

    # also check that the tmp folder was deleted locally
    assert tmp_folder.exists(), '/tmp/green-metrics-tool was deleted after run, which should not happen without --file-cleanup set'

@pytest.mark.parametrize('uri', [
    pytest.param(f"{GMT_DIR}/", id='trailing-slash'),
    pytest.param(f"{GMT_DIR}/././", id='dot-segments'),
    pytest.param(f"{Path(GMT_DIR).parent.as_posix()}/./{Path(GMT_DIR).name}", id='inner-dot-segment'),
    pytest.param(f"{GMT_DIR}//", id='double-slash'),
])
def test_uri_local_dir_is_stored_normalized(uri):
    # all of these point to the same folder and must end up as the same uri in the DB
    runner = ScenarioRunner(uri=uri, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_save=False)

    # initialize_run is the step that writes the runs row, so no full runner.run() is needed
    with Tests.RunUntilManager(runner) as context:
        context.run_until('initialize_run')

    uri_in_db = DB().fetch_one('SELECT uri FROM runs WHERE id = %s', params=(runner._run_id,))[0]
    expected_uri = str(Path(GMT_DIR).resolve(strict=True))
    assert uri_in_db == expected_uri, Tests.assertion_info(f"uri: {expected_uri}", uri_in_db)

def test_uri_local_dir_missing():
    runner = ScenarioRunner(uri='/tmp/missing', uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(FileNotFoundError) as e:
        runner.run()


    expected_exception = f"[Errno 2] No such file or directory: '{os.path.realpath('/tmp/missing')}'"

    assert expected_exception == str(e.value),\
        Tests.assertion_info(f"Exception: {expected_exception}", str(e.value))

# Malformed data in one provider must not keep the other providers from being stopped and imported
def test_stop_metric_providers_continues_on_malformed_data():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    broken_provider = MagicMock()
    broken_provider.get_stderr.return_value = ''
    broken_provider.stop_profiling.side_effect = RuntimeError('Killed the process')
    broken_provider.read_metrics.side_effect = ValueError('contained NA values')

    working_provider = MagicMock()
    working_provider.get_stderr.return_value = ''
    working_provider.read_metrics.return_value = [] # no sub metrics

    runner._ScenarioRunner__metric_providers.extend([broken_provider, working_provider])

    with pytest.raises(RuntimeError) as e:
        runner._stop_metric_providers()

    assert 'Killed the process' in str(e.value)
    assert 'contained NA values' in str(e.value)
    working_provider.stop_profiling.assert_called_once()
    working_provider.read_metrics.assert_called_once()

def test_git_environment_without_ssh_private_key():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=['check_steal_time'])
    runner._create_folders()

    env = runner._get_git_environment()

    assert env['GIT_TERMINAL_PROMPT'] == '0'
    assert 'GIT_SSH_COMMAND' not in env

def test_git_environment_with_ssh_private_key():
    key = '-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n'
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', ssh_private_key=SecureVariable(key), dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=['check_steal_time'])
    runner._create_folders()

    env = runner._get_git_environment()

    assert env['GIT_TERMINAL_PROMPT'] == '0'
    assert 'GIT_SSH_COMMAND' in env
    assert 'IdentitiesOnly=yes' in env['GIT_SSH_COMMAND']
    assert 'StrictHostKeyChecking=accept-new' in env['GIT_SSH_COMMAND']
    assert runner._ssh_private_key_file.read_text(encoding='utf-8') == key
    assert stat.S_IMODE(runner._ssh_private_key_file.stat().st_mode) == 0o600

def test_git_environment_with_secure_variable_ssh_private_key():
    key = '-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n'
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', ssh_private_key=SecureVariable(key), dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=['check_steal_time'])
    runner._create_folders()

    env = runner._get_git_environment()

    assert isinstance(runner._ssh_private_key, SecureVariable)
    assert 'GIT_SSH_COMMAND' in env
    assert runner._ssh_private_key_file.read_text(encoding='utf-8') == key

def test_runner_arguments_obfuscate_ssh_private_key():
    key = '-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n'
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', ssh_private_key=SecureVariable(key), dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=['check_steal_time'])

    runner_arguments = json.dumps(runner._arguments, cls=SecureVariableEncoder)
    assert key not in runner_arguments

def test_non_git_root_supplied():
    runner = ScenarioRunner(uri=f"{GMT_DIR}/tests/data/usage_scenarios/", uri_type='folder', filename='invalid_image.yml', dev_no_system_checks=True, dev_cache_build=False, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(Exception) as e:
        runner.run()

    assert f"Supplied folder through --uri is not the root of the git repository. Please only supply the root folder and then the target directory through --filename. Real repo root is {GMT_DIR}" == str(e.value)

def test_uri_github_repo_and_using_default_filename():

    # we use this test also to test file cleanup ... not best practice, but it saves some test time
    tmp_folder = Tests.get_tmp_folder().resolve()
    tmp_folder.mkdir(exist_ok=True)

    uri = 'https://github.com/green-coding-solutions/pytest-dummy-repo'
    default_filename = 'usage_scenario.yml'
    run_name = 'test_' + utils.randomword(12)
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--name', run_name, '--uri', uri ,'--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
        '--dev-no-system-checks', '--dev-no-sleeps', '--dev-cache-build', '--dev-no-metrics', '--dev-no-phase-stats', '--dev-no-container-dependency-collection',
        '--skip-download-dependencies',
         '--file-cleanup'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    assert ps.returncode == 0
    filename_in_db = utils.get_run_data(run_name)['filename']
    assert filename_in_db == default_filename, Tests.assertion_info(f"filename: {default_filename}", filename_in_db)
    uri_in_db = utils.get_run_data(run_name)['uri']
    assert uri_in_db == uri, Tests.assertion_info(f"uri: {uri}", uri_in_db)
    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

    # also check that the tmp folder was emptied locally
    assert tmp_folder.exists() and not any(tmp_folder.iterdir()), '/tmp/green-metrics-tool was not emptied after run although --file-cleanup was set'
    assert Tests.repo_tmp_folder_emptied(), 'repo/ and relations/ in /var/tmp/green-metrics-tool were not emptied after run although --file-cleanup was set'

## --branch BRANCH
#    Optionally specify the git branch when targeting a git repository
def test_uri_local_branch():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', branch='test-branch', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(RuntimeError) as e:
        runner.run()
    expected_exception = 'Specified --branch but using local URI. Did you mean to specify a github url?'
    assert str(e.value) == expected_exception, \
        Tests.assertion_info(f"Exception: {expected_exception}", str(e.value))

    # basic positive case, branch prepped ahead of time
    # this branch has a different usage_scenario file name - basic_stress
    # that makes sure that it really is pulling a different branch
def test_uri_github_repo_branch():
    uri = 'https://github.com/green-coding-solutions/pytest-dummy-repo'
    run_name = 'test_' + utils.randomword(12)
    branch = 'test-branch'
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--name', run_name, '--uri', uri ,
        '--branch', branch , '--filename', 'basic_stress.yml',
        '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
        '--dev-no-system-checks', '--dev-no-sleeps', '--dev-cache-build', '--dev-no-metrics', '--dev-no-phase-stats', '--dev-no-container-dependency-collection',
        '--skip-download-dependencies'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    branch_in_db = utils.get_run_data(run_name)['branch']
    assert branch_in_db == 'test-branch', Tests.assertion_info(f"branch: {branch}", branch_in_db)
    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

    # should throw error, assert vs error
    # give incorrect branch name
    ## Is the expected_exception OK or should it have a more graceful error?
    ## ATM this is just the default console error of a failed git command
def test_uri_github_repo_branch_missing():
    runner = ScenarioRunner(uri='https://github.com/green-coding-solutions/pytest-dummy-repo', uri_type='URL', branch='missing-branch', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with pytest.raises(subprocess.CalledProcessError) as e:
        runner.run()
    # Compare structured fields, not str(e.value): CalledProcessError.__str__ formatting differs between Python versions
    expected_cmd = ['git', 'clone', '--depth', '1', '-b', 'missing-branch', '--single-branch', '--recurse-submodules', '--shallow-submodules', 'https://github.com/green-coding-solutions/pytest-dummy-repo', os.path.realpath(runner._repo_folder)]
    assert e.value.cmd == expected_cmd, \
        Tests.assertion_info(f"cmd: {expected_cmd}", e.value.cmd)
    assert e.value.returncode == 128, \
        Tests.assertion_info('returncode: 128', e.value.returncode)

def test_uri_github_repo_commit_hash_checkout():
    commit_hash = 'b60dd7b9c0d533d0c7fbb1afcfe9fccf13d457bf'
    expected_message = "Remove legacy 'type' field from ubuntu-stress service"
    runner = ScenarioRunner(
        uri='https://github.com/green-coding-solutions/pytest-dummy-repo',
        uri_type='URL',
        branch='main',
        commit_hash=commit_hash,
        filename='usage_scenario.yml',
        dev_no_save=True,
        dev_no_container_dependency_collection=True,
        skip_download_dependencies=True,
        dev_no_metrics=True,
        dev_no_system_checks=True,
    )

    with Tests.RunUntilManager(runner) as context:
        context.run_until('import_metric_providers')

        checked_out_commit_hash = subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'],
            cwd=runner._repo_folder,
            encoding='UTF-8',
            errors='replace',
        ).strip()
        commit_message = subprocess.check_output(
            ['git', 'log', '-1', '--pretty=%s'],
            cwd=runner._repo_folder,
            encoding='UTF-8',
            errors='replace',
        ).strip()

        assert checked_out_commit_hash == commit_hash, Tests.assertion_info(f"commit_hash: {commit_hash}", checked_out_commit_hash)
        assert commit_message == expected_message, Tests.assertion_info(f"commit_message: {expected_message}", commit_message)


def test_relations_checkout_specific_commit_hash():
    relation_commit_hash = 'b8c6c7575e493c9808ceeea2a5e7311c61b16419'
    expected_message = 'Added WOL script'
    relation_key = 'helpers'
    runner = ScenarioRunner(
        uri=GMT_DIR,
        uri_type='folder',
        filename='tests/data/usage_scenarios/relations_checkout_test.yml',
        dev_no_save=True,
        dev_no_container_dependency_collection=True,
        skip_download_dependencies=True,
        dev_no_system_checks=True,
        dev_no_metrics=True,
    )

    with Tests.RunUntilManager(runner) as context:
        context.run_until('import_metric_providers')

        relation_path = runner._relations_folder.joinpath(relation_key)

        checked_out_commit_hash = subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'],
            cwd=relation_path,
            encoding='UTF-8',
            errors='replace',
        ).strip()
        commit_message = subprocess.check_output(
            ['git', 'log', '-1', '--pretty=%s'],
            cwd=relation_path,
            encoding='UTF-8',
            errors='replace',
        ).strip()

        assert checked_out_commit_hash == relation_commit_hash, Tests.assertion_info(f"commit_hash: {relation_commit_hash}", checked_out_commit_hash)
        assert commit_message == expected_message, Tests.assertion_info(f"commit_message: {expected_message}", commit_message)

def test_relations_checkout_redacts_credentials_in_db():
    run_name = 'test_' + utils.randomword(12)
    relation_key = 'helpers'
    real_repo_url = 'https://github.com/green-coding-solutions/gmt-helpers'

    runner = ScenarioRunner(
        name=run_name,
        uri=GMT_DIR,
        uri_type='folder',
        filename='tests/data/usage_scenarios/relations_checkout_credentials_test.yml',
        dev_cache_repos=True,
        dev_no_container_dependency_collection=True,
        skip_download_dependencies=True,
        dev_no_sleeps=True,
        dev_no_system_checks=True,
    )
    runner._create_folders()

    relation_path = runner._relations_folder.joinpath(relation_key)
    # Pre-seed the relation folder with a real, credential-free clone so --dev-cache-repos skips
    # the actual git clone below. The fake credentials in the fixture's relation URL are therefore
    # never used for a real network/auth call - only their redaction on DB storage is under test.
    if not (relation_path.exists() and any(relation_path.iterdir())):
        subprocess.run(
            ['git', 'clone', '--depth', '1', real_repo_url, relation_path.as_posix()],
            check=True,
            capture_output=True,
            encoding='UTF-8',
            errors='replace',
        )

    with Tests.RunUntilManager(runner) as context:
        context.run_until('initialize_run')

    run_data = utils.get_run_data(run_name)
    assert run_data is not None, Tests.assertion_info('a runs row', 'none found')

    relation_data = run_data['relations'][relation_key]
    assert 'admin' not in relation_data['url']
    assert 's3cr3t' not in relation_data['url']
    assert '*****GMT-REDACTED*****' in relation_data['url']
    assert relation_data['commit_hash'] == 'b8c6c7575e493c9808ceeea2a5e7311c61b16419'

    usage_scenario_data = str(run_data['usage_scenario'])
    assert 'admin' not in usage_scenario_data
    assert 's3cr3t' not in usage_scenario_data
    assert '*****GMT-REDACTED*****' in usage_scenario_data


# #   --name NAME
# #    A name which will be stored to the database to discern this run from others
def test_name_is_in_db():
    run_name = 'test_' + utils.randomword(12)
    subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--name', run_name, '--uri', GMT_DIR,
        '--filename', 'tests/data/stress-application/usage_scenario.yml',
        '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
        '--dev-no-system-checks', '--dev-no-metrics', '--dev-no-phase-stats', '--dev-no-sleeps', '--dev-cache-build', '--dev-no-container-dependency-collection',
        '--skip-download-dependencies'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )
    name_in_db = utils.get_run_data(run_name)['name']
    assert name_in_db == run_name, Tests.assertion_info(f"name: {run_name}", name_in_db)

# --filename FILENAME
#    An optional alternative filename if you do not want to use "usage_scenario.yml"
#    Multiple filenames, wildcards and relative paths are supported
#    File should contain resource limits, bc they are auto-filled otherwise

    # basic positive case
def test_different_filename():
    run_name = 'test_' + utils.randomword(12)
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--name', run_name, '--uri', GMT_DIR, '--filename', 'tests/data/usage_scenarios/basic_stress_with_limits.yml', '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
        '--dev-no-system-checks', '--dev-no-sleeps', '--dev-cache-build', '--dev-no-metrics', '--dev-no-phase-stats', '--dev-no-container-dependency-collection',
        '--skip-download-dependencies'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    with open(f'{GMT_DIR}/tests/data/usage_scenarios/basic_stress_with_limits.yml', 'r', encoding='utf-8') as f:
        usage_scenario_contents = yaml.safe_load(f)
    usage_scenario_in_db = utils.get_run_data(run_name)['usage_scenario']
    assert usage_scenario_in_db == usage_scenario_contents, \
        Tests.assertion_info(usage_scenario_contents, usage_scenario_in_db)
    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

    # if file does not exist ...
def test_runner_filename_pattern_no_match_error():
    """Test that runner fails gracefully when filename pattern matches no files"""
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--uri', GMT_DIR,
         '--filename', 'tests/data/usage_scenarios/nonexistent_*.yml',
         '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
         '--dev-no-system-checks', '--dev-cache-build', '--dev-no-sleeps', '--dev-no-save', '--dev-no-container-dependency-collection',
         '--skip-download-dependencies'],
        check=False,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    assert ps.returncode == 1, "Runner should fail when no files match pattern"
    assert 'No valid files found for --filename pattern' in ps.stderr

    # if file does not exist and ScenarioRunner is called directly
def test_different_filename_missing():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='I_do_not_exist.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(FileNotFoundError) as e:
        runner.run()

    # we cannot use == here as file paths will differ throughout systems
    expected_exception = f"I_do_not_exist.yml in {GMT_DIR} not found"
    assert expected_exception == str(e.value)

def test_runner_with_glob_pattern_filename():
    """Test that runner works with glob pattern filenames like folder/*.yml"""
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--uri', GMT_DIR,
         '--filename', 'tests/data/usage_scenarios/runner_filename/basic*.yml',
         '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
         '--dev-no-system-checks', '--dev-cache-build', '--dev-no-sleeps', '--dev-no-save', '--dev-no-container-dependency-collection',
         '--skip-download-dependencies', '--dev-no-metrics'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    assert ps.returncode == 0
    assert 'Running:  tests/data/usage_scenarios/runner_filename/basic_stress_1.yml' in ps.stdout
    assert 'Running:  tests/data/usage_scenarios/runner_filename/basic_stress_2.yml' in ps.stdout
    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

def test_runner_filename_relative_to_local_uri():
    """Test that runner works with filename relative to a local URI directory"""
    # Note: The provided folder is not the root of a git repository. Normally that would fail, however we use the `--dev-no-save` flag so this check is skipped.
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--uri', f'{GMT_DIR}/tests/data',
         '--filename', 'usage_scenarios/runner_filename/basic_stress_1.yml',
         '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
         '--dev-no-system-checks', '--dev-cache-build', '--dev-no-sleeps', '--dev-no-save', '--dev-no-container-dependency-collection',
         '--skip-download-dependencies', '--dev-no-metrics'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    assert ps.returncode == 0
    assert 'Running:  usage_scenarios/runner_filename/basic_stress_1.yml' in ps.stdout
    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

## --iterations ITERATIONS
#    Optionally specify the number of iterations the files should be executed
def test_runner_with_iterations_and_save_to_database():
    """Test that local URI with iterations works when results are stored to database"""
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--uri', GMT_DIR,
         '--filename', 'tests/data/usage_scenarios/basic_stress.yml',
         '--iterations', '2',
         '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
         '--dev-no-system-checks', '--dev-cache-build', '--dev-no-sleeps', '--dev-no-metrics', '--dev-no-phase-stats', '--dev-no-container-dependency-collection',
         '--skip-download-dependencies'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    assert ps.returncode == 0
    assert ps.stdout.count('Running:  tests/data/usage_scenarios/basic_stress.yml') == 2
    assert ps.stdout.count('Multiple runs were executed in one GMT process') == 2, Tests.assertion_info('memory warning for every run', ps.stdout)
    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

def test_runner_with_iterations_and_multiple_files():
    """Test that runner processes files in correct order with --iterations and allows duplicates"""
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--uri', GMT_DIR,
         '--filename', 'tests/data/usage_scenarios/runner_filename/basic_stress_1.yml',
         '--filename', 'tests/data/usage_scenarios/runner_filename/basic_stress_2.yml',
         '--filename', 'tests/data/usage_scenarios/runner_filename/basic_stress_1.yml',
         '--iterations', '2',
         '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
         '--dev-no-system-checks', '--dev-cache-build', '--dev-no-sleeps', '--dev-no-save', '--dev-no-container-dependency-collection',
         '--skip-download-dependencies', '--dev-no-metrics',
         ],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    assert ps.returncode == 0
    # Should see basic_stress_1.yml processed 4 times (2 duplicates * 2 iterations)
    # and basic_stress_2.yml processed 2 times (1 instance * 2 iterations)
    assert ps.stdout.count('Running:  tests/data/usage_scenarios/runner_filename/basic_stress_1.yml') == 4
    assert ps.stdout.count('Running:  tests/data/usage_scenarios/runner_filename/basic_stress_2.yml') == 2
    assert ps.stdout.count('Multiple runs were executed in one GMT process') == 6, Tests.assertion_info('memory warning for every run', ps.stdout)
    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

## --file-cleanup
#   Check that default is to leave the files
def test_no_file_cleanup():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_metrics=True)
    runner.run()

    assert runner._tmp_folder.exists(), \
        Tests.assertion_info('tmp directory exists', runner._tmp_folder.exists())

#   Check that the temp dir is deleted when using --file-cleanup
#   This option exists only in CLI mode
def test_file_cleanup():
    subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--uri', GMT_DIR, '--filename', 'tests/data/usage_scenarios/basic_stress.yml',
         '--file-cleanup', '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
         '--dev-no-system-checks', '--dev-no-sleeps', '--dev-cache-build', '--dev-no-save', '--dev-no-container-dependency-collection',
         '--skip-download-dependencies', '--dev-no-metrics'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )
    tmp_folder = Tests.get_tmp_folder()
    assert tmp_folder.exists() and not any(tmp_folder.iterdir()), \
        Tests.assertion_info('tmp directory emptied', f"exists={tmp_folder.exists()}, contents={list(tmp_folder.iterdir()) if tmp_folder.exists() else None}")
    assert Tests.repo_tmp_folder_emptied(), \
        Tests.assertion_info('repo/ and relations/ emptied', list(Tests.get_repo_tmp_folder().rglob('*')))

## Location of the repository checkout
#   Repositories must not be checked out to /tmp, as it is typically a tmpfs and they would be kept in RAM for the whole run
def test_repo_checkouts_not_in_tmp():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_save=True, dev_no_system_checks=True, skip_download_dependencies=True)
    runner._create_folders()

    assert runner._metrics_folder.parent == Tests.get_tmp_folder()
    assert runner._build_dir.parent == Tests.get_tmp_folder()
    assert runner._repo_folder == Tests.get_repo_tmp_folder().joinpath('repo')
    assert runner._relations_folder == Tests.get_repo_tmp_folder().joinpath('relations')
    assert runner._repo_folder.is_dir() and runner._relations_folder.is_dir()

#   repo/ and the checkouts in relations/ are bind mount sources and must only be emptied, never deleted, so their inodes stay stable
#   for the virtiofs cache of Docker Desktop on macOS. For local folder runs the folder of the user must never be touched
def test_empty_repo_and_relations_folder_keeps_inodes_and_user_folder(tmp_path):
    user_folder = tmp_path / 'user-repo'
    user_folder.mkdir()
    user_folder.joinpath('usage_scenario.yml').write_text('must survive', encoding='utf-8')

    runner = ScenarioRunner(uri=str(user_folder), uri_type='folder', filename='usage_scenario.yml', dev_no_save=True, dev_no_system_checks=True, skip_download_dependencies=True)
    runner._create_folders()
    repo_folder = Tests.get_repo_tmp_folder().joinpath('repo')
    relation_folder = Tests.get_repo_tmp_folder().joinpath('relations', 'helpers')
    relation_folder.mkdir(exist_ok=True) # may be left by an earlier run, as it is only emptied
    inodes = (repo_folder.stat().st_ino, relation_folder.stat().st_ino)
    repo_folder.joinpath('subdir').mkdir()
    repo_folder.joinpath('subdir', 'file').write_text('x', encoding='utf-8')
    relation_folder.joinpath('subdir').mkdir()
    relation_folder.joinpath('subdir', 'file').write_text('x', encoding='utf-8')

    runner._repo_folder = user_folder # what _checkout_repository() does for local folder runs
    runner._empty_repo_folder()
    runner._empty_relations_folder()

    assert Tests.repo_tmp_folder_emptied(), Tests.assertion_info('repo/ and relations/ emptied', list(Tests.get_repo_tmp_folder().rglob('*')))
    assert (repo_folder.stat().st_ino, relation_folder.stat().st_ino) == inodes, 'repo/ or relations/helpers/ were deleted instead of emptied'
    assert user_folder.joinpath('usage_scenario.yml').exists(), 'folder of the user was touched'

#   A normal run must re-clone relations into their existing folders instead of deleting and re-creating them
def test_relations_emptied_in_place_before_checkout(tmp_path):
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_save=True, dev_no_system_checks=True, skip_download_dependencies=True)
    runner._create_folders()
    relation_folder = runner._relations_folder.joinpath('helpers')
    relation_folder.mkdir(exist_ok=True)
    relation_folder.joinpath('stale').write_text('x', encoding='utf-8')
    stray_file = runner._relations_folder.joinpath('stray-file')
    stray_file.write_text('x', encoding='utf-8')
    symlink_target = tmp_path / 'symlink-target'
    symlink_target.mkdir()
    symlink_target.joinpath('must-survive').write_text('x', encoding='utf-8')
    planted_symlink = runner._relations_folder.joinpath('planted')
    planted_symlink.symlink_to(symlink_target)
    inode = relation_folder.stat().st_ino

    runner._empty_relations_folder()

    assert relation_folder.is_dir() and not any(relation_folder.iterdir()), Tests.assertion_info('relation emptied', list(relation_folder.iterdir()))
    assert relation_folder.stat().st_ino == inode, 'relation folder was deleted instead of emptied'
    assert not stray_file.exists(), 'files directly in relations/ must be removed'
    assert not planted_symlink.is_symlink(), 'symlinks in relations/ must be removed'
    assert symlink_target.joinpath('must-survive').exists(), 'the target of a symlink in relations/ must never be emptied'

#   The tmp folders hold secrets and the checked out code. They must not be usable if pre-planted as symlink
def test_tmp_folder_symlink_refused(tmp_path):
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_save=True, dev_no_system_checks=True, skip_download_dependencies=True)
    planted = tmp_path / 'planted-symlink'
    planted.symlink_to(tmp_path)

    with pytest.raises(RuntimeError) as e:
        runner._check_private_folder(planted)
    assert 'is a symlink or not a directory' in str(e.value)

    # lib/job/run.py relies on this to skip emptying folders that run() never created
    with pytest.raises(OSError):
        runner._check_private_folder(tmp_path / 'missing')

## --skip-unsafe and --allow-unsafe
#pylint: disable=unused-variable
def test_skip_and_allow_unsafe_both_true():

    with pytest.raises(ValueError) as e:
        ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='basic_stress.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_save=True, skip_unsafe=True, allow_unsafe=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    expected_exception = 'Cannot specify both --skip-unsafe and --allow-unsafe'
    assert str(e.value) == expected_exception, Tests.assertion_info('', str(e.value))

@pytest.mark.parametrize('prune_option', ['docker_prune', 'full_docker_prune'])
def test_docker_prune_is_not_allowed_in_test_runs(prune_option):
    with pytest.raises(ValueError, match='Docker pruning must be disabled during test runs'):
        ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='basic_stress.yml', **{prune_option: True})

def test_debug(monkeypatch):
    monkeypatch.setattr('sys.stdin', io.StringIO('Enter'))
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--uri', GMT_DIR, '--filename', 'tests/data/usage_scenarios/basic_stress.yml',
         '--debug',
         '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml", '--dev-no-system-checks',
          '--dev-no-sleeps', '--dev-cache-build', '--dev-no-save', '--dev-no-container-dependency-collection',
          '--skip-download-dependencies', '--dev-no-metrics'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )
    expected_output = 'Initial load complete. Waiting to start metric providers'
    assert expected_output in ps.stdout, \
        Tests.assertion_info(expected_output, 'no/different output')

## --skip-systems-check
test_data = [
   (True, f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml", does_not_raise()),
   (False, f"{os.path.dirname(os.path.realpath(__file__))}/test-config-extra-network-and-duplicate-psu-providers.yml", pytest.raises(ConfigurationCheckError)),
]
@pytest.mark.parametrize("dev_no_system_checks,config_file,expectation", test_data)
def test_check_system(dev_no_system_checks, config_file, expectation):

    GlobalConfig().override_config(config_location=config_file)
    runner = ScenarioRunner(uri=GMT_DIR, uri_type="folder", dev_no_system_checks=dev_no_system_checks, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with expectation:
        runner._check_system('start')

## Variables
def test_check_broken_variable_format():

    with pytest.raises(ValueError) as e:
        ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, usage_scenario_variables={'Wrong': "1"}, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    assert str(e.value) == 'Usage Scenario variable (Wrong) has invalid name. Format must be __GMT_VAR_[\\w]+__ - Example: __GMT_VAR_EXAMPLE__'

def test_check_variable_no_replacement_found():

    with pytest.raises(ValueError) as e:
        runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, usage_scenario_variables={'__GMT_VAR_VALID__': "1"}, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
        runner.run()

    assert "Usage Scenario Variable" in str(e.value)
    assert "__GMT_VAR_VALID__" in str(e.value)

def test_usage_scenario_variable_leftover():

    with pytest.raises(ValueError) as e:
        runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress_with_variables.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
        runner.run()

    assert "Unreplaced leftover variables are still in usage_scenario:" in str(e.value)
    assert "_GMT_VAR_COMMAND__" in str(e.value)

def test_usage_scenario_variable_replacement_done_correctly():

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress_with_variables.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, usage_scenario_variables={'__GMT_VAR_COMMAND__': "stress-ng"}, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')

    assert runner._usage_scenario_original['flow'][0]['commands'][0]['command'] == 'stress-ng -c 1 -t 1 -q'

@pytest.mark.parametrize('value', [
    'First line\n  second line: indented # not a comment\n\nlast line',
    '''This is a "string for ' me to know.''',
    "it's $HOME `id` $(id) \\ ; | & *",
    '"starts with a quote',
    "key: value # comment",
    '- not a list item',
    '123',
    'yes',
    '',
    'contains __GMT_VAR_TEXT__ and __GMT_VAR_NOT_GIVEN__ itself',
])
def test_usage_scenario_variable_value_reaches_shell_unchanged(value):

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress_with_variable_in_env.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, usage_scenario_variables={'__GMT_VAR_TEXT__': value}, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        command = runner._usage_scenario_original['flow'][0]['commands'][0]['command']
        output = subprocess.check_output(['docker', 'exec', container_name('test-container'), 'sh', '-c', command], encoding='UTF-8')

    # the value is put into the parsed yml as is: no YAML breakage, no type conversion and no second replacement ...
    assert runner._usage_scenario_original['services']['test-container']['environment']['MY_TEXT'] == value

    # ... and used as "$MY_TEXT" the shell gets back exactly the original value as one argument, newlines included
    assert output == value

def test_usage_scenario_variable_removed_quote_modifier():

    with pytest.raises(ValueError) as e:
        runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress_with_removed_quote_modifier.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, usage_scenario_variables={'__GMT_VAR_TEXT__': 'text'}, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
        runner.run()

    assert "The |quote modifier is not supported anymore: ['__GMT_VAR_TEXT__|quote']" in str(e.value)

def test_usage_scenario_secret_variable_replaced_but_never_stored_in_plaintext():

    secret_value = 'my-super-secret-password'

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress_with_secret_variables.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, usage_scenario_variables={'__GMT_VAR_SECRET_PASSWORD__': secret_value}, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    # the storable form the runner keeps around must be encrypted, but still resolve to the real value
    encrypted_value = runner._usage_scenario_variables['__GMT_VAR_SECRET_PASSWORD__']
    assert encrypted_value.startswith(ENCRYPTED_VALUE_PREFIX)
    assert decrypt_data(encrypted_value) == secret_value
    assert secret_value not in json.dumps(runner._arguments, cls=SecureVariableEncoder)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')

    # the real value is what the measurement actually runs with ...
    assert runner._usage_scenario_original['services']['test-container']['environment']['MY_SECRET'] == secret_value

    # ... but what we persisted for that very run carries the encrypted variable and a redacted scenario
    usage_scenario, usage_scenario_variables, runner_arguments = DB().fetch_one(
        'SELECT usage_scenario, usage_scenario_variables, runner_arguments FROM runs WHERE id = %s', params=(runner._run_id,))

    assert usage_scenario_variables['__GMT_VAR_SECRET_PASSWORD__'] == encrypted_value
    assert usage_scenario['services']['test-container']['environment']['MY_SECRET'] == utils.REDACTED
    assert secret_value not in json.dumps(usage_scenario)
    assert secret_value not in json.dumps(runner_arguments)

def test_usage_scenario_secret_variable_is_redacted_from_stored_containers():

    secret_value = 'my-super-secret-password'

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/volume_with_secret_variable.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True, usage_scenario_variables={'__GMT_VAR_SECRET_PASSWORD__': secret_value})

    with Tests.RunUntilManager(runner) as context:
        context.run_until('check_process_returncodes')

        # docker must still get the real value
        targets = [mount['target'] for mount in runner._ScenarioRunner__service_mounts['test-container']]
        assert f"/tmp/{secret_value}" in targets, targets

    containers = DB().fetch_one('SELECT containers FROM runs WHERE id = %s', params=(runner._run_id,))[0]

    assert secret_value not in json.dumps(containers)
    targets = [mount['target'] for container in containers.values() for mount in container['mounts']]
    assert f"/tmp/{utils.REDACTED}" in targets, targets

def test_usage_scenario_secret_variable_accepts_already_encrypted_value():

    secret_value = 'my-super-secret-password'

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress_with_secret_variables.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, usage_scenario_variables={'__GMT_VAR_SECRET_PASSWORD__': encrypt_data(secret_value)}, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')

    assert runner._usage_scenario_original['services']['test-container']['environment']['MY_SECRET'] == secret_value

def test_usage_scenario_secret_variable_is_redacted_from_run_logs():

    secret_value = 'my-super-secret-password'

    # instantiating the runner registers the secret, so anything it logs afterwards gets scrubbed
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress_with_secret_variables.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, usage_scenario_variables={'__GMT_VAR_SECRET_PASSWORD__': secret_value}, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    runner._add_to_current_run_log(
        container_name='test-container',
        log_type=LogType.CONTAINER_EXECUTION,
        log_id=1,
        cmd=['echo', secret_value],
        phase='[RUNTIME]',
        stdout=secret_value,
        stderr=f"could not authenticate with {secret_value}",
    )

    logged = json.dumps(runner._ScenarioRunner__current_run_logs)
    assert secret_value not in logged
    assert logged.count(utils.REDACTED) == 3

def test_usage_scenario_multiline_secret_variable_is_redacted_when_docker_run_fails():
    # str(CalledProcessError) repr()-escapes the argv, which turns the newline into \n. If the argv was only
    # filtered after formatting, the escaped secret would not match anymore and end up in the exception log
    secret_value = 'first-line-secret\nsecond-line-secret'

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/invalid_container_name_with_secret_variable.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, usage_scenario_variables={'__GMT_VAR_SECRET_PASSWORD__': secret_value}, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(subprocess.CalledProcessError) as e:
        runner.run()

    assert e.value.returncode == 125, Tests.assertion_info('returncode: 125', e.value.returncode)
    assert f"MY_SECRET={utils.REDACTED}" in e.value.cmd, Tests.assertion_info('redacted env in cmd', e.value.cmd)
    assert 'line-secret' not in str(e.value), Tests.assertion_info('no secret in str(exc)', str(e.value))

    logs = DB().fetch_one('SELECT logs FROM runs WHERE id = %s', params=(runner._run_id,))[0]
    assert 'line-secret' not in json.dumps(logs), Tests.assertion_info('no secret in run logs', logs)
    assert 'line-secret' not in out.getvalue() + err.getvalue()

## Check if metrics provider are already running
# Starts real metric providers with dev_no_system_checks=False, so it must never overlap with any
# other test that also starts real metric providers - see the comment on pytestmark in
# tests/smoke_test.py for why xdist_group is what actually prevents that under -n.
@pytest.mark.xdist_group(name="real-metric-providers")
def test_reporters_still_running():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=False, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    runner2 = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=False, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)


    with Tests.RunUntilManager(runner) as context:

        context.run_until('setup_services')

        with Tests.RunUntilManager(runner2) as context2:

            with pytest.raises(Exception) as e:
                context2.run_until('import_metric_providers')

            expected_error = r'\[ERROR\] Another instance of the \w+ metrics provider is already running on the system!\nPlease close it before running the Green Metrics Tool.'
            assert re.match(expected_error, str(e.value)), Tests.assertion_info(expected_error, str(e.value))

## Using template
# run-template.sh website ... --quick sets --dev-no-system-checks but NOT --dev-no-metrics, so real
# metric-provider processes are actually spawned - must never overlap with another test doing the
# same. See the comment on pytestmark in tests/smoke_test.py for why xdist_group is what actually
# prevents that under -n.
@pytest.mark.xdist_group(name="real-metric-providers")
def test_template_website():
    ps = subprocess.run(
        ['bash', os.path.normpath(f"{GMT_DIR}/run-template.sh"), 'website', 'https://www.google.de', '--quick', '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml"],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    assert ps.returncode == 0
    assert 'MEASUREMENT SUCCESSFULLY COMPLETED' in ps.stdout
    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

## --optimizations
# Optimizations are opt-in. Reporters need real metrics and a saved run, so real metric-provider
# processes are spawned and these tests must not overlap with others doing the same.
def _run_cli_for_optimizations(run_name, extra_args):
    return subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--name', run_name, '--uri', GMT_DIR, '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
        '--filename', 'tests/data/usage_scenarios/basic_stress.yml',
        '--dev-no-system-checks', '--dev-no-sleeps', '--dev-cache-build', '--dev-no-container-dependency-collection',
        '--skip-download-dependencies'] + extra_args,
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

@pytest.mark.xdist_group(name="real-metric-providers")
def test_optimizations_flag_runs_reporters():
    run_name = 'test_' + utils.randomword(12)
    ps = _run_cli_for_optimizations(run_name, ['--optimizations'])

    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)
    assert 'Running optimization reporters' in ps.stdout, Tests.assertion_info('Running optimization reporters', ps.stdout)

    run_id = utils.get_run_data(run_name)['id']
    assert utils.get_run_data(run_name)['runner_arguments']['optimizations'] is True

    labels = [row[0] for row in DB().fetch_all('SELECT label FROM optimizations WHERE run_id = %s', params=(run_id, ))]
    assert 'message_optimization' in labels, Tests.assertion_info('message_optimization in optimizations', labels)

@pytest.mark.xdist_group(name="real-metric-providers")
def test_optimizations_off_by_default():
    run_name = 'test_' + utils.randomword(12)
    ps = _run_cli_for_optimizations(run_name, [])

    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)
    assert 'optimization reporters' not in ps.stdout, Tests.assertion_info('no optimization reporters', ps.stdout)

    run_id = utils.get_run_data(run_name)['id']
    assert utils.get_run_data(run_name)['runner_arguments']['optimizations'] is False

    count = DB().fetch_one('SELECT COUNT(*) FROM optimizations WHERE run_id = %s', params=(run_id, ))[0]
    assert count == 0, Tests.assertion_info('0 optimizations', count)

## --user-id
def test_runner_can_use_different_user():
    USER_ID = 758932
    Tests.insert_user(USER_ID, "My bad password")
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, user_id=USER_ID, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')

    assert runner._user_id == USER_ID

@pytest.fixture
def delete_and_create_temp_file():
    file_path = f"{GMT_DIR}/THIS_IS_A_TEST_FILE_FROM_A_UNIT_TESTS_DELETE_ME"

    with open(file_path, "w", encoding='utf-8') as f:
        f.write("Hello, world!")

    yield

    os.unlink(file_path)

def test_runner_dirty_dir(delete_and_create_temp_file): #pylint: disable=unused-argument, redefined-outer-name

    out = io.StringIO()
    err = io.StringIO()

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=False, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with redirect_stdout(out), redirect_stderr(err), Tests.RunUntilManager(runner) as context:
        context.run_until('import_metric_providers')

    assert 'The GMT directory contains untracked or changed files - These changes will not be stored and it will be hard to understand possible changes when comparing the measurements later. We recommend only running on a clean dir' in out.getvalue()

def test_runner_run_invalidated():

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    run_id = runner.run()

    query = """
            SELECT message
            FROM warnings
            WHERE run_id = %s
            ORDER BY created_at DESC
            """
    data = DB().fetch_all(query, (run_id,))

    messages = [d[0] for d in data]

    assert 'Development switches (--dev-*) were active for this run. This will likely produce skewed measurement data and should only be used in local development.' in messages

    if platform.system() == 'Darwin':
        assert 'Measurements are not reliable as they are done on a Mac in a virtualized docker environment with high overhead and low reproducability.' in messages


## Docker pull logic tests
def test_docker_pull_multiarch_image_succeeds():
    """Test successful Docker pull with multi-architecture image"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_pull_multiarch_image.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')

    assert runner._usage_scenario_original['services']['test_service']['image'] == 'alpine:3.22.1'

@pytest.mark.skipif(platform.machine() != 'x86_64', reason="Test requires amd64/x86_64 architecture")
def test_docker_pull_arm64_image_on_amd64_host_fails():
    """Test Docker pull fails when trying to use ARM64 image on AMD64 host"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_pull_arm64_image.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    assert "Architecture incompatibility detected" in str(e.value)
    assert "not available for host architecture" in str(e.value)
    assert "amd64" in str(e.value)

@pytest.mark.skipif(platform.machine() != 'aarch64', reason="Test requires arm64/aarch64 architecture")
def test_docker_pull_amd64_image_on_arm64_host_fails():
    """Test Docker pull fails when trying to use AMD64 image on ARM64 host"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_pull_amd64_image.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    assert "Architecture incompatibility detected" in str(e.value)
    assert "not available for host architecture" in str(e.value)
    assert "arm64" in str(e.value)

def test_docker_pull_nonexistent_image_non_interactive_fails():
    """Test Docker pull fails due to nonexistent image in non-interactive mode"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_pull_nonexistent.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    with pytest.raises(subprocess.CalledProcessError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    assert "Docker pull failed. Is your image name correct and are you connected to the internet" in str(e.value)
    assert "NONEXISTENT_IMAGE" in str(e.value)


def test_docker_pull_private_image_without_credentials_fails():
    """False-negative control: a private image must be unreachable when no docker credentials are configured."""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_pull_private_image.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    with pytest.raises(subprocess.CalledProcessError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    assert "Docker pull failed. Is your image name correct and are you connected to the internet" in str(e.value)
    assert "greencoding/simple-test" in str(e.value)


def test_docker_pull_private_image_with_credentials_succeeds():
    """Pulling a private Docker Hub image must succeed when docker credentials are stored on the runner."""

    if not os.getenv('GMT_TESTING_DOCKER_USER') or not os.getenv('GMT_TESTING_DOCKER_PAT'):
        raise RuntimeError('To run this test you need to set ENV vars GMT_TESTING_DOCKER_USER and GMT_TESTING_DOCKER_PAT - Can be ignored if you are submitting a PR as external developer as only the repo owners know these credentials.')

    runner = ScenarioRunner(
        uri=GMT_DIR,
        uri_type='folder',
        filename='tests/data/usage_scenarios/docker_pull_private_image.yml',
        dev_no_container_dependency_collection=True,
        skip_download_dependencies=True,
        dev_no_system_checks=True,
        dev_no_metrics=True,
        dev_no_sleeps=True,
        dev_no_save=True,
        docker_credentials=[{
            'registry': 'https://index.docker.io/v1/',
            'username': os.getenv('GMT_TESTING_DOCKER_USER'),
            'password': SecureVariable(os.getenv('GMT_TESTING_DOCKER_PAT')),
        }],
    )
    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err), Tests.RunUntilManager(runner) as context:
        context.run_until('collect_image_sizes')

    assert 'Pulling greencoding/simple-test' in out.getvalue() # step in question
    assert 'Collecting image sizes' in out.getvalue() # step after




## Docker run architecture mismatch tests
def can_emulate_amd64_images():
    """Check if this host can run AMD64 Docker images via emulation."""
    return container_compatibility.get_platform_compatibility_status('linux/amd64') == container_compatibility.CompatibilityStatus.EMULATED

def can_emulate_arm64_images():
    """Check if this host can run ARM64 Docker images via emulation."""
    return container_compatibility.get_platform_compatibility_status('linux/arm64') == container_compatibility.CompatibilityStatus.EMULATED

def _print_architecture_debug_info(target_platform):
    print("\n=== DEBUG: CI Environment Detected ===")

    # Debug: Docker buildx inspect
    try:
        result = subprocess.run(['docker', 'buildx', 'inspect', '--bootstrap'],
                              capture_output=True, text=True, timeout=30, check=False)
        print(f"DEBUG: docker buildx inspect --bootstrap (exit code: {result.returncode}):")
        print(f"STDOUT:\n{result.stdout}")
        if result.stderr:
            print(f"STDERR:\n{result.stderr}")
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError) as e:
        print(f"DEBUG: Failed to run docker buildx inspect: {e}")

    # Debug: QEMU emulation check
    qemu_binary = 'qemu-aarch64' if 'arm64' in target_platform else 'qemu-x86_64'
    try:
        result = subprocess.run(['cat', f'/proc/sys/fs/binfmt_misc/{qemu_binary}'],
                              capture_output=True, text=True, timeout=10, check=False)
        if result.returncode == 0:
            print(f"DEBUG: QEMU {target_platform.split('/')[-1].upper()} emulation available")
            print(f"DEBUG: {qemu_binary} config:\n{result.stdout}")
        else:
            print(f"DEBUG: No QEMU {target_platform.split('/')[-1].upper()} emulation")
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError) as e:
        print(f"DEBUG: No QEMU {target_platform.split('/')[-1].upper()} emulation (error: {e})")

    # Debug: Docker version and info
    try:
        result = subprocess.run(['docker', 'version'], capture_output=True, text=True, timeout=15, check=False)
        print(f"DEBUG: docker version (exit code: {result.returncode}):")
        print(f"STDOUT:\n{result.stdout}")
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError) as e:
        print(f"DEBUG: Failed to get docker version: {e}")

    # Debug: Platform architecture info
    print(f"DEBUG: Platform machine: {platform.machine()}")
    print(f"DEBUG: Platform processor: {platform.processor()}")
    print(f"DEBUG: Platform architecture: {platform.architecture()}")

    # Debug: Container compatibility status (with cache verification)
    try:
        # First check with potentially cached data
        status = container_compatibility.get_platform_compatibility_status(target_platform)
        platform_info = container_compatibility.get_platform_compatibility_status()
        print(f"DEBUG: {target_platform} compatibility status (cached): {status}")
        print(f"DEBUG: Native platform (cached): {platform_info.get('native_platform', 'unknown')}")
        print(f"DEBUG: Emulated platforms (cached): {platform_info.get('emulated_platforms', [])}")

        # Clear cache and check again to ensure data is current
        container_compatibility._clear_platform_cache()
        status_fresh = container_compatibility.get_platform_compatibility_status(target_platform)
        platform_info_fresh = container_compatibility.get_platform_compatibility_status()
        print(f"DEBUG: {target_platform} compatibility status (fresh): {status_fresh}")
        print(f"DEBUG: Native platform (fresh): {platform_info_fresh.get('native_platform', 'unknown')}")
        print(f"DEBUG: Emulated platforms (fresh): {platform_info_fresh.get('emulated_platforms', [])}")

        # Check if cache results differ from fresh results
        if status != status_fresh:
            print(f"DEBUG: WARNING - Cached {target_platform} status differs from fresh: {status} vs {status_fresh}")
        if platform_info.get('native_platform') != platform_info_fresh.get('native_platform'):
            print("DEBUG: WARNING - Cached native platform differs from fresh")
    except (AttributeError, KeyError, TypeError) as e:
        print(f"DEBUG: Failed to get platform compatibility: {e}")

    print("=== END DEBUG INFO ===\n")


@pytest.mark.skipif(platform.machine() != 'x86_64', reason="Test requires amd64/x86_64 architecture")
@pytest.mark.skipif(can_emulate_arm64_images(), reason="Test is only valid when arm64 can't be emulated")
def test_docker_run_multi_arch_image_with_arm64_digest_on_amd64_host_fails():
    """Test Docker run fails immediately when trying to run ARM64 image on AMD64 host without emulation"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_run_multiarch_image_arm64_digest.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    # Add debug outputs in CI pipeline to investigate https://github.com/green-coding-solutions/green-metrics-tool/issues/1360
    if os.getenv('GITHUB_ACTIONS'):
        _print_architecture_debug_info('linux/arm64')

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    error_msg = str(e.value)
    assert "cannot run due to architecture incompatibility" in error_msg
    assert "arm64" in error_msg and "amd64" in error_msg
    assert "emulation is not available" in error_msg

@pytest.mark.skipif(platform.machine() != 'aarch64', reason="Test requires arm64/aarch64 architecture")
@pytest.mark.skipif(can_emulate_amd64_images(), reason="Test is only valid when amd64 can't be emulated")
def test_docker_run_multi_arch_image_with_amd64_digest_on_arm64_host_fails():
    """Test Docker run fails immediately when trying to run amd64 image on arm64 host without emulation"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_run_multiarch_image_amd64_digest.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    # Add debug outputs in CI pipeline to investigate https://github.com/green-coding-solutions/green-metrics-tool/issues/1360
    if os.getenv('GITHUB_ACTIONS'):
        _print_architecture_debug_info('linux/amd64')

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    error_msg = str(e.value)
    assert "cannot run due to architecture incompatibility" in error_msg
    assert "amd64" in error_msg and "arm64" in error_msg
    assert "emulation is not available" in error_msg

@pytest.mark.skipif(platform.machine() != 'x86_64', reason="Test requires amd64/x86_64 architecture")
@pytest.mark.skipif(not can_emulate_arm64_images(), reason="Test requires Docker with emulation support for arm64 images")
def test_docker_runs_arm64_image_with_emulation_on_amd64_host():
    """Test Docker successfully runs ARM64 images on AMD64 host using emulation and generates warning"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_run_multiarch_image_arm64_digest.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        # Test should complete successfully without raising exceptions AND generate emulation warning
        warnings = runner._ScenarioRunner__warnings
        assert any("will run with architecture emulation" in warning for warning in warnings), f"Expected architecture emulation warning not found in: {warnings}"
        emulation_warnings = [w for w in warnings if "emulation" in w.lower()]
        assert len(emulation_warnings) > 0, f"No emulation warnings found in: {warnings}"
        assert any("arm64" in warning and "amd64" in warning for warning in emulation_warnings), f"Warning should mention both architectures: {emulation_warnings}"

@pytest.mark.skipif(platform.machine() != 'aarch64', reason="Test requires arm64/aarch64 architecture")
@pytest.mark.skipif(not can_emulate_amd64_images(), reason="Test requires Docker with emulation support for amd64 images")
def test_docker_runs_amd64_image_with_emulation_on_arm64_host():
    """Test Docker successfully runs AMD64 images on ARM64 host using emulation and generates warning"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_run_multiarch_image_amd64_digest.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        # Test should complete successfully without raising exceptions AND generate emulation warning
        warnings = runner._ScenarioRunner__warnings
        assert any("will run with architecture emulation" in warning for warning in warnings), f"Expected architecture emulation warning not found in: {warnings}"
        emulation_warnings = [w for w in warnings if "emulation" in w.lower()]
        assert len(emulation_warnings) > 0, f"No emulation warnings found in: {warnings}"
        assert any("amd64" in warning and "arm64" in warning for warning in emulation_warnings), f"Warning should mention both architectures: {emulation_warnings}"

## Container running verification
def test_container_running_verification_after_boot_phase():
    """Test that container verification catches containers that exit during boot phase"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', dev_no_container_dependency_collection=True, skip_download_dependencies=True, filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_save=True, dev_no_metrics=True)

    with pytest.raises(MemoryError) as e:
        with Tests.RunUntilManager(runner) as context:
            for step in context.run_steps():
                if step == 'setup_services':
                    # Simulate container failure by stopping it manually
                    subprocess.run(['docker', 'stop', container_name('test-container')], check=False)

    assert str(e.value).startswith(f"Container '{container_name('test-container')}' failed during [BOOT] with exit code 137. This is likely due to an Out-of-Memory Error or because the runtime force-stopped the container. Please check if you can instruct the startup process to use less memory or higher resource limits on the container or if you are accessing security kernel features in your container. The set memory for the container is exposed in the ENV var: GMT_CONTAINER_MEMORY_LIMIT")

def test_container_running_verification_after_runtime_phase():
    """Test that container verification catches containers that exit during runtime phase"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', dev_no_container_dependency_collection=True, skip_download_dependencies=True, filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_save=True, dev_no_metrics=True)

    with pytest.raises(MemoryError) as e:
        with Tests.RunUntilManager(runner) as context:
            for step in context.run_steps():
                if step == 'runtime_complete':
                    # Simulate container failure by stopping it manually
                    subprocess.run(['docker', 'stop', container_name('test-container')], check=False)

    assert str(e.value).startswith(f"Container '{container_name('test-container')}' failed during [RUNTIME] with exit code 137. This is likely due to an Out-of-Memory Error or because the runtime force-stopped the container. Please check if you can instruct the startup process to use less memory or higher resource limits on the container or if you are accessing security kernel features in your container. The set memory for the container is exposed in the ENV var: GMT_CONTAINER_MEMORY_LIMIT")


    ## rethink this one
def wip_test_verbose_provider_boot():
    run_name = 'test_' + utils.randomword(12)
    ps = subprocess.run(
        [sys.executable, f'{GMT_DIR}/runner.py', '--name', run_name, '--uri', GMT_DIR,
         '--verbose-provider-boot', '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
         '--filename', 'tests/data/stress-application/usage_scenario.yml',
         '--dev-no-sleeps', '--dev-cache-build', '--dev-no-metrics', '--dev-no-phase-stats', '--dev-no-container-dependency-collection',
         '--skip-download-dependencies', '--dev-no-system-checks', 'check_steal_time'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )
    run_id = utils.get_run_data(run_name)['id']
    query = """
            SELECT
                time, note
            FROM
                notes
            WHERE
                run_id = %s
                AND note LIKE %s
            ORDER BY
                time
            """

    # providers are not started at the same time, but with 2 second delay
    # there is a note added when it starts "Booting {metric_provider}"
    # can check for this note in the DB and the notes are about 2s apart
    notes = DB().fetch_all(query, (run_id,'Booting%',))
    metric_providers = utils.get_metric_providers(GlobalConfig().config).keys()

    #for each metric provider, assert there is an an entry in notes
    for metric_provider in metric_providers:
        assert any(metric_provider in note for _, note in notes), \
            Tests.assertion_info(f"note: 'Booting {metric_provider}'", f"notes: {notes}")

    #check that each timestamp in notes roughly 10 seconds apart
    for i in range(len(notes)-1):
        diff = (notes[i+1][0] - notes[i][0])/1000000
        assert 9.9 <= diff <= 10.1, \
            Tests.assertion_info('10s apart', f"time difference of notes: {diff}s")

## Logging
def test_logs_structure():
    """Test that logs stored in database are structured in JSON format with proper metadata"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/capture_logs.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_save=False)

    run_id = runner.run()

    logs_result = DB().fetch_one("SELECT logs FROM runs WHERE id = %s", params=(run_id,))
    assert logs_result is not None, "Should have logs stored in database"
    assert logs_result[0] is not None, "Logs field should not be null"

    logs = logs_result[0]

    assert isinstance(logs, dict), "Logs should be in dictionary format"
    assert container_name('test-container') in logs, "Should have logs for test-container"

    container_logs = logs[container_name('test-container')]
    assert isinstance(container_logs, list), "Container logs should be a list"
    assert len(container_logs) == 3, f"Should have exactly 3 log entries (container stdout, setup stdout, flow stdout+stderr), found {len(container_logs)}"

    # First check the structure
    for log_entry in container_logs:
        assert isinstance(log_entry, dict), "Each log entry should be a dictionary"
        assert "type" in log_entry, "Log entry should have 'type' field"
        assert "id" in log_entry, "Log entry should have 'id' field"
        assert "cmd" in log_entry, "Log entry should have 'cmd' field"
        assert "phase" in log_entry, "Log entry should have 'phase' field"

        # Check that type is a valid LogType value
        assert log_entry["type"] in [lt.value for lt in LogType], f"Invalid log type: {log_entry['type']}"

        # If it's a flow command, it should have a flow field
        if log_entry["type"] == LogType.FLOW_COMMAND.value:
            assert "flow" in log_entry, "Flow commands should have 'flow' field"

        # Should have either stdout or stderr (or both)
        assert "stdout" in log_entry or "stderr" in log_entry, "Log entry should have stdout or stderr"

        # Should not have both empty - if both are present, at least one should have content
        if "stdout" in log_entry and "stderr" in log_entry:
            assert log_entry["stdout"].strip() or log_entry["stderr"].strip(), "At least one of stdout/stderr should have non-empty content"
        elif "stdout" in log_entry:
            assert log_entry["stdout"].strip(), "stdout should have non-empty content"
        elif "stderr" in log_entry:
            assert log_entry["stderr"].strip(), "stderr should have non-empty content"

    # Now check for specific expected log content
    found_flow_stdout = False
    found_flow_stderr = False
    found_setup_command = False
    found_container_execution = False

    for log_entry in container_logs:
        # Flow command logs
        if "stdout" in log_entry and "Test log message from flow" in log_entry["stdout"]:
            found_flow_stdout = True
            assert log_entry["type"] == LogType.FLOW_COMMAND.value, "Should be a flow command"
            assert log_entry["phase"] == "[RUNTIME]", "Should be in RUNTIME phase"
            assert log_entry["cmd"].startswith("docker exec"), "Flow commands should start with 'docker exec'"
            assert log_entry["flow"] == "Flow Name", "Should have flow name"
        if "stderr" in log_entry and "Test error message from flow" in log_entry["stderr"]:
            found_flow_stderr = True

        # Setup command logs
        if "stdout" in log_entry and "Test log from setup-commands" in log_entry["stdout"]:
            found_setup_command = True
            assert log_entry["type"] == LogType.SETUP_COMMAND.value, "Should be a setup command"
            assert log_entry["phase"] == "[BOOT]", "Should be in BOOT phase"
            assert log_entry["cmd"].startswith("docker exec"), "Setup commands should start with 'docker exec'"

        # Container execution logs
        if "stdout" in log_entry and "Test log from container" in log_entry["stdout"]:
            found_container_execution = True
            assert log_entry["type"] == LogType.CONTAINER_EXECUTION.value, "Should be container execution"
            assert log_entry["phase"] == "[MULTIPLE]", "Container logs should be collected over multiple phases"
            assert log_entry["cmd"].startswith("docker run"), "Container execution should start with 'docker run'"

    assert found_flow_stdout, "Should find the test flow stdout message"
    assert found_flow_stderr, "Should find the test flow stderr message"
    assert found_setup_command, "Should find the setup command log"
    assert found_container_execution, "Should find the container execution log"

def test_logs_null_byte_handling():
    """Test that null bytes in logs are automatically cleaned and don't cause database errors"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/capture_logs_with_null_bytes.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_save=False)

    # This should not raise any database errors despite null bytes in the scenario
    run_id = runner.run()

    # Verify logs were saved successfully
    logs_result = DB().fetch_one("SELECT logs FROM runs WHERE id = %s", params=(run_id,))
    assert logs_result is not None and logs_result[0] is not None, "Logs should be saved to database"

    # Verify no null bytes remain in stored logs
    logs = logs_result[0]
    container_logs = logs[container_name('test-container')]

    for log_entry in container_logs:
        for key, value in log_entry.items():
            if key in ('stdout', 'stderr'):
                assert '\x00' not in value, f"Null bytes should be automatically cleaned: {repr(value)}"

def test_checkout_failure_redacts_credentials_in_run_logs():
    """A failed git clone/checkout stringifies CalledProcessError with the full argv (including
    any credentialed URI), and that string is what run()'s exception handler feeds into
    _add_to_current_run_log() as stderr. Verify the credentials are redacted before the entry
    is persisted to runs.logs."""
    run_name = 'test_' + utils.randomword(12)
    credentialed_url = 'https://admin:s3cr3t@github.com/green-coding-solutions/this-repo-definitely-does-not-exist-ab12cd34'

    runner = ScenarioRunner(
        name=run_name,
        uri=GMT_DIR,
        uri_type='folder',
        filename='tests/data/usage_scenarios/basic_stress.yml',
        dev_no_container_dependency_collection=True,
        skip_download_dependencies=True,
        dev_no_system_checks=True,
        dev_cache_build=True,
        dev_no_sleeps=True,
        dev_no_metrics=True,
        dev_no_phase_stats=True,
        dev_no_save=False,
    )

    with Tests.RunUntilManager(runner) as context:
        context.run_until('initialize_run')

    assert runner._run_id is not None, 'run must be initialized in DB for this test to be meaningful'

    # Reproduce exactly what a failed _checkout_repository()/_checkout_relations() produces:
    # a subprocess.CalledProcessError whose str() embeds the full argv, credentials included.
    try:
        subprocess.run(
            ['git', 'clone', '--depth', '1', '--single-branch', credentialed_url, '/tmp/this-should-not-be-created'],
            check=True,
            capture_output=True,
            encoding='UTF-8',
            errors='replace',
            env=runner._get_git_environment(),
        )
        assert False, 'expected clone of a non-existent repository to fail'
    except subprocess.CalledProcessError as exc:
        # sanity check that the raw exception does in fact carry the credentials
        assert 'admin' in str(exc) and 's3cr3t' in str(exc), Tests.assertion_info('credentials in str(exc)', str(exc))

        runner._add_to_current_run_log(
            container_name='[SYSTEM]',
            log_type=LogType.EXCEPTION,
            log_id=id(exc),
            cmd='run_scenario',
            phase='[RUNTIME]',
            stderr=f"{str(exc)}\n\n{exc.stderr}",
            stdout=exc.stdout,
            exception_class=exc.__class__.__name__,
        )

    runner._save_run_logs()

    logs = DB().fetch_one('SELECT logs FROM runs WHERE id = %s', params=(runner._run_id,))[0]
    entry = logs['[SYSTEM]'][0]

    assert 'admin' not in entry['cmd']
    assert 'admin' not in entry['stderr']
    assert 's3cr3t' not in entry['cmd']
    assert 's3cr3t' not in entry['stderr']
    assert '*****GMT-REDACTED*****' in entry['stderr']

def test_logs_invalid_character_handling():
    """Test that invalid UTF-8 character in logs are automatically replaced"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/capture_logs_with_invalid_character.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_save=False)

    # This should not raise any database errors despite invalid characters in the scenario
    run_id = runner.run()

    # Verify logs were saved successfully
    logs_result = DB().fetch_one("SELECT logs FROM runs WHERE id = %s", params=(run_id,))
    assert logs_result is not None and logs_result[0] is not None, "Logs should be saved to database"

    # Verify no invalid characters remain in stored logs
    logs = logs_result[0]
    container_logs = logs[container_name('test-container')]

    for log_entry in container_logs:
        for key, value in log_entry.items():
            if key in ('stdout', 'stderr'):
                assert '\xff' not in value, f"Invalid character should be automatically cleaned: {repr(value)}"

def test_all_run_logs_comprehensive():
    """Comprehensive test of _get_all_run_logs() method covering single runs, iterations, and different files"""

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/capture_logs.yml', dev_no_container_dependency_collection=True, skip_download_dependencies=True, dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_save=True, dev_no_metrics=True)

    # Test 1: Single run - basic structure
    runner.run()
    logs = runner._get_all_run_logs()

    assert isinstance(logs, list), "Logs should be a list"
    assert len(logs) == 1, "Should have one run entry after first run"

    run_entry = logs[0]
    assert isinstance(run_entry, dict), "Run entry should be a dictionary"
    assert "iteration" in run_entry, "Run entry should have 'iteration' field"
    assert "filename" in run_entry, "Run entry should have 'filename' field"
    assert "containers" in run_entry, "Run entry should have 'containers' field"

    assert run_entry["iteration"] == 1, "First run should be iteration 1"
    assert run_entry["filename"] == 'tests/data/usage_scenarios/capture_logs.yml', "Filename should match"
    assert isinstance(run_entry["containers"], dict), "Containers should be a dictionary"

    # Test container logs structure
    containers = run_entry["containers"]
    assert container_name('test-container') in containers, "Should have logs for test-container"
    container_logs = containers[container_name('test-container')]
    assert isinstance(container_logs, list), "Container logs should be a list"
    assert len(container_logs) > 0, "Should have at least one log entry"

    for log_entry in container_logs:
        assert isinstance(log_entry, dict), "Each log entry should be a dictionary"
        assert "type" in log_entry, "Log entry should have 'type' field"
        assert "stdout" in log_entry or "stderr" in log_entry, "Log entry should have stdout or stderr"

    # Test 2: Multiple iterations of same file
    runner.run()  # Second run of same file
    logs = runner._get_all_run_logs()

    assert len(logs) == 2, "Should have two run entries after second run"

    run1, run2 = logs[0], logs[1]
    assert run1["iteration"] == 1, "First run should be iteration 1"
    assert run2["iteration"] == 2, "Second run should be iteration 2"
    assert run1["filename"] == run2["filename"], "Both runs should have same filename"
    assert container_name('test-container') in run1["containers"], "First run should have container logs"
    assert container_name('test-container') in run2["containers"], "Second run should have container logs"

    # Test 3: Different filename (reset iteration count)
    runner.set_filename('tests/data/usage_scenarios/basic_stress.yml')
    runner.run()  # Third run with different file
    logs = runner._get_all_run_logs()

    assert len(logs) == 3, "Should have three run entries after third run"

    run3 = logs[2]
    assert run3["iteration"] == 1, "First run of different file should be iteration 1"
    assert run3["filename"] == 'tests/data/usage_scenarios/basic_stress.yml', "Third run should have different filename"
    assert isinstance(run3["containers"], dict), "Third run should have containers dict"

def test_print_logs_integration():
    """Integration test for --print-logs CLI flag with iterations"""
    ps = subprocess.run(
        ['python3', f'{GMT_DIR}/runner.py', '--uri', GMT_DIR,
         '--filename', 'tests/data/usage_scenarios/capture_logs.yml',
         '--iterations', '2', '--print-logs',
         '--config-override', f"{os.path.dirname(os.path.realpath(__file__))}/test-config.yml",
         '--dev-no-system-checks', '--dev-cache-build', '--dev-no-sleeps', '--dev-no-save', '--dev-no-container-dependency-collection',
         '--skip-download-dependencies', '--dev-no-metrics'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )

    assert ps.returncode == 0
    print(ps.stdout)

    assert "Container logs:" in ps.stdout
    container_logs_pos = ps.stdout.find("Container logs:")
    assert container_logs_pos != -1

    container_logs_section = ps.stdout[container_logs_pos:]

    assert "test-container" in container_logs_section

    test_log_count = container_logs_section.count("Test log message from flow")
    test_error_count = container_logs_section.count("Test error message from flow")

    assert test_log_count >= 1, f"Expected at least 1 'Test log message from flow' entry, found {test_log_count}"
    assert test_error_count >= 1, f"Expected at least 1 'Test error message from flow' entry, found {test_error_count}"

    test_log_pos = container_logs_section.find("Test log message from flow")
    test_error_pos = container_logs_section.find("Test error message from flow")

    assert test_log_pos != -1
    assert test_error_pos != -1
    assert test_log_pos < test_error_pos

    assert ps.stderr == '', Tests.assertion_info('no errors', ps.stderr)

## automatic database reconnection
# This restarts the actual shared Postgres container to simulate an outage. Unlike the
# 'real-metric-providers' xdist_group tests (which only need to avoid overlapping *each other*),
# restarting shared infra breaks the live DB connection of literally any other test running
# concurrently on any other worker - and there's no xdist_group/collection-order trick that can
# guarantee no other worker is mid-query at that exact moment (pytest-xdist has no session-wide
# barrier primitive). So this is excluded from -n runs entirely and must be run in its own
# separate, non-parallel invocation (tests/run-tests.sh does this via 'pytest -m serial').
@pytest.mark.serial
@pytest.mark.skipif(bool(os.environ.get('PYTEST_XDIST_WORKER')), reason="restarts shared Postgres - run this outside of -n/xdist, on its own")
def test_database_reconnection_during_run():
    """Verify GMT runner handles database reconnection during execution

    This test simulates a database outage scenario:
    1. A first succesful database query occurs at step 'initialize_run'
    2. After this step, a database restart is triggered to simulate an outage
    3. The next database query occurs at step 'check_process_returncodes' (storing the containers after [BOOT]):
       Initially it fails due to the outage, but the retry mechanism should recover it
    """

    out = io.StringIO()
    err = io.StringIO()
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            for pause_point in context.run_steps(stop_at='check_process_returncodes'):
                if pause_point == 'initialize_run':
                    # Simulate short db outage
                    result = subprocess.run(['docker', 'restart', '-t', '0', 'test-green-coding-postgres-container'],
                                            check=True, capture_output=True)

    assert ('Database connection error' in out.getvalue() and 'Retrying in' in out.getvalue()), \
        "No database retry messages found - test may not have properly simulated database outage"

## Host execution
#   Flows with `container: null` run their commands directly on the host. This is
#   security sensitive and therefore gated behind the 'host' orchestrator capability
#   of the user. The DEFAULT user (id 1) has it enabled for local usage.
def test_host_execution_denied_without_host_capability():
    Tests.insert_user(762, 'no-host-capability-user')
    DB().query("UPDATE users SET capabilities = capabilities #- '{measurement,orchestrators,host}' WHERE id = 762")

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/host_execution.yml', user_id=762, dev_no_system_checks=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(PermissionError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('import_metric_providers')

    assert 'host execution is not permitted' in str(e.value), \
        Tests.assertion_info('host execution is not permitted', str(e.value))

def test_host_execution_allowed_runs_on_host():
    out = io.StringIO()
    err = io.StringIO()

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/host_execution.yml', dev_no_system_checks=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    assert 'will execute directly on the host system' in out.getvalue()
    assert out.getvalue().count('command on [HOST]') == 2, \
        Tests.assertion_info('2x command on [HOST]', out.getvalue().count('command on [HOST]'))

def test_host_execution_mixed_container_and_host_flow():
    out = io.StringIO()
    err = io.StringIO()

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/host_execution_mixed.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    assert 'command on test-container' in out.getvalue()
    assert 'command on [HOST]' in out.getvalue()

def test_container_metric_providers_disabled_without_services():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/host_execution.yml', dev_no_system_checks=True, dev_no_sleeps=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    with redirect_stdout(out):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('import_metric_providers')
            imported_metric_names = [provider._metric_name for provider in runner._ScenarioRunner__metric_providers] #pylint: disable=protected-access

    assert 'as it needs containers and no containers are part of this run' in out.getvalue()

    assert imported_metric_names, Tests.assertion_info('metric providers imported', imported_metric_names)
    assert not any(name.endswith('_container') or name == 'network_connections_tcpdump_system' for name in imported_metric_names), \
        Tests.assertion_info('no container bound metric providers imported', imported_metric_names)

def test_container_metric_providers_imported_with_services():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/host_execution_mixed.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    with redirect_stdout(out):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('import_metric_providers')
            imported_metric_names = [provider._metric_name for provider in runner._ScenarioRunner__metric_providers] #pylint: disable=protected-access

    assert any(name.endswith('_container') for name in imported_metric_names), \
        Tests.assertion_info('container bound metric providers imported', imported_metric_names)


def test_custom_metric_parse_error_does_not_skip_other_custom_metrics():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/basic_stress.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_save=True, skip_download_dependencies=True)

    # broken is sorted first, so before the fix its parse error returned early and skipped the good metric
    runner._ScenarioRunner__custom_metrics = {
        'custom_broken': {'unit': 'Broken', 'regex': r'^(\d{16,19}) broken=(\S+)$'},
        'custom_good': {'unit': 'Good', 'regex': r'^(\d{16,19}) good=(\d+)$'},
    }

    stdout = '1759592263190500 broken=not_a_number\n1759592263190600 good=42\n'
    with redirect_stdout(io.StringIO()):
        runner._handle_process_output(stdout=stdout, stderr=None, container_name='test-container', log_type=LogType.FLOW_COMMAND, log_id=1, cmd='echo', phase='Stress', flow='Stress')

    custom_metrics = runner._ScenarioRunner__custom_metrics
    assert 'data' not in custom_metrics['custom_broken']
    assert custom_metrics['custom_good']['data']['value'].tolist() == [42]
    assert any('Parsing time / value for custom metric from stdout failed' in w for w in runner._ScenarioRunner__warnings)
