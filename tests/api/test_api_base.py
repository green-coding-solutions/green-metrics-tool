import json
import os
import requests
import pytest

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))

from lib.user import User
from lib.global_config import GlobalConfig
from lib.secure_variable import SecureVariable
from lib.db import DB
from lib.encryption import ENCRYPTED_VALUE_PREFIX
from tests import test_functions as Tests
from tests.test_functions import delete_jobs_from_DB # pylint: disable=unused-import

API_URL = GlobalConfig().config['cluster']['api_url'] # will be pre-loaded with test-config.yml due to conftest.py

pytestmark = pytest.mark.xdist_group(name=Tests.GUNICORN_SEQUENTIAL_GROUP)

def test_route_forbidden():
    User(1).set_capability('api.routes', [])

    response = requests.get(f"{API_URL}/v1/user/settings", timeout=15)
    assert response.status_code == 401
    assert response.text == '{"success":false,"err":"Route not allowed for user DEFAULT"}'

# This method is just a safe-guard in case FastAPI ever changes the mechanic that an authentication parameter
# can be overriden through a simple query string
def test_no_user_query_string_override():
    response = requests.get(f"{API_URL}/v1/user/settings?user=2", timeout=15)

    assert response.status_code == 200
    json_data = json.loads(response.text)

    assert json_data['success'] is True
    assert json_data['data']['_name'] == 'DEFAULT'


def test_can_read_authentication_data():
    User(1).update_ssh_private_key('')

    response = requests.get(f"{API_URL}/v1/user/settings", timeout=15)
    assert response.status_code == 200
    json_data = json.loads(response.text)

    assert json_data['success'] is True
    assert json_data['data'].get('_id', None) is None # must be deleted in response
    assert json_data['data']['_name'] == 'DEFAULT'
    assert json_data['data'].get('_ssh_private_key', None) is None

def test_can_not_update_ssh_private_key_setting():
    user = User(1)
    user.set_capability('user.updateable_settings', [
        s for s in user._capabilities['user']['updateable_settings'] if s != 'ssh_private_key'
    ])

    try:
        payload = {
            'name': 'ssh_private_key',
            'value': Tests.OPENSSH_EXAMPLE_PRIVATE_KEY,
        }

        response = requests.put(f"{API_URL}/v1/user/setting", json=payload, timeout=15)
        assert response.status_code == 422

        user = User(1)
        assert user.has_ssh_private_key() is False
        assert user.get_ssh_private_key() is None
    finally:
        user = User(1)
        if 'ssh_private_key' not in user._capabilities['user']['updateable_settings']:
            user.set_capability('user.updateable_settings', user._capabilities['user']['updateable_settings'] + ['ssh_private_key'])

def test_can_update_ssh_private_key_setting():
    user = User(1)
    if 'ssh_private_key' not in user._capabilities['user']['updateable_settings']:
        user.set_capability('user.updateable_settings', user._capabilities['user']['updateable_settings'] + ['ssh_private_key'])

    payload = {
        'name': 'ssh_private_key',
        'value': Tests.OPENSSH_EXAMPLE_PRIVATE_KEY,
    }

    try:
        response = requests.put(f"{API_URL}/v1/user/setting", json=payload, timeout=15)
        assert response.status_code == 202

        user = User(1)
        assert user.has_ssh_private_key() is True
        assert isinstance(user.get_ssh_private_key(), SecureVariable)
        assert user.get_ssh_private_key().get_value() == f"{Tests.OPENSSH_EXAMPLE_PRIVATE_KEY}\n"
    finally:
        User(1).update_ssh_private_key('')
        user = User(1)
        user.set_capability('user.updateable_settings', [
            s for s in user._capabilities['user']['updateable_settings'] if s != 'ssh_private_key'
        ])

def test_can_update_docker_credentials_setting_encrypted_in_db():
    payload = {
        'name': 'docker_credentials',
        'value': [
            {'registry': 'ghcr.io', 'username': 'myuser', 'password': 'mypassword'},
        ],
    }

    try:
        response = requests.put(f"{API_URL}/v1/user/setting", json=payload, timeout=15)
        assert response.status_code == 202

        # the value the frontend PUTs must never land in the DB in plaintext - only the encrypted envelope
        raw_value = DB().fetch_one('SELECT docker_credentials FROM users WHERE id = %s', params=(1,))[0]
        assert raw_value.startswith(ENCRYPTED_VALUE_PREFIX)
        assert 'mypassword' not in raw_value
        assert 'myuser' not in raw_value

        # and it must still decrypt back to the original values for actual use by the cluster worker
        user = User(1)
        assert user.has_docker_credentials() is True
        creds = user.get_docker_credentials()
        assert len(creds) == 1
        assert creds[0]['registry'] == 'ghcr.io'
        assert creds[0]['username'] == 'myuser'
        assert isinstance(creds[0]['password'], SecureVariable)
        assert creds[0]['password'].get_value() == 'mypassword'
    finally:
        User(1).update_docker_credentials(None)

def test_api_quota_exhausted():
    User(1).set_capability('api.quotas', {'/v1/user/settings': 0})

    response = requests.get(f"{API_URL}/v1/user/settings", timeout=15)
    assert response.status_code == 401
    assert response.text == '{"success":false,"err":"Quota exceeded for user DEFAULT"}'


def test_wrong_authentication():
    response = requests.get(f"{API_URL}/v1/user/settings", timeout=15, headers={'X-Authentication': 'Asd'})
    assert response.status_code == 401
    assert response.text == '{"success":false,"err":"User with corresponding token not found"}'

def test_alternative_user():
    Tests.insert_user(300, 'PYTEST')

    response = requests.get(f"{API_URL}/v1/user/settings", timeout=15, headers={'X-Authentication': 'PYTEST'})
    assert response.status_code == 200
    assert json.loads(response.text)['data']['_name'] == 'PYTEST'

def test_authenticate_with_empty_token_will_return_default():
    response = requests.get(f"{API_URL}/v1/user/settings", timeout=15, headers={'X-Authentication': ''})
    assert response.status_code == 200
    json_data = json.loads(response.text)

    assert json_data['success'] is True
    assert json_data['data'].get('_id', None) is None # must be deleted in response
    assert json_data['data']['_name'] == 'DEFAULT'

def test_even_if_token_set_for_user_zero_api_will_still_fail():
    Tests.update_user_token(0, 'asd')
    response = requests.get(f"{API_URL}/v1/user/settings", timeout=15, headers={'X-Authentication': 'asd'})
    assert response.status_code == 401

    json_data = json.loads(response.text)

    assert json_data['err'] == 'User 0 is system user and cannot log in'

def test_machines():
    response = requests.get(f"{API_URL}/v1/machines", timeout=15, headers={'X-Authentication': 'DEFAULT'})
    assert response.status_code == 200

    json_data = json.loads(response.text)

    assert json_data['data'][0][0] == 1
    assert json_data['data'][0][1] == 'Development machine for testing'

def test_jobs_with_dummy_job():
    response = requests.get(f"{API_URL}/v2/jobs", timeout=15, headers={'X-Authentication': 'DEFAULT'})
    assert response.status_code == 200

@pytest.mark.usefixtures('delete_jobs_from_DB')
def test_jobs_clean():
    response = requests.get(f"{API_URL}/v2/jobs", timeout=15, headers={'X-Authentication': 'DEFAULT'})
    assert response.status_code == 204

def test_cluster_status_filter_machine_and_service():
    DB().query('DELETE FROM cluster_status_messages')
    DB().query("INSERT INTO machines (id, description) VALUES(100, 'Machine 100') ON CONFLICT DO NOTHING")
    DB().query("INSERT INTO machines (id, description) VALUES(101, 'Machine 101') ON CONFLICT DO NOTHING")

    DB().query("INSERT INTO cluster_status_messages (message) VALUES('default')") # ScenarioRunner, all machines
    DB().query("INSERT INTO cluster_status_messages (message, machine_id, service) VALUES('all', NULL, NULL)")
    DB().query("INSERT INTO cluster_status_messages (message, machine_id, service) VALUES('m100-ecoci', 100, 'Eco CI')")
    DB().query("INSERT INTO cluster_status_messages (message, machine_id, service) VALUES('m101-sr', 101, 'ScenarioRunner')")
    DB().query("INSERT INTO cluster_status_messages (message, resolved) VALUES('resolved', true)")

    def get_messages(query=''):
        response = requests.get(f"{API_URL}/v1/cluster/status{query}", timeout=15)
        assert response.status_code == 200, response.text
        return {row[1]: row for row in response.json()['data']}

    data = get_messages()
    assert set(data.keys()) == {'default', 'all', 'm100-ecoci', 'm101-sr'}
    assert data['default'][4:] == [None, 'ScenarioRunner']
    assert data['all'][4:] == [None, None]
    assert data['m100-ecoci'][4:] == [100, 'Eco CI']

    assert set(get_messages('?machine_id=100').keys()) == {'default', 'all', 'm100-ecoci'}
    assert set(get_messages('?service=ScenarioRunner').keys()) == {'default', 'all', 'm101-sr'}
    assert set(get_messages('?service=Eco%20CI').keys()) == {'all', 'm100-ecoci'}
    assert set(get_messages('?machine_id=100&service=ScenarioRunner').keys()) == {'default', 'all'}
    assert set(get_messages('?machine_id=101&service=ScenarioRunner').keys()) == {'default', 'all', 'm101-sr'}

    response = requests.get(f"{API_URL}/v1/cluster/status?service=Unknown", timeout=15)
    assert response.status_code == 422


def test_user_settings_does_not_expose_route_allowlist():
    response = requests.get(f"{API_URL}/v1/user/settings", timeout=15)
    assert response.status_code == 200, Tests.assertion_info('success', response.text)

    capabilities = response.json()['data']['_capabilities']
    assert 'routes' not in capabilities['api'], Tests.assertion_info('no routes', capabilities['api'])
    assert '{run_id}' not in response.text

def test_client_errors_are_logged_as_warnings():
    # literal route template as crawlers request it => 422 validation error
    response = requests.get(f"{API_URL}/v1/notes/{{run_id}}", timeout=15)
    assert response.status_code == 422, Tests.assertion_info('422', response.text)

    # GET on a POST-only route => 405 through http_exception_handler
    response = requests.get(f"{API_URL}/v1/runs/add", timeout=15)
    assert response.status_code == 405, Tests.assertion_info('405', response.text)

    # HTTPException raised in a route
    response = requests.put(f"{API_URL}/v1/system-log", json={'log_id': 999999, 'action': 'delete'}, timeout=15)
    assert response.status_code == 404, Tests.assertion_info('404', response.text)

    logs = DB().fetch_all('SELECT level, label FROM system_logs ORDER BY id')
    assert logs == [('warning', '422'), ('warning', '405'), ('warning', '404')], Tests.assertion_info('3 labeled warnings', logs)

def test_get_system_logs_filters_by_level():
    # No explicit ids: the 422 below logs a warning through the identity sequence, which would collide with them
    error_id = DB().fetch_one("INSERT INTO system_logs (title, message, level) VALUES ('e', 'e', 'error') RETURNING id")[0]
    warning_id = DB().fetch_one("INSERT INTO system_logs (title, message, level) VALUES ('w', 'w', 'warning') RETURNING id")[0]

    response = requests.get(f"{API_URL}/v1/system-logs", timeout=15)
    assert response.status_code == 200, Tests.assertion_info('success', response.text)
    assert sorted(row[0] for row in response.json()['data']) == sorted([error_id, warning_id])

    response = requests.get(f"{API_URL}/v1/system-logs?level=error", timeout=15)
    assert response.status_code == 200, Tests.assertion_info('success', response.text)
    assert [row[0] for row in response.json()['data']] == [error_id]

    response = requests.get(f"{API_URL}/v1/system-logs?level=warning", timeout=15)
    assert response.status_code == 200, Tests.assertion_info('success', response.text)
    assert [row[0] for row in response.json()['data']] == [warning_id]

    response = requests.get(f"{API_URL}/v1/system-logs?level=info", timeout=15)
    assert response.status_code == 422, Tests.assertion_info('422 for unknown level', response.text)

def test_get_system_logs_stats_counts_per_day_and_label():
    DB().query("""
        INSERT INTO system_logs (title, message, level, label, created_at) VALUES
            ('e', 'e', 'error', 'other', current_date + interval '1 hour'),
            ('w', 'w', 'warning', '404', current_date + interval '1 hour'),
            ('w', 'w', 'warning', '404', current_date + interval '2 hours'),
            ('w', 'w', 'warning', '422', current_date + interval '2 hours'),
            ('w', 'w', 'warning', '404', current_date - interval '1 day' + interval '1 hour'),
            ('e', 'e', 'error', 'other', current_date - interval '30 days')
    """)

    response = requests.get(f"{API_URL}/v1/system-logs/stats", timeout=15)
    assert response.status_code == 200, Tests.assertion_info('success', response.text)
    data = response.json()['data']

    days = GlobalConfig().config['admin']['system_logs_warning_retention_days']
    assert len(data['days']) == days, Tests.assertion_info(f"{days} days", data)
    today, yesterday = data['days'][-1], data['days'][-2]

    # 30 days old error is outside of the window
    assert data['counts'] == [
        [yesterday, '404', 0, 1],
        [today, '404', 0, 2],
        [today, '422', 0, 1],
        [today, 'other', 1, 0],
    ], Tests.assertion_info('counts per day and label', data)

def test_get_system_logs_stats_empty():
    response = requests.get(f"{API_URL}/v1/system-logs/stats", timeout=15)
    assert response.status_code == 200, Tests.assertion_info('success', response.text)
    data = response.json()['data']
    assert len(data['days']) == GlobalConfig().config['admin']['system_logs_warning_retention_days']
    assert data['counts'] == []
