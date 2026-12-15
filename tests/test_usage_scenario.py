# https://docs.docker.com/engine/reference/commandline/port/
# List port mappings or a specific mapping for the container
#  docker port CONTAINER [PRIVATE_PORT[/PROTO]]

import io
import os
import re
import subprocess
import json
import time
import platform

GMT_DIR = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '../'))

from contextlib import redirect_stdout, redirect_stderr
import pytest

from tests import test_functions as Tests
from lib.scenario_runner import ScenarioRunner
from lib.schema_checker import SchemaError, SchemaChecker
from lib.utils import container_name, gmt_tmp_image_name, kaniko_build_cache_volume_name

## Note:
# Always do asserts after try:finally: blocks
# otherwise failing Tests will not run the runner.cleanup() properly


# `docker run -d` returns before PID 1 has exec'd into the actual command. In that short window
# `ps` shows PID 1 as `runc init`. On loaded machines this window is wide enough to be hit, so retry.
def get_container_ps_output(name, retries=50, delay=0.1):
    for _ in range(retries):
        ps = subprocess.run(
            ['docker', 'exec', container_name(name), 'ps', '-a'],
            check=True,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding='UTF-8'
        )
        if 'runc init' not in ps.stdout:
            break
        time.sleep(delay)
    return ps.stdout


# This function runs the runner up to and *including* the specified step
#pylint: disable=redefined-argument-from-local
### The Tests for usage_scenario configurations

# environment: [object] (optional)
# Key-Value pairs for ENV variables inside the container

def get_env_vars():
    ps = subprocess.run(
        ['docker', 'exec', container_name('test-container'), '/bin/sh',
        '-c', 'env'],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8'
    )
    env_var_output = ps.stdout

    return env_var_output

def test_env_variable_allowed_characters():

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/env_vars_stress_allowed.yml', skip_unsafe=False, dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')

        env_var_output = get_env_vars()

        assert 'TESTALLOWED=alpha-num123_' in env_var_output, Tests.assertion_info('TESTALLOWED=alpha-num123_', env_var_output)
        assert 'TEST1_ALLOWED=alpha-key-num123_' in env_var_output, Tests.assertion_info('TEST1_ALLOWED=alpha-key-num123_', env_var_output)
        assert 'TEST2_ALLOWED=http://localhost:8080' in env_var_output, Tests.assertion_info('TEST2_ALLOWED=http://localhost:8080', env_var_output)
        assert 'TEST3_ALLOWED=example.com' in env_var_output, Tests.assertion_info('TEST3_ALLOWED=example.com', env_var_output)
        assert 'TEST4-ALLOWED=dash-key' in env_var_output, Tests.assertion_info('TEST4-ALLOWED=dash-key', env_var_output)
        assert 'test5.allowed=dot-key' in env_var_output, Tests.assertion_info('test5.allowed=dot-key', env_var_output)

# Test forbidden keys
def test_env_variable_forbidden_key():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/env_vars_stress_forbidden.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    assert "- key '1TEST_FORBIDDEN_KEY' has wrong format. Only ^[A-Za-z_][A-Za-z0-9_.-]*$ is allowed - Maybe consider using --allow-unsafe or --skip-unsafe" == str(e.value), Tests.assertion_info("Env var key has wrong format", str(e.value))

# Test skip_unsafe=true
def test_env_variable_skip_unsafe_true():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/env_vars_stress_forbidden.yml', skip_unsafe=True, dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        env_var_output = get_env_vars()

    # Only allowed keys should be in env vars, forbidden ones should be skipped
    assert 'TEST_ALLOWED' in env_var_output, Tests.assertion_info('TEST_ALLOWED in env vars', env_var_output)
    assert '1TEST_FORBIDDEN_KEY' not in env_var_output, Tests.assertion_info('1TEST_FORBIDDEN_KEY not in env vars', env_var_output)

# Test allow_unsafe=true
def test_env_variable_allow_unsafe_true():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/env_vars_stress_forbidden.yml', allow_unsafe=True, dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        env_var_output = get_env_vars()

    # Both allowed and forbidden keys should be in env vars
    assert 'TEST_ALLOWED' in env_var_output, Tests.assertion_info('TEST_ALLOWED in env vars', env_var_output)
    assert '1TEST_FORBIDDEN_KEY' in env_var_output, Tests.assertion_info('1TEST_FORBIDDEN_KEY in env vars', env_var_output)

# Test values up to the Linux limit: TEST_LARGE=<value> may be at most 128 KiB minus the terminating NUL byte
def test_env_variable_max_size():
    value = 'a' * (128 * 1024 - 1 - len('TEST_LARGE='))
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/env_vars_stress_too_large.yml', usage_scenario_variables={'__GMT_VAR_VALUE__': value}, dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        env_var_output = get_env_vars()

    assert f"TEST_LARGE={value}\n" in env_var_output, Tests.assertion_info('TEST_LARGE with max size in env vars', f"{len(env_var_output)} bytes of env output")

# Test too large values. This is a limit of Linux, so neither --allow-unsafe nor --skip-unsafe may lift or silently skip it
@pytest.mark.parametrize('unsafe_args', [{}, {'skip_unsafe': True}, {'allow_unsafe': True}])
def test_env_variable_too_large(unsafe_args):
    value = 'ä' * (64 * 1024) # 2 bytes each in UTF-8, so 128 KiB. The size is counted in bytes, not characters
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/env_vars_stress_too_large.yml', usage_scenario_variables={'__GMT_VAR_VALUE__': value}, **unsafe_args, dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    expected = f"- environment var 'TEST_LARGE' is too large: {128 * 1024 + len('TEST_LARGE=')} bytes as TEST_LARGE=<value> (max allowed size is 131071 bytes, which is 128 KiB minus the terminating NUL byte). This is a limit of Linux and cannot be lifted with --allow-unsafe or --skip-unsafe"
    assert expected == str(e.value), Tests.assertion_info(expected, str(e.value))

# labels: [object] (optional)
# Key-Value pairs for labels on the container

def get_labels():
    ps = subprocess.run(
        ['docker', 'inspect', container_name('test-container')],
        check=True,
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding='UTF-8',
    )
    labels = json.loads(ps.stdout)[0].get('Config', {}).get('Labels', {})
    return labels

def test_labels_allowed_characters():

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/labels_stress_allowed.yml', skip_unsafe=False, dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        labels = get_labels()

        assert labels.get('TESTALLOWED') == 'alpha-num123_', Tests.assertion_info('TESTALLOWED label', labels)
        assert labels.get('test.label') == 'example.com', Tests.assertion_info('test.label label', labels)
        assert labels.get('OTHER_LABEL') == 'http://localhost:8080', Tests.assertion_info('OTHER_LABEL label', labels)

def test_labels_too_long():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/labels_stress_forbidden.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    assert "- value of label 'LABEL_TOO_LONG' is too long 1075 (max allowed length is 1024) - Maybe consider using --allow-unsafe or --skip-unsafe" == str(e.value), Tests.assertion_info('Label value is too long', str(e.value))

def test_labels_skip_unsafe_true():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/labels_stress_forbidden.yml', skip_unsafe=True, dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        labels = get_labels()

    assert 'LABEL_ALLOWED' in labels, Tests.assertion_info('LABEL_ALLOWED in labels', labels)
    assert 'LABEL_TOO_LONG' not in labels, Tests.assertion_info('LABEL_TOO_LONG not in labels', labels)

def test_labels_allow_unsafe_true():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/labels_stress_forbidden.yml', allow_unsafe=True, dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        labels = get_labels()

    assert 'LABEL_ALLOWED' in labels, Tests.assertion_info('LABEL_ALLOWED in labels', labels)
    assert 'LABEL_TOO_LONG' in labels, Tests.assertion_info('LABEL_TOO_LONG in labels', labels)

# ports: [int:int] (optional)
# Docker container portmapping on host OS to be used with --allow-unsafe flag.

def get_port_bindings():
    ps = subprocess.run(
            ['docker', 'port', container_name('test-container'), '9018'],
            check=True,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding='UTF-8'
        )
    port = ps.stdout
    err = ps.stderr
    return port, err

def test_port_bindings_allow_unsafe_true():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/port_bindings_stress.yml', allow_unsafe=True, dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        port, _ = get_port_bindings()

    assert port.startswith('0.0.0.0:9017'), Tests.assertion_info('0.0.0.0:9017', port)

def test_port_bindings_skip_unsafe_true():
    out = io.StringIO()
    err = io.StringIO()
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/port_bindings_stress.yml', skip_unsafe=True, dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    # need to catch exception here as otherwise the subprocess returning an error will
    # fail the test
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(Exception):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')
            _, docker_port_err = get_port_bindings()

            expected_container_error = f"Error: No public port '9018/tcp' published for {container_name('test-container')}\n"
            assert docker_port_err == expected_container_error, \
                Tests.assertion_info(f"Container Error: {expected_container_error}", docker_port_err)
    expected_warning = 'Found ports entry but not running in unsafe mode. Skipping'
    assert expected_warning in out.getvalue(), \
        Tests.assertion_info(f"Warning: {expected_warning}", 'no/different warning')

def test_port_bindings_no_skip_or_allow():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/port_bindings_stress.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(Exception) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')
            _, docker_port_err = get_port_bindings()
            expected_container_error = f"Error: No public port '9018/tcp' published for {container_name('test-container')}\n"
            assert docker_port_err == expected_container_error, \
                Tests.assertion_info(f"Container Error: {expected_container_error}", docker_port_err)
    expected_error = 'Found "ports" but neither --skip-unsafe nor --allow-unsafe is set'
    assert expected_error == str(e.value), \
        Tests.assertion_info(f"Exception: {expected_error}", str(e.value))

def test_compose_include_not_same_dir():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/parentdir_compose_include/subdir/usage_scenario_fail.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()


    with redirect_stdout(out), redirect_stderr(err), pytest.raises(ValueError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('import_metric_providers')
    assert str(e.value).startswith('Included compose file "../compose.yml" may only be in the same directory as the usage_scenario file as otherwise relative context_paths and volume_paths cannot be mapped anymore')

def test_context_include():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/subdir_parent_context/subdir/usage_scenario_ok.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('import_metric_providers')
    # will not throw an exception

def test_context_include_escape():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/subdir_parent_context/subdir/usage_scenario_fail.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()


    with redirect_stdout(out), redirect_stderr(err), pytest.raises(ValueError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')
    assert str(e.value).startswith('../../../../../../ must not be in folder above root repo folder') , \
        Tests.assertion_info('Root directory escape', str(e.value))

def test_include_overwrites_string_values():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/overwrite_string_from_include.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('import_metric_providers')

    assert runner._usage_scenario_original['name'] == 'Name overwritten'
    assert runner._usage_scenario_original['author'] == 'Author overwritten'
    assert runner._usage_scenario_original['description'] == 'Description as is'

def test_include_overwrites_string_values_even_if_top_include():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/overwrite_string_from_include_even_if_top.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('import_metric_providers')

    assert runner._usage_scenario_original['name'] == 'Name overwritten'
    assert runner._usage_scenario_original['author'] == 'Author overwritten'
    assert runner._usage_scenario_original['description'] == 'Description as is'


def test_unsupported_compose():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/unsupported_compose.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(SchemaError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('import_metric_providers')
    assert str(e.value) == 'Your compose file does contain a key that GMT does not support - Please check if the container will still run as intended. If you want to ignore this error you can add the attribute `ignore-unsupported-compose: true` to your usage_scenario.yml\nError: ["Wrong key \'blkio_config\' in {\'image\': \'alpine\', \'blkio_config\': {\'weight\': 300}}"]'

def test_skip_unsupported_compose():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/skip_unsupported_compose.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('import_metric_providers')

# setup-commands: [array] (optional)
# Array of commands to be run before actual load testing.
# uses ps -a to check that sh is process with PID 1
def test_setup_commands_one_command():
    out = io.StringIO()
    err = io.StringIO()
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/setup_commands_noop.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()
    assert f"Running command:  docker exec {container_name('test-container')} sh -o errexit -o nounset -o pipefail -c ps -a" in out.getvalue()
    assert '1 root      0:00 sleep infinity' in out.getvalue(), 'Expected container stdout showing sleep infinity as process 1'

# shell-options: [array|str] (optional)
# Options that are passed to the shell before the -c flag. Defaults to errexit, nounset and pipefail
def test_shell_options_default_catches_error_in_pipe():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/shell_options_default.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with pytest.raises(RuntimeError) as e:
        with redirect_stdout(out), redirect_stderr(err):
            runner.run()

    assert 'had bad returncode: 1' in str(e.value), Tests.assertion_info('Expected failing command due to pipefail', str(e.value))

def test_shell_options_override():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/shell_options_override.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    assert f"Running command:  docker exec {container_name('test-container')} /bin/sh -c false | cat" in out.getvalue(), Tests.assertion_info('Expected setup-command without any shell options', out.getvalue())
    assert 'command was not aborted' in out.getvalue(), Tests.assertion_info('Expected pipefail to be disabled', out.getvalue())
    assert 'unset variable did not abort:' in out.getvalue(), Tests.assertion_info('Expected nounset to be disabled', out.getvalue())

def test_shell_options_unsupported_gives_hint():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/shell_options_unsupported.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with pytest.raises(RuntimeError) as e:
        with redirect_stdout(out), redirect_stderr(err):
            runner.run()

    assert 'The used shell does not support the shell options (unsupported-gmt-option)' in str(e.value), Tests.assertion_info('Expected hint about unsupported shell options', str(e.value))

def test_setup_commands_multiple_commands():
    out = io.StringIO()
    err = io.StringIO()
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/setup_commands_multiple_noop.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    assert f"Running command:  docker exec {container_name('test-container')} ps -a" in out.getvalue()
    assert 'hello world' in out.getvalue()
    assert 'goodbye world' in out.getvalue()

def assert_order(text, first, second):
    index1 = text.find(first)
    index2 = text.find(second)

    assert index1 != -1 and index2 != -1, \
        Tests.assertion_info(f"stdout contain the container names '{first}' and '{second}'.", \
                             f"stdout doesn't contain '{first}' and/or '{second}'.")

    assert index1 < index2, Tests.assertion_info(f'{first} should start first, \
                             because it is a dependency of {second}.', f'{second} started first')

# depends_on: [array] (optional)
# Array of container names to express dependencies
def test_depends_on_order():
    out = io.StringIO()
    err = io.StringIO()
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/depends_on.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    # Expected order: test-container-2, test-container-4, test-container-3, test-container-1
    assert_order(out.getvalue(), container_name('test-container-2'), container_name('test-container-4'))
    assert_order(out.getvalue(), container_name('test-container-4'), container_name('test-container-3'))
    assert_order(out.getvalue(), container_name('test-container-3'), container_name('test-container-1'))


def test_depends_on_huge():
    out = io.StringIO()
    err = io.StringIO()
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/depends_on_huge.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    # For test-container-20
    assert_order(out.getvalue(), container_name('test-container-16'), container_name('test-container-20'))
    assert_order(out.getvalue(), container_name('test-container-15'), container_name('test-container-20'))

    # For test-container-19
    assert_order(out.getvalue(), container_name('test-container-14'), container_name('test-container-19'))
    assert_order(out.getvalue(), container_name('test-container-13'), container_name('test-container-19'))

    # For test-container-18
    assert_order(out.getvalue(), container_name('test-container-12'), container_name('test-container-18'))
    assert_order(out.getvalue(), container_name('test-container-11'), container_name('test-container-18'))

    # For test-container-17
    assert_order(out.getvalue(), container_name('test-container-10'), container_name('test-container-17'))
    assert_order(out.getvalue(), container_name('test-container-9'), container_name('test-container-17'))

    # For test-container-16
    assert_order(out.getvalue(), container_name('test-container-8'), container_name('test-container-16'))
    assert_order(out.getvalue(), container_name('test-container-7'), container_name('test-container-16'))

    # For test-container-15
    assert_order(out.getvalue(), container_name('test-container-6'), container_name('test-container-15'))
    assert_order(out.getvalue(), container_name('test-container-5'), container_name('test-container-15'))

    # For test-container-14
    assert_order(out.getvalue(), container_name('test-container-4'), container_name('test-container-14'))

    # For test-container-13
    assert_order(out.getvalue(), container_name('test-container-3'), container_name('test-container-13'))

    # For test-container-12
    assert_order(out.getvalue(), container_name('test-container-2'), container_name('test-container-12'))

    # For test-container-11
    assert_order(out.getvalue(), container_name('test-container-1'), container_name('test-container-11'))

    # For test-container-10
    assert_order(out.getvalue(), container_name('test-container-4'), container_name('test-container-10'))

    # For test-container-9
    assert_order(out.getvalue(), container_name('test-container-3'), container_name('test-container-9'))

    # For test-container-8
    assert_order(out.getvalue(), container_name('test-container-2'), container_name('test-container-8'))

    # For test-container-7
    assert_order(out.getvalue(), container_name('test-container-1'), container_name('test-container-7'))

    # For test-container-6
    assert_order(out.getvalue(), container_name('test-container-4'), container_name('test-container-6'))

    # For test-container-5
    assert_order(out.getvalue(), container_name('test-container-3'), container_name('test-container-5'))

    # For test-container-4
    assert_order(out.getvalue(), container_name('test-container-2'), container_name('test-container-4'))

    # For test-container-3
    assert_order(out.getvalue(), container_name('test-container-1'), container_name('test-container-3'))

    # For test-container-2
    assert_order(out.getvalue(), container_name('test-container-1'), container_name('test-container-2'))

def test_depends_on_error_not_running():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/depends_on_error_not_running.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, measurement_wait_time_dependencies=10, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    assert re.match(r"State check of dependent services of 'test-container-\d+' failed! Container '" + re.escape(container_name('test-container-3')) + r"' is not running but 'exited' after waiting for 10 sec! Consider checking your service configuration, the entrypoint of the container or the logs of the container.", str(e.value))

def test_depends_on_error_cyclic_dependency():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/depends_on_error_cycle.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    assert "Cycle found in depends_on definition with service 'test-container-1'!" == str(e.value) , \
        Tests.assertion_info("Cycle found in depends_on definition with service 'test-container-1'!", str(e.value))

def test_depends_on_error_unsupported_condition():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/depends_on_error_unsupported_condition.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    message = 'Unsupported condition in healthcheck for service \'test-container-1\': service_completed_successfully'
    assert message == str(e.value) , \
        Tests.assertion_info(message, str(e.value))

def test_depends_on_long_form():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/depends_on_long_form.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()
    message = 'Container state of dependent service'
    assert message in out.getvalue(), \
        Tests.assertion_info(message, out.getvalue())

def test_depends_on_with_custom_container_name():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/depends_on_custom_container_name.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    message = 'Container state of dependent service \'test-service-2\': running'
    assert message in out.getvalue(), Tests.assertion_info(message, out.getvalue())

# flow.container references the *service key* from 'services', but the docker container that
# actually exists may be named differently via that service's 'container_name' override.
# Flow commands must be executed against the resolved container_name, not the raw service key.
def test_flow_addresses_container_by_custom_container_name():
    out = io.StringIO()
    err = io.StringIO()
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/flow_container_by_custom_name.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    assert f"command on {container_name('gmt-totally-different-name')}" in out.getvalue(), \
        Tests.assertion_info(f"command on {container_name('gmt-totally-different-name')}", out.getvalue())
    assert container_name('gmt-flow-alias-service') not in out.getvalue(), \
        Tests.assertion_info('service key should never be used as a docker container name', out.getvalue())

def test_depends_on_healthcheck_using_interval():
    # Test setup: Container has a startup time of 3 seconds, interval is set to 1s, retries is set to a number bigger than 3.
    # Container should become healthy after 3 seconds.
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/healthcheck_using_interval.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    message = 'Container health of dependent service \'test-container-2\': healthy'
    assert message in out.getvalue(), Tests.assertion_info(message, out.getvalue())

def test_depends_on_healthcheck_using_start_interval():
    # Using start_interval is preferable (available since Docker Engine version 25)
    # Test setup: Container has a startup time of 3 seconds, start_interval is set to 1s, start_period to 5s
    # Container should become healthy after 3 seconds.
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/healthcheck_using_start_interval.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    message = """
Container state of dependent service 'test-container-2': running
Container health of dependent service 'test-container-2': starting
Container health of dependent service 'test-container-2': starting
"""
    assert message in out.getvalue(), Tests.assertion_info(message, out.getvalue())

    message = """
Container health of dependent service 'test-container-2': healthy
"""
    assert message in out.getvalue(), Tests.assertion_info(message, out.getvalue())

def test_depends_on_healthcheck_exec_form_quoting():
    # Test setup: Healthcheck uses the exec form (CMD) with an argument containing spaces, quotes and a semicolon.
    # Every list element must be passed as exactly one argument, so the container becomes healthy.
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/healthcheck_exec_form_quoting.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    message = 'Container health of dependent service \'test-container-2\': healthy'
    assert message in out.getvalue(), Tests.assertion_info(message, out.getvalue())

def test_depends_on_healthcheck_missing_start_period():
    # Test setup: Container would be healthy after 3 seconds, however, no start_period is set (default 0s), therefore start_interval is not used.
    # Because max waiting time is configured to be 5s, exception is raised after 5s.
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/healthcheck_missing_start_period.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, measurement_wait_time_dependencies=5, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    expected_exception = f"Health check of dependent services of 'test-container-1' failed! Container '{container_name('test-container-2')}' is not healthy but 'starting' after waiting for 5 sec"
    assert str(e.value).startswith(expected_exception),\
        Tests.assertion_info(f"Exception: {expected_exception}", str(e.value))

def test_depends_on_healthcheck_error_missing():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/healthcheck_error_missing.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as e:
        runner.run()

    expected_exception = "Health check for service 'test-container-2' was requested by 'test-container-1', but service has no healthcheck implemented!"
    assert str(e.value).startswith(expected_exception),\
        Tests.assertion_info(f"Exception: {expected_exception}", str(e.value))

def test_depends_on_healthcheck_error_container_unhealthy():
    # Test setup: Healthcheck test will never be successful, interval is set to 1s and retries to 3.
    # Container should become unhealthy after 3-4 seconds.
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/healthcheck_error_container_unhealthy.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    expected_exception = f'Health check of container "{container_name("test-container-2")}" failed terminally with status "unhealthy" after'

    assert str(e.value).startswith(expected_exception) or str(e.value).startswith(expected_exception),\
        Tests.assertion_info(f"Exception: {expected_exception} or {expected_exception}", str(e.value))

def test_depends_on_healthcheck_error_max_waiting_time():
    # Test setup: Container would be healthy after 7 seconds, however, interval is set to 100s and there is no start interval.
    # Because max waiting time is configured to be 10s (test_config.yml), the healthcheck at 10s will never be executed.
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/healthcheck_error_max_waiting_time.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, measurement_wait_time_dependencies=10, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    expected_exception = f"Health check of dependent services of 'test-container-1' failed! Container '{container_name('test-container-2')}' is not healthy but 'starting' after waiting for 10 sec"
    assert str(e.value).startswith(expected_exception),\
        Tests.assertion_info(f"Exception: {expected_exception}", str(e.value))

def test_network_created():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/network_stress.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_networks')
        ps = subprocess.run(
            ['docker', 'network', 'ls'],
            check=True,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding='UTF-8'
        )
        ls = ps.stdout
    assert 'gmt-test-network' in ls, Tests.assertion_info('gmt-test-network', ls)

def test_container_is_in_network():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/network_stress.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        ps = subprocess.run(
            ['docker', 'network', 'inspect', container_name('gmt-test-network')],
            check=True,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding='UTF-8'
        )
        inspect = ps.stdout
    assert 'test-container' in inspect, Tests.assertion_info('test-container', inspect)

def test_network_alias_added():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/network_alias.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')

    assert 'Adding network alias test-alias for network gmt-test-network in service test-container' in out.getvalue()
    docker_run_command = re.search(r"Calling docker with these parameters: ([^\r\n]+)", out.getvalue()).group(1)
    assert "'--network-alias', 'test-alias'" in docker_run_command

def test_network_host_join_blocked():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/network_host_join.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with pytest.raises(ValueError) as e,Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')

    assert "Docker network host is restricted in GMT and cannot be joined. If running in CLI mode or if you have cluster capabilities try again with --allow-unsafe." in str(e.value)


def test_network_host_creation_blocked():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/network_host_create.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with pytest.raises(ValueError) as e,Tests.RunUntilManager(runner) as context:
        context.run_until('setup_networks')

    assert "Pre-defined networks like host, none and bridge cannot be created with Docker orchestrator. They already exist and can only be joined." in str(e.value)


# Full unstopped run() without dev_no_metrics=True, so real metric-provider processes are actually
# spawned - must never overlap with another test doing the same. See the comment on pytestmark in
# tests/smoke_test.py for why xdist_group is what actually prevents that under -n.
@pytest.mark.xdist_group(name="real-metric-providers")
def test_cmd_entrypoint():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/test_docker_compose_entrypoint.yml', dev_no_system_checks=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    o = out.getvalue()
    # The actual built image tag uses the 'gmt_test_tmp' namespace under pytest and is
    # worker-suffixed under -n (see utils.gmt_tmp_image_name()) - re.escape it since a worker id
    # could in principle contain regex-special characters.
    alpine_tag = re.escape(gmt_tmp_image_name('alpine'))
    assert re.search(rf"--entrypoint[\s,\[\]\"']*/bin/sh[\s,\[\]\"']*{alpine_tag}[\s,\[\]\"']*-c[\s,\[\]\"']*echo \'Hello from command\'", str(o))
    assert re.search(rf"--entrypoint[\s,\[\]\"']*sleep[\s,\[\]\"']*{alpine_tag}[\s,\[\]\"']*infinity", str(o))
    assert re.search(rf"{alpine_tag}[\s,\[\]\"']*/bin/sh[\s,\[\]\"']*-c", str(o))
    assert re.search(rf"{alpine_tag}[\s,\[\]\"']*sleep[\s,\[\]\"']*infinity", str(o))
    assert re.search(rf"--entrypoint[\s,\[\]\"']*sleep[\s,\[\]\"']*{alpine_tag}[\s,\[\]\"']*infinity", str(o))
    assert re.search(rf"--entrypoint[\s,\[\]\"']*sleep[\s,\[\]\"']*{alpine_tag}[\s,\[\]\"']*3600", str(o))
    assert re.search(rf"--entrypoint[\s,\[\]\"']*/bin/sh[\s,\[\]\"']*{alpine_tag}[\s,\[\]\"']*-c[\s,\[\]\"']*echo \'A \$0\' && echo \'B \$0\'", str(o))
    assert re.search(rf"{alpine_tag}[\s,\[\]\"']*ash[\s,\[\]\"']*-c[\s,\[\]\"']*echo[\s,\[\]\"']*\'Using Alpine ash shell\'", str(o))
    assert re.search(rf"{alpine_tag}[\s,\[\]\"']*/bin/sh[\s,\[\]\"']*-c[\s,\[\]\"']*echo[\s,\[\]\"']*\'Variable test: \$\$0\'", str(o))

    assert err.getvalue() == '', Tests.assertion_info('stderr should be empty', err.getvalue())

# Full unstopped run_steps() without dev_no_metrics=True, so real metric-provider processes are
# actually spawned - must never overlap with another test doing the same. See the comment on
# pytestmark in tests/smoke_test.py for why xdist_group is what actually prevents that under -n.
@pytest.mark.xdist_group(name="real-metric-providers")
def test_container_immediate_exit_with_error():
    """Test that containers exiting immediately with non-zero exit codes raise RuntimeError"""
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/container_immediate_exit_with_error.yml', dev_no_system_checks=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as e:
        with Tests.RunUntilManager(runner) as context:
            for step in context.run_steps():
                if step == 'setup_services':
                    # Race condition fix: Container exits with error code 1, but takes time to execute the command.
                    # Poll (bounded) until the container has actually exited before letting the running
                    # container check run - a fixed short sleep is not always enough time for docker to even
                    # schedule and run the container's command under heavy parallel test load.
                    deadline = time.monotonic() + 10
                    while Tests.check_if_container_running(container_name('failing-container')) and time.monotonic() < deadline:
                        time.sleep(0.1)

    error_message = str(e.value)
    assert "failed during [BOOT]" in error_message, \
        Tests.assertion_info("Expected immediate exit with error message", error_message)
    assert "exit code: 1" in error_message, \
        Tests.assertion_info("Expected non-zero exit code in error message", error_message)
    assert "failing-container" in error_message, \
        Tests.assertion_info("Expected container name in error message", error_message)

# command: [str] (optional)
#    Command to be executed when container is started.
#    When container does not have a daemon running typically a shell
#    is started here to have the container running like bash or sh
def test_cmd_ran():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/cmd_stress.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        docker_ps_out = get_container_ps_output('test-container')
    assert '1 root      0:00 sleep infinity' in docker_ps_out, Tests.assertion_info('1 root      0:00 sleep infinity', docker_ps_out)

# entrypoint: [str] (optional)
#    entrypoint declares the default entrypoint for the service container.
#    This overrides the ENTRYPOINT instruction from the service's Dockerfile.
#    If the entrypoint is empty, the ENTRYPOINT instruction is ignored.
def test_entrypoint_ran_with_script():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/entrypoint_script.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        docker_ps_out = get_container_ps_output('test-container')
    assert 'stress-ng' not in docker_ps_out, Tests.assertion_info('`stress-ng` should not be in ps output, as it should have been overwritten', docker_ps_out)
    assert 'entrypoint-overwrite.sh' in docker_ps_out, Tests.assertion_info('entrypoint `entrypoint-overwrite.sh` in ps output', docker_ps_out)
    assert 'sleep infinity' in docker_ps_out, Tests.assertion_info('entrypoint `sleep infinity` in ps output', docker_ps_out)

def test_entrypoint_ran_in_conjunction_with_command():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/entrypoint_with_command.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')
        docker_ps_out = get_container_ps_output('test-container')
    assert 'stress-ng' not in docker_ps_out, Tests.assertion_info('`stress-ng` should not be in ps output, as it should have been overwritten', docker_ps_out)
    assert 'sleep infinity' in docker_ps_out, Tests.assertion_info('`sleep infinity` in ps output', docker_ps_out)

def test_entrypoint_empty():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/entrypoint_empty.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        with Tests.RunUntilManager(runner) as context:
            context.run_until('setup_services')
            docker_ps_out = get_container_ps_output('test-container')
    docker_run_command = re.search(
        r"Calling docker with these parameters: (.*)",
        str(out.getvalue())
    ).group(1)
    assert '--entrypoint=' in docker_run_command, f"--entrypoint= not found in docker run command: {docker_run_command}"
    assert 'stress-ng' not in docker_ps_out, Tests.assertion_info('`stress-ng` should not be in ps output, as it should have been ignored', docker_ps_out)
    assert re.search(r"sleep[\s,\[\]\"']*infinity", docker_ps_out)

def test_read_detached_process_no_exit():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/stress_detached_no_exit.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    assert re.search(r'setting to a 1 min,?\s+40 secs run per stressor', out.getvalue())
    assert 'successful run completed' not in out.getvalue()

def test_read_detached_process_after_exit():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/stress_detached_exit.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        runner.run()
    assert 'successful run completed' in out.getvalue(), \
        Tests.assertion_info('successful run completed', out.getvalue())

def test_read_detached_process_failure():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/stress_detached_failure.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(Exception) as e:
        runner.run()
    # TODO: Move this again to "Process '['docker', 'exec', 'test-container', 'g4jiorejf']' had bad returncode: 127. Stderr: ; Detached process: True. Please also check the stdout in the logs and / or enable stdout logging to debug further." once GitHub Actions has updated docker. See https://github.com/green-coding-solutions/green-metrics-tool/issues/1128      # pylint: disable=fixme
    expected_process_error = f"Process '['docker', 'exec', '{container_name('test-container')}', 'g4jiorejf']' had bad returncode: 12"
    assert expected_process_error in str(e.value), \
        Tests.assertion_info(expected_process_error, str(e.value))

def test_invalid_container_name():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/invalid_container_name.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(subprocess.CalledProcessError) as e:
        runner.run()

    # Compare structured fields, not str(e.value): CalledProcessError.__str__ formatting differs between Python versions
    assert e.value.cmd[:5] == ['docker', 'run', '-d', '--name', container_name('highload-api-:cont')], \
        Tests.assertion_info('docker run -d --name ...', e.value.cmd)
    assert e.value.returncode == 125, \
        Tests.assertion_info('returncode: 125', e.value.returncode)

    assert e.value.stderr.startswith(f"docker: Error response from daemon: Invalid container name ({container_name('highload-api-:cont')}), only [a-zA-Z0-9][a-zA-Z0-9_.-] are allowed")

def test_invalid_container_name_2():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/invalid_container_name_2.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(subprocess.CalledProcessError) as e:
        runner.run()

    # Compare structured fields, not str(e.value): CalledProcessError.__str__ formatting differs between Python versions
    assert e.value.cmd[:5] == ['docker', 'run', '-d', '--name', container_name('8zhfiuw:-3tjfuehuis')], \
        Tests.assertion_info('docker run -d --name ...', e.value.cmd)
    assert e.value.returncode == 125, \
        Tests.assertion_info('returncode: 125', e.value.returncode)

    assert e.value.stderr.startswith(f"docker: Error response from daemon: Invalid container name ({container_name('8zhfiuw:-3tjfuehuis')}), only [a-zA-Z0-9][a-zA-Z0-9_.-] are allowed")

def test_duplicate_container_name():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/duplicate_container_name.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(SchemaError) as e:
        runner.run()
    assert "Container name 'number-1' was already used. Please choose unique container names." == str(e.value), \
        Tests.assertion_info("Container name 'number-1' was already used. Please choose unique container names.", str(e.value))

def test_empty_container_name():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/empty_container_name.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(SchemaError) as e:
        runner.run()
    assert "Key 'container_name' error:\nNone should be instance of 'str'" == str(e.value), \
        Tests.assertion_info("Key 'container_name' error:\nNone should be instance of 'str'", str(e.value))


def test_none_container_name():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/none_container_name.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(SchemaError) as e:
        runner.run()
    assert "Key 'container_name' error:\nNone should be instance of 'str'" == str(e.value), \
        Tests.assertion_info("Key 'container_name' error:\nNone should be instance of 'str'", str(e.value))

def test_empty_phase_name():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/empty_phase_name.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(SchemaError) as e:
        runner.run()
    assert "Key 'name' error:\nValue cannot be empty" == str(e.value), \
        Tests.assertion_info("Key 'name' error:\nValue cannot be empty", str(e.value))


def test_invalid_phase_name():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/invalid_phase_name.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(SchemaError) as e:
        runner.run()
    assert "Key 'name' error:\n'This phase is / not ok!' does not match '^[\\\\.\\\\s0-9a-zA-Z_\\\\(\\\\)-]+$'" == str(e.value), \
        Tests.assertion_info("Key 'name' error:\n'This phase is / not ok!' does not match '^[\\\\.\\\\s0-9a-zA-Z_\\\\(\\\\)-]+$'", str(e.value))

def test_invalid_phase_name_runtime():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/invalid_phase_name_runtime.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(SchemaError) as e:
        runner.run()

    assert "Key 'name' error:\n'[RUNTIME]' does not match '^[\\\\.\\\\s0-9a-zA-Z_\\\\(\\\\)-]+$'" == str(e.value), \
        Tests.assertion_info("Key 'name' error:\n'[RUNTIME]' does not match '^[\\\\.\\\\s0-9a-zA-Z_\\\\(\\\\)-]+$'", str(e.value))

def test_duplicate_phase_name():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/duplicate_phase_name.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(Exception) as e:
        runner.run()
    assert "The 'name' field in 'flow' must be unique. 'This phase is ok' was already used." == str(e.value), \
        Tests.assertion_info("The 'name' field in 'flow' must be unique. 'This phase is ok' was already used.", str(e.value))


def test_failed_pull_does_not_trigger_cli():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/invalid_image.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(Exception) as e:
        runner.run()

    assert "Command 'Docker pull failed. Is your image name correct and are you connected to the internet: 1j98t3gh4hih8723ztgifuwheksh87t34gt' returned non-zero exit status 1." == str(e.value)

def test_failed_pull_does_not_trigger_cli_with_build_on():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/invalid_image.yml', dev_no_system_checks=True, dev_cache_build=False, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(Exception) as e:
        runner.run()

    assert "Command 'Docker pull failed. Is your image name correct and are you connected to the internet: 1j98t3gh4hih8723ztgifuwheksh87t34gt' returned non-zero exit status 1." == str(e.value)

def test_internal_network():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/internal_network.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as e:
        runner.run()

    assert str(e.value) == f"Process '['docker', 'exec', '{container_name('test-container')}', 'curl', '-s', '--fail', 'https://www.google.de']' had bad returncode: 6. Stderr: ; Detached process: False. Please also check the stdout in the logs and / or enable stdout logging to debug further."

def test_bad_arg():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_arg_bad.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err), pytest.raises(RuntimeError) as e:
        runner.run()

    assert "Argument '-P' is not allowed in the docker-run-args list. Please check the capabilities of the user or if running locally consider --allow-unsafe" in str(e.value)

def test_good_arg():

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/docker_arg_good.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, user_id=1, allowed_run_args=[r'--label\s+([\w.-]+)=([\w.-]+)'], dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    docker_run_command = re.search(r"Calling docker with these parameters: ([^\r\n]+)", str(out.getvalue()))
    assert docker_run_command, f"Docker run command not found in output: {out.getvalue()}"
    assert "'docker', 'run', '-d'" in docker_run_command.group(1), f"docker run prefix not found in docker run command: {docker_run_command.group(1)}"
    assert "'--label', 'test=true'" in docker_run_command.group(1), f"--label test=true not found in docker run command: {docker_run_command.group(1)}"

def test_restart_no_error():

    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/compose_restart_key.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('setup_services')


def test_outside_symlink_not_allowed():
    runner = ScenarioRunner(uri='https://github.com/green-coding-solutions/symlink-repo', uri_type='URL', filename='usage_scenario.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as exc:

        with Tests.RunUntilManager(runner) as context:
            context.run_until('import_metric_providers')

    assert 'Repository contained outside symlink' in str(exc)
    assert '/passwd' in str(exc)


def test_outside_symlink_not_allowed_deep():
    runner = ScenarioRunner(uri='https://github.com/green-coding-solutions/symlink-repo', uri_type='URL', branch="deep", filename='usage_scenario_deep.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as exc:

        with Tests.RunUntilManager(runner) as context:
            context.run_until('import_metric_providers')

    assert 'Repository contained outside symlink' in str(exc)
    assert '/passwd' in str(exc)

def test_outside_symlink_not_allowed_missing_outside():
    runner = ScenarioRunner(uri='https://github.com/green-coding-solutions/symlink-repo', uri_type='URL', branch="missing-outside", filename='usage_scenario.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with pytest.raises(RuntimeError) as exc:

        with Tests.RunUntilManager(runner) as context:
            context.run_until('import_metric_providers')

    assert 'Repository contained outside symlink' in str(exc)
    assert '/h4huhguihui3ghguirue' in str(exc)

# plain symlinks, even if missing, as long as they are inside the repository we want to allow at the moment
def test_outside_symlink_not_allowed_missing_inside():
    runner = ScenarioRunner(uri='https://github.com/green-coding-solutions/symlink-repo', uri_type='URL', branch="missing-inside", filename='usage_scenario.yml', dev_no_system_checks=True, dev_cache_build=True, dev_no_sleeps=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    with Tests.RunUntilManager(runner) as context:
        context.run_until('import_metric_providers')

# folder-destination: [str] (optional)
# Custom mount path for the repository folder inside the container.
# Should mount the repository at the specified path instead of default /tmp/repo
# Full unstopped run() without dev_no_metrics=True, so real metric-provider processes are actually
# spawned - must never overlap with another test doing the same. See the comment on pytestmark in
# tests/smoke_test.py for why xdist_group is what actually prevents that under -n.
@pytest.mark.xdist_group(name="real-metric-providers")
def test_folder_destination_basic():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/folder_destination_basic.yml', dev_no_system_checks=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    build_output = out.getvalue()

    assert 'Test file found at custom path' in build_output, \
        Tests.assertion_info('Repository should be mounted at folder-destination path', build_output)

# Full unstopped run() without dev_no_metrics=True, so real metric-provider processes are actually
# spawned - must never overlap with another test doing the same. See the comment on pytestmark in
# tests/smoke_test.py for why xdist_group is what actually prevents that under -n.
@pytest.mark.xdist_group(name="real-metric-providers")
def test_folder_destination_with_build():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/folder_destination_with_build.yml', dev_no_system_checks=True, dev_no_sleeps=True, dev_cache_build=True, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    build_output = out.getvalue()

    assert 'Repository mounted at custom path' in build_output, \
        Tests.assertion_info('Repository files should be accessible at folder-destination path during runtime', build_output)


def test_build_target_multi_stage():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/multi_stage_target/usage_scenario.yml', dev_no_system_checks=True, dev_no_metrics=True, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=False, dev_no_save=True, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err):
        runner.run()

    output = out.getvalue()

    assert '--target=final' in output, Tests.assertion_info('--target=final passed to kaniko', output)
    assert f"type=volume,source={kaniko_build_cache_volume_name()},target=/cache" in output, Tests.assertion_info('kaniko build cache volume mounted', output)
    assert 'stage-final' in output, Tests.assertion_info('stage-final', output)
    assert 'stage-other' not in output, Tests.assertion_info('stage-other must not be built as final stage', output)
    assert 'built-in-builder' in output, Tests.assertion_info('artifact copied from builder stage', output)

    ps = subprocess.run(['docker', 'volume', 'inspect', kaniko_build_cache_volume_name()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    assert ps.returncode != 0, 'kaniko build cache volume must be removed after the run'

def test_build_target_invalid():
    usage_scenario = {
        'name': 'Test', 'author': 'Test', 'description': 'Test',
        'services': {'test-container': {'build': {'context': '.', 'target': 'final,other'}, 'image': 'test'}},
        'flow': [{'name': 'x', 'container': 'test-container', 'commands': [{'type': 'console', 'command': 'true'}]}],
    }
    with pytest.raises(SchemaError):
        SchemaChecker(validate_compose_flag=True).check_usage_scenario(usage_scenario)


@pytest.mark.skipif(platform.system() == "Darwin", reason="Skipped on macOS")
# Starts real metric providers (dev_no_metrics=False), so it must never overlap with any other
# test that also starts real metric providers - see the comment on pytestmark in
# tests/smoke_test.py for why xdist_group is what actually prevents that under -n.
@pytest.mark.xdist_group(name="real-metric-providers")
def test_provider_early_exit():
    runner = ScenarioRunner(uri=GMT_DIR, uri_type='folder', filename='tests/data/usage_scenarios/container_early_exit.yml', dev_no_system_checks=True, dev_no_metrics=False, dev_no_phase_stats=True, dev_no_sleeps=True, dev_cache_build=False, dev_no_container_dependency_collection=True, skip_download_dependencies=True)

    out = io.StringIO()
    err = io.StringIO()

    with redirect_stdout(out), redirect_stderr(err), pytest.raises(RuntimeError) as e:
        runner.run()

    assert 'Could not open path /sys/fs/cgroup' in str(e.value)
    assert f"({container_name('test-container-2')}) for reading" in str(e.value)
