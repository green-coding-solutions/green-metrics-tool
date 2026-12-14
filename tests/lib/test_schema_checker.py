import os
import yaml
import pytest

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))

from schema import SchemaError

from lib.schema_checker import SchemaChecker, flow_runs_on_host
from tests import test_functions as Tests


def test_schema_checker_valid():
    usage_scenario_name = 'schema_checker_valid.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)
    schema_checker = SchemaChecker(validate_compose_flag=True)
    schema_checker.check_usage_scenario(usage_scenario)


def test_schema_checker_invalid_unknown_flow_container():
    """Reject a flow target that does not name a resolved container."""
    usage_scenario_name = 'schema_checker_valid.yml'
    usage_scenario_path = os.path.join(
        CURRENT_DIR,
        '../data/usage_scenarios/schema_checker/',
        usage_scenario_name,
    )
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)
    usage_scenario['flow'][0]['container'] = 'missing-container'

    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = "Flow 'Stress' references unknown container 'missing-container'."
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))


def test_schema_checker_both_network_types_valid():
    ## Check first that it works in case a, with the network listed as keys
    usage_scenario_name_a = 'schema_checker_valid_network_as_keys.yml'
    usage_scenario_path_a = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name_a)
    with open(usage_scenario_path_a, encoding='utf8') as file:
        usage_scenario_a = yaml.safe_load(file)
    schema_checker_a = SchemaChecker(validate_compose_flag=True)
    schema_checker_a.check_usage_scenario(usage_scenario_a)

    ## Also check that it works in case b, with the networks as a list
    usage_scenario_name_b = 'schema_checker_valid_network_as_list.yml'
    usage_scenario_path_b = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name_b)
    with open(usage_scenario_path_b, encoding='utf8') as file:
        usage_scenario_b = yaml.safe_load(file)
    schema_checker_b = SchemaChecker(validate_compose_flag=True)
    schema_checker_b.check_usage_scenario(usage_scenario_b)


def test_schema_checker_labels_valid():
    usage_scenario_name_dict = 'schema_checker_valid_labels_as_dict.yml'
    usage_scenario_path_dict = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name_dict)
    with open(usage_scenario_path_dict, encoding='utf8') as file:
        usage_scenario_dict = yaml.safe_load(file)
    schema_checker_dict = SchemaChecker(validate_compose_flag=True)
    schema_checker_dict.check_usage_scenario(usage_scenario_dict)

    usage_scenario_name_list = 'schema_checker_valid_labels_as_list.yml'
    usage_scenario_path_list = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name_list)
    with open(usage_scenario_path_list, encoding='utf8') as file:
        usage_scenario_list = yaml.safe_load(file)
    schema_checker_list = SchemaChecker(validate_compose_flag=True)
    schema_checker_list.check_usage_scenario(usage_scenario_list)


def test_schema_checker_network_alias():
    usage_scenario_name = 'schema_checker_valid_network_alias.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)
    schema_checker = SchemaChecker(validate_compose_flag=True)
    schema_checker.check_usage_scenario(usage_scenario)


def test_schema_checker_invalid_network_alias():
    usage_scenario_name = 'schema_checker_invalid_network_alias.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)
    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)
    expected_exception = "bad!alias includes disallowed values: ['!']"
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))


def test_schema_checker_invalid_missing_description():
    usage_scenario_name = 'schema_checker_invalid_missing_description.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)

    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = "Missing key: 'description'"
    assert expected_exception in str(error.value), \
        Tests.assertion_info(expected_exception, str(error.value))


def test_schema_checker_invalid_image_req_when_no_build():
    usage_scenario_name = 'schema_checker_invalid_image_builds.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)

    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = "The 'image' key for service 'test-container' is required when 'build' key is not present."
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))

def test_schema_checker_valid_shell_options():
    usage_scenario_name = 'schema_checker_valid_shell_options.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)

    schema_checker = SchemaChecker(validate_compose_flag=True)
    schema_checker.check_usage_scenario(usage_scenario)


def test_schema_checker_invalid_shell_options_without_shell():
    usage_scenario_name = 'schema_checker_invalid_shell_options_without_shell.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)

    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = 'You have specified `shell-options` in flow Stress but no `shell`.'
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))


def test_schema_checker_invalid_shell_options_setup_command():
    usage_scenario_name = 'schema_checker_invalid_shell_options_setup_command.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)

    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = "You have specified `shell-options` in a setup-command of service 'test-container' but no `shell`."
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))


def test_schema_checker_invalid_shell_options_playwright():
    usage_scenario_name = 'schema_checker_invalid_shell_options_playwright.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)

    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = "This is only supported for commands of type 'console'."
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))


def test_schema_checker_invalid_wrong_type():
    usage_scenario_name = 'schema_checker_invalid_wrong_type.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)

    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = "Key 'log-stderr' error:\n'no' should be instance of 'bool'"
    print(error.value)
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))

def test_schema_checker_valid_host_execution():
    usage_scenario_name = 'schema_checker_valid_host_execution.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)
    schema_checker = SchemaChecker(validate_compose_flag=True)
    schema_checker.check_usage_scenario(usage_scenario)

def test_schema_checker_invalid_host_execution_playwright():
    usage_scenario_name = 'schema_checker_invalid_host_execution_playwright.yml'
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', usage_scenario_name)
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)

    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = "runs directly on the host (container: null) and only supports 'console' commands"
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))

def test_flow_runs_on_host_only_for_yaml_null():
    assert flow_runs_on_host({'name': 'flow'}) is True
    assert flow_runs_on_host({'name': 'flow', 'container': None}) is True
    # the literal string 'None' is a valid container name and must not trigger host execution
    assert flow_runs_on_host({'name': 'flow', 'container': 'None'}) is False
    assert flow_runs_on_host({'name': 'flow', 'container': 'my-container'}) is False

def _valid_usage_scenario_with_custom_metrics(custom_metrics):
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/', 'schema_checker_valid.yml')
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)
    usage_scenario['custom_metrics'] = custom_metrics
    return usage_scenario

def test_schema_checker_custom_metrics_type_valid():
    usage_scenario = _valid_usage_scenario_with_custom_metrics({
        'requests': {'unit': 'count', 'type': 'TOTAL', 'sci': True},
        'open_fds': {'unit': 'count', 'type': 'MEAN'},
        'files_stored': {'unit': 'count', 'type': 'LAST'},
        'hits': {'unit': 'count', 'sci': True}, # no type means TOTAL
    })
    schema_checker = SchemaChecker(validate_compose_flag=True)
    schema_checker.check_usage_scenario(usage_scenario)

def test_schema_checker_custom_metrics_type_invalid():
    usage_scenario = _valid_usage_scenario_with_custom_metrics({
        'open_fds': {'unit': 'count', 'type': 'MAX'},
    })
    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = "Or('TOTAL', 'MEAN', 'LAST') did not validate 'MAX'"
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))

@pytest.mark.parametrize('custom_metric_type', ['MEAN', 'LAST'])
def test_schema_checker_custom_metrics_sci_only_for_total(custom_metric_type):
    usage_scenario = _valid_usage_scenario_with_custom_metrics({
        'open_fds': {'unit': 'count', 'type': custom_metric_type, 'sci': True},
    })
    schema_checker = SchemaChecker(validate_compose_flag=True)
    with pytest.raises(SchemaError) as error:
        schema_checker.check_usage_scenario(usage_scenario)

    expected_exception = f"Custom metric 'open_fds' has `sci: true` but type '{custom_metric_type}'. SCI can only be calculated for custom metrics of type 'TOTAL'."
    assert expected_exception in str(error.value), \
        Tests.assertion_info(f"Exception: {expected_exception}", str(error.value))

def _volumes_usage_scenario(volumes):
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/schema_checker_valid.yml')
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)
    usage_scenario['volumes'] = volumes
    return usage_scenario

@pytest.mark.parametrize('volumes', [
    'my-volume',
    {'my-volume': None},
    {'my-volume': None, 'my_other_volume': {'external': True}},
    {'my-volume': {'external': False}},
])
def test_schema_checker_volumes_valid(volumes):
    SchemaChecker(validate_compose_flag=True).check_usage_scenario(_volumes_usage_scenario(volumes))

@pytest.mark.parametrize('volumes, expected_error', [
    ('my/volume', 'my/volume does not use valid characters! (a-zA-Z0-9_-)'),
    ({'my.volume': None}, 'my.volume does not use valid characters! (a-zA-Z0-9_-)'),
    ({'../escape': None}, '../escape does not use valid characters! (a-zA-Z0-9_-)'),
    ({'my-volume': {'external': 'yes'}}, "volumes modifier 'external' of volume 'my-volume' must be boolean"),
    ({'my-volume': 'external'}, "volume 'my-volume' must either have no value or a dictionary as value"),
])
def test_schema_checker_volumes_invalid(volumes, expected_error):
    with pytest.raises(SchemaError) as e:
        SchemaChecker(validate_compose_flag=True).check_usage_scenario(_volumes_usage_scenario(volumes))
    assert expected_error in str(e.value), Tests.assertion_info(expected_error, str(e.value))


def _custom_metrics_usage_scenario(custom_metric):
    usage_scenario_path = os.path.join(CURRENT_DIR, '../data/usage_scenarios/schema_checker/schema_checker_valid.yml')
    with open(usage_scenario_path, encoding='utf8') as file:
        usage_scenario = yaml.safe_load(file)
    usage_scenario['custom_metrics'] = {'my_metric': custom_metric}
    return usage_scenario

@pytest.mark.parametrize('custom_metric', [
    {'unit': 'Hits'},
    {'unit': 'Hits', 'default': 0},
    {'unit': 'Hits', 'default': 42, 'sci': True},
    {'unit': 'Hits', 'default': 2**63 - 1}, # largest value phase_stats.value (bigint) can hold
])
def test_schema_checker_custom_metric_default_valid(custom_metric):
    SchemaChecker(validate_compose_flag=True).check_usage_scenario(_custom_metrics_usage_scenario(custom_metric))

@pytest.mark.parametrize('default', [-1, 2**63, 1.5, '5', True, None, [1]])
def test_schema_checker_custom_metric_default_invalid(default):
    with pytest.raises(SchemaError) as e:
        SchemaChecker(validate_compose_flag=True).check_usage_scenario(_custom_metrics_usage_scenario({'unit': 'Hits', 'default': default}))
    assert 'for custom metric must be a non-negative integer' in str(e.value), Tests.assertion_info('for custom metric must be a non-negative integer', str(e.value))
