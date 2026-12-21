import copy
import json
import hashlib

from lib.secure_variable import SecureVariable
from lib.db import DB
from lib.encryption import EncryptionConfigurationError, ENCRYPTED_VALUE_PREFIX, decrypt_data, encrypt_data, is_valid_openssh_private_key

def set_nested_value(dictionary, keys, value):
    for key in keys[:-1]:
        dictionary = dictionary[key]
    dictionary[keys[-1]] = value

class User():

    def __init__(self, user_id: int):
        if user_id == 0:
            raise UserAuthenticationError('User 0 is system user and cannot log in')

        user = DB().fetch_one("""
                SELECT id, name, capabilities, ssh_private_key, docker_credentials
                FROM users
                WHERE id = %s
                """, params=(user_id, ))
        if not user:
            raise UserAuthenticationError(f"User with id {user_id} not found in database")

        self._id = user[0]
        self._name = user[1]
        self._capabilities = user[2]
        self.__encrypted_ssh_private_key = user[3]
        self.__encrypted_docker_credentials = user[4]
        # value is not populated here directly as due to the security setup of GMT
        # the server sometimes only has the public key to encrypt and would fail if the
        # private key is missing
        self.__decrypted_ssh_private_key = None
        self.__decrypted_docker_credentials = None

    def to_dict(self):
        values = copy.deepcopy(self.__dict__) # deep, so that callers / removals below cannot mutate the live user object
        del values['_id']
        values.pop('_User__encrypted_ssh_private_key', None)
        values.pop('_User__decrypted_ssh_private_key', None)
        values['_has_ssh_private_key'] = bool(self.__encrypted_ssh_private_key)
        values.pop('_User__encrypted_docker_credentials', None)
        values.pop('_User__decrypted_docker_credentials', None)
        values['_has_docker_credentials'] = bool(self.__encrypted_docker_credentials)
        # The route allowlist contains literal route templates like /v1/notes/{run_id}. Crawlers that read this
        # (unauthenticated) response follow them as links and flood the system logs. The frontend does not need it.
        values['_capabilities'].get('api', {}).pop('routes', None)
        return values

    def __repr__(self):
        return str(self.to_dict())

    # Capabilities are only ever written path-wise and never as a whole object.
    # A User object can live for hours (e.g. during a measurement job) and writing back the full
    # in-memory copy would overwrite changes that happened in the DB in the meantime
    def set_capability(self, path: str, value):
        keys = path.split('.')

        DB().query("""
            UPDATE users
            SET capabilities = jsonb_set(capabilities, %s::text[], %s::jsonb)
            WHERE id = %s
            """, params=(keys, json.dumps(value), self._id, ))

        set_nested_value(self._capabilities, keys, value)

    # Decrement is done atomically in the DB. If the key does not exist in the DB (anymore) nothing is changed
    # Note: Quotas can become negative as deductions happen after usage. Checks are always for > 0 though
    def _decrement_capability(self, keys: list, amount: int):
        new_value = DB().fetch_one("""
            UPDATE users
            SET capabilities = jsonb_set(capabilities, %s::text[], to_jsonb((capabilities #>> %s::text[])::bigint - %s))
            WHERE id = %s AND capabilities #> %s::text[] IS NOT NULL
            RETURNING capabilities #> %s::text[]
            """, params=(keys, keys, amount, self._id, keys, keys))

        if new_value is not None:
            set_nested_value(self._capabilities, keys, new_value[0])


    def _save_key_to_db(self, encrypted_value):
        DB().query("""
            UPDATE users
            SET ssh_private_key = %s
            WHERE id = %s
            """, params=(encrypted_value, self._id, ))

    def _save_docker_credentials_to_db(self, encrypted_value):
        if encrypted_value is not None and not (isinstance(encrypted_value, str) and encrypted_value.startswith(ENCRYPTED_VALUE_PREFIX)):
            raise ValueError('docker_credentials must be encrypted before being stored')

        DB().query("""
            UPDATE users
            SET docker_credentials = %s
            WHERE id = %s
            """, params=(encrypted_value, self._id, ))

    def visible_users(self):
        return self._capabilities['user']['visible_users']

    def is_super_user(self):
        return bool(self._capabilities['user']['is_super_user'])

    def can_use_machine(self, machine_id: int):
        return machine_id in self._capabilities['machines']

    def can_use_orchestrator(self, orchestrator: str):
        # 'host' grants execution of flow commands directly on the host (container: null). Security sensitive - grant with care!
        return orchestrator in self._capabilities['measurement'].get('orchestrators', {})

    def can_use_route(self, route: str):
        return route in self._capabilities['api']['routes']

    def can_schedule_job(self, schedule_mode: str):
        return schedule_mode in self._capabilities['jobs']['schedule_modes']

    def change_setting(self, name, value):
        if not self.can_change_setting(name):
            raise ValueError(f"You cannot change this setting: {name}")

        match name:
            case 'measurement.optimizations' | 'measurement.dev_no_sleeps' | 'measurement.skip_mount_inspect':
                if not isinstance(value, bool):
                    raise ValueError(f'The setting {name} must be boolean')
            case 'measurement.flow_process_duration' | 'measurement.total_duration':
                if not (isinstance(value, int) or value.isdigit()) or int(value) <= 0 or int(value) > 86400:
                    raise ValueError(f'The setting {name} must be between 1 and 86400')
                value = int(value)
            case 'measurement.disabled_metric_providers':
                value = set(value)
                allowed_values = {'network_connections_tcpdump_system', 'network_connections_proxy_container'} # set
                if not value.issubset(allowed_values):
                    raise ValueError(f'The setting {name} must be in {allowed_values} but is {value}')
                value = list(value) # transform back, as it is not json serializable. But we need the unique transform of set beforehand
            case 'measurement.system_check_threshold':
                if not (isinstance(value, int) or value.isdigit()) or int(value) not in [1, 2, 3]:
                    raise ValueError(f'The setting {name} must be 1, 2 or 3')
                value = int(value)
            case 'measurement.pre_test_sleep' | 'measurement.idle_duration' | 'measurement.baseline_duration' | 'measurement.post_test_sleep' | 'measurement.phase_transition_time' | 'measurement.wait_time_dependencies':
                if not (isinstance(value, int) or value.isdigit()) or int(value) <= 0 or int(value) > 86400:
                    raise ValueError(f'The setting {name} must be between 1 and 86400')
                value = int(value)
            case 'ssh_private_key':
                self.update_ssh_private_key(value)
                return
            case 'docker_credentials':
                self.update_docker_credentials(value)
                return
            case _:
                raise ValueError(f'The setting {name} is unknown')

        self.set_capability(name, value)

    def has_ssh_private_key(self):
        return bool(self.__encrypted_ssh_private_key)

    def get_ssh_private_key(self):
        if self.__decrypted_ssh_private_key is None and self.has_ssh_private_key():
            decrypted_ssh_private_key = decrypt_data(self.__encrypted_ssh_private_key)
            self.__decrypted_ssh_private_key = SecureVariable(decrypted_ssh_private_key) if decrypted_ssh_private_key else None

        return self.__decrypted_ssh_private_key



    def update_ssh_private_key(self, key):

        if key is None:
            self._save_key_to_db(None)
            self.__encrypted_ssh_private_key = self.__decrypted_ssh_private_key = None
            return

        if not isinstance(key, str):
            raise ValueError('The setting ssh_private_key must be a string')

        normalized_value = key.strip()

        if normalized_value == '':
            self._save_key_to_db(None)
            self.__encrypted_ssh_private_key = self.__decrypted_ssh_private_key = None
            return

        if not is_valid_openssh_private_key(normalized_value):
            raise ValueError('The setting ssh_private_key must contain a valid private key block')

        normalized_value = f"{normalized_value.strip()}\n" # normalize line ends

        try:
            encrypted_value = encrypt_data(normalized_value)
        except EncryptionConfigurationError as e:
            raise ValueError('Cannot store SSH key: encryption is not configured on this server') from e

        self._save_key_to_db(encrypted_value)
        self.__encrypted_ssh_private_key = encrypted_value
        self.__decrypted_ssh_private_key = SecureVariable(normalized_value) if normalized_value else None

    def has_docker_credentials(self):
        return bool(self.__encrypted_docker_credentials)

    def get_docker_credentials(self):
        if self.__decrypted_docker_credentials is None and self.has_docker_credentials():
            decrypted = decrypt_data(self.__encrypted_docker_credentials)
            creds_list = json.loads(decrypted)
            self.__decrypted_docker_credentials = [
                {'registry': c['registry'], 'username': c['username'], 'password': SecureVariable(c['password'])}
                for c in creds_list
            ]
        return self.__decrypted_docker_credentials

    def update_docker_credentials(self, creds):
        if creds is None or (isinstance(creds, str) and creds.strip() == '') or creds == []:
            self._save_docker_credentials_to_db(None)
            self.__encrypted_docker_credentials = self.__decrypted_docker_credentials = None
            return

        if not isinstance(creds, list):
            raise ValueError('The setting docker_credentials must be a list of credential objects')

        normalized = []
        for cred in creds:
            if not isinstance(cred, dict):
                raise ValueError('Each docker credential must be an object with registry, username, and password fields')
            for field in ('registry', 'username', 'password'):
                if field not in cred or not isinstance(cred[field], str) or not cred[field].strip():
                    raise ValueError(f"Each docker credential must have a non-empty '{field}' string field")
            normalized.append({
                'registry': cred['registry'].strip(),
                'username': cred['username'].strip(),
                'password': cred['password'],
            })

        serialized = json.dumps(normalized, separators=(',', ':'))

        try:
            encrypted_value = encrypt_data(serialized)
        except EncryptionConfigurationError as e:
            raise ValueError('Cannot store docker credentials: encryption is not configured on this server') from e

        self._save_docker_credentials_to_db(encrypted_value)
        self.__encrypted_docker_credentials = encrypted_value
        self.__decrypted_docker_credentials = [
            {'registry': c['registry'], 'username': c['username'], 'password': SecureVariable(c['password'])}
            for c in normalized
        ]

    def can_change_setting(self, name):
        return name in self._capabilities['user']['updateable_settings']

    def has_api_quota(self, route: str):
        if route in self._capabilities['api']['quotas']:
            return self._capabilities['api']['quotas'][route] > 0
        return True # None means infinite amounts

    def deduct_api_quota(self, route: str, amount: int):
        self._decrement_capability(['api', 'quotas', route], amount)

    def has_measurement_quota(self, machine_id: int):
        machine_id = str(machine_id) # json does not support integer keys
        if machine_id in self._capabilities['measurement']['quotas']:
            return self._capabilities['measurement']['quotas'][machine_id] > 0
        return True # None means infinite amounts

    def deduct_measurement_quota(self, machine_id: int, amount: int):
        machine_id = str(machine_id)  # json does not support integer keys
        self._decrement_capability(['measurement', 'quotas', machine_id], amount)

    @classmethod
    def authenticate(cls, token: SecureVariable | None):
        sha256_hash = hashlib.sha256()
        sha256_hash.update(token.get_value().encode('UTF-8'))

        user = DB().fetch_one("""
                SELECT id, name
                FROM users
                WHERE token = %s
                """, params=((sha256_hash.hexdigest()), ))
        if not user:
            raise UserAuthenticationError('User with corresponding token not found') # do never output token everywhere cause it might land in logs

        return cls(user[0])

class UserAuthenticationError(Exception):
    pass


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('token', help='Please supply a token to get the user')

    args = parser.parse_args()  # script will exit if arguments not present

    authenticated_user_id = User.authenticate(SecureVariable(args.token))
    print("User is", User(authenticated_user_id))
